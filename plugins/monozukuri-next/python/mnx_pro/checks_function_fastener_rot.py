from __future__ import annotations

import math
from typing import TYPE_CHECKING, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from mnx_core.audit_manifest import AuditContext, Fastener, Joint
from mnx_core.checks_report import CheckFinding

if TYPE_CHECKING:
    from mnx_core.geometry_io import LoadedAssembly, LoadedPart

__all__ = ["check_k0", "check_k3", "check_k9_rot"]

Vec3 = Tuple[float, float, float]

REPORT_DIGITS = 6
RULE_DOC = "monozukuri-next-audit/references/checks-k0-k12.md"
K0_SOURCE = f"{RULE_DOC}#K0"
K3_SOURCE = f"{RULE_DOC}#K3"
K9_ROT_SOURCE = f"{RULE_DOC}#K9-rot"

# 理由: float の丸めで、基準値ちょうどの入力が基準の手前の区分に落ちないための幅。mm でも比でも、入力の桁（1e-3 程度）より十分小さい
BOUNDARY_EPS = 1e-9

INDEXING_ACTUATOR_KINDS = frozenset({"stepper", "continuous_servo"})
ROTARY_ACTUATOR_KINDS = frozenset({"stepper", "continuous_servo", "servo", "dc_motor"})
BEARING_ENTRY_SUPPORTS = frozenset({"commercial_bearing", "bushing"})
BEARING_ENTRY_KINDS = frozenset({"revolute", "cylindrical"})
MOTORIZED_JOINT_KINDS = frozenset({"revolute", "linear", "cylindrical", "driven_rigid"})
UNSUPPORTED_BEARING = (None, "plastic_direct")
# 理由: 仕様書 Z6 の境界。checks-k0-k12.md の K0 は定格トルクがピーク負荷の 2.5 倍以上を求め、1.5 倍未満は起動できない側として blocker にする
TORQUE_SF_BLOCKER = 1.5
TORQUE_SF_PASS = 2.5

FASTENER_HOLE_KINDS = frozenset({"tapped", "insert"})
# 理由: 仕様書 §2-4 (1)。ねじ先端の面取り・切粉溜まり・穴深さの公差を見込んだ、止まり穴の底までの残りの下限
TIP_CLEARANCE_MIN_MM = 0.3
# 理由: 仕様書 Z3。短いインサート（M3 長 4.0 mm など）の先端側のねじ山まで掛けるため、インサート長から引いてよい長さの上限
INSERT_SHORTFALL_MM = 0.5
# 理由: 仕様書 Z3 の表。鋼とステンレスは 1.0 d、銅合金は 1.2 d、樹脂・軽合金・木質・その他は雌ねじのせん断で抜けないよう 1.5 d
TAPPED_MIN_RATIO: Mapping[str, float] = {
    "steel": 1.0,
    "stainless_steel": 1.0,
    "copper_alloy": 1.2,
    "thermoplastic": 1.5,
    "thermoset_resin": 1.5,
    "elastomer": 1.5,
    "wood_engineered": 1.5,
    "aluminum": 1.5,
    "other": 1.5,
    "acrylic": 1.5,
}
# 理由: 仕様書 Z3。アクリルは穴の縁から割れやすいので、穴径の 1.5 倍を縁距離の下限にする
ACRYLIC_EDGE_RATIO = 1.5
# 理由: 仕様書 Z4。設置面と公称で面一のねじ頭（皿ねじなど）を、テッセレーションと float32 の丸めで突出と数えない幅
PROTRUSION_TOL_MM = 0.05

FORM_LOCKS = frozenset({"double_d", "single_d", "keyway", "spline", "cross_pin"})
SET_SCREW_LOCK = "set_screw_flat"
# 理由: 仕様書 Z1。φ5 の両 D カット軸で片側 0.20 mm のすきまのとき回転のガタは約 5.7° なので、3° でガタの境界、10° で噛み始め、25°・45° で干渉の最大を捕まえる
K9_ROT_ANGLES_DEG: Tuple[float, ...] = (-45.0, -25.0, -10.0, -3.0, 3.0, 10.0, 25.0, 45.0)
# 理由: mnx_core.checks_core の V_SWEEP_MIN_MM3 と同じ値（回転で生じる多角形の弦近似のずれを見込んだ下限、仕様書 Z2）。K0・K3 を CAD ライブラリ無しで読み込めるよう、checks_core を import せずにここで持つ
V_SWEEP_MIN_MM3 = 1e-2
# 理由: 仕様書 Z2。止めねじの先端が D カットの平面に当たっているとみなす、平面からの距離と軸の傾きの上限
SET_SCREW_PLANE_TOL_MM = 0.20
SET_SCREW_MAX_ANGLE_DEG = 15.0
# 理由: 止めねじの始点が軸の表面の上にあるとき、float の丸めで始点の交点を落とさない幅
RAY_START_EPS_MM = 1e-6
# 理由: 三角形の稜線にちょうど当たるレイを、隣り合う 2 枚のどちらからも落とさない重心座標の幅
RAY_BARYCENTRIC_EPS = 1e-9
# 理由: レイと三角形がほぼ平行（行列式が 0 に近い）ときは交点を出さない。mm^2 の行列式で、0.01 mm 角の三角形でも 1e-4 あるので十分小さい
RAY_PARALLEL_EPS = 1e-12


def _f(value: float) -> float:
    return round(float(value), REPORT_DIGITS)


def _pt(values: Iterable[float]) -> Vec3:
    a, b, c = (float(v) for v in values)
    return (_f(a), _f(b), _f(c))


def _parts(*keys: Optional[str]) -> Tuple[str, ...]:
    return tuple(sorted({k for k in keys if k}))


def _screen(
    assembly: "LoadedAssembly",
    context: AuditContext,
    check_id: str,
    source: str,
    limit: str,
    subject_key: str,
    items: Sequence[Tuple[str, Sequence[Optional[str]]]],
) -> Tuple[Set[str], List[CheckFinding]]:
    reference: Set[str] = set()
    missing: Set[str] = set()
    invalid: Dict[str, str] = {}
    subjects: Dict[str, Set[str]] = {"reference": set(), "missing": set(), "invalid": set()}
    for item_id, keys in items:
        for key in {k for k in keys if k is not None}:
            if context.part_config(key).is_reference:
                reference.add(key)
                subjects["reference"].add(item_id)
            elif key not in assembly.part_map:
                missing.add(key)
                subjects["missing"].add(item_id)
            elif not assembly.part_map[key].manifold_valid:
                invalid[key] = assembly.part_map[key].manifold_status
                subjects["invalid"].add(item_id)
    findings: List[CheckFinding] = []
    if reference:
        findings.append(CheckFinding(
            id=check_id,
            severity="unverified",
            parts=tuple(sorted(reference)),
            measured={
                "reason": "reference_part_excluded",
                "reference_parts": sorted(reference),
                subject_key: sorted(subjects["reference"]),
            },
            rule={"source": source, "limit": "parts marked is_reference are excluded from mechanism and geometry checks"},
            suggested_action=(
                "These parts are marked is_reference (outside objects that are not checked), but a fastener or "
                "joint names them: remove is_reference from parts that belong to the product, or fix the part keys."
            ),
        ))
    if missing:
        findings.append(CheckFinding(
            id=check_id,
            severity="unverified",
            parts=tuple(sorted(missing)),
            measured={
                "reason": "referenced_part_not_loaded",
                "missing_parts": sorted(missing),
                subject_key: sorted(subjects["missing"]),
            },
            rule={"source": source, "limit": "every part named in the manifest or spec must be in the loaded geometry"},
            suggested_action=(
                "Export these parts with the same names, or fix the part keys in audit_manifest.json / spec, "
                "then re-run the audit."
            ),
        ))
    if invalid:
        findings.append(CheckFinding(
            id=check_id,
            severity="unverified",
            parts=tuple(sorted(invalid)),
            measured={
                "reason": "invalid_manifold",
                "manifold_status": dict(sorted(invalid.items())),
                subject_key: sorted(subjects["invalid"]),
            },
            rule={"source": source, "limit": limit},
            suggested_action="Repair the mesh of these parts first (see K8-mesh); this check cannot run on them until then.",
        ))
    return reference | missing | set(invalid), findings


def _k0_declared(context: AuditContext) -> bool:
    return bool(
        context.actuators or context.homing is not None or context.external_interfaces
        or context.joints_declared or context.joints or context.kcs
    )


def _k0_homing(context: AuditContext) -> List[CheckFinding]:
    indexing = sorted(
        (a for a in context.actuators if a.kind in INDEXING_ACTUATOR_KINDS and a.indexes_positions),
        key=lambda a: a.id,
    )
    if not indexing or (context.homing is not None and context.homing.method is not None):
        return []
    return [CheckFinding(
        id="K0-homing",
        severity="blocker",
        parts=_parts(*(a.part for a in indexing)),
        measured={"actuator_ids": [a.id for a in indexing], "homing_method": None},
        rule={"source": K0_SOURCE, "limit": "a stepper or continuous servo that indexes positions needs homing.method"},
        suggested_action=(
            "Add a homing method (for example a hall sensor and magnet, or an end-stop switch) in homing.method, "
            "and model the sensor and the part it detects."
        ),
    )]


def _k0_io(context: AuditContext) -> List[CheckFinding]:
    findings: List[CheckFinding] = []
    plugs = [k for k in context.keepouts if k.kind == "io_plug"]
    for ext in sorted(context.external_interfaces, key=lambda e: e.id):
        if any(k.id == ext.id or k.interface_id == ext.id for k in plugs):
            continue
        findings.append(CheckFinding(
            id="K0-io",
            severity="blocker",
            parts=(ext.part,),
            measured={"interface_id": ext.id, "interface_kind": ext.kind, "direction": [_f(c) for c in ext.direction]},
            rule={"source": K0_SOURCE, "limit": "every external interface needs an io_plug keepout"},
            suggested_action=(
                f"Add an io_plug keepout whose id or interface_id is {ext.id!r} (receptacle face as origin_mm, "
                "direction, tongue and overmold sizes) so that K2-io can check that the plug reaches it."
            ),
        ))
    return findings


def _k0_bearing(context: AuditContext) -> List[CheckFinding]:
    groups: Dict[str, List[Joint]] = {}
    for joint in context.joints:
        if joint.shaft_id is None:
            continue
        if (
            joint.bearing_role is not None or joint.bearing_support in BEARING_ENTRY_SUPPORTS
            or joint.kind in BEARING_ENTRY_KINDS
        ):
            groups.setdefault(joint.shaft_id, []).append(joint)
    findings: List[CheckFinding] = []
    for shaft_id in sorted(groups):
        entries = sorted(groups[shaft_id], key=lambda j: j.id)
        if len(entries) < 2:
            continue
        locating = sum(1 for j in entries if j.bearing_role == "locating")
        without_role = [j.id for j in entries if j.bearing_role not in ("locating", "non_locating")]
        if locating == 1 and not without_role:
            continue
        findings.append(CheckFinding(
            id="K0-bearing",
            severity="blocker",
            parts=_parts(*(k for j in entries for k in (j.parent, j.child))),
            measured={
                "shaft_id": shaft_id,
                "locating_count": locating,
                "total_bearings": len(entries),
                "joint_ids": [j.id for j in entries],
                "joints_without_role": without_role,
            },
            rule={"source": K0_SOURCE, "limit": "a shaft on 2 or more bearings needs exactly 1 locating bearing"},
            suggested_action=(
                f"Give every bearing on shaft {shaft_id!r} a bearing_role: exactly one 'locating' (held axially) "
                "and the others 'non_locating' (free to slide), so the shaft neither floats nor binds."
            ),
        ))
    return findings


def _k0_drive(context: AuditContext) -> List[CheckFinding]:
    findings: List[CheckFinding] = []
    for joint in sorted(context.joints, key=lambda j: j.id):
        if not (joint.kind in MOTORIZED_JOINT_KINDS and joint.is_motorized and joint.bearing_support in UNSUPPORTED_BEARING):
            continue
        findings.append(CheckFinding(
            id="K0-drive",
            severity="blocker",
            parts=_parts(joint.parent, joint.child),
            measured={"joint_id": joint.id, "joint_kind": joint.kind, "bearing_support": joint.bearing_support},
            rule={
                "source": K0_SOURCE,
                "limit": "a motorized joint needs bearing_support commercial_bearing, bushing or metal_shaft",
            },
            suggested_action=(
                f"Support joint {joint.id!r} with a commercial bearing, a bushing or a metal shaft instead of "
                "plastic rubbing on plastic, and set bearing_support."
            ),
        ))
    for actuator in sorted(context.actuators, key=lambda a: a.id):
        rated, peak = actuator.rated_torque_n_mm, actuator.peak_load_torque_n_mm
        parts = _parts(actuator.part)
        rule = {
            "source": K0_SOURCE,
            "limit": f"rated / peak torque >= {TORQUE_SF_PASS} (advisory below, blocker below {TORQUE_SF_BLOCKER})",
        }
        if rated is None or peak is None:
            findings.append(CheckFinding(
                id="K0-drive",
                severity="unverified",
                parts=parts,
                measured={
                    "reason": "torque_spec_missing",
                    "actuator_id": actuator.id,
                    "rated_torque_n_mm": rated,
                    "peak_load_torque_n_mm": peak,
                },
                rule=rule,
                suggested_action=(
                    f"Give rated_torque_n_mm (from the datasheet) and peak_load_torque_n_mm (from the load "
                    f"calculation) for actuator {actuator.id!r}."
                ),
            ))
            continue
        sf = rated / peak
        if sf >= TORQUE_SF_PASS - BOUNDARY_EPS:
            continue
        findings.append(CheckFinding(
            id="K0-drive",
            severity="blocker" if sf < TORQUE_SF_BLOCKER - BOUNDARY_EPS else "advisory",
            parts=parts,
            measured={
                "actuator_id": actuator.id,
                "safety_factor": _f(sf),
                "rated_torque_n_mm": _f(rated),
                "peak_load_torque_n_mm": _f(peak),
            },
            rule=rule,
            suggested_action=(
                f"Actuator {actuator.id!r} has only {sf:.2f}x its peak load torque: use a stronger motor or a "
                f"gear reduction, or lower the load, until the ratio is at least {TORQUE_SF_PASS}."
            ),
        ))
    return findings


def _k0_kc(context: AuditContext) -> List[CheckFinding]:
    # 理由: KC の計測（K0-kc）は #6-d で入れる。それまで、KC を宣言したプロジェクトの K0 を pass にしないため
    pending = sorted(
        (
            kc for kc in context.kcs
            if kc.kind == "window_aperture" or kc.target_mm is not None or kc.min_mm is not None or kc.max_mm is not None
        ),
        key=lambda kc: kc.id,
    )
    if not pending:
        return []
    return [CheckFinding(
        id="K0-kc",
        severity="unverified",
        parts=_parts(*(p for kc in pending for p in kc.parts)),
        measured={"reason": "kc_check_not_available", "kc_ids": [kc.id for kc in pending]},
        rule={"source": K0_SOURCE, "limit": "KC ranges and window apertures are measured by K0-kc"},
        suggested_action=(
            "K0-kc (KC ranges and window apertures) is not in this version yet: check these KCs on a section "
            "view by hand until it is."
        ),
    )]


def check_k0(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    if context.tier not in (2, 3) and not _k0_declared(context):
        return [CheckFinding(
            id="K0",
            severity="unverified",
            parts=(),
            measured={"reason": "function_not_declared", "tier": context.tier},
            rule={"source": K0_SOURCE, "limit": "tier 2 / 3, or actuators, homing, external_interfaces, joints or kcs"},
            suggested_action=(
                "Declare actuators, homing, external_interfaces, joints or kcs in audit_manifest.json "
                "(or set tier 2 / 3) so that K0 can check the function and interfaces."
            ),
        )]
    return _k0_homing(context) + _k0_io(context) + _k0_bearing(context) + _k0_drive(context) + _k0_kc(context)


def _fastener_finding(
    fastener: Fastener, severity: str, check: str, measured: Mapping[str, object], limit: str, action: str,
    *, check_id: str = "K3", location: Optional[Vec3] = None,
) -> CheckFinding:
    return CheckFinding(
        id=check_id,
        severity=severity,
        parts=_parts(fastener.fastener_part, fastener.target_part),
        measured={"fastener_id": fastener.id, "check": check, **measured},
        rule={"source": K3_SOURCE, "limit": limit},
        suggested_action=action,
        location_mm=location if location is not None else (
            _pt(fastener.origin_mm) if fastener.origin_mm is not None else None
        ),
    )


def _k3_tip(fastener: Fastener) -> List[CheckFinding]:
    if fastener.target_kind not in FASTENER_HOLE_KINDS or fastener.hole_depth_mm is None:
        return []
    tip = fastener.hole_depth_mm - fastener.engagement_mm
    if tip >= TIP_CLEARANCE_MIN_MM - BOUNDARY_EPS:
        return []
    return [_fastener_finding(
        fastener, "blocker", "tip_clearance",
        {
            "tip_clearance_mm": _f(tip),
            "hole_depth_mm": _f(fastener.hole_depth_mm),
            "engagement_mm": _f(fastener.engagement_mm),
        },
        f"hole depth - engagement >= {TIP_CLEARANCE_MIN_MM} mm",
        f"Fastener {fastener.id!r} bottoms out in its blind hole: deepen the hole or use a screw at least "
        f"{TIP_CLEARANCE_MIN_MM - tip:.2f} mm shorter.",
    )]


def _k3_engagement(fastener: Fastener) -> List[CheckFinding]:
    eng, d = fastener.engagement_mm, fastener.nominal_d_mm
    if fastener.target_kind == "insert":
        length = fastener.insert_length_mm
        if length is None:
            return [_fastener_finding(
                fastener, "unverified", "insert_engagement", {"reason": "insert_length_missing"},
                f"engagement >= insert length - {INSERT_SHORTFALL_MM} mm",
                f"Give insert_length_mm for fastener {fastener.id!r} (from the insert datasheet).",
            )]
        if eng >= length - BOUNDARY_EPS:
            return []
        short = eng < length - INSERT_SHORTFALL_MM - BOUNDARY_EPS
        return [_fastener_finding(
            fastener, "blocker" if short else "advisory", "insert_engagement",
            {"engagement_mm": _f(eng), "insert_length_mm": _f(length), "shortfall_mm": _f(length - eng)},
            f"engagement >= insert length (blocker below insert length - {INSERT_SHORTFALL_MM} mm)",
            f"The screw of fastener {fastener.id!r} engages only {eng:.2f} mm of a {length:.2f} mm insert: "
            "use a longer screw or a shorter insert.",
        )]
    if fastener.target_kind != "tapped":
        return []
    material = fastener.target_material_category
    if material is None:
        return [_fastener_finding(
            fastener, "unverified", "tapped_engagement", {"reason": "target_material_missing"},
            "engagement >= 1.0 d to 1.5 d by material",
            f"Give material_category for {fastener.target_part!r} (or target_material_category on fastener "
            f"{fastener.id!r}) so that the minimum engagement can be chosen.",
        )]
    ratio = TAPPED_MIN_RATIO[material]
    findings: List[CheckFinding] = []
    if eng < ratio * d - BOUNDARY_EPS:
        findings.append(_fastener_finding(
            fastener, "blocker", "tapped_engagement",
            {
                "engagement_mm": _f(eng),
                "nominal_d_mm": _f(d),
                "material_category": material,
                "min_ratio": ratio,
                "min_engagement_mm": _f(ratio * d),
            },
            f"engagement >= {ratio} d in {material}",
            f"Fastener {fastener.id!r} engages {eng:.2f} mm, less than {ratio} x M{d:g} in {material}: use a "
            "longer screw, a deeper tapped hole, or a heat-set insert / nut.",
        ))
    if material == "acrylic":
        findings.append(_fastener_finding(
            fastener, "advisory", "acrylic_direct_tap", {"material_category": material},
            "no direct tapping into acrylic",
            f"Fastener {fastener.id!r} is tapped directly into acrylic, which cracks easily: use a through hole "
            "with a nut, or a heat-set insert.",
        ))
    return findings


def _k3_edge(fastener: Fastener) -> List[CheckFinding]:
    edge, hole = fastener.edge_distance_mm, fastener.hole_diameter_mm
    if fastener.target_material_category != "acrylic" or edge is None or hole is None:
        return []
    if edge >= ACRYLIC_EDGE_RATIO * hole - BOUNDARY_EPS:
        return []
    return [_fastener_finding(
        fastener, "blocker", "acrylic_edge_distance",
        {"edge_distance_mm": _f(edge), "hole_diameter_mm": _f(hole), "min_edge_distance_mm": _f(ACRYLIC_EDGE_RATIO * hole)},
        f"hole centre to edge >= {ACRYLIC_EDGE_RATIO} x hole diameter in acrylic",
        f"The hole of fastener {fastener.id!r} is {edge:.2f} mm from the edge of the acrylic: move it to at least "
        f"{ACRYLIC_EDGE_RATIO * hole:.2f} mm, or make the hole smaller.",
    )]


def _fastener_low_point(assembly: "LoadedAssembly", fastener: Fastener) -> Optional[Tuple[float, Optional[Vec3]]]:
    if fastener.fastener_part is not None:
        part = assembly.part_map[fastener.fastener_part]
        z_min = float(part.aabb_min_mm[2])
        x = (part.aabb_min_mm[0] + part.aabb_max_mm[0]) / 2.0
        y = (part.aabb_min_mm[1] + part.aabb_max_mm[1]) / 2.0
        return z_min, _pt((x, y, z_min))
    if fastener.head_z_min_mm is None:
        return None
    origin = fastener.origin_mm
    location = _pt((origin[0], origin[1], fastener.head_z_min_mm)) if origin is not None else None
    return float(fastener.head_z_min_mm), location


def _k3_protrusion(
    assembly: "LoadedAssembly", context: AuditContext, fasteners: Sequence[Fastener]
) -> List[CheckFinding]:
    if context.has_feet:
        return []
    findings: List[CheckFinding] = []
    undeclared: List[str] = []
    for fastener in fasteners:
        low = _fastener_low_point(assembly, fastener)
        if low is None:
            continue
        if context.resting_plane_z is None:
            undeclared.append(fastener.id)
            continue
        z_min, location = low
        z0 = context.resting_plane_z
        if z_min >= z0 - PROTRUSION_TOL_MM - BOUNDARY_EPS:
            continue
        findings.append(_fastener_finding(
            fastener, "blocker", "resting_plane_protrusion",
            {"z_min_mm": _f(z_min), "resting_plane_z": _f(z0), "protrusion_mm": _f(z0 - z_min)},
            f"z_min >= resting_plane_z - {PROTRUSION_TOL_MM} mm when has_feet is false",
            f"The head of fastener {fastener.id!r} sticks {z0 - z_min:.2f} mm below the resting plane: use a "
            "countersunk or counterbored hole, or add feet (has_feet: true).",
            check_id="K3-protrusion", location=location,
        ))
    if undeclared:
        findings.append(CheckFinding(
            id="K3-protrusion",
            severity="unverified",
            parts=(),
            measured={"reason": "resting_plane_not_declared", "fastener_ids": sorted(undeclared)},
            rule={"source": K3_SOURCE, "limit": "resting_plane_z is needed when has_feet is not true"},
            suggested_action=(
                "Set resting_plane_z (the Z of the surface the product stands on) or has_feet: true in "
                "audit_manifest.json so that fastener heads can be checked against it."
            ),
        ))
    return findings


def check_k3(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    if not context.fasteners_declared or not context.fasteners:
        return [CheckFinding(
            id="K3",
            severity="unverified",
            parts=(),
            measured={"reason": "fasteners_not_declared"},
            rule={"source": K3_SOURCE, "limit": "fasteners must be declared to check engagement and protrusion"},
            suggested_action="List the screws, inserts and nuts in fasteners (audit_manifest.json or spec) and re-run.",
        )]
    fasteners = sorted(context.fasteners, key=lambda f: f.id)
    excluded, findings = _screen(
        assembly, context, "K3", K3_SOURCE, "fastener engagement, tip clearance and protrusion", "fastener_ids",
        [(f.id, (f.fastener_part, f.target_part, *f.through_parts)) for f in fasteners],
    )
    for fastener in fasteners:
        findings.extend(_k3_tip(fastener) + _k3_engagement(fastener) + _k3_edge(fastener))
    measurable = [f for f in fasteners if f.fastener_part is None or f.fastener_part not in excluded]
    findings.extend(_k3_protrusion(assembly, context, measurable))
    return findings


def _rotation_3x4(origin: Vec3, axis: Vec3, degrees: float) -> List[List[float]]:
    n = math.sqrt(axis[0] ** 2 + axis[1] ** 2 + axis[2] ** 2)
    ax, ay, az = axis[0] / n, axis[1] / n, axis[2] / n
    th = math.radians(degrees)
    c, s = math.cos(th), math.sin(th)
    k = 1.0 - c
    rot = (
        (c + ax * ax * k, ax * ay * k - az * s, ax * az * k + ay * s),
        (ay * ax * k + az * s, c + ay * ay * k, ay * az * k - ax * s),
        (az * ax * k - ay * s, az * ay * k + ax * s, c + az * az * k),
    )
    return [
        [row[0], row[1], row[2], origin[i] - (row[0] * origin[0] + row[1] * origin[1] + row[2] * origin[2])]
        for i, row in enumerate(rot)
    ]


def _on_axis(origin: Vec3, axis: Vec3, part: "LoadedPart") -> Vec3:
    c = [(part.aabb_min_mm[i] + part.aabb_max_mm[i]) / 2.0 for i in range(3)]
    t = sum((c[i] - origin[i]) * axis[i] for i in range(3))
    return _pt(origin[i] + t * axis[i] for i in range(3))


def _k9_no_lock(joint: Joint) -> CheckFinding:
    return CheckFinding(
        id="K9-rot",
        severity="blocker",
        parts=_parts(joint.parent, joint.child),
        measured={"joint_id": joint.id, "drive_lock": joint.drive_lock},
        rule={"source": K9_ROT_SOURCE, "limit": f"drive_lock must be one of {sorted(FORM_LOCKS | {SET_SCREW_LOCK})}"},
        suggested_action=(
            f"Joint {joint.id!r} transmits torque with no rotational lock (round bore): give the hub a "
            "D-cut / double-D / key / spline / cross pin / set screw on a flat, and set drive_lock."
        ),
        location_mm=_pt(joint.origin_mm) if joint.origin_mm is not None else None,
    )


def _k9_form_lock(assembly: "LoadedAssembly", joint: Joint) -> List[CheckFinding]:
    rule = {
        "source": K9_ROT_SOURCE,
        "limit": f"V(dtheta) - V(0) >= {V_SWEEP_MIN_MM3} mm^3 for both + and - rotation",
    }
    if joint.origin_mm is None or joint.axis is None:
        return [CheckFinding(
            id="K9-rot",
            severity="unverified",
            parts=_parts(joint.parent, joint.child),
            measured={"reason": "rotation_axis_missing", "joint_id": joint.id},
            rule=rule,
            suggested_action=f"Give origin_mm and axis for joint {joint.id!r} so that the hub can be turned about the shaft.",
        )]
    driver = assembly.part_map[joint.parent].manifold
    follower = assembly.part_map[joint.child].manifold
    v0 = float((driver ^ follower).volume())
    volumes = [
        (deg, float((driver ^ follower.transform(_rotation_3x4(joint.origin_mm, joint.axis, deg))).volume()))
        for deg in K9_ROT_ANGLES_DEG
    ]
    dv_plus = max(v - v0 for deg, v in volumes if deg > 0)
    dv_minus = max(v - v0 for deg, v in volumes if deg < 0)
    if dv_plus >= V_SWEEP_MIN_MM3 and dv_minus >= V_SWEEP_MIN_MM3:
        return []
    return [CheckFinding(
        id="K9-rot",
        severity="blocker",
        parts=_parts(joint.parent, joint.child),
        measured={
            "joint_id": joint.id,
            "drive_lock": joint.drive_lock,
            "v0_mm3": _f(v0),
            "delta_v_plus_mm3": _f(dv_plus),
            "delta_v_minus_mm3": _f(dv_minus),
            "volumes_mm3": [{"angle_deg": deg, "volume_mm3": _f(v)} for deg, v in volumes],
        },
        rule=rule,
        suggested_action=(
            f"Turning {joint.child!r} about the axis of joint {joint.id!r} does not push against {joint.parent!r}: "
            f"the bore does not lock the shaft ({joint.drive_lock} declared). Cut the matching {joint.drive_lock} "
            "profile into the bore with a small clearance."
        ),
        location_mm=_on_axis(joint.origin_mm, joint.axis, assembly.part_map[joint.child]),
    )]


def _first_hit(mesh: object, origin: Vec3, direction: Vec3) -> Optional[Vec3]:
    import numpy as np

    tris = np.asarray(getattr(mesh, "triangles"), dtype=np.float64)
    if len(tris) == 0:
        return None
    o = np.asarray(origin, dtype=np.float64)
    d = np.asarray(direction, dtype=np.float64)
    v0 = tris[:, 0]
    e1 = tris[:, 1] - v0
    e2 = tris[:, 2] - v0
    p = np.cross(d, e2)
    det = np.einsum("ij,ij->i", e1, p)
    ok = np.abs(det) > RAY_PARALLEL_EPS
    inv = np.zeros_like(det)
    inv[ok] = 1.0 / det[ok]
    s = o - v0
    u = np.einsum("ij,ij->i", s, p) * inv
    q = np.cross(s, e1)
    v = (q @ d) * inv
    t = np.einsum("ij,ij->i", e2, q) * inv
    hit = (
        ok & (u >= -RAY_BARYCENTRIC_EPS) & (v >= -RAY_BARYCENTRIC_EPS)
        & (u + v <= 1.0 + RAY_BARYCENTRIC_EPS) & (t >= -RAY_START_EPS_MM)
    )
    if not hit.any():
        return None
    t_min = float(t[hit].min())
    return (float(o[0] + t_min * d[0]), float(o[1] + t_min * d[1]), float(o[2] + t_min * d[2]))


def _k9_set_screw(assembly: "LoadedAssembly", joint: Joint) -> List[CheckFinding]:
    rule = {
        "source": K9_ROT_SOURCE,
        "limit": (
            f"set screw axis hits the driver within {SET_SCREW_PLANE_TOL_MM} mm of the flat and is within "
            f"{SET_SCREW_MAX_ANGLE_DEG} deg of its normal"
        ),
    }
    fields = {
        "set_screw_origin_mm": joint.set_screw_origin_mm,
        "set_screw_axis": joint.set_screw_axis,
        "flat_origin_mm": joint.flat_origin_mm,
        "flat_normal": joint.flat_normal,
    }
    absent = sorted(name for name, value in fields.items() if value is None)
    if absent:
        return [CheckFinding(
            id="K9-rot",
            severity="unverified",
            parts=_parts(joint.parent, joint.child),
            measured={"reason": "set_screw_geometry_missing", "joint_id": joint.id, "missing_fields": absent},
            rule=rule,
            suggested_action=f"Give {', '.join(absent)} for joint {joint.id!r}.",
        )]
    origin, axis = joint.set_screw_origin_mm, joint.set_screw_axis
    flat_o, normal = joint.flat_origin_mm, joint.flat_normal
    assert origin is not None and axis is not None and flat_o is not None and normal is not None
    cos = abs(sum(axis[i] * normal[i] for i in range(3)))
    angle = math.degrees(math.acos(min(1.0, cos)))
    hit = _first_hit(assembly.part_map[joint.parent].trimesh_mesh, origin, axis)
    distance = abs(sum((hit[i] - flat_o[i]) * normal[i] for i in range(3))) if hit is not None else None
    if (
        hit is not None and distance is not None and distance <= SET_SCREW_PLANE_TOL_MM + BOUNDARY_EPS
        and angle <= SET_SCREW_MAX_ANGLE_DEG + BOUNDARY_EPS
    ):
        return []
    return [CheckFinding(
        id="K9-rot",
        severity="blocker",
        parts=_parts(joint.parent, joint.child),
        measured={
            "joint_id": joint.id,
            "drive_lock": SET_SCREW_LOCK,
            "ray_hit": hit is not None,
            "hit_point_mm": list(_pt(hit)) if hit is not None else None,
            "plane_distance_mm": _f(distance) if distance is not None else None,
            "axis_angle_deg": _f(angle),
        },
        rule=rule,
        suggested_action=(
            f"The set screw of joint {joint.id!r} does not bear squarely on the flat of {joint.parent!r}: line the "
            "screw hole up with the flat (or cut the flat where the screw lands) and keep the screw normal to it."
        ),
        location_mm=_pt(hit) if hit is not None else _pt(origin),
    )]


def check_k9_rot(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    driven = sorted((j for j in context.joints if j.kind == "driven_rigid"), key=lambda j: j.id)
    if not driven:
        rotary = sorted(a.id for a in context.actuators if a.kind in ROTARY_ACTUATOR_KINDS)
        if context.joints_declared and not rotary:
            return []
        return [CheckFinding(
            id="K9-rot",
            severity="unverified",
            parts=(),
            measured={
                "reason": "driven_rigid_not_declared",
                "joints_declared": context.joints_declared,
                "rotary_actuator_ids": rotary,
            },
            rule={"source": K9_ROT_SOURCE, "limit": "every motor-to-hub coupling is a driven_rigid joint"},
            suggested_action=(
                "Declare each motor shaft to hub coupling as a joint with kind 'driven_rigid', drive_lock, "
                "origin_mm and axis (or declare joints: [] if nothing is driven)."
            ),
        )]
    findings: List[CheckFinding] = []
    locked: List[Joint] = []
    for joint in driven:
        if joint.drive_lock in FORM_LOCKS or joint.drive_lock == SET_SCREW_LOCK:
            locked.append(joint)
        else:
            findings.append(_k9_no_lock(joint))
    excluded, screened = _screen(
        assembly, context, "K9-rot", K9_ROT_SOURCE, "rotation lock between driver and follower", "joint_ids",
        [(j.id, (j.parent, j.child)) for j in locked],
    )
    findings.extend(screened)
    for joint in locked:
        if joint.parent in excluded or joint.child in excluded:
            continue
        if joint.drive_lock == SET_SCREW_LOCK:
            findings.extend(_k9_set_screw(assembly, joint))
        else:
            findings.extend(_k9_form_lock(assembly, joint))
    return findings
