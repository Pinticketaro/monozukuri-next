from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
from xml.sax.saxutils import escape as _xml_escape

from .audit_manifest import (
    AXIS_VECTORS,
    BEARING_ROLES,
    BEARING_SUPPORTS,
    FASTENER_TARGET_KINDS,
    PART_KEY_RE,
    ROLES,
)
from .catalog import CatalogNotFoundError, get_catalog_item, get_fastener_spec
from .library_store import AXIS_NORM_MAX, AXIS_NORM_MIN, JOINT_KINDS, KEEPOUT_KINDS, MATERIAL_CATEGORIES
from .params_dag import VALID_PROCESSES, is_windows_reserved_stem
from .safe_expr import is_finite_real
from .synth import TAPPED_MIN_RATIO

__all__ = [
    "AssemblyResult",
    "BearingSeatResult",
    "CadError",
    "CadGeometryError",
    "CadRuntimeError",
    "CadSafetyError",
    "CadTierError",
    "CadValidationError",
    "DRIVE_LOCK_TYPES",
    "FREE_EXPORT_FORMATS",
    "FastenerPairResult",
    "FlatPatternEntry",
    "HOLE_CALLOUT_KINDS",
    "HoleCallout",
    "IoCutoutResult",
    "JointEntry",
    "Keepout",
    "PartEntry",
    "SkeletonDatums",
    "attach_linear_joint",
    "attach_revolute_joint",
    "attach_rigid_joint",
    "bearing_seat_pair",
    "build_skeleton",
    "catalog_part",
    "connect_joints",
    "export_free_formats",
    "extrusion_frame",
    "fastener_pair",
    "gt2_pulley",
    "io_cutout_pair",
    "lip_groove_pair",
    "normalize_project_output",
    "shaft_hub_pair",
    "tab_slot_pair",
]

Vec3 = Tuple[float, float, float]

DRIVE_LOCK_TYPES: FrozenSet[str] = frozenset(
    {"double_d", "single_d", "keyway", "set_screw_flat", "cross_pin", "spline"}
)
HOLE_CALLOUT_KINDS: FrozenSet[str] = frozenset(
    {"tapped", "bearing_bore", "dowel_hole", "insert_pilot", "clearance"}
)
FLAT_PATTERN_PROCESSES: FrozenSet[str] = frozenset({"laser", "cnc_2d", "sheet_metal"})
FASTENER_HEAD_TYPES: FrozenSet[str] = frozenset({"socket", "pan", "countersunk", "hex"})
FASTENER_RECESS_TYPES: FrozenSet[str] = frozenset(
    {"none", "counterbore", "bridge_counterbore", "countersink"}
)
IO_CUTOUT_SHAPES: FrozenSet[str] = frozenset({"obround", "rect", "circle"})
FREE_EXPORT_FORMATS: FrozenSet[str] = frozenset({"3mf", "stl", "glb", "svg"})
KERF_MODES: FrozenSet[str] = frozenset({"precompensated", "slicer_lightburn"})
PRINT_PROCESSES: FrozenSet[str] = frozenset({"fdm", "sla", "sls"})
CUT2D_PROCESSES: FrozenSet[str] = frozenset({"laser", "cnc_2d"})
ASSEMBLY_OUTPUT_KEYS: FrozenSet[str] = frozenset(
    {"skeleton", "parts", "keepouts", "joints", "flat_patterns", "fasteners", "external_interfaces"}
)

HOLE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")
COLOR_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}\Z")
# 理由: geometry_io.py は CAD 依存をトップレベルで読み込むため、ホスト Python 3.9 軽量 import を保つ目的で同一の部品キー上限と汎用ラベル正規表現を標準ライブラリのみで保持する
MAX_BASE_KEY_LENGTH = 120
GENERIC_LABEL_RE = re.compile(
    r"^(?:COMPOUND|COMPSOLID|SOLID|SHELL|=>\[[0-9:]*\]|Open[ _]CASCADE[ _]STEP[ _]translator[ 0-9_.]*)\Z",
    re.IGNORECASE,
)
FALLBACK_PART_KEY = "part"

# 理由: 仕様書 §2-3 (1)・(2) で定義された機械幾何の安全しきい値定数
TIP_CLEARANCE_MIN_MM = 0.3
INSERT_TIP_CLEARANCE_MIN_MM = 0.5
INSERT_DEPTH_MARGIN_MM = 1.0
BASE_PROTRUSION_TOL_MM = 0.05
COUNTERSINK_MIN_WALL_MM = 0.5
COUNTERBORE_MIN_WALL_MM = 1.2
COUNTERBORE_MIN_WALL_RATIO = 0.4
DRIVE_FLAT_MIN_STEP_MM = 0.15
TOOL_KEEPOUT_MIN_LEN_MM = 40.0
TOOL_KEEPOUT_START_OFFSET_MM = 0.05
BOOLEAN_OVERCUT_MM = 0.5
BOUNDARY_EPS = 1e-6


class CadError(ValueError):
    """Base error for CAD modeling and export operations."""


class CadValidationError(CadError):
    """Raised when inputs violate type, identifier, enum, or domain contracts."""


class CadGeometryError(CadError):
    """Raised when generated geometry violates validity or mechanical feasibility."""


class CadSafetyError(CadError):
    """Raised when a hard fabrication safety rule is violated."""


class CadTierError(CadError):
    """Raised when a Pro-tier CAD feature or export format is requested in Free mode."""


class CadRuntimeError(RuntimeError):
    """Raised when required CAD kernel libraries are unavailable at execution time."""


def _b3d() -> Any:
    try:
        import build123d
    except ImportError as exc:
        raise CadRuntimeError(
            "build123d is required for 3D CAD execution; run inside ~/.monozukuri-next/venv"
        ) from exc
    return build123d


def _shapely() -> Tuple[Any, Any]:
    try:
        from shapely import geometry as sgeom
        from shapely import ops as sops
    except ImportError as exc:
        raise CadRuntimeError(
            "shapely is required for 2D kerf compensation and SVG export; run inside ~/.monozukuri-next/venv"
        ) from exc
    return sgeom, sops


def _trimesh() -> Any:
    try:
        import trimesh
    except ImportError as exc:
        raise CadRuntimeError(
            "trimesh is required for GLB export; run inside ~/.monozukuri-next/venv"
        ) from exc
    return trimesh


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(v) for v in value)
    return value


def _sanitize_part_key(name: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "")
    text = re.sub(r"\.{2,}", "_", text)
    text = text.strip("_.-")[:MAX_BASE_KEY_LENGTH].rstrip("_.-")
    return text if text and PART_KEY_RE.match(text) else FALLBACK_PART_KEY


def _validate_part_key(key: object, label: str = "key") -> str:
    if type(key) is not str or not key:
        raise CadValidationError(f"{label} must be a non-empty string, got {key!r}")
    if len(key) > MAX_BASE_KEY_LENGTH:
        raise CadValidationError(f"{label} exceeds {MAX_BASE_KEY_LENGTH} characters: {key!r}")
    if ".." in key:
        raise CadValidationError(f"{label} must not contain '..': {key!r}")
    if key[-1] in "_.-":
        raise CadValidationError(f"{label} must not end with '_', '.', or '-': {key!r}")
    if not PART_KEY_RE.match(key):
        raise CadValidationError(f"{label} does not match part key pattern: {key!r}")
    if GENERIC_LABEL_RE.match(key):
        raise CadValidationError(f"{label} must not be a generic STEP label: {key!r}")
    if is_windows_reserved_stem(key):
        raise CadValidationError(f"{label} must not be a Windows reserved device name: {key!r}")
    if _sanitize_part_key(key) != key:
        raise CadValidationError(f"{label} is not canonical under sanitize_part_key: {key!r}")
    return key


def _require_nonempty_str(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise CadValidationError(f"{label} must be a non-empty string, got {value!r}")
    return value


def _require_finite(value: object, label: str) -> float:
    if not is_finite_real(value):
        raise CadValidationError(f"{label} must be a finite real number, got {value!r}")
    return float(value)


def _require_pos(value: object, label: str) -> float:
    num = _require_finite(value, label)
    if num <= 0.0:
        raise CadValidationError(f"{label} must be > 0, got {value!r}")
    return num


def _require_nonneg(value: object, label: str) -> float:
    num = _require_finite(value, label)
    if num < 0.0:
        raise CadValidationError(f"{label} must be >= 0, got {value!r}")
    return num


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise CadValidationError(f"{label} must be a bool, got {value!r}")
    return value


def _require_int(value: object, label: str) -> int:
    if type(value) is not int:
        raise CadValidationError(f"{label} must be an int, got {value!r}")
    return value


def _validate_vec3(value: object, label: str) -> Vec3:
    if hasattr(value, "X") and hasattr(value, "Y") and hasattr(value, "Z"):
        coords = (getattr(value, "X"), getattr(value, "Y"), getattr(value, "Z"))
    elif isinstance(value, (tuple, list)) and len(value) == 3:
        coords = (value[0], value[1], value[2])
    else:
        raise CadValidationError(f"{label} must be a 3-element numeric vector, got {value!r}")
    return (
        _require_finite(coords[0], f"{label}[0]"),
        _require_finite(coords[1], f"{label}[1]"),
        _require_finite(coords[2], f"{label}[2]"),
    )


def _normalize_axis(value: object, label: str = "axis") -> Vec3:
    if type(value) is str:
        key = value.strip().lower()
        if key in AXIS_VECTORS:
            return AXIS_VECTORS[key]
        raise CadValidationError(f"{label} string must be one of {sorted(AXIS_VECTORS)}, got {value!r}")
    vec = _validate_vec3(value, label)
    norm = math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2)
    if norm < AXIS_NORM_MIN or norm > AXIS_NORM_MAX:
        raise CadValidationError(
            f"{label} norm must be within [{AXIS_NORM_MIN}, {AXIS_NORM_MAX}], got {norm:.6g}"
        )
    return (vec[0] / norm, vec[1] / norm, vec[2] / norm)


def _validate_range2(value: object, label: str) -> Tuple[float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise CadValidationError(f"{label} must be a 2-tuple of finite numbers, got {value!r}")
    lo = _require_finite(value[0], f"{label}[0]")
    hi = _require_finite(value[1], f"{label}[1]")
    if lo > hi:
        raise CadValidationError(f"{label} lower bound {lo} exceeds upper bound {hi}")
    return (lo, hi)


def _validate_single_solid(solid: Any, label: str = "solid") -> Any:
    if solid is None:
        raise CadValidationError(f"{label} must not be None")
    if not hasattr(solid, "is_valid") or not hasattr(solid, "solids") or not hasattr(solid, "volume"):
        raise CadValidationError(f"{label} must be a B-rep solid-like object")
    raw_valid = solid.is_valid
    is_valid = bool(raw_valid() if callable(raw_valid) else raw_valid)
    if not is_valid:
        raise CadGeometryError(f"{label} is not a valid B-rep solid")
    solids = solid.solids()
    if len(solids) != 1:
        raise CadGeometryError(f"{label} must be a single connected solid, got {len(solids)} solids")
    vol = _require_finite(solid.volume, f"{label}.volume")
    if vol <= 0.0:
        raise CadGeometryError(f"{label} must have positive volume, got {vol}")
    return solid


def _fab_get(fab: Optional[Any], key: str, default: float) -> float:
    if fab is None:
        return float(default)
    source = fab
    if hasattr(fab, "fab") and not isinstance(fab, Mapping):
        source = getattr(fab, "fab")
    if isinstance(source, Mapping):
        if key in source:
            return _require_finite(source[key], f"fab.{key}")
        return float(default)
    if hasattr(source, "__contains__") and key in source:
        return _require_finite(source[key], f"fab.{key}")
    if hasattr(source, key):
        return _require_finite(getattr(source, key), f"fab.{key}")
    return float(default)


def _vec_add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec_sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec_scale(a: Vec3, s: float) -> Vec3:
    return (
        0.0 if a[0] * s == 0.0 else a[0] * s,
        0.0 if a[1] * s == 0.0 else a[1] * s,
        0.0 if a[2] * s == 0.0 else a[2] * s,
    )


def _vec_dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec_cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_unit(a: Vec3) -> Vec3:
    n = math.sqrt(_vec_dot(a, a))
    if n <= 1e-12:
        raise CadValidationError(f"cannot normalize zero-length vector {a!r}")
    return (a[0] / n, a[1] / n, a[2] / n)


def _orthonormal_basis(u: Vec3, angle_deg: float = 0.0) -> Tuple[Vec3, Vec3, Vec3]:
    ref: Vec3 = (0.0, 0.0, 1.0) if abs(u[2]) <= 0.9 else (1.0, 0.0, 0.0)
    proj = _vec_dot(ref, u)
    e1 = _vec_unit(_vec_sub(ref, _vec_scale(u, proj)))
    e2 = _vec_unit(_vec_cross(u, e1))
    if abs(angle_deg) <= 1e-12:
        return e1, e2, u
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    n1 = _vec_unit(_vec_add(_vec_scale(e1, c), _vec_scale(e2, s)))
    n2 = _vec_unit(_vec_cross(u, n1))
    return n1, n2, u


def _extract_axis(axis_obj: Any, label: str = "axis") -> Tuple[Vec3, Vec3]:
    if hasattr(axis_obj, "position") and hasattr(axis_obj, "direction"):
        origin = _validate_vec3(axis_obj.position, f"{label}.position")
        direction = _normalize_axis(axis_obj.direction, f"{label}.direction")
        return origin, direction
    if isinstance(axis_obj, (tuple, list)) and len(axis_obj) == 2:
        origin = _validate_vec3(axis_obj[0], f"{label}[0]")
        direction = _normalize_axis(axis_obj[1], f"{label}[1]")
        return origin, direction
    raise CadValidationError(f"{label} must be a build123d.Axis or (origin_mm, direction) tuple")


def _extract_location(loc: Any, label: str = "loc") -> Tuple[Vec3, Vec3, Vec3, Vec3]:
    if hasattr(loc, "location") and not hasattr(loc, "x_axis"):
        loc = loc.location
    if not (hasattr(loc, "position") and hasattr(loc, "x_axis") and hasattr(loc, "y_axis") and hasattr(loc, "z_axis")):
        raise CadValidationError(f"{label} must be a build123d.Location or Plane")
    origin = _validate_vec3(loc.position, f"{label}.position")
    x_dir = _vec_unit(_validate_vec3(loc.x_axis.direction, f"{label}.x_axis"))
    y_dir = _vec_unit(_validate_vec3(loc.y_axis.direction, f"{label}.y_axis"))
    z_dir = _vec_unit(_validate_vec3(loc.z_axis.direction, f"{label}.z_axis"))
    return origin, x_dir, y_dir, z_dir


def _as_solid(shape: Any, label: str = "shape") -> Any:
    if shape is None:
        raise CadGeometryError(f"{label} produced None")
    solids = shape.solids() if hasattr(shape, "solids") else ()
    if len(solids) != 1:
        raise CadGeometryError(f"{label} must yield a single connected solid, got {len(solids)}")
    solid = solids[0]
    _validate_single_solid(solid, label)
    return solid


@dataclass(frozen=True)
class HoleCallout:
    hole_id: str
    part_key: str
    kind: str
    spec: str
    pilot_diameter_mm: float
    depth_mm: Optional[float]
    through: bool
    origin_mm: Vec3
    axis: Vec3
    tolerance_class: Optional[str] = None
    note: str = ""

    def __post_init__(self) -> None:
        if type(self.hole_id) is not str or not HOLE_ID_RE.match(self.hole_id):
            raise CadValidationError(f"hole_id must match {HOLE_ID_RE.pattern}, got {self.hole_id!r}")
        _validate_part_key(self.part_key, "part_key")
        if type(self.kind) is not str or self.kind not in HOLE_CALLOUT_KINDS:
            raise CadValidationError(f"kind must be one of {sorted(HOLE_CALLOUT_KINDS)}, got {self.kind!r}")
        _require_nonempty_str(self.spec, "spec")
        d = _require_pos(self.pilot_diameter_mm, "pilot_diameter_mm")
        depth = None if self.depth_mm is None else _require_pos(self.depth_mm, "depth_mm")
        through = _require_bool(self.through, "through")
        origin = _validate_vec3(self.origin_mm, "origin_mm")
        axis = _normalize_axis(self.axis, "axis")
        if self.tolerance_class is not None:
            _require_nonempty_str(self.tolerance_class, "tolerance_class")
        if type(self.note) is not str:
            raise CadValidationError(f"note must be a string, got {self.note!r}")
        object.__setattr__(self, "pilot_diameter_mm", d)
        object.__setattr__(self, "depth_mm", depth)
        object.__setattr__(self, "through", through)
        object.__setattr__(self, "origin_mm", origin)
        object.__setattr__(self, "axis", axis)

    def to_dict(self) -> Dict[str, object]:
        return {
            "hole_id": self.hole_id,
            "part_key": self.part_key,
            "kind": self.kind,
            "spec": self.spec,
            "pilot_diameter_mm": self.pilot_diameter_mm,
            "depth_mm": self.depth_mm,
            "through": self.through,
            "origin_mm": list(self.origin_mm),
            "axis": list(self.axis),
            "tolerance_class": self.tolerance_class,
            "note": self.note,
        }


@dataclass(frozen=True)
class PartEntry:
    key: str
    solid: Any
    role: str = "manufactured"
    process: Optional[str] = None
    material_category: str = "other"
    laser_safe: Optional[bool] = None
    print_up: Optional[Vec3] = None
    color: Optional[str] = None
    bom_spec: Optional[Mapping[str, object]] = None
    hole_callouts: Tuple[HoleCallout, ...] = ()
    audit_flags: Mapping[str, object] = MappingProxyType({})

    def __post_init__(self) -> None:
        _validate_part_key(self.key, "key")
        _validate_single_solid(self.solid, f"PartEntry({self.key!r}).solid")
        if type(self.role) is not str or self.role not in ROLES:
            raise CadValidationError(f"role must be one of {sorted(ROLES)}, got {self.role!r}")
        if self.role == "manufactured":
            if type(self.process) is not str or self.process not in VALID_PROCESSES:
                raise CadValidationError(
                    f"manufactured part process must be one of {sorted(VALID_PROCESSES)}, got {self.process!r}"
                )
        else:
            if self.process is not None:
                raise CadValidationError(f"cots part process must be None, got {self.process!r}")
        if type(self.material_category) is not str or self.material_category not in MATERIAL_CATEGORIES:
            raise CadValidationError(
                f"material_category must be one of {sorted(MATERIAL_CATEGORIES)}, got {self.material_category!r}"
            )
        if self.laser_safe is not None:
            _require_bool(self.laser_safe, "laser_safe")
        norm_print_up = None if self.print_up is None else _normalize_axis(self.print_up, "print_up")
        if self.color is not None:
            if type(self.color) is not str or not COLOR_HEX_RE.match(self.color):
                raise CadValidationError(f"color must match #RRGGBB, got {self.color!r}")
        frozen_bom = None
        if self.bom_spec is not None:
            if not isinstance(self.bom_spec, Mapping):
                raise CadValidationError("bom_spec must be a mapping or None")
            frozen_bom = _freeze_value(self.bom_spec)
        if not isinstance(self.hole_callouts, (tuple, list)):
            raise CadValidationError("hole_callouts must be a tuple or list of HoleCallout")
        callouts_tuple = tuple(self.hole_callouts)
        for item in callouts_tuple:
            if not isinstance(item, HoleCallout):
                raise CadValidationError(f"hole_callouts entry must be HoleCallout, got {type(item).__name__}")
        if not isinstance(self.audit_flags, Mapping):
            raise CadValidationError("audit_flags must be a mapping")
        object.__setattr__(self, "print_up", norm_print_up)
        object.__setattr__(self, "bom_spec", frozen_bom)
        object.__setattr__(self, "hole_callouts", callouts_tuple)
        object.__setattr__(self, "audit_flags", _freeze_value(self.audit_flags))


@dataclass(frozen=True)
class Keepout:
    id: str
    kind: str
    parent_part: Optional[str]
    exclude_parts: Tuple[str, ...]
    solid: Any
    spec: Mapping[str, object]

    def __post_init__(self) -> None:
        _require_nonempty_str(self.id, "id")
        if type(self.kind) is not str or self.kind not in KEEPOUT_KINDS:
            raise CadValidationError(f"kind must be one of {sorted(KEEPOUT_KINDS)}, got {self.kind!r}")
        if self.parent_part is not None:
            _validate_part_key(self.parent_part, "parent_part")
        if not isinstance(self.exclude_parts, (tuple, list)):
            raise CadValidationError("exclude_parts must be a tuple or list of part keys")
        excl = tuple(_validate_part_key(p, "exclude_parts") for p in self.exclude_parts)
        if self.solid is not None:
            _validate_single_solid(self.solid, f"Keepout({self.id!r}).solid")
        if not isinstance(self.spec, Mapping):
            raise CadValidationError("spec must be a mapping")
        object.__setattr__(self, "exclude_parts", excl)
        object.__setattr__(self, "spec", _freeze_value(self.spec))


@dataclass(frozen=True)
class JointEntry:
    id: str
    parent: str
    child: str
    kind: str
    origin_mm: Vec3
    axis: Optional[Vec3] = None
    range_deg: Optional[Tuple[float, float]] = None
    range_mm: Optional[Tuple[float, float]] = None
    drive_lock: Optional[str] = None
    shaft_id: Optional[str] = None
    bearing_role: Optional[str] = None
    bearing_support: Optional[str] = None
    set_screw_origin_mm: Optional[Vec3] = None
    set_screw_axis: Optional[Vec3] = None
    flat_origin_mm: Optional[Vec3] = None
    flat_normal: Optional[Vec3] = None
    moving_parts: Tuple[str, ...] = ()
    excluded_contact_pairs: Tuple[Tuple[str, str], ...] = ()
    metadata: Mapping[str, object] = MappingProxyType({})

    def __post_init__(self) -> None:
        _require_nonempty_str(self.id, "id")
        if self.parent != "":
            _validate_part_key(self.parent, "parent")
        if self.child != "":
            _validate_part_key(self.child, "child")
        if type(self.kind) is not str or self.kind not in JOINT_KINDS:
            raise CadValidationError(f"kind must be one of {sorted(JOINT_KINDS)}, got {self.kind!r}")
        origin = _validate_vec3(self.origin_mm, "origin_mm")
        axis = None if self.axis is None else _normalize_axis(self.axis, "axis")
        r_deg = None if self.range_deg is None else _validate_range2(self.range_deg, "range_deg")
        r_mm = None if self.range_mm is None else _validate_range2(self.range_mm, "range_mm")
        if self.drive_lock is not None:
            if type(self.drive_lock) is not str or self.drive_lock not in DRIVE_LOCK_TYPES:
                raise CadValidationError(
                    f"drive_lock must be one of {sorted(DRIVE_LOCK_TYPES)}, got {self.drive_lock!r}"
                )
        if self.shaft_id is not None:
            _require_nonempty_str(self.shaft_id, "shaft_id")
        if self.bearing_role is not None:
            if type(self.bearing_role) is not str or self.bearing_role not in BEARING_ROLES:
                raise CadValidationError(
                    f"bearing_role must be one of {sorted(BEARING_ROLES)}, got {self.bearing_role!r}"
                )
        if self.bearing_support is not None:
            if type(self.bearing_support) is not str or self.bearing_support not in BEARING_SUPPORTS:
                raise CadValidationError(
                    f"bearing_support must be one of {sorted(BEARING_SUPPORTS)}, got {self.bearing_support!r}"
                )
        ss_o = None if self.set_screw_origin_mm is None else _validate_vec3(self.set_screw_origin_mm, "set_screw_origin_mm")
        ss_a = None if self.set_screw_axis is None else _normalize_axis(self.set_screw_axis, "set_screw_axis")
        fl_o = None if self.flat_origin_mm is None else _validate_vec3(self.flat_origin_mm, "flat_origin_mm")
        fl_n = None if self.flat_normal is None else _normalize_axis(self.flat_normal, "flat_normal")
        if not isinstance(self.moving_parts, (tuple, list)):
            raise CadValidationError("moving_parts must be a sequence of part keys")
        moving = tuple(_validate_part_key(p, "moving_parts") for p in self.moving_parts)
        if not isinstance(self.excluded_contact_pairs, (tuple, list)):
            raise CadValidationError("excluded_contact_pairs must be a sequence of part key pairs")
        pairs: List[Tuple[str, str]] = []
        for pair in self.excluded_contact_pairs:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise CadValidationError(f"excluded_contact_pairs entry must be a 2-tuple, got {pair!r}")
            pairs.append((_validate_part_key(pair[0], "excluded_contact_pairs[0]"), _validate_part_key(pair[1], "excluded_contact_pairs[1]")))
        if not isinstance(self.metadata, Mapping):
            raise CadValidationError("metadata must be a mapping")
        object.__setattr__(self, "origin_mm", origin)
        object.__setattr__(self, "axis", axis)
        object.__setattr__(self, "range_deg", r_deg)
        object.__setattr__(self, "range_mm", r_mm)
        object.__setattr__(self, "set_screw_origin_mm", ss_o)
        object.__setattr__(self, "set_screw_axis", ss_a)
        object.__setattr__(self, "flat_origin_mm", fl_o)
        object.__setattr__(self, "flat_normal", fl_n)
        object.__setattr__(self, "moving_parts", moving)
        object.__setattr__(self, "excluded_contact_pairs", tuple(pairs))
        object.__setattr__(self, "metadata", _freeze_value(self.metadata))


@dataclass(frozen=True)
class FlatPatternEntry:
    part_key: str
    process: str
    outer_wires: Tuple[Any, ...]
    inner_wires: Tuple[Any, ...]
    engrave_wires: Tuple[Any, ...] = ()
    bend_lines: Tuple[Mapping[str, object], ...] = ()
    thickness_mm: float = 0.0
    kerf_mm: float = 0.0
    slot_fit_mm: float = 0.0
    laser_safe: Optional[bool] = None

    def __post_init__(self) -> None:
        _validate_part_key(self.part_key, "part_key")
        if type(self.process) is not str or self.process not in FLAT_PATTERN_PROCESSES:
            raise CadValidationError(
                f"process must be one of {sorted(FLAT_PATTERN_PROCESSES)}, got {self.process!r}"
            )
        for field_name in ("outer_wires", "inner_wires", "engrave_wires"):
            val = getattr(self, field_name)
            if not isinstance(val, (tuple, list)):
                raise CadValidationError(f"{field_name} must be a tuple or list")
            object.__setattr__(self, field_name, tuple(val))
        if not isinstance(self.bend_lines, (tuple, list)):
            raise CadValidationError("bend_lines must be a tuple or list of mappings")
        frozen_bends: List[Mapping[str, object]] = []
        for entry in self.bend_lines:
            if not isinstance(entry, Mapping):
                raise CadValidationError("bend_lines entry must be a mapping")
            frozen_bends.append(_freeze_value(entry))
        t = _require_nonneg(self.thickness_mm, "thickness_mm")
        k = _require_nonneg(self.kerf_mm, "kerf_mm")
        sf = _require_finite(self.slot_fit_mm, "slot_fit_mm")
        if self.laser_safe is not None:
            _require_bool(self.laser_safe, "laser_safe")
        object.__setattr__(self, "bend_lines", tuple(frozen_bends))
        object.__setattr__(self, "thickness_mm", t)
        object.__setattr__(self, "kerf_mm", k)
        object.__setattr__(self, "slot_fit_mm", sf)


class SkeletonDatums:
    """Read-only namespace holding master skeleton datums (axes, planes, locations, coordinates)."""

    __slots__ = ("_datums",)

    def __init__(self, datums: Mapping[str, Any]) -> None:
        if not isinstance(datums, Mapping):
            raise CadValidationError("datums must be a mapping")
        cleaned: Dict[str, Any] = {}
        for k, v in datums.items():
            if type(k) is not str or not k.isidentifier() or k.startswith("_"):
                raise CadValidationError(f"invalid datum name: {k!r}")
            cleaned[k] = v
        object.__setattr__(self, "_datums", MappingProxyType(cleaned))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self._datums[name]
        except KeyError:
            raise AttributeError(f"unknown skeleton datum {name!r}") from None

    def __setattr__(self, name: str, value: Any) -> None:
        raise TypeError("SkeletonDatums is read-only; define datums via build_skeleton(...)")

    def __delattr__(self, name: str) -> None:
        raise TypeError("SkeletonDatums is read-only")

    def __getitem__(self, key: str) -> Any:
        return self._datums[key]

    def __contains__(self, key: object) -> bool:
        return key in self._datums

    def __iter__(self) -> Iterator[str]:
        return iter(self._datums)

    def __len__(self) -> int:
        return len(self._datums)

    def keys(self) -> Tuple[str, ...]:
        return tuple(self._datums.keys())

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._datums)

    def __dir__(self) -> List[str]:
        return sorted(self._datums.keys())

    def __repr__(self) -> str:
        return f"SkeletonDatums({dict(self._datums)!r})"


def build_skeleton(**datums: Any) -> SkeletonDatums:
    """Create a frozen SkeletonDatums namespace for top-down master geometry."""
    return SkeletonDatums(datums)


def attach_rigid_joint(
    part: Any,
    label: str,
    location: Any,
    *,
    parent_key: str = "",
    child_key: str = "",
    drive_lock: Optional[str] = None,
) -> JointEntry:
    """Attach a build123d RigidJoint to a part and return its matching JointEntry."""
    _require_nonempty_str(label, "label")
    origin, _, _, z_dir = _extract_location(location, "location")
    b3d = _b3d()
    loc = location.location if hasattr(location, "location") and not hasattr(location, "x_axis") else location
    b3d.RigidJoint(label, part, loc)
    kind = "driven_rigid" if drive_lock is not None else "rigid"
    return JointEntry(
        id=label,
        parent=parent_key,
        child=child_key,
        kind=kind,
        origin_mm=origin,
        axis=z_dir,
        drive_lock=drive_lock,
    )


def attach_revolute_joint(
    part: Any,
    label: str,
    axis: Any,
    angular_range: Tuple[float, float] = (0.0, 360.0),
    *,
    parent_key: str = "",
    child_key: str = "",
    bearing_role: Optional[str] = None,
    bearing_support: Optional[str] = None,
    moving_parts: Sequence[str] = (),
) -> JointEntry:
    """Attach a build123d RevoluteJoint to a part and return its matching JointEntry."""
    _require_nonempty_str(label, "label")
    origin, direction = _extract_axis(axis, "axis")
    r_deg = _validate_range2(angular_range, "angular_range")
    b3d = _b3d()
    b3d_axis = b3d.Axis(origin, direction)
    b3d.RevoluteJoint(label, part, axis=b3d_axis, angular_range=r_deg)
    return JointEntry(
        id=label,
        parent=parent_key,
        child=child_key,
        kind="revolute",
        origin_mm=origin,
        axis=direction,
        range_deg=r_deg,
        bearing_role=bearing_role,
        bearing_support=bearing_support,
        moving_parts=tuple(moving_parts),
    )


def attach_linear_joint(
    part: Any,
    label: str,
    axis: Any,
    linear_range: Tuple[float, float],
    *,
    parent_key: str = "",
    child_key: str = "",
    moving_parts: Sequence[str] = (),
) -> JointEntry:
    """Attach a build123d LinearJoint to a part and return its matching JointEntry."""
    _require_nonempty_str(label, "label")
    origin, direction = _extract_axis(axis, "axis")
    r_mm = _validate_range2(linear_range, "linear_range")
    b3d = _b3d()
    b3d_axis = b3d.Axis(origin, direction)
    b3d.LinearJoint(label, part, axis=b3d_axis, linear_range=r_mm)
    return JointEntry(
        id=label,
        parent=parent_key,
        child=child_key,
        kind="linear",
        origin_mm=origin,
        axis=direction,
        range_mm=r_mm,
        moving_parts=tuple(moving_parts),
    )


def connect_joints(
    parent_part: Any,
    parent_label: str,
    child_part: Any,
    child_label: str,
    *,
    position: Optional[float] = None,
    angle: Optional[float] = None,
) -> None:
    """Connect two parts via their named build123d joints."""
    _require_nonempty_str(parent_label, "parent_label")
    _require_nonempty_str(child_label, "child_label")
    if position is not None and angle is not None:
        raise CadValidationError("specify at most one of position or angle")
    if position is not None:
        position = _require_finite(position, "position")
    if angle is not None:
        angle = _require_finite(angle, "angle")
    parent_joints = getattr(parent_part, "joints", None)
    child_joints = getattr(child_part, "joints", None)
    if not isinstance(parent_joints, Mapping) or parent_label not in parent_joints:
        raise CadValidationError(f"parent_part has no joint {parent_label!r}")
    if not isinstance(child_joints, Mapping) or child_label not in child_joints:
        raise CadValidationError(f"child_part has no joint {child_label!r}")
    p_joint = parent_joints[parent_label]
    c_joint = child_joints[child_label]
    if position is not None:
        p_joint.connect_to(c_joint, position=position)
    elif angle is not None:
        p_joint.connect_to(c_joint, angle=angle)
    else:
        p_joint.connect_to(c_joint)


def _locate_shape(shape: Any, loc: Optional[Any]) -> Any:
    if loc is None:
        return shape
    b3d = _b3d()
    target = loc.location if hasattr(loc, "location") and not hasattr(loc, "x_axis") else loc
    if not isinstance(target, b3d.Location):
        raise CadValidationError(f"loc must be a build123d.Location or Plane, got {type(loc).__name__}")
    return shape.moved(target)


def _make_d_shaft_solid(
    diameter_mm: float,
    length_mm: float,
    *,
    drive: str = "round",
    flat_across_mm: Optional[float] = None,
) -> Any:
    b3d = _b3d()
    r = diameter_mm / 2.0
    base = b3d.Cylinder(
        radius=r,
        height=length_mm,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    )
    if drive == "double_d" and flat_across_mm is not None:
        clip = b3d.Box(
            flat_across_mm,
            diameter_mm + 2.0,
            length_mm + 2.0,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -1.0))
        return _as_solid(base & clip, "double_d_shaft")
    if drive == "single_d" and flat_across_mm is not None:
        x_flat = flat_across_mm - r
        w = diameter_mm + 2.0
        clip = b3d.Box(
            w,
            diameter_mm + 2.0,
            length_mm + 2.0,
            align=(b3d.Align.MAX, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(x_flat, 0.0, -1.0))
        return _as_solid(base & clip, "single_d_shaft")
    return _as_solid(base, "round_shaft")


def extrusion_frame(
    profile: str = "2020",
    length_mm: float = 100.0,
    *,
    loc: Optional[Any] = None,
    detailed_slots: bool = True,
) -> Any:
    """Build a 1515, 2020, or 2040 aluminum T-slot extrusion B-rep solid."""
    _require_nonempty_str(profile, "profile")
    length = _require_pos(length_mm, "length_mm")
    _require_bool(detailed_slots, "detailed_slots")
    norm = profile.strip().lower()
    item_id = norm if norm.endswith("_profile") else f"{norm}_profile"
    try:
        item = get_catalog_item("extrusion", item_id)
    except CatalogNotFoundError as exc:
        raise CadValidationError(f"unsupported extrusion profile: {profile!r}") from exc
    if item.metadata.get("kind") != "profile":
        raise CadValidationError(f"extrusion item {item_id!r} is not a profile")
    b3d = _b3d()
    w = float(item.dims_mm["width_mm"])
    h = float(item.dims_mm["height_mm"])
    slot_w = float(item.dims_mm["slot_w_mm"])
    slot_d = float(item.dims_mm["slot_depth_mm"])
    bore_d = float(item.dims_mm["center_bore_d_mm"])

    solid = b3d.Box(w, h, length, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
    if detailed_slots:
        cutters: List[Any] = []
        cut_h = length + 2.0 * BOOLEAN_OVERCUT_MM
        z_off = -BOOLEAN_OVERCUT_MM
        cell = min(w, h)
        nx = max(1, int(round(w / cell)))
        ny = max(1, int(round(h / cell)))
        x_centers = [(i - (nx - 1) / 2.0) * cell for i in range(nx)]
        y_centers = [(j - (ny - 1) / 2.0) * cell for j in range(ny)]

        for cx in x_centers:
            for cy in y_centers:
                cutters.append(
                    b3d.Cylinder(
                        radius=bore_d / 2.0,
                        height=cut_h,
                        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
                    ).moved(b3d.Pos(cx, cy, z_off))
                )

        # 理由: 4 隅の対角ウェブを切り離さない幅上限 2*(cell/2 - slot_d) - 0.8 以内に T スロット内部ポケットを収め、単一連結ソリッドを保つ
        max_pocket_w = 2.0 * (cell / 2.0 - slot_d) - 0.8
        pocket_w = min(slot_w * 1.5, max(slot_w, max_pocket_w))
        throat_d = slot_d * 0.35
        pocket_d = slot_d - throat_d
        for cx in x_centers:
            for sign in (-1.0, 1.0):
                y_face = sign * (h / 2.0)
                cutters.append(
                    b3d.Box(slot_w, throat_d + 1.0, cut_h, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
                    .moved(b3d.Pos(cx, y_face - sign * (throat_d - 0.5) / 2.0, z_off))
                )
                cutters.append(
                    b3d.Box(pocket_w, pocket_d, cut_h, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
                    .moved(b3d.Pos(cx, y_face - sign * (throat_d + pocket_d / 2.0), z_off))
                )
        for cy in y_centers:
            for sign in (-1.0, 1.0):
                x_face = sign * (w / 2.0)
                cutters.append(
                    b3d.Box(throat_d + 1.0, slot_w, cut_h, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
                    .moved(b3d.Pos(x_face - sign * (throat_d - 0.5) / 2.0, cy, z_off))
                )
                cutters.append(
                    b3d.Box(pocket_d, pocket_w, cut_h, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
                    .moved(b3d.Pos(x_face - sign * (throat_d + pocket_d / 2.0), cy, z_off))
                )
        fused_cutter = cutters[0]
        for c in cutters[1:]:
            fused_cutter = fused_cutter + c
        solid = solid - fused_cutter

    solid = _as_solid(solid, f"extrusion_frame({profile!r})")
    return _as_solid(_locate_shape(solid, loc), f"extrusion_frame({profile!r})")


def gt2_pulley(
    teeth: int = 20,
    bore_d: float = 5.0,
    *,
    belt_w: float = 6.0,
    drive: str = "set_screw_flat",
    flat_across: Optional[float] = None,
    loc: Optional[Any] = None,
) -> Any:
    """Build a GT2 timing pulley B-rep solid with a mandatory positive-lock bore."""
    z_teeth = _require_int(teeth, "teeth")
    if z_teeth < 12:
        raise CadValidationError(f"teeth must be >= 12, got {teeth!r}")
    b_d = _require_pos(bore_d, "bore_d")
    b_w = _require_pos(belt_w, "belt_w")
    if type(drive) is not str or drive not in DRIVE_LOCK_TYPES:
        raise CadValidationError(f"drive must be one of {sorted(DRIVE_LOCK_TYPES)}, got {drive!r}")

    pitch_d = (2.0 * float(z_teeth)) / math.pi
    # 理由: Gates PowerGrip 2GT 規格のピッチライン差 2 * 0.254 = 0.508 mm による歯先外径
    od = pitch_d - 0.508
    if b_d >= od - 1.0:
        raise CadGeometryError(f"bore_d {b_d} mm is too large for GT2 {z_teeth}T pulley OD {od:.2f} mm")

    flange_od = od + 3.8
    hub_od = max(b_d + 4.0, min(flange_od, od + 2.0))
    flange_t = 1.2
    belt_zone_w = b_w + 1.0
    hub_h = 6.0
    total_w = 2.0 * flange_t + belt_zone_w + hub_h

    cat_id = f"gt2_{z_teeth}t_b{int(round(b_d))}"
    if abs(b_d - round(b_d)) <= 1e-6 and abs(b_w - 6.0) <= 1e-6:
        try:
            cat_item = get_catalog_item("pulley_belt", cat_id)
            flange_od = float(cat_item.dims_mm["flange_od_mm"])
            hub_od = float(cat_item.dims_mm["hub_od_mm"])
            total_w = float(cat_item.dims_mm["total_w_mm"])
            hub_h = max(3.5, total_w - 2.0 * flange_t - belt_zone_w)
        except CatalogNotFoundError:
            pass

    b3d = _b3d()
    z0 = 0.0
    hub_cyl = b3d.Cylinder(
        radius=hub_od / 2.0,
        height=hub_h + 0.2,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, z0))
    flange1 = b3d.Cylinder(
        radius=flange_od / 2.0,
        height=flange_t,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, hub_h))
    tooth_cyl = b3d.Cylinder(
        radius=od / 2.0,
        height=belt_zone_w + 0.4,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, hub_h + flange_t - 0.2))
    flange2 = b3d.Cylinder(
        radius=flange_od / 2.0,
        height=flange_t,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, total_w - flange_t))

    body = _as_solid(hub_cyl + flange1 + tooth_cyl + flange2, "gt2_pulley_body")
    if drive in ("set_screw_flat", "cross_pin"):
        cut_hub, _, _ = shaft_hub_pair(
            body,
            ((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
            (0.0, hub_h),
            b_d,
            drive=drive,
            flat_across=flat_across,
            fit_clr=0.10,
            hub_part_key="gt2_pulley",
            shaft_part_key="pulley_shaft",
            joint_id="gt2_pulley_drive",
        )
        full_bore = b3d.Cylinder(
            radius=(b_d + 0.20) / 2.0,
            height=total_w + 2.0 * BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
        cut_hub = _as_solid(cut_hub - full_bore, "gt2_pulley_full_bore")
    else:
        cut_hub, _, _ = shaft_hub_pair(
            body,
            ((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
            (0.0, total_w),
            b_d,
            drive=drive,
            flat_across=flat_across,
            fit_clr=0.10,
            hub_part_key="gt2_pulley",
            shaft_part_key="pulley_shaft",
            joint_id="gt2_pulley_drive",
        )
    return _as_solid(_locate_shape(cut_hub, loc), "gt2_pulley")


def catalog_part(
    category: str,
    item_id: str,
    *,
    length_mm: Optional[float] = None,
    loc: Optional[Any] = None,
    simplified: bool = False,
) -> Tuple[Any, Keepout, Dict[str, object]]:
    """Generate a watertight B-rep solid, cots_max Keepout, and BOM metadata from the built-in catalog."""
    _require_bool(simplified, "simplified")
    if length_mm is not None:
        length_mm = _require_pos(length_mm, "length_mm")
    item = get_catalog_item(category, item_id)
    b3d = _b3d()
    d = item.dims_mm
    meta = item.metadata
    solid: Any
    eff_length = length_mm

    if item.category == "actuator":
        if item.item_id == "nema17_40mm":
            bw = float(d["body_w_mm"])
            bh = float(d["body_h_mm"])
            bl = float(d["body_len_mm"])
            boss_d = float(d["pilot_boss_d_mm"])
            boss_h = float(d["pilot_boss_h_mm"])
            sd = float(d["shaft_d_mm"])
            sl = float(d["shaft_len_mm"])
            sf = float(d["shaft_flat_mm"])
            body = b3d.Box(bw, bh, bl, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX))
            boss = b3d.Cylinder(
                radius=boss_d / 2.0,
                height=boss_h + 0.5,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(0.0, 0.0, -0.5))
            shaft = _make_d_shaft_solid(sd, sl + 0.5, drive="single_d", flat_across_mm=sf).moved(
                b3d.Pos(0.0, 0.0, -0.5)
            )
            solid = body + boss + shaft
        elif item.item_id == "28byj48":
            bd = float(d["body_d_mm"])
            bl = float(d["body_len_mm"])
            fspan = float(d["flange_span_mm"])
            sd = float(d["shaft_d_mm"])
            sl = float(d["shaft_len_mm"])
            sf = float(d["shaft_flat_mm"])
            off = d["shaft_offset_mm"]
            body = b3d.Cylinder(
                radius=bd / 2.0,
                height=bl,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
            )
            flange = b3d.Box(fspan, 7.0, 1.0, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX))
            shaft = _make_d_shaft_solid(sd, sl + 0.5, drive="double_d", flat_across_mm=sf).moved(
                b3d.Pos(float(off[0]), float(off[1]), -0.5)
            )
            solid = body + flange + shaft
        else:
            bl = float(d["body_l_mm"])
            bw = float(d["body_w_mm"])
            bh = float(d["body_h_mm"])
            fl = float(d["flange_l_mm"])
            sd = float(d["shaft_d_mm"])
            sl = float(d["shaft_len_mm"])
            off = d["shaft_offset_mm"]
            total_h = float(item.max_dims_mm[2])
            boss_h = max(0.5, total_h - bh - sl)
            body = b3d.Box(bl, bw, bh, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN))
            flange = b3d.Box(fl, bw, 2.5, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN)).moved(
                b3d.Pos(0.0, 0.0, bh - 6.5)
            )
            boss = b3d.Cylinder(
                radius=min(bw / 2.0, 5.8),
                height=boss_h + 0.5,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(float(off[0]), float(off[1]), bh - 0.5))
            shaft = b3d.Cylinder(
                radius=sd / 2.0,
                height=sl + 0.5,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(float(off[0]), float(off[1]), bh + boss_h - 0.5))
            solid = body + flange + boss + shaft
    elif item.category == "bearing":
        id_d = float(d["id_mm"])
        od_d = float(d["od_mm"])
        w = float(d["width_mm"])
        outer = b3d.Cylinder(
            radius=od_d / 2.0,
            height=w,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        )
        if "flange_od_mm" in d and "flange_w_mm" in d:
            f_od = float(d["flange_od_mm"])
            f_w = float(d["flange_w_mm"])
            flange = b3d.Cylinder(
                radius=f_od / 2.0,
                height=f_w,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
            ).moved(b3d.Pos(0.0, 0.0, w / 2.0))
            outer = outer + flange
        bore = b3d.Cylinder(
            radius=id_d / 2.0,
            height=w + 2.0,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        )
        solid = outer - bore
    elif item.category == "linear_bushing":
        id_d = float(d["shaft_d_mm"])
        od_d = float(d["od_mm"])
        ln = float(d["length_mm"])
        outer = b3d.Cylinder(
            radius=od_d / 2.0,
            height=ln,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        )
        bore = b3d.Cylinder(
            radius=id_d / 2.0,
            height=ln + 2.0,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        )
        solid = outer - bore
    elif item.category == "shaft":
        sd = float(d["nominal_d_mm"])
        ln = float(length_mm if length_mm is not None else meta.get("reference_length_mm", 100.0))
        eff_length = ln
        solid = _make_d_shaft_solid(sd, ln, drive="round")
    elif item.category == "extrusion":
        ekind = meta.get("kind")
        if ekind == "profile":
            ln = float(length_mm if length_mm is not None else meta.get("reference_length_mm", 100.0))
            eff_length = ln
            solid = extrusion_frame(item.item_id, ln, detailed_slots=not simplified)
        elif ekind == "t_nut":
            solid = b3d.Box(
                float(d["body_w_mm"]),
                float(d["body_l_mm"]),
                float(d["body_h_mm"]),
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            )
        else:
            w = float(d["width_mm"])
            h = float(d["height_mm"])
            dp = float(d["depth_mm"])
            t = 4.0
            a = b3d.Box(w, t, dp, align=(b3d.Align.MIN, b3d.Align.MIN, b3d.Align.MIN))
            b = b3d.Box(t, h, dp, align=(b3d.Align.MIN, b3d.Align.MIN, b3d.Align.MIN))
            solid = a + b
    elif item.category == "pulley_belt":
        solid = gt2_pulley(
            int(d["teeth"]),
            float(d["bore_d_mm"]),
            belt_w=float(d["belt_w_mm"]),
            drive="set_screw_flat",
        )
    elif item.category == "fastener":
        fkind = meta.get("kind")
        if fkind == "metric_screw":
            nd = float(d["nominal_d_mm"])
            ln = float(length_mm if length_mm is not None else d["standard_lengths_mm"][0])
            eff_length = ln
            sh = d["socket_head"]
            head = b3d.Cylinder(
                radius=float(sh["dk"]) / 2.0,
                height=float(sh["k"]),
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
            )
            shank = b3d.Cylinder(
                radius=nd / 2.0,
                height=ln + 0.2,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(0.0, 0.0, -0.2))
            solid = head + shank
        elif fkind == "dowel_pin":
            nd = float(d["nominal_d_mm"])
            ln = float(length_mm if length_mm is not None else d["standard_lengths_mm"][0])
            eff_length = ln
            solid = b3d.Cylinder(
                radius=nd / 2.0,
                height=ln,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            )
        else:
            od_d = float(d["od_mm"])
            gd = float(d["groove_d_mm"])
            th = float(d["thickness_mm"])
            ring = b3d.Cylinder(
                radius=od_d / 2.0,
                height=th,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
            ) - b3d.Cylinder(
                radius=gd / 2.0,
                height=th + 2.0,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
            )
            gap = b3d.Box(
                od_d,
                gd * 0.7,
                th + 2.0,
                align=(b3d.Align.MIN, b3d.Align.CENTER, b3d.Align.CENTER),
            )
            solid = ring - gap
    else:
        mx, my, mz = item.max_dims_mm
        solid = b3d.Box(mx, my, mz, align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER))

    solid = _as_solid(solid, f"catalog_part({category!r}, {item_id!r})")
    bb = solid.bounding_box()
    env_x = max(bb.size.X, float(item.max_dims_mm[0]))
    env_y = max(bb.size.Y, float(item.max_dims_mm[1]))
    env_z = max(bb.size.Z, float(eff_length if eff_length is not None and item.category in ("shaft", "extrusion") else item.max_dims_mm[2]))
    center_local = ((bb.min.X + bb.max.X) / 2.0, (bb.min.Y + bb.max.Y) / 2.0, (bb.min.Z + bb.max.Z) / 2.0)
    keepout_box = b3d.Box(
        env_x,
        env_y,
        env_z,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
    ).moved(b3d.Pos(*center_local))

    solid_placed = _as_solid(_locate_shape(solid, loc), f"catalog_part({category!r}, {item_id!r})")
    keepout_placed = _as_solid(_locate_shape(keepout_box, loc), f"catalog_part_keepout({item_id!r})")

    if loc is not None:
        origin_loc, x_dir, y_dir, z_dir = _extract_location(loc, "loc")
        ko_origin = _vec_add(
            origin_loc,
            _vec_add(
                _vec_add(_vec_scale(x_dir, center_local[0]), _vec_scale(y_dir, center_local[1])),
                _vec_scale(z_dir, center_local[2]),
            ),
        )
        ko_dir = z_dir
        ko_up = y_dir
    else:
        ko_origin = center_local
        ko_dir = (0.0, 0.0, 1.0)
        ko_up = (0.0, 1.0, 0.0)

    part_key = _sanitize_part_key(f"{item.category}_{item.item_id}")
    keepout = Keepout(
        id=f"{part_key}_cots_max",
        kind="cots_max",
        parent_part=part_key,
        exclude_parts=(part_key,),
        solid=keepout_placed,
        spec={
            "shape": "box",
            "origin_mm": list(ko_origin),
            "size_mm": [env_x, env_y, env_z],
            "direction": list(ko_dir),
            "up_axis": list(ko_up),
        },
    )
    bom_spec: Dict[str, object] = {
        "category": item.category,
        "item_id": item.item_id,
        "standard": item.standard,
        "display_name": item.display_name,
        "bom_name": item.bom_name,
        "max_dims_mm": [env_x, env_y, env_z],
    }
    if eff_length is not None:
        bom_spec["length_mm"] = eff_length
    return solid_placed, keepout, bom_spec


@dataclass(frozen=True)
class FastenerPairResult:
    part_through: Any
    part_target: Any
    hw_solid: Any
    tool_keepout: Keepout
    hole_callouts: Tuple[HoleCallout, ...]
    fastener_meta: Mapping[str, object]


def _local_z_range_along_ray(part: Any, loc: Any, ray_len: float) -> Optional[Tuple[float, float]]:
    b3d = _b3d()
    probe = b3d.Cylinder(
        radius=0.15,
        height=ray_len,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(loc)
    inter = part & probe
    solids = inter.solids() if hasattr(inter, "solids") else ()
    if not solids:
        return None
    if float(inter.volume) <= 1e-6:
        return None
    local_inter = inter.moved(loc.inverse())
    bb = local_inter.bounding_box()
    return (float(bb.min.Z), float(bb.max.Z))


def _hex_prism(across_flats: float, height: float, z_start: float) -> Any:
    b3d = _b3d()
    circum_r = across_flats / math.sqrt(3.0)
    pts = [
        (circum_r * math.cos(math.radians(60.0 * i + 30.0)), circum_r * math.sin(math.radians(60.0 * i + 30.0)))
        for i in range(6)
    ]
    wire = b3d.Wire.make_polygon([b3d.Vector(x, y, z_start) for x, y in pts], close=True)
    face = b3d.Face(wire)
    return _as_solid(b3d.extrude(face, amount=height), "hex_prism")


def _circle_rect_intersection_prism(
    circle_d: float,
    rect_x: float,
    rect_y: float,
    z_start: float,
    z_end: float,
) -> Any:
    b3d = _b3d()
    h = z_end - z_start
    cyl = b3d.Cylinder(
        radius=circle_d / 2.0,
        height=h,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, z_start))
    box = b3d.Box(
        rect_x,
        rect_y,
        h + 0.4,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, z_start - 0.2))
    return _as_solid(cyl & box, "bridge_step_prism")


def fastener_pair(
    part_through: Any,
    part_target: Any,
    loc: Any,
    size: str,
    length: float,
    *,
    head: str = "socket",
    recess: str = "none",
    target_kind: str = "tapped",
    fab: Optional[Any] = None,
    clearance_class: int = 2,
    through_thickness_mm: Optional[float] = None,
    blind_depth_mm: Optional[float] = None,
    use_washer: bool = False,
    flush_margin_mm: float = 0.2,
    bridge_layer_height_mm: float = 0.20,
    resting_plane_z: Optional[float] = 0.0,
    through_part_key: str = "part_through",
    target_part_key: str = "part_target",
    fastener_part_key: str = "fastener_hw",
    hole_id: str = "H01",
    fastener_id: str = "F01",
    target_material_category: str = "other",
) -> FastenerPairResult:
    """Cut matched clearance/recess and target holes, build hardware solid, tool keepout, and K3 metadata."""
    _validate_single_solid(part_through, "part_through")
    _validate_single_solid(part_target, "part_target")
    p_loc, x_dir, y_dir, z_dir = _extract_location(loc, "loc")
    try:
        spec = get_fastener_spec(size)
    except CatalogNotFoundError as exc:
        raise CadValidationError(f"unsupported fastener size: {size!r}") from exc
    size_canon = str(spec["thread"])
    len_mm = _require_pos(length, "length")
    if type(head) is not str or head not in FASTENER_HEAD_TYPES:
        raise CadValidationError(f"head must be one of {sorted(FASTENER_HEAD_TYPES)}, got {head!r}")
    if type(recess) is not str or recess not in FASTENER_RECESS_TYPES:
        raise CadValidationError(f"recess must be one of {sorted(FASTENER_RECESS_TYPES)}, got {recess!r}")
    if type(target_kind) is not str or target_kind not in FASTENER_TARGET_KINDS:
        raise CadValidationError(
            f"target_kind must be one of {sorted(FASTENER_TARGET_KINDS)}, got {target_kind!r}"
        )
    clr_cls = _require_int(clearance_class, "clearance_class")
    if clr_cls not in (1, 2, 3):
        raise CadValidationError(f"clearance_class must be 1, 2, or 3, got {clearance_class!r}")
    _require_bool(use_washer, "use_washer")
    flush_m = _require_nonneg(flush_margin_mm, "flush_margin_mm")
    bridge_lh = _require_pos(bridge_layer_height_mm, "bridge_layer_height_mm")
    if resting_plane_z is not None:
        resting_plane_z = _require_finite(resting_plane_z, "resting_plane_z")
    _validate_part_key(through_part_key, "through_part_key")
    _validate_part_key(target_part_key, "target_part_key")
    _validate_part_key(fastener_part_key, "fastener_part_key")
    if type(hole_id) is not str or not HOLE_ID_RE.match(hole_id):
        raise CadValidationError(f"hole_id must match {HOLE_ID_RE.pattern}, got {hole_id!r}")
    _require_nonempty_str(fastener_id, "fastener_id")
    if type(target_material_category) is not str or target_material_category not in MATERIAL_CATEGORIES:
        raise CadValidationError(
            f"target_material_category must be one of {sorted(MATERIAL_CATEGORIES)}, got {target_material_category!r}"
        )
    if head == "countersunk":
        if recess != "countersink" or use_washer:
            raise CadValidationError("countersunk head requires recess='countersink' and use_washer=False")
    elif recess == "countersink":
        raise CadValidationError("recess='countersink' is only valid for head='countersunk'")
    if through_thickness_mm is not None:
        t_through = _require_pos(through_thickness_mm, "through_thickness_mm")
    else:
        t_through = 0.0
    if blind_depth_mm is not None:
        blind_depth_mm = _require_pos(blind_depth_mm, "blind_depth_mm")

    b3d = _b3d()
    loc_b3d = loc.location if hasattr(loc, "location") and not hasattr(loc, "x_axis") else loc
    ray_len = max(500.0, len_mm * 4.0)
    target_z_range = _local_z_range_along_ray(part_target, loc_b3d, ray_len)
    through_z_range = _local_z_range_along_ray(part_through, loc_b3d, ray_len)

    if through_thickness_mm is None:
        if target_z_range is not None and target_z_range[0] > BOUNDARY_EPS:
            t_through = target_z_range[0]
        elif through_z_range is not None and through_z_range[1] > BOUNDARY_EPS:
            t_through = through_z_range[1]
        else:
            raise CadGeometryError("could not measure through_thickness_mm along fastener axis")

    d_nom = float(spec["nominal_d_mm"])
    pitch = float(spec["pitch_mm"])
    hole_xy_comp = _fab_get(fab, "hole_xy_comp", 0.0)
    clr_fit = _fab_get(fab, "clr_fit", 0.20)
    d_clr = float(spec["clearance_mm"][clr_cls]) + hole_xy_comp
    if d_clr <= BOUNDARY_EPS:
        raise CadValidationError(f"effective clearance hole diameter {d_clr:.3f} mm must be > 0")
    wall_t = (
        min(t_through, through_z_range[1])
        if (through_thickness_mm is None and through_z_range is not None)
        else t_through
    )
    w_od = float(spec["washer"]["od"])
    w_t = float(spec["washer"]["t"]) if use_washer else 0.0

    if head == "socket":
        head_d = float(spec["socket_head"]["dk"])
        head_k = float(spec["socket_head"]["k"])
    elif head == "pan":
        head_d = float(spec["pan_head"]["dk"])
        head_k = float(spec["pan_head"]["k"])
    elif head == "countersunk":
        head_d = float(spec["csk_head"]["dk"])
        head_k = float(spec["csk_head"]["k"])
    else:
        head_s = float(spec["hex_head"]["s"])
        head_d = head_s * 2.0 / math.sqrt(3.0)
        head_k = float(spec["hex_head"]["k"])

    d_cb = max(
        float(spec["counterbore_d_mm"]),
        head_d + 0.6,
        (w_od + 0.6) if use_washer else 0.0,
    )

    through_cut_end = max(t_through, through_z_range[1] if through_z_range is not None else t_through) + BOOLEAN_OVERCUT_MM
    through_cutter = b3d.Cylinder(
        radius=d_clr / 2.0,
        height=through_cut_end + BOOLEAN_OVERCUT_MM,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))

    if recess == "none":
        seat_z = -w_t
        t_eff = t_through + w_t
    elif recess in ("counterbore", "bridge_counterbore"):
        h_cb = head_k + w_t + flush_m
        total_recess = h_cb + (2.0 * bridge_lh if recess == "bridge_counterbore" else 0.0)
        min_wall = max(COUNTERBORE_MIN_WALL_MM, COUNTERBORE_MIN_WALL_RATIO * d_nom)
        if wall_t - total_recess < min_wall - BOUNDARY_EPS:
            raise CadGeometryError(
                f"recess_breakthrough: remaining wall {wall_t - total_recess:.3f} mm < {min_wall:.3f} mm"
            )
        cb_cyl = b3d.Cylinder(
            radius=d_cb / 2.0,
            height=h_cb + BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
        through_cutter = through_cutter + cb_cyl
        if recess == "bridge_counterbore":
            # 理由: 仕様書 §2-3 (1) 3。共面ブーリアン破綻を防ぐため、第 1 段・第 2 段ブリッジ形状も z = -0.5 から一体 fuse して 1 回で減算する
            step1 = _circle_rect_intersection_prism(
                d_cb, d_cb, d_clr, -BOOLEAN_OVERCUT_MM, h_cb + bridge_lh
            )
            step2 = _circle_rect_intersection_prism(
                d_cb, d_clr, d_clr, -BOOLEAN_OVERCUT_MM, h_cb + 2.0 * bridge_lh
            )
            through_cutter = through_cutter + step1 + step2
        seat_z = h_cb - w_t
        t_eff = t_through - h_cb + w_t
    else:
        csk_cone_h = max(head_k, (head_d - d_clr) / 2.0)
        h_csk = csk_cone_h + flush_m
        if wall_t - h_csk < COUNTERSINK_MIN_WALL_MM - BOUNDARY_EPS:
            raise CadGeometryError(
                f"recess_breakthrough: remaining wall {wall_t - h_csk:.3f} mm < {COUNTERSINK_MIN_WALL_MM:.3f} mm"
            )
        # 理由: 頂角 90 度の円錐座ぐり上面を z = -0.5 まで延長して面共面エラーを回避する
        top_r = head_d / 2.0 + flush_m + BOOLEAN_OVERCUT_MM
        cone_h = top_r - d_clr / 2.0
        if cone_h <= BOUNDARY_EPS:
            raise CadGeometryError(
                f"countersink clearance diameter {d_clr:.3f} mm exceeds head diameter {head_d:.3f} mm"
            )
        csk_cone = b3d.Cone(
            bottom_radius=top_r,
            top_radius=d_clr / 2.0,
            height=cone_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
        through_cutter = through_cutter + csk_cone
        seat_z = flush_m
        t_eff = t_through - flush_m

    engagement_mm = len_mm - t_eff
    if engagement_mm <= BOUNDARY_EPS:
        raise CadGeometryError(
            f"screw length {len_mm:.2f} mm does not reach target part (t_eff={t_eff:.2f} mm)"
        )

    part_through_cut = _as_solid(part_through - through_cutter.moved(loc_b3d), "part_through_cut")

    hole_callouts: List[HoleCallout] = []
    hole_depth_out: Optional[float] = None
    insert_len_out: Optional[float] = None
    nut_z_start: Optional[float] = None
    target_origin_world = _vec_add(p_loc, _vec_scale(z_dir, t_through))

    if target_kind == "tapped":
        d_tap = float(spec["tap_drill_mm"])
        min_ratio = float(TAPPED_MIN_RATIO[target_material_category])
        if engagement_mm < min_ratio * d_nom - BOUNDARY_EPS:
            raise CadGeometryError(
                f"insufficient tapped engagement {engagement_mm:.3f} mm < {min_ratio * d_nom:.3f} mm "
                f"({min_ratio}d for {target_material_category})"
            )
        if blind_depth_mm is not None:
            hole_depth_out = blind_depth_mm
            if hole_depth_out - engagement_mm < TIP_CLEARANCE_MIN_MM - BOUNDARY_EPS:
                raise CadGeometryError(
                    f"blind tapped hole bottoms out: depth {hole_depth_out:.3f} - engagement "
                    f"{engagement_mm:.3f} < {TIP_CLEARANCE_MIN_MM} mm"
                )
        else:
            hole_depth_out = engagement_mm + max(1.0, 0.5 * d_nom)
        # 理由: 118 度標準ドリル先端円錐（半頂角 59 度）で頂点半径 0.0 を使うと OCCT 特異点により K8-mesh のテッセレーションが非水密になるため、実ドリルのチゼルエッジ相当の極小先端半径を与える
        tip_r = min(0.05, d_tap * 0.05)
        cone_h = (d_tap / 2.0 - tip_r) / math.tan(math.radians(59.0))
        tap_cyl = b3d.Cylinder(
            radius=d_tap / 2.0,
            height=hole_depth_out + BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, t_through - BOOLEAN_OVERCUT_MM))
        tip_cone = b3d.Cone(
            bottom_radius=d_tap / 2.0,
            top_radius=tip_r,
            height=cone_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, t_through + hole_depth_out))
        target_cutter = tap_cyl + tip_cone
        hole_callouts.append(
            HoleCallout(
                hole_id=hole_id,
                part_key=target_part_key,
                kind="tapped",
                spec=f"{size_canon}x{pitch:g}",
                pilot_diameter_mm=d_tap,
                depth_mm=hole_depth_out,
                through=False,
                origin_mm=target_origin_world,
                axis=z_dir,
            )
        )
    elif target_kind == "insert":
        ins = spec["insert"]
        fab_ins_key = f"insert_hole_{size_canon.lower().replace('.', '_')}"
        pilot_d = _fab_get(fab, fab_ins_key, float(ins["pilot_d"]))
        insert_len_out = float(ins["len"])
        if engagement_mm < insert_len_out - BOUNDARY_EPS:
            raise CadGeometryError(
                f"insufficient insert engagement {engagement_mm:.3f} mm < insert length {insert_len_out:.3f} mm"
            )
        min_depth = max(engagement_mm + INSERT_TIP_CLEARANCE_MIN_MM, insert_len_out + INSERT_DEPTH_MARGIN_MM)
        if blind_depth_mm is not None:
            if blind_depth_mm < min_depth - BOUNDARY_EPS:
                raise CadGeometryError(
                    f"insert pilot hole depth {blind_depth_mm:.3f} mm < required {min_depth:.3f} mm"
                )
            hole_depth_out = blind_depth_mm
        else:
            hole_depth_out = min_depth
        target_cutter = b3d.Cylinder(
            radius=pilot_d / 2.0,
            height=hole_depth_out + BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, t_through - BOOLEAN_OVERCUT_MM))
        hole_callouts.append(
            HoleCallout(
                hole_id=hole_id,
                part_key=target_part_key,
                kind="insert_pilot",
                spec=f"{size_canon} insert",
                pilot_diameter_mm=pilot_d,
                depth_mm=hole_depth_out,
                through=False,
                origin_mm=target_origin_world,
                axis=z_dir,
            )
        )
    elif target_kind == "nut_trap":
        nut_s = float(spec["nut"]["s"])
        nut_m = float(spec["nut"]["m"])
        if engagement_mm < nut_m - BOUNDARY_EPS:
            raise CadGeometryError(
                f"nut_trap engagement {engagement_mm:.3f} mm < nut height {nut_m:.3f} mm"
            )
        target_end = target_z_range[1] if target_z_range is not None else (t_through + engagement_mm)
        if target_end <= t_through + engagement_mm + 1e-3:
            nut_z_start = max(t_through, target_end - nut_m)
            pocket_h = target_end - nut_z_start + BOOLEAN_OVERCUT_MM
        else:
            nut_z_start = t_through + engagement_mm - nut_m
            pocket_h = nut_m + 0.5
        thru_h = max(target_end - t_through, engagement_mm) + 2.0 * BOOLEAN_OVERCUT_MM
        thru_cyl = b3d.Cylinder(
            radius=d_clr / 2.0,
            height=thru_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, t_through - BOOLEAN_OVERCUT_MM))
        hex_pocket = _hex_prism(nut_s + 2.0 * clr_fit, pocket_h, nut_z_start)
        target_cutter = thru_cyl + hex_pocket
    else:
        nut_m = float(spec["nut"]["m"])
        if target_z_range is None:
            raise CadGeometryError("through_nut requires part_target to intersect the fastener axis")
        target_end = target_z_range[1]
        if target_end <= t_through + BOUNDARY_EPS:
            raise CadGeometryError(
                f"through_nut through_thickness_mm {t_through:.3f} mm exceeds part_target end {target_end:.3f} mm"
            )
        protrusion = (t_through + engagement_mm) - target_end
        if protrusion < nut_m - BOUNDARY_EPS:
            raise CadGeometryError(
                f"through_nut screw protrusion {protrusion:.3f} mm < nut height {nut_m:.3f} mm"
            )
        nut_z_start = target_end
        target_cutter = b3d.Cylinder(
            radius=d_clr / 2.0,
            height=(target_end - t_through) + 2.0 * BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, t_through - BOOLEAN_OVERCUT_MM))

    part_target_cut = _as_solid(part_target - target_cutter.moved(loc_b3d), "part_target_cut")

    if head == "countersunk":
        # 理由: 90 度皿モミ穴と一致する厳密 90 度円錐高さ (dk - d_nom) / 2 を使い、part_through への干渉を防ぐ
        csk_hw_h = max(0.2, (head_d - d_nom) / 2.0)
        hw_head = b3d.Cone(
            bottom_radius=head_d / 2.0,
            top_radius=d_nom / 2.0,
            height=csk_hw_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, seat_z))
        shank_start = seat_z + csk_hw_h - 0.1
        shank_len = max(0.5, len_mm - csk_hw_h + 0.1)
    elif head == "hex":
        hw_head = _hex_prism(float(spec["hex_head"]["s"]), head_k, seat_z - head_k)
        shank_start = seat_z - 0.1
        shank_len = len_mm + 0.1
    else:
        hw_head = b3d.Cylinder(
            radius=head_d / 2.0,
            height=head_k,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, seat_z - head_k))
        shank_start = seat_z - 0.1
        shank_len = len_mm + 0.1

    hw_shank = b3d.Cylinder(
        radius=d_nom / 2.0,
        height=shank_len,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    ).moved(b3d.Pos(0.0, 0.0, shank_start))
    hw_local = hw_head + hw_shank
    if use_washer:
        washer_solid = b3d.Cylinder(
            radius=w_od / 2.0,
            height=w_t,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, seat_z))
        hw_local = hw_local + washer_solid
    if nut_z_start is not None:
        nut_solid = _hex_prism(float(spec["nut"]["s"]), float(spec["nut"]["m"]), nut_z_start)
        hw_local = hw_local + nut_solid

    hw_solid = _as_solid(hw_local.moved(loc_b3d), "fastener_hw_solid")
    head_z_min = float(hw_solid.bounding_box().min.Z)
    if resting_plane_z is not None and head_z_min < resting_plane_z - BASE_PROTRUSION_TOL_MM - BOUNDARY_EPS:
        raise CadGeometryError(
            f"base_protrusion: fastener head z_min {head_z_min:.3f} mm < resting_plane_z "
            f"{resting_plane_z:.3f} - {BASE_PROTRUSION_TOL_MM} mm"
        )

    tool_d = float(spec["tool_keepout_od_mm"])
    tool_len = max(TOOL_KEEPOUT_MIN_LEN_MM, 2.0 * len_mm)
    tool_origin = _vec_sub(p_loc, _vec_scale(z_dir, TOOL_KEEPOUT_START_OFFSET_MM))
    tool_axis = _vec_scale(z_dir, -1.0)
    tool_cyl_local = b3d.Cylinder(
        radius=tool_d / 2.0,
        height=tool_len,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
    ).moved(b3d.Pos(0.0, 0.0, -TOOL_KEEPOUT_START_OFFSET_MM))
    tool_solid = _as_solid(tool_cyl_local.moved(loc_b3d), "tool_keepout_solid")
    tool_keepout = Keepout(
        id=f"{fastener_id}_tool",
        kind="tool_access",
        parent_part=fastener_part_key,
        exclude_parts=(fastener_part_key,),
        solid=tool_solid,
        spec={
            "shape": "cylinder",
            "origin_mm": list(tool_origin),
            "axis": list(tool_axis),
            "diameter_mm": tool_d,
            "length_mm": tool_len,
        },
    )

    fastener_meta: Dict[str, object] = {
        "id": fastener_id,
        "fastener_part": fastener_part_key,
        "target_part": target_part_key,
        "through_parts": [through_part_key],
        "nominal_d_mm": d_nom,
        "target_kind": target_kind,
        "hole_depth_mm": hole_depth_out,
        "engagement_mm": round(engagement_mm, 6),
        "head_z_min_mm": round(head_z_min, 6),
        "origin_mm": list(p_loc),
        "axis": list(z_dir),
        "target_material_category": target_material_category,
    }
    if insert_len_out is not None:
        fastener_meta["insert_length_mm"] = insert_len_out

    return FastenerPairResult(
        part_through=part_through_cut,
        part_target=part_target_cut,
        hw_solid=hw_solid,
        tool_keepout=tool_keepout,
        hole_callouts=tuple(hole_callouts),
        fastener_meta=_freeze_value(fastener_meta),
    )


def _jis_keyway_dims(shaft_d: float) -> Tuple[float, float]:
    # 理由: JIS B 1301 平行キー溝（ハブ側深さ t2）の軸径区分テーブル
    if shaft_d <= 8.0:
        return (2.0, 1.0)
    if shaft_d <= 10.0:
        return (3.0, 1.4)
    if shaft_d <= 12.0:
        return (4.0, 1.8)
    if shaft_d <= 17.0:
        return (5.0, 2.3)
    if shaft_d <= 22.0:
        return (6.0, 2.8)
    return (8.0, 3.3)


def shaft_hub_pair(
    hub_part: Any,
    axis: Any,
    hub_span: Tuple[float, float],
    shaft_d: float,
    *,
    drive: str = "double_d",
    flat_across: Optional[float] = None,
    flat_angle_deg: float = 0.0,
    key_width_mm: Optional[float] = None,
    key_depth_mm: Optional[float] = None,
    set_screw_size: str = "M3",
    pin_d_mm: Optional[float] = None,
    spline_teeth: int = 20,
    spline_tooth_depth_mm: Optional[float] = None,
    fit_clr: float = 0.20,
    hub_part_key: str = "hub",
    shaft_part_key: str = "shaft",
    joint_id: str = "drive_joint",
) -> Tuple[Any, JointEntry, Tuple[HoleCallout, ...]]:
    """Cut a positive-lock bore in a hub and return the updated hub, driven_rigid JointEntry, and HoleCallouts."""
    _validate_single_solid(hub_part, "hub_part")
    origin, u = _extract_axis(axis, "axis")
    s_min, s_max = _validate_range2(hub_span, "hub_span")
    if s_max <= s_min:
        raise CadValidationError(f"hub_span must satisfy s_max > s_min, got {hub_span!r}")
    d_nom = _require_pos(shaft_d, "shaft_d")
    if type(drive) is not str or drive not in DRIVE_LOCK_TYPES:
        raise CadValidationError(
            f"drive must be one of {sorted(DRIVE_LOCK_TYPES)} (bare round bore forbidden), got {drive!r}"
        )
    ang = _require_finite(flat_angle_deg, "flat_angle_deg")
    clr = _require_nonneg(fit_clr, "fit_clr")
    _validate_part_key(hub_part_key, "hub_part_key")
    _validate_part_key(shaft_part_key, "shaft_part_key")
    _require_nonempty_str(joint_id, "joint_id")

    n1, n2, u_dir = _orthonormal_basis(u, ang)
    b3d = _b3d()
    plane = b3d.Plane(origin=origin, x_dir=n1, z_dir=u_dir)
    loc_b3d = plane.location

    z_start = s_min - BOOLEAN_OVERCUT_MM
    cut_h = (s_max - s_min) + 2.0 * BOOLEAN_OVERCUT_MM
    bore_d = d_nom + 2.0 * clr
    bore_r = bore_d / 2.0
    s_mid = (s_min + s_max) / 2.0

    hole_callouts: List[HoleCallout] = []
    ss_origin: Optional[Vec3] = None
    ss_axis: Optional[Vec3] = None
    fl_origin: Optional[Vec3] = None
    fl_normal: Optional[Vec3] = None

    if drive == "double_d":
        fa = _require_pos(flat_across, "flat_across") if flat_across is not None else d_nom * 0.6
        if fa >= d_nom:
            raise CadValidationError(f"double_d flat_across {fa} must be < shaft_d {d_nom}")
        if (fa / 2.0) + clr > (d_nom / 2.0) - DRIVE_FLAT_MIN_STEP_MM + BOUNDARY_EPS:
            raise CadGeometryError(
                f"drive_flat_swallowed_by_clearance: flat_across/2 + fit_clr ({fa / 2.0 + clr:.3f}) "
                f"> shaft_d/2 - {DRIVE_FLAT_MIN_STEP_MM} ({d_nom / 2.0 - DRIVE_FLAT_MIN_STEP_MM:.3f})"
            )
        cutter_local = _circle_rect_intersection_prism(
            bore_d, fa + 2.0 * clr, bore_d + 2.0, z_start, z_start + cut_h
        )
    elif drive == "single_d":
        fa = _require_pos(flat_across, "flat_across") if flat_across is not None else d_nom * 0.85
        if not (0.5 * d_nom < fa < d_nom):
            raise CadValidationError(
                f"single_d flat_across {fa} must satisfy 0.5*shaft_d < flat_across < shaft_d ({d_nom})"
            )
        x_flat_nom = fa - d_nom / 2.0
        if x_flat_nom + clr > (d_nom / 2.0) - DRIVE_FLAT_MIN_STEP_MM + BOUNDARY_EPS:
            raise CadGeometryError(
                f"drive_flat_swallowed_by_clearance: (flat_across - shaft_d/2) + fit_clr "
                f"({x_flat_nom + clr:.3f}) > shaft_d/2 - {DRIVE_FLAT_MIN_STEP_MM}"
            )
        cyl = b3d.Cylinder(
            radius=bore_r,
            height=cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, z_start))
        half_clip = b3d.Box(
            bore_d + 2.0,
            bore_d + 2.0,
            cut_h + 0.4,
            align=(b3d.Align.MAX, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(x_flat_nom + clr, 0.0, z_start - 0.2))
        cutter_local = _as_solid(cyl & half_clip, "single_d_cutter")
    elif drive == "keyway":
        default_kb, default_kt = _jis_keyway_dims(d_nom)
        kb = _require_pos(key_width_mm, "key_width_mm") if key_width_mm is not None else default_kb
        kt = _require_pos(key_depth_mm, "key_depth_mm") if key_depth_mm is not None else default_kt
        cyl = b3d.Cylinder(
            radius=bore_r,
            height=cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, z_start))
        key_slot = b3d.Box(
            d_nom / 2.0 + kt + clr,
            kb + 2.0 * clr,
            cut_h,
            align=(b3d.Align.MIN, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, z_start))
        cutter_local = _as_solid(cyl + key_slot, "keyway_cutter")
    elif drive == "set_screw_flat":
        fa = _require_pos(flat_across, "flat_across") if flat_across is not None else d_nom * 0.90
        if not (0.5 * d_nom < fa < d_nom):
            raise CadValidationError(
                f"set_screw_flat flat_across {fa} must satisfy 0.5*shaft_d < flat_across < shaft_d ({d_nom})"
            )
        try:
            ss_spec = get_fastener_spec(set_screw_size)
        except CatalogNotFoundError as exc:
            raise CadValidationError(f"unsupported set_screw_size: {set_screw_size!r}") from exc
        d_tap = float(ss_spec["tap_drill_mm"])
        pitch = float(ss_spec["pitch_mm"])
        ss_thread = str(ss_spec["thread"])

        cyl = b3d.Cylinder(
            radius=bore_r,
            height=cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, z_start))
        local_bb = hub_part.moved(loc_b3d.inverse()).bounding_box()
        tap_reach = max(d_nom * 2.0, float(local_bb.max.X) + 5.0)
        tap_cyl = b3d.Cylinder(
            radius=d_tap / 2.0,
            height=tap_reach,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Location((0.0, 0.0, s_mid), (0.0, 90.0, 0.0)))
        cutter_local = _as_solid(cyl + tap_cyl, "set_screw_flat_cutter")

        x_flat_nom = fa - d_nom / 2.0
        p_flat = _vec_add(_vec_add(origin, _vec_scale(u_dir, s_mid)), _vec_scale(n1, x_flat_nom))
        fl_origin = p_flat
        fl_normal = n1
        ss_origin = _vec_add(p_flat, _vec_scale(n1, 0.5))
        ss_axis = _vec_scale(n1, -1.0)
        hole_callouts.append(
            HoleCallout(
                hole_id=_sanitize_part_key(f"{joint_id}_set_screw"),
                part_key=hub_part_key,
                kind="tapped",
                spec=f"{ss_thread}x{pitch:g}",
                pilot_diameter_mm=d_tap,
                depth_mm=None,
                through=True,
                origin_mm=ss_origin,
                axis=ss_axis,
            )
        )
    elif drive == "cross_pin":
        if pin_d_mm is not None:
            pd = _require_pos(pin_d_mm, "pin_d_mm")
        else:
            pd = max(1.0, round((d_nom * 0.35) * 2.0) / 2.0)
        cyl = b3d.Cylinder(
            radius=bore_r,
            height=cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, z_start))
        local_bb = hub_part.moved(loc_b3d.inverse()).bounding_box()
        max_abs_x = max(abs(float(local_bb.min.X)), abs(float(local_bb.max.X)), d_nom * 1.5)
        pin_span = 2.0 * max_abs_x + 10.0
        pin_cyl = b3d.Cylinder(
            radius=(pd + 2.0 * clr) / 2.0,
            height=pin_span,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        ).moved(b3d.Location((0.0, 0.0, s_mid), (0.0, 90.0, 0.0)))
        cutter_local = _as_solid(cyl + pin_cyl, "cross_pin_cutter")
    else:
        n_teeth = _require_int(spline_teeth, "spline_teeth")
        if n_teeth < 6:
            raise CadValidationError(f"spline_teeth must be >= 6, got {spline_teeth!r}")
        t_depth = (
            _require_pos(spline_tooth_depth_mm, "spline_tooth_depth_mm")
            if spline_tooth_depth_mm is not None
            else d_nom * 0.08
        )
        if t_depth >= 0.25 * d_nom:
            raise CadValidationError(
                f"spline_tooth_depth_mm {t_depth} must be < 0.25 * shaft_d ({0.25 * d_nom})"
            )
        r_out = d_nom / 2.0 + clr
        r_in = d_nom / 2.0 - t_depth + clr
        step = (2.0 * math.pi) / float(n_teeth)
        pts: List[Any] = []
        for i in range(n_teeth):
            a0 = i * step
            for frac, rad in ((0.10, r_in), (0.20, r_out), (0.55, r_out), (0.65, r_in)):
                th = a0 + frac * step
                pts.append(b3d.Vector(rad * math.cos(th), rad * math.sin(th), z_start))
        wire = b3d.Wire.make_polygon(pts, close=True)
        face = b3d.Face(wire)
        cutter_local = _as_solid(b3d.extrude(face, amount=cut_h), "spline_cutter")

    hub_cut = _as_solid(hub_part - cutter_local.moved(loc_b3d), f"shaft_hub_pair({drive!r})")
    joint_entry = JointEntry(
        id=joint_id,
        parent=shaft_part_key,
        child=hub_part_key,
        kind="driven_rigid",
        origin_mm=_vec_add(origin, _vec_scale(u_dir, s_mid)),
        axis=u_dir,
        drive_lock=drive,
        set_screw_origin_mm=ss_origin,
        set_screw_axis=ss_axis,
        flat_origin_mm=fl_origin,
        flat_normal=fl_normal,
    )
    return hub_cut, joint_entry, tuple(hole_callouts)


@dataclass(frozen=True)
class BearingSeatResult:
    housing_part: Any
    shaft_part: Optional[Any]
    brg_solid: Any
    joint_entry: JointEntry
    hole_callouts: Tuple[HoleCallout, ...]


def bearing_seat_pair(
    housing_part: Any,
    shaft_part: Optional[Any],
    axis: Any,
    pos_along_axis: float,
    designation: str,
    *,
    role: str = "locating",
    housing_fit_clr: Optional[float] = None,
    shaft_fit_clr: float = 0.0,
    axial_float_mm: float = 1.0,
    shoulder_side: int = -1,
    relief_depth_mm: Optional[float] = None,
    shaft_shoulder_width_mm: float = 2.0,
    housing_process: str = "fdm",
    housing_part_key: str = "housing",
    shaft_part_key: str = "shaft",
    shaft_id: Optional[str] = None,
    joint_id: str = "bearing_joint",
    hole_id: str = "B01",
    fab: Optional[Any] = None,
) -> BearingSeatResult:
    """Cut a bearing pocket with inner-race relief, optionally shape shaft journal/shoulder, and return metadata."""
    _validate_single_solid(housing_part, "housing_part")
    if shaft_part is not None:
        _validate_single_solid(shaft_part, "shaft_part")
    origin, u = _extract_axis(axis, "axis")
    pos = _require_finite(pos_along_axis, "pos_along_axis")
    if type(role) is not str or role not in BEARING_ROLES:
        raise CadValidationError(f"role must be one of {sorted(BEARING_ROLES)}, got {role!r}")
    s_fit_clr = _require_nonneg(shaft_fit_clr, "shaft_fit_clr")
    a_float = _require_nonneg(axial_float_mm, "axial_float_mm")
    if role == "non_locating" and a_float < 0.5 - BOUNDARY_EPS:
        raise CadValidationError(f"non_locating bearing requires axial_float_mm >= 0.5, got {axial_float_mm!r}")
    side = _require_int(shoulder_side, "shoulder_side")
    if side not in (-1, 1):
        raise CadValidationError(f"shoulder_side must be -1 or +1, got {shoulder_side!r}")
    sh_w = _require_pos(shaft_shoulder_width_mm, "shaft_shoulder_width_mm")
    if type(housing_process) is not str or housing_process not in VALID_PROCESSES:
        raise CadValidationError(
            f"housing_process must be one of {sorted(VALID_PROCESSES)}, got {housing_process!r}"
        )
    _validate_part_key(housing_part_key, "housing_part_key")
    _validate_part_key(shaft_part_key, "shaft_part_key")
    if shaft_id is not None:
        _require_nonempty_str(shaft_id, "shaft_id")
    _require_nonempty_str(joint_id, "joint_id")
    if type(hole_id) is not str or not HOLE_ID_RE.match(hole_id):
        raise CadValidationError(f"hole_id must match {HOLE_ID_RE.pattern}, got {hole_id!r}")

    try:
        item = get_catalog_item("bearing", designation)
    except CatalogNotFoundError as exc:
        raise CadValidationError(f"unsupported bearing designation: {designation!r}") from exc

    id_d = float(item.dims_mm["id_mm"])
    od_d = float(item.dims_mm["od_mm"])
    w = float(item.dims_mm["width_mm"])
    inner_sh_od = float(item.dims_mm["inner_shoulder_od_mm"])
    outer_sh_id = float(item.dims_mm["outer_shoulder_id_mm"])
    housing_fit = str(item.metadata.get("housing_fit", "H7"))

    if housing_fit_clr is not None:
        h_fit_clr = _require_nonneg(housing_fit_clr, "housing_fit_clr")
    elif housing_process in ("cnc_mill", "cnc_turn"):
        h_fit_clr = 0.0
    else:
        h_fit_clr = _fab_get(fab, "clr_fit", 0.20)

    r_depth = _require_pos(relief_depth_mm, "relief_depth_mm") if relief_depth_mm is not None else w
    pocket_w = w if role == "locating" else (w + 2.0 * a_float)
    pocket_d = od_d + 2.0 * h_fit_clr

    n1, _, u_dir = _orthonormal_basis(u, 0.0)
    b3d = _b3d()
    center_world = _vec_add(origin, _vec_scale(u_dir, pos))
    plane = b3d.Plane(origin=center_world, x_dir=n1, z_dir=u_dir)
    loc_b3d = plane.location

    pocket_cyl = b3d.Cylinder(
        radius=pocket_d / 2.0,
        height=pocket_w,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
    )
    if "flange_od_mm" in item.dims_mm and "flange_w_mm" in item.dims_mm:
        f_od = float(item.dims_mm["flange_od_mm"]) + 2.0 * h_fit_clr
        f_w = float(item.dims_mm["flange_w_mm"]) + (a_float if role == "non_locating" else 0.0)
        flange_pocket = b3d.Cylinder(
            radius=f_od / 2.0,
            height=f_w,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
        ).moved(b3d.Pos(0.0, 0.0, pocket_w / 2.0))
        pocket_cyl = pocket_cyl + flange_pocket
    if side == -1:
        relief_cyl = b3d.Cylinder(
            radius=outer_sh_id / 2.0,
            height=r_depth + BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
        ).moved(b3d.Pos(0.0, 0.0, -pocket_w / 2.0 + BOOLEAN_OVERCUT_MM))
    else:
        relief_cyl = b3d.Cylinder(
            radius=outer_sh_id / 2.0,
            height=r_depth + BOOLEAN_OVERCUT_MM,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, pocket_w / 2.0 - BOOLEAN_OVERCUT_MM))

    housing_cutter = (pocket_cyl + relief_cyl).moved(loc_b3d)
    housing_cut = _as_solid(housing_part - housing_cutter, "bearing_housing_cut")

    shaft_out: Optional[Any] = None
    if shaft_part is not None:
        journal_d = id_d - 2.0 * s_fit_clr
        if journal_d <= 0.0:
            raise CadGeometryError(f"shaft journal diameter {journal_d} mm must be > 0")
        local_shaft = shaft_part.moved(loc_b3d.inverse())
        sbb = local_shaft.bounding_box()
        outer_trim_r = max(od_d, abs(float(sbb.max.X)), abs(float(sbb.min.X)), abs(float(sbb.max.Y)), abs(float(sbb.min.Y))) + 2.0
        trim_ring = b3d.Cylinder(
            radius=outer_trim_r,
            height=w,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        ) - b3d.Cylinder(
            radius=journal_d / 2.0,
            height=w + 2.0,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.CENTER),
        )
        shaft_trimmed = shaft_part - trim_ring.moved(loc_b3d)
        if side == -1:
            sh_ring = b3d.Cylinder(
                radius=inner_sh_od / 2.0,
                height=sh_w,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MAX),
            ).moved(b3d.Pos(0.0, 0.0, -w / 2.0))
        else:
            sh_ring = b3d.Cylinder(
                radius=inner_sh_od / 2.0,
                height=sh_w,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(0.0, 0.0, w / 2.0))
        shaft_out = _as_solid(shaft_trimmed + sh_ring.moved(loc_b3d), "bearing_shaft_shaped")

    brg_solid, _, _ = catalog_part("bearing", designation, loc=loc_b3d)

    callouts: List[HoleCallout] = []
    if housing_process in ("cnc_mill", "cnc_turn"):
        callouts.append(
            HoleCallout(
                hole_id=hole_id,
                part_key=housing_part_key,
                kind="bearing_bore",
                spec=f"phi{od_d:g} {housing_fit}",
                pilot_diameter_mm=od_d,
                depth_mm=pocket_w,
                through=False,
                origin_mm=center_world,
                axis=u_dir,
                tolerance_class=housing_fit,
            )
        )

    joint_entry = JointEntry(
        id=joint_id,
        parent=housing_part_key,
        child=shaft_part_key,
        kind="revolute",
        origin_mm=center_world,
        axis=u_dir,
        range_deg=(0.0, 360.0),
        shaft_id=shaft_id,
        bearing_role=role,
        bearing_support="commercial_bearing",
    )
    return BearingSeatResult(
        housing_part=housing_cut,
        shaft_part=shaft_out,
        brg_solid=brg_solid,
        joint_entry=joint_entry,
        hole_callouts=tuple(callouts),
    )


@dataclass(frozen=True)
class IoCutoutResult:
    panel_part: Any
    plug_keepout: Keepout
    measured_wall_recess_mm: float
    reach_ok: bool
    interface_meta: Mapping[str, object]


def _resolve_io_spec(
    port_kind: str,
    custom_spec: Optional[Mapping[str, object]],
) -> Dict[str, Any]:
    kind_norm = _require_nonempty_str(port_kind, "port_kind").strip().lower()
    if kind_norm == "custom":
        if not isinstance(custom_spec, Mapping):
            raise CadValidationError("custom_spec mapping is required when port_kind == 'custom'")
        shape = str(custom_spec.get("cutout_shape", "rect")).strip().lower()
        if shape not in IO_CUTOUT_SHAPES:
            raise CadValidationError(f"custom_spec.cutout_shape must be one of {sorted(IO_CUTOUT_SHAPES)}, got {shape!r}")
        cut_w = _require_pos(custom_spec.get("cutout_w_mm"), "custom_spec.cutout_w_mm")
        cut_h = _require_pos(custom_spec.get("cutout_h_mm"), "custom_spec.cutout_h_mm")
        default_r = 0.0 if shape == "rect" else min(cut_w, cut_h) / 2.0
        cut_r = _require_nonneg(custom_spec.get("cutout_r_mm", default_r), "custom_spec.cutout_r_mm")
        tongue_w = _require_pos(custom_spec.get("plug_tongue_w_mm", cut_w), "custom_spec.plug_tongue_w_mm")
        tongue_h = _require_pos(custom_spec.get("plug_tongue_h_mm", cut_h), "custom_spec.plug_tongue_h_mm")
        overmold_w = _require_pos(custom_spec.get("plug_overmold_w_mm", max(tongue_w, cut_w)), "custom_spec.plug_overmold_w_mm")
        overmold_h = _require_pos(custom_spec.get("plug_overmold_h_mm", max(tongue_h, cut_h)), "custom_spec.plug_overmold_h_mm")
        tongue_depth = _require_pos(custom_spec.get("tongue_depth_mm", 5.0), "custom_spec.tongue_depth_mm")
        cat_recess = _require_nonneg(custom_spec.get("max_wall_recess_mm", 1.5), "custom_spec.max_wall_recess_mm")
    else:
        try:
            item = get_catalog_item("io_connector", kind_norm)
        except CatalogNotFoundError as exc:
            raise CadValidationError(f"unsupported port_kind: {port_kind!r}") from exc
        dims = item.dims_mm
        shape = str(item.metadata.get("cutout_shape", "rect")).strip().lower()
        cut_w = float(dims["cutout_w_mm"])
        cut_h = float(dims["cutout_h_mm"])
        cut_r = float(dims["cutout_r_mm"])
        tongue_w = float(dims["plug_tongue_w_mm"])
        tongue_h = float(dims["plug_tongue_h_mm"])
        overmold_w = float(dims["plug_overmold_w_mm"])
        overmold_h = float(dims["plug_overmold_h_mm"])
        tongue_depth = float(dims["tongue_depth_mm"])
        cat_recess = float(dims["max_wall_recess_mm"])
    if tongue_w > overmold_w or tongue_h > overmold_h:
        raise CadValidationError("plug_tongue dimensions must be <= plug_overmold dimensions")
    return {
        "kind": kind_norm,
        "cutout_shape": shape,
        "cutout_w_mm": cut_w,
        "cutout_h_mm": cut_h,
        "cutout_r_mm": cut_r,
        "plug_tongue_w_mm": tongue_w,
        "plug_tongue_h_mm": tongue_h,
        "plug_overmold_w_mm": overmold_w,
        "plug_overmold_h_mm": overmold_h,
        "tongue_depth_mm": tongue_depth,
        "max_wall_recess_mm": cat_recess,
    }


def io_cutout_pair(
    panel_part: Any,
    port_face_loc: Any,
    port_kind: str = "usb_c",
    *,
    panel_clr: float = 0.8,
    cut_depth_mm: float = 30.0,
    plug_ext_mm: float = 40.0,
    custom_spec: Optional[Mapping[str, object]] = None,
    max_wall_recess_mm: Optional[float] = None,
    check_reach: bool = True,
    panel_part_key: str = "panel",
    interface_id: str = "io_1",
) -> IoCutoutResult:
    """Cut an I/O port opening in panel_part, verify overmold reach, and build stepped_prism keepout and K0 metadata."""
    _validate_single_solid(panel_part, "panel_part")
    origin, _, y_dir, z_dir = _extract_location(port_face_loc, "port_face_loc")
    spec = _resolve_io_spec(port_kind, custom_spec)
    clr = _require_nonneg(panel_clr, "panel_clr")
    cut_d = _require_pos(cut_depth_mm, "cut_depth_mm")
    plug_ext = _require_pos(plug_ext_mm, "plug_ext_mm")
    _require_bool(check_reach, "check_reach")
    _validate_part_key(panel_part_key, "panel_part_key")
    _require_nonempty_str(interface_id, "interface_id")
    max_recess = (
        _require_nonneg(max_wall_recess_mm, "max_wall_recess_mm")
        if max_wall_recess_mm is not None
        else float(spec["max_wall_recess_mm"])
    )

    b3d = _b3d()
    loc_b3d = (
        port_face_loc.location
        if hasattr(port_face_loc, "location") and not hasattr(port_face_loc, "x_axis")
        else port_face_loc
    )

    overmold_w = float(spec["plug_overmold_w_mm"])
    overmold_h = float(spec["plug_overmold_h_mm"])
    tongue_w = float(spec["plug_tongue_w_mm"])
    tongue_h = float(spec["plug_tongue_h_mm"])
    tongue_depth = float(spec["tongue_depth_mm"])

    probe_local = b3d.Box(
        overmold_w,
        overmold_h,
        cut_d,
        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
    )
    inter = panel_part & probe_local.moved(loc_b3d)
    inter_solids = inter.solids() if hasattr(inter, "solids") else ()
    if inter_solids and float(inter.volume) > 1e-6:
        local_inter = inter.moved(loc_b3d.inverse())
        measured_recess = max(0.0, float(local_inter.bounding_box().max.Z))
    else:
        measured_recess = 0.0

    reach_ok = measured_recess <= max_recess + BOUNDARY_EPS
    if not reach_ok and check_reach:
        raise CadGeometryError(
            f"io_plug_unreachable: measured_wall_recess_mm {measured_recess:.3f} mm > "
            f"max_wall_recess_mm {max_recess:.3f} mm for {spec['kind']!r}"
        )

    w_cut = float(spec["cutout_w_mm"]) + 2.0 * clr
    h_cut = float(spec["cutout_h_mm"]) + 2.0 * clr
    total_cut_h = cut_d + 2.0 * BOOLEAN_OVERCUT_MM
    shape_kind = str(spec["cutout_shape"])
    if shape_kind == "circle":
        cutter_local = b3d.Cylinder(
            radius=max(w_cut, h_cut) / 2.0,
            height=total_cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
    elif shape_kind == "obround":
        r_cut = min(float(spec["cutout_r_mm"]) + clr, min(w_cut, h_cut) / 2.0 - 1e-3)
        if r_cut > 1e-3:
            face_2d = b3d.RectangleRounded(w_cut, h_cut, r_cut).faces()[0]
            cutter_local = b3d.extrude(face_2d, amount=total_cut_h).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
        else:
            cutter_local = b3d.Box(
                w_cut,
                h_cut,
                total_cut_h,
                align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
            ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
    else:
        cutter_local = b3d.Box(
            w_cut,
            h_cut,
            total_cut_h,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))

    panel_cut = _as_solid(panel_part - cutter_local.moved(loc_b3d), "io_cutout_panel")

    if max_recess > BOUNDARY_EPS:
        tongue_box = b3d.Box(
            tongue_w,
            tongue_h,
            max_recess + 0.1,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        )
        overmold_box = b3d.Box(
            overmold_w,
            overmold_h,
            plug_ext,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        ).moved(b3d.Pos(0.0, 0.0, max_recess))
        plug_local = tongue_box + overmold_box
    else:
        plug_local = b3d.Box(
            overmold_w,
            overmold_h,
            plug_ext,
            align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
        )
    plug_solid = _as_solid(plug_local.moved(loc_b3d), "io_plug_keepout_solid")

    plug_keepout = Keepout(
        id=f"{interface_id}_plug",
        kind="io_plug",
        parent_part=None,
        exclude_parts=(),
        solid=plug_solid,
        spec={
            "shape": "stepped_prism",
            "origin_mm": list(origin),
            "direction": list(z_dir),
            "up_axis": list(y_dir),
            "tongue_size_mm": [tongue_w, tongue_h, tongue_depth],
            "overmold_size_mm": [overmold_w, overmold_h, plug_ext],
            "max_wall_recess_mm": max_recess,
            "interface_id": interface_id,
        },
    )
    interface_meta: Dict[str, object] = {
        "id": interface_id,
        "part": panel_part_key,
        "kind": str(spec["kind"]),
        "direction": list(z_dir),
        "plug_w_mm": overmold_w,
        "plug_h_mm": overmold_h,
        "tongue_depth_mm": tongue_depth,
    }
    return IoCutoutResult(
        panel_part=panel_cut,
        plug_keepout=plug_keepout,
        measured_wall_recess_mm=round(measured_recess, 6),
        reach_ok=reach_ok,
        interface_meta=_freeze_value(interface_meta),
    )


def tab_slot_pair(
    plate_tab: Any,
    plate_slot: Any,
    edge_loc: Any,
    edge_length_mm: float,
    tab_thickness_mm: float,
    slot_thickness_mm: float,
    *,
    tab_count: int = 2,
    tab_width_mm: float = 12.0,
    slot_fit_mm: float = 0.0,
    slot_process: str = "laser",
    slot_material_category: str = "other",
    router_tool_r_mm: float = 0.0,
    acrylic_corner_r_mm: float = 0.5,
    tab_protrusion_mm: Optional[float] = None,
) -> Tuple[Any, Any]:
    """Add evenly pitched tabs to plate_tab and cut matching slots (with optional CNC dogbones or acrylic fillets) in plate_slot."""
    _validate_single_solid(plate_tab, "plate_tab")
    _validate_single_solid(plate_slot, "plate_slot")
    _extract_location(edge_loc, "edge_loc")
    edge_len = _require_pos(edge_length_mm, "edge_length_mm")
    tab_t = _require_pos(tab_thickness_mm, "tab_thickness_mm")
    slot_t = _require_pos(slot_thickness_mm, "slot_thickness_mm")
    n_tabs = _require_int(tab_count, "tab_count")
    if n_tabs < 1:
        raise CadValidationError(f"tab_count must be >= 1, got {tab_count!r}")
    tab_w = _require_pos(tab_width_mm, "tab_width_mm")
    fit = _require_finite(slot_fit_mm, "slot_fit_mm")
    if n_tabs * tab_w >= edge_len - BOUNDARY_EPS:
        raise CadValidationError(
            f"tab_count * tab_width_mm ({n_tabs * tab_w:.3f}) must be < edge_length_mm ({edge_len:.3f})"
        )
    slot_w = tab_w + fit
    slot_h = tab_t + fit
    if slot_w <= BOUNDARY_EPS or slot_h <= BOUNDARY_EPS:
        raise CadValidationError(f"effective slot dimensions ({slot_w:.3f} x {slot_h:.3f}) must be > 0")
    if type(slot_process) is not str or slot_process not in VALID_PROCESSES:
        raise CadValidationError(f"slot_process must be one of {sorted(VALID_PROCESSES)}, got {slot_process!r}")
    if type(slot_material_category) is not str or slot_material_category not in MATERIAL_CATEGORIES:
        raise CadValidationError(
            f"slot_material_category must be one of {sorted(MATERIAL_CATEGORIES)}, got {slot_material_category!r}"
        )
    tool_r = _require_nonneg(router_tool_r_mm, "router_tool_r_mm")
    acr_r = _require_nonneg(acrylic_corner_r_mm, "acrylic_corner_r_mm")
    protrusion = _require_pos(tab_protrusion_mm, "tab_protrusion_mm") if tab_protrusion_mm is not None else slot_t

    b3d = _b3d()
    loc_b3d = (
        edge_loc.location
        if hasattr(edge_loc, "location") and not hasattr(edge_loc, "x_axis")
        else edge_loc
    )
    pitch = edge_len / float(n_tabs)
    x_centers = [(-edge_len / 2.0) + (i + 0.5) * pitch for i in range(n_tabs)]
    slot_y_span = max(slot_t, protrusion) + 2.0 * BOOLEAN_OVERCUT_MM

    tabs_local: Optional[Any] = None
    slots_local: Optional[Any] = None
    for xc in x_centers:
        tab_box = b3d.Box(
            tab_w,
            protrusion + BOOLEAN_OVERCUT_MM,
            tab_t,
            align=(b3d.Align.CENTER, b3d.Align.MIN, b3d.Align.CENTER),
        ).moved(b3d.Pos(xc, -BOOLEAN_OVERCUT_MM, 0.0))
        tabs_local = tab_box if tabs_local is None else (tabs_local + tab_box)

        if slot_material_category == "acrylic":
            r_corner = max(0.5, acr_r)
            if r_corner >= min(slot_w, slot_h) / 2.0 - 1e-3:
                raise CadGeometryError(
                    f"acrylic corner radius {r_corner:.3f} mm too large for slot {slot_w:.3f} x {slot_h:.3f} mm"
                )
            slot_plane = b3d.Plane(
                origin=(xc, -BOOLEAN_OVERCUT_MM, 0.0),
                x_dir=(1.0, 0.0, 0.0),
                z_dir=(0.0, 1.0, 0.0),
            )
            rr_face = b3d.RectangleRounded(slot_w, slot_h, r_corner).faces()[0].moved(slot_plane.location)
            slot_piece = b3d.extrude(rr_face, amount=slot_y_span, dir=(0.0, 1.0, 0.0))
        else:
            slot_piece = b3d.Box(
                slot_w,
                slot_y_span,
                slot_h,
                align=(b3d.Align.CENTER, b3d.Align.MIN, b3d.Align.CENTER),
            ).moved(b3d.Pos(xc, -BOOLEAN_OVERCUT_MM, 0.0))

        if slot_process == "cnc_2d" and tool_r > BOUNDARY_EPS:
            # 理由: 45 度対角外側へ 0.5*R ずらして円柱を配置し、隅の接線ピンチを避けつつ矩形タブ角を完全に逃がす
            diag_shift = 0.5 * tool_r / math.sqrt(2.0)
            for sx in (-1.0, 1.0):
                for sz in (-1.0, 1.0):
                    cx = xc + sx * (slot_w / 2.0 + diag_shift)
                    cz = sz * (slot_h / 2.0 + diag_shift)
                    cyl_plane = b3d.Plane(
                        origin=(cx, -BOOLEAN_OVERCUT_MM, cz),
                        x_dir=(1.0, 0.0, 0.0),
                        z_dir=(0.0, 1.0, 0.0),
                    )
                    dogbone = b3d.Cylinder(
                        radius=tool_r,
                        height=slot_y_span,
                        align=(b3d.Align.CENTER, b3d.Align.CENTER, b3d.Align.MIN),
                    ).moved(cyl_plane.location)
                    slot_piece = slot_piece + dogbone

        slots_local = slot_piece if slots_local is None else (slots_local + slot_piece)

    tab_out = _as_solid(plate_tab + tabs_local.moved(loc_b3d), "tab_slot_plate_tab")
    slot_out = _as_solid(plate_slot - slots_local.moved(loc_b3d), "tab_slot_plate_slot")
    return tab_out, slot_out


def _offset_face_2d(face: Any, amount: float) -> Optional[Any]:
    b3d = _b3d()
    try:
        res = b3d.offset(face, amount=amount, kind=b3d.Kind.INTERSECTION)
    except Exception:
        return None
    if res is None:
        return None
    faces = res.faces() if hasattr(res, "faces") else ()
    if not faces:
        return None
    total_area = sum(float(f.area) for f in faces)
    if total_area <= 1e-6:
        return None
    return res


def lip_groove_pair(
    lower_part: Any,
    upper_part: Any,
    split_plane: Any,
    *,
    lip_h: float = 1.5,
    lip_w: float = 1.2,
    reveal_gap: float = 0.4,
    clr_fit: float = 0.20,
    clr_z: float = 0.20,
    min_outer_wall_mm: float = 0.8,
) -> Tuple[Any, Any]:
    """Generate a mating tongue-and-groove lip and optional shadow reveal along split_plane for hollow shells."""
    _validate_single_solid(lower_part, "lower_part")
    _validate_single_solid(upper_part, "upper_part")
    origin, x_dir, _, z_dir = _extract_location(split_plane, "split_plane")
    lh = _require_pos(lip_h, "lip_h")
    lw = _require_pos(lip_w, "lip_w")
    rg = _require_nonneg(reveal_gap, "reveal_gap")
    cf = _require_nonneg(clr_fit, "clr_fit")
    cz = _require_nonneg(clr_z, "clr_z")
    min_ow = _require_pos(min_outer_wall_mm, "min_outer_wall_mm")

    b3d = _b3d()
    plane = b3d.Plane(origin=origin, x_dir=x_dir, z_dir=z_dir)
    loc_b3d = plane.location
    loc_inv = loc_b3d.inverse()
    lower_local = lower_part.moved(loc_inv)
    upper_local = upper_part.moved(loc_inv)

    eps = 0.05
    sec_lower = b3d.section(lower_local, section_by=b3d.Plane.XY.offset(-eps))
    sec_upper = b3d.section(upper_local, section_by=b3d.Plane.XY.offset(eps))
    lower_faces = sec_lower.faces() if sec_lower is not None and hasattr(sec_lower, "faces") else ()
    upper_faces = sec_upper.faces() if sec_upper is not None and hasattr(sec_upper, "faces") else ()
    if not lower_faces or not upper_faces:
        raise CadGeometryError("split_plane cross-section is empty on lower_part or upper_part")

    face_l = lower_faces[0].moved(b3d.Pos(0.0, 0.0, eps))
    for f in lower_faces[1:]:
        face_l = face_l + f.moved(b3d.Pos(0.0, 0.0, eps))
    face_u = upper_faces[0].moved(b3d.Pos(0.0, 0.0, -eps))
    for f in upper_faces[1:]:
        face_u = face_u + f.moved(b3d.Pos(0.0, 0.0, -eps))

    common = face_l & face_u
    common_faces = common.faces() if common is not None and hasattr(common, "faces") else ()
    hollow_faces = [f for f in common_faces if len(f.inner_wires()) >= 1]
    if not hollow_faces:
        raise CadGeometryError("split_plane common cross-section is empty or not a hollow closed shell")

    lip_solids: List[Any] = []
    groove_solids: List[Any] = []
    lower_reveal_solids: List[Any] = []
    upper_reveal_solids: List[Any] = []

    for hface in hollow_faces:
        outer_f = b3d.Face(hface.outer_wire())
        inner_f = b3d.Face(hface.inner_wires()[0])

        lip_outer = _offset_face_2d(inner_f, lw)
        groove_outer = _offset_face_2d(inner_f, lw + cf)
        allowed_groove = _offset_face_2d(outer_f, -(rg + min_ow))
        if lip_outer is None or groove_outer is None or allowed_groove is None:
            raise CadGeometryError(
                "insufficient_wall_for_lip: shell wall cannot accommodate lip_w + clr_fit + reveal_gap + min_outer_wall_mm"
            )
        overflow = groove_outer - allowed_groove
        overflow_area = sum(float(f.area) for f in overflow.faces()) if overflow is not None and hasattr(overflow, "faces") else 0.0
        if overflow_area > 1e-4:
            raise CadGeometryError(
                f"insufficient_wall_for_lip: groove exceeds remaining outer wall limit by {overflow_area:.3f} mm^2"
            )

        lip_band = lip_outer - inner_f
        lip_faces = lip_band.faces() if lip_band is not None and hasattr(lip_band, "faces") else ()
        if not lip_faces:
            raise CadGeometryError("lip_groove_pair generated empty lip cross-section")
        for lf in lip_faces:
            lip_solids.append(
                b3d.extrude(lf, amount=lh + BOOLEAN_OVERCUT_MM).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
            )

        inner_shrunk = _offset_face_2d(inner_f, -0.05)
        groove_band = (groove_outer - inner_shrunk) if inner_shrunk is not None else groove_outer
        groove_faces = groove_band.faces() if groove_band is not None and hasattr(groove_band, "faces") else ()
        if not groove_faces:
            raise CadGeometryError("lip_groove_pair generated empty groove cross-section")
        for gf in groove_faces:
            groove_solids.append(
                b3d.extrude(gf, amount=lh + cz + BOOLEAN_OVERCUT_MM).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
            )

        if rg > BOUNDARY_EPS:
            rev_inner = _offset_face_2d(outer_f, -rg)
            rev_outer = _offset_face_2d(outer_f, 1.0)
            if rev_inner is None or rev_outer is None:
                raise CadGeometryError("insufficient_wall_for_lip: cannot form outer reveal_gap step")
            rev_ring = rev_outer - rev_inner
            rev_faces = rev_ring.faces() if rev_ring is not None and hasattr(rev_ring, "faces") else ()
            for rf in rev_faces:
                lower_reveal_solids.append(
                    b3d.extrude(rf, amount=rg / 2.0 + BOOLEAN_OVERCUT_MM).moved(b3d.Pos(0.0, 0.0, -rg / 2.0))
                )
                upper_reveal_solids.append(
                    b3d.extrude(rf, amount=rg / 2.0 + BOOLEAN_OVERCUT_MM).moved(b3d.Pos(0.0, 0.0, -BOOLEAN_OVERCUT_MM))
                )

    lower_mod = lower_local
    for ls in lip_solids:
        lower_mod = lower_mod + ls
    for lrs in lower_reveal_solids:
        lower_mod = lower_mod - lrs

    upper_mod = upper_local
    for gs in groove_solids:
        upper_mod = upper_mod - gs
    for urs in upper_reveal_solids:
        upper_mod = upper_mod - urs

    lower_out = _as_solid(lower_mod.moved(loc_b3d), "lip_groove_lower")
    upper_out = _as_solid(upper_mod.moved(loc_b3d), "lip_groove_upper")
    return lower_out, upper_out


@dataclass(frozen=True)
class AssemblyResult:
    skeleton: Any
    parts: Tuple[PartEntry, ...]
    keepouts: Tuple[Keepout, ...] = ()
    joints: Tuple[JointEntry, ...] = ()
    flat_patterns: Tuple[FlatPatternEntry, ...] = ()
    fasteners: Tuple[Mapping[str, object], ...] = ()
    external_interfaces: Tuple[Mapping[str, object], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.parts, (tuple, list)) or len(self.parts) == 0:
            raise CadValidationError("AssemblyResult.parts must be a non-empty sequence of PartEntry")
        parts_t = tuple(self.parts)
        seen_keys = set()
        for p in parts_t:
            if not isinstance(p, PartEntry):
                raise CadValidationError(f"parts entry must be PartEntry, got {type(p).__name__}")
            if p.key in seen_keys:
                raise CadValidationError(f"duplicate part key in AssemblyResult: {p.key!r}")
            seen_keys.add(p.key)
        if not isinstance(self.keepouts, (tuple, list)):
            raise CadValidationError("keepouts must be a sequence of Keepout")
        keepouts_t = tuple(self.keepouts)
        for ko in keepouts_t:
            if not isinstance(ko, Keepout):
                raise CadValidationError(f"keepouts entry must be Keepout, got {type(ko).__name__}")
        if not isinstance(self.joints, (tuple, list)):
            raise CadValidationError("joints must be a sequence of JointEntry")
        joints_t = tuple(self.joints)
        for j in joints_t:
            if not isinstance(j, JointEntry):
                raise CadValidationError(f"joints entry must be JointEntry, got {type(j).__name__}")
        if not isinstance(self.flat_patterns, (tuple, list)):
            raise CadValidationError("flat_patterns must be a sequence of FlatPatternEntry")
        fps_t = tuple(self.flat_patterns)
        seen_fp_keys = set()
        for fp in fps_t:
            if not isinstance(fp, FlatPatternEntry):
                raise CadValidationError(f"flat_patterns entry must be FlatPatternEntry, got {type(fp).__name__}")
            if fp.part_key in seen_fp_keys:
                raise CadValidationError(f"duplicate flat_patterns part_key in AssemblyResult: {fp.part_key!r}")
            seen_fp_keys.add(fp.part_key)
        if not isinstance(self.fasteners, (tuple, list)):
            raise CadValidationError("fasteners must be a sequence of mappings")
        fasteners_t = []
        for f in self.fasteners:
            if not isinstance(f, Mapping):
                raise CadValidationError(f"fasteners entry must be a mapping, got {type(f).__name__}")
            fasteners_t.append(_freeze_value(f))
        if not isinstance(self.external_interfaces, (tuple, list)):
            raise CadValidationError("external_interfaces must be a sequence of mappings")
        ifaces_t = []
        for iface in self.external_interfaces:
            if not isinstance(iface, Mapping):
                raise CadValidationError(f"external_interfaces entry must be a mapping, got {type(iface).__name__}")
            ifaces_t.append(_freeze_value(iface))
        object.__setattr__(self, "parts", parts_t)
        object.__setattr__(self, "keepouts", keepouts_t)
        object.__setattr__(self, "joints", joints_t)
        object.__setattr__(self, "flat_patterns", fps_t)
        object.__setattr__(self, "fasteners", tuple(fasteners_t))
        object.__setattr__(self, "external_interfaces", tuple(ifaces_t))


def normalize_project_output(raw_dict: Any) -> AssemblyResult:
    """Validate and normalize build_project(prm) output into a frozen AssemblyResult."""
    if isinstance(raw_dict, AssemblyResult):
        return raw_dict
    if not isinstance(raw_dict, Mapping):
        raise CadValidationError(f"project output must be a mapping or AssemblyResult, got {type(raw_dict).__name__}")
    unknown = set(raw_dict.keys()) - ASSEMBLY_OUTPUT_KEYS
    if unknown:
        raise CadValidationError(f"unknown keys in project output: {sorted(unknown)}")
    if "parts" not in raw_dict:
        raise CadValidationError("project output must include 'parts'")
    raw_fps = raw_dict.get("flat_patterns", ())
    if isinstance(raw_fps, Mapping):
        fp_items: List[FlatPatternEntry] = []
        for fp_key, fp_val in raw_fps.items():
            if not isinstance(fp_val, FlatPatternEntry):
                raise CadValidationError(f"flat_patterns[{fp_key!r}] must be FlatPatternEntry, got {type(fp_val).__name__}")
            if fp_key != fp_val.part_key:
                raise CadValidationError(
                    f"flat_patterns mapping key {fp_key!r} does not match entry.part_key {fp_val.part_key!r}"
                )
            fp_items.append(fp_val)
        norm_fps: Any = tuple(fp_items)
    else:
        norm_fps = raw_fps
    return AssemblyResult(
        skeleton=raw_dict.get("skeleton"),
        parts=raw_dict["parts"],
        keepouts=raw_dict.get("keepouts", ()),
        joints=raw_dict.get("joints", ()),
        flat_patterns=norm_fps,
        fasteners=raw_dict.get("fasteners", ()),
        external_interfaces=raw_dict.get("external_interfaces", ()),
    )


def _validate_out_dir(out_dir: Union[Path, str]) -> Path:
    if not isinstance(out_dir, (str, Path)):
        raise CadValidationError(f"out_dir must be a str or Path, got {type(out_dir).__name__}")
    raw_str = str(out_dir).strip()
    if not raw_str:
        raise CadValidationError("out_dir must not be empty")
    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        raise CadValidationError(f"out_dir must not contain '..' traversal: {raw_str!r}")
    expanded = raw_path.expanduser()
    if expanded.is_symlink():
        raise CadValidationError(f"out_dir must not be a symlink: {raw_str!r}")
    resolved = expanded.resolve()
    legacy_root = (Path.home() / ".monozukuri").resolve()
    if resolved == legacy_root or legacy_root in resolved.parents:
        raise CadValidationError(f"out_dir must not point inside legacy ~/.monozukuri: {raw_str!r}")
    return resolved


def _safe_child_path(base_dir: Path, *parts: str) -> Path:
    cur = base_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise CadValidationError(f"output path component must not be a symlink: {cur}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(base_dir):
        raise CadValidationError(f"output path escapes out_dir: {cur}")
    return cur


def _align_for_print(solid: Any, print_up: Optional[Vec3]) -> Any:
    b3d = _b3d()
    up = print_up if print_up is not None else (0.0, 0.0, 1.0)
    z_axis: Vec3 = (0.0, 0.0, 1.0)
    dot = max(-1.0, min(1.0, _vec_dot(up, z_axis)))
    aligned = solid
    if dot < -1.0 + 1e-9:
        aligned = solid.rotate(b3d.Axis.X, 180.0)
    elif dot < 1.0 - 1e-9:
        rot_axis = _vec_unit(_vec_cross(up, z_axis))
        angle_deg = math.degrees(math.acos(dot))
        aligned = solid.rotate(b3d.Axis((0.0, 0.0, 0.0), rot_axis), angle_deg)
    bb = aligned.bounding_box()
    return aligned.moved(b3d.Pos(0.0, 0.0, -float(bb.min.Z)))


def _hex_to_rgba(color: Optional[str], role: str) -> List[int]:
    if color is not None and COLOR_HEX_RE.match(color):
        return [int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16), 255]
    if role == "cots":
        return [110, 115, 120, 255]
    return [140, 175, 210, 255]


def _extract_2d_coords(item: Any) -> List[Tuple[float, float]]:
    if hasattr(item, "exterior"):
        return [(float(x), float(y)) for x, y, *_ in item.exterior.coords]
    if hasattr(item, "coords"):
        return [(float(x), float(y)) for x, y, *_ in item.coords]
    if hasattr(item, "outer_wire"):
        item = item.outer_wire()
    if hasattr(item, "edges") and callable(item.edges):
        edges = list(item.order_edges()) if hasattr(item, "order_edges") and callable(item.order_edges) else list(item.edges())
        if not edges:
            return []

        def _pt2(vec: Any) -> Tuple[float, float]:
            return (float(vec.X), float(vec.Y))

        def _dist2(a: Tuple[float, float], b: Tuple[float, float]) -> float:
            return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2

        pts: List[Tuple[float, float]] = []
        for idx, edge in enumerate(edges):
            p0 = _pt2(edge.position_at(0.0))
            p1 = _pt2(edge.position_at(1.0))
            reverse = False
            if idx == 0 and len(edges) > 1:
                n0 = _pt2(edges[1].position_at(0.0))
                n1 = _pt2(edges[1].position_at(1.0))
                d_start = min(_dist2(p0, n0), _dist2(p0, n1))
                d_end = min(_dist2(p1, n0), _dist2(p1, n1))
                reverse = d_start < d_end
            elif idx > 0:
                prev_end = pts[-1]
                reverse = _dist2(prev_end, p1) < _dist2(prev_end, p0)

            length = float(getattr(edge, "length", 1.0))
            samples = max(4, min(128, int(math.ceil(length / 0.5))))
            start_i = 0 if idx == 0 else 1
            for i in range(start_i, samples + 1):
                u = float(samples - i) / float(samples) if reverse else float(i) / float(samples)
                pts.append(_pt2(edge.position_at(u)))
        return pts
    if isinstance(item, (tuple, list)):
        pts_list: List[Tuple[float, float]] = []
        for pt in item:
            if isinstance(pt, (tuple, list)) and len(pt) >= 2:
                pts_list.append((_require_finite(pt[0], "wire_x"), _require_finite(pt[1], "wire_y")))
            elif hasattr(pt, "X") and hasattr(pt, "Y"):
                pts_list.append((float(pt.X), float(pt.Y)))
            else:
                raise CadValidationError(f"unsupported 2D point in wire: {pt!r}")
        return pts_list
    raise CadValidationError(f"unsupported 2D wire object: {type(item).__name__}")


def _to_shapely_polygon(item: Any, label: str) -> Any:
    sgeom, _ = _shapely()
    if isinstance(item, sgeom.Polygon):
        poly = item
    else:
        coords = _extract_2d_coords(item)
        if len(coords) < 3:
            raise CadGeometryError(f"{label} must have at least 3 vertices to form a closed polygon")
        poly = sgeom.Polygon(coords)
    if poly.is_empty or not poly.is_valid or poly.area <= 1e-8:
        raise CadGeometryError(f"{label} is empty or not a valid closed polygon")
    return poly


def _to_shapely_linestring(item: Any) -> Any:
    sgeom, _ = _shapely()
    if isinstance(item, (sgeom.LineString, sgeom.LinearRing)):
        return item
    coords = _extract_2d_coords(item)
    if len(coords) < 2:
        raise CadGeometryError("engrave wire must have at least 2 points")
    return sgeom.LineString(coords)


def _coords_to_svg_path(coords: Sequence[Tuple[float, float]], closed: bool) -> str:
    if not coords:
        return ""
    parts = [f"M {coords[0][0]:.4f} {coords[0][1]:.4f}"]
    for x, y in coords[1:]:
        parts.append(f"L {x:.4f} {y:.4f}")
    if closed:
        parts.append("Z")
    return " ".join(parts)


def _compensate_flat_pattern(
    fp: FlatPatternEntry,
    kerf_mode: str,
) -> Tuple[List[Any], List[Any], List[Any]]:
    sgeom, sops = _shapely()
    raw_outers = [_to_shapely_polygon(w, f"{fp.part_key}.outer_wires") for w in fp.outer_wires]
    if not raw_outers:
        raise CadGeometryError(f"flat pattern {fp.part_key!r} must have at least one outer_wire")
    raw_inners = [_to_shapely_polygon(w, f"{fp.part_key}.inner_wires") for w in fp.inner_wires]
    engraves = [_to_shapely_linestring(w) for w in fp.engrave_wires]

    if kerf_mode == "precompensated" and fp.kerf_mm > BOUNDARY_EPS:
        half_k = fp.kerf_mm / 2.0
        comp_outers: List[Any] = []
        for poly in raw_outers:
            buf = poly.buffer(half_k, join_style=2, mitre_limit=5.0)
            if buf.is_empty or not buf.is_valid or buf.area <= 1e-8:
                raise CadGeometryError(f"kerf outer offset failed for {fp.part_key!r}")
            if isinstance(buf, sgeom.Polygon):
                comp_outers.append(buf)
            elif hasattr(buf, "geoms"):
                comp_outers.extend(g for g in buf.geoms if isinstance(g, sgeom.Polygon) and g.area > 1e-8)
            else:
                raise CadGeometryError(f"kerf outer offset produced non-polygon for {fp.part_key!r}")
        outer_union = sops.unary_union(comp_outers)
        comp_inners: List[Any] = []
        for hole in raw_inners:
            buf = hole.buffer(-half_k, join_style=2, mitre_limit=5.0)
            if buf.is_empty or not buf.is_valid or buf.area <= 1e-8:
                raise CadGeometryError(
                    f"kerf_hole_collapsed: inner hole in {fp.part_key!r} vanished after -{half_k:.3f} mm offset"
                )
            sub_holes = [buf] if isinstance(buf, sgeom.Polygon) else [
                g for g in getattr(buf, "geoms", ()) if isinstance(g, sgeom.Polygon) and g.area > 1e-8
            ]
            if not sub_holes:
                raise CadGeometryError(f"kerf_hole_collapsed: inner hole in {fp.part_key!r} vanished")
            for sh in sub_holes:
                if sh.difference(outer_union).area > 1e-6:
                    raise CadGeometryError(
                        f"kerf_hole_escapes_outer: inner hole in {fp.part_key!r} escapes outer contour"
                    )
                comp_inners.append(sh)
        return comp_outers, comp_inners, engraves

    return raw_outers, raw_inners, engraves


def _render_flat_pattern_svg(
    fp: FlatPatternEntry,
    outers: Sequence[Any],
    inners: Sequence[Any],
    engraves: Sequence[Any],
    kerf_mode: str,
) -> Tuple[str, List[float]]:
    all_geoms = list(outers) + list(inners) + list(engraves)
    min_x = min(float(g.bounds[0]) for g in all_geoms)
    min_y = min(float(g.bounds[1]) for g in all_geoms)
    max_x = max(float(g.bounds[2]) for g in all_geoms)
    max_y = max(float(g.bounds[3]) for g in all_geoms)
    w_mm = max(1e-3, max_x - min_x)
    h_mm = max(1e-3, max_y - min_y)

    meta_payload = json.dumps(
        {
            "part_key": fp.part_key,
            "process": fp.process,
            "kerf_mode": kerf_mode,
            "kerf_applied_in_cad": bool(kerf_mode == "precompensated" and fp.kerf_mm > BOUNDARY_EPS),
            "kerf_mm": fp.kerf_mm,
            "slot_fit_mm": fp.slot_fit_mm,
        },
        sort_keys=True,
    )

    lines: List[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'width="{w_mm:.4f}mm" height="{h_mm:.4f}mm" '
            f'viewBox="{min_x:.4f} {min_y:.4f} {w_mm:.4f} {h_mm:.4f}">'
        ),
        f"  <metadata>{_xml_escape(meta_payload)}</metadata>",
        '  <g id="CUT_OUTER" fill="none" stroke="#0000ff" stroke-width="0.1">',
    ]
    for poly in outers:
        d_attr = _coords_to_svg_path([(float(x), float(y)) for x, y, *_ in poly.exterior.coords], closed=True)
        lines.append(f'    <path d="{d_attr}" />')
    lines.append("  </g>")
    lines.append('  <g id="CUT_INNER" fill="none" stroke="#ff0000" stroke-width="0.1">')
    for poly in inners:
        d_attr = _coords_to_svg_path([(float(x), float(y)) for x, y, *_ in poly.exterior.coords], closed=True)
        lines.append(f'    <path d="{d_attr}" />')
    lines.append("  </g>")
    lines.append('  <g id="ENGRAVE" fill="none" stroke="#00aa00" stroke-width="0.1">')
    for ls in engraves:
        d_attr = _coords_to_svg_path([(float(x), float(y)) for x, y, *_ in ls.coords], closed=False)
        lines.append(f'    <path d="{d_attr}" />')
    lines.append("  </g>")
    lines.append("</svg>")
    return "\n".join(lines) + "\n", [round(w_mm, 6), round(h_mm, 6), round(fp.thickness_mm, 6)]


def export_free_formats(
    parts: Sequence[PartEntry],
    out_dir: Union[Path, str],
    *,
    formats: Sequence[str] = ("3mf", "stl", "glb"),
    flat_patterns: Optional[Sequence[FlatPatternEntry]] = None,
    kerf_mode: str = "slicer_lightburn",
    include_cots: bool = False,
    version: str = "v01",
    mesh_tol_mm: float = 0.02,
    mesh_angular_rad: float = 0.1,
) -> Dict[str, object]:
    """Export Free-tier fabrication and preview files (3MF, STL, GLB, SVG) with print_up alignment and safety guards."""
    if not isinstance(formats, (tuple, list, set, frozenset)) or len(formats) == 0:
        raise CadValidationError("formats must be a non-empty sequence of format names")
    fmt_list: List[str] = []
    for raw_fmt in formats:
        if type(raw_fmt) is not str or not raw_fmt.strip():
            raise CadValidationError(f"format name must be a non-empty string, got {raw_fmt!r}")
        f_norm = raw_fmt.strip().lower()
        if f_norm not in FREE_EXPORT_FORMATS:
            raise CadTierError(
                f"export format {raw_fmt!r} requires Pro tier (Free tier supports only {sorted(FREE_EXPORT_FORMATS)})"
            )
        if f_norm not in fmt_list:
            fmt_list.append(f_norm)

    if type(kerf_mode) is not str or kerf_mode not in KERF_MODES:
        raise CadValidationError(f"kerf_mode must be one of {sorted(KERF_MODES)}, got {kerf_mode!r}")
    _require_bool(include_cots, "include_cots")
    _require_nonempty_str(version, "version")
    tol_mm = _require_pos(mesh_tol_mm, "mesh_tol_mm")
    ang_rad = _require_pos(mesh_angular_rad, "mesh_angular_rad")

    if not isinstance(parts, (tuple, list)):
        raise CadValidationError("parts must be a sequence of PartEntry")
    part_map: Dict[str, PartEntry] = {}
    for entry in parts:
        if not isinstance(entry, PartEntry):
            raise CadValidationError(f"parts entry must be PartEntry, got {type(entry).__name__}")
        if entry.key in part_map:
            raise CadValidationError(f"duplicate part key: {entry.key!r}")
        part_map[entry.key] = entry

    fp_list: List[FlatPatternEntry] = []
    if flat_patterns is not None:
        if not isinstance(flat_patterns, (tuple, list)):
            raise CadValidationError("flat_patterns must be a sequence of FlatPatternEntry")
        seen_fp = set()
        for fp in flat_patterns:
            if not isinstance(fp, FlatPatternEntry):
                raise CadValidationError(f"flat_patterns entry must be FlatPatternEntry, got {type(fp).__name__}")
            if fp.part_key in seen_fp:
                raise CadValidationError(f"duplicate flat_patterns part_key: {fp.part_key!r}")
            seen_fp.add(fp.part_key)
            fp_list.append(fp)

    base_dir = _validate_out_dir(out_dir)

    print_targets = [
        entry
        for entry in parts
        if (entry.role == "manufactured" and entry.process in PRINT_PROCESSES)
        or (include_cots and entry.role == "cots")
    ]
    if ("3mf" in fmt_list or "stl" in fmt_list) and print_targets:
        _safe_child_path(base_dir, "mfg", "print")
        for entry in print_targets:
            if "3mf" in fmt_list:
                _safe_child_path(base_dir, "mfg", "print", f"{entry.key}.3mf")
            if "stl" in fmt_list:
                _safe_child_path(base_dir, "mfg", "print", f"{entry.key}.stl")
    if "glb" in fmt_list and parts:
        _safe_child_path(base_dir, "model.glb")
    if "svg" in fmt_list and any(fp.process in CUT2D_PROCESSES for fp in fp_list):
        _safe_child_path(base_dir, "mfg", "cut2d")
        for fp in fp_list:
            if fp.process in CUT2D_PROCESSES:
                _safe_child_path(base_dir, "mfg", "cut2d", f"{fp.part_key}.svg")

    svg_prepared: List[Tuple[FlatPatternEntry, str, List[float]]] = []
    if "svg" in fmt_list:
        for fp in fp_list:
            if fp.process not in CUT2D_PROCESSES:
                continue
            linked_part = part_map.get(fp.part_key)
            if fp.laser_safe is False or (linked_part is not None and linked_part.laser_safe is False):
                raise CadSafetyError(
                    f"laser_safe is False for part {fp.part_key!r}; refusing to export 2D laser SVG"
                )
            outers, inners, engraves = _compensate_flat_pattern(fp, kerf_mode)
            svg_text, extents = _render_flat_pattern_svg(fp, outers, inners, engraves, kerf_mode)
            svg_prepared.append((fp, svg_text, extents))

    files_out: List[Dict[str, object]] = []
    warnings_out: List[str] = []

    if ("3mf" in fmt_list or "stl" in fmt_list) and print_targets:
        b3d = _b3d()
        print_dir = _safe_child_path(base_dir, "mfg", "print")
        print_dir.mkdir(parents=True, exist_ok=True)
        for entry in print_targets:
            aligned = _align_for_print(entry.solid, entry.print_up)
            bb = aligned.bounding_box()
            extents = [round(float(bb.size.X), 6), round(float(bb.size.Y), 6), round(float(bb.size.Z), 6)]
            if "3mf" in fmt_list:
                out_3mf = _safe_child_path(base_dir, "mfg", "print", f"{entry.key}.3mf")
                mesher = b3d.Mesher(unit=b3d.Unit.MM)
                mesher.add_shape(aligned)
                mesher.write(str(out_3mf))
                files_out.append(
                    {
                        "format": "3mf",
                        "part_key": entry.key,
                        "path": str(out_3mf),
                        "size_bytes": out_3mf.stat().st_size,
                        "extents_mm": extents,
                    }
                )
            if "stl" in fmt_list:
                out_stl = _safe_child_path(base_dir, "mfg", "print", f"{entry.key}.stl")
                b3d.export_stl(
                    aligned,
                    str(out_stl),
                    tolerance=tol_mm,
                    angular_tolerance=ang_rad,
                    ascii_format=False,
                )
                files_out.append(
                    {
                        "format": "stl",
                        "part_key": entry.key,
                        "path": str(out_stl),
                        "size_bytes": out_stl.stat().st_size,
                        "extents_mm": extents,
                    }
                )

    if "glb" in fmt_list and parts:
        trimesh = _trimesh()
        scene = trimesh.Scene()
        all_min = [float("inf"), float("inf"), float("inf")]
        all_max = [float("-inf"), float("-inf"), float("-inf")]
        for entry in parts:
            verts_raw, tris_raw = entry.solid.tessellate(tolerance=tol_mm, angular_tolerance=ang_rad)
            verts = [[float(v.X), float(v.Y), float(v.Z)] for v in verts_raw]
            faces = [[int(t[0]), int(t[1]), int(t[2])] for t in tris_raw]
            mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
            rgba = _hex_to_rgba(entry.color, entry.role)
            mesh.visual.face_colors = [rgba] * len(faces)
            scene.add_geometry(mesh, node_name=entry.key, geom_name=entry.key)
            bb = entry.solid.bounding_box()
            all_min = [min(all_min[0], float(bb.min.X)), min(all_min[1], float(bb.min.Y)), min(all_min[2], float(bb.min.Z))]
            all_max = [max(all_max[0], float(bb.max.X)), max(all_max[1], float(bb.max.Y)), max(all_max[2], float(bb.max.Z))]
        base_dir.mkdir(parents=True, exist_ok=True)
        out_glb = _safe_child_path(base_dir, "model.glb")
        glb_bytes = scene.export(file_type="glb")
        out_glb.write_bytes(glb_bytes)
        files_out.append(
            {
                "format": "glb",
                "part_key": "__assembly__",
                "path": str(out_glb),
                "size_bytes": out_glb.stat().st_size,
                "extents_mm": [
                    round(all_max[0] - all_min[0], 6),
                    round(all_max[1] - all_min[1], 6),
                    round(all_max[2] - all_min[2], 6),
                ],
            }
        )

    if "svg" in fmt_list and svg_prepared:
        cut_dir = _safe_child_path(base_dir, "mfg", "cut2d")
        cut_dir.mkdir(parents=True, exist_ok=True)
        for fp, svg_text, extents in svg_prepared:
            out_svg = _safe_child_path(base_dir, "mfg", "cut2d", f"{fp.part_key}.svg")
            out_svg.write_text(svg_text, encoding="utf-8")
            files_out.append(
                {
                    "format": "svg",
                    "part_key": fp.part_key,
                    "path": str(out_svg),
                    "size_bytes": out_svg.stat().st_size,
                    "extents_mm": extents,
                }
            )

    return {
        "tier": "free",
        "version": version,
        "kerf_mode": kerf_mode,
        "files": files_out,
        "warnings": warnings_out,
    }
