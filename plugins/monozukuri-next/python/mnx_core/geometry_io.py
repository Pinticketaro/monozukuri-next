from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import manifold3d
import numpy as np
import trimesh

from .audit_manifest import PART_KEY_RE, UNIT_SCALE_TO_MM, AuditContext

# 理由: 0.02 mm は FDM のノズル位置決め分解能より 1 桁細かく、曲面の弦の誤差で K1 の 1e-3 mm^3 判定が揺れない精度。角度 0.1 rad は小径穴でも 60 分割程度になり処理時間とつり合う（仕様書 §2-4 (0)）
TESSELLATION_TOL_MM = 0.02
TESSELLATION_ANGULAR_RAD = 0.1
STEP_SUFFIXES: Tuple[str, ...] = (".step", ".stp")
MESH_SUFFIXES: Tuple[str, ...] = (".stl", ".3mf")
SUPPORTED_SUFFIXES: Tuple[str, ...] = STEP_SUFFIXES + MESH_SUFFIXES
FALLBACK_PART_KEY = "part"
# 理由: __NN の連番を付けても PART_KEY_RE の 128 文字に収まるよう、元の名前は 120 文字で切る
MAX_BASE_KEY_LENGTH = 120
# 理由: OCCT の STEP トランスレーターが名前の無い形状に自動で付ける名前（形の種類・参照ラベル =>[0:1:1:2]）で、部品名ではないため、空とみなしてファイル名に戻す
GENERIC_LABEL_RE = re.compile(
    r"^(?:COMPOUND|COMPSOLID|SOLID|SHELL|=>\[[0-9:]*\]|Open[ _]CASCADE[ _]STEP[ _]translator[ 0-9_.]*)\Z",
    re.IGNORECASE,
)


class GeometryError(Exception):
    pass


class GeometryPathError(GeometryError):
    pass


class GeometryLoadError(GeometryError):
    pass


@dataclass(frozen=True, eq=False)
class LoadedPart:
    part_key: str
    source_path: Path
    source_format: str
    brep_solid: Optional[Any]
    trimesh_mesh: Any
    manifold: Any
    manifold_valid: bool
    manifold_status: str
    aabb_min_mm: Tuple[float, float, float]
    aabb_max_mm: Tuple[float, float, float]
    volume_mm3: float


@dataclass(frozen=True, eq=False)
class LoadedAssembly:
    parts: Tuple[LoadedPart, ...]
    part_map: Mapping[str, LoadedPart]
    unit_applied: str
    warnings: Tuple[str, ...]


def sanitize_part_key(name: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "")
    text = re.sub(r"\.{2,}", "_", text)
    text = text.strip("_.-")[:MAX_BASE_KEY_LENGTH].rstrip("_.-")
    return text if text and PART_KEY_RE.match(text) else FALLBACK_PART_KEY


def _unique_key(base: str, used: Set[str]) -> str:
    key = base
    n = 2
    while key in used:
        key = f"{base}__{n}"
        n += 1
    used.add(key)
    return key


def build_manifold(vertices: np.ndarray, triangles: np.ndarray) -> Tuple[Any, bool, str]:
    verts = np.ascontiguousarray(vertices, dtype=np.float32).reshape(-1, 3)
    tris = np.ascontiguousarray(triangles, dtype=np.uint32).reshape(-1, 3)
    if len(verts) == 0 or len(tris) == 0:
        return manifold3d.Manifold(), False, "Empty"
    mesh = manifold3d.Mesh(vert_properties=verts, tri_verts=tris)
    mesh.merge()
    mf = manifold3d.Manifold(mesh)
    status = mf.status()
    if status != manifold3d.Error.NoError:
        return mf, False, getattr(status, "name", str(status))
    if mf.is_empty():
        return mf, False, "Empty"
    return mf, True, "NoError"


def _bounds(vertices: np.ndarray) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    if len(vertices) == 0:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    lo = vertices.min(axis=0)
    hi = vertices.max(axis=0)
    return (float(lo[0]), float(lo[1]), float(lo[2])), (float(hi[0]), float(hi[1]), float(hi[2]))


def part_from_mesh(
    part_key: str, mesh: Any, source_path: Union[Path, str], *, source_format: str = "stl"
) -> LoadedPart:
    if not PART_KEY_RE.match(part_key):
        raise GeometryLoadError(f"part key {part_key!r} must match {PART_KEY_RE.pattern}")
    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    mf, valid, status = build_manifold(vertices, faces)
    lo, hi = _bounds(vertices)
    return LoadedPart(
        part_key=part_key,
        source_path=Path(source_path),
        source_format=source_format,
        brep_solid=None,
        trimesh_mesh=mesh,
        manifold=mf,
        manifold_valid=valid,
        manifold_status=status,
        aabb_min_mm=lo,
        aabb_max_mm=hi,
        volume_mm3=float(mf.volume()) if valid else float(mesh.volume),
    )


def part_from_brep(part_key: str, solid: Any, source_path: Union[Path, str]) -> LoadedPart:
    if not PART_KEY_RE.match(part_key):
        raise GeometryLoadError(f"part key {part_key!r} must match {PART_KEY_RE.pattern}")
    try:
        raw_verts, raw_tris = solid.tessellate(TESSELLATION_TOL_MM, TESSELLATION_ANGULAR_RAD)
    except Exception as exc:
        raise GeometryLoadError(f"{part_key}: tessellation failed: {exc}") from None
    vertices = np.array([[v.X, v.Y, v.Z] for v in raw_verts], dtype=np.float64).reshape(-1, 3)
    faces = np.array(raw_tris, dtype=np.int64).reshape(-1, 3)
    mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=True)
    mf, valid, status = build_manifold(vertices, faces)
    lo, hi = _bounds(vertices)
    return LoadedPart(
        part_key=part_key,
        source_path=Path(source_path),
        source_format="step",
        brep_solid=solid,
        trimesh_mesh=mesh,
        manifold=mf,
        manifold_valid=valid,
        manifold_status=status,
        aabb_min_mm=lo,
        aabb_max_mm=hi,
        volume_mm3=float(solid.volume),
    )


def make_assembly(
    parts: Sequence[LoadedPart], *, unit_applied: str = "mm", warnings: Sequence[str] = ()
) -> LoadedAssembly:
    part_map: Dict[str, LoadedPart] = {}
    for part in parts:
        if part.part_key in part_map:
            raise GeometryLoadError(f"part key {part.part_key!r} is used twice")
        part_map[part.part_key] = part
    if unit_applied not in UNIT_SCALE_TO_MM:
        raise GeometryLoadError(f"unit must be one of {sorted(UNIT_SCALE_TO_MM)}")
    return LoadedAssembly(
        parts=tuple(parts),
        part_map=MappingProxyType(part_map),
        unit_applied=unit_applied,
        warnings=tuple(warnings),
    )


def _label(node: Any) -> str:
    text = getattr(node, "label", "") or ""
    text = text.strip() if isinstance(text, str) else ""
    return "" if GENERIC_LABEL_RE.match(text) else text


def _step_leaves(root: Any, warnings: List[str], path: Path) -> List[Tuple[str, Any]]:
    from build123d import Solid

    leaves: List[Tuple[str, Any]] = []
    stack: List[Tuple[Any, str]] = [(root, "")]
    while stack:
        node, inherited = stack.pop()
        name = _label(node) or inherited
        children = list(getattr(node, "children", None) or ())
        if children:
            stack.extend((child, name) for child in reversed(children))
            continue
        if isinstance(node, Solid):
            leaves.append((name, node))
            continue
        solids = list(node.solids()) if hasattr(node, "solids") else []
        if not solids:
            warnings.append(f"{path.name}: skipped a node without solids ({type(node).__name__} {name!r})")
        leaves.extend((name, s) for s in solids)
    return leaves


def _load_step(path: Path, warnings: List[str]) -> List[Tuple[str, Any]]:
    from build123d import import_step

    try:
        root = import_step(str(path))
    except Exception as exc:
        raise GeometryLoadError(f"{path.name}: cannot read STEP: {exc}") from None
    leaves = _step_leaves(root, warnings, path)
    if not leaves:
        raise GeometryLoadError(f"{path.name}: the STEP file contains no solids")
    return [(name or path.stem, solid) for name, solid in leaves]


def _load_mesh(path: Path, scale: float) -> List[Tuple[str, Any]]:
    suffix = path.suffix.lower()
    try:
        loaded = trimesh.load(str(path), file_type=suffix.lstrip("."))
    except Exception as exc:
        raise GeometryLoadError(f"{path.name}: cannot read mesh: {exc}") from None
    meshes: List[Tuple[str, Any]] = []
    if isinstance(loaded, trimesh.Scene):
        for node in sorted(loaded.graph.nodes_geometry):
            transform, geom_name = loaded.graph[node]
            mesh = loaded.geometry[geom_name].copy()
            mesh.apply_transform(transform)
            meshes.append((str(node), mesh))
    elif isinstance(loaded, trimesh.Trimesh):
        meshes.append((path.stem, loaded))
    else:
        raise GeometryLoadError(f"{path.name}: unsupported mesh content {type(loaded).__name__}")
    if not meshes:
        raise GeometryLoadError(f"{path.name}: the file contains no meshes")
    for _, mesh in meshes:
        if scale != 1.0:
            mesh.apply_scale(scale)
    return meshes


def _is_inside(path: Path, root: Path) -> bool:
    return any(os.path.samefile(parent, root) for parent in path.parents if parent.exists())


def _checked_file(root: Path, relative: str) -> Path:
    posix = PurePosixPath(relative.replace("\\", "/"))
    windows = PureWindowsPath(relative)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or ".." in posix.parts:
        raise GeometryPathError(f"{relative!r}: the part file must be a relative path inside {root}")
    candidate = root / posix
    if not candidate.exists():
        raise GeometryLoadError(f"{relative!r}: file not found under {root}")
    resolved = candidate.resolve()
    if not _is_inside(resolved, root.resolve()):
        raise GeometryPathError(f"{relative!r}: resolves outside the input folder {root}")
    if not resolved.is_file():
        raise GeometryLoadError(f"{relative!r}: not a file")
    if resolved.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise GeometryLoadError(f"{relative!r}: unsupported file type (use {'/'.join(SUPPORTED_SUFFIXES)})")
    return resolved


def _directory_files(root: Path) -> List[Path]:
    found: List[Path] = []
    root_resolved = root.resolve()
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        resolved = entry.resolve()
        if not _is_inside(resolved, root_resolved):
            raise GeometryPathError(f"{entry.name}: resolves outside the input folder {root}")
        if resolved.is_file():
            found.append(resolved)
    return found


def _parts_from_file(
    path: Path, *, scale: float, manifest_key: Optional[str], used: Set[str], warnings: List[str]
) -> List[LoadedPart]:
    is_step = path.suffix.lower() in STEP_SUFFIXES
    items = _load_step(path, warnings) if is_step else _load_mesh(path, scale)
    if manifest_key is not None and len(items) > 1:
        warnings.append(
            f"{path.name}: {len(items)} bodies found, so their own names are used and {manifest_key!r} stays unloaded"
        )
    parts: List[LoadedPart] = []
    for name, shape in items:
        if manifest_key is not None and len(items) == 1:
            key = manifest_key
        else:
            key = _unique_key(sanitize_part_key(name), used)
        if is_step:
            parts.append(part_from_brep(key, shape, path))
        else:
            parts.append(part_from_mesh(key, shape, path, source_format=path.suffix.lower().lstrip(".")))
    return parts


def load_assembly(target: Union[Path, str], context: Optional[AuditContext] = None) -> LoadedAssembly:
    target = Path(target)
    unit = context.unit if context is not None else "mm"
    scale = UNIT_SCALE_TO_MM[unit]
    if not target.exists():
        raise GeometryLoadError(f"{target}: not found")
    root = target if target.is_dir() else target.parent
    declared: Dict[Path, str] = {}
    if context is not None:
        for key, cfg in sorted(context.parts.items()):
            if cfg.file is None:
                continue
            try:
                resolved = _checked_file(root, cfg.file)
            except GeometryLoadError:
                if target.is_dir():
                    raise
                continue
            if resolved in declared:
                raise GeometryLoadError(f"{cfg.file!r}: used by both {declared[resolved]!r} and {key!r}")
            declared[resolved] = key
    if target.is_dir():
        files = list(dict.fromkeys(list(declared) + _directory_files(target)))
        if not files:
            raise GeometryLoadError(f"{target}: no {'/'.join(SUPPORTED_SUFFIXES)} files found")
    else:
        if target.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise GeometryLoadError(f"{target.name}: unsupported file type (use {'/'.join(SUPPORTED_SUFFIXES)})")
        files = [target.resolve()]
    used: Set[str] = set(declared.values())
    warnings: List[str] = []
    parts: List[LoadedPart] = []
    for path in files:
        parts.extend(_parts_from_file(path, scale=scale, manifest_key=declared.get(path), used=used, warnings=warnings))
    return make_assembly(parts, unit_applied=unit, warnings=warnings)
