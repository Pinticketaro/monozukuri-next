from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from mnx_core import env_setup, library_store, synth
from mnx_core.catalog import get_catalog_item, get_standard_gt2_belt_teeth
from mnx_core.params_dag import VALID_PROCESSES
from mnx_core.safe_expr import is_finite_real
from mnx_core.synth import SynthContext, SynthSolverSpec, SynthToolResult, SynthValidationError

from .checks_function_fastener_rot import TORQUE_SF_BLOCKER, TORQUE_SF_PASS

__all__ = ["size_drive", "solve_mechanism", "resolve_shop_limits", "register_pro_synth_solvers"]

G = 9.80665
EPS = synth.BOUNDARY_EPS
DRIVE, MECHANISM, SHOP = (synth.PRO_SYNTH_TOOLS[k] for k in ("drive", "mechanism", "shop_limits"))


def _require(valid, message):
    if not valid:
        raise SynthValidationError([message])


def _finite(*values):
    _require(all(is_finite_real(v) for v in values), "Synthesis exceeds finite numeric range")


def _exact(value):
    return Fraction(str(value))


class _Input:
    def __init__(self, raw, name):
        _require(isinstance(raw, Mapping), f"{name}: expected an object")
        self.raw, self.name = dict(raw), name

    def number(self, key, default=synth._REQUIRED, **bounds):
        errors = []
        value = synth._num(self.raw, key, self.name, errors, default, **bounds)
        synth._raise_if(errors)
        self.raw.pop(key, None)
        return value

    def text(self, key, default=synth._REQUIRED):
        if key not in self.raw and default is not synth._REQUIRED:
            return default
        errors = []
        value = synth._text(self.raw, key, self.name, errors, required=True)
        synth._raise_if(errors)
        self.raw.pop(key)
        return value

    def flag(self, key, default):
        errors = []
        value = synth._flag(self.raw, key, self.name, errors, default)
        synth._raise_if(errors)
        self.raw.pop(key, None)
        return value

    def items(self, key, default=None):
        items = self.raw.pop(key, default)
        _require(isinstance(items, (list, tuple)) and items, f"{self.name}.{key}: expected a non-empty list")
        return items

    def teeth(self, key):
        value = self.raw.pop(key, None)
        _require(type(value) is int and value >= 10, f"{self.name}.{key}: expected an integer >= 10")
        return value

    def finish(self):
        if self.raw:
            raise SynthValidationError([f"{self.name}: unknown keys {sorted(self.raw, key=str)}"])


@dataclass(frozen=True)
class _Motor:
    id: str
    kind: str
    rated: float
    holding: float
    inertia: float
    max_rpm: float
    travel: Optional[float]
    source: str


def _reference_motors():
    byj = get_catalog_item("actuator", "28byj48").metadata["rated_torque_n_mm"]
    nema = get_catalog_item("actuator", "nema17_40mm").metadata["rated_torque_n_mm"]
    sg = get_catalog_item("actuator", "sg90").metadata["rated_torque_n_mm"]
    motors = (
        _Motor("servo_sg90_4v8", "servo", sg / 2, sg, 0, 10 / 0.12, 180, "TowerPro SG90 Analog"),
        _Motor("servo_mg90s_4v8", "servo", sg / 2, sg, 0, 10 / 0.10, 180, "TowerPro MG90S at 4.8 V"),
        _Motor("stepper_28byj48_5v", "stepper", byj, byj, 0.5 * 0.005 * 5**2 * 64**2,
               120 * 60 / 4096, None, "Kiatronics 28BYJ-48 at 120 Hz, estimated reflected rotor"),
        _Motor("stepper_nema17_40mm", "stepper", nema / 2, nema, 5.4, 60, None, "MotionKing 17HS4401"),
        _Motor("stepper_nema17_48mm", "stepper", 590 / 2, 590, 8.2, 60, None, "STEPPERONLINE 17HS19"),
    )
    return {motor.id: motor for motor in motors}


_MOTORS = _reference_motors()


def _motor(raw):
    if isinstance(raw, str):
        _require(raw in _MOTORS, f"Unknown actuator: {raw}")
        return _MOTORS[raw]
    item = _Input(raw, "candidate")
    name = item.text("id")
    kind = item.text("kind")
    _require(kind in ("stepper", "servo"), "candidate.kind: expected stepper or servo")
    rated = item.number("rated_torque_n_mm", gt=0)
    holding = item.number("holding_torque_n_mm", gt=0)
    inertia = (item.number("rotor_inertia_kg_mm2", gt=0) if kind == "stepper"
               else item.number("rotor_inertia_kg_mm2", 0, ge=0))
    rpm = item.number("max_rpm", gt=0)
    travel = item.number("max_travel_deg", None, gt=0)
    item.finish()
    return _Motor(name, kind, rated, holding, inertia, rpm, travel, "custom")


def _inertia(raw):
    obj = _Input(raw, "load")
    kind = obj.text("kind")
    mass = obj.number("mass_kg", 0 if kind == "explicit_inertia" else synth._REQUIRED, gt=0)
    offset = obj.number("offset_mm", 0, ge=0)
    _require(mass or not offset, "offset_mm requires mass_kg")
    if kind == "solid_cylinder":
        inertia = mass * obj.number("radius_mm", gt=0)**2 / 2
    elif kind == "hollow_cylinder":
        outer = obj.number("outer_radius_mm", gt=0)
        inner = obj.number("inner_radius_mm", ge=0, lt=outer)
        inertia = mass * (outer**2 + inner**2) / 2
    elif kind == "rect_plate_center":
        inertia = mass * (obj.number("a_mm", gt=0)**2 + obj.number("b_mm", gt=0)**2) / 12
    elif kind == "point_mass":
        inertia = 0
    else:
        _require(kind == "explicit_inertia", f"Unknown load kind: {kind}")
        inertia = obj.number("inertia_kg_mm2", ge=0)
    obj.finish()
    return inertia + mass * offset**2


def _load(obj):
    mode = obj.text("mode")
    time = obj.number("accel_time_s", gt=0)
    result = {"mode": mode}
    if mode == "rotary":
        inertia = math.fsum(_inertia(raw) for raw in obj.items("loads"))
        rpm = obj.number("target_rpm", gt=0)
        alpha = rpm * math.tau / 60 / time
        travel = obj.number("travel_deg", None, gt=0)
        gravity_keys = {"eccentric_mass_kg", "cg_radius_mm", "tilt_deg"}
        ideal = 0.0
        if gravity_keys.intersection(obj.raw):
            ideal = (obj.number("eccentric_mass_kg", ge=0) * G * obj.number("cg_radius_mm", ge=0)
                     * math.sin(math.radians(obj.number("tilt_deg", ge=0, le=90))))
        gravity = ideal
        friction = obj.number("friction_torque_n_mm", 0, ge=0)
        external = obj.number("external_torque_n_mm", 0, ge=0)
        accel = 1e-3 * inertia * alpha
    else:
        _require(mode in ("linear_belt", "linear_leadscrew"), f"Unknown drive mode: {mode}")
        mass = obj.number("moving_mass_kg", gt=0)
        angle = math.radians(obj.number("incline_deg", ge=-90, le=90))
        speed = obj.number("linear_speed_mm_per_s", gt=0)
        fg = mass * G * abs(math.sin(angle))
        ff = obj.number("guide_friction_coeff", ge=0) * mass * G * math.cos(angle) + obj.number("drag_force_n", ge=0)
        fe = obj.number("external_force_n", ge=0)
        fa = 1e-3 * mass * speed / time
        stroke = obj.number("stroke_mm", None, gt=0)
        if mode == "linear_belt":
            advance = obj.number("pitch_mm", 2.0, gt=0) * obj.teeth("pulley_teeth")
            rotating = obj.number("pulley_inertia_kg_mm2", 0, ge=0)
            eta = 1.0
            travel = None if stroke is None else 360 * stroke / advance
        else:
            advance = obj.number("lead_mm", gt=0)
            rotating = obj.number("screw_inertia_kg_mm2", 0, ge=0)
            eta = obj.number("screw_efficiency", gt=0, le=1)
            travel = None
        radius = advance / math.tau
        rpm, alpha = 60 * speed / advance, speed / time / radius
        ideal = fg * radius
        gravity, friction, external = ideal / eta, ff * radius / eta, fe * radius / eta
        inertia = mass * radius**2 + rotating
        accel = fa * radius / eta + 1e-3 * rotating * alpha
        _finite(fg, ff, fe, fa, advance)
        result.update(gravity_force_n=fg, friction_force_n=ff, external_force_n=fe, accel_force_n=fa)
    total = gravity + friction + external + accel
    _finite(total, rpm, alpha, inertia, travel or 0)
    _require(total > 0 and rpm > 0 and alpha > 0, "Drive requires positive load, speed and acceleration")
    result.update(inertia_kg_mm2=inertia, rpm=rpm, alpha_rad_per_s2=alpha, travel_deg=travel,
                  continuous_rotation=travel is None, gravity_ideal_n_mm=ideal, gravity_torque_n_mm=gravity,
                  friction_torque_n_mm=friction, external_torque_n_mm=external, accel_torque_n_mm=accel,
                  total_torque_n_mm=total)
    return result


def _drive(request, context):
    obj = _Input(request, "drive")
    load = _load(obj)
    candidates = [_motor(raw) for raw in obj.items("candidates", tuple(_MOTORS))]
    _require(len({m.id for m in candidates}) == len(candidates), "Duplicate motor id")
    ratios = obj.items("ratios", (1.0,))
    _require(all(is_finite_real(r) and r > 0 for r in ratios), "ratios must be positive numbers")
    efficiency = obj.number("efficiency", 1.0, gt=0, le=1)
    required = obj.number("required_safety_factor", TORQUE_SF_PASS, ge=TORQUE_SF_BLOCKER)
    waiver = obj.text("waiver_reason", None)
    _require(required >= TORQUE_SF_PASS or waiver, "required_safety_factor below 2.5 requires waiver_reason")
    obj.finish()
    accepted, rejected, findings = [], [], []
    ordered = sorted(set(map(float, ratios)), key=lambda r: (abs(_exact(r) - 1), r))
    for motor in candidates:
        for ratio in ordered:
            rpm = ratio * load["rpm"]
            angle = load["travel_deg"]
            travel = None if angle is None else angle * ratio
            eta = 1.0 if ratio == 1 else efficiency
            torque = (load["total_torque_n_mm"] / (ratio * eta)
                      + 1e-3 * motor.inertia * ratio * load["alpha_rad_per_s2"])
            hold = load["gravity_ideal_n_mm"] / ratio
            rated = motor.rated
            if motor.kind == "servo" and motor.source != "custom":
                rated = min(rated, motor.holding * max(0, 1 - rpm / motor.max_rpm))
            dynamic = rated / torque
            static = motor.holding / hold if hold else None
            sf = dynamic if static is None else min(dynamic, static)
            inertia_ratio = load["inertia_kg_mm2"] / ratio**2 / motor.inertia if motor.inertia else None
            _finite(rpm, travel or 0, torque, hold, dynamic, static or 0, inertia_ratio or 0)
            reasons = []
            if motor.travel is not None and (travel is None or travel > motor.travel + EPS):
                reasons.append("travel")
            if rpm > motor.max_rpm + EPS:
                reasons.append("speed")
            if sf < required - EPS:
                reasons.append("torque")
            choice = dict(id=motor.id, kind=motor.kind, ratio=ratio, motor_rpm=rpm, travel_deg=travel,
                          required_torque_n_mm=torque, gravity_torque_n_mm=hold, rated_torque_n_mm=rated,
                          dynamic_safety_factor=dynamic, holding_safety_factor=static, safety_factor=sf,
                          rotor_inertia_kg_mm2=motor.inertia, inertia_ratio=inertia_ratio,
                          homing_required=motor.kind == "stepper", source=motor.source,
                          status="initial" if motor.source != "custom" else "user_input")
            if reasons:
                rejected.append(dict(choice, reasons=reasons))
            else:
                accepted.append(choice)
    selected = accepted[0] if accepted else None
    if not selected:
        findings.append(synth._finding(DRIVE, "UNDERSIZED", "blocker", {"required_safety_factor": required},
                                       "No actuator meets torque, travel and speed requirements.",
                                       "Change the drive ratio, motor or motion profile."))
    else:
        if selected["safety_factor"] < TORQUE_SF_PASS - EPS:
            findings.append(synth._finding(DRIVE, "WAIVED-SF", "advisory",
                                           {"safety_factor": selected["safety_factor"], "waiver_reason": waiver},
                                           "Safety factor below 2.5.", "Verify the waiver under worst-case loads."))
        if selected["kind"] == "stepper" and selected["inertia_ratio"] > 10:
            findings.append(synth._finding(DRIVE, "INERTIA-RATIO", "advisory",
                                           {"inertia_ratio": selected["inertia_ratio"]}, "Inertia ratio exceeds 10.",
                                           "Check acceleration and lost steps or increase reduction."))
    return SynthToolResult("drive", dict(load=load, selected=selected, accepted=accepted, rejected=rejected,
                                         required_safety_factor=required), tuple(findings), synth._empty_patch())


def _belt_center(pitch, z1, z2, teeth):
    if z1 == z2:
        return float(_exact(pitch) * (teeth - z1) / 2), 0.0, 0.0, 0
    delta = abs(z1 - z2) * pitch / math.tau
    length = teeth * pitch
    arcs = (z1 + z2) * pitch / 2
    low, high = delta + EPS, (length - arcs) / 2
    _finite(delta, length, arcs)
    _require(high > delta, "Belt geometry exceeds numeric precision")
    if low >= high:
        low = delta
    center = high
    for iteration in range(1, 65):
        phi = math.asin(delta / center)
        slope = 2 * math.cos(phi)
        residual = math.fsum((center * slope, arcs, 2 * phi * delta, -length))
        if abs(residual) <= max(1e-12, 1e-13 * length) or high - low <= max(1e-12, 1e-13 * center):
            refined = center - residual / slope
            if iteration < 64 and low <= refined <= high and refined != center:
                angle = math.asin(delta / refined)
                error = math.fsum((2 * refined * math.cos(angle), arcs, 2 * angle * delta, -length))
                if abs(error) < abs(residual):
                    return refined, angle, error, iteration + 1
            return center, phi, residual, iteration
        if residual > 0:
            high = center
        else:
            low = center
        step = center - residual / slope
        center = step if low < step < high else (low + high) / 2
    raise SynthValidationError(["Belt center did not converge in 64 iterations"])


def _belt(raw, findings):
    obj = _Input(raw, "belt")
    pitch = obj.number("pitch_mm", 2, gt=0)
    z1, z2 = obj.teeth("z1"), obj.teeth("z2")
    target = obj.number("target_center_mm", gt=0)
    lower = obj.number("min_center_mm", 0, ge=0)
    upper = obj.number("max_center_mm", None, gt=0, ge=lower)
    margin = obj.number("flange_margin_mm", 1.5, ge=0)
    flange = obj.number("flange_height_mm", 1.2, ge=0)
    sizes = obj.items("available_belt_teeth", get_standard_gt2_belt_teeth() if pitch == 2 else None)
    _require(all(type(n) is int and n > 0 for n in sizes), "Expected positive integer belt tooth counts")
    obj.finish()
    clearance = pitch * (z1 + z2) / math.tau + 2 * flange + margin
    _finite(clearance)
    if min(z1, z2) < 12:
        findings.append(synth._finding(MECHANISM, "PULLEY-SMALL", "advisory", {"teeth": min(z1, z2)},
                                       "Pulley has fewer than 12 teeth.", "Increase small pulley tooth count."))
    valid, outside, short_wrap = [], [], []
    for teeth in sorted(set(sizes)):
        if teeth <= max(z1, z2):
            continue
        center, phi, residual, steps = _belt_center(pitch, z1, z2, teeth)
        _finite(center, residual)
        if center < clearance - EPS or center <= 0:
            continue
        tim = (math.pi - 2 * phi) / math.tau * min(z1, z2)
        entry = dict(belt_teeth=teeth, center_mm=center, tim=tim, residual_mm=residual, iterations=steps)
        if center < lower - EPS or (upper is not None and center > upper + EPS):
            if tim >= 6:
                outside.append(entry)
        elif tim < 6:
            short_wrap.append(tim)
        else:
            valid.append(entry)
    valid.sort(key=lambda e: (abs(e["center_mm"] - target), e["belt_teeth"]))
    if valid:
        return dict(selected=valid[0], alternatives=valid[1:])
    if short_wrap:
        findings.append(synth._finding(MECHANISM, "BELT-TIM", "blocker", {"max_tim": max(short_wrap)},
                                       "At least six teeth must mesh.", "Increase wrap or small pulley size."))
    else:
        findings.append(synth._finding(MECHANISM, "NO-BELT", "blocker", {"target_center_mm": target},
                                       "No available belt clears the flanges in range.", "Revise the center range."))
    below = [e for e in outside if e["center_mm"] < lower]
    above = [e for e in outside if e["center_mm"] >= lower]
    return dict(selected=None, alternatives=below[-1:] + above[:1])


def _span(raw, findings):
    obj = _Input(raw, "bearing_span")
    name, kind = obj.text("id"), obj.text("kind")
    current = obj.number("current_span_mm", None, gt=0)
    waiver = obj.text("waiver_reason", None)
    result = dict(id=name, kind=kind, current_span_mm=current)

    def issue(code, limit, action, advisory=False):
        measured = dict(result)
        if waiver:
            measured["waiver_reason"] = waiver
        findings.append(synth._finding(MECHANISM, code, "advisory" if advisory else "blocker",
                                       measured, limit, action))

    if kind == "linear_2to1":
        distance = obj.number("force_distance_mm", ge=0)
        minimum = obj.number("min_span_mm", 10, gt=0)
        ratio = obj.number("recommended_ratio", 0.6, gt=0.5)
        step = obj.number("round_step_mm", 0.5, gt=0)
        obj.finish()
        span = max(minimum, math.ceil(_exact(distance) * _exact(ratio) / _exact(step)) * step)
        _finite(span)
        result.update(force_distance_mm=distance, recommended_span_mm=span)
        if current is not None and distance >= 2 * current - EPS:
            issue("2TO1-BINDING", "Force distance must be less than twice the span.",
                  "Increase the guide span or move the drive closer.", bool(waiver))
        return result

    _require(kind == "rotary_overhang", f"Unknown bearing span kind: {kind}")
    arm = obj.number("overhang_mm", ge=0)
    diameter = obj.number("shaft_d_mm", gt=0)
    load = obj.number("radial_load_n", 0, ge=0)
    capacity = obj.number("bearing_c0r_n", None, gt=0)
    clearance = obj.number("radial_clearance_mm", 0.015, ge=0)
    limit = obj.number("max_tip_runout_mm", None, gt=0)
    obj.finish()
    result.update(overhang_mm=arm, radial_load_n=load, recommended_span_mm=None)
    runout_span = load_span = 0
    impossible = False
    if limit is not None:
        if (arm and clearance >= limit - EPS) or (not arm and clearance > limit + EPS):
            issue("RUNOUT-IMPOSSIBLE", "Radial clearance consumes the tip runout budget.",
                  "Reduce radial clearance or relax the runout limit.")
            impossible = True
        elif arm and clearance:
            runout_span = 2 * _exact(clearance) * _exact(arm) / (_exact(limit) - _exact(clearance))
    if capacity and load:
        if (arm and load >= capacity / 2 - EPS) or (not arm and load > capacity / 2 + EPS):
            issue("BEARING-LOAD", "No span achieves static safety factor 2.", "Increase bearing capacity.")
            impossible = True
        elif arm:
            load_span = _exact(load) * _exact(arm) / (_exact(capacity) / 2 - _exact(load))
    if impossible:
        return result
    span = math.ceil(max(2 * _exact(arm), 5 * _exact(diameter), 2 * runout_span, 2 * load_span)) * 0.5
    evaluated = current or span
    reaction = load * (1 + arm / evaluated)
    runout = clearance * (1 + 2 * arm / evaluated)
    factor = capacity / reaction if reaction and capacity else None
    _finite(span, reaction, runout, factor or 0)
    result.update(recommended_span_mm=span, locating_reaction_n=reaction, tip_runout_mm=runout,
                  static_safety_factor=factor)
    if factor is not None and factor < 2 - EPS:
        issue("BEARING-LOAD", "Static safety factor below 2.", "Increase span or bearing capacity.")
    if limit is not None and runout > limit + EPS:
        issue("RUNOUT-EXCEEDED", "Tip runout exceeds the limit.", "Increase span or reduce radial clearance.")
    if evaluated < max(0.5 * arm, 2 * diameter):
        issue("SHAFT-SPAN", "Span below half the overhang or two shaft diameters.",
              "Increase the support span.", bool(waiver and evaluated >= 2 * diameter))
    elif evaluated < arm:
        issue("SHAFT-SPAN", "Span shorter than the overhang.", "Consider increasing the support span.", True)
    return result


def _mechanism(request, context):
    obj = _Input(request, "mechanism")
    findings = []
    belt = _belt(obj.raw.pop("belt"), findings) if "belt" in obj.raw else None
    spans = [_span(raw, findings) for raw in obj.items("bearing_spans")] if "bearing_spans" in obj.raw else []
    obj.finish()
    _require(belt or spans, "Provide belt or bearing_spans")
    _require(len({s["id"] for s in spans}) == len(spans), "Duplicate bearing span id")
    return SynthToolResult("mechanism", dict(belt=belt, bearing_spans=spans), tuple(findings), synth._empty_patch())


_PROCESSES = {
    "generic_baseline": VALID_PROCESSES,
    "meviy": ("cnc_mill", "cnc_turn", "sheet_metal"),
    "jlccnc": ("cnc_mill", "cnc_turn", "sheet_metal", "laser"),
    "jlc3dp": ("sla", "sls", "fdm"),
    "sendcutsend": ("laser", "cnc_2d", "sheet_metal"),
}
_FORBIDDEN = {"pvc", "vinyl", "synthetic_leather", "ptfe", "fluoroelastomer"}
_METALS = {"a5052_h32", "a5052", "a6061_t6", "spcc", "sus304", "aluminum", "steel", "brass", "copper"}
_MATERIALS = _FORBIDDEN | _METALS | {
    "pla", "petg", "abs", "asa", "pc", "tpu", "pa12", "nylon", "resin", "sla_resin", "pom", "peek",
    "acrylic", "pmma", "cast_acrylic", "extruded_acrylic", "plywood", "mdf",
}
_RATIO_KEYS = {"k_factor", "u_channel_h_to_w_max", "cnc_max_hole_ld", "min_edge_ratio"}
_GAUGES = (0.8, 1, 1.2, 1.5, 1.6, 2, 2.3, 3, 3.2)
_MEVIY = {
    "a5052_h32": (0.8, 1, 1.2, 1.5, 1.6, 2, 2.5, 3, 4, 5, 6),
    "spcc": (0.8, 1, 1.2, 1.6, 2, 2.3, 3.2, 4.5, 6),
    "sus304": (0.8, 1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6),
}
_SENDCUTSEND = {
    "a5052_h32": {0.040: 0.45, 0.063: 0.42, 0.080: 0.48, 0.090: 0.37, 0.100: 0.40, 0.125: 0.44,
                  0.187: 0.43, 0.250: 0.42},
    "sus304": {0.030: 0.36, 0.048: 0.36, 0.060: 0.34, 0.074: 0.36, 0.100: 0.36, 0.125: 0.38,
               0.187: 0.35, 0.250: 0.34},
}
_SHOP_URLS = {
    "meviy": "https://jp.meviy.misumi-ec.com/help/ja/technical_info/shm_shape-material/17693/",
    "jlccnc": "https://jlccnc.com/help/article/materials-supported-in-sheet-metal-fabrication",
    "sendcutsend": "https://sendcutsend.com/bending-calculator/",
}


def _gauges(supplier, material, process):
    grade = "a5052_h32" if material == "a5052" else material
    if supplier == "meviy":
        return _MEVIY.get(grade, ()), _SHOP_URLS[supplier]
    if supplier == "jlccnc":
        gauges = (0.5, 0.8, 1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6) if grade in _MEVIY else ()
        return gauges, _SHOP_URLS[supplier]
    if supplier == "sendcutsend":
        if process == "laser" and grade in ("acrylic", "pmma", "cast_acrylic"):
            return (1.6, 3, 4.5, 5.4, 9.5, 12.7), "https://sendcutsend.com/materials/acrylic/"
        if process == "cnc_2d":
            return ((6.3, 9, 12) if grade == "plywood" else ()), "https://sendcutsend.com/materials/baltic-birch-plywood/"
        return tuple(round(t * 25.4, 4) for t in _SENDCUTSEND.get(grade, {})), _SHOP_URLS[supplier]
    return (_GAUGES if process == "sheet_metal" else None), None


def _library(context, ids, process, thickness):
    env = None if context.mnx_home is None else {"MNX_HOME": str(context.mnx_home)}
    records, items = {}, {}
    try:
        root = env_setup.resolve_env_paths(env=env).library_dir
        env_setup._validate_isolated_dir(str(root), "library", Path.home())
        for kind, name in ids.items():
            if name is None:
                continue
            try:
                record = library_store.load_record(root, kind, name)
            except library_store.LibraryNotFoundError:
                known = (kind == "materials" and name in _MATERIALS) or (kind == "suppliers" and name in _PROCESSES)
                _require(known, f"Unknown {kind} id: {name}")
                continue
            records[kind] = record
            for key, spec in record.get("specs", {}).items():
                if key not in synth.SHOP_LIMIT_KEYS[process]:
                    continue
                expected = "ratio" if key in _RATIO_KEYS else "mm"
                _require(spec["unit"] == expected, f"{kind}/{name}.{key} must use {expected}")
                if key == "sheet_t" and abs(spec["value"] - thickness) > 0.2 * thickness + EPS:
                    continue
                if key not in ("slot_fit", "hole_xy_comp", "clr_fit", "kerf_w"):
                    _require(spec["value"] > 0, f"{kind}/{name}.{key} must be positive")
                if key == "k_factor":
                    _require(spec["value"] <= 1, "k_factor must not exceed 1")
                item = library_store._fab_item(kind, record, key, spec)
                priority = library_store._priority(kind, item["status"])
                if key not in items or priority < items[key][0]:
                    items[key] = (priority, item)
    except (library_store.LibraryError, env_setup.EnvBoundaryError, OSError) as exc:
        raise SynthValidationError([str(exc)]) from None
    return records, {key: item for key, (_, item) in items.items()}


def _shop(request, context):
    obj = _Input(request, "shop_limits")
    process = obj.text("process")
    _require(process in VALID_PROCESSES, f"Unknown process: {process}")
    material = obj.text("material")
    machine = obj.text("machine", None)
    supplier = obj.text("supplier", "generic_baseline")
    prefix = obj.raw.pop("param_prefix", "")
    _require(isinstance(prefix, str), "param_prefix must be a string")
    errors = []
    for key in synth.SHOP_LIMIT_KEYS[process]:
        synth._param_name_ok(prefix + key, "param_prefix", errors)
    synth._raise_if(errors)
    thickness = obj.number("thickness_mm", gt=0) if process in ("sheet_metal", "laser", "cnc_2d") else None
    angle = obj.number("bend_angle_deg", 90, gt=0, le=180) if process == "sheet_metal" else None
    vent = obj.flag("fume_extraction_verified", False) if process == "laser" else False
    nozzle = obj.number("nozzle_d_mm", 0.4, gt=0) if process == "fdm" else None
    depth = obj.number("max_pocket_depth_mm", None, gt=0) if process == "cnc_mill" else None
    corner = obj.number("corner_r_mm", None, gt=0) if process == "cnc_mill" else None
    obj.finish()
    ids = {"materials": material, "machines": machine, "suppliers": supplier}
    records, items = _library(context, ids, process, thickness)
    stock, shop = records.get("materials", {}), records.get("suppliers", {})
    findings = []
    result = dict(process=process, supplier=supplier, material=material, machine=machine, thickness_mm=thickness)

    def issue(code, rule, action, advisory=False):
        findings.append(synth._finding(SHOP, code, "advisory" if advisory else "blocker", result, rule, action,
                                       source="monozukuri-next-design/references/dfm-rules.md"))

    if process == "laser" and (material in _FORBIDDEN or stock.get("laser_safe") is False):
        issue("HAZARD-MATERIAL", "Laser processing prohibited.", "Change the material or process.")
    elif process == "laser" and material in ("abs", "pc"):
        issue("LASER-VENT", "Extraction alone does not establish laser compatibility.",
              "Verify extraction, material safety data and site approval before processing.", vent)
    if angle and material == "a6061_t6" and angle >= 45:
        issue("BEND-CRACK", "A6061-T6 bend at or above 45 degrees.", "Consider a5052_h32.")
    supported = shop.get("processes", _PROCESSES.get(supplier, ()))
    if (process not in supported or records.get("machines", {}).get("process", process) != process
            or (stock and process not in stock["processes"] and not (process == "laser" and stock.get("laser_safe") is False))):
        issue("UNSUPPORTED-PROCESS", "Process unavailable for the selected records.", "Change supplier or process.")
    gauge_url = gauge = None
    if thickness and process in supported:
        gauges, gauge_url = _gauges(supplier, material, process)
        if gauges is not None:
            gauge = next((t for t in gauges if abs(_exact(t) - _exact(thickness)) <= Fraction(1, 10**6)), None)
            if gauge is None:
                issue("GAUGE", "No matching stock gauge in the reference table.", "Select a listed material and gauge.")
    if depth:
        tool = shop.get("specs", {}).get("max_endmill_r_mm", {"unit": "mm", "value": 10})
        _require(tool["unit"] == "mm" and tool["value"] > 0, "Expected positive max_endmill_r_mm in mm")
        effective = None if corner is None else 2 * max(0, corner - 0.1)
        if depth > 12 * tool["value"] or (effective is not None and (not effective or depth / effective > 6 + EPS)):
            issue("POCKET-DEPTH", "Pocket requires tool L/D above 6.", "Increase corner radius or reduce depth.")
    patch = synth._empty_patch()
    if any(f.severity == "blocker" for f in findings):
        return SynthToolResult("shop_limits", result, tuple(findings), patch)

    def add(key, value, status="guideline", url=None, basis=None):
        if key in items:
            return items[key]["value"]
        _finite(value)
        origin = f"{supplier} {material} {process}" if url else f"dfm-rules.md, {process} baseline"
        item = dict(value=value, unit="ratio" if key in _RATIO_KEYS else "mm", status="supplier" if url else status,
                    label=key.replace("_", " ").capitalize(), basis=basis or origin)
        if url:
            item["source_ref"] = dict(citation=origin, url=url, recorded_at="2026-12-22")
        items[key] = item
        return value

    if thickness is not None:
        t = add("sheet_t", gauge or thickness, "initial", gauge_url)
    if process == "sheet_metal":
        radius = add("bend_r_min", t)
        if supplier == "sendcutsend" and angle == 90:
            table = _SENDCUTSEND["a5052_h32" if material == "a5052" else material]
            k = table[round(gauge / 25.4, 3)]
            add("k_factor", k, url=_SHOP_URLS[supplier])
        else:
            add("k_factor", 0.42, "initial")
        add("bend_hole_dist_min", 2 * t + radius)
        add("flange_len_min", 4 * t + radius)
        add("bend_relief_w_min", max(1, t))
        add("bend_relief_d_min", radius + t)
        add("u_channel_h_to_w_max", 1)
    elif process in ("laser", "cnc_2d"):
        if process == "cnc_2d":
            radius = add("router_tool_r", 1.5, "initial", basis="Initial 3 mm cutter diameter / 2")
            add("kerf_w", 2 * radius, "initial")
        else:
            add("kerf_w", 0.19 if material in ("plywood", "mdf") else 0.15, "initial")
        add("slot_fit", 0.2, "initial", basis="Initial locating clearance, verify on a slot coupon")
        add("min_edge_ratio", 1.5)
    elif process in ("cnc_mill", "cnc_turn"):
        minimum = add("cnc_min_corner_r", 1.5)
        if depth and depth / 8 + 0.1 > minimum:
            items.pop("cnc_min_corner_r")
            add("cnc_min_corner_r", depth / 8 + 0.1, basis="Pocket depth / 8 + 0.1 mm at L/D = 4")
        metal = material in _METALS or stock.get("category") in ("aluminum", "steel", "stainless_steel", "copper_alloy")
        add("cnc_min_wall_t", 0.8 if metal else 1.5)
        add("cnc_max_hole_ld", 10)
        url = "https://jlccnc.com/capabilities/cnc-machining-service" if supplier == "jlccnc" else None
        add("cnc_linear_tol", 0.1, "initial", url, "Typical linear tolerance, confirm by feature and size")
    elif process == "fdm":
        add("clr_fit", 0.2)
        add("clr_sliding", 0.4)
        add("min_wall_t", max(0.8, 2 * nozzle))
        add("hole_xy_comp", 0.15, "initial")
        add("insert_hole_m3", synth.JIS_METRIC_FASTENER_TABLE["M3"].insert_pilot_d)
    else:
        sla = process == "sla"
        add("clr_fit", 0.15 if sla else 0.3)
        add("clr_sliding", 0.25 if sla else 0.5)
        add("min_wall_t", 1 if sla else 0.8)
        add("drain_hole_min_d", 3 if sla else 5)
    patch["fab"] = {prefix + k: items[k] for k in synth.SHOP_LIMIT_KEYS[process]}
    result["fab_keys"] = list(patch["fab"])
    return SynthToolResult("shop_limits", result, tuple(findings), patch)


def register_pro_synth_solvers() -> Tuple[SynthSolverSpec, ...]:
    return tuple(synth.register_synth_solver(name, synth.PRO_SYNTH_TOOLS[name], "pro", fn)
                 for name, fn in (("drive", _drive), ("mechanism", _mechanism), ("shop_limits", _shop)))


def size_drive(request: Mapping[str, object]) -> Dict[str, object]:
    register_pro_synth_solvers()
    return synth.run_synthesis_bundle({"drive": request}, tier="pro")


def solve_mechanism(request: Mapping[str, object]) -> Dict[str, object]:
    register_pro_synth_solvers()
    return synth.run_synthesis_bundle({"mechanism": request}, tier="pro")


def resolve_shop_limits(request: Mapping[str, object], *, mnx_home: Optional[Path] = None) -> Dict[str, object]:
    register_pro_synth_solvers()
    return synth.run_synthesis_bundle({"shop_limits": request}, tier="pro", mnx_home=mnx_home)
