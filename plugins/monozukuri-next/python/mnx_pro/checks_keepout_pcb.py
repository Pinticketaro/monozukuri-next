from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from mnx_core.audit_manifest import (
    DEFAULT_KEEPOUT_DIRECTION,
    DEFAULT_MAX_WALL_RECESS_MM,
    PARALLEL_DOT_LIMIT,
    AuditContext,
    Keepout,
)
from mnx_core.checks_report import CheckFinding

from .checks_function_fastener_rot import RULE_DOC, _f, _parts, _pt

if TYPE_CHECKING:
    from mnx_core.geometry_io import LoadedAssembly, LoadedPart

__all__ = ["check_k2", "check_k2_io", "check_k6"]

Vec3 = Tuple[float, float, float]
Box3 = Tuple[Vec3, Vec3]
Basis = Tuple[Vec3, Vec3, Vec3]

K2_SOURCE = f"{RULE_DOC}#K2"
K2_IO_SOURCE = f"{RULE_DOC}#K2-io"
K6_SOURCE = f"{RULE_DOC}#K6"
K2_KINDS: Tuple[str, ...] = ("cots_max", "wire_bend", "wire_slack_bay", "tool_access")
IO_PLUG = "io_plug"

# 理由: mnx_core.checks_core の V_STATIC_MIN_MM3 と同じ値（仕様書 §2-3 (4)・§2-7 (2)）。checks_core は import のときに CAD ライブラリを読み込むので、CAD ライブラリ無しで import できるようここで持つ
V_STATIC_MIN_MM3 = 1e-3
# 理由: mnx_core.checks_core の DISTANCE_EPS_MM と同じ値。float32 の頂点の丸めで、1.5 mm ちょうどのすきまが手前の区分に落ちないための幅
DISTANCE_EPS_MM = 1e-4
UP_HELPER: Vec3 = (0.0, 0.0, 1.0)
UP_HELPER_FALLBACK: Vec3 = (0.0, 1.0, 0.0)
# 理由: 仕様書 Z10。オーバーモールドの本体を、アセンブリの合成 AABB の対角長からさらに 20 mm 伸ばし、どの向きでも外装の外まで届かせる
IO_PLUG_REACH_MARGIN_MM = 20.0
DEFAULT_BOARD_BOTTOM_NORMAL: Vec3 = (0.0, 0.0, -1.0)
# 理由: 仕様書 §2-7 (2)。THT のスラブを作る写しの刻み幅の上限。基板厚の半分以下にもして、隣り合う写しが必ず重なり、すき間の無い板になるようにする
THT_STEP_MAX_MM = 0.25
THT_STEP_THICKNESS_RATIO = 0.5
# 理由: 仕様書 Z13・§2-7 (2)。基板の裏面に接するだけの部品を THT の足と数えないよう、裏面から差し引く幅
THT_CONTACT_MARGIN_MM = 0.05
# 理由: 仕様書 Z13。低圧の二次回路で、基板のたわみとはんだの突出の公差を見込んだ、絶縁の無い導電筐体までの最小空間距離
CONDUCTIVE_CLEARANCE_MIN_MM = 1.5
# 理由: 仕様書 §2-7 (3)。min_gap の探索の上限。判定の 1.5 mm より遠い相手は、どこまで遠くても同じ合格になる
CONDUCTIVE_GAP_SEARCH_MM = 5.0
# 理由: tht_lead_mm が刻み幅のちょうど整数倍のとき、float の丸めで写しが 1 枚増えないための幅
STEP_COUNT_EPS = 1e-9

KEEPOUT_ACTIONS: Mapping[str, str] = {
    "cots_max": (
        "The datasheet maximum outline of {owner} (keepout {kid}) runs into {part}: move or cut {part} so that the "
        "largest size fits, not only the nominal one."
    ),
    "wire_bend": (
        "The bend space of the wire (keepout {kid}) runs into {part}: leave room for the minimum bend radius of the "
        "cable by moving {part} or turning the connector."
    ),
    "wire_slack_bay": (
        "The space for the spare wire length (keepout {kid}) runs into {part}: keep it free so that the cable can be "
        "folded in when the case is closed."
    ),
    "tool_access": (
        "The tool path (keepout {kid}) runs into {part}: a screwdriver, hex key or wrench cannot reach; move {part}, "
        "open an access hole, or turn the fastener."
    ),
    IO_PLUG: (
        "The plug for {iface} (keepout {kid}) runs into {part}: bring the receptacle face within {recess} mm of the "
        "outer surface, or open {part} to the overmold size of the plug ({w} x {h} mm)."
    ),
}


class _Plug(NamedTuple):
    recess_mm: float
    reach_mm: float
    overmold_w_mm: float
    overmold_h_mm: float


class _Shape(NamedTuple):
    frame: Tuple[Tuple[float, float, float, float], ...]
    boxes: Tuple[Box3, ...]
    cylinder: Optional[Tuple[float, float]]
    aabb: Box3
    plug: Optional[_Plug]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(v: Sequence[float]) -> Vec3:
    n = math.sqrt(_dot(v, v))
    return (v[0] / n, v[1] / n, v[2] / n)


def _basis(direction: Optional[Vec3], up_axis: Optional[Vec3]) -> Optional[Basis]:
    u = direction if direction is not None else DEFAULT_KEEPOUT_DIRECTION
    if up_axis is not None:
        if abs(_dot(u, up_axis)) > PARALLEL_DOT_LIMIT:
            return None
        ref = up_axis
    else:
        ref = UP_HELPER if abs(_dot(u, UP_HELPER)) <= PARALLEL_DOT_LIMIT else UP_HELPER_FALLBACK
    along = _dot(ref, u)
    e2 = _unit((ref[0] - along * u[0], ref[1] - along * u[1], ref[2] - along * u[2]))
    return _cross(e2, u), e2, u


def _frame(origin: Vec3, basis: Basis) -> Tuple[Tuple[float, float, float, float], ...]:
    e1, e2, u = basis
    return tuple((e1[i], e2[i], u[i], origin[i]) for i in range(3))


def _world_aabb(origin: Vec3, basis: Basis, lo: Vec3, hi: Vec3) -> Box3:
    e1, e2, u = basis
    corners = [
        tuple(origin[i] + x * e1[i] + y * e2[i] + z * u[i] for i in range(3))
        for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])
    ]
    return (
        (min(c[0] for c in corners), min(c[1] for c in corners), min(c[2] for c in corners)),
        (max(c[0] for c in corners), max(c[1] for c in corners), max(c[2] for c in corners)),
    )


def _diagonal(assembly: "LoadedAssembly") -> float:
    if not assembly.parts:
        return 0.0
    lo = [min(p.aabb_min_mm[i] for p in assembly.parts) for i in range(3)]
    hi = [max(p.aabb_max_mm[i] for p in assembly.parts) for i in range(3)]
    return math.sqrt(sum((hi[i] - lo[i]) ** 2 for i in range(3)))


def _keepout_shape(keepout: Keepout, span: float) -> Optional[_Shape]:
    if keepout.kind == IO_PLUG:
        basis = _basis(keepout.direction, keepout.up_axis)
        if basis is None or keepout.tongue_size_mm is None or keepout.overmold_size_mm is None:
            return None
        recess = keepout.max_wall_recess_mm if keepout.max_wall_recess_mm is not None else DEFAULT_MAX_WALL_RECESS_MM
        wt, ht, _ = keepout.tongue_size_mm
        wo, ho, lo_mold = keepout.overmold_size_mm
        reach = max(recess + lo_mold, span + IO_PLUG_REACH_MARGIN_MM)
        boxes: List[Box3] = []
        if recess > 0.0:
            boxes.append(((-wt / 2.0, -ht / 2.0, 0.0), (wt / 2.0, ht / 2.0, recess)))
        boxes.append(((-wo / 2.0, -ho / 2.0, recess), (wo / 2.0, ho / 2.0, reach)))
        aabb = _world_aabb(keepout.origin_mm, basis, (-wo / 2.0, -ho / 2.0, 0.0), (wo / 2.0, ho / 2.0, reach))
        return _Shape(_frame(keepout.origin_mm, basis), tuple(boxes), None, aabb, _Plug(recess, reach, wo, ho))
    if keepout.shape == "cylinder":
        basis = _basis(keepout.axis, None)
        if basis is None or keepout.diameter_mm is None or keepout.length_mm is None:
            return None
        r, length = keepout.diameter_mm / 2.0, keepout.length_mm
        aabb = _world_aabb(keepout.origin_mm, basis, (-r, -r, 0.0), (r, r, length))
        return _Shape(_frame(keepout.origin_mm, basis), (), (r, length), aabb, None)
    basis = _basis(keepout.direction, keepout.up_axis)
    if basis is None or keepout.size_mm is None:
        return None
    half: Vec3 = (keepout.size_mm[0] / 2.0, keepout.size_mm[1] / 2.0, keepout.size_mm[2] / 2.0)
    low: Vec3 = (-half[0], -half[1], -half[2])
    return _Shape(_frame(keepout.origin_mm, basis), ((low, half),), None,
                  _world_aabb(keepout.origin_mm, basis, low, half), None)


def _circle_segments(radius: float) -> int:
    from mnx_core.geometry_io import TESSELLATION_ANGULAR_RAD, TESSELLATION_TOL_MM

    by_angle = math.ceil(2.0 * math.pi / TESSELLATION_ANGULAR_RAD)
    by_chord = math.ceil(math.pi / math.acos(1.0 - TESSELLATION_TOL_MM / radius)) if radius > TESSELLATION_TOL_MM else 3
    return max(3, by_angle, by_chord)


def _shape_solid(m: Any, shape: _Shape) -> Any:
    pieces = [
        m.Manifold.cube([hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]]).translate(list(lo)) for lo, hi in shape.boxes
    ]
    if shape.cylinder is not None:
        r, length = shape.cylinder
        pieces.append(m.Manifold.cylinder(length, r, r, _circle_segments(r)))
    local = m.Manifold.batch_boolean(pieces, m.OpType.Add)
    return local.transform([list(row) for row in shape.frame])


def _part_box(part: "LoadedPart") -> Box3:
    return tuple(part.aabb_min_mm), tuple(part.aabb_max_mm)


def _overlaps(a: Box3, b: Box3) -> bool:
    return all(a[0][i] <= b[1][i] and b[0][i] <= a[1][i] for i in range(3))


def _box_gap(a: Box3, b: Box3) -> float:
    return math.sqrt(sum(max(a[0][i] - b[1][i], b[0][i] - a[1][i], 0.0) ** 2 for i in range(3)))


def _not_loaded(assembly: "LoadedAssembly", context: AuditContext, keys: Iterable[Optional[str]]) -> List[str]:
    return sorted(
        {k for k in keys if k is not None and k not in assembly.part_map and not context.part_config(k).is_reference}
    )


def _others(assembly: "LoadedAssembly", context: AuditContext, skip: Set[Optional[str]]) -> List["LoadedPart"]:
    return sorted(
        (p for p in assembly.parts if p.part_key not in skip and not context.part_config(p.part_key).is_reference),
        key=lambda p: p.part_key,
    )


def _centroid(solid: Any) -> Vec3:
    import numpy as np

    mesh = solid.to_mesh()
    verts = np.asarray(mesh.vert_properties, dtype=np.float64)[:, :3]
    tris = verts[np.asarray(mesh.tri_verts, dtype=np.int64)]
    six = np.einsum("ij,ij->i", tris[:, 0], np.cross(tris[:, 1], tris[:, 2]))
    return _pt((six[:, None] * tris.sum(axis=1)).sum(axis=0) / (4.0 * six.sum()))


def _common(solid: Any, part: "LoadedPart") -> Tuple[float, Optional[Vec3]]:
    inter = solid ^ part.manifold
    volume = float(inter.volume())
    if volume <= V_STATIC_MIN_MM3:
        return volume, None
    return volume, _centroid(inter)


def _unverified(
    check_id: str, source: str, limit: str, subject_key: str,
    missing: Mapping[str, Set[str]], invalid: Mapping[str, Tuple[str, Set[str]]], undefined: Sequence[str] = (),
) -> List[CheckFinding]:
    findings: List[CheckFinding] = []
    if missing:
        findings.append(CheckFinding(
            id=check_id,
            severity="unverified",
            parts=tuple(sorted(missing)),
            measured={
                "reason": "referenced_part_not_loaded",
                "missing_parts": sorted(missing),
                subject_key: sorted(set().union(*missing.values())),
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
                "manifold_status": {k: invalid[k][0] for k in sorted(invalid)},
                subject_key: sorted(set().union(*(s for _, s in invalid.values()))),
            },
            rule={"source": source, "limit": limit},
            suggested_action="Repair the mesh of these parts first (see K8-mesh); this check cannot run on them until then.",
        ))
    if undefined:
        findings.append(CheckFinding(
            id=check_id,
            severity="unverified",
            parts=(),
            measured={"reason": "keepout_shape_undefined", subject_key: sorted(undefined)},
            rule={"source": source, "limit": "up_axis must not be parallel to the keepout direction (default +z)"},
            suggested_action=(
                "Give these keepouts a direction, or an up_axis that is not parallel to it (a box without direction "
                "runs along +z), so that the keepout solid can be built."
            ),
        ))
    return findings


def _add_invalid(invalid: Dict[str, Tuple[str, Set[str]]], part: "LoadedPart", subject: str) -> None:
    invalid.setdefault(part.part_key, (part.manifold_status, set()))[1].add(subject)


def _keepout_finding(
    check_id: str, source: str, keepout: Keepout, shape: _Shape, part: "LoadedPart", volume: float,
    location: Optional[Vec3],
) -> CheckFinding:
    measured: Dict[str, object] = {
        "keepout_id": keepout.id,
        "keepout_kind": keepout.kind,
        "colliding_part": part.part_key,
        "intersection_volume_mm3": _f(volume),
    }
    fields: Dict[str, object] = {"kid": repr(keepout.id), "part": repr(part.part_key)}
    if shape.plug is not None:
        plug = shape.plug
        measured.update(
            interface_id=keepout.interface_id,
            max_wall_recess_mm=_f(plug.recess_mm),
            plug_reach_mm=_f(plug.reach_mm),
        )
        fields.update(
            iface=repr(keepout.interface_id or keepout.id), recess=f"{plug.recess_mm:g}",
            w=f"{plug.overmold_w_mm:g}", h=f"{plug.overmold_h_mm:g}",
        )
    else:
        fields["owner"] = repr(keepout.parent_part) if keepout.parent_part else "the purchased part"
    return CheckFinding(
        id=check_id,
        severity="blocker",
        parts=_parts(keepout.parent_part, part.part_key),
        measured=measured,
        rule={
            "source": source,
            "limit": (
                f"overlap of the keepout with any part <= {V_STATIC_MIN_MM3} mm^3 "
                "(parent_part, exclude_parts and is_reference parts excepted)"
            ),
        },
        suggested_action=KEEPOUT_ACTIONS[keepout.kind].format(**fields),
        location_mm=location,
    )


def _check_keepouts(
    assembly: "LoadedAssembly", context: AuditContext, check_id: str, source: str, keepouts: Sequence[Keepout]
) -> List[CheckFinding]:
    missing: Dict[str, Set[str]] = {}
    invalid: Dict[str, Tuple[str, Set[str]]] = {}
    undefined: List[str] = []
    hits: List[Tuple[Keepout, _Shape, "LoadedPart"]] = []
    span = _diagonal(assembly)
    for keepout in keepouts:
        named = (keepout.parent_part, *keepout.exclude_parts)
        absent = _not_loaded(assembly, context, named)
        if absent:
            for key in absent:
                missing.setdefault(key, set()).add(keepout.id)
            continue
        shape = _keepout_shape(keepout, span)
        if shape is None:
            undefined.append(keepout.id)
            continue
        for part in _others(assembly, context, set(named)):
            if not _overlaps(shape.aabb, _part_box(part)):
                continue
            if not part.manifold_valid:
                _add_invalid(invalid, part, keepout.id)
                continue
            hits.append((keepout, shape, part))
    findings = _unverified(
        check_id, source, "overlap of the keepout with any part", "keepout_ids", missing, invalid, undefined
    )
    if not hits:
        return findings
    import manifold3d

    solids: Dict[str, Any] = {}
    for keepout, shape, part in hits:
        if keepout.id not in solids:
            solids[keepout.id] = _shape_solid(manifold3d, shape)
        volume, location = _common(solids[keepout.id], part)
        if volume > V_STATIC_MIN_MM3:
            findings.append(_keepout_finding(check_id, source, keepout, shape, part, volume, location))
    return findings


def check_k2(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    keepouts = sorted((k for k in context.keepouts if k.kind != IO_PLUG), key=lambda k: k.id)
    if not keepouts:
        return [CheckFinding(
            id="K2",
            severity="unverified",
            parts=(),
            measured={"reason": "keepouts_not_declared", "keepout_kinds": list(K2_KINDS)},
            rule={"source": K2_SOURCE, "limit": f"keepouts of kind {', '.join(K2_KINDS)} must be declared to check them"},
            suggested_action=(
                "Declare keepouts in audit_manifest.json: the datasheet maximum outline of purchased parts (cots_max), "
                "wire bends and spare wire (wire_bend, wire_slack_bay) and tool paths (tool_access), then re-run."
            ),
        )]
    return _check_keepouts(assembly, context, "K2", K2_SOURCE, keepouts)


def check_k2_io(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    plugs = sorted((k for k in context.keepouts if k.kind == IO_PLUG), key=lambda k: k.id)
    if not plugs:
        return [CheckFinding(
            id="K2-io",
            severity="unverified",
            parts=(),
            measured={
                "reason": "io_plugs_not_declared",
                "external_interface_ids": sorted(e.id for e in context.external_interfaces),
            },
            rule={"source": K2_IO_SOURCE, "limit": "io_plug keepouts must be declared to check that plugs reach"},
            suggested_action=(
                "Declare an io_plug keepout for each external connector (receptacle face as origin_mm, direction, "
                "tongue_size_mm and overmold_size_mm), then re-run."
            ),
        )]
    return _check_keepouts(assembly, context, "K2-io", K2_IO_SOURCE, plugs)


def _swept_box(box: Box3, normal: Vec3, lead: float) -> Box3:
    moved = [tuple(box[j][i] + lead * normal[i] for i in range(3)) for j in (0, 1)]
    return (
        (min(box[0][0], moved[0][0]), min(box[0][1], moved[0][1]), min(box[0][2], moved[0][2])),
        (max(box[1][0], moved[1][0]), max(box[1][1], moved[1][1]), max(box[1][2], moved[1][2])),
    )


def _tht_slab(m: Any, board: "LoadedPart", normal: Vec3, lead: float) -> Tuple[Any, float]:
    import numpy as np

    verts = np.asarray(board.manifold.to_mesh().vert_properties, dtype=np.float64)[:, :3]
    depth = verts @ np.asarray(normal, dtype=np.float64)
    step = min(THT_STEP_MAX_MM, float(depth.max() - depth.min()) * THT_STEP_THICKNESS_RATIO)
    count = max(1, math.ceil(lead / step - STEP_COUNT_EPS))
    copies = [
        board.manifold.translate([min(i * step, lead) * c for c in normal]) for i in range(1, count + 1)
    ]
    swept = m.Manifold.batch_boolean(copies, m.OpType.Add)
    own = board.manifold + board.manifold.translate([THT_CONTACT_MARGIN_MM * c for c in normal])
    return swept - own, step


def _gap_location(body: Any, part: "LoadedPart", distance: float) -> Vec3:
    import types

    import numpy as np
    import trimesh
    from mnx_core.checks_core import _mesh_location

    mesh = body.to_mesh()
    surface = trimesh.Trimesh(
        vertices=np.asarray(mesh.vert_properties, dtype=np.float64)[:, :3],
        faces=np.asarray(mesh.tri_verts, dtype=np.int64),
        process=False,
    )
    return _mesh_location(types.SimpleNamespace(trimesh_mesh=surface), part, distance)


class _BoardPlan(NamedTuple):
    key: str
    board: "LoadedPart"
    normal: Vec3
    lead: float
    reach: float
    tht_hits: Tuple["LoadedPart", ...]
    near: Tuple["LoadedPart", ...]


def _k6_finding(plan: _BoardPlan, part: "LoadedPart", measured: Mapping[str, object], limit: str, action: str,
                location: Optional[Vec3]) -> CheckFinding:
    return CheckFinding(
        id="K6",
        severity="blocker",
        parts=_parts(plan.key, part.part_key),
        measured={"board": plan.key, **measured},
        rule={"source": K6_SOURCE, "limit": limit},
        suggested_action=action,
        location_mm=location,
    )


def _check_board(plan: _BoardPlan) -> List[CheckFinding]:
    import manifold3d

    findings: List[CheckFinding] = []
    slab, step = _tht_slab(manifold3d, plan.board, plan.normal, plan.reach) if plan.reach > 0.0 else (None, None)
    for part in plan.tht_hits:
        volume, location = _common(slab, part)
        if volume <= V_STATIC_MIN_MM3:
            continue
        findings.append(_k6_finding(
            plan, part,
            {
                "check": "tht_lead",
                "colliding_part": part.part_key,
                "intersection_volume_mm3": _f(volume),
                "tht_lead_mm": _f(plan.lead),
                "board_bottom_normal": [_f(c) for c in plan.normal],
                "step_mm": _f(step),
            },
            f"overlap of the THT lead slab ({plan.lead:g} mm under the board) with any part <= {V_STATIC_MIN_MM3} mm^3",
            f"The solder leads under {plan.key!r} (up to {plan.lead:g} mm) run into {part.part_key!r}: move it away "
            "from the board, cut a recess under the leads, or clip the leads and set tht_lead_mm. List standoffs and "
            "board screws in pcb_exclude_parts.",
            location,
        ))
    if not plan.near:
        return findings
    body = plan.board.manifold if slab is None else plan.board.manifold + slab
    for part in plan.near:
        gap = float(body.min_gap(part.manifold, CONDUCTIVE_GAP_SEARCH_MM))
        if gap >= CONDUCTIVE_CLEARANCE_MIN_MM - DISTANCE_EPS_MM:
            continue
        findings.append(_k6_finding(
            plan, part,
            {
                "check": "conductive_clearance",
                "conductive_part": part.part_key,
                "min_clearance_mm": _f(gap),
                "limit_mm": CONDUCTIVE_CLEARANCE_MIN_MM,
                "includes_tht_slab": slab is not None,
            },
            f"clearance from the board and its THT leads to a conductive part without insulator >= "
            f"{CONDUCTIVE_CLEARANCE_MIN_MM} mm",
            f"{part.part_key!r} conducts and is only {gap:.2f} mm from {plan.key!r} (or its solder leads): keep at "
            f"least {CONDUCTIVE_CLEARANCE_MIN_MM} mm, or add an insulating sheet and set has_insulator.",
            _gap_location(body, part, gap),
        ))
    return findings


def check_k6(assembly: "LoadedAssembly", context: AuditContext) -> Sequence[CheckFinding]:
    boards = sorted(key for key, cfg in context.parts.items() if cfg.is_pcb and not cfg.is_reference)
    if not boards:
        if context.pcb_declared:
            return []
        return [CheckFinding(
            id="K6",
            severity="unverified",
            parts=(),
            measured={"reason": "pcb_not_declared"},
            rule={"source": K6_SOURCE, "limit": "parts.<key>.is_pcb must be declared to check boards"},
            suggested_action=(
                "Mark the circuit boards with is_pcb: true in parts (or is_pcb: false on a part if the product has "
                "no board), then re-run."
            ),
        )]
    missing: Dict[str, Set[str]] = {}
    invalid: Dict[str, Tuple[str, Set[str]]] = {}
    plans: List[_BoardPlan] = []
    for key in boards:
        cfg = context.parts[key]
        conductive = sorted(
            q for q, c in context.parts.items()
            if c.is_conductive and not c.has_insulator and not c.is_reference and q != key
            and q not in cfg.pcb_exclude_parts
        )
        absent = _not_loaded(assembly, context, (key, *cfg.pcb_exclude_parts, *conductive))
        if absent:
            for name in absent:
                missing.setdefault(name, set()).add(key)
            continue
        board = assembly.part_map[key]
        if not board.manifold_valid:
            _add_invalid(invalid, board, key)
            continue
        normal = cfg.board_bottom_normal if cfg.board_bottom_normal is not None else DEFAULT_BOARD_BOTTOM_NORMAL
        lead = cfg.tht_lead_mm
        # 理由: 部品の点 p と基板の点 b はどちらもアセンブリの AABB の中にあるので、p の b からの n̂ 方向の距離は対角長以下。対角長より先のスラブはどの部品とも交わらず、どの部品にも近くならないので、写しの数を対角長で抑えても結果は変わらない
        reach = min(lead, _diagonal(assembly))
        body_box = _swept_box(_part_box(board), normal, reach) if reach > 0.0 else _part_box(board)
        tht_hits: List["LoadedPart"] = []
        if reach > 0.0:
            for part in _others(assembly, context, {key, *cfg.pcb_exclude_parts}):
                if not _overlaps(body_box, _part_box(part)):
                    continue
                if not part.manifold_valid:
                    _add_invalid(invalid, part, key)
                    continue
                tht_hits.append(part)
        near: List["LoadedPart"] = []
        for q in conductive:
            part = assembly.part_map[q]
            if _box_gap(body_box, _part_box(part)) >= CONDUCTIVE_CLEARANCE_MIN_MM - DISTANCE_EPS_MM:
                continue
            if not part.manifold_valid:
                _add_invalid(invalid, part, key)
                continue
            near.append(part)
        plans.append(_BoardPlan(key, board, normal, lead, reach, tuple(tht_hits), tuple(near)))
    findings = _unverified(
        "K6", K6_SOURCE, "THT lead slab overlap and clearance to conductive parts", "board_ids", missing, invalid
    )
    for plan in plans:
        if plan.tht_hits or plan.near:
            findings.extend(_check_board(plan))
    return findings
