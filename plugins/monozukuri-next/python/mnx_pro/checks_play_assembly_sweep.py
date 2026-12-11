from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from mnx_core.audit_manifest import AssemblyStep, AuditContext, Joint, OverlapAllowance
from mnx_core.checks_report import CheckFinding

from .checks_function_fastener_rot import BOUNDARY_EPS, RULE_DOC, V_SWEEP_MIN_MM3, _f, _parts, _pt, _rotation_3x4
from .checks_keepout_pcb import (
    DISTANCE_EPS_MM,
    V_STATIC_MIN_MM3,
    _add_invalid,
    _box_gap,
    _centroid,
    _gap_location,
    _not_loaded,
    _overlaps,
    _part_box,
    _unverified,
)

if TYPE_CHECKING:
    from mnx_core.geometry_io import LoadedAssembly, LoadedPart

__all__ = ["check_k4", "check_k5", "check_k10_sweep"]

Vec3 = Tuple[float, float, float]
Box3 = Tuple[Vec3, Vec3]
Matrix = List[List[float]]

K4_SOURCE = f"{RULE_DOC}#K4"
K5_SOURCE = f"{RULE_DOC}#K5"
K10_SWEEP_SOURCE = f"{RULE_DOC}#K10-sweep"

SEARCH_DIRECTIONS: Tuple[Tuple[str, Vec3], ...] = (
    ("+x", (1.0, 0.0, 0.0)), ("-x", (-1.0, 0.0, 0.0)),
    ("+y", (0.0, 1.0, 0.0)), ("-y", (0.0, -1.0, 0.0)),
    ("+z", (0.0, 0.0, 1.0)), ("-z", (0.0, 0.0, -1.0)),
)
# 理由: 仕様書 §2-5 (3)。厚さ 1〜2 mm の薄いリブを飛び越さない 0.25 mm の刻みで 20 mm まで線形に探し、当たった区間を 7 回の二分探索で 0.002 mm 未満まで詰める
K4_SCAN_STEP_MM = 0.25
K4_SCAN_MAX_MM = 20.0
K4_BISECTION_STEPS = 7
# 理由: 仕様書 §2-5 (4)。位置決めが要る部品（基板・光学窓・センサー）で許す、1 軸の全ガタの上限
K4_PLAY_MAX_MM = 1.0

# 理由: 仕様書 §2-6 (3)。組み上がった集合の AABB の対角長にこの長さを足して、どの向きからでも集合の外から入れ始める
K5_SPAN_MARGIN_MM = 10.0
# 理由: 仕様書 §2-6 (3)。経路の刻みの上限と、短い経路でも見る点の数の下限
K5_PATH_STEP_MAX_MM = 1.0
K5_MIN_PATH_SAMPLES = 16
# 理由: 仕様書 §2-6 (3)。最後の位置（u = 0）の重なりは K1 が見るので、経路の最後の点はその 0.05 mm 手前にする
K5_FINAL_RETREAT_MM = 0.05
# 理由: 仕様書 §2-6 (3)。バヨネットのひねりを戻す回転の刻みの上限と、刻みの数の下限
K5_TWIST_STEP_MAX_DEG = 5.0
K5_MIN_TWIST_STEPS = 4
# 理由: mnx_core.checks_core の THREAD_VOLUME_FACTOR と同じ値（#5 仕様書 §2-4 (1)）。checks_core は import のときに CAD ライブラリを読み込むので、ここで持つ
THREAD_VOLUME_FACTOR = 1.15

SWEEP_JOINT_KINDS = frozenset({"revolute", "linear", "cylindrical"})
ROTATING_JOINT_KINDS = frozenset({"revolute", "cylindrical"})
SLIDING_JOINT_KINDS = frozenset({"linear", "cylindrical"})
# 理由: 仕様書 Z9。最大半径での弧長が 1.0 mm になる角度を刻みにし、5° を上限、0.5° を下限にする
K10_ANGLE_STEP_MAX_DEG = 5.0
K10_ANGLE_STEP_MIN_DEG = 0.5
K10_ARC_STEP_MM = 1.0
# 理由: 仕様書 Z9。可動部品の点がすべて軸の上にある（半径が 0 とみなせる）ときは、角度の刻みを上限の 5° にする
K10_ZERO_RADIUS_MM = 1e-6
# 理由: 仕様書 §2-9 (2)。直動の刻みの上限と、刻みの数の下限
K10_LINEAR_STEP_MAX_MM = 1.0
K10_MIN_LINEAR_STEPS = 2
# 理由: 仕様書 §2-9 (3)。最小距離を測る相手を、AABB の距離が下限 + 2.0 mm 以内の部品に絞る
K10_PRUNE_MARGIN_MM = 2.0
# 理由: 刻みの数を ceil で求めるとき、ちょうど割り切れる長さで float の丸めにより刻みが 1 つ増えないための幅
STEP_COUNT_EPS = 1e-9
ZERO_INSERT: Vec3 = (0.0, 0.0, 0.0)


def _key(a: str, b: str) -> Tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _fastener_keys(context: AuditContext) -> Set[str]:
    keys = {k for k, cfg in context.parts.items() if cfg.is_fastener}
    keys.update(f.fastener_part for f in context.fasteners if f.fastener_part is not None)
    return keys


def _bodies(assembly: "LoadedAssembly", context: AuditContext, fasteners: Set[str]) -> List["LoadedPart"]:
    return sorted(
        (p for p in assembly.parts if p.part_key not in fasteners and not context.part_config(p.part_key).is_reference),
        key=lambda p: p.part_key,
    )


def _allowances(context: AuditContext) -> Dict[Tuple[str, str], OverlapAllowance]:
    return {_key(*a.parts): a for a in context.overlap_ok}


def _thread_limit(context: AuditContext, key: Tuple[str, str]) -> float:
    total = 0.0
    for fastener in context.fasteners:
        if fastener.fastener_part is not None and _key(fastener.fastener_part, fastener.target_part) == key:
            total += THREAD_VOLUME_FACTOR * math.pi / 4.0 * fastener.nominal_d_mm ** 2 * fastener.engagement_mm
    return total


def _unit(v: Sequence[float]) -> Vec3:
    n = math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
    return (v[0] / n, v[1] / n, v[2] / n)


def _identity() -> Matrix:
    return [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0]]


def _shifted(mat: Matrix, shift: Sequence[float]) -> Matrix:
    return [[row[0], row[1], row[2], row[3] + shift[i]] for i, row in enumerate(mat)]


def _box_after(box: Box3, mat: Matrix) -> Box3:
    corners = [
        tuple(mat[i][0] * x + mat[i][1] * y + mat[i][2] * z + mat[i][3] for i in range(3))
        for x in (box[0][0], box[1][0]) for y in (box[0][1], box[1][1]) for z in (box[0][2], box[1][2])
    ]
    return (
        (min(c[0] for c in corners), min(c[1] for c in corners), min(c[2] for c in corners)),
        (max(c[0] for c in corners), max(c[1] for c in corners), max(c[2] for c in corners)),
    )


def _union_box(boxes: Iterable[Box3]) -> Box3:
    items = list(boxes)
    return (
        (min(b[0][0] for b in items), min(b[0][1] for b in items), min(b[0][2] for b in items)),
        (max(b[1][0] for b in items), max(b[1][1] for b in items), max(b[1][2] for b in items)),
    )


def _center(box: Box3) -> Vec3:
    return ((box[0][0] + box[1][0]) / 2.0, (box[0][1] + box[1][1]) / 2.0, (box[0][2] + box[1][2]) / 2.0)


class _Play(NamedTuple):
    play_mm: Mapping[str, float]
    initial_interference_dirs: Tuple[str, ...]
    saturated_dirs: Tuple[str, ...]


def _k4_play(part: "LoadedPart", barriers: Sequence["LoadedPart"], free_dirs: Sequence[str]) -> _Play:
    searched = [(name, vec) for name, vec in SEARCH_DIRECTIONS if name not in free_dirs]
    if not barriers:
        return _Play({name: K4_SCAN_MAX_MM for name, _ in searched}, (), tuple(name for name, _ in searched))
    import manifold3d

    union = manifold3d.Manifold.batch_boolean([q.manifold for q in barriers], manifold3d.OpType.Add)
    own = _part_box(part)
    boxes = [_part_box(q) for q in barriers]

    def volume(vec: Vec3, s: float) -> float:
        shift = (s * vec[0], s * vec[1], s * vec[2])
        moved = _box_after(own, _shifted(_identity(), shift))
        if not any(_overlaps(moved, b) for b in boxes):
            return 0.0
        return float((part.manifold.translate(list(shift)) ^ union).volume())

    if volume(ZERO_INSERT, 0.0) > V_STATIC_MIN_MM3:
        return _Play({name: 0.0 for name, _ in searched}, tuple(name for name, _ in searched), ())
    count = int(round(K4_SCAN_MAX_MM / K4_SCAN_STEP_MM))
    play: Dict[str, float] = {}
    saturated: List[str] = []
    for name, vec in searched:
        hit = next((k for k in range(1, count + 1) if volume(vec, k * K4_SCAN_STEP_MM) > V_STATIC_MIN_MM3), None)
        if hit is None:
            play[name] = K4_SCAN_MAX_MM
            saturated.append(name)
            continue
        lo, hi = (hit - 1) * K4_SCAN_STEP_MM, hit * K4_SCAN_STEP_MM
        for _ in range(K4_BISECTION_STEPS):
            mid = (lo + hi) / 2.0
            if volume(vec, mid) > V_STATIC_MIN_MM3:
                hi = mid
            else:
                lo = mid
        play[name] = lo
    return _Play(play, (), tuple(saturated))


def _datum(context: AuditContext, bodies: Sequence["LoadedPart"]) -> Optional[str]:
    keys = {p.part_key for p in bodies}
    candidates: List[Optional[str]] = [context.datum_root]
    candidates.extend(s.part for s in context.assembly_sequence if s.step == 1 and s.insert_dir == ZERO_INSERT)
    for key in candidates:
        if key is not None and key in keys:
            return key
    # 理由: datum も組立順序の基準部品も無いと、筐体そのものが「何にも保持されていない部品」として大きなガタを出すので、#5 の K9-graph の主成分と同じく体積が最大の部品を基準にする
    return max(bodies, key=lambda p: (p.volume_mm3, p.part_key)).part_key if bodies else None


def _fastened(context: AuditContext) -> Set[str]:
    held: Set[str] = set()
    for fastener in context.fasteners:
        group = {fastener.target_part, *fastener.through_parts}
        # 理由: 締結先だけでほかの部品を通らない締結（部品に付いたつまみねじなど）は、その部品をどこにも固定しない（仕様書 §2-5 (2) の追従締結）
        if len(group) >= 2:
            held |= group
    return held


def _k4_references(context: AuditContext) -> Dict[str, Set[str]]:
    refs: Dict[str, Set[str]] = {}

    def add(key: Optional[str], source: str) -> None:
        if key is not None:
            refs.setdefault(key, set()).add(source)

    add(context.datum_root, "datum_root")
    for step in context.assembly_sequence:
        if step.step == 1 and step.insert_dir == ZERO_INSERT:
            add(step.part, "assembly_sequence")
    for fastener in context.fasteners:
        for key in (fastener.fastener_part, fastener.target_part, *fastener.through_parts):
            add(key, f"fasteners.{fastener.id}")
    for joint in context.joints:
        for key in (joint.child, *joint.moving_parts):
            add(key, f"joints.{joint.id}")
    for allowance in context.overlap_ok:
        for key in allowance.parts:
            add(key, "overlap_ok")
    for key, cfg in context.parts.items():
        if cfg.alignment_critical or cfg.free_dirs:
            add(key, f"parts.{key}")
    return refs


def _k4_finding(part: "LoadedPart", critical: bool, result: _Play, free_dirs: Sequence[str],
                barriers: Sequence["LoadedPart"]) -> Optional[CheckFinding]:
    axes = {axis: result.play_mm.get(f"+{axis}", 0.0) + result.play_mm.get(f"-{axis}", 0.0) for axis in "xyz"}
    worst = max("xyz", key=lambda a: (axes[a], -"xyz".index(a)))
    delta_max = axes[worst]
    if delta_max <= K4_PLAY_MAX_MM + BOUNDARY_EPS:
        return None
    moving = ", ".join(f"{name} {result.play_mm[name]:.2f} mm" for name, _ in SEARCH_DIRECTIONS
                       if name in result.play_mm and name[1] == worst)
    return CheckFinding(
        id="K4",
        severity="blocker" if critical else "advisory",
        parts=(part.part_key,),
        measured={
            "play_mm": {name: _f(value) for name, value in result.play_mm.items()},
            "delta_x_mm": _f(axes["x"]),
            "delta_y_mm": _f(axes["y"]),
            "delta_z_mm": _f(axes["z"]),
            "delta_max_mm": _f(delta_max),
            "max_axis": worst,
            "alignment_critical": critical,
            "initial_interference_dirs": list(result.initial_interference_dirs),
            "free_dirs_excluded": [name for name, _ in SEARCH_DIRECTIONS if name in free_dirs],
            "saturated_dirs": list(result.saturated_dirs),
            "saturated_at_20mm": bool(result.saturated_dirs),
            "barrier_parts": sorted(q.part_key for q in barriers),
        },
        rule={
            "source": K4_SOURCE,
            "limit": (
                f"total play along each axis <= {K4_PLAY_MAX_MM} mm (blocker when alignment_critical, advisory "
                f"otherwise; free_dirs are not searched; search up to {K4_SCAN_MAX_MM} mm)"
            ),
        },
        suggested_action=(
            f"{part.part_key!r} can move {delta_max:.2f} mm along {worst} ({moving}) without touching anything: hold it "
            f"with a rib, slot, boss or fastener so that the total play stays within {K4_PLAY_MAX_MM} mm, or list the "
            "direction in free_dirs if it is meant to be open."
        ),
        location_mm=_pt(_center(_part_box(part))),
    )


def check_k4(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    fasteners = _fastener_keys(context)
    bodies = _bodies(assembly, context, fasteners)
    if len(bodies) <= 1:
        return []
    refs = _k4_references(context)
    missing = {key: refs[key] for key in _not_loaded(assembly, context, refs)}
    datum = _datum(context, bodies)
    held = _fastened(context)
    for joint in context.joints:
        held.update((joint.child, *joint.moving_parts))
    allowances = _allowances(context)
    invalid: Dict[str, Tuple[str, Set[str]]] = {}
    findings: List[CheckFinding] = []
    for part in bodies:
        key = part.part_key
        if key == datum or key in held:
            continue
        if not part.manifold_valid:
            _add_invalid(invalid, part, key)
            continue
        skip = {key}
        skip.update(q for pair in allowances for q in pair if key in pair)
        skip.update(
            f.fastener_part for f in context.fasteners
            if f.fastener_part is not None and f.target_part == key and not f.through_parts
        )
        lo, hi = _part_box(part)
        region = (tuple(c - K4_SCAN_MAX_MM for c in lo), tuple(c + K4_SCAN_MAX_MM for c in hi))
        barriers = [
            q for q in assembly.parts
            if q.part_key not in skip and not context.part_config(q.part_key).is_reference
            and _overlaps(region, _part_box(q))
        ]
        broken = [q for q in barriers if not q.manifold_valid]
        if broken:
            for q in broken:
                _add_invalid(invalid, q, key)
            continue
        cfg = context.part_config(key)
        finding = _k4_finding(part, cfg.alignment_critical, _k4_play(part, barriers, cfg.free_dirs), cfg.free_dirs,
                              barriers)
        if finding is not None:
            findings.append(finding)
    limit = f"translational play <= {K4_PLAY_MAX_MM} mm"
    return (
        _unverified("K4", K4_SOURCE, limit, "referenced_by", missing, {})
        + _unverified("K4", K4_SOURCE, limit, "target_parts", {}, invalid)
        + findings
    )


class _Pose(NamedTuple):
    matrix: Matrix
    travel_mm: float
    angle_deg: Optional[float]


class _Hit(NamedTuple):
    volume: float
    pose: _Pose


def _k5_poses(part: "LoadedPart", step: AssemblyStep, span: float) -> List[_Pose]:
    d = step.insert_dir
    n = max(K5_MIN_PATH_SAMPLES, math.ceil(span / K5_PATH_STEP_MAX_MM - STEP_COUNT_EPS))
    retreats = [K5_FINAL_RETREAT_MM + (span - K5_FINAL_RETREAT_MM) * (n - i) / n for i in range(n + 1)]
    twist = step.twist_deg
    if twist == 0.0:
        return [_Pose(_shifted(_identity(), (-u * d[0], -u * d[1], -u * d[2])), u, None) for u in retreats]
    origin = step.twist_origin_mm if step.twist_origin_mm is not None else _center(_part_box(part))
    axis = step.twist_axis if step.twist_axis is not None else d
    turned = _rotation_3x4(origin, axis, twist)
    poses = [_Pose(_shifted(turned, (-u * d[0], -u * d[1], -u * d[2])), u, twist) for u in retreats]
    m = max(K5_MIN_TWIST_STEPS, math.ceil(abs(twist) / K5_TWIST_STEP_MAX_DEG - STEP_COUNT_EPS))
    poses.extend(_Pose(_rotation_3x4(origin, axis, twist * (1.0 - j / m)), 0.0, twist * (1.0 - j / m)) for j in range(m))
    return poses


def _path_hits(part: "LoadedPart", poses: Sequence[_Pose], others: Sequence["LoadedPart"]) -> Dict[str, _Hit]:
    own = _part_box(part)
    worst: Dict[str, _Hit] = {}
    for pose in poses:
        box = _box_after(own, pose.matrix)
        near = [q for q in others if _overlaps(box, _part_box(q))]
        if not near:
            continue
        solid = part.manifold.transform(pose.matrix)
        for q in near:
            volume = float((solid ^ q.manifold).volume())
            if volume > worst.get(q.part_key, _Hit(0.0, pose)).volume:
                worst[q.part_key] = _Hit(volume, pose)
    return worst


def _swept_box(part: "LoadedPart", poses: Sequence[_Pose]) -> Box3:
    own = _part_box(part)
    return _union_box(_box_after(own, pose.matrix) for pose in poses)


def _path_findings(
    context: AuditContext, step: AssemblyStep, part: "LoadedPart", hits: Mapping[str, _Hit],
    others: Mapping[str, "LoadedPart"], span: float, check: str,
) -> List[CheckFinding]:
    allowances = _allowances(context)
    findings: List[CheckFinding] = []
    for q_key in sorted(hits):
        hit = hits[q_key]
        pair = _key(part.part_key, q_key)
        allowance = allowances.get(pair)
        if allowance is not None and (allowance.max_volume_mm3 is None or hit.volume <= allowance.max_volume_mm3):
            continue
        thread = _thread_limit(context, pair)
        if (thread > 0.0 and hit.volume <= thread) or hit.volume <= V_SWEEP_MIN_MM3:
            continue
        location = _centroid(part.manifold.transform(hit.pose.matrix) ^ others[q_key].manifold)
        d = [_f(c) for c in step.insert_dir]
        turning = hit.pose.angle_deg is not None and hit.pose.travel_mm == 0.0
        if check == "service_removal":
            action = (
                f"The service cover {part.part_key!r} cannot be taken off back along its insert_dir {d}: it hits "
                f"{q_key!r}. Open the path, change the direction, or remove {q_key!r} with it (list its screws in "
                "fastener_ids)."
            )
        elif turning:
            action = (
                f"{part.part_key!r} (step {step.step}) hits {q_key!r} while it is turned from {step.twist_deg:g} deg to "
                f"its locked angle: widen the groove the lug turns in, or make the lug smaller, with a clearance."
            )
        else:
            action = (
                f"{part.part_key!r} (step {step.step}) hits {q_key!r} on its way in along insert_dir {d}: put it in "
                f"before {q_key!r}, change the insertion direction, or open a path for it."
            )
        measured: Dict[str, object] = {
            "check": check,
            "step": step.step,
            "part": part.part_key,
            "colliding_part": q_key,
            "intersection_volume_mm3": _f(hit.volume),
            "insert_dir": d,
            "travel_mm": _f(hit.pose.travel_mm),
            "twist_angle_deg": _f(hit.pose.angle_deg) if hit.pose.angle_deg is not None else None,
            "span_mm": _f(span),
        }
        if allowance is not None:
            measured["overlap_ok_max_volume_mm3"] = allowance.max_volume_mm3
        if thread > 0.0:
            measured["thread_engagement_max_volume_mm3"] = _f(thread)
        findings.append(CheckFinding(
            id="K5",
            severity="blocker",
            parts=_parts(part.part_key, q_key),
            measured=measured,
            rule={
                "source": K5_SOURCE,
                "limit": (
                    f"intersection along the insertion / removal path <= {V_SWEEP_MIN_MM3} mm^3 (overlap_ok and "
                    "thread engagement excepted)"
                ),
            },
            suggested_action=action,
            location_mm=location,
        ))
    return findings


def _sequence_findings(context: AuditContext, bodies: Sequence[str]) -> List[CheckFinding]:
    seq = context.assembly_sequence
    if not seq:
        if len(bodies) < 2:
            return []
        return [CheckFinding(
            id="K5",
            severity="blocker",
            parts=tuple(bodies),
            measured={
                "check": "sequence_missing",
                "assembly_sequence_declared": context.assembly_sequence_declared,
                "parts_to_assemble": list(bodies),
            },
            rule={"source": K5_SOURCE, "limit": "an assembly of 2 or more parts needs an assembly_sequence"},
            suggested_action=(
                "Write assembly_sequence: the order the parts go in, the direction each one moves into place "
                "(insert_dir), and which panel is the service cover. Check that a box of tabs and slots can be closed."
            ),
        )]
    names = [s.part for s in seq]
    duplicates = sorted({k for k in names if names.count(k) > 1})
    steps = [s.step for s in seq]
    non_ascending = [b for a, b in zip(steps, steps[1:]) if b <= a]
    omitted = sorted(set(bodies) - set(names))
    if not (duplicates or non_ascending or omitted):
        return []
    return [CheckFinding(
        id="K5",
        severity="blocker",
        parts=tuple(sorted(set(duplicates) | set(omitted))),
        measured={
            "check": "sequence_order",
            "parts_not_in_sequence": omitted,
            "duplicate_parts": duplicates,
            "non_ascending_steps": non_ascending,
        },
        rule={
            "source": K5_SOURCE,
            "limit": "every part except fasteners and references appears once, with steps in ascending order",
        },
        suggested_action=(
            "Put every part (except screws and reference objects) in assembly_sequence exactly once, numbered in "
            "the order they go in."
        ),
    )]


def _fastener_parts_of(context: AuditContext, ids: Sequence[str]) -> List[str]:
    by_id = {f.id: f for f in context.fasteners}
    return [by_id[i].fastener_part for i in ids if i in by_id and by_id[i].fastener_part is not None]


def check_k5(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    fasteners = _fastener_keys(context)
    bodies = [p.part_key for p in _bodies(assembly, context, fasteners)]
    findings = _sequence_findings(context, bodies)
    seq = context.assembly_sequence
    if not seq:
        return findings
    declared_ids = {f.id for f in context.fasteners}
    unknown_ids = sorted({i for s in seq for i in s.fastener_ids if i not in declared_ids})
    refs: Dict[str, Set[str]] = {}
    for s in seq:
        for key in (s.part, *_fastener_parts_of(context, s.fastener_ids)):
            refs.setdefault(key, set()).add(s.part)
    missing = {key: refs[key] for key in _not_loaded(assembly, context, refs)}
    invalid: Dict[str, Tuple[str, Set[str]]] = {}
    order = [s for _, s in sorted(enumerate(seq), key=lambda t: (t[1].step, t[0]))]
    stepped = {s.part for s in seq}
    placed: Dict[str, "LoadedPart"] = {}
    path: List[CheckFinding] = []
    for step in order:
        if step.part in placed or context.part_config(step.part).is_reference or step.part not in assembly.part_map:
            continue
        part = assembly.part_map[step.part]
        if step.insert_dir != ZERO_INSERT:
            if not part.manifold_valid:
                _add_invalid(invalid, part, step.part)
            else:
                path.extend(_check_path(context, step, part, placed, invalid, "insertion_path"))
        placed[step.part] = part
        for key in _fastener_parts_of(context, step.fastener_ids):
            if key not in placed and key not in stepped and key in assembly.part_map:
                if not context.part_config(key).is_reference:
                    placed[key] = assembly.part_map[key]
    if context.requires_service_cover:
        path.extend(_check_covers(context, order, placed, invalid))
    findings.extend(_unverified("K5", K5_SOURCE, "insertion and removal paths", "sequence_parts", missing, invalid))
    if unknown_ids:
        findings.append(CheckFinding(
            id="K5",
            severity="unverified",
            parts=(),
            measured={"reason": "fastener_ids_not_declared", "fastener_ids": unknown_ids},
            rule={"source": K5_SOURCE, "limit": "fastener_ids in assembly_sequence name fasteners declared in fasteners"},
            suggested_action="Declare these fasteners in fasteners (or fix the ids in assembly_sequence) and re-run.",
        ))
    return findings + path


def _check_path(
    context: AuditContext, step: AssemblyStep, part: "LoadedPart", placed: Mapping[str, "LoadedPart"],
    invalid: Dict[str, Tuple[str, Set[str]]], check: str, skip: Iterable[str] = (),
) -> List[CheckFinding]:
    skipped = set(skip) | {part.part_key}
    others = [q for k, q in sorted(placed.items()) if k not in skipped]
    lo, hi = _union_box([_part_box(q) for q in others] + [_part_box(part)])
    span = math.dist(lo, hi) + K5_SPAN_MARGIN_MM
    poses = _k5_poses(part, step, span)
    swept = _swept_box(part, poses)
    valid: List["LoadedPart"] = []
    broken = False
    for q in others:
        if not _overlaps(swept, _part_box(q)):
            continue
        if not q.manifold_valid:
            _add_invalid(invalid, q, part.part_key)
            broken = True
            continue
        valid.append(q)
    if broken or not valid:
        return []
    hits = _path_hits(part, poses, valid)
    return _path_findings(context, step, part, hits, {q.part_key: q for q in valid}, span, check)


def _check_covers(
    context: AuditContext, order: Sequence[AssemblyStep], placed: Mapping[str, "LoadedPart"],
    invalid: Dict[str, Tuple[str, Set[str]]],
) -> List[CheckFinding]:
    seen: Set[str] = set()
    covers: List[AssemblyStep] = []
    for step in order:
        if step.service_cover and step.part not in seen:
            seen.add(step.part)
            covers.append(step)
    if not covers:
        return [CheckFinding(
            id="K5",
            severity="blocker",
            parts=(),
            measured={"check": "service_cover_missing", "requires_service_cover": True},
            rule={"source": K5_SOURCE, "limit": "an assembly that needs service has a step with service_cover: true"},
            suggested_action=(
                "Mark the panel that is opened for service or battery change with service_cover: true in "
                "assembly_sequence (or set requires_service_cover: false if the product is never opened)."
            ),
        )]
    findings: List[CheckFinding] = []
    keys = list(placed)
    for step in covers:
        part = placed.get(step.part)
        if part is None or not part.manifold_valid:
            continue
        # 理由: カバーより前に入った部品との交差は、挿入の検査が同じ姿勢で調べ済みなので、同じ組の Blocker を 2 回出さないように、後から入った部品とだけ調べる
        earlier = set(keys[:keys.index(step.part)])
        if step.insert_dir == ZERO_INSERT:
            findings.append(CheckFinding(
                id="K5",
                severity="unverified",
                parts=(step.part,),
                measured={"reason": "service_cover_without_insert_dir", "step": step.step},
                rule={"source": K5_SOURCE, "limit": "a service cover is removed back along its insert_dir"},
                suggested_action=(
                    f"Give the service cover {step.part!r} an insert_dir (it is the base of the sequence now), or mark "
                    "another panel as the service cover."
                ),
            ))
            continue
        screws = set(_fastener_parts_of(context, step.fastener_ids))
        screws.update(
            f.fastener_part for f in context.fasteners
            if f.fastener_part is not None and (f.target_part == step.part or step.part in f.through_parts)
        )
        findings.extend(_check_path(context, step, part, placed, invalid, "service_removal", skip=screws | earlier))
    return findings


def _samples(lo: float, hi: float, step: float, minimum: int) -> List[float]:
    if hi <= lo:
        return [lo]
    n = max(minimum, math.ceil((hi - lo) / step - STEP_COUNT_EPS))
    return [lo + (hi - lo) * i / n for i in range(n + 1)]


def _max_radius(parts: Sequence["LoadedPart"], origin: Vec3, axis: Vec3) -> float:
    import numpy as np

    a = np.asarray(_unit(axis), dtype=np.float64)
    o = np.asarray(origin, dtype=np.float64)
    radius = 0.0
    for part in parts:
        verts = np.asarray(part.manifold.to_mesh().vert_properties, dtype=np.float64)[:, :3] - o
        if len(verts) == 0:
            continue
        perp = verts - np.outer(verts @ a, a)
        radius = max(radius, float(np.sqrt(np.einsum("ij,ij->i", perp, perp)).max()))
    return radius


def _angle_step(radius: float) -> float:
    if radius <= K10_ZERO_RADIUS_MM:
        return K10_ANGLE_STEP_MAX_DEG
    return max(K10_ANGLE_STEP_MIN_DEG, min(K10_ANGLE_STEP_MAX_DEG, math.degrees(K10_ARC_STEP_MM / radius)))


def _k10_poses(joint: Joint, moving: Sequence["LoadedPart"]) -> Tuple[List[_Pose], Optional[float]]:
    origin, axis = joint.origin_mm, joint.axis
    assert origin is not None and axis is not None
    u = _unit(axis)
    step_deg: Optional[float] = None
    angles: List[Optional[float]] = [None]
    if joint.kind in ROTATING_JOINT_KINDS and joint.range_deg is not None:
        step_deg = _angle_step(_max_radius(moving, origin, axis))
        angles = list(_samples(joint.range_deg[0], joint.range_deg[1], step_deg, 1))
    shifts: List[Optional[float]] = [None]
    if joint.kind in SLIDING_JOINT_KINDS and joint.range_mm is not None:
        shifts = list(_samples(joint.range_mm[0], joint.range_mm[1], K10_LINEAR_STEP_MAX_MM, K10_MIN_LINEAR_STEPS))
    poses: List[_Pose] = []
    for angle in angles:
        turned = _rotation_3x4(origin, u, angle) if angle is not None else _identity()
        for shift in shifts:
            s = shift if shift is not None else 0.0
            poses.append(_Pose(_shifted(turned, (s * u[0], s * u[1], s * u[2])), s if shift is not None else 0.0,
                               angle))
    return poses, step_deg


def _motion_undefined(joint: Joint) -> List[str]:
    absent = [name for name in ("origin_mm", "axis") if getattr(joint, name) is None]
    if joint.kind == "revolute" and joint.range_deg is None:
        absent.append("range_deg")
    elif joint.kind == "linear" and joint.range_mm is None:
        absent.append("range_mm")
    elif joint.kind == "cylindrical" and joint.range_deg is None and joint.range_mm is None:
        absent.append("range_deg or range_mm")
    return absent


def _clearance_limit(context: AuditContext, pair: Tuple[str, str]) -> Tuple[float, str]:
    declared = [(kc.min_mm, kc.id) for kc in context.kcs if kc.min_mm is not None and _key(*kc.parts) == pair]
    if declared:
        value, kc_id = max(declared)
        return value, f"kcs.{kc_id}"
    return context.fab_overrides.sweep_clearance_min_mm, "fab_overrides.sweep_clearance_min_mm"


class _PairState:
    def __init__(self, moving: "LoadedPart", stationary: "LoadedPart", limit: float, limit_source: str,
                 contact: bool) -> None:
        self.moving = moving
        self.stationary = stationary
        self.limit = limit
        self.limit_source = limit_source
        self.contact = contact
        self.hit: Optional[_Hit] = None
        self.gap: Optional[Tuple[float, _Pose]] = None

    @property
    def interferes(self) -> bool:
        return self.hit is not None and self.hit.volume > V_SWEEP_MIN_MM3


def _sweep_pairs(poses: Sequence[_Pose], pairs: Sequence[_PairState]) -> None:
    for pose in poses:
        solids: Dict[str, Any] = {}
        for state in pairs:
            m, q = state.moving, state.stationary
            box = _box_after(_part_box(m), pose.matrix)
            q_box = _part_box(q)
            touching = _overlaps(box, q_box)
            wants_gap = not state.contact and not state.interferes and _box_gap(box, q_box) < state.limit
            if not touching and not wants_gap:
                continue
            if m.part_key not in solids:
                solids[m.part_key] = m.manifold.transform(pose.matrix)
            solid = solids[m.part_key]
            if touching:
                volume = float((solid ^ q.manifold).volume())
                if state.hit is None or volume > state.hit.volume:
                    state.hit = _Hit(volume, pose)
            if wants_gap and not state.interferes:
                gap = float(solid.min_gap(q.manifold, state.limit))
                if state.gap is None or gap < state.gap[0]:
                    state.gap = (gap, pose)


def _k10_findings(context: AuditContext, joint: Joint, poses: Sequence[_Pose], step_deg: Optional[float],
                  pairs: Sequence[_PairState]) -> List[CheckFinding]:
    allowances = _allowances(context)
    findings: List[CheckFinding] = []
    slides = joint.kind in SLIDING_JOINT_KINDS and joint.range_mm is not None
    common = {"joint_id": joint.id, "joint_kind": joint.kind, "sample_count": len(poses),
              "angle_step_deg": _f(step_deg) if step_deg is not None else None}
    for state in pairs:
        m, q = state.moving, state.stationary
        pair = _key(m.part_key, q.part_key)
        if state.interferes:
            assert state.hit is not None
            allowance = allowances.get(pair)
            if allowance is not None and (
                allowance.max_volume_mm3 is None or state.hit.volume <= allowance.max_volume_mm3
            ):
                continue
            pose = state.hit.pose
            measured: Dict[str, object] = {
                **common,
                "moving_part": m.part_key,
                "stationary_part": q.part_key,
                "max_intersection_volume_mm3": _f(state.hit.volume),
                "critical_angle_deg": _f(pose.angle_deg) if pose.angle_deg is not None else None,
                "critical_position_mm": _f(pose.travel_mm) if slides else None,
                "contact_pair": state.contact,
            }
            if allowance is not None:
                measured["overlap_ok_max_volume_mm3"] = allowance.max_volume_mm3
            findings.append(CheckFinding(
                id="K10-sweep",
                severity="blocker",
                parts=pair,
                measured=measured,
                rule={
                    "source": K10_SWEEP_SOURCE,
                    "limit": (
                        f"intersection of the moving parts with any stationary part over the joint range <= "
                        f"{V_SWEEP_MIN_MM3} mm^3 (driven_rigid pairs and overlap_ok excepted)"
                    ),
                },
                suggested_action=(
                    f"{m.part_key!r} runs into {q.part_key!r} when joint {joint.id!r} moves: move or shorten the part "
                    "that sticks out (bolt heads count), or limit the range of the joint."
                ),
                location_mm=_centroid(m.manifold.transform(pose.matrix) ^ q.manifold),
            ))
            continue
        if state.gap is None or state.gap[0] >= state.limit - DISTANCE_EPS_MM:
            continue
        gap, pose = state.gap
        findings.append(CheckFinding(
            id="K10-sweep",
            severity="advisory",
            parts=pair,
            measured={
                **common,
                "moving_part": m.part_key,
                "stationary_part": q.part_key,
                "min_clearance_mm": _f(gap),
                "limit_mm": _f(state.limit),
                "limit_source": state.limit_source,
                "critical_angle_deg": _f(pose.angle_deg) if pose.angle_deg is not None else None,
                "critical_position_mm": _f(pose.travel_mm) if slides else None,
            },
            rule={
                "source": K10_SWEEP_SOURCE,
                "limit": f"clearance between moving and stationary parts over the joint range >= {state.limit:g} mm",
            },
            suggested_action=(
                f"{m.part_key!r} passes only {gap:.2f} mm from {q.part_key!r} when joint {joint.id!r} moves: open the "
                f"gap to at least {state.limit:g} mm, or declare the pair in excluded_contact_pairs if they are meant "
                "to touch."
            ),
            location_mm=_gap_location(m.manifold.transform(pose.matrix), q, gap),
        ))
    return findings


def check_k10_sweep(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    if not context.joints_declared:
        return [CheckFinding(
            id="K10-sweep",
            severity="unverified",
            parts=(),
            measured={"reason": "joints_not_declared"},
            rule={"source": K10_SWEEP_SOURCE, "limit": "moving joints must be declared to sweep them"},
            suggested_action=(
                "Declare the moving joints (revolute, linear, cylindrical) with origin_mm, axis and range in joints "
                "(or joints: [] if nothing moves), then re-run."
            ),
        )]
    joints = sorted((j for j in context.joints if j.kind in SWEEP_JOINT_KINDS), key=lambda j: j.id)
    driven = {_key(j.child, j.parent) for j in context.joints if j.kind == "driven_rigid"}
    undefined: Dict[str, List[str]] = {}
    missing: Dict[str, Set[str]] = {}
    invalid: Dict[str, Tuple[str, Set[str]]] = {}
    work: List[Tuple[Joint, List[_Pose], Optional[float], List[_PairState]]] = []
    for joint in joints:
        absent = _motion_undefined(joint)
        if absent:
            undefined[joint.id] = absent
            continue
        named = _not_loaded(assembly, context, (joint.parent, joint.child, *joint.moving_parts))
        if named:
            for key in named:
                missing.setdefault(key, set()).add(joint.id)
            continue
        moving = tuple(
            assembly.part_map[k] for k in dict.fromkeys(joint.moving_parts) if not context.part_config(k).is_reference
        )
        broken = [p for p in moving if not p.manifold_valid]
        if broken:
            for p in broken:
                _add_invalid(invalid, p, joint.id)
            continue
        if not moving:
            undefined[joint.id] = ["moving_parts"]
            continue
        moving_keys = {p.part_key for p in moving}
        stationary = tuple(
            p for p in assembly.parts if p.part_key not in moving_keys and not context.part_config(p.part_key).is_reference
        )
        poses, step_deg = _k10_poses(joint, moving)
        contacts = {_key(joint.child, joint.parent), *(_key(*pair) for pair in joint.excluded_contact_pairs)}
        pairs: List[_PairState] = []
        bad = False
        for m in moving:
            swept = _swept_box(m, poses)
            for q in stationary:
                pair = _key(m.part_key, q.part_key)
                if pair in driven:
                    continue
                limit, source = _clearance_limit(context, pair)
                if _box_gap(swept, _part_box(q)) > limit + K10_PRUNE_MARGIN_MM:
                    continue
                if not q.manifold_valid:
                    _add_invalid(invalid, q, joint.id)
                    bad = True
                    continue
                pairs.append(_PairState(m, q, limit, source, pair in contacts))
        if not bad and pairs:
            work.append((joint, poses, step_deg, pairs))
    findings = _unverified(
        "K10-sweep", K10_SWEEP_SOURCE, "intersection and clearance over the joint range", "joint_ids", missing, invalid
    )
    if undefined:
        findings.append(CheckFinding(
            id="K10-sweep",
            severity="unverified",
            parts=_parts(*(k for j in joints if j.id in undefined for k in (j.parent, j.child))),
            measured={
                "reason": "joint_motion_undefined",
                "joint_ids": sorted(undefined),
                "missing_fields": {jid: undefined[jid] for jid in sorted(undefined)},
            },
            rule={"source": K10_SWEEP_SOURCE, "limit": "a moving joint needs origin_mm, axis and its range"},
            suggested_action=(
                "Give origin_mm, axis and range_deg (revolute) / range_mm (linear) / either (cylindrical) for these "
                "joints so that their motion can be swept."
            ),
        ))
    for joint, poses, step_deg, pairs in work:
        _sweep_pairs(poses, pairs)
        findings.extend(_k10_findings(context, joint, poses, step_deg, pairs))
    return findings
