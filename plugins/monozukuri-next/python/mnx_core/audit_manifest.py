from __future__ import annotations

import dataclasses
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .library_store import AXIS_NORM_MAX, AXIS_NORM_MIN, JOINT_KINDS, KEEPOUT_KINDS, MATERIAL_CATEGORIES
from .params_dag import (
    PROCESSES_3D,
    VALID_PROCESSES,
    VERSION_RE,
    ParamsError,
    _no_duplicate_keys,
    _reject_constant,
    evaluate_params,
    is_windows_reserved_stem,
)
from .safe_expr import is_finite_real

Vec3 = Tuple[float, float, float]

SCHEMA_VERSION = 1
DEFAULT_VERSION = "v01"
TOP_KEYS: Tuple[str, ...] = (
    "schema_version", "version", "tier", "unit", "default_process", "envelope_mm", "fab_overrides",
    "resting_plane_z", "has_feet", "requires_service_cover", "payload", "parts", "overlap_ok",
    "actuators", "homing", "external_interfaces", "joints", "keepouts", "fasteners",
    "assembly_sequence", "kcs",
)
UNIT_SCALE_TO_MM: Mapping[str, float] = MappingProxyType({"mm": 1.0, "cm": 10.0, "m": 1000.0, "inch": 25.4})

DEFAULT_CLR_FIT_MM = 0.20
DEFAULT_CONTACT_TOL_MM = 0.15
DEFAULT_SWEEP_CLEARANCE_MIN_MM = 2.5
DEFAULT_THT_LEAD_MM = 3.5
DEFAULT_MAX_WALL_RECESS_MM = 1.5
IO_PLUG_TONGUE_MAX_LEN_MM = 3.0
# 理由: #6 仕様書 §2-3 (2)。direction の無い box は x・y・z に沿って置くので、長さの軸（û）は +z になる。up_axis の平行の検査と、チェッカーの基底の両方でこの値を使う
DEFAULT_KEEPOUT_DIRECTION: Vec3 = (0.0, 0.0, 1.0)
# 理由: up_axis が挿抜方向とほぼ平行だと右手系の基底が定まらないため、内積の絶対値がこれを超える指定を拒む（仕様書 §2-1 (2) と #6 §2-3）
PARALLEL_DOT_LIMIT = 0.99
CLR_FIT_GUIDELINE_SOURCE = "guideline:dfm-rules.md#fdm-locating-fit"
CONTACT_TOL_GUIDELINE_SOURCE = "guideline:checks-k0-k12.md#K9-graph"
# 理由: 正規のマニフェストは最も深くても 6 段（parts → 部品 → hole_openings → 要素 → axis）なので、その 5 倍を上限にして、より深い入力は誤りか悪意として拒む
MAX_NESTING_DEPTH = 32

PART_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
ROLES: FrozenSet[str] = frozenset({"manufactured", "cots"})
SIGNED_AXES: Tuple[str, ...] = ("+x", "-x", "+y", "-y", "+z", "-z")
AXIS_VECTORS: Mapping[str, Vec3] = MappingProxyType(
    {
        "+x": (1.0, 0.0, 0.0), "-x": (-1.0, 0.0, 0.0),
        "+y": (0.0, 1.0, 0.0), "-y": (0.0, -1.0, 0.0),
        "+z": (0.0, 0.0, 1.0), "-z": (0.0, 0.0, -1.0),
        "x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0),
    }
)
ACTUATOR_KINDS: FrozenSet[str] = frozenset({"stepper", "continuous_servo", "servo", "dc_motor", "solenoid", "manual"})
DRIVE_LOCKS: FrozenSet[str] = frozenset(
    {"double_d", "single_d", "keyway", "spline", "cross_pin", "set_screw_flat", "none"}
)
BEARING_ROLES: FrozenSet[str] = frozenset({"locating", "non_locating"})
BEARING_SUPPORTS: FrozenSet[str] = frozenset({"commercial_bearing", "bushing", "metal_shaft", "plastic_direct"})
KEEPOUT_SHAPES: FrozenSet[str] = frozenset({"box", "cylinder", "stepped_prism"})
FASTENER_TARGET_KINDS: FrozenSet[str] = frozenset({"tapped", "insert", "nut_trap", "through_nut"})
KC_KINDS: FrozenSet[str] = frozenset({"clearance_range", "window_aperture"})
SECTION_PLANES: FrozenSet[str] = frozenset({"X", "Y", "Z"})

FAB_OVERRIDE_DEFAULTS: Mapping[str, float] = MappingProxyType(
    {
        "clr_fit": DEFAULT_CLR_FIT_MM,
        "contact_tol_mm": DEFAULT_CONTACT_TOL_MM,
        "sweep_clearance_min_mm": DEFAULT_SWEEP_CLEARANCE_MIN_MM,
    }
)
PAYLOAD_KEYS: FrozenSet[str] = frozenset({"name", "min_cross_section_mm", "max_envelope_mm"})
PART_KEYS: FrozenSet[str] = frozenset(
    {
        "file", "role", "process", "material_category", "print_up", "is_fastener", "is_reference",
        "is_conductive", "has_insulator", "alignment_critical", "free_dirs", "is_pcb",
        "board_bottom_normal", "tht_lead_mm", "pcb_exclude_parts", "hole_openings",
    }
)
PART_FLAGS: Tuple[str, ...] = ("is_fastener", "is_reference", "is_conductive", "has_insulator", "alignment_critical")
HOLE_OPENING_KEYS: FrozenSet[str] = frozenset({"axis", "slab_depth_mm", "ignore_fastener_holes"})
OVERLAP_KEYS: FrozenSet[str] = frozenset({"parts", "max_volume_mm3", "reason"})
ACTUATOR_KEYS: FrozenSet[str] = frozenset(
    {"id", "part", "kind", "indexes_positions", "rated_torque_n_mm", "peak_load_torque_n_mm"}
)
HOMING_KEYS: FrozenSet[str] = frozenset({"method", "target_part", "sensor_part"})
INTERFACE_KEYS: FrozenSet[str] = frozenset(
    {"id", "part", "kind", "direction", "plug_w_mm", "plug_h_mm", "tongue_depth_mm"}
)
JOINT_KEYS: FrozenSet[str] = frozenset(
    {
        "id", "parent", "child", "kind", "origin_mm", "axis", "range_deg", "range_mm", "limits",
        "moving_parts", "excluded_contact_pairs", "drive_lock", "set_screw_origin_mm", "set_screw_axis",
        "flat_origin_mm", "flat_normal", "shaft_id", "bearing_role", "bearing_support", "is_motorized",
    }
)
KEEPOUT_COMMON_KEYS: FrozenSet[str] = frozenset(
    {"id", "kind", "parent_part", "exclude_parts", "shape", "origin_mm", "interface_id"}
)
KEEPOUT_SHAPE_KEYS: Mapping[str, FrozenSet[str]] = MappingProxyType(
    {
        "box": frozenset({"size_mm", "direction", "up_axis", "max_wall_recess_mm"}),
        "cylinder": frozenset({"diameter_mm", "length_mm", "axis"}),
        "stepped_prism": frozenset(
            {"direction", "up_axis", "tongue_size_mm", "overmold_size_mm", "max_wall_recess_mm"}
        ),
    }
)
FASTENER_KEYS: FrozenSet[str] = frozenset(
    {
        "id", "fastener_part", "target_part", "through_parts", "nominal_d_mm", "target_kind",
        "hole_depth_mm", "engagement_mm", "insert_length_mm", "head_z_min_mm", "edge_distance_mm",
        "hole_diameter_mm", "origin_mm", "axis", "target_material_category",
    }
)
STEP_KEYS: FrozenSet[str] = frozenset(
    {"step", "part", "insert_dir", "twist_deg", "twist_axis", "twist_origin_mm", "fastener_ids", "service_cover"}
)
KC_KEYS: FrozenSet[str] = frozenset(
    {
        "id", "kind", "parts", "min_mm", "max_mm", "target_mm", "view_axis", "measure_axis",
        "section_plane", "section_coord_mm", "basis",
    }
)

NATIVE_INTERFACE_ALIASES: Mapping[str, str] = MappingProxyType(
    {"dir": "direction", "plug_w": "plug_w_mm", "plug_h": "plug_h_mm", "tongue_depth": "tongue_depth_mm"}
)
NATIVE_JOINT_CENTER_KEYS: Mapping[str, Tuple[int, int]] = MappingProxyType(
    {"center_yz": (1, 2), "center_xz": (0, 2), "center_xy": (0, 1)}
)
NATIVE_UNSPECIFIED_KIND = "unspecified"
NO_PAYLOAD_NAMES: FrozenSet[str] = frozenset({"none", "null", "n/a", "-"})
NATIVE_ENVELOPE_KEYS: Tuple[Tuple[str, Tuple[str, str, Optional[str]]], ...] = (
    ("bed", ("bed_x", "bed_y", "bed_z")),
    ("envelope", ("envelope_x", "envelope_y", "envelope_z")),
    ("laser", ("laser_x", "laser_y", None)),
)


class AuditManifestError(ValueError):
    pass


def _printable(errors: Sequence[str]) -> List[str]:
    return [e.encode("utf-8", "backslashreplace").decode("utf-8") for e in errors]


class AuditManifestValidationError(AuditManifestError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: Tuple[str, ...] = tuple(_printable(errors))
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class EnvelopeMM:
    x: float
    y: float
    z: Optional[float]


@dataclass(frozen=True)
class FabOverrides:
    clr_fit: float = DEFAULT_CLR_FIT_MM
    contact_tol_mm: float = DEFAULT_CONTACT_TOL_MM
    sweep_clearance_min_mm: float = DEFAULT_SWEEP_CLEARANCE_MIN_MM


@dataclass(frozen=True)
class Payload:
    name: Optional[str]
    min_cross_section_mm: Optional[float]
    max_envelope_mm: Optional[Vec3]


@dataclass(frozen=True)
class HoleOpening:
    axis: str
    directions: Tuple[Vec3, ...]
    slab_depth_mm: Optional[float] = None
    ignore_fastener_holes: bool = True


@dataclass(frozen=True)
class PartConfig:
    file: Optional[str] = None
    role: str = "manufactured"
    process: Optional[str] = None
    material_category: Optional[str] = None
    print_up: Optional[Vec3] = None
    is_fastener: bool = False
    is_reference: bool = False
    is_conductive: bool = False
    has_insulator: bool = False
    alignment_critical: bool = False
    free_dirs: Tuple[str, ...] = ()
    is_pcb: bool = False
    board_bottom_normal: Optional[Vec3] = None
    tht_lead_mm: float = DEFAULT_THT_LEAD_MM
    pcb_exclude_parts: Tuple[str, ...] = ()
    hole_openings: Optional[Tuple[HoleOpening, ...]] = None


@dataclass(frozen=True)
class OverlapAllowance:
    parts: Tuple[str, str]
    max_volume_mm3: Optional[float]
    reason: str


@dataclass(frozen=True)
class Actuator:
    id: str
    part: Optional[str]
    kind: str
    indexes_positions: bool
    rated_torque_n_mm: Optional[float]
    peak_load_torque_n_mm: Optional[float]


@dataclass(frozen=True)
class Homing:
    method: Optional[str]
    target_part: Optional[str]
    sensor_part: Optional[str]


@dataclass(frozen=True)
class ExternalInterface:
    id: str
    part: str
    kind: str
    direction: Vec3
    plug_w_mm: Optional[float]
    plug_h_mm: Optional[float]
    tongue_depth_mm: Optional[float]


@dataclass(frozen=True)
class Joint:
    id: str
    parent: str
    child: str
    kind: str
    origin_mm: Optional[Vec3]
    axis: Optional[Vec3]
    range_deg: Optional[Tuple[float, float]]
    range_mm: Optional[Tuple[float, float]]
    moving_parts: Tuple[str, ...]
    excluded_contact_pairs: Tuple[Tuple[str, str], ...]
    drive_lock: Optional[str]
    set_screw_origin_mm: Optional[Vec3]
    set_screw_axis: Optional[Vec3]
    flat_origin_mm: Optional[Vec3]
    flat_normal: Optional[Vec3]
    shaft_id: Optional[str]
    bearing_role: Optional[str]
    bearing_support: Optional[str]
    is_motorized: bool


@dataclass(frozen=True)
class Keepout:
    id: str
    kind: str
    shape: str
    origin_mm: Vec3
    parent_part: Optional[str]
    exclude_parts: Tuple[str, ...]
    size_mm: Optional[Vec3]
    direction: Optional[Vec3]
    up_axis: Optional[Vec3]
    diameter_mm: Optional[float]
    length_mm: Optional[float]
    axis: Optional[Vec3]
    tongue_size_mm: Optional[Vec3]
    overmold_size_mm: Optional[Vec3]
    max_wall_recess_mm: Optional[float]
    interface_id: Optional[str]


@dataclass(frozen=True)
class Fastener:
    id: str
    fastener_part: Optional[str]
    target_part: str
    through_parts: Tuple[str, ...]
    nominal_d_mm: float
    target_kind: str
    hole_depth_mm: Optional[float]
    engagement_mm: float
    insert_length_mm: Optional[float]
    head_z_min_mm: Optional[float]
    edge_distance_mm: Optional[float]
    hole_diameter_mm: Optional[float]
    origin_mm: Optional[Vec3]
    axis: Optional[Vec3]
    target_material_category: Optional[str]


@dataclass(frozen=True)
class AssemblyStep:
    step: int
    part: str
    insert_dir: Vec3
    twist_deg: float
    twist_axis: Optional[Vec3]
    twist_origin_mm: Optional[Vec3]
    fastener_ids: Tuple[str, ...]
    service_cover: bool


@dataclass(frozen=True)
class KeyCharacteristic:
    id: str
    kind: str
    parts: Tuple[str, str]
    min_mm: Optional[float]
    max_mm: Optional[float]
    target_mm: Optional[Tuple[float, float]]
    view_axis: Optional[Vec3]
    measure_axis: Optional[Vec3]
    section_plane: Optional[str]
    section_coord_mm: Optional[float]
    basis: Optional[str]


@dataclass(frozen=True)
class AuditContext:
    schema_version: int
    version: str
    tier: Optional[int]
    unit: str
    default_process: Optional[str]
    envelope_mm: Optional[EnvelopeMM]
    fab_overrides: FabOverrides
    resting_plane_z: Optional[float]
    has_feet: bool
    requires_service_cover: bool
    payload: Optional[Payload]
    parts: Mapping[str, PartConfig]
    overlap_ok: Tuple[OverlapAllowance, ...]
    actuators: Tuple[Actuator, ...]
    homing: Optional[Homing]
    external_interfaces: Tuple[ExternalInterface, ...]
    joints: Tuple[Joint, ...]
    keepouts: Tuple[Keepout, ...]
    fasteners: Tuple[Fastener, ...]
    assembly_sequence: Tuple[AssemblyStep, ...]
    kcs: Tuple[KeyCharacteristic, ...]
    source_mode: str
    clr_fit_source: str
    contact_tol_source: str
    envelope_source: Optional[str]
    datum_root: Optional[str]
    part_aliases: Mapping[str, Tuple[str, ...]]
    joints_declared: bool
    fasteners_declared: bool
    pcb_declared: bool
    assembly_sequence_declared: bool
    fab_fallback: bool = False

    @property
    def clr_fit(self) -> float:
        return self.fab_overrides.clr_fit

    @property
    def contact_tol_mm(self) -> float:
        return self.fab_overrides.contact_tol_mm

    @property
    def unit_scale_to_mm(self) -> float:
        return UNIT_SCALE_TO_MM[self.unit]

    def part_config(self, part_key: str) -> PartConfig:
        found = self.parts.get(part_key)
        if found is not None:
            return found
        return PartConfig(process=self.default_process)


def _norm(v: Sequence[float]) -> float:
    return math.hypot(*v)


def _unit(v: Sequence[float]) -> Vec3:
    # 理由: float の上限に近い成分では長さが inf になり、割るとゼロベクトルになるので、最大の成分で割ってから長さを出す
    scale = max(abs(c) for c in v)
    w = (v[0] / scale, v[1] / scale, v[2] / scale)
    n = _norm(w)
    return (w[0] / n, w[1] / n, w[2] / n)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _is_text(value: object) -> bool:
    return type(value) is str and value.strip() != ""


def _structure_errors(doc: object) -> List[str]:
    errors: List[str] = []
    stack: List[Tuple[object, int, str]] = [(doc, 1, "document")]
    while stack:
        node, depth, label = stack.pop()
        if isinstance(node, (dict, list)) and depth > MAX_NESTING_DEPTH:
            return [f"{label}: nesting is deeper than {MAX_NESTING_DEPTH} levels"]
        if isinstance(node, dict):
            for key, value in node.items():
                if type(key) is str and _has_lone_surrogate(key):
                    errors.append(f"{label}: a key contains a lone surrogate character")
                stack.append((value, depth + 1, f"{label}.{key}" if type(key) is str else label))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                stack.append((value, depth + 1, f"{label}[{i}]"))
        elif type(node) is str and _has_lone_surrogate(node):
            errors.append(f"{label}: contains a lone surrogate character")
    return sorted(set(errors))


def _has_lone_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _is_safe_relative_file(value: str) -> bool:
    if "\x00" in value or value.strip() == "":
        return False
    posix = PurePosixPath(value.replace("\\", "/"))
    windows = PureWindowsPath(value)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        return False
    return ".." not in posix.parts


class _Reader:
    def __init__(self) -> None:
        self.errors: List[str] = []

    def err(self, label: str, message: str) -> None:
        self.errors.append(f"{label}: {message}")

    def obj(self, label: str, value: object, allowed: FrozenSet[str], required: Sequence[str] = ()) -> bool:
        if not isinstance(value, dict):
            self.err(label, "must be an object")
            return False
        unknown = sorted((str(k) for k in value if k not in allowed))
        if unknown:
            self.err(label, f"unknown keys {unknown}")
        missing = [k for k in required if k not in value]
        if missing:
            self.err(label, f"missing keys {missing}")
        return True

    def num(
        self, label: str, value: object, *, gt: Optional[float] = None, ge: Optional[float] = None,
        nullable: bool = False,
    ) -> Optional[float]:
        if value is None and nullable:
            return None
        if not is_finite_real(value):
            self.err(label, "must be a finite number (booleans are not numbers)" + (" or null" if nullable else ""))
            return None
        out = float(value)
        if gt is not None and not out > gt:
            self.err(label, f"must be > {gt}")
            return None
        if ge is not None and not out >= ge:
            self.err(label, f"must be >= {ge}")
            return None
        return out

    def flag(self, label: str, value: object) -> bool:
        if type(value) is not bool:
            self.err(label, "must be true or false")
            return False
        return value

    def text(self, label: str, value: object, *, nullable: bool = False) -> Optional[str]:
        if value is None and nullable:
            return None
        if not _is_text(value):
            self.err(label, "must be a non-empty string" + (" or null" if nullable else ""))
            return None
        return str(value)

    def choice(self, label: str, value: object, allowed: FrozenSet[str], *, nullable: bool = False) -> Optional[str]:
        if value is None and nullable:
            return None
        if not (type(value) is str and value in allowed):
            self.err(label, f"must be one of {sorted(allowed)}" + (" or null" if nullable else ""))
            return None
        return value

    def vec3(
        self, label: str, value: object, *, unit: bool = False, nonzero: bool = False, positive: bool = False,
        nullable: bool = False,
    ) -> Optional[Vec3]:
        if value is None and nullable:
            return None
        if not (isinstance(value, list) and len(value) == 3 and all(is_finite_real(c) for c in value)):
            self.err(label, "must be a list of 3 finite numbers" + (" or null" if nullable else ""))
            return None
        vec = (float(value[0]), float(value[1]), float(value[2]))
        if positive and not all(c > 0 for c in vec):
            self.err(label, "every component must be > 0")
            return None
        n = _norm(vec)
        if unit:
            if not AXIS_NORM_MIN <= n <= AXIS_NORM_MAX:
                self.err(label, f"must be a unit vector (length {AXIS_NORM_MIN}..{AXIS_NORM_MAX}), got {n:.4f}")
                return None
            return _unit(vec)
        if nonzero:
            if n == 0.0:
                self.err(label, "must not be the zero vector")
                return None
            return _unit(vec)
        return vec

    def axis(self, label: str, value: object, *, nullable: bool = True) -> Optional[Vec3]:
        if value is None and nullable:
            return None
        if type(value) is str:
            key = value.strip().lower()
            if key in AXIS_VECTORS:
                return AXIS_VECTORS[key]
            self.err(label, f"axis name must be one of {sorted(AXIS_VECTORS)}")
            return None
        return self.vec3(label, value, unit=True)

    def names(self, label: str, value: object) -> Tuple[str, ...]:
        if not (isinstance(value, list) and all(_is_text(v) for v in value)):
            self.err(label, "must be a list of non-empty strings")
            return ()
        return tuple(dict.fromkeys(value))

    def pair(self, label: str, value: object) -> Optional[Tuple[str, str]]:
        if not (isinstance(value, list) and len(value) == 2 and all(_is_text(v) for v in value)):
            self.err(label, "must be a list of 2 non-empty strings")
            return None
        if value[0] == value[1]:
            self.err(label, "the 2 names must differ")
            return None
        return (value[0], value[1])

    def interval(self, label: str, value: object) -> Optional[Tuple[float, float]]:
        if value is None:
            return None
        if not (isinstance(value, list) and len(value) == 2 and all(is_finite_real(v) for v in value)):
            self.err(label, "must be null or [min, max] of finite numbers")
            return None
        if value[0] > value[1]:
            self.err(label, "min must be <= max")
            return None
        return (float(value[0]), float(value[1]))

    def entries(self, label: str, value: object) -> List[Tuple[str, Dict[str, object]]]:
        if not isinstance(value, list):
            self.err(label, "must be a list")
            return []
        out: List[Tuple[str, Dict[str, object]]] = []
        for i, item in enumerate(value):
            if not isinstance(item, dict):
                self.err(f"{label}[{i}]", "must be an object")
                continue
            out.append((f"{label}[{i}]", item))
        return out

    def unique_ids(self, label: str, ids: Sequence[Optional[str]]) -> None:
        seen: Set[str] = set()
        for i, rid in enumerate(ids):
            if rid is None:
                continue
            if rid in seen:
                self.err(f"{label}[{i}].id", f"{rid!r} is used twice")
            seen.add(rid)


def _parse_version(r: _Reader, doc: Mapping[str, object]) -> str:
    version = doc.get("version", DEFAULT_VERSION)
    if not (type(version) is str and VERSION_RE.match(version) and not is_windows_reserved_stem(version)):
        r.err("version", f"{version!r} must match {VERSION_RE.pattern} and not be a Windows reserved name")
        return DEFAULT_VERSION
    return version


def _parse_tier(r: _Reader, doc: Mapping[str, object]) -> Optional[int]:
    tier = doc.get("tier")
    if tier is None:
        return None
    if not (type(tier) is int and tier in (1, 2, 3)):
        r.err("tier", "must be 1, 2, 3 or null (integers only)")
        return None
    return tier


def _parse_payload(r: _Reader, raw: object) -> Optional[Payload]:
    if raw is None:
        return None
    if not r.obj("payload", raw, PAYLOAD_KEYS):
        return None
    assert isinstance(raw, dict)
    name = r.text("payload.name", raw.get("name"), nullable=True)
    dmin = r.num("payload.min_cross_section_mm", raw.get("min_cross_section_mm"), gt=0.0, nullable=True)
    env = r.vec3("payload.max_envelope_mm", raw.get("max_envelope_mm"), positive=True, nullable=True)
    return Payload(name=name, min_cross_section_mm=dmin, max_envelope_mm=env)


def _parse_hole_openings(r: _Reader, label: str, raw: object) -> Optional[Tuple[HoleOpening, ...]]:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        r.err(label, "must be null or a non-empty list")
        return None
    out: List[HoleOpening] = []
    for olabel, item in r.entries(label, raw):
        if not r.obj(olabel, item, HOLE_OPENING_KEYS, ("axis",)):
            continue
        axis_raw = item.get("axis")
        directions: Tuple[Vec3, ...] = ()
        axis_name = "vector"
        if type(axis_raw) is str:
            key = axis_raw.strip().lower()
            if key in ("x", "y", "z"):
                directions = (AXIS_VECTORS["+" + key], AXIS_VECTORS["-" + key])
                axis_name = key
            elif key in SIGNED_AXES:
                directions = (AXIS_VECTORS[key],)
                axis_name = key
            else:
                r.err(f"{olabel}.axis", f"must be one of {sorted(AXIS_VECTORS)} or a unit vector")
        elif "axis" in item:
            vec = r.vec3(f"{olabel}.axis", axis_raw, unit=True)
            directions = (vec,) if vec is not None else ()
        depth = r.num(f"{olabel}.slab_depth_mm", item.get("slab_depth_mm"), gt=0.0, nullable=True)
        ignore = r.flag(f"{olabel}.ignore_fastener_holes", item.get("ignore_fastener_holes", True))
        if directions:
            out.append(HoleOpening(axis=axis_name, directions=directions, slab_depth_mm=depth, ignore_fastener_holes=ignore))
    return tuple(out)


def _parse_part(r: _Reader, label: str, raw: object, default_process: Optional[str]) -> Optional[PartConfig]:
    if not r.obj(label, raw, PART_KEYS):
        return None
    assert isinstance(raw, dict)
    file_raw = raw.get("file")
    file_value: Optional[str] = None
    if file_raw is not None:
        if type(file_raw) is not str or not _is_safe_relative_file(file_raw):
            r.err(f"{label}.file", "must be a relative path inside the input folder (no absolute path or '..')")
        else:
            file_value = file_raw
    role = r.choice(f"{label}.role", raw.get("role", "manufactured"), ROLES) or "manufactured"
    process = r.choice(f"{label}.process", raw.get("process"), VALID_PROCESSES, nullable=True)
    material = r.choice(f"{label}.material_category", raw.get("material_category"), MATERIAL_CATEGORIES, nullable=True)
    print_up_raw = raw.get("print_up")
    print_up: Optional[Vec3] = None
    if type(print_up_raw) is str:
        print_up = r.axis(f"{label}.print_up", print_up_raw)
    elif print_up_raw is not None:
        print_up = r.vec3(f"{label}.print_up", print_up_raw, nonzero=True)
    flags = {name: r.flag(f"{label}.{name}", raw.get(name, False)) for name in PART_FLAGS}
    free_raw = raw.get("free_dirs", [])
    free_dirs: Tuple[str, ...] = ()
    if not (isinstance(free_raw, list) and all(type(v) is str and v in SIGNED_AXES for v in free_raw)):
        r.err(f"{label}.free_dirs", f"must be a list of {list(SIGNED_AXES)}")
    else:
        free_dirs = tuple(dict.fromkeys(free_raw))
    tht = r.num(f"{label}.tht_lead_mm", raw.get("tht_lead_mm", DEFAULT_THT_LEAD_MM), ge=0.0)
    return PartConfig(
        file=file_value,
        role=role,
        process=process if process is not None else default_process,
        material_category=material,
        print_up=print_up,
        free_dirs=free_dirs,
        is_pcb=r.flag(f"{label}.is_pcb", raw.get("is_pcb", False)),
        board_bottom_normal=r.vec3(f"{label}.board_bottom_normal", raw.get("board_bottom_normal"), unit=True, nullable=True),
        tht_lead_mm=tht if tht is not None else DEFAULT_THT_LEAD_MM,
        pcb_exclude_parts=r.names(f"{label}.pcb_exclude_parts", raw.get("pcb_exclude_parts", [])),
        hole_openings=_parse_hole_openings(r, f"{label}.hole_openings", raw.get("hole_openings")),
        **flags,
    )


def _parse_parts(r: _Reader, raw: object, default_process: Optional[str]) -> Dict[str, PartConfig]:
    if not isinstance(raw, dict):
        r.err("parts", "must be an object keyed by part name")
        return {}
    parts: Dict[str, PartConfig] = {}
    for key, value in raw.items():
        if not (type(key) is str and PART_KEY_RE.match(key) and ".." not in key):
            r.err(f"parts.{key}", f"part key must match {PART_KEY_RE.pattern} and must not contain '..'")
            continue
        cfg = _parse_part(r, f"parts.{key}", value, default_process)
        if cfg is not None:
            parts[key] = cfg
    return parts


def _parse_envelope(
    r: _Reader, raw: object, default_process: Optional[str], parts: Mapping[str, PartConfig]
) -> Optional[EnvelopeMM]:
    if raw is None:
        return None
    if not r.obj("envelope_mm", raw, frozenset({"x", "y", "z"}), ("x", "y")):
        return None
    assert isinstance(raw, dict)
    x = r.num("envelope_mm.x", raw.get("x"), gt=0.0)
    y = r.num("envelope_mm.y", raw.get("y"), gt=0.0)
    needs_z = default_process in PROCESSES_3D or any(
        cfg.role == "manufactured" and not cfg.is_reference and cfg.process in PROCESSES_3D for cfg in parts.values()
    )
    z_raw = raw.get("z")
    if z_raw is None:
        if needs_z:
            r.err("envelope_mm.z", f"is required (> 0) when a 3D process {sorted(PROCESSES_3D)} is used")
        z = None
    else:
        z = r.num("envelope_mm.z", z_raw, gt=0.0)
    if x is None or y is None:
        return None
    return EnvelopeMM(x=x, y=y, z=z)


def _parse_fab_overrides(r: _Reader, raw: object) -> Tuple[FabOverrides, Set[str]]:
    if not r.obj("fab_overrides", raw, frozenset(FAB_OVERRIDE_DEFAULTS)):
        return FabOverrides(), set()
    assert isinstance(raw, dict)
    values = dict(FAB_OVERRIDE_DEFAULTS)
    given: Set[str] = set()
    for key in FAB_OVERRIDE_DEFAULTS:
        if key in raw:
            value = r.num(f"fab_overrides.{key}", raw[key], gt=0.0)
            if value is not None:
                values[key] = value
                given.add(key)
    return FabOverrides(**values), given


def _parse_overlap_ok(r: _Reader, raw: object) -> Tuple[OverlapAllowance, ...]:
    out: List[OverlapAllowance] = []
    seen: Set[Tuple[str, str]] = set()
    for label, item in r.entries("overlap_ok", raw):
        if not r.obj(label, item, OVERLAP_KEYS, ("parts", "reason")):
            continue
        pair = r.pair(f"{label}.parts", item.get("parts"))
        vmax = r.num(f"{label}.max_volume_mm3", item.get("max_volume_mm3"), gt=0.0, nullable=True)
        reason = r.text(f"{label}.reason", item.get("reason"))
        if pair is None or reason is None:
            continue
        key = (min(pair), max(pair))
        if key in seen:
            r.err(f"{label}.parts", f"pair {list(key)} is listed twice")
            continue
        seen.add(key)
        out.append(OverlapAllowance(parts=key, max_volume_mm3=vmax, reason=reason))
    return tuple(out)


def _parse_actuators(r: _Reader, raw: object) -> Tuple[Actuator, ...]:
    out: List[Actuator] = []
    ids: List[Optional[str]] = []
    for label, item in r.entries("actuators", raw):
        if not r.obj(label, item, ACTUATOR_KEYS, ("id", "kind")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        kind = r.choice(f"{label}.kind", item.get("kind"), ACTUATOR_KINDS)
        part = r.text(f"{label}.part", item.get("part"), nullable=True)
        indexes = r.flag(f"{label}.indexes_positions", item.get("indexes_positions", False))
        rated = r.num(f"{label}.rated_torque_n_mm", item.get("rated_torque_n_mm"), gt=0.0, nullable=True)
        peak = r.num(f"{label}.peak_load_torque_n_mm", item.get("peak_load_torque_n_mm"), gt=0.0, nullable=True)
        if rid is not None and kind is not None:
            out.append(Actuator(id=rid, part=part, kind=kind, indexes_positions=indexes,
                                rated_torque_n_mm=rated, peak_load_torque_n_mm=peak))
    r.unique_ids("actuators", ids)
    return tuple(out)


def _parse_homing(r: _Reader, raw: object) -> Optional[Homing]:
    if raw is None:
        return None
    if not r.obj("homing", raw, HOMING_KEYS):
        return None
    assert isinstance(raw, dict)
    return Homing(
        method=r.text("homing.method", raw.get("method"), nullable=True),
        target_part=r.text("homing.target_part", raw.get("target_part"), nullable=True),
        sensor_part=r.text("homing.sensor_part", raw.get("sensor_part"), nullable=True),
    )


def _parse_interfaces(r: _Reader, raw: object) -> Tuple[ExternalInterface, ...]:
    out: List[ExternalInterface] = []
    ids: List[Optional[str]] = []
    for label, item in r.entries("external_interfaces", raw):
        if not r.obj(label, item, INTERFACE_KEYS, ("id", "part", "kind", "direction")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        part = r.text(f"{label}.part", item.get("part"))
        kind = r.text(f"{label}.kind", item.get("kind"))
        direction = r.vec3(f"{label}.direction", item.get("direction"), unit=True)
        plug_w = r.num(f"{label}.plug_w_mm", item.get("plug_w_mm"), gt=0.0, nullable=True)
        plug_h = r.num(f"{label}.plug_h_mm", item.get("plug_h_mm"), gt=0.0, nullable=True)
        tongue = r.num(f"{label}.tongue_depth_mm", item.get("tongue_depth_mm"), ge=0.0, nullable=True)
        if rid is not None and part is not None and kind is not None and direction is not None:
            out.append(ExternalInterface(id=rid, part=part, kind=kind, direction=direction,
                                         plug_w_mm=plug_w, plug_h_mm=plug_h, tongue_depth_mm=tongue))
    r.unique_ids("external_interfaces", ids)
    return tuple(out)


def _parse_joint_ranges(
    r: _Reader, label: str, item: Mapping[str, object], kind: Optional[str]
) -> Tuple[Optional[Tuple[float, float]], Optional[Tuple[float, float]]]:
    range_deg = r.interval(f"{label}.range_deg", item.get("range_deg"))
    range_mm = r.interval(f"{label}.range_mm", item.get("range_mm"))
    limits = r.interval(f"{label}.limits", item.get("limits"))
    if limits is None:
        return range_deg, range_mm
    if kind == "revolute":
        if range_deg is not None and range_deg != limits:
            r.err(f"{label}.limits", "conflicts with range_deg")
        return limits, range_mm
    if kind == "linear":
        if range_mm is not None and range_mm != limits:
            r.err(f"{label}.limits", "conflicts with range_mm")
        return range_deg, limits
    r.err(f"{label}.limits", "is only allowed on revolute or linear joints (use range_deg / range_mm)")
    return range_deg, range_mm


def _parse_joints(r: _Reader, raw: object) -> Tuple[Joint, ...]:
    out: List[Joint] = []
    ids: List[Optional[str]] = []
    for label, item in r.entries("joints", raw):
        if not r.obj(label, item, JOINT_KEYS, ("id", "parent", "child", "kind")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        parent = r.text(f"{label}.parent", item.get("parent"))
        child = r.text(f"{label}.child", item.get("child"))
        if parent is not None and parent == child:
            r.err(label, "parent and child must differ")
        kind = r.choice(f"{label}.kind", item.get("kind"), JOINT_KINDS)
        range_deg, range_mm = _parse_joint_ranges(r, label, item, kind)
        moving = r.names(f"{label}.moving_parts", item["moving_parts"]) if "moving_parts" in item else (
            (child,) if child is not None else ()
        )
        pairs: List[Tuple[str, str]] = []
        for plabel, pair_raw in _list_items(r, f"{label}.excluded_contact_pairs", item.get("excluded_contact_pairs", [])):
            pair = r.pair(plabel, pair_raw)
            if pair is not None:
                pairs.append(pair)
        joint_parts = (
            r.choice(f"{label}.drive_lock", item.get("drive_lock"), DRIVE_LOCKS, nullable=True),
            r.choice(f"{label}.bearing_role", item.get("bearing_role"), BEARING_ROLES, nullable=True),
            r.choice(f"{label}.bearing_support", item.get("bearing_support"), BEARING_SUPPORTS, nullable=True),
        )
        joint = dict(
            origin_mm=r.vec3(f"{label}.origin_mm", item.get("origin_mm"), nullable=True),
            axis=r.axis(f"{label}.axis", item.get("axis")),
            set_screw_origin_mm=r.vec3(f"{label}.set_screw_origin_mm", item.get("set_screw_origin_mm"), nullable=True),
            set_screw_axis=r.vec3(f"{label}.set_screw_axis", item.get("set_screw_axis"), unit=True, nullable=True),
            flat_origin_mm=r.vec3(f"{label}.flat_origin_mm", item.get("flat_origin_mm"), nullable=True),
            flat_normal=r.vec3(f"{label}.flat_normal", item.get("flat_normal"), unit=True, nullable=True),
            shaft_id=r.text(f"{label}.shaft_id", item.get("shaft_id"), nullable=True),
            is_motorized=r.flag(f"{label}.is_motorized", item.get("is_motorized", False)),
        )
        if rid is None or parent is None or child is None or kind is None or parent == child:
            continue
        out.append(Joint(
            id=rid, parent=parent, child=child, kind=kind, range_deg=range_deg, range_mm=range_mm,
            moving_parts=moving, excluded_contact_pairs=tuple(pairs), drive_lock=joint_parts[0],
            bearing_role=joint_parts[1], bearing_support=joint_parts[2], **joint,
        ))
    r.unique_ids("joints", ids)
    return tuple(out)


def _list_items(r: _Reader, label: str, raw: object) -> List[Tuple[str, object]]:
    if not isinstance(raw, list):
        r.err(label, "must be a list")
        return []
    return [(f"{label}[{i}]", v) for i, v in enumerate(raw)]


def _parse_keepouts(r: _Reader, raw: object, interfaces: Sequence[ExternalInterface]) -> Tuple[Keepout, ...]:
    out: List[Keepout] = []
    ids: List[Optional[str]] = []
    iface_dirs = {i.id: i.direction for i in interfaces}
    for label, item in r.entries("keepouts", raw):
        shape = item.get("shape")
        allowed = KEEPOUT_COMMON_KEYS | KEEPOUT_SHAPE_KEYS.get(shape if type(shape) is str else "", frozenset())
        if not r.obj(label, item, allowed, ("id", "kind", "shape", "origin_mm")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        kind = r.choice(f"{label}.kind", item.get("kind"), KEEPOUT_KINDS)
        shape_ok = r.choice(f"{label}.shape", shape, KEEPOUT_SHAPES)
        origin = r.vec3(f"{label}.origin_mm", item.get("origin_mm"))
        parent_part = r.text(f"{label}.parent_part", item.get("parent_part"), nullable=True)
        exclude = r.names(f"{label}.exclude_parts", item.get("exclude_parts", []))
        interface_id = r.text(f"{label}.interface_id", item.get("interface_id"), nullable=True)
        if "max_wall_recess_mm" in item and kind != "io_plug":
            r.err(f"{label}.max_wall_recess_mm", "is only allowed on io_plug keepouts")
        fields: Dict[str, Any] = dict(
            size_mm=None, direction=None, up_axis=None, diameter_mm=None, length_mm=None, axis=None,
            tongue_size_mm=None, overmold_size_mm=None, max_wall_recess_mm=None,
        )
        if shape_ok == "cylinder":
            if kind == "io_plug":
                r.err(f"{label}.shape", "io_plug keepouts must use 'box' or 'stepped_prism'")
            fields.update(
                diameter_mm=r.num(f"{label}.diameter_mm", item.get("diameter_mm"), gt=0.0),
                length_mm=r.num(f"{label}.length_mm", item.get("length_mm"), gt=0.0),
                axis=r.vec3(f"{label}.axis", item.get("axis"), unit=True),
            )
        elif shape_ok in ("box", "stepped_prism"):
            direction = r.vec3(f"{label}.direction", item.get("direction"), unit=True, nullable=True)
            up_axis = r.vec3(f"{label}.up_axis", item.get("up_axis"), unit=True, nullable=True)
            if kind == "io_plug" and direction is None and item.get("direction") is None:
                if interface_id is not None and interface_id in iface_dirs:
                    direction = iface_dirs[interface_id]
                else:
                    r.err(f"{label}.direction", "is required for io_plug (or give interface_id of an external_interfaces entry)")
            box_default = shape_ok == "box" and kind != "io_plug" and item.get("direction") is None
            axis = DEFAULT_KEEPOUT_DIRECTION if box_default else direction
            if axis is not None and up_axis is not None and abs(_dot(axis, up_axis)) > PARALLEL_DOT_LIMIT:
                against = "the default direction +z of a box without direction" if box_default else "direction"
                r.err(f"{label}.up_axis", f"is (nearly) parallel to {against} (|dot| > {PARALLEL_DOT_LIMIT})")
            recess = r.num(f"{label}.max_wall_recess_mm", item.get("max_wall_recess_mm", DEFAULT_MAX_WALL_RECESS_MM), ge=0.0)
            fields.update(direction=direction, up_axis=up_axis)
            if shape_ok == "box":
                size = r.vec3(f"{label}.size_mm", item.get("size_mm"), positive=True)
                if kind == "io_plug" and size is not None:
                    shape_ok = "stepped_prism"
                    fields.update(
                        tongue_size_mm=(size[0], size[1], min(IO_PLUG_TONGUE_MAX_LEN_MM, size[2])),
                        overmold_size_mm=size, max_wall_recess_mm=recess,
                    )
                else:
                    fields.update(size_mm=size)
            else:
                if kind != "io_plug":
                    r.err(f"{label}.shape", "'stepped_prism' is only allowed on io_plug keepouts")
                tongue = r.vec3(f"{label}.tongue_size_mm", item.get("tongue_size_mm"), positive=True)
                overmold = r.vec3(f"{label}.overmold_size_mm", item.get("overmold_size_mm"), positive=True)
                if tongue is not None and overmold is not None and (tongue[0] > overmold[0] or tongue[1] > overmold[1]):
                    r.err(label, "tongue_size_mm[0:2] must be <= overmold_size_mm[0:2]")
                fields.update(tongue_size_mm=tongue, overmold_size_mm=overmold, max_wall_recess_mm=recess)
        if rid is None or kind is None or shape_ok is None or origin is None:
            continue
        out.append(Keepout(id=rid, kind=kind, shape=shape_ok, origin_mm=origin, parent_part=parent_part,
                           exclude_parts=exclude, interface_id=interface_id, **fields))
    r.unique_ids("keepouts", ids)
    return tuple(out)


def _parse_fasteners(r: _Reader, raw: object, parts: Mapping[str, PartConfig]) -> Tuple[Fastener, ...]:
    out: List[Fastener] = []
    ids: List[Optional[str]] = []
    for label, item in r.entries("fasteners", raw):
        if not r.obj(label, item, FASTENER_KEYS, ("id", "target_part", "nominal_d_mm", "target_kind", "engagement_mm")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        target = r.text(f"{label}.target_part", item.get("target_part"))
        nominal = r.num(f"{label}.nominal_d_mm", item.get("nominal_d_mm"), gt=0.0)
        target_kind = r.choice(f"{label}.target_kind", item.get("target_kind"), FASTENER_TARGET_KINDS)
        engagement = r.num(f"{label}.engagement_mm", item.get("engagement_mm"), gt=0.0)
        material = r.choice(f"{label}.target_material_category", item.get("target_material_category"),
                            MATERIAL_CATEGORIES, nullable=True)
        if material is None and target is not None and target in parts:
            material = parts[target].material_category
        optional = {
            key: r.num(f"{label}.{key}", item.get(key), gt=0.0, nullable=True)
            for key in ("hole_depth_mm", "insert_length_mm", "edge_distance_mm", "hole_diameter_mm")
        }
        rest = dict(
            fastener_part=r.text(f"{label}.fastener_part", item.get("fastener_part"), nullable=True),
            through_parts=r.names(f"{label}.through_parts", item.get("through_parts", [])),
            head_z_min_mm=r.num(f"{label}.head_z_min_mm", item.get("head_z_min_mm"), nullable=True),
            origin_mm=r.vec3(f"{label}.origin_mm", item.get("origin_mm"), nullable=True),
            axis=r.vec3(f"{label}.axis", item.get("axis"), unit=True, nullable=True),
        )
        if rid is None or target is None or nominal is None or target_kind is None or engagement is None:
            continue
        out.append(Fastener(id=rid, target_part=target, nominal_d_mm=nominal, target_kind=target_kind,
                            engagement_mm=engagement, target_material_category=material, **optional, **rest))
    r.unique_ids("fasteners", ids)
    return tuple(out)


def _parse_sequence(r: _Reader, raw: object) -> Tuple[AssemblyStep, ...]:
    out: List[AssemblyStep] = []
    for label, item in r.entries("assembly_sequence", raw):
        if not r.obj(label, item, STEP_KEYS, ("step", "part", "insert_dir")):
            continue
        step = item.get("step")
        if not (type(step) is int and step >= 1):
            r.err(f"{label}.step", "must be an integer >= 1")
            step = None
        part = r.text(f"{label}.part", item.get("part"))
        insert_raw = item.get("insert_dir")
        insert_dir: Optional[Vec3]
        if step == 1 and isinstance(insert_raw, list) and len(insert_raw) == 3 and all(
            is_finite_real(c) and c == 0 for c in insert_raw
        ):
            insert_dir = (0.0, 0.0, 0.0)
        else:
            insert_dir = r.vec3(f"{label}.insert_dir", insert_raw, unit=True)
        twist = r.num(f"{label}.twist_deg", item.get("twist_deg", 0.0))
        twist_axis = r.vec3(f"{label}.twist_axis", item.get("twist_axis"), unit=True, nullable=True)
        twist_origin = r.vec3(f"{label}.twist_origin_mm", item.get("twist_origin_mm"), nullable=True)
        fastener_ids = r.names(f"{label}.fastener_ids", item.get("fastener_ids", []))
        service = r.flag(f"{label}.service_cover", item.get("service_cover", False))
        if step is None or part is None or insert_dir is None:
            continue
        out.append(AssemblyStep(step=step, part=part, insert_dir=insert_dir, twist_deg=twist or 0.0,
                                twist_axis=twist_axis, twist_origin_mm=twist_origin,
                                fastener_ids=fastener_ids, service_cover=service))
    return tuple(out)


def _parse_kcs(r: _Reader, raw: object) -> Tuple[KeyCharacteristic, ...]:
    out: List[KeyCharacteristic] = []
    ids: List[Optional[str]] = []
    for label, item in r.entries("kcs", raw):
        if not r.obj(label, item, KC_KEYS, ("id", "parts")):
            ids.append(None)
            continue
        rid = r.text(f"{label}.id", item.get("id"))
        ids.append(rid)
        pair = r.pair(f"{label}.parts", item.get("parts"))
        kind = r.choice(f"{label}.kind", item.get("kind", "clearance_range"), KC_KINDS)
        min_mm = r.num(f"{label}.min_mm", item.get("min_mm"), nullable=True)
        max_mm = r.num(f"{label}.max_mm", item.get("max_mm"), nullable=True)
        if min_mm is not None and max_mm is not None and min_mm > max_mm:
            r.err(label, "min_mm must be <= max_mm")
        rest = dict(
            target_mm=r.interval(f"{label}.target_mm", item.get("target_mm")),
            view_axis=r.axis(f"{label}.view_axis", item.get("view_axis")),
            measure_axis=r.axis(f"{label}.measure_axis", item.get("measure_axis")),
            section_plane=r.choice(f"{label}.section_plane", item.get("section_plane"), SECTION_PLANES, nullable=True),
            section_coord_mm=r.num(f"{label}.section_coord_mm", item.get("section_coord_mm"), nullable=True),
            basis=r.text(f"{label}.basis", item.get("basis"), nullable=True),
        )
        if rid is None or pair is None or kind is None:
            continue
        out.append(KeyCharacteristic(id=rid, kind=kind, parts=pair, min_mm=min_mm, max_mm=max_mm, **rest))
    r.unique_ids("kcs", ids)
    return tuple(out)


def _parse_manifest(doc: object) -> Tuple[List[str], Optional[AuditContext]]:
    if not isinstance(doc, dict):
        return ["document: must be a JSON object"], None
    structure = _structure_errors(doc)
    if structure:
        return structure, None
    r = _Reader()
    unknown = sorted(str(k) for k in doc if k not in TOP_KEYS)
    if unknown:
        r.err("document", f"unknown keys {unknown}")
    if "schema_version" not in doc:
        r.err("document", "missing keys ['schema_version']")
    elif not (type(doc["schema_version"]) is int and doc["schema_version"] == SCHEMA_VERSION):
        r.err("schema_version", f"must be the integer {SCHEMA_VERSION}")
    version = _parse_version(r, doc)
    tier = _parse_tier(r, doc)
    unit = r.choice("unit", doc.get("unit", "mm"), frozenset(UNIT_SCALE_TO_MM)) or "mm"
    default_process = r.choice("default_process", doc.get("default_process"), VALID_PROCESSES, nullable=True)
    parts = _parse_parts(r, doc.get("parts", {}), default_process)
    envelope = _parse_envelope(r, doc.get("envelope_mm"), default_process, parts)
    fab, fab_given = _parse_fab_overrides(r, doc.get("fab_overrides", {}))
    resting = r.num("resting_plane_z", doc.get("resting_plane_z"), nullable=True)
    has_feet = r.flag("has_feet", doc.get("has_feet", False))
    service_raw = doc.get("requires_service_cover")
    if service_raw is None:
        requires_service = sum(1 for c in parts.values() if not c.is_reference and not c.is_fastener) >= 2
    else:
        requires_service = r.flag("requires_service_cover", service_raw)
    payload = _parse_payload(r, doc.get("payload"))
    overlap = _parse_overlap_ok(r, doc.get("overlap_ok", []))
    actuators = _parse_actuators(r, doc.get("actuators", []))
    homing = _parse_homing(r, doc.get("homing"))
    interfaces = _parse_interfaces(r, doc.get("external_interfaces", []))
    joints = _parse_joints(r, doc.get("joints", []))
    keepouts = _parse_keepouts(r, doc.get("keepouts", []), interfaces)
    fasteners = _parse_fasteners(r, doc.get("fasteners", []), parts)
    sequence = _parse_sequence(r, doc.get("assembly_sequence", []))
    kcs = _parse_kcs(r, doc.get("kcs", []))
    if r.errors:
        return r.errors, None
    raw_parts = doc.get("parts", {})
    context = AuditContext(
        schema_version=SCHEMA_VERSION,
        version=version,
        tier=tier,
        unit=unit,
        default_process=default_process,
        envelope_mm=envelope,
        fab_overrides=fab,
        resting_plane_z=resting,
        has_feet=has_feet,
        requires_service_cover=requires_service,
        payload=payload,
        parts=MappingProxyType(parts),
        overlap_ok=overlap,
        actuators=actuators,
        homing=homing,
        external_interfaces=interfaces,
        joints=joints,
        keepouts=keepouts,
        fasteners=fasteners,
        assembly_sequence=sequence,
        kcs=kcs,
        source_mode="manifest",
        clr_fit_source="manifest.fab_overrides.clr_fit" if "clr_fit" in fab_given else CLR_FIT_GUIDELINE_SOURCE,
        contact_tol_source=(
            "manifest.fab_overrides.contact_tol_mm" if "contact_tol_mm" in fab_given else CONTACT_TOL_GUIDELINE_SOURCE
        ),
        envelope_source="manifest.envelope_mm" if envelope is not None else None,
        datum_root=None,
        part_aliases=MappingProxyType({}),
        joints_declared="joints" in doc,
        fasteners_declared="fasteners" in doc,
        pcb_declared=any(isinstance(v, dict) and "is_pcb" in v for v in raw_parts.values()),
        assembly_sequence_declared="assembly_sequence" in doc,
    )
    return [], context


def validate_audit_manifest(doc: object) -> List[str]:
    try:
        errors, _ = _parse_manifest(doc)
    except RecursionError:
        return ["document: nesting is too deep to validate"]
    return _printable(errors)


def build_audit_context_from_manifest(manifest_doc: Mapping[str, Any]) -> AuditContext:
    try:
        errors, context = _parse_manifest(manifest_doc)
    except RecursionError:
        raise AuditManifestValidationError(["document: nesting is too deep to validate"]) from None
    if errors or context is None:
        raise AuditManifestValidationError(errors)
    return context


normalize_audit_manifest = build_audit_context_from_manifest


def load_audit_manifest(path: Union[Path, str]) -> Dict[str, Any]:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise AuditManifestValidationError([f"{path}: cannot read: {exc}"]) from None
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise AuditManifestValidationError([f"{path}: invalid JSON: {exc}"]) from None
    errors = validate_audit_manifest(doc)
    if errors:
        raise AuditManifestValidationError(errors)
    return doc


def _native_fab(
    params_doc: Mapping[str, Any], evaluated_params: Optional[Mapping[str, float]]
) -> Tuple[Dict[str, float], bool]:
    fab_section = params_doc.get("fab", {}) if isinstance(params_doc, Mapping) else {}
    if not isinstance(fab_section, Mapping):
        fab_section = {}
    if evaluated_params is not None:
        return {k: float(v) for k, v in evaluated_params.items() if k in fab_section and is_finite_real(v)}, False
    try:
        evaluated = evaluate_params(params_doc)
    except ParamsError:
        # 理由: 循環などで評価できないときの代わりの値なので、寸法として使えない 0 以下の値は捨てて既定値に任せる
        fixed = {
            k: float(item["value"])
            for k, item in fab_section.items()
            if isinstance(item, Mapping) and is_finite_real(item.get("value")) and item["value"] > 0
        }
        return fixed, True
    return {k: evaluated.values[k] for k in fab_section if k in evaluated.values}, False


def _native_envelope(
    fab: Mapping[str, float], processes: Sequence[str]
) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
    needs_z = any(p in PROCESSES_3D for p in processes)
    for name, (kx, ky, kz) in NATIVE_ENVELOPE_KEYS:
        if name == "laser" and "laser" not in processes:
            continue
        if kx not in fab or ky not in fab:
            continue
        env: Dict[str, float] = {"x": fab[kx], "y": fab[ky]}
        if kz is not None and kz in fab:
            env["z"] = fab[kz]
        elif needs_z:
            continue
        keys = [k for k in (kx, ky, kz) if k is not None and k in fab]
        return env, "params.fab." + "/".join(keys)
    return None, None


def _native_payload(material: object) -> Optional[Dict[str, object]]:
    if not isinstance(material, Mapping):
        return None
    name = material.get("payload")
    if type(name) is str and name.strip().lower() in NO_PAYLOAD_NAMES:
        name = None
    out = {
        "name": name,
        "min_cross_section_mm": material.get("min_cross_section_mm"),
        "max_envelope_mm": material.get("max_envelope_mm"),
    }
    if all(v is None for v in out.values()):
        return None
    return out


def _native_interfaces(raw: object) -> Tuple[object, List[str]]:
    if not isinstance(raw, list):
        return raw, []
    out: List[object] = []
    errors: List[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            out.append(item)
            continue
        for alias, canonical in sorted(NATIVE_INTERFACE_ALIASES.items()):
            if alias in item and canonical in item:
                errors.append(f"flows.signal_and_io.external_interfaces[{i}]: give only one of {alias} / {canonical}")
        mapped = {NATIVE_INTERFACE_ALIASES.get(k, k): v for k, v in item.items()}
        mapped.setdefault("kind", NATIVE_UNSPECIFIED_KIND)
        out.append(mapped)
    return out, errors


def _native_service_cover(spec: Mapping[str, Any]) -> Optional[bool]:
    if "parts" in spec:
        return None
    sequence = spec.get("assembly_sequence", [])
    fasteners = spec.get("fasteners", [])
    if not isinstance(sequence, list):
        return None
    fastener_parts = {
        f["fastener_part"] for f in (fasteners if isinstance(fasteners, list) else [])
        if isinstance(f, Mapping) and _is_text(f.get("fastener_part"))
    }
    named = {
        step["part"] for step in sequence
        if isinstance(step, Mapping) and _is_text(step.get("part")) and step["part"] not in fastener_parts
    }
    # 理由: ネイティブ形式には parts が無いので、組立順序に出てくる締結部品以外の部品の数でマニフェストと同じ既定を決める
    return len(named) >= 2


def _native_joints(raw: object) -> Tuple[object, List[str]]:
    if not isinstance(raw, list):
        return raw, []
    out: List[object] = []
    errors: List[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            out.append(item)
            continue
        mapped = {k: v for k, v in item.items() if k not in NATIVE_JOINT_CENTER_KEYS}
        mapped.setdefault("id", f"joint_{i + 1:02d}")
        centers = [k for k in NATIVE_JOINT_CENTER_KEYS if k in item]
        if len(centers) > 1 or (centers and "origin_mm" in item):
            errors.append(f"joints_and_drives[{i}]: give only one of origin_mm / {sorted(NATIVE_JOINT_CENTER_KEYS)}")
        elif centers:
            center = item[centers[0]]
            if isinstance(center, list) and len(center) == 2 and all(is_finite_real(c) for c in center):
                origin = [0.0, 0.0, 0.0]
                a, b = NATIVE_JOINT_CENTER_KEYS[centers[0]]
                origin[a], origin[b] = float(center[0]), float(center[1])
                mapped["origin_mm"] = origin
            else:
                errors.append(f"joints_and_drives[{i}].{centers[0]}: must be a list of 2 finite numbers")
        out.append(mapped)
    return out, errors


def build_audit_context_from_native(
    project_doc: Mapping[str, Any],
    params_doc: Mapping[str, Any],
    spec_doc: Optional[Mapping[str, Any]] = None,
    *,
    evaluated_params: Optional[Mapping[str, float]] = None,
) -> AuditContext:
    errors: List[str] = []
    if not isinstance(project_doc, Mapping):
        raise AuditManifestValidationError(["project: must be a JSON object"])
    if not isinstance(params_doc, Mapping):
        raise AuditManifestValidationError(["params: must be a JSON object"])
    spec: Mapping[str, Any] = spec_doc if isinstance(spec_doc, Mapping) else {}
    if spec_doc is not None and not isinstance(spec_doc, Mapping):
        errors.append("spec: must be a JSON object")
    processes_raw = project_doc.get("processes", [])
    processes: List[str] = []
    if isinstance(processes_raw, list) and all(type(p) is str and p in VALID_PROCESSES for p in processes_raw):
        processes = list(dict.fromkeys(processes_raw))
    else:
        errors.append(f"project.processes: must be a list of {sorted(VALID_PROCESSES)}")
    fab, fallback = _native_fab(params_doc, evaluated_params)
    envelope, envelope_source = _native_envelope(fab, processes)
    flows = spec.get("flows", {})
    flows = flows if isinstance(flows, Mapping) else {}
    signal = flows.get("signal_and_io", {})
    signal = signal if isinstance(signal, Mapping) else {}
    datums = spec.get("datums", {})
    datum_root = datums.get("root") if isinstance(datums, Mapping) else None
    if datum_root is not None and not _is_text(datum_root):
        errors.append("spec.datums.root: must be a non-empty string")
        datum_root = None
    joints, joint_errors = _native_joints(spec.get("joints_and_drives", []))
    errors.extend(f"spec.{e}" for e in joint_errors)
    interfaces, interface_errors = _native_interfaces(signal.get("external_interfaces", []))
    errors.extend(f"spec.{e}" for e in interface_errors)
    tier = spec.get("tier", project_doc.get("tier"))
    manifest: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "version": params_doc.get("version", DEFAULT_VERSION),
        "tier": tier,
        "unit": "mm",
        "default_process": processes[0] if len(processes) == 1 else None,
        "envelope_mm": envelope,
        "fab_overrides": {"clr_fit": fab["clr_fit"]} if "clr_fit" in fab else {},
        "requires_service_cover": _native_service_cover(spec),
        "payload": _native_payload(flows.get("material")),
        "parts": spec.get("parts", {}),
        "overlap_ok": spec.get("overlap_ok", []),
        "actuators": spec.get("actuators", []),
        "homing": signal.get("homing"),
        "external_interfaces": interfaces,
        "joints": joints,
        "keepouts": spec.get("keepouts", []),
        "fasteners": spec.get("fasteners", []),
        "assembly_sequence": spec.get("assembly_sequence", []),
        "kcs": spec.get("kcs", []),
    }
    try:
        parse_errors, context = _parse_manifest(manifest)
    except RecursionError:
        parse_errors, context = ["document: nesting is too deep to validate"], None
    errors.extend(f"native: {e}" for e in parse_errors)
    if errors or context is None:
        raise AuditManifestValidationError(errors)
    clr_item = params_doc.get("fab", {}).get("clr_fit") if isinstance(params_doc.get("fab"), Mapping) else None
    status = clr_item.get("status") if isinstance(clr_item, Mapping) else None
    raw_parts = spec.get("parts", {})
    return dataclasses.replace(
        context,
        source_mode="native",
        clr_fit_source=f"params.fab.clr_fit ({status})" if "clr_fit" in fab else CLR_FIT_GUIDELINE_SOURCE,
        contact_tol_source=CONTACT_TOL_GUIDELINE_SOURCE,
        envelope_source=envelope_source,
        datum_root=datum_root,
        joints_declared="joints_and_drives" in spec,
        fasteners_declared="fasteners" in spec,
        pcb_declared=isinstance(raw_parts, Mapping) and any(
            isinstance(v, Mapping) and "is_pcb" in v for v in raw_parts.values()
        ),
        assembly_sequence_declared="assembly_sequence" in spec,
        fab_fallback=fallback,
    )
