from __future__ import annotations

import math
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import manifold3d
import networkx as nx
import numpy as np
import shapely
import trimesh
from scipy.spatial import cKDTree
from shapely.geometry import Point, Polygon

from .audit_manifest import NO_PAYLOAD_NAMES, AuditContext, HoleOpening
from .checks_report import CheckerSpec, CheckFinding, get_checker, register_checker
from .geometry_io import LoadedAssembly, LoadedPart

Vec3 = Tuple[float, float, float]

# 理由: manifold3d の頂点は float32 で、10〜100 mm 級の面接触の丸めは 1e-5 mm^3 未満。その 2 桁上にして、1 mm 角 × 1 μm の貫入は捕まえる（仕様書 §2-4 (0)）
V_STATIC_MIN_MM3 = 1e-3
# 理由: #6 の離散スイープと K9-rot で多角形の弦近似のずれを見込んだ共有の下限（仕様書 §2-4 (0)）
V_SWEEP_MIN_MM3 = 1e-2
# 理由: テッセレーションの弦近似で生じる偽の微小交差だけを B-rep で測り直す上限（仕様書 §2-4 (0)）
STEP_BOUNDARY_RECHECK_MM3 = 0.05
# 理由: 公称の面接触（距離 0）の数値誤差を吸収し、意図した接触を狭いすきまの advisory から外す下限（仕様書 §2-4 (0)）
FACE_CONTACT_EPS_MM = 1e-3
K10_MIC_TOLERANCE_MM = 0.01
# 理由: 1 m 以内の座標を float32 にしたときの丸め（1000 mm で約 6e-5 mm）を超え、加工の分解能 1e-3 mm より十分小さい比較の幅
DISTANCE_EPS_MM = 1e-4
K1_MIN_AABB_PAD_MM = 0.05
MIN_GAP_SEARCH_MARGIN_MM = 0.05
# 理由: 締結部品と締結先のねじ山の噛み合いは、呼び径の円柱 × 掛かり長に 15 % を足した体積までを想定内の重なりとみなす（仕様書 §2-4 (1)）
THREAD_VOLUME_FACTOR = 1.15
K10_ADVISORY_RATIO = 0.85
K10_DEFAULT_SLAB_MAX_MM = 8.0
K10_DEFAULT_SLAB_SPAN_RATIO = 0.45
K10_SLAB_OVERSHOOT_MM = 0.01
K10_SLAB_SIDE_MARGIN_MM = 1.0
K10_MIN_PROJECTED_AREA_MM2 = 1e-9
K10_MIN_VOID_AREA_MM2 = 1e-6
K10_FASTENER_HOLE_TOL_MM = 0.1
# 理由: 走査方向から約 25° 以内に軸がある締結だけが、その方向に見た開口を通る（cos 25° ≒ 0.9）
K10_FASTENER_AXIS_ALIGN_MIN = 0.9
K10_FASTENER_AABB_PAD_MM = 1.0
# 理由: 締結穴として除く開口の大きさの上限。JIS B 1181 の六角ナットの二面幅（M2 で 4.0 mm＝2.0 d）にナットトラップのすきま 0.3 mm を足しても収まり、JIS B 1001 の通し穴（1.2 d 程度）やインサートの下穴（1.4 d 程度）も入る
K10_FASTENER_HOLE_MAX_RATIO = 2.5
# 理由: 同じ軸の向きで見た同じ貫通穴は、内接円の中心が走査方向に垂直な面で MIC の許容差（0.01 mm）程度しかずれないので、0.5 mm 以内は 1 件にまとめる
K10_SAME_OPENING_MM = 0.5
K10_MAX_LISTED_OPENINGS = 20
ALIGNED_EPS = 1e-9
# 理由: rtree が無くても面の上の最近接点を出すため、頂点に面の上の点を足して候補を作る。100 mm 角の面でも点の間隔が 2〜3 mm になり、候補の絞り込みに足りる
SURFACE_SAMPLE_COUNT = 2048
SURFACE_SAMPLE_SEED = 0
# 理由: 相手の面に近い候補から、厳密な点と三角形の距離を計算する数。平行に向き合う面でも、向き合う範囲の点が入る
CLOSEST_CANDIDATES = 64
# 理由: min_gap の距離に届く点が上の 64 点に無いとき（細いピンの先など）に調べ続ける上限。2 部品の面の点（2048 点ずつ）と頂点の大半が入る数で、8 万面の部品でも 1 方向 2 秒ほどに収まる
CLOSEST_CANDIDATES_MAX = 4096
# 理由: 候補の厳密な距離が min_gap の距離とこの幅で一致したら、その点を最近接点とみなす。float32 の頂点の丸め（1e-5 mm 程度）より大きく、点の間隔（mm 級）より十分小さい
CLOSEST_MATCH_TOL_MM = 1e-3
REPORT_DIGITS = 6
SCAN_DIRECTIONS: Tuple[Vec3, ...] = (
    (0.0, 0.0, -1.0), (0.0, 0.0, 1.0), (-1.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 1.0, 0.0),
)

RULE_DOC = "monozukuri-next-audit/references/checks-k0-k12.md"
K1_SOURCE = f"{RULE_DOC}#K1"
K8_SOURCE = f"{RULE_DOC}#K8"
K9_SOURCE = f"{RULE_DOC}#K9-graph"
K10_SOURCE = f"{RULE_DOC}#K10-hole"


def _f(value: float) -> float:
    return round(float(value), REPORT_DIGITS)


def _pt(values: Iterable[float]) -> Vec3:
    a, b, c = (float(v) for v in values)
    return (_f(a), _f(b), _f(c))


def _targets(assembly: LoadedAssembly, context: AuditContext) -> List[LoadedPart]:
    return [p for p in assembly.parts if not context.part_config(p.part_key).is_reference]


def _missing_parts(assembly: LoadedAssembly, context: AuditContext, keys: Iterable[Optional[str]]) -> List[str]:
    return sorted(
        {
            k for k in keys
            if k is not None and k not in assembly.part_map and not context.part_config(k).is_reference
        }
    )


def _declared_keys(context: AuditContext) -> List[str]:
    return list(context.parts)


def _joint_and_fastener_keys(context: AuditContext) -> List[Optional[str]]:
    keys: List[Optional[str]] = []
    for joint in context.joints:
        keys.extend((joint.parent, joint.child))
    for fastener in context.fasteners:
        keys.extend((fastener.fastener_part, fastener.target_part, *fastener.through_parts))
    return keys


def _missing_finding(check_id: str, source: str, missing: Sequence[str]) -> CheckFinding:
    return CheckFinding(
        id=check_id,
        severity="unverified",
        parts=tuple(missing),
        measured={"reason": "referenced_part_not_loaded", "missing_parts": list(missing)},
        rule={"source": source, "limit": "every part named in the manifest or spec must be in the loaded geometry"},
        suggested_action=(
            "Export these parts with the same names, or fix the part keys in audit_manifest.json / spec, "
            "then re-run the audit."
        ),
    )


def _invalid_finding(check_id: str, source: str, parts: Sequence[LoadedPart], limit: str) -> CheckFinding:
    return CheckFinding(
        id=check_id,
        severity="unverified",
        parts=tuple(sorted(p.part_key for p in parts)),
        measured={
            "reason": "invalid_manifold",
            "manifold_status": {p.part_key: p.manifold_status for p in sorted(parts, key=lambda q: q.part_key)},
        },
        rule={"source": source, "limit": limit},
        suggested_action="Repair the mesh of these parts first (see K8-mesh); this check cannot run on them until then.",
    )


def _aabb_gap(a: LoadedPart, b: LoadedPart) -> float:
    gaps = [
        max(a.aabb_min_mm[i] - b.aabb_max_mm[i], b.aabb_min_mm[i] - a.aabb_max_mm[i], 0.0) for i in range(3)
    ]
    return math.sqrt(sum(g * g for g in gaps))


def _overlaps(a: LoadedPart, b: LoadedPart, pad: float) -> bool:
    return all(
        a.aabb_min_mm[i] - pad <= b.aabb_max_mm[i] and b.aabb_min_mm[i] - pad <= a.aabb_max_mm[i] for i in range(3)
    )


def _pairs(parts: Sequence[LoadedPart]) -> Iterable[Tuple[LoadedPart, LoadedPart]]:
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            yield parts[i], parts[j]


def _pair_key(a: str, b: str) -> Tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _bonded_pairs(context: AuditContext) -> Set[Tuple[str, str]]:
    bonded: Set[Tuple[str, str]] = set()
    for joint in context.joints:
        bonded.add(_pair_key(joint.parent, joint.child))
    for fastener in context.fasteners:
        group = [k for k in (fastener.fastener_part, fastener.target_part, *fastener.through_parts) if k is not None]
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                if group[i] != group[j]:
                    bonded.add(_pair_key(group[i], group[j]))
    return bonded


def _intersection(a: LoadedPart, b: LoadedPart) -> Tuple[float, Optional[Vec3]]:
    inter = a.manifold ^ b.manifold
    volume = float(inter.volume())
    if volume <= 0.0:
        return 0.0, None
    verts = np.asarray(inter.to_mesh().vert_properties)[:, :3]
    if len(verts) == 0:
        lo = np.maximum(np.array(a.aabb_min_mm), np.array(b.aabb_min_mm))
        hi = np.minimum(np.array(a.aabb_max_mm), np.array(b.aabb_max_mm))
        return volume, _pt((lo + hi) / 2.0)
    return volume, _pt(verts.mean(axis=0))


def _brep_common_volume(a: LoadedPart, b: LoadedPart) -> Optional[float]:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    op = BRepAlgoAPI_Common(a.brep_solid.wrapped, b.brep_solid.wrapped)
    if not op.IsDone():
        return None
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(op.Shape(), props)
    return max(0.0, float(props.Mass()))


def _brep_distance(a: LoadedPart, b: LoadedPart) -> Optional[Tuple[float, Vec3, Vec3]]:
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    ext = BRepExtrema_DistShapeShape(a.brep_solid.wrapped, b.brep_solid.wrapped)
    if not ext.IsDone() or ext.NbSolution() < 1:
        return None
    p1 = ext.PointOnShape1(1)
    p2 = ext.PointOnShape2(1)
    return float(ext.Value()), (p1.X(), p1.Y(), p1.Z()), (p2.X(), p2.Y(), p2.Z())


def _surface_points(part: LoadedPart) -> np.ndarray:
    mesh = part.trimesh_mesh
    verts = np.asarray(mesh.vertices, dtype=np.float64)
    if len(mesh.faces) == 0:
        return verts
    samples, _ = trimesh.sample.sample_surface(mesh, SURFACE_SAMPLE_COUNT, seed=SURFACE_SAMPLE_SEED)
    return np.vstack([verts, np.asarray(samples, dtype=np.float64)])


def _closest_on_triangles(
    point: np.ndarray, tris: np.ndarray, lo: np.ndarray, hi: np.ndarray, bound: float
) -> Tuple[float, Optional[np.ndarray]]:
    gap = np.maximum(np.maximum(lo - point, point - hi), 0.0)
    near = np.einsum("ij,ij->i", gap, gap) <= (bound + DISTANCE_EPS_MM) ** 2
    if not near.any():
        return math.inf, None
    sel = tris[near]
    closest = trimesh.triangles.closest_point(sel, np.repeat(point[None, :], len(sel), axis=0))
    dists = np.linalg.norm(closest - point, axis=1)
    i = int(np.argmin(dists))
    return float(dists[i]), closest[i]


def _closest_pair(a: LoadedPart, b: LoadedPart, target: Optional[float] = None) -> Tuple[float, Vec3, Vec3]:
    pa, pb = _surface_points(a), _surface_points(b)
    plans = []
    for src, dst, dst_part, src_is_a in ((pa, pb, b, True), (pb, pa, a, False)):
        tris = np.asarray(dst_part.trimesh_mesh.triangles, dtype=np.float64)
        if len(tris) == 0 or len(src) == 0 or len(dst) == 0:
            continue
        bounds, _ = cKDTree(dst).query(src, k=1)
        order = np.argsort(bounds, kind="stable")
        plans.append((src, order, bounds, tris, tris.min(axis=1), tris.max(axis=1), src_is_a))
    best: Tuple[float, Vec3, Vec3] = (math.inf, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    stages = [(0, CLOSEST_CANDIDATES)] + ([(CLOSEST_CANDIDATES, CLOSEST_CANDIDATES_MAX)] if target is not None else [])
    for start, stop in stages:
        for src, order, bounds, tris, lo, hi, src_is_a in plans:
            for i in order[start:stop]:
                if target is not None and best[0] <= target + CLOSEST_MATCH_TOL_MM:
                    return best
                d, q = _closest_on_triangles(src[i], tris, lo, hi, float(bounds[i]))
                if q is None or d >= best[0]:
                    continue
                p_src, p_dst = tuple(float(c) for c in src[i]), tuple(float(c) for c in q)
                best = (d, p_src, p_dst) if src_is_a else (d, p_dst, p_src)
    return best


def _midpoint(p: Sequence[float], q: Sequence[float]) -> Vec3:
    return _pt(((p[0] + q[0]) / 2.0, (p[1] + q[1]) / 2.0, (p[2] + q[2]) / 2.0))


def _surface_gap(a: LoadedPart, b: LoadedPart, search: Optional[float]) -> Tuple[float, Optional[Vec3], str]:
    if a.brep_solid is not None and b.brep_solid is not None:
        found = _brep_distance(a, b)
        if found is not None:
            d, p, q = found
            return d, _midpoint(p, q), "brep_extrema"
    if search is not None:
        return float(a.manifold.min_gap(b.manifold, search)), None, "mesh_min_gap"
    upper, p, q = _closest_pair(a, b)
    d = min(float(a.manifold.min_gap(b.manifold, upper + DISTANCE_EPS_MM)), upper)
    if d < upper - CLOSEST_MATCH_TOL_MM:
        _, p, q = _closest_pair(a, b, target=d)
    return d, _midpoint(p, q), "mesh_min_gap"


def _mesh_location(a: LoadedPart, b: LoadedPart, distance: float) -> Vec3:
    _, p, q = _closest_pair(a, b, target=distance)
    return _midpoint(p, q)


def _thread_volume_limit(context: AuditContext, key: Tuple[str, str]) -> float:
    total = 0.0
    for fastener in context.fasteners:
        if fastener.fastener_part is None:
            continue
        if _pair_key(fastener.fastener_part, fastener.target_part) == key:
            total += THREAD_VOLUME_FACTOR * math.pi / 4.0 * fastener.nominal_d_mm ** 2 * fastener.engagement_mm
    return total


def check_k1(assembly: LoadedAssembly, context: AuditContext) -> Sequence[CheckFinding]:
    findings: List[CheckFinding] = []
    referenced: List[Optional[str]] = _declared_keys(context) + _joint_and_fastener_keys(context)
    for allowance in context.overlap_ok:
        referenced.extend(allowance.parts)
    missing = _missing_parts(assembly, context, referenced)
    if missing:
        findings.append(_missing_finding("K1", K1_SOURCE, missing))
    allowances = {a.parts: a for a in context.overlap_ok}
    bonded = _bonded_pairs(context)
    clr = context.clr_fit
    pad = max(clr, K1_MIN_AABB_PAD_MM)
    invalid: Dict[str, LoadedPart] = {}
    for a, b in _pairs(_targets(assembly, context)):
        if not _overlaps(a, b, pad):
            continue
        key = _pair_key(a.part_key, b.part_key)
        if not (a.manifold_valid and b.manifold_valid):
            invalid.update((p.part_key, p) for p in (a, b) if not p.manifold_valid)
            continue
        volume, location = _intersection(a, b)
        method = "manifold3d"
        if a.brep_solid is not None and b.brep_solid is not None and 0.0 < volume <= STEP_BOUNDARY_RECHECK_MM3:
            exact = _brep_common_volume(a, b)
            if exact is not None:
                volume, method = exact, "brep_common"
        if volume > V_STATIC_MIN_MM3:
            allowance = allowances.get(key)
            if allowance is not None and (allowance.max_volume_mm3 is None or volume <= allowance.max_volume_mm3):
                continue
            thread_limit = _thread_volume_limit(context, key)
            if thread_limit > 0.0 and volume <= thread_limit:
                continue
            measured: Dict[str, object] = {"intersection_volume_mm3": _f(volume), "volume_method": method}
            if allowance is not None:
                measured["overlap_ok_max_volume_mm3"] = allowance.max_volume_mm3
            if thread_limit > 0.0:
                measured["thread_engagement_max_volume_mm3"] = _f(thread_limit)
            findings.append(CheckFinding(
                id="K1",
                severity="blocker",
                parts=key,
                measured=measured,
                rule={"source": K1_SOURCE, "limit": f"intersection volume <= {V_STATIC_MIN_MM3} mm^3"},
                suggested_action=(
                    f"Remove the overlap between {key[0]} and {key[1]} (move, shorten or cut a clearance), "
                    "or list the pair in overlap_ok with a reason if the overlap is intended (gasket, press fit)."
                ),
                location_mm=location,
            ))
            continue
        if key in bonded:
            continue
        d, mid, gap_method = _surface_gap(a, b, clr + MIN_GAP_SEARCH_MARGIN_MM)
        if FACE_CONTACT_EPS_MM < d < clr - DISTANCE_EPS_MM:
            findings.append(CheckFinding(
                id="K1",
                severity="advisory",
                parts=key,
                measured={"min_clearance_mm": _f(d), "clr_fit_mm": _f(clr), "gap_method": gap_method},
                rule={"source": context.clr_fit_source, "limit": f"clearance >= {clr:.3f} mm"},
                suggested_action=(
                    f"{key[0]} and {key[1]} are not joined but only {d:.3f} mm apart: open the gap to at least "
                    f"{clr:.3f} mm, or declare the contact in joints / fasteners if they are meant to touch."
                ),
                location_mm=mid if mid is not None else _mesh_location(a, b, d),
            ))
    if invalid:
        findings.append(_invalid_finding(
            "K1", K1_SOURCE, list(invalid.values()),
            f"intersection volume <= {V_STATIC_MIN_MM3} mm^3 and clearance >= {clr:.3f} mm",
        ))
    return findings


def _rotation_to_z(up: Vec3) -> np.ndarray:
    u = np.array(up, dtype=np.float64)
    u = u / np.linalg.norm(u)
    z = np.array([0.0, 0.0, 1.0])
    c = float(np.dot(u, z))
    if c > 1.0 - ALIGNED_EPS:
        return np.eye(3)
    if c < -1.0 + ALIGNED_EPS:
        return np.diag([1.0, -1.0, -1.0])
    axis = np.cross(u, z)
    k = axis / np.linalg.norm(axis)
    theta = math.acos(max(-1.0, min(1.0, c)))
    kx = np.array([[0.0, -k[2], k[1]], [k[2], 0.0, -k[0]], [-k[1], k[0], 0.0]])
    return np.eye(3) + math.sin(theta) * kx + (1.0 - math.cos(theta)) * (kx @ kx)


def _envelope_fit(dims: np.ndarray, context: AuditContext) -> Optional[Dict[str, object]]:
    env = context.envelope_mm
    assert env is not None
    dx, dy, dz = (float(v) for v in dims)
    z_excess = 0.0 if env.z is None else max(0.0, dz - env.z)
    options = []
    for rotated, (px, py) in ((False, (dx, dy)), (True, (dy, dx))):
        ex, ey = max(0.0, px - env.x), max(0.0, py - env.y)
        options.append((max(ex, ey), rotated, ex, ey))
    best = min(options, key=lambda o: (o[0], o[1]))
    if best[0] <= DISTANCE_EPS_MM and z_excess <= DISTANCE_EPS_MM:
        return None
    return {
        "part_dims_mm": [_f(dx), _f(dy), _f(dz)],
        "envelope_mm": {"x": env.x, "y": env.y, "z": env.z},
        "excess_mm": {"x": _f(best[2]), "y": _f(best[3]), "z": _f(z_excess) if env.z is not None else None},
        "rotated_90_in_xy": best[1],
    }


def _brep_is_valid(part: LoadedPart) -> Tuple[bool, float]:
    from OCP.BRepCheck import BRepCheck_Analyzer

    volume = float(part.brep_solid.volume)
    return bool(BRepCheck_Analyzer(part.brep_solid.wrapped, True).IsValid()), volume


def _center(part: LoadedPart) -> Vec3:
    return _pt((np.array(part.aabb_min_mm) + np.array(part.aabb_max_mm)) / 2.0)


def check_k8(assembly: LoadedAssembly, context: AuditContext) -> Sequence[CheckFinding]:
    findings: List[CheckFinding] = []
    missing = _missing_parts(assembly, context, _declared_keys(context))
    if missing:
        findings.append(_missing_finding("K8", K8_SOURCE, missing))
    targets = _targets(assembly, context)
    mesh_only: List[LoadedPart] = []
    for part in targets:
        if part.brep_solid is None:
            mesh_only.append(part)
        else:
            valid, volume = _brep_is_valid(part)
            if not (valid and volume > 0.0):
                findings.append(CheckFinding(
                    id="K8-brep",
                    severity="blocker",
                    parts=(part.part_key,),
                    measured={"brep_check_valid": valid, "brep_volume_mm3": _f(volume)},
                    rule={"source": K8_SOURCE, "limit": "BRepCheck_Analyzer.IsValid() and volume > 0"},
                    suggested_action=(
                        f"Rebuild {part.part_key} as one closed solid (fix self-intersections, open shells or "
                        "inverted faces) and export the STEP again."
                    ),
                    location_mm=_center(part),
                ))
        mesh = part.trimesh_mesh
        flags = {
            "is_watertight": bool(mesh.is_watertight),
            "is_winding_consistent": bool(mesh.is_winding_consistent),
            "mesh_volume_positive": bool(mesh.volume > 0.0),
            "manifold_valid": part.manifold_valid,
        }
        if not all(flags.values()):
            findings.append(CheckFinding(
                id="K8-mesh",
                severity="blocker",
                parts=(part.part_key,),
                measured={**flags, "manifold_status": part.manifold_status},
                rule={"source": K8_SOURCE, "limit": "watertight, consistent winding, volume > 0 and a valid manifold"},
                suggested_action=(
                    f"Close the mesh of {part.part_key} (no missing or duplicated faces, no faces that only touch "
                    "at an edge) before slicing or exporting."
                ),
                location_mm=_center(part),
            ))
    if mesh_only:
        findings.append(CheckFinding(
            id="K8-brep",
            severity="unverified",
            parts=tuple(sorted(p.part_key for p in mesh_only)),
            measured={
                "reason": "no_brep_mesh_only_input",
                "source_formats": sorted({p.source_format for p in mesh_only}),
            },
            rule={"source": K8_SOURCE, "limit": "B-rep solid needed for BRepCheck_Analyzer"},
            suggested_action="Add the STEP export of these parts to check the B-rep solids as well.",
        ))
    build_targets = [
        p for p in targets
        if context.part_config(p.part_key).role == "manufactured" and not context.part_config(p.part_key).is_fastener
    ]
    if not build_targets:
        return findings
    if context.envelope_mm is None:
        findings.append(CheckFinding(
            id="K8-envelope",
            severity="unverified",
            parts=tuple(sorted(p.part_key for p in build_targets)),
            measured={"reason": "envelope_not_given"},
            rule={"source": K8_SOURCE, "limit": "part size in its build orientation <= machine or supplier envelope"},
            suggested_action="Give envelope_mm (or fab bed_x / bed_y / bed_z) for the machine or supplier.",
        ))
        return findings
    for part in build_targets:
        up = context.part_config(part.part_key).print_up or (0.0, 0.0, 1.0)
        verts = np.asarray(part.trimesh_mesh.vertices, dtype=np.float64)
        if len(verts) == 0:
            continue
        rotated = verts @ _rotation_to_z(up).T
        dims = rotated.max(axis=0) - rotated.min(axis=0)
        over = _envelope_fit(dims, context)
        if over is None:
            continue
        over["print_up"] = [_f(c) for c in up]
        findings.append(CheckFinding(
            id="K8-envelope",
            severity="blocker",
            parts=(part.part_key,),
            measured=over,
            rule={
                "source": context.envelope_source or K8_SOURCE,
                "limit": "part size in its build orientation <= envelope_mm (90° turn in XY allowed)",
            },
            suggested_action=(
                f"{part.part_key} does not fit the build volume: split it (with a joint), change print_up, "
                "or shrink it."
            ),
            location_mm=_center(part),
        ))
    return findings


def _component_gap(
    comp: Sequence[LoadedPart], main: Sequence[LoadedPart]
) -> Tuple[float, Vec3, Tuple[str, str], str]:
    candidates = sorted(((_aabb_gap(p, q), p, q) for p in comp for q in main), key=lambda c: (c[0], c[1].part_key, c[2].part_key))
    best: Optional[Tuple[float, Vec3, Tuple[str, str], str]] = None
    for lower, p, q in candidates:
        if best is not None and lower > best[0]:
            break
        d, mid, method = _surface_gap(p, q, None)
        if best is None or d < best[0]:
            best = (d, mid, (p.part_key, q.part_key), method)
    assert best is not None
    return best


def check_k9_graph(assembly: LoadedAssembly, context: AuditContext) -> Sequence[CheckFinding]:
    missing = _missing_parts(assembly, context, _declared_keys(context) + _joint_and_fastener_keys(context))
    if missing:
        return [_missing_finding("K9-graph", K9_SOURCE, missing)]
    targets = _targets(assembly, context)
    if len(targets) <= 1:
        return []
    by_key = {p.part_key: p for p in targets}
    graph = nx.Graph()
    graph.add_nodes_from(sorted(by_key))
    explicit = {pair for pair in _bonded_pairs(context) if pair[0] in by_key and pair[1] in by_key}
    graph.add_edges_from(sorted(explicit))
    tol = context.contact_tol_mm
    for a, b in _pairs(targets):
        if _pair_key(a.part_key, b.part_key) in explicit or not (a.manifold_valid and b.manifold_valid):
            continue
        if not _overlaps(a, b, tol + DISTANCE_EPS_MM):
            continue
        volume, _ = _intersection(a, b)
        if volume > V_STATIC_MIN_MM3:
            graph.add_edge(a.part_key, b.part_key)
            continue
        d, _, _ = _surface_gap(a, b, tol + MIN_GAP_SEARCH_MARGIN_MM)
        if d <= tol + DISTANCE_EPS_MM:
            graph.add_edge(a.part_key, b.part_key)

    findings: List[CheckFinding] = []
    invalid = [p for p in targets if not p.manifold_valid]
    limit = f"one connected component (contact <= {tol:.3f} mm, joints or fasteners)"
    if invalid:
        findings.append(_invalid_finding("K9-graph", K9_SOURCE, invalid, limit))
        graph.remove_nodes_from([p.part_key for p in invalid if graph.degree(p.part_key) == 0])
    components = [sorted(c) for c in nx.connected_components(graph)]
    if len(components) <= 1:
        return findings

    def volume_of(comp: Sequence[str]) -> float:
        return sum(abs(by_key[k].volume_mm3) for k in comp)

    root = context.datum_root if context.datum_root in graph else None
    main = next((c for c in components if root in c), None) if root else None
    if main is None:
        main = sorted(components, key=lambda c: (-volume_of(c), c))[0]
    main_parts = [by_key[k] for k in main if by_key[k].manifold_valid]
    for comp in sorted((c for c in components if c is not main), key=lambda c: c[0]):
        comp_parts = [by_key[k] for k in comp if by_key[k].manifold_valid]
        near_invalid = [
            p.part_key for p in invalid
            if any(_overlaps(p, q, tol + DISTANCE_EPS_MM) for q in comp_parts)
        ]
        if near_invalid or not comp_parts or not main_parts:
            continue
        gap, location, nearest, method = _component_gap(comp_parts, main_parts)
        findings.append(CheckFinding(
            id="K9-graph",
            severity="blocker",
            parts=tuple(comp),
            measured={
                "isolated_parts": list(comp),
                "main_component": list(main),
                "component_count": len(components),
                "min_gap_mm": _f(gap),
                "nearest_pair": list(nearest),
                "gap_method": method,
                "contact_tol_mm": _f(tol),
                "contact_tol_source": context.contact_tol_source,
            },
            rule={"source": K9_SOURCE, "limit": limit},
            suggested_action=(
                f"{', '.join(comp)} is not held by the rest of the assembly: add a fastener, tab and slot, snap fit "
                "or joint (and declare it in joints / fasteners), or mark external fixtures as is_reference."
            ),
            location_mm=location,
        ))
    return findings


def _scan_basis(direction: Vec3) -> np.ndarray:
    d = np.array(direction, dtype=np.float64)
    d = d / np.linalg.norm(d)
    helper = np.array([1.0, 0.0, 0.0]) if abs(d[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    u = np.cross(helper, d)
    u = u / np.linalg.norm(u)
    v = np.cross(d, u)
    return np.vstack([u, v, d])


def _polygons(geom: object) -> List[Polygon]:
    return [g for g in shapely.get_parts(geom) if isinstance(g, Polygon) and not g.is_empty]


def _fastener_holes(
    part: LoadedPart, assembly: LoadedAssembly, context: AuditContext, rot: np.ndarray, s_range: Tuple[float, float]
) -> List[Tuple[Point, float]]:
    holes: List[Tuple[Point, float]] = []
    lo_s, hi_s = s_range
    for other in assembly.parts:
        if other.part_key == part.part_key or not context.part_config(other.part_key).is_fastener:
            continue
        if not _overlaps(part, other, K10_FASTENER_AABB_PAD_MM):
            continue
        corners = np.array(
            [[x, y, z] for x in (other.aabb_min_mm[0], other.aabb_max_mm[0])
             for y in (other.aabb_min_mm[1], other.aabb_max_mm[1])
             for z in (other.aabb_min_mm[2], other.aabb_max_mm[2])]
        ) @ rot.T
        if corners[:, 2].max() < lo_s or corners[:, 2].min() > hi_s:
            continue
        center = corners.mean(axis=0)
        extent = corners.max(axis=0) - corners.min(axis=0)
        size = float(min(extent[0], extent[1]))
        holes.append((Point(float(center[0]), float(center[1])), K10_FASTENER_HOLE_MAX_RATIO * size))
    d = rot[2]
    for fastener in context.fasteners:
        if fastener.origin_mm is None:
            continue
        if part.part_key != fastener.target_part and part.part_key not in fastener.through_parts:
            continue
        if fastener.axis is not None and abs(float(np.dot(np.array(fastener.axis), d))) < K10_FASTENER_AXIS_ALIGN_MIN:
            continue
        local = rot @ np.array(fastener.origin_mm, dtype=np.float64)
        reach = max(
            fastener.engagement_mm, fastener.hole_depth_mm or 0.0, fastener.insert_length_mm or 0.0,
            K10_FASTENER_AABB_PAD_MM,
        )
        if local[2] < lo_s - reach or local[2] > hi_s + reach:
            continue
        limit = (
            fastener.hole_diameter_mm + 2.0 * K10_FASTENER_HOLE_TOL_MM if fastener.hole_diameter_mm is not None
            else K10_FASTENER_HOLE_MAX_RATIO * fastener.nominal_d_mm
        )
        holes.append((Point(float(local[0]), float(local[1])), limit))
    return holes


def _openings_for_direction(
    part: LoadedPart, assembly: LoadedAssembly, context: AuditContext, direction: Vec3,
    opening: Optional[HoleOpening],
) -> List[Tuple[float, Vec3]]:
    rot = _scan_basis(direction)
    local = part.manifold.transform(np.hstack([rot, np.zeros((3, 1))]))
    verts = np.asarray(local.to_mesh().vert_properties)[:, :3].astype(np.float64)
    if len(verts) == 0:
        return []
    s_max = float(verts[:, 2].max())
    span = s_max - float(verts[:, 2].min())
    depth = opening.slab_depth_mm if opening is not None and opening.slab_depth_mm is not None else min(
        K10_DEFAULT_SLAB_MAX_MM, K10_DEFAULT_SLAB_SPAN_RATIO * span
    )
    if depth <= 0.0:
        return []
    lo_xy = verts[:, :2].min(axis=0) - K10_SLAB_SIDE_MARGIN_MM
    hi_xy = verts[:, :2].max(axis=0) + K10_SLAB_SIDE_MARGIN_MM
    size = [float(hi_xy[0] - lo_xy[0]), float(hi_xy[1] - lo_xy[1]), depth + K10_SLAB_OVERSHOOT_MM]
    slab_box = manifold3d.Manifold.cube(size).translate([float(lo_xy[0]), float(lo_xy[1]), s_max - depth])
    slab = local ^ slab_box
    mesh = slab.to_mesh()
    tri_xy = np.asarray(mesh.vert_properties)[:, :2].astype(np.float64)[np.asarray(mesh.tri_verts, dtype=np.int64)]
    if len(tri_xy) == 0:
        return []
    e1 = tri_xy[:, 1] - tri_xy[:, 0]
    e2 = tri_xy[:, 2] - tri_xy[:, 0]
    areas = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])
    footprint = shapely.union_all(shapely.polygons(tri_xy[areas > K10_MIN_PROJECTED_AREA_MM2]))
    ignore = opening is None or opening.ignore_fastener_holes
    holes = _fastener_holes(part, assembly, context, rot, (s_max - depth, s_max)) if ignore else []
    found: List[Tuple[float, Vec3]] = []
    for poly in _polygons(footprint):
        for void in _polygons(Polygon(poly.exterior).difference(footprint)):
            if void.area <= K10_MIN_VOID_AREA_MM2:
                continue
            line = shapely.maximum_inscribed_circle(void, tolerance=K10_MIC_TOLERANCE_MM)
            diameter = 2.0 * float(line.length)
            if any(void.distance(p) <= K10_FASTENER_HOLE_TOL_MM and diameter <= limit for p, limit in holes):
                continue
            cx, cy = line.coords[0]
            world = rot.T @ np.array([cx, cy, s_max])
            found.append((diameter, _pt(world)))
    return found


def _same_opening(a: Vec3, a_dir: Vec3, b: Vec3, b_dir: Vec3) -> bool:
    delta = np.subtract(a, b)
    if float(np.linalg.norm(delta)) <= K10_SAME_OPENING_MM:
        return True
    da = np.array(a_dir, dtype=np.float64)
    if abs(float(np.dot(da, np.array(b_dir, dtype=np.float64)))) < 1.0 - ALIGNED_EPS:
        return False
    return float(np.linalg.norm(delta - np.dot(delta, da) * da)) <= K10_SAME_OPENING_MM


def _scan_plan(context: AuditContext, key: str) -> List[Tuple[Vec3, Optional[HoleOpening]]]:
    openings = context.part_config(key).hole_openings
    if openings is None:
        return [(d, None) for d in SCAN_DIRECTIONS]
    return [(d, o) for o in openings for d in o.directions]


def check_k10_hole(assembly: LoadedAssembly, context: AuditContext) -> Sequence[CheckFinding]:
    payload = context.payload
    if payload is None:
        return []
    name = payload.name if payload.name is None or payload.name.strip().lower() not in NO_PAYLOAD_NAMES else None
    dmin = payload.min_cross_section_mm
    rule = {
        "source": K10_SOURCE,
        "limit": f"max inscribed diameter of every through opening < {K10_ADVISORY_RATIO} x min_cross_section_mm",
    }
    if dmin is None:
        if name is None:
            return []
        return [CheckFinding(
            id="K10-hole",
            severity="unverified",
            parts=(),
            measured={"reason": "min_cross_section_not_given", "payload": name},
            rule=rule,
            suggested_action=f"Give payload.min_cross_section_mm for {name} (its thinnest cross-section, e.g. a tip).",
        )]
    findings: List[CheckFinding] = []
    fastener_keys: List[Optional[str]] = []
    for fastener in context.fasteners:
        fastener_keys.extend((fastener.fastener_part, fastener.target_part, *fastener.through_parts))
    missing = _missing_parts(assembly, context, _declared_keys(context) + fastener_keys)
    if missing:
        findings.append(_missing_finding("K10-hole", K10_SOURCE, missing))
    targets = [
        p for p in _targets(assembly, context)
        if context.part_config(p.part_key).role == "manufactured" and not context.part_config(p.part_key).is_fastener
    ]
    invalid = [p for p in targets if not p.manifold_valid]
    if invalid:
        findings.append(_invalid_finding("K10-hole", K10_SOURCE, invalid, rule["limit"]))
    for part in (p for p in targets if p.manifold_valid):
        openings: List[Dict[str, object]] = []
        for direction, opening in _scan_plan(context, part.part_key):
            for diameter, location in _openings_for_direction(part, assembly, context, direction, opening):
                if diameter < K10_ADVISORY_RATIO * dmin:
                    continue
                entry = {
                    "direction": [_f(c) for c in direction],
                    "inscribed_diameter_mm": _f(diameter),
                    "location_mm": location,
                    "severity": "blocker" if diameter >= dmin else "advisory",
                }
                same = [
                    i for i, o in enumerate(openings)
                    if _same_opening(location, direction, o["location_mm"], tuple(o["direction"]))
                ]
                if not same:
                    openings.append(entry)
                elif diameter > float(openings[same[0]]["inscribed_diameter_mm"]):
                    openings[same[0]] = entry
        if not openings:
            continue
        openings.sort(key=lambda o: (-float(o["inscribed_diameter_mm"]), o["location_mm"]))
        worst = openings[0]
        severity = "blocker" if any(o["severity"] == "blocker" for o in openings) else "advisory"
        findings.append(CheckFinding(
            id="K10-hole",
            severity=severity,
            parts=(part.part_key,),
            measured={
                "payload": name,
                "min_cross_section_mm": _f(dmin),
                "max_inscribed_diameter_mm": worst["inscribed_diameter_mm"],
                "advisory_ratio": K10_ADVISORY_RATIO,
                "opening_count": len(openings),
                "openings": [
                    {**o, "location_mm": list(o["location_mm"])} for o in openings[:K10_MAX_LISTED_OPENINGS]
                ],
            },
            rule=rule,
            suggested_action=(
                f"An opening in {part.part_key} lets a {dmin:.2f} mm cross-section through: make it smaller than "
                f"{K10_ADVISORY_RATIO * dmin:.2f} mm, split it with ribs, or, if it is the intended insertion "
                "opening, list only the drop directions in parts.<key>.hole_openings."
            ),
            location_mm=tuple(worst["location_mm"]),
        ))
    return findings


CORE_CHECKERS: Tuple[Tuple[str, object], ...] = (
    ("K1", check_k1),
    ("K8", check_k8),
    ("K9-graph", check_k9_graph),
    ("K10-hole", check_k10_hole),
)


def register_core_checkers() -> Tuple[CheckerSpec, ...]:
    for check_id, runner in CORE_CHECKERS:
        register_checker(check_id, "free", runner)
    specs = tuple(get_checker(check_id) for check_id, _ in CORE_CHECKERS)
    assert all(s is not None for s in specs)
    return specs
