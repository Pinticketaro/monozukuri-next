from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .audit_manifest import PART_KEY_RE
from .catalog import get_fastener_spec
from .checks_report import assemble_checks_report
from .library_store import AXIS_NORM_MAX, AXIS_NORM_MIN, MATERIAL_CATEGORIES
from .params_dag import (
    SCHEMA_VERSION,
    STACK_COMPARE_EPS,
    UNCERTAIN_STATUSES,
    VALID_PROCESSES,
    VERIFIED_WITH_DIGITS,
    VERSION_RE,
    CheckFinding,
    ParamsError,
    _interval,
    _validate_item,
    check_k7,
    evaluate_params,
    validate_params_doc,
)
from .safe_expr import IDENTIFIER_RE, ExprError, compile_expr, evaluate_expr, is_finite_real, is_reserved_identifier

__all__ = [
    "BUNDLE_EXECUTION_ORDER",
    "DOF_LIAISON_ROWS",
    "FREE_SYNTH_TOOLS",
    "FastenerSize",
    "JIS_METRIC_FASTENER_TABLE",
    "PRO_STATUS_VALUES",
    "PRO_SYNTH_TOOLS",
    "SHOP_LIMIT_KEYS",
    "SYNTH_TOOL_ORDER",
    "SynthContext",
    "SynthError",
    "SynthSolverSpec",
    "SynthTierError",
    "SynthToolResult",
    "SynthValidationError",
    "TAPPED_MIN_RATIO",
    "apply_params_patch",
    "build_synthesis_envelope",
    "get_synth_solver",
    "list_synth_solvers",
    "register_core_synth_solvers",
    "register_synth_solver",
    "run_synthesis_bundle",
    "shop_limit_keys",
    "size_fastener_and_beam",
    "solve_tolerance_and_dof",
]

Vec3 = Tuple[float, float, float]

SYNTH_TIERS: Tuple[str, ...] = ("free", "pro")
TIER_CHOICES: Tuple[str, ...] = ("auto", "free", "pro")
FREE_SYNTH_TOOLS: Mapping[str, str] = MappingProxyType(
    {"tolerance": "SYNTH_TOLERANCE", "fastener_beam": "SYNTH_FASTENER_BEAM"}
)
PRO_SYNTH_TOOLS: Mapping[str, str] = MappingProxyType(
    {"drive": "SYNTH_DRIVE", "mechanism": "SYNTH_MECHANISM", "shop_limits": "SYNTH_SHOP_LIMITS"}
)
SYNTH_TOOL_ORDER: Tuple[str, ...] = tuple(FREE_SYNTH_TOOLS) + tuple(PRO_SYNTH_TOOLS)
BUNDLE_EXECUTION_ORDER: Tuple[str, ...] = ("shop_limits", "tolerance", "fastener_beam", "mechanism", "drive")
PRO_STATUS_VALUES: Tuple[str, ...] = ("evaluated", "unverified_tier_free", "not_requested")
_CNC_SHOP_KEYS = ("cnc_min_corner_r", "cnc_min_wall_t", "cnc_max_hole_ld", "cnc_linear_tol")
_RESIN_SHOP_KEYS = ("clr_fit", "clr_sliding", "min_wall_t", "drain_hole_min_d")
# 理由: 仕様書 §2-6 (3)・Y9 の、加工方法ごとに shop_limits が fab に出す正規キー。resolve_shop_limits（mnx_pro）はこの表を読み、bundle は shop_limits を評価しなかったときに後段で欠けた名前を shop_limits に帰せるかをこの表で決める。mnx_core から mnx_pro は読めないので、ここを単一の正にする
SHOP_LIMIT_KEYS: Mapping[str, Tuple[str, ...]] = MappingProxyType({
    "sheet_metal": ("sheet_t", "bend_r_min", "k_factor", "bend_hole_dist_min", "flange_len_min", "bend_relief_w_min",
                    "bend_relief_d_min", "u_channel_h_to_w_max"),
    "cnc_mill": _CNC_SHOP_KEYS,
    "cnc_turn": _CNC_SHOP_KEYS,
    "laser": ("sheet_t", "kerf_w", "slot_fit", "min_edge_ratio"),
    "cnc_2d": ("sheet_t", "kerf_w", "slot_fit", "min_edge_ratio", "router_tool_r"),
    "fdm": ("clr_fit", "clr_sliding", "min_wall_t", "hole_xy_comp", "insert_hole_m3"),
    "sla": _RESIN_SHOP_KEYS,
    "sls": _RESIN_SHOP_KEYS,
})


def shop_limit_keys(process: object, param_prefix: object = "") -> Optional[FrozenSet[str]]:
    if not isinstance(process, str) or process not in SHOP_LIMIT_KEYS or not isinstance(param_prefix, str):
        return None
    return frozenset(f"{param_prefix}{key}" for key in SHOP_LIMIT_KEYS[process])


_TOOL_CHECK_IDS: Mapping[str, str] = MappingProxyType({**FREE_SYNTH_TOOLS, **PRO_SYNTH_TOOLS})
_TOOL_TIERS: Mapping[str, str] = MappingProxyType(
    {**{t: "free" for t in FREE_SYNTH_TOOLS}, **{t: "pro" for t in PRO_SYNTH_TOOLS}}
)

SPEC_Y1_SOURCE = "specs/v0.2.0_engineering_synthesis_tools.md#Y1"
SYNTH_DOC = "monozukuri-next-design/references/mech-v-model.md#3"
FASTENER_DOC = "monozukuri-next-design/references/dfm-rules.md#6"
K3_DOC = "monozukuri-next-audit/references/checks-k0-k12.md#K3"
BEAM_CARD_SOURCE = "theory:beam_cantilever_rect"
DEFAULT_VERSION = "v01"
_EMPTY_PARAMS_ERROR = "params: needs at least 1 item"

# 理由: 境界ちょうどの入力が float の丸めで手前の区分に落ちないための幅。params_dag の公差連鎖の比較（STACK_COMPARE_EPS）と K3（BOUNDARY_EPS）に合わせる
BOUNDARY_EPS = STACK_COMPARE_EPS


class SynthError(ValueError):
    pass


class SynthValidationError(SynthError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: Tuple[str, ...] = tuple(errors) if errors else ("invalid synthesis input",)
        super().__init__("; ".join(self.errors))


class SynthTierError(SynthError):
    pass


@dataclass(frozen=True)
class SynthContext:
    params_doc: Mapping[str, object]
    tier: str
    skeleton: bool = False
    mnx_home: Optional[Path] = None
    upstream_gaps: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SynthToolResult:
    tool_id: str
    result: Mapping[str, object]
    findings: Tuple[CheckFinding, ...]
    params_patch: Mapping[str, object]


SynthSolverFn = Callable[[Mapping[str, object], SynthContext], SynthToolResult]


@dataclass(frozen=True)
class SynthSolverSpec:
    tool_id: str
    check_id: str
    tier: str
    fn: SynthSolverFn


_SYNTH_REGISTRY: Dict[str, SynthSolverSpec] = {}


def register_synth_solver(tool_id: str, check_id: str, tier: str, fn: SynthSolverFn) -> SynthSolverSpec:
    if type(tool_id) is not str or tool_id not in _TOOL_CHECK_IDS:
        raise ValueError(f"tool_id must be one of {list(SYNTH_TOOL_ORDER)}, got {tool_id!r}")
    if check_id != _TOOL_CHECK_IDS[tool_id]:
        raise ValueError(f"{tool_id!r} reports as {_TOOL_CHECK_IDS[tool_id]!r}, not {check_id!r}")
    if tier != _TOOL_TIERS[tool_id]:
        raise ValueError(f"{tool_id!r} belongs to the {_TOOL_TIERS[tool_id]!r} tier, not {tier!r}")
    if not callable(fn):
        raise ValueError(f"solver for {tool_id!r} must be callable")
    spec = SynthSolverSpec(tool_id=tool_id, check_id=check_id, tier=tier, fn=fn)
    current = _SYNTH_REGISTRY.get(tool_id)
    if current is None:
        _SYNTH_REGISTRY[tool_id] = spec
        return spec
    if current != spec:
        raise ValueError(f"{tool_id!r} is already registered with a different definition")
    return current


def get_synth_solver(tool_id: str) -> Optional[SynthSolverSpec]:
    return _SYNTH_REGISTRY.get(tool_id)


def list_synth_solvers(tier: Optional[str] = None) -> Tuple[SynthSolverSpec, ...]:
    if tier is not None and tier not in SYNTH_TIERS:
        raise ValueError(f"tier must be one of {list(SYNTH_TIERS)} or None, got {tier!r}")
    specs = [s for s in _SYNTH_REGISTRY.values() if tier is None or s.tier == tier]
    return tuple(sorted(specs, key=lambda s: SYNTH_TOOL_ORDER.index(s.tool_id)))


_REQUIRED = object()


def _as_obj(value: object, label: str, errors: List[str]) -> Optional[Dict[str, object]]:
    if isinstance(value, Mapping):
        return dict(value)
    errors.append(f"{label}: must be an object")
    return None


def _as_list(value: object, label: str, errors: List[str], *, min_len: int = 0) -> Optional[List[object]]:
    if not isinstance(value, (list, tuple)):
        errors.append(f"{label}: must be a list")
        return None
    if len(value) < min_len:
        errors.append(f"{label}: needs at least {min_len} item(s)")
        return None
    return list(value)


def _unknown_keys(obj: Mapping[str, object], allowed: Sequence[str], label: str, errors: List[str]) -> None:
    extra = sorted((k for k in obj if k not in allowed), key=str)
    if extra:
        errors.append(f"{label}: unknown keys {extra}")


def _num(
    obj: Mapping[str, object],
    key: str,
    label: str,
    errors: List[str],
    default: object = _REQUIRED,
    *,
    gt: Optional[float] = None,
    ge: Optional[float] = None,
    lt: Optional[float] = None,
    le: Optional[float] = None,
) -> Optional[float]:
    if key not in obj:
        if default is _REQUIRED:
            errors.append(f"{label}.{key}: is required")
            return None
        return default
    raw = obj[key]
    if not is_finite_real(raw):
        errors.append(f"{label}.{key}: must be a finite number (booleans are not numbers)")
        return None
    value = float(raw)
    for bound, ok, text in (
        (gt, lambda b: value > b, ">"),
        (ge, lambda b: value >= b, ">="),
        (lt, lambda b: value < b, "<"),
        (le, lambda b: value <= b, "<="),
    ):
        if bound is not None and not ok(bound):
            errors.append(f"{label}.{key}: must be {text} {bound:g}, got {value:g}")
            return None
    return value


def _flag(obj: Mapping[str, object], key: str, label: str, errors: List[str], default: bool) -> bool:
    if key not in obj:
        return default
    if type(obj[key]) is not bool:
        errors.append(f"{label}.{key}: must be true or false")
        return default
    return bool(obj[key])


def _choice(
    obj: Mapping[str, object], key: str, label: str, errors: List[str], choices: Sequence[object],
    default: object = _REQUIRED,
) -> Optional[object]:
    if key not in obj:
        if default is _REQUIRED:
            errors.append(f"{label}.{key}: is required (one of {list(choices)})")
            return None
        return default
    value = obj[key]
    if type(value) not in (str, int) or value not in choices:
        errors.append(f"{label}.{key}: must be one of {list(choices)}, got {value!r}")
        return None
    return value


def _text(obj: Mapping[str, object], key: str, label: str, errors: List[str], *, required: bool) -> Optional[str]:
    if key not in obj:
        if required:
            errors.append(f"{label}.{key}: is required")
        return None
    value = obj[key]
    if type(value) is not str or value.strip() == "":
        errors.append(f"{label}.{key}: must be a non-empty string")
        return None
    return value


def _param_name_ok(name: object, label: str, errors: List[str]) -> bool:
    if type(name) is not str or not IDENTIFIER_RE.match(name):
        errors.append(f"{label}: {name!r} must match {IDENTIFIER_RE.pattern}")
        return False
    if is_reserved_identifier(name):
        errors.append(f"{label}: {name!r} is reserved (Python keyword, 'pi', or a function name)")
        return False
    return True


def _sign(obj: Mapping[str, object], key: str, label: str, errors: List[str]) -> Optional[int]:
    value = obj.get(key)
    if type(value) is int and value in (1, -1):
        return int(value)
    errors.append(f"{label}.{key}: must be 1 or -1")
    return None


def _raise_if(errors: List[str]) -> None:
    if errors:
        raise SynthValidationError(errors)


def _r(value: Optional[float], digits: int = 9) -> Optional[float]:
    if value is None:
        return None
    if not math.isfinite(value):
        raise SynthValidationError(["non-finite synthesis result; check the input magnitudes"])
    return round(value, digits) + 0.0


def _fmt(value: float) -> str:
    return repr(float(value) + 0.0)


def _finding(
    check_id: str, sub: str, severity: str, measured: Mapping[str, object], limit: str, action: str,
    *, source: str = SYNTH_DOC, parts: Sequence[str] = (),
) -> CheckFinding:
    return CheckFinding(
        id=f"{check_id}-{sub}",
        severity=severity,
        parts=tuple(parts),
        measured=dict(measured),
        rule={"source": source, "limit": limit},
        suggested_action=action,
    )


def _empty_patch() -> Dict[str, object]:
    return {"fab": {}, "params": {}, "tolerance_stacks": []}


def _doc_values(doc: Mapping[str, object]) -> Tuple[Dict[str, float], Dict[str, Tuple[str, ...]]]:
    fab = doc["fab"]
    params = doc["params"]
    assert isinstance(fab, dict) and isinstance(params, dict)
    if not params:
        values = {k: float(item["value"]) for k, item in fab.items()}
        uncertain = {k: ((k,) if item.get("status") in UNCERTAIN_STATUSES else ()) for k, item in fab.items()}
        return values, uncertain
    try:
        evaluated = evaluate_params(doc)
    except ParamsError as exc:
        raise SynthValidationError([f"params: {exc}"]) from None
    return dict(evaluated.values), dict(evaluated.uncertain_ancestors)


def _doc_items(doc: Mapping[str, object]) -> Dict[str, Mapping[str, object]]:
    items: Dict[str, Mapping[str, object]] = {}
    for section in ("fab", "params"):
        section_items = doc[section]
        assert isinstance(section_items, dict)
        items.update(section_items)
    return items


def _check_patch_shape(patch: object) -> Dict[str, object]:
    errors: List[str] = []
    obj = _as_obj(patch, "params_patch", errors)
    _raise_if(errors)
    assert obj is not None
    _unknown_keys(obj, ("fab", "params", "tolerance_stacks"), "params_patch", errors)
    shaped: Dict[str, object] = _empty_patch()
    for section in ("fab", "params"):
        if section in obj:
            sec = _as_obj(obj[section], f"params_patch.{section}", errors)
            if sec is not None:
                shaped[section] = sec
    if "tolerance_stacks" in obj:
        stacks = _as_list(obj["tolerance_stacks"], "params_patch.tolerance_stacks", errors)
        if stacks is not None:
            ids: Set[str] = set()
            for i, stack in enumerate(stacks):
                if not isinstance(stack, Mapping) or type(stack.get("id")) is not str:
                    errors.append(f"params_patch.tolerance_stacks[{i}]: must be an object with a string 'id'")
                elif stack["id"] in ids:
                    errors.append(f"params_patch.tolerance_stacks[{i}]: duplicate stack id {stack['id']!r}")
                else:
                    ids.add(stack["id"])
            shaped["tolerance_stacks"] = stacks
    _raise_if(errors)
    return shaped


def _merge_patch(base: Mapping[str, object], patch: Mapping[str, object]) -> Dict[str, object]:
    doc = copy.deepcopy(dict(base))
    fab = doc["fab"]
    params = doc["params"]
    assert isinstance(fab, dict) and isinstance(params, dict)
    patch_fab = patch["fab"]
    patch_params = patch["params"]
    assert isinstance(patch_fab, dict) and isinstance(patch_params, dict)
    errors: List[str] = []
    for key in sorted(patch_params):
        if key in fab:
            errors.append(f"params_patch.params.{key}: already defined in fab (a key may live in only one section)")
    for key in sorted(patch_fab):
        if key in params:
            errors.append(f"params_patch.fab.{key}: already defined in params (a key may live in only one section)")
    for key in sorted(set(patch_fab) & set(patch_params)):
        errors.append(f"params_patch: {key!r} is written to both fab and params")
    _raise_if(errors)
    for key, item in patch_fab.items():
        fab[key] = copy.deepcopy(item)
    for key, item in patch_params.items():
        params[key] = copy.deepcopy(item)
    patch_stacks = patch["tolerance_stacks"]
    assert isinstance(patch_stacks, list)
    if patch_stacks or "tolerance_stacks" in doc:
        stacks = doc.setdefault("tolerance_stacks", [])
        if not isinstance(stacks, list):
            raise SynthValidationError(["tolerance_stacks: must be a list"])
        index = {s.get("id"): i for i, s in enumerate(stacks) if isinstance(s, dict)}
        for stack in patch_stacks:
            entry = copy.deepcopy(dict(stack))
            if entry["id"] in index:
                stacks[index[entry["id"]]] = entry
            else:
                index[entry["id"]] = len(stacks)
                stacks.append(entry)
    return doc


def _verify_merged(
    doc: Mapping[str, object], patch: Mapping[str, object], *, parent_doc: object, allow_empty_params: bool,
    k7_scope: Optional[FrozenSet[str]] = None,
) -> None:
    errors = validate_params_doc(doc)
    if allow_empty_params:
        errors = [e for e in errors if e != _EMPTY_PARAMS_ERROR]
    if errors:
        raise SynthValidationError([f"merged params: {e}" for e in errors])
    if not doc["params"]:
        return
    try:
        evaluated = evaluate_params(doc)
        k7 = check_k7(doc, parent_doc)
    except ParamsError as exc:
        raise SynthValidationError([f"merged params: {exc}"]) from None
    patch_stacks = patch["tolerance_stacks"]
    assert isinstance(patch_stacks, list)
    patch_ids = {s["id"] for s in patch_stacks}
    failed = [s.id for s in evaluated.tolerance_stacks if s.id in patch_ids and not s.passed]
    if failed:
        raise SynthValidationError([f"merged params: tolerance stacks {failed} do not pass after merging"])
    # 理由: bundle の途中では、後段のツールがまだ作り直していない下流の固定値の K7-stale を数えない（仕様書 §2-1 (5)。K7 の全件は apply_params_patch で見る）。途中で見るのは、そのパッチ自身が出した項目だけ
    blockers = [
        f for f in k7 if f.severity == "blocker" and (k7_scope is None or any(p in k7_scope for p in f.parts))
    ]
    if blockers:
        raise SynthValidationError(
            [f"merged params: {f.id} blocker on {list(f.parts) or ['project']}: {f.suggested_action}" for f in blockers]
        )


def apply_params_patch(
    base_doc: Mapping[str, object], patch: Mapping[str, object], *, parent_doc: object = None,
) -> Dict[str, object]:
    errors = validate_params_doc(base_doc)
    if errors:
        raise SynthValidationError([f"base params: {e}" for e in errors])
    shaped = _check_patch_shape(patch)
    merged = _merge_patch(base_doc, shaped)
    _verify_merged(merged, shaped, parent_doc=parent_doc, allow_empty_params=False)
    return merged


# 理由: 仕様書 §2-2 (1) の 9 種の結合。拘束レンチの行を（力 F か偶力 M か、向き）で表す。ex〜ez は座標軸、u は軸、n1・n2 は軸に直交する基底、nperp はピン軸と長穴の向きの両方に直交する向き
DOF_LIAISON_ROWS: Mapping[str, Tuple[Tuple[str, str], ...]] = MappingProxyType(
    {
        "rigid": (("F", "ex"), ("F", "ey"), ("F", "ez"), ("M", "ex"), ("M", "ey"), ("M", "ez")),
        "driven_rigid": (("F", "ex"), ("F", "ey"), ("F", "ez"), ("M", "ex"), ("M", "ey"), ("M", "ez")),
        "revolute": (("F", "u"), ("F", "n1"), ("F", "n2"), ("M", "n1"), ("M", "n2")),
        "linear": (("F", "n1"), ("F", "n2"), ("M", "u"), ("M", "n1"), ("M", "n2")),
        "cylindrical": (("F", "n1"), ("F", "n2"), ("M", "n1"), ("M", "n2")),
        "bearing_locating": (("F", "u"), ("F", "n1"), ("F", "n2")),
        "bearing_non_locating": (("F", "n1"), ("F", "n2")),
        "planar_contact": (("F", "u"), ("M", "n1"), ("M", "n2")),
        "pin_in_hole": (("F", "n1"), ("F", "n2")),
        "pin_in_slot": (("F", "nperp"),),
    }
)
_AXISLESS_KINDS = frozenset({"rigid", "driven_rigid"})
_AXIS_NAMES: Mapping[str, Vec3] = MappingProxyType(
    {
        "+x": (1.0, 0.0, 0.0), "x": (1.0, 0.0, 0.0), "-x": (-1.0, 0.0, 0.0),
        "+y": (0.0, 1.0, 0.0), "y": (0.0, 1.0, 0.0), "-y": (0.0, -1.0, 0.0),
        "+z": (0.0, 0.0, 1.0), "z": (0.0, 0.0, 1.0), "-z": (0.0, 0.0, -1.0),
    }
)
_COORD_AXES: Mapping[str, Vec3] = MappingProxyType(
    {"ex": (1.0, 0.0, 0.0), "ey": (0.0, 1.0, 0.0), "ez": (0.0, 0.0, 1.0)}
)
DOF_KEYS: Tuple[str, ...] = ("root", "parts", "expected_dof", "liaisons")
LIAISON_KEYS: Tuple[str, ...] = ("id", "parent", "child", "kind", "origin_mm", "axis", "slot_dir", "compliant_fastened")
# 理由: 仕様書 §2-2 (1)。小さな部品で特性長が 0 に近づき、モーメント腕の行が力の行より桁違いに小さくなって階数判定が崩れるのを防ぐ下限
L_CHAR_MIN_MM = 10.0
# 理由: 仕様書 §2-2 (1)。手入力の単位ベクトルの正規化誤差（1e-4 程度）や 0.1 mm / 1000 mm のモーメント腕より 4 桁小さく、倍精度の丸め（2.2e-16）より 7 桁大きい分離帯
RANK_TOL_REL = 1e-8
# 理由: 仕様書 §2-2 (1)。従属した弾性締結の行を独立な行の線形結合で表したとき、アクリル行の係数を 0 と区別する下限（行は無次元化してあり係数は 1 前後）
ACRYLIC_COEFF_TOL = 1e-8
# 理由: 仕様書 §2-2 (1)。長穴の向きはピン軸に直交させる。cos 0.10 は約 84° で、手入力の向きの誤差を許しつつ平行に近い誤指定を弾く
SLOT_ORTHO_MAX = 0.10
# 理由: 零空間の基底ベクトルの成分のうち、消去の丸めで残った 1e-12 程度の値を自由運動として出さないための下限
FREE_MOTION_TOL = 1e-6


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Sequence[float]) -> float:
    return math.sqrt(_dot(a, a))


def _unit(a: Sequence[float]) -> Vec3:
    n = _norm(a)
    return (a[0] / n, a[1] / n, a[2] / n)


def _parse_direction(value: object, label: str, errors: List[str]) -> Optional[Vec3]:
    if type(value) is str:
        if value in _AXIS_NAMES:
            return _AXIS_NAMES[value]
        errors.append(f"{label}: must be one of {sorted(_AXIS_NAMES)} or a unit 3-vector, got {value!r}")
        return None
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(is_finite_real(c) for c in value):
        vec = (float(value[0]), float(value[1]), float(value[2]))
        n = _norm(vec)
        if AXIS_NORM_MIN <= n <= AXIS_NORM_MAX:
            return _unit(vec)
        errors.append(f"{label}: norm must be within [{AXIS_NORM_MIN}, {AXIS_NORM_MAX}], got {n:g}")
        return None
    errors.append(f"{label}: must be an axis name or a list of 3 finite numbers")
    return None


def _orthonormal_pair(u: Vec3) -> Tuple[Vec3, Vec3]:
    absu = [abs(c) for c in u]
    k = min(range(3), key=lambda i: (absu[i], i))
    e = [0.0, 0.0, 0.0]
    e[k] = 1.0
    n1 = _unit(_cross(u, e))
    n2 = _cross(u, n1)
    return n1, n2


@dataclass(frozen=True)
class _Liaison:
    id: str
    parent: str
    child: str
    kind: str
    origin: Vec3
    axis: Optional[Vec3]
    slot_dir: Optional[Vec3]
    compliant: bool


def _parse_dof(raw: object, errors: List[str]) -> Optional[Tuple[str, Dict[str, str], int, List[_Liaison]]]:
    label = "tolerance.dof"
    req = _as_obj(raw, label, errors)
    if req is None:
        return None
    _unknown_keys(req, DOF_KEYS, label, errors)
    parts_raw = _as_obj(req.get("parts"), f"{label}.parts", errors) if "parts" in req else None
    if "parts" not in req:
        errors.append(f"{label}.parts: is required")
    parts: Dict[str, str] = {}
    if parts_raw is not None:
        if not parts_raw:
            errors.append(f"{label}.parts: needs at least 1 part")
        for key, spec in parts_raw.items():
            plabel = f"{label}.parts.{key}"
            if type(key) is not str or not PART_KEY_RE.match(key):
                errors.append(f"{plabel}: part key must match {PART_KEY_RE.pattern}")
                continue
            spec_obj = _as_obj(spec, plabel, errors)
            if spec_obj is None:
                continue
            _unknown_keys(spec_obj, ("material_category",), plabel, errors)
            material = _choice(spec_obj, "material_category", plabel, errors, sorted(MATERIAL_CATEGORIES), "other")
            if material is not None:
                parts[key] = str(material)
    root = req.get("root")
    if type(root) is not str or (parts_raw is not None and root not in parts_raw):
        errors.append(f"{label}.root: must be one of the part keys, got {root!r}")
    expected = req.get("expected_dof")
    if not (type(expected) is int and expected >= 0):
        errors.append(f"{label}.expected_dof: must be an integer >= 0")
    liaisons_raw = _as_list(req.get("liaisons"), f"{label}.liaisons", errors) if "liaisons" in req else None
    if "liaisons" not in req:
        errors.append(f"{label}.liaisons: is required")
    liaisons: List[_Liaison] = []
    if liaisons_raw is not None:
        if parts_raw is not None and len(parts_raw) >= 2 and not liaisons_raw:
            errors.append(f"{label}.liaisons: needs at least 1 liaison when there are 2 or more parts")
        seen: Set[str] = set()
        for i, entry in enumerate(liaisons_raw):
            parsed = _parse_liaison(entry, f"{label}.liaisons[{i}]", parts, seen, errors)
            if parsed is not None:
                liaisons.append(parsed)
    if errors:
        return None
    assert type(root) is str and type(expected) is int
    return root, parts, expected, liaisons


def _parse_liaison(
    raw: object, label: str, parts: Mapping[str, str], seen: Set[str], errors: List[str]
) -> Optional[_Liaison]:
    obj = _as_obj(raw, label, errors)
    if obj is None:
        return None
    before = len(errors)
    _unknown_keys(obj, LIAISON_KEYS, label, errors)
    lid = _text(obj, "id", label, errors, required=True)
    if lid is not None:
        if lid in seen:
            errors.append(f"{label}.id: duplicate liaison id {lid!r}")
        seen.add(lid)
    ends: Dict[str, str] = {}
    for end in ("parent", "child"):
        value = obj.get(end)
        if type(value) is not str or value not in parts:
            errors.append(f"{label}.{end}: must be one of the part keys, got {value!r}")
        else:
            ends[end] = value
    if len(ends) == 2 and ends["parent"] == ends["child"]:
        errors.append(f"{label}: parent and child must differ")
    kind = _choice(obj, "kind", label, errors, sorted(DOF_LIAISON_ROWS))
    origin_raw = obj.get("origin_mm")
    origin: Optional[Vec3] = None
    if isinstance(origin_raw, (list, tuple)) and len(origin_raw) == 3 and all(is_finite_real(c) for c in origin_raw):
        origin = (float(origin_raw[0]), float(origin_raw[1]), float(origin_raw[2]))
    else:
        errors.append(f"{label}.origin_mm: must be a list of 3 finite numbers")
    axis: Optional[Vec3] = None
    if "axis" in obj:
        axis = _parse_direction(obj["axis"], f"{label}.axis", errors)
    elif kind is not None and kind not in _AXISLESS_KINDS:
        errors.append(f"{label}.axis: is required for kind {kind!r}")
    slot_dir: Optional[Vec3] = None
    if kind == "pin_in_slot":
        if "slot_dir" not in obj:
            errors.append(f"{label}.slot_dir: is required for kind 'pin_in_slot'")
        else:
            slot_dir = _parse_direction(obj["slot_dir"], f"{label}.slot_dir", errors)
            if slot_dir is not None and axis is not None and abs(_dot(axis, slot_dir)) > SLOT_ORTHO_MAX:
                errors.append(
                    f"{label}.slot_dir: must be perpendicular to the pin axis (|axis . slot_dir| <= {SLOT_ORTHO_MAX})"
                )
    elif "slot_dir" in obj:
        errors.append(f"{label}.slot_dir: is only used with kind 'pin_in_slot'")
    compliant = _flag(obj, "compliant_fastened", label, errors, False)
    if len(errors) > before:
        return None
    assert lid is not None and kind is not None and origin is not None
    return _Liaison(lid, ends["parent"], ends["child"], str(kind), origin, axis, slot_dir, compliant)


class _ERow:
    __slots__ = ("index", "vals", "coeff")

    def __init__(self, index: int, vals: Sequence[float], n_rows: int) -> None:
        self.index = index
        self.vals = list(vals)
        self.coeff = [0.0] * n_rows
        self.coeff[index] = 1.0


def _reduce(row: _ERow, pivot: _ERow, col: int) -> None:
    factor = row.vals[col] / pivot.vals[col]
    if factor == 0.0:
        return
    rv, pv = row.vals, pivot.vals
    for j in range(len(rv)):
        rv[j] -= factor * pv[j]
    rc, pc = row.coeff, pivot.coeff
    for j in range(len(rc)):
        rc[j] -= factor * pc[j]


def _full_pivot(
    rows: List[_ERow], basis: Sequence[Tuple[int, _ERow]], tau: float
) -> Tuple[List[Tuple[int, _ERow]], List[_ERow]]:
    for row in rows:
        for col, pivot in basis:
            _reduce(row, pivot, col)
    remaining = list(rows)
    found: List[Tuple[int, _ERow]] = []
    while remaining:
        best: Optional[Tuple[float, int, int]] = None
        for ri, row in enumerate(remaining):
            for col, val in enumerate(row.vals):
                mag = abs(val)
                if best is None or mag > best[0]:
                    best = (mag, ri, col)
        if best is None or best[0] < tau:
            break
        _, ri, col = best
        pivot = remaining.pop(ri)
        found.append((col, pivot))
        for row in remaining:
            _reduce(row, pivot, col)
    return found, remaining


def _null_space(pivots: Sequence[Tuple[int, _ERow]], n_cols: int) -> List[List[float]]:
    rows = [(col, [v / pivot.vals[col] for v in pivot.vals]) for col, pivot in pivots]
    for k in range(len(rows) - 1, -1, -1):
        col_k, row_k = rows[k]
        for i in range(k):
            factor = rows[i][1][col_k]
            if factor != 0.0:
                row_i = rows[i][1]
                for j in range(n_cols):
                    row_i[j] -= factor * row_k[j]
    pivot_cols = {col for col, _ in rows}
    basis: List[List[float]] = []
    for free in range(n_cols):
        if free in pivot_cols:
            continue
        vec = [0.0] * n_cols
        vec[free] = 1.0
        for col, row in rows:
            vec[col] = -row[free]
        basis.append(vec)
    return basis


def _wrench(kind: str, rel: Vec3, direction: Vec3) -> Tuple[float, ...]:
    if kind == "F":
        m = _cross(rel, direction)
        return (m[0], m[1], m[2], direction[0], direction[1], direction[2])
    return (direction[0], direction[1], direction[2], 0.0, 0.0, 0.0)


def _liaison_directions(liaison: _Liaison) -> Dict[str, Vec3]:
    dirs: Dict[str, Vec3] = dict(_COORD_AXES)
    if liaison.axis is not None:
        n1, n2 = _orthonormal_pair(liaison.axis)
        dirs.update({"u": liaison.axis, "n1": n1, "n2": n2})
        if liaison.slot_dir is not None:
            dirs["nperp"] = _unit(_cross(liaison.axis, liaison.slot_dir))
    return dirs


def _reachable(root: str, parts: Mapping[str, str], liaisons: Sequence[_Liaison]) -> Set[str]:
    adjacency: Dict[str, Set[str]] = {p: set() for p in parts}
    for li in liaisons:
        adjacency[li.parent].add(li.child)
        adjacency[li.child].add(li.parent)
    seen = {root}
    queue = [root]
    while queue:
        node = queue.pop(0)
        for nxt in sorted(adjacency[node]):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _solve_dof(
    root: str, parts: Mapping[str, str], expected: int, liaisons: Sequence[_Liaison], check_id: str
) -> Tuple[Dict[str, object], List[CheckFinding]]:
    findings: List[CheckFinding] = []
    movers = sorted(p for p in parts if p != root)
    n_cols = 6 * len(movers)
    result: Dict[str, object] = {
        "root": root,
        "parts": len(parts),
        "expected_dof": expected,
    }
    reached = _reachable(root, parts, liaisons)
    unreachable = sorted(set(parts) - reached)
    if unreachable:
        result["analysis"] = "skipped_disconnected"
        findings.append(_finding(
            check_id, "DOF-DISCONNECTED", "blocker",
            {"unreachable_parts": unreachable, "root": root},
            "every part must be connected to the root part through liaisons",
            f"Add liaisons that connect {', '.join(unreachable)} to {root!r} (directly or through other parts).",
            parts=unreachable,
        ))
        return result, findings
    if not liaisons:
        result.update({"constraints": 0, "rank": 0, "rank_hard": 0, "rank_compliant": 0, "mobility_actual": 0,
                       "mobility_kutzbach": 0, "redundant_constraints": 0, "characteristic_length_mm": None,
                       "twist_reference_mm": None})
        if expected > 0:
            findings.append(_locked_finding(check_id, 0, expected, 0, 0))
        return result, findings

    r0 = tuple(math.fsum(li.origin[i] for li in liaisons) / len(liaisons) for i in range(3))
    l_char = max(L_CHAR_MIN_MM, max(_norm(_sub(li.origin, r0)) for li in liaisons))
    if not math.isfinite(l_char):
        raise SynthValidationError(["tolerance.dof: liaison origins are too far apart"])
    col_of = {p: 6 * i for i, p in enumerate(movers)}
    row_vals: List[List[float]] = []
    row_meta: List[Tuple[_Liaison, str, bool]] = []
    for li in liaisons:
        rel = tuple(c / l_char for c in _sub(li.origin, r0))
        dirs = _liaison_directions(li)
        acrylic = parts[li.parent] == "acrylic" or parts[li.child] == "acrylic"
        for kind, dkey in DOF_LIAISON_ROWS[li.kind]:
            w = _wrench(kind, rel, dirs[dkey])
            vals = [0.0] * n_cols
            for end, sgn in ((li.child, 1.0), (li.parent, -1.0)):
                if end in col_of:
                    base = col_of[end]
                    for j in range(6):
                        vals[base + j] += sgn * w[j]
            row_vals.append(vals)
            row_meta.append((li, f"{li.id}:{kind}_{dkey}", acrylic))
    n_rows = len(row_vals)
    norm_inf = max(math.fsum(abs(v) for v in vals) for vals in row_vals)
    tau = RANK_TOL_REL * max(1.0, norm_inf)
    hard = [i for i, (li, _, acr) in enumerate(row_meta) if acr or not li.compliant]
    hard_set = set(hard)
    soft = [i for i in range(n_rows) if i not in hard_set]
    hard_rows = [_ERow(i, row_vals[i], n_rows) for i in hard]
    soft_rows = [_ERow(i, row_vals[i], n_rows) for i in soft]
    hard_basis, hard_dependent = _full_pivot(hard_rows, [], tau)
    soft_basis, soft_dependent = _full_pivot(soft_rows, hard_basis, tau)
    rank_hard, rank_soft = len(hard_basis), len(soft_basis)
    rank = rank_hard + rank_soft
    mobility = n_cols - rank
    redundant = n_rows - rank
    acrylic_rows = {i for i, (_, _, acr) in enumerate(row_meta) if acr}
    acrylic_loops: List[str] = []
    compliant_redundant: List[str] = []
    for row in soft_dependent:
        coupled = any(abs(row.coeff[j]) > ACRYLIC_COEFF_TOL for j in acrylic_rows if j != row.index)
        (acrylic_loops if coupled else compliant_redundant).append(row_meta[row.index][1])
    hard_redundant = [row_meta[row.index][1] for row in hard_dependent]
    result.update({
        "constraints": n_rows,
        "rank": rank,
        "rank_hard": rank_hard,
        "rank_compliant": rank_soft,
        "mobility_actual": mobility,
        "mobility_kutzbach": n_cols - n_rows,
        "redundant_constraints": redundant,
        "characteristic_length_mm": _r(l_char),
        "twist_reference_mm": [_r(c) for c in r0],
    })

    if mobility > expected:
        motions = _free_motions(hard_basis + soft_basis, n_cols, movers)
        moving_parts = sorted({str(m["part"]) for m in motions})
        findings.append(_finding(
            check_id, "DOF-UNDERCONSTRAINED", "blocker",
            {"mobility_actual": mobility, "expected_dof": expected, "rank": rank, "constraints": n_rows,
             "free_motions": motions},
            "mobility (6(N-1) - rank W) must equal expected_dof",
            "Constrain the listed free motions: add or change liaisons (e.g. make one bearing locating, add a pin "
            "or a slot pin), or raise expected_dof if the motion is intended.",
            parts=moving_parts,
        ))
    if mobility < expected:
        findings.append(_locked_finding(check_id, mobility, expected, rank, n_rows))
    if redundant > 0:
        blocking = bool(hard_redundant) or bool(acrylic_loops)
        redundant_labels = set(hard_redundant + acrylic_loops + compliant_redundant)
        involved = sorted({p for li, label, _ in row_meta if label in redundant_labels for p in (li.parent, li.child)})
        findings.append(_finding(
            check_id, "DOF-OVERCONSTRAINED", "blocker" if blocking else "advisory",
            {"redundant_constraints": redundant, "hard_redundant_rows": hard_redundant,
             "acrylic_loop_rows": acrylic_loops, "compliant_redundant_rows": compliant_redundant,
             "mobility_kutzbach": n_cols - n_rows},
            "no redundant hard constraint and no compliant fastening that closes a loop through acrylic",
            "Release the redundant constraints (e.g. make one of two bearings non-locating, turn a second round pin "
            "into a slot pin) or mark ductile bolted faces compliant_fastened; never clamp acrylic in a closed loop."
            if blocking else
            "The redundant rows are ductile bolted joints that can absorb the misfit; keep the clearance holes "
            "generous so the bolts do not fight the locating features.",
            parts=involved,
        ))
    return result, findings


def _locked_finding(check_id: str, mobility: int, expected: int, rank: int, n_rows: int) -> CheckFinding:
    return _finding(
        check_id, "DOF-LOCKED", "blocker",
        {"mobility_actual": mobility, "expected_dof": expected, "rank": rank, "constraints": n_rows},
        "mobility (6(N-1) - rank W) must equal expected_dof",
        "Release the motion the mechanism needs: replace a rigid liaison on the moving part with revolute, "
        "linear or a bearing pair, or lower expected_dof if the assembly is meant to be static.",
    )


def _free_motions(pivots: Sequence[Tuple[int, _ERow]], n_cols: int, movers: Sequence[str]) -> List[Dict[str, object]]:
    motions: List[Dict[str, object]] = []
    for m, vec in enumerate(_null_space(pivots, n_cols)):
        for i, part in enumerate(movers):
            comps = vec[6 * i: 6 * i + 6]
            if max(abs(c) for c in comps) <= FREE_MOTION_TOL:
                continue
            entry: Dict[str, object] = {"motion": m, "part": part}
            for name, value in zip(("rx", "ry", "rz", "tx", "ty", "tz"), comps):
                entry[name] = round(value, 6) + 0.0 if abs(value) > FREE_MOTION_TOL else 0.0
            motions.append(entry)
    return motions


LOOP_COMMON_KEYS: Tuple[str, ...] = ("id", "mode", "terms", "min_req", "max_allow", "critical_fit", "label",
                                     "label_ja", "basis")
LOOP_SOLVE_KEYS: Tuple[str, ...] = ("target_param", "target_sign", "target_tolerance", "target_scale",
                                    "min_physical_mm", "round_step_mm", "strict_round_step", "design_margin_mm")
TERM_KEYS: Tuple[str, ...] = ("param", "sign", "scale")
LOOP_MODES: Tuple[str, ...] = ("evaluate", "solve_compensator")
# 理由: 仕様書 §2-2 (2)。補償部品（スペーサー・シム）が造形・加工で形を保てる最小寸法の既定値
DEFAULT_MIN_PHYSICAL_MM = 0.5
# 理由: 仕様書 §2-2 (2)。式の定数を図面やパラメータで読みやすい 0.05 mm 刻みにそろえる既定値
DEFAULT_ROUND_STEP_MM = 0.05
# 理由: 仕様書 §2-2 (2)。上下限の片方だけが決まっているとき、境界から離して置くマージンの既定値（FDM の寸法ばらつき 0.1〜0.2 mm 程度を見込む）
DEFAULT_DESIGN_MARGIN_MM = 0.20
# 理由: 仕様書 §2-2 (2)。刻み丸めで条件を満たさないとき、定数の桁を増やして試す順番
FALLBACK_DIGITS: Tuple[int, ...] = (6, 9, 12)
# 理由: 最も細かいフォールバック（12 桁）より細かい刻みは丸めとして意味がなく、c_gap / step が inf にあふれる
MIN_ROUND_STEP_MM = 10.0 ** -max(FALLBACK_DIGITS)


@dataclass(frozen=True)
class _Term:
    param: str
    sign: int
    scale: float
    lo: float
    hi: float
    value: float
    has_tolerance: bool


def _stack_bounds(terms: Sequence[Tuple[int, float, float, float]]) -> Tuple[float, float]:
    g_min = 0.0
    g_max = 0.0
    for sign, scale, lo, hi in terms:
        if sign == 1:
            g_min += scale * lo
            g_max += scale * hi
        else:
            g_min -= scale * hi
            g_max -= scale * lo
    if not (math.isfinite(g_min) and math.isfinite(g_max)):
        raise SynthValidationError(["tolerance.loops: non-finite stack bounds; check term sizes and scales"])
    return g_min, g_max


def _within(g_min: float, g_max: float, min_req: Optional[float], max_allow: Optional[float]) -> bool:
    return (min_req is None or g_min >= min_req - STACK_COMPARE_EPS) and (
        max_allow is None or g_max <= max_allow + STACK_COMPARE_EPS
    )


def _unresolved_finding(
    check_id: str, subject: Mapping[str, object], names: Sequence[str], upstream: Sequence[str], what: str
) -> CheckFinding:
    return CheckFinding(
        id=check_id, severity="unverified", parts=(),
        measured={"reason": "upstream_unresolved", **subject, "missing_params": list(names), "upstream": list(upstream)},
        rule={"source": SYNTH_DOC, "limit": "every referenced parameter must be solved upstream before it is used"},
        suggested_action=(
            f"Resolve {', '.join(upstream)} (a blocker, or not evaluated in this tier) so that "
            f"{', '.join(names)} is solved, and re-run; {what} was not evaluated."
        ),
    )


def _item_refs(item: Mapping[str, object]) -> List[str]:
    expr = item.get("expr")
    if isinstance(expr, str):
        try:
            return sorted(compile_expr(expr, allow_tables=False).refs)
        except ExprError:
            return []
    depends = item.get("depends")
    return [r for r in depends if isinstance(r, str)] if isinstance(depends, (list, tuple)) else []


def _upstream_closure(items: Mapping[str, Mapping[str, object]], names: Set[str]) -> Set[str]:
    out: Set[str] = set()
    stack = list(names)
    while stack:
        name = stack.pop()
        if name in out:
            continue
        out.add(name)
        item = items.get(name)
        if item is not None:
            stack.extend(_item_refs(item))
    return out


# 理由: 前回の補償寸法が params に残っていても、今回解けなければ、それに依存する式や固定値を再利用できない
def _gap_sources(
    items: Mapping[str, Mapping[str, object]], gaps: Mapping[str, str], name: str,
) -> Tuple[str, ...]:
    if not gaps:
        return ()
    return tuple(sorted({gaps[ref] for ref in _upstream_closure(items, {name}) if ref in gaps}))


def _parse_terms(
    raw: object, label: str, items: Mapping[str, Mapping[str, object]], values: Mapping[str, float],
    errors: List[str], gaps: Mapping[str, str], missing: Dict[str, Tuple[str, ...]],
) -> List[_Term]:
    entries = _as_list(raw, label, errors, min_len=1)
    terms: List[_Term] = []
    if entries is None:
        return terms
    seen: Set[str] = set()
    for j, entry in enumerate(entries):
        tlabel = f"{label}[{j}]"
        obj = _as_obj(entry, tlabel, errors)
        if obj is None:
            continue
        _unknown_keys(obj, TERM_KEYS, tlabel, errors)
        param = obj.get("param")
        sign = _sign(obj, "sign", tlabel, errors)
        scale = _num(obj, "scale", tlabel, errors, 1.0, gt=0.0)
        if not _param_name_ok(param, f"{tlabel}.param", errors):
            continue
        assert isinstance(param, str)
        if param in seen:
            errors.append(f"{tlabel}.param: {param!r} appears twice in the same loop")
            continue
        seen.add(param)
        item = items.get(param)
        sources = _gap_sources(items, gaps, param)
        if sources:
            missing[param] = sources
        if item is None:
            if not sources:
                errors.append(f"{tlabel}.param: {param!r} is not defined in 'parameters' or the params document")
            continue
        if item.get("unit") != "mm":
            errors.append(f"{tlabel}.param: {param!r} must have unit 'mm', got {item.get('unit')!r}")
            continue
        if "expr" in item and "tolerance" not in item:
            errors.append(f"{tlabel}.param: expr item {param!r} has no own tolerance; list its upstream terms instead")
            continue
        if sign is None or scale is None or param not in values:
            continue
        lo, hi = _interval(item, values[param])
        terms.append(_Term(param, sign, scale, lo, hi, values[param], "tolerance" in item))
    return terms


def _parse_target_tolerance(raw: object, label: str, errors: List[str]) -> Optional[Tuple[Dict[str, object], float, float]]:
    obj = _as_obj(raw, label, errors)
    if obj is None:
        return None
    kind = obj.get("kind")
    if kind == "sym":
        _unknown_keys(obj, ("kind", "tol"), label, errors)
        tol = _num(obj, "tol", label, errors, ge=0.0)
        if tol is None:
            return None
        return {"kind": "sym", "tol": tol}, -tol, tol
    if kind == "asym":
        _unknown_keys(obj, ("kind", "lower", "upper", "code"), label, errors)
        lower = _num(obj, "lower", label, errors)
        upper = _num(obj, "upper", label, errors)
        code = _text(obj, "code", label, errors, required=False) if "code" in obj else None
        if lower is None or upper is None:
            return None
        if lower > upper:
            errors.append(f"{label}: lower must be <= upper")
            return None
        spec: Dict[str, object] = {"kind": "asym", "lower": lower, "upper": upper}
        if code is not None:
            spec["code"] = code
        return spec, lower, upper
    errors.append(f"{label}.kind: must be 'sym' or 'asym' (bounds is not allowed on a compensator expr)")
    return None


def _known_expr(terms: Sequence[_Term]) -> str:
    pieces: List[str] = []
    for i, term in enumerate(terms):
        body = term.param if term.scale == 1.0 else f"{_fmt(term.scale)} * {term.param}"
        if i == 0:
            pieces.append(("-" if term.sign < 0 else "") + body)
        else:
            pieces.append((" - " if term.sign < 0 else " + ") + body)
    return "".join(pieces)


def _compensator_expr(known: str, c: float, target_sign: int, target_scale: float) -> str:
    if target_sign < 0:
        if c > 0:
            numerator = f"{known} - {_fmt(c)}"
        elif c < 0:
            numerator = f"{known} + {_fmt(-c)}"
        else:
            numerator = known
    else:
        numerator = f"{_fmt(c)} - ({known})"
    if target_scale == 1.0:
        return numerator
    return f"({numerator}) / {_fmt(target_scale)}"


def _parse_parameters(
    raw: object, doc: Mapping[str, object], gaps: Mapping[str, str], errors: List[str]
) -> Dict[str, Dict[str, object]]:
    label = "tolerance.parameters"
    obj = _as_obj(raw, label, errors)
    if obj is None:
        return {}
    items = _doc_items(doc)
    available = set(items) | set(obj) | set(gaps)
    new: Dict[str, Dict[str, object]] = {}
    for name, item in obj.items():
        if not _param_name_ok(name, f"{label} key", errors):
            continue
        item_obj = _as_obj(item, f"{label}.{name}", errors)
        if item_obj is None:
            continue
        section = "fab" if name in doc["fab"] else "params"
        _validate_item(section, name, item_obj, available, errors)
        if name in items:
            if item_obj != items[name]:
                errors.append(
                    f"{label}.{name}: already defined in the params document with a different definition; "
                    "change it there or use another name"
                )
            continue
        new[name] = item_obj
    return new


def _tolerance_tool(request: Mapping[str, object], context: SynthContext) -> SynthToolResult:
    check_id = FREE_SYNTH_TOOLS["tolerance"]
    errors: List[str] = []
    req = _as_obj(request, "tolerance", errors)
    _raise_if(errors)
    assert req is not None
    _unknown_keys(req, ("dof", "loops", "parameters"), "tolerance", errors)
    has_dof = req.get("dof") not in (None, {})
    has_loops = req.get("loops") not in (None, [])
    if not has_dof and not has_loops:
        errors.append("tolerance: give at least one of 'dof' or 'loops'")
    _raise_if(errors)

    findings: List[CheckFinding] = []
    result: Dict[str, object] = {"dof": None, "loops": []}
    patch = _empty_patch()
    if has_dof:
        parsed = _parse_dof(req["dof"], errors)
        _raise_if(errors)
        assert parsed is not None
        dof_result, dof_findings = _solve_dof(*parsed, check_id=check_id)
        result["dof"] = dof_result
        findings.extend(dof_findings)
    if has_loops:
        gaps = dict(context.upstream_gaps)
        new_params = _parse_parameters(req.get("parameters", {}), context.params_doc, gaps, errors)
        _raise_if(errors)
        for name in new_params:
            gaps.pop(name, None)
        items = {**_doc_items(context.params_doc), **new_params}
        held = {name for name in new_params if _gap_sources(items, gaps, name)}
        patch["params"] = {name: item for name, item in new_params.items() if name not in held}
        temp = _merge_patch(context.params_doc, patch)
        raw_params = req.get("parameters")
        loop_results, loop_findings = _solve_loops(
            req["loops"], temp, context.skeleton, patch, check_id,
            frozenset(raw_params) if isinstance(raw_params, Mapping) else frozenset(), gaps,
            {name: new_params[name] for name in held},
        )
        if gaps:
            final_items = _doc_items(temp)
            for name in new_params:
                if _gap_sources(final_items, gaps, name):
                    patch["params"].pop(name, None)
        result["loops"] = loop_results
        findings.extend(loop_findings)
    elif "parameters" in req:
        errors.append("tolerance.parameters: only used together with 'loops'")
        _raise_if(errors)
    return SynthToolResult("tolerance", result, tuple(findings), patch)


def _solve_loops(
    raw_loops: object, doc: Dict[str, object], skeleton: bool, patch: Dict[str, object], check_id: str,
    request_params: FrozenSet[str], gaps: Dict[str, str], held: Mapping[str, Mapping[str, object]],
) -> Tuple[List[Dict[str, object]], List[CheckFinding]]:
    errors: List[str] = []
    loops = _as_list(raw_loops, "tolerance.loops", errors, min_len=1)
    _raise_if(errors)
    assert loops is not None
    fab = doc["fab"]
    assert isinstance(fab, dict)
    results: List[Dict[str, object]] = []
    findings: List[CheckFinding] = []
    seen_ids: Set[str] = set()
    targets: Set[str] = set()
    earlier_known: Set[str] = set()

    for i, raw in enumerate(loops):
        label = f"tolerance.loops[{i}]"
        values, uncertain = _doc_values(doc)
        items = {**_doc_items(doc), **held}
        loop = _as_obj(raw, label, errors)
        _raise_if(errors)
        assert loop is not None
        mode = _choice(loop, "mode", label, errors, LOOP_MODES)
        allowed = LOOP_COMMON_KEYS + (LOOP_SOLVE_KEYS if mode == "solve_compensator" else ())
        _unknown_keys(loop, allowed, label, errors)
        loop_id = loop.get("id")
        if _param_name_ok(loop_id, f"{label}.id", errors):
            if loop_id in seen_ids:
                errors.append(f"{label}.id: duplicate loop id {loop_id!r}")
            seen_ids.add(str(loop_id))
        min_req = None if loop.get("min_req") is None else _num(loop, "min_req", label, errors)
        max_allow = None if loop.get("max_allow") is None else _num(loop, "max_allow", label, errors)
        if loop.get("min_req") is None and loop.get("max_allow") is None:
            errors.append(f"{label}: at least one of min_req / max_allow is required")
        elif min_req is not None and max_allow is not None and min_req > max_allow:
            errors.append(f"{label}: min_req must be <= max_allow")
        critical_fit = _flag(loop, "critical_fit", label, errors, True)
        missing: Dict[str, Tuple[str, ...]] = {}
        terms = _parse_terms(loop.get("terms"), f"{label}.terms", items, values, errors, gaps, missing)
        term_names = _raw_term_names(loop.get("terms"))
        comp: Optional[_Compensator] = None
        if mode == "solve_compensator":
            comp = _parse_compensator(loop, label, errors, fab, term_names,
                                      frozenset(_upstream_closure(items, earlier_known)),
                                      frozenset(targets | request_params))
        _raise_if(errors)
        assert isinstance(loop_id, str)
        earlier_known |= term_names
        if comp is not None:
            targets.add(comp.target)
        if missing:
            names = sorted(missing)
            upstream = sorted({s for sources in missing.values() for s in sources})
            if comp is not None:
                gaps[comp.target] = f"tolerance loop {loop_id!r}"
            results.append({"id": loop_id, "mode": mode, "skipped": True, "passed": False, "missing_params": names,
                            "upstream": upstream})
            findings.append(_unresolved_finding(check_id, {"loop_id": loop_id}, names, upstream, f"loop {loop_id!r}"))
            continue
        uncertain_terms = sorted({a for t in terms for a in uncertain.get(t.param, ())})
        if comp is None:
            entry, loop_findings = _evaluate_loop(loop_id, terms, min_req, max_allow, check_id, label, errors)
        else:
            entry, loop_findings, update = _solve_compensator(
                comp, loop_id, terms, min_req, max_allow, critical_fit, values, check_id, label,
            )
            if update is None:
                gaps[comp.target] = f"tolerance loop {loop_id!r}"
            else:
                target, item, stack = update
                gaps.pop(target, None)
                piece = {"fab": {}, "params": {target: item}, "tolerance_stacks": [stack]}
                merged = _merge_patch(doc, piece)
                _verify_merged(merged, piece, parent_doc=None, allow_empty_params=skeleton,
                               k7_scope=frozenset({f"param:{target}"}))
                ev = evaluate_params(merged)
                stack_result = next(s for s in ev.tolerance_stacks if s.id == loop_id)
                if not stack_result.passed or abs(ev.values[target] - float(entry["x_nominal_mm"])) > BOUNDARY_EPS:
                    raise SynthValidationError([
                        f"{label}.target_param: {target!r} does not reproduce the solved stack after merging "
                        "(it may feed one of the known terms)"
                    ])
                entry["g_min"] = _r(stack_result.g_min)
                entry["g_max"] = _r(stack_result.g_max)
                doc.clear()
                doc.update(merged)
                patch_params = patch["params"]
                patch_stacks = patch["tolerance_stacks"]
                assert isinstance(patch_params, dict) and isinstance(patch_stacks, list)
                patch_params[target] = item
                patch_stacks.append(stack)
        _raise_if(errors)
        if critical_fit and uncertain_terms:
            loop_findings.append(_finding(
                check_id, "PROVISIONAL", "advisory",
                {"loop_id": loop_id, "uncertain_params": uncertain_terms},
                "terms of a critical fit should be measured or supplier values, not initial / provisional",
                f"Measure {', '.join(uncertain_terms)} (test piece or supplier data) and re-run the loop "
                f"{loop_id!r} before committing the fit.",
            ))
        results.append(entry)
        findings.extend(loop_findings)
    return results, findings


def _term_report(terms: Sequence[_Term]) -> List[Dict[str, object]]:
    return [{"param": t.param, "sign": t.sign, "scale": t.scale, "lo": _r(t.lo), "hi": _r(t.hi)} for t in terms]


def _evaluate_loop(
    loop_id: str, terms: Sequence[_Term], min_req: Optional[float], max_allow: Optional[float], check_id: str,
    label: str, errors: List[str],
) -> Tuple[Dict[str, object], List[CheckFinding]]:
    if not any(t.has_tolerance for t in terms) or all(t.lo == t.hi for t in terms):
        errors.append(f"{label}: no term has a tolerance (all variations are 0); add tolerances to avoid a false pass")
        return {}, []
    g_min, g_max = _stack_bounds([(t.sign, t.scale, t.lo, t.hi) for t in terms])
    passed = _within(g_min, g_max, min_req, max_allow)
    entry: Dict[str, object] = {
        "id": loop_id, "mode": "evaluate", "g_min": _r(g_min), "g_max": _r(g_max), "min_req": min_req,
        "max_allow": max_allow, "passed": passed, "terms": _term_report(terms),
    }
    findings: List[CheckFinding] = []
    if not passed:
        findings.append(_finding(
            check_id, "STACK-FAIL", "blocker",
            {"loop_id": loop_id, "g_min": _r(g_min), "g_max": _r(g_max), "min_req": min_req, "max_allow": max_allow},
            "min_req <= worst-case gap <= max_allow",
            f"Tighten the tolerances of the largest terms or move the nominal sizes of loop {loop_id!r}; or add a "
            "compensator with mode 'solve_compensator'.",
        ))
    return entry, findings


def _raw_term_names(raw: object) -> Set[str]:
    if not isinstance(raw, (list, tuple)):
        return set()
    return {e["param"] for e in raw if isinstance(e, Mapping) and isinstance(e.get("param"), str)}


@dataclass(frozen=True)
class _Compensator:
    target: str
    target_sign: int
    tol_spec: Dict[str, object]
    d_lo: float
    d_hi: float
    label: str
    label_ja: Optional[str]
    basis: Optional[str]
    alpha: float
    min_phys: float
    step: float
    strict: bool
    margin: float


def _parse_compensator(
    loop: Mapping[str, object], label: str, errors: List[str], fab: Mapping[str, object], term_names: Set[str],
    earlier_known: FrozenSet[str], reserved: FrozenSet[str],
) -> Optional[_Compensator]:
    before = len(errors)
    target = loop.get("target_param")
    if _param_name_ok(target, f"{label}.target_param", errors):
        assert isinstance(target, str)
        if target in term_names:
            errors.append(f"{label}.target_param: {target!r} is also a known term")
        if target in earlier_known:
            errors.append(
                f"{label}.target_param: {target!r} is a known term of an earlier loop or feeds one; solving it here "
                "would change that loop's result"
            )
        if target in fab:
            errors.append(f"{label}.target_param: {target!r} is already a fab item (fab values are not synthesized)")
        if target in reserved:
            errors.append(f"{label}.target_param: {target!r} is solved by another loop or given in 'parameters'")
    target_sign = _sign(loop, "target_sign", label, errors)
    tol = _parse_target_tolerance(loop.get("target_tolerance"), f"{label}.target_tolerance", errors) \
        if "target_tolerance" in loop else None
    if "target_tolerance" not in loop:
        errors.append(f"{label}.target_tolerance: is required")
    target_label = _text(loop, "label", label, errors, required=True)
    label_ja = _text(loop, "label_ja", label, errors, required=False)
    basis = _text(loop, "basis", label, errors, required=False)
    alpha = _num(loop, "target_scale", label, errors, 1.0, gt=0.0)
    min_phys = _num(loop, "min_physical_mm", label, errors, DEFAULT_MIN_PHYSICAL_MM, ge=0.0)
    step = _num(loop, "round_step_mm", label, errors, DEFAULT_ROUND_STEP_MM, ge=0.0)
    if step is not None and 0.0 < step < MIN_ROUND_STEP_MM:
        errors.append(f"{label}.round_step_mm: must be 0 or >= {MIN_ROUND_STEP_MM:g}, got {step:g}")
    strict = _flag(loop, "strict_round_step", label, errors, False)
    margin = _num(loop, "design_margin_mm", label, errors, DEFAULT_DESIGN_MARGIN_MM, ge=0.0)
    if len(errors) > before:
        return None
    assert isinstance(target, str) and target_sign is not None and tol is not None and target_label is not None
    assert alpha is not None and min_phys is not None and step is not None and margin is not None
    tol_spec, d_lo, d_hi = tol
    return _Compensator(target, target_sign, tol_spec, d_lo, d_hi, target_label, label_ja, basis, alpha, min_phys,
                        step, bool(strict), margin)


def _solve_compensator(
    comp: _Compensator, loop_id: str, terms: Sequence[_Term], min_req: Optional[float], max_allow: Optional[float],
    critical_fit: bool, values: Mapping[str, float], check_id: str, label: str,
) -> Tuple[Dict[str, object], List[CheckFinding], Optional[Tuple[str, Dict[str, object], Dict[str, object]]]]:
    target, target_sign, tol_spec, d_lo, d_hi = comp.target, comp.target_sign, comp.tol_spec, comp.d_lo, comp.d_hi
    target_label, label_ja, basis, alpha = comp.label, comp.label_ja, comp.basis, comp.alpha
    min_phys, step, strict, margin = comp.min_phys, comp.step, comp.strict, comp.margin

    known = [(t.sign, t.scale, t.lo, t.hi) for t in terms]
    s_min, s_max = _stack_bounds(known)
    s0 = math.fsum(t.sign * t.scale * t.value for t in terms)
    lo_limit, hi_limit = (min_req, max_allow) if target_sign > 0 else (max_allow, min_req)
    if target_sign > 0:
        x_lo = (min_req - s_min) / alpha - d_lo if min_req is not None else -math.inf
        x_hi = (max_allow - s_max) / alpha - d_hi if max_allow is not None else math.inf
    else:
        x_lo = (s_max - max_allow) / alpha - d_lo if max_allow is not None else -math.inf
        x_hi = (s_min - min_req) / alpha - d_hi if min_req is not None else math.inf
    total_width = (s_max - s_min) + alpha * (d_hi - d_lo)
    window = (max_allow - min_req) if (min_req is not None and max_allow is not None) else None
    entry: Dict[str, object] = {
        "id": loop_id, "mode": "solve_compensator", "target_param": target, "target_sign": target_sign,
        "target_scale": alpha, "x_lo_mm": _r(x_lo) if lo_limit is not None else None,
        "x_hi_mm": _r(x_hi) if hi_limit is not None else None, "min_req": min_req,
        "max_allow": max_allow, "total_tolerance_width_mm": _r(total_width), "window_width_mm": _r(window),
        "passed": False, "terms": _term_report(terms),
    }
    findings: List[CheckFinding] = []
    # 理由: 合否は G の空間で幅 1e-9 と比べる（params_dag の STACK_COMPARE_EPS）。x の空間の差は α 倍して G の空間にそろえる
    if alpha * (x_lo - x_hi) > BOUNDARY_EPS:
        findings.append(_finding(
            check_id, "BUDGET", "blocker",
            {"loop_id": loop_id, "total_tolerance_width_mm": _r(total_width), "window_width_mm": _r(window),
             "x_lo_mm": _r(x_lo), "x_hi_mm": _r(x_hi)},
            "sum of the worst-case tolerance widths <= max_allow - min_req",
            f"No rigid size of {target!r} can close loop {loop_id!r}: tighten the tolerances (e.g. use measured "
            "sheet thickness instead of the cast-acrylic catalogue range), widen the allowed window, or add an "
            "adjustable part (shim, slot, spring).",
        ))
        return entry, findings, None
    x_lo_eff = max(x_lo, min_phys)
    entry["x_lo_effective_mm"] = _r(x_lo_eff)
    if alpha * (x_lo_eff - x_hi) > BOUNDARY_EPS:
        findings.append(_finding(
            check_id, "GEOMETRY", "blocker",
            {"loop_id": loop_id, "x_hi_mm": _r(x_hi), "min_physical_mm": min_phys},
            f"compensator size >= min_physical_mm ({min_phys:g} mm)",
            f"{target!r} would have to be thinner than {min_phys:g} mm: shorten the parts on the other side of the "
            f"loop {loop_id!r} or reverse the compensator side.",
        ))
        return entry, findings, None
    if math.isinf(x_hi):
        x_raw = x_lo_eff + margin / alpha
    elif math.isinf(x_lo):
        x_raw = max(min_phys, x_hi - margin / alpha)
    else:
        x_raw = max(min_phys, 0.5 * (min(x_lo_eff, x_hi) + x_hi))
    c_gap = s0 + target_sign * alpha * x_raw
    if not math.isfinite(c_gap) or (step > 0.0 and not math.isfinite(c_gap / step)):
        raise SynthValidationError([
            f"{label}: the compensator constant is not a finite number; check target_scale and the term sizes"
        ])
    candidates: List[Tuple[str, float]] = []
    if step > 0.0:
        candidates.append(("step", round(round(c_gap / step) * step, 9) + 0.0))
    for digits in FALLBACK_DIGITS:
        candidates.append((f"{digits}_digits", round(c_gap, digits) + 0.0))
    known_text = _known_expr(terms)
    target_item: Dict[str, object] = {
        "unit": "mm", "status": "calculated",
        "basis": basis or (
            f"Compensator of worst-case stack {loop_id!r} (window "
            f"[{_fmt(min_req) if min_req is not None else '-inf'}, {_fmt(max_allow) if max_allow is not None else 'inf'}]"
            " mm), synthesized by synthesize.py tolerance (SYNTH_TOLERANCE)"
        ),
        "label": target_label, "critical_fit": critical_fit, "tolerance": tol_spec,
    }
    if label_ja is not None:
        target_item["label_ja"] = label_ja
    chosen: Optional[Tuple[str, str, float]] = None
    tried: List[Dict[str, object]] = []
    for how, c in candidates:
        expr = _compensator_expr(known_text, c, target_sign, alpha)
        try:
            compiled = compile_expr(expr, allow_tables=False)
            x_eval = evaluate_expr(compiled, {r: values[r] for r in compiled.refs})
        except ExprError as exc:
            raise SynthValidationError([f"{label}: generated expr {expr!r} is invalid: {exc}"]) from None
        lo, hi = _interval(dict(target_item, expr=expr), x_eval)
        g_min, g_max = _stack_bounds(known + [(target_sign, alpha, lo, hi)])
        ok = x_eval >= min_phys - BOUNDARY_EPS and _within(g_min, g_max, min_req, max_allow)
        tried.append({"rounding": how, "constant": c, "ok": ok})
        if ok:
            chosen = (how, expr, x_eval)
            break
        if how == "step" and strict:
            break
    if chosen is None:
        findings.append(_finding(
            check_id, "ROUNDING", "blocker",
            {"loop_id": loop_id, "round_step_mm": step, "strict_round_step": strict, "candidates": tried},
            "the rounded compensator constant must keep the stack inside [min_req, max_allow]",
            f"Set strict_round_step to false or use a finer round_step_mm for loop {loop_id!r}; the window is "
            "narrower than the rounding step.",
        ))
        return entry, findings, None
    how, expr, x_eval = chosen
    target_item["expr"] = expr
    terms_out: List[Dict[str, object]] = []
    for t in terms:
        term: Dict[str, object] = {"param": t.param, "sign": t.sign}
        if t.scale != 1.0:
            term["scale"] = t.scale
        terms_out.append(term)
    target_term: Dict[str, object] = {"param": target, "sign": target_sign}
    if alpha != 1.0:
        target_term["scale"] = alpha
    stack: Dict[str, object] = {
        "id": loop_id, "label": f"{target_label} worst-case stack", "terms": terms_out + [target_term],
        "basis": basis or (
            f"Worst-case 1D stack-up closed by compensator {target!r} (synthesize.py tolerance, SYNTH_TOLERANCE)"
        ),
    }
    if min_req is not None:
        stack["min_req"] = min_req
    if max_allow is not None:
        stack["max_allow"] = max_allow
    entry.update({"passed": True, "expr": expr, "rounding": how, "x_raw_mm": _r(x_raw), "x_nominal_mm": x_eval,
                  "candidates": tried})
    ordered_item = {k: target_item[k] for k in ("expr", "unit", "status", "basis", "label") if k in target_item}
    ordered_item.update({k: v for k, v in target_item.items() if k not in ordered_item})
    return entry, findings, (target, ordered_item, stack)


@dataclass(frozen=True)
class FastenerSize:
    thread: str
    d: float
    pitch: float
    tap_drill: float
    clearance: Tuple[float, float, float]
    socket_head_d: float
    socket_head_k: float
    counterbore_d: float
    csk_head_d: float
    csk_head_k: float
    nut_s: float
    nut_e: float
    nut_m: float
    washer_t: float
    tool_keepout_d: float
    lengths: Tuple[float, ...]
    pan_head_k: float
    hex_head_k: float
    insert_pilot_d: float
    insert_length: float
    insert_min_wall: float


def _fastener_size(thread: str) -> FastenerSize:
    spec = get_fastener_spec(thread)
    clearance = spec["clearance_mm"]
    socket, csk, pan, hex_head = spec["socket_head"], spec["csk_head"], spec["pan_head"], spec["hex_head"]
    nut, insert = spec["nut"], spec["insert"]
    assert isinstance(clearance, Mapping) and isinstance(nut, Mapping) and isinstance(insert, Mapping)
    assert isinstance(socket, Mapping) and isinstance(csk, Mapping) and isinstance(pan, Mapping)
    assert isinstance(hex_head, Mapping) and isinstance(spec["washer"], Mapping)
    return FastenerSize(
        thread, float(spec["nominal_d_mm"]), float(spec["pitch_mm"]), float(spec["tap_drill_mm"]),
        (float(clearance[1]), float(clearance[2]), float(clearance[3])), float(socket["dk"]), float(socket["k"]),
        float(spec["counterbore_d_mm"]), float(csk["dk"]), float(csk["k"]), float(nut["s"]), float(nut["e"]),
        float(nut["m"]), float(spec["washer"]["t"]), float(spec["tool_keepout_od_mm"]),
        tuple(float(v) for v in spec["standard_lengths_mm"]), float(pan["k"]), float(hex_head["k"]),
        float(insert["pilot_d"]), float(insert["len"]), float(insert["min_wall"]),
    )


# 理由: 仕様書 §2-3 (1) の 6 サイズ。値は内蔵カタログ（mnx_core.catalog、#8-a）を単一の正として読む。#8 の fastener_pair と同じ値で T_eff を出すため
JIS_METRIC_FASTENER_TABLE: Mapping[str, FastenerSize] = MappingProxyType(
    {thread: _fastener_size(thread) for thread in ("M2", "M2.5", "M3", "M4", "M5", "M6")}
)
FASTENER_HEADS: Tuple[str, ...] = ("socket", "pan", "countersunk", "hex")
FASTENER_RECESSES: Tuple[str, ...] = ("none", "counterbore", "bridge_counterbore", "countersink")
FASTENER_TARGETS: Tuple[str, ...] = ("tapped", "insert", "nut_trap", "through_nut")
FASTENER_KEYS: Tuple[str, ...] = (
    "id", "thread", "head", "recess", "use_washer", "flush_clearance_mm", "bridge_layer_height_mm",
    "through_parts_mm", "depends_params", "target_kind", "target_material_category", "head_material_category",
    "blind_hole_depth_mm", "pocket_depth_mm", "insert_length_mm", "insert_pilot_d_mm", "clearance_class",
    "min_tip_clearance_mm", "edge_distance_mm", "param_prefix",
)
# 理由: K3 の TAPPED_MIN_RATIO（checks-k0-k12.md の K3、仕様書 Z3）と同じ表。鋼とステンレスは 1.0 d、銅合金は 1.2 d、樹脂・軽合金・木質・その他は雌ねじのせん断で抜けないよう 1.5 d。mnx_core から mnx_pro を読めないので、同じ値であることはテストで確かめる
TAPPED_MIN_RATIO: Mapping[str, float] = MappingProxyType({
    "steel": 1.0, "stainless_steel": 1.0, "copper_alloy": 1.2, "thermoplastic": 1.5, "thermoset_resin": 1.5,
    "elastomer": 1.5, "wood_engineered": 1.5, "aluminum": 1.5, "other": 1.5, "acrylic": 1.5,
})
# 理由: K3 の TIP_CLEARANCE_MIN_MM と同じ。ねじ先端の面取り・切粉溜まり・穴深さの公差を見込んだ、止まり穴の底までの残りの下限
TIP_CLEARANCE_MIN_MM = 0.3
# 理由: 仕様書 §2-3 (1)。先端逃げの既定値。K3 の下限 0.3 mm に FDM の穴深さのばらつき 0.2 mm を足す
DEFAULT_TIP_CLEARANCE_MM = 0.5
# 理由: K3 の INSERT_SHORTFALL_MM と同じ。短いインサートの先端側のねじ山まで掛けるため、インサート長から引いてよい長さの上限
INSERT_SHORTFALL_MM = 0.5
# 理由: 仕様書 §2-3 (1)。インサートの止まり下穴は、熱圧入で押し出された樹脂の逃げとしてインサート長より 1.5 mm 深くする
INSERT_HOLE_EXTRA_MM = 1.5
# 理由: K3 の ACRYLIC_EDGE_RATIO と同じ。アクリルは穴の縁から割れやすいので、穴径の 1.5 倍を縁距離の下限にする
ACRYLIC_EDGE_RATIO = 1.5
# 理由: 仕様書 §2-3 (1)。皿モミの下に残す円筒の部分の最小厚さ。これより薄いと頭側の板の穴がナイフエッジになり締結で割れる
COUNTERSINK_LAND_MIN_MM = 0.5
# 理由: 仕様書 §2-3 (1)。座ぐり底の残り肉厚の下限。FDM の床が 3〜4 レイヤー（1.2 mm）以上、太いねじでは 0.4 d 以上ないと締結力で抜ける
COUNTERBORE_FLOOR_MIN_MM = 1.2
COUNTERBORE_FLOOR_D_RATIO = 0.4
# 理由: 仕様書 §2-3 (1)。ねじ頭を面から沈める量の既定値（座面のばらつき分）
DEFAULT_FLUSH_MM = 0.2
# 理由: 仕様書 §2-3 (1)・04 の 57。2 段ブリッジ座ぐりで足す犠牲レイヤーの高さの既定値（0.4 mm ノズルの標準レイヤーの高さ）
DEFAULT_BRIDGE_LAYER_MM = 0.20
# 理由: 仕様書 §2-3 (1)。明示する穴深さ・ポケット奥行きの下限。これより浅い穴は誤入力として弾く
MIN_EXPLICIT_DEPTH_MM = 0.5
# 理由: 仕様書 §2-3 (1)。ナット締結のねじ掛かりは、ナットの高さ m にねじ先端が 2 ピッチ出る分を足す
NUT_EXTRA_PITCHES = 2
UM_PER_MM = 1000


# 理由: µm 整数への変換で丸めた分だけ K3 より甘くならないよう、下限側の量は切り上げ・上限側の量は切り捨てる。幅 BOUNDARY_EPS は K3 と同じで、2.8 * 1000 = 2800.0000000000005 のような浮動小数の誤差で 1 µm ずれないようにする
def _um_floor(value_mm: float) -> int:
    return math.floor(value_mm * UM_PER_MM + BOUNDARY_EPS * UM_PER_MM)


def _um_ceil(value_mm: float) -> int:
    return math.ceil(value_mm * UM_PER_MM - BOUNDARY_EPS * UM_PER_MM)


def _select_length_um(
    through_um: int, hole_um: Optional[int], engage_um: int, tip_um: int, catalog_um: Sequence[int]
) -> Optional[int]:
    best: Optional[int] = None
    for length in catalog_um:
        engagement = length - through_um
        if engagement < engage_um:
            continue
        if hole_um is not None and hole_um - engagement < tip_um:
            continue
        if best is None or length < best:
            best = length
    return best


@dataclass(frozen=True)
class _FastenerReq:
    id: str
    size: FastenerSize
    head: str
    recess: str
    use_washer: bool
    flush: float
    bridge_layer: Optional[float]
    through: Tuple[Optional[float], ...]
    depends: Tuple[str, ...]
    target_kind: str
    target_material: Optional[str]
    head_material: Optional[str]
    blind_hole: Optional[float]
    pocket: Optional[float]
    insert_length: Optional[float]
    insert_pilot: Optional[float]
    clearance_class: int
    tip_input: float
    edge_distance: Optional[float]
    param_prefix: Optional[str]
    unresolved: Tuple[Tuple[str, Tuple[str, ...]], ...]


def _parse_fastener(
    raw: object, label: str, values: Mapping[str, float], items: Mapping[str, Mapping[str, object]],
    seen: Set[str], errors: List[str], gaps: Mapping[str, str],
) -> Optional[_FastenerReq]:
    obj = _as_obj(raw, label, errors)
    if obj is None:
        return None
    before = len(errors)
    unresolved: Dict[str, Tuple[str, ...]] = {}
    _unknown_keys(obj, FASTENER_KEYS, label, errors)
    fid = _text(obj, "id", label, errors, required=True)
    if fid is not None:
        if fid in seen:
            errors.append(f"{label}.id: duplicate fastener id {fid!r}")
        seen.add(fid)
    thread = _choice(obj, "thread", label, errors, tuple(JIS_METRIC_FASTENER_TABLE))
    head = _choice(obj, "head", label, errors, FASTENER_HEADS, "socket")
    recess = _choice(obj, "recess", label, errors, FASTENER_RECESSES, "none")
    use_washer = _flag(obj, "use_washer", label, errors, False)
    flush = _num(obj, "flush_clearance_mm", label, errors, DEFAULT_FLUSH_MM, ge=0.0)
    bridge_layer: Optional[float] = None
    if recess == "bridge_counterbore":
        bridge_layer = _num(obj, "bridge_layer_height_mm", label, errors, DEFAULT_BRIDGE_LAYER_MM, gt=0.0)
    elif "bridge_layer_height_mm" in obj:
        errors.append(f"{label}.bridge_layer_height_mm: is only used with recess 'bridge_counterbore'")
    if head == "countersunk" and (recess != "countersink" or use_washer):
        errors.append(f"{label}: head 'countersunk' needs recess 'countersink' and use_washer false")
    if recess == "countersink" and head != "countersunk":
        errors.append(f"{label}: recess 'countersink' is only for head 'countersunk'")
    through: List[Optional[float]] = []
    depends: List[str] = []
    if ("through_parts_mm" in obj) == ("depends_params" in obj):
        errors.append(f"{label}: give exactly one of through_parts_mm or depends_params")
    elif "through_parts_mm" in obj:
        parts = _as_list(obj["through_parts_mm"], f"{label}.through_parts_mm", errors, min_len=1)
        for j, t in enumerate(parts or []):
            if not (is_finite_real(t) and float(t) > 0.0):
                errors.append(f"{label}.through_parts_mm[{j}]: must be a finite number > 0")
            else:
                through.append(float(t))
    else:
        names = _as_list(obj["depends_params"], f"{label}.depends_params", errors, min_len=1)
        for j, name in enumerate(names or []):
            if not _param_name_ok(name, f"{label}.depends_params[{j}]", errors):
                continue
            assert isinstance(name, str)
            sources = _gap_sources(items, gaps, name)
            if sources:
                unresolved[name] = sources
                through.append(None)
                continue
            item = items.get(name)
            if item is None or name not in values:
                errors.append(f"{label}.depends_params[{j}]: {name!r} is not defined in the params document")
                continue
            if item.get("unit") != "mm":
                errors.append(f"{label}.depends_params[{j}]: {name!r} must have unit 'mm'")
                continue
            if not values[name] > 0.0:
                errors.append(f"{label}.depends_params[{j}]: {name!r} evaluates to {values[name]:g}, must be > 0")
                continue
            depends.append(name)
            through.append(values[name])
    target_kind = _choice(obj, "target_kind", label, errors, FASTENER_TARGETS)
    materials = sorted(MATERIAL_CATEGORIES)
    target_material = _choice(obj, "target_material_category", label, errors, materials, None)
    head_material = _choice(obj, "head_material_category", label, errors, materials, None)
    if target_kind == "tapped" and "target_material_category" not in obj:
        errors.append(f"{label}.target_material_category: is required for target_kind 'tapped'")
    blind_hole = None
    if "blind_hole_depth_mm" in obj:
        if target_kind not in ("tapped", "insert"):
            errors.append(f"{label}.blind_hole_depth_mm: is only used with target_kind 'tapped' or 'insert'")
        else:
            blind_hole = _num(obj, "blind_hole_depth_mm", label, errors, ge=MIN_EXPLICIT_DEPTH_MM)
    pocket = None
    if "pocket_depth_mm" in obj:
        if target_kind != "nut_trap":
            errors.append(f"{label}.pocket_depth_mm: is only used with target_kind 'nut_trap'")
        else:
            pocket = _num(obj, "pocket_depth_mm", label, errors, ge=MIN_EXPLICIT_DEPTH_MM)
    insert_length = insert_pilot = None
    for key in ("insert_length_mm", "insert_pilot_d_mm"):
        if key in obj and target_kind != "insert":
            errors.append(f"{label}.{key}: is only used with target_kind 'insert'")
    if target_kind == "insert":
        insert_length = _num(obj, "insert_length_mm", label, errors, None, gt=INSERT_SHORTFALL_MM)
        insert_pilot = _num(obj, "insert_pilot_d_mm", label, errors, None, gt=0.0)
    clearance_class = _choice(obj, "clearance_class", label, errors, (1, 2, 3), 2)
    tip_input = _num(obj, "min_tip_clearance_mm", label, errors, DEFAULT_TIP_CLEARANCE_MM, ge=0.0)
    edge = _num(obj, "edge_distance_mm", label, errors, None, gt=0.0)
    prefix = None
    if "param_prefix" in obj:
        prefix = _text(obj, "param_prefix", label, errors, required=True)
        if prefix is not None:
            _param_name_ok(f"{prefix}_screw_len", f"{label}.param_prefix", errors)
    if len(errors) > before:
        return None
    assert fid is not None and thread is not None and flush is not None and tip_input is not None
    return _FastenerReq(
        id=fid, size=JIS_METRIC_FASTENER_TABLE[str(thread)], head=str(head), recess=str(recess),
        use_washer=use_washer, flush=flush, bridge_layer=bridge_layer, through=tuple(through),
        depends=tuple(dict.fromkeys(depends)), target_kind=str(target_kind),
        target_material=None if target_material is None else str(target_material),
        head_material=None if head_material is None else str(head_material), blind_hole=blind_hole, pocket=pocket,
        insert_length=insert_length, insert_pilot=insert_pilot, clearance_class=int(clearance_class),
        tip_input=tip_input, edge_distance=edge, param_prefix=prefix, unresolved=tuple(sorted(unresolved.items())),
    )


def _size_fastener(
    fq: _FastenerReq, values: Mapping[str, float], check_id: str
) -> Tuple[Dict[str, object], List[CheckFinding], Optional[Tuple[str, Dict[str, object]]]]:
    size = fq.size
    d, pitch = size.d, size.pitch
    findings: List[CheckFinding] = []
    t_stack = None if fq.unresolved else math.fsum(fq.through)
    t1 = fq.through[0]
    washer = size.washer_t if fq.use_washer else 0.0
    head_k = {"socket": size.socket_head_k, "pan": size.pan_head_k, "hex": size.hex_head_k,
              "countersunk": size.csk_head_k}[fq.head]
    clearance_d = size.clearance[fq.clearance_class - 1]
    tip = max(TIP_CLEARANCE_MIN_MM, fq.tip_input)
    result: Dict[str, object] = {
        "id": fq.id, "thread": size.thread, "head": fq.head, "recess": fq.recess, "target_kind": fq.target_kind,
        "through_parts_mm": [_r(t) for t in fq.through], "t_stack_mm": _r(t_stack), "use_washer": fq.use_washer,
        "clearance_hole_d_mm": clearance_d, "tap_drill_d_mm": size.tap_drill, "head_height_mm": head_k,
        "tool_keepout_d_mm": size.tool_keepout_d, "tip_clearance_min_mm": tip, "selected_length_mm": None,
    }
    t_eff: Optional[float] = None
    if t1 is not None and fq.recess == "countersink":
        h_csk = size.csk_head_k + fq.flush
        land = t1 - h_csk
        result.update({"countersink_depth_mm": _r(h_csk), "countersink_d_mm": _r(size.csk_head_d + 2.0 * fq.flush),
                       "countersink_land_mm": _r(land)})
        if land < COUNTERSINK_LAND_MIN_MM - BOUNDARY_EPS:
            findings.append(_recess_through(check_id, fq, t1, h_csk, land, COUNTERSINK_LAND_MIN_MM))
        elif t_stack is not None:
            t_eff = t_stack - fq.flush
    elif t1 is not None and fq.recess in ("counterbore", "bridge_counterbore"):
        h_cb = head_k + washer + fq.flush
        h_cut = h_cb + (2.0 * fq.bridge_layer if fq.bridge_layer is not None else 0.0)
        floor = t1 - h_cut
        floor_min = max(COUNTERBORE_FLOOR_MIN_MM, COUNTERBORE_FLOOR_D_RATIO * d)
        result.update({"counterbore_depth_mm": _r(h_cb), "counterbore_floor_mm": _r(floor),
                       "counterbore_d_mm": size.counterbore_d if fq.head == "socket" else None})
        if fq.bridge_layer is not None:
            result.update({"bridge_layer_height_mm": fq.bridge_layer, "bridge_cut_depth_mm": _r(h_cut)})
        if floor < floor_min - BOUNDARY_EPS:
            findings.append(_recess_through(check_id, fq, t1, h_cut, floor, floor_min))
        elif t_stack is not None:
            t_eff = t_stack - h_cb + washer
    elif t_stack is not None:
        t_eff = t_stack + washer
    findings.extend(_acrylic_edge(fq, clearance_d, check_id))
    if fq.target_kind in ("tapped", "insert") and fq.target_material == "acrylic":
        findings.append(_finding(
            check_id, "ACRYLIC-TARGET", "advisory",
            {"fastener_id": fq.id, "target_kind": fq.target_kind, "material_category": "acrylic"},
            "no direct tapping or heat-set inserts in acrylic",
            f"Fastener {fq.id!r} goes into acrylic, which cracks easily from tapping and heat pressing: use a "
            "through hole with a nut.",
            source=K3_DOC,
        ))
    if fq.unresolved:
        names = [name for name, _ in fq.unresolved]
        upstream = sorted({s for _, sources in fq.unresolved for s in sources})
        result.update({"skipped": True, "missing_params": names, "upstream": upstream})
        findings.append(_unresolved_finding(check_id, {"fastener_id": fq.id}, names, upstream, f"fastener {fq.id!r}"))
    if t_eff is None:
        return result, findings, None

    insert_length = fq.insert_length if fq.insert_length is not None else size.insert_length
    insert_pilot = fq.insert_pilot if fq.insert_pilot is not None else size.insert_pilot_d
    hole: Optional[float] = None
    if fq.target_kind == "tapped":
        assert fq.target_material is not None
        ratio = TAPPED_MIN_RATIO[fq.target_material]
        e_min = ratio * d
        hole = fq.blind_hole
        result.update({"min_engagement_ratio": ratio, "target_material_category": fq.target_material})
    elif fq.target_kind == "insert":
        result.update({"insert_length_mm": insert_length, "insert_pilot_d_mm": insert_pilot,
                       "insert_min_wall_mm": size.insert_min_wall})
        if fq.blind_hole is None:
            e_min = insert_length
        else:
            e_min = insert_length - INSERT_SHORTFALL_MM
            hole = fq.blind_hole
    else:
        e_min = size.nut_m + NUT_EXTRA_PITCHES * pitch
        hole = fq.pocket
        result.update({"nut_s_mm": size.nut_s, "nut_e_mm": size.nut_e, "nut_m_mm": size.nut_m})
    catalog_um = [_um_floor(length) for length in size.lengths]
    through_um = _um_floor(t_eff)
    tip_um = _um_ceil(tip)
    # 理由: L は µm の整数なので、L - T_eff >= E_min は L >= ceil(T_eff + E_min)、H - (L - T_eff) >= C_tip は L <= floor(H + T_eff - C_tip) と同じ。丸めをそれぞれ 1 回にして整数の条件を実数の条件（幅 BOUNDARY_EPS）と一致させ、K3 より甘くも厳しくもしない
    spec_input = {
        "through_thickness": through_um,
        "hole_depth": None if hole is None else _um_floor(hole + t_eff - tip) - through_um + tip_um,
        "min_engagement": max(1, _um_ceil(t_eff + e_min) - through_um), "min_tip_clearance": tip_um,
        "catalog_lengths": catalog_um,
    }
    selected_um = _select_length_um(
        spec_input["through_thickness"], spec_input["hole_depth"], spec_input["min_engagement"],
        spec_input["min_tip_clearance"], catalog_um,
    )
    result.update({"t_eff_mm": _r(t_eff), "min_engagement_mm": _r(e_min), "hole_depth_mm": hole,
                   "fastener_spec_input_um": spec_input})
    if selected_um is None:
        findings.append(_no_length(check_id, fq, t_eff, e_min, tip, hole, size, spec_input))
        return result, findings, None
    length = selected_um / UM_PER_MM
    engagement = length - t_eff
    result.update({"selected_length_mm": length, "engagement_mm": _r(engagement)})
    if fq.target_kind == "tapped" and hole is None:
        result["recommended_hole_depth_mm"] = _r(engagement + max(tip, 2.0 * pitch))
    elif fq.target_kind == "insert" and hole is None:
        result["recommended_hole_depth_mm"] = _r(max(insert_length + INSERT_HOLE_EXTRA_MM, engagement + tip))
    elif fq.target_kind == "nut_trap" and hole is None:
        result["recommended_pocket_depth_mm"] = _r(engagement + tip)
    if fq.target_kind == "insert" and fq.blind_hole is not None and engagement < insert_length - BOUNDARY_EPS:
        findings.append(_finding(
            check_id, "INSERT-SHORT", "advisory",
            {"fastener_id": fq.id, "engagement_mm": _r(engagement), "insert_length_mm": insert_length,
             "shortfall_mm": _r(insert_length - engagement)},
            f"engagement >= insert length (K3 accepts down to insert length - {INSERT_SHORTFALL_MM} mm)",
            f"Fastener {fq.id!r} engages {engagement:.2f} mm of a {insert_length:.2f} mm insert: deepen the hole "
            "so that the next longer screw fits, or use a shorter insert.",
            source=K3_DOC,
        ))
    patch: Optional[Tuple[str, Dict[str, object]]] = None
    if fq.param_prefix is not None:
        item: Dict[str, object] = {
            "value": length, "unit": "mm", "status": "standard",
            "basis": (
                f"Shortest {size.thread} catalogue length with engagement >= {e_min:.3f} mm and tip clearance >= "
                f"{tip:.3f} mm (clamped {t_eff:.3f} mm; synthesize.py fastener_beam, SYNTH_FASTENER_BEAM)"
            ),
            "label": f"{size.thread} screw length for fastener {fq.id}",
        }
        if fq.depends:
            item["depends"] = list(fq.depends)
            item["verified_with"] = {u: round(values[u], VERIFIED_WITH_DIGITS) for u in fq.depends}
        patch = (f"{fq.param_prefix}_screw_len", item)
    return result, findings, patch


def _recess_through(
    check_id: str, fq: _FastenerReq, t1: float, depth: float, remaining: float, minimum: float
) -> CheckFinding:
    return _finding(
        check_id, "RECESS-THROUGH", "blocker",
        {"fastener_id": fq.id, "recess": fq.recess, "head_plate_mm": _r(t1), "recess_depth_mm": _r(depth),
         "remaining_mm": _r(remaining), "min_remaining_mm": _r(minimum)},
        f"material left under the {fq.recess} >= {minimum:g} mm",
        f"The {fq.recess} of fastener {fq.id!r} cuts through or nearly through the {t1:g} mm head-side plate: "
        "make that plate thicker, use a low head or a pan head with no recess, or put the head on the other side.",
        source=FASTENER_DOC,
    )


def _acrylic_edge(fq: _FastenerReq, clearance_d: float, check_id: str) -> List[CheckFinding]:
    if fq.edge_distance is None:
        return []
    holes: List[Tuple[str, float]] = []
    if fq.head_material == "acrylic":
        holes.append(("head", clearance_d))
    if fq.target_material == "acrylic":
        target_hole = {
            "tapped": fq.size.tap_drill,
            "insert": fq.insert_pilot if fq.insert_pilot is not None else fq.size.insert_pilot_d,
        }.get(fq.target_kind, clearance_d)
        holes.append(("target", target_hole))
    findings: List[CheckFinding] = []
    for side, hole in holes:
        if fq.edge_distance >= ACRYLIC_EDGE_RATIO * hole - BOUNDARY_EPS:
            continue
        findings.append(_finding(
            check_id, "ACRYLIC-EDGE", "blocker",
            {"fastener_id": fq.id, "side": side, "edge_distance_mm": fq.edge_distance, "hole_diameter_mm": hole,
             "min_edge_distance_mm": _r(ACRYLIC_EDGE_RATIO * hole)},
            f"hole centre to edge >= {ACRYLIC_EDGE_RATIO} x hole diameter in acrylic",
            f"The {side}-side hole of fastener {fq.id!r} is {fq.edge_distance:.2f} mm from the acrylic edge: move it "
            f"to at least {ACRYLIC_EDGE_RATIO * hole:.2f} mm.",
            source=K3_DOC,
        ))
    return findings


def _no_length(
    check_id: str, fq: _FastenerReq, t_eff: float, e_min: float, tip: float, hole: Optional[float],
    size: FastenerSize, spec_input: Mapping[str, object],
) -> CheckFinding:
    longest = float(max(size.lengths))
    measured: Dict[str, object] = {
        "fastener_id": fq.id, "thread": size.thread, "t_eff_mm": _r(t_eff), "min_engagement_mm": _r(e_min),
        "tip_clearance_min_mm": tip, "hole_depth_mm": hole, "longest_catalogue_mm": longest,
    }
    through_um, engage_um, tip_um, catalog_um = (
        spec_input["through_thickness"], spec_input["min_engagement"], spec_input["min_tip_clearance"],
        spec_input["catalog_lengths"],
    )
    assert isinstance(through_um, int) and isinstance(engage_um, int) and isinstance(tip_um, int)
    assert isinstance(catalog_um, list)
    shortest = _select_length_um(through_um, None, engage_um, tip_um, catalog_um)
    if shortest is None:
        measured["reason"] = "stack_too_thick"
        action = (f"The clamped stack {t_eff:.2f} mm needs a screw longer than {longest:g} mm: use a counterbore to "
                  "sink the head, a thinner stack, or a larger thread.")
    else:
        need = shortest / UM_PER_MM - t_eff + tip
        measured.update({"reason": "hole_too_shallow", "min_hole_depth_mm": _r(need)})
        action = (f"Deepen the blind hole / pocket of fastener {fq.id!r} to at least {need:.2f} mm, or use a "
                  "heat-set insert or a nut.")
    return _finding(
        check_id, "NO-LENGTH", "blocker", measured,
        "a catalogue length with engagement >= minimum and blind-hole tip clearance >= minimum must exist",
        action, source=FASTENER_DOC,
    )


BEAM_KINDS: Tuple[str, ...] = ("cantilever_load", "snap_hook")
LAYER_ORIENTATIONS: Tuple[str, ...] = ("xy_in_plane", "z_interlayer")
CANTILEVER_KEYS: Tuple[str, ...] = (
    "id", "kind", "process", "length_mm", "width_mm", "tip_force_n", "elastic_modulus_mpa", "yield_strength_mpa",
    "height_mm", "safety_factor", "max_deflection_mm", "layer_orientation", "z_strength_ratio", "z_modulus_ratio",
    "min_process_thickness_mm", "round_step_mm",
)
SNAP_KEYS: Tuple[str, ...] = (
    "id", "kind", "process", "length_mm", "width_mm", "undercut_mm", "elastic_modulus_mpa", "allowable_strain",
    "thickness_mm", "lead_in_angle_deg", "friction_coeff", "layer_orientation", "min_process_thickness_mm",
    "round_step_mm",
)
# 理由: 仕様書 §2-3 (2)・K0-drive と同じ安全率。2.5 を既定、1.5 を下限にする
DEFAULT_BEAM_SF = 2.5
MIN_BEAM_SF = 1.5
# 理由: 仕様書 §2-3 (2)。FDM の Z 方向（レイヤー間）の引張強さは XY の 40〜50 % 程度、弾性率は 80 % 程度に落ちる
DEFAULT_Z_STRENGTH_RATIO = 0.45
DEFAULT_Z_MODULUS_RATIO = 0.80
# 理由: 仕様書 §2-3 (2)。許容たわみの既定値はスパンの 1/100（棚腕・ステーの一般的な目安）
DEFAULT_DEFLECTION_RATIO = 0.01
# 理由: 仕様書 §2-3 (2)。加工方法ごとの最小肉厚。FDM は 0.4 mm ノズルで 4 ウォール、板金は薄板の下限、その他は切削・SLA の目安
DEFAULT_MIN_THICKNESS_MM: Mapping[str, float] = MappingProxyType({"fdm": 1.6, "sheet_metal": 1.0})
DEFAULT_MIN_THICKNESS_OTHER_MM = 1.5
DEFAULT_BEAM_STEP_MM = 0.1
# 理由: 仕様書 §2-3 (2)。スナップフックの許容ひずみの上限（PA など伸びる樹脂でも 15 % を超えると弾性域を外れる）
MAX_SNAP_STRAIN = 0.15
DEFAULT_LEAD_IN_DEG = 30.0
DEFAULT_SNAP_FRICTION = 0.25
DEFAULT_SNAP_MIN_THICKNESS_MM = 1.2
DEFAULT_SNAP_STEP_MM = 0.05
# 理由: 仕様書 §2-3 (2)。押し込み力の分母 1 - μ tan α がこれ以下だと自己ロックに近く、組み立てで噛み込む
SNAP_JAM_MARGIN = 0.05
# 理由: 仕様書 §2-3 (2)。推奨厚さを許容最大厚さの 80 % に置き、ひずみに 20 % のマージンを残す
SNAP_TARGET_RATIO = 0.8
# 理由: 刻み丸めで、割り算の丸め（1e-15 程度）のせいで格子点ちょうどの値が 1 刻みずれるのを防ぐ幅
STEP_SNAP_EPS = 1e-9


def _ceil_step(value: float, step: float) -> float:
    n = math.ceil(value / step - STEP_SNAP_EPS)
    out = round(n * step, 9)
    if out < value - BOUNDARY_EPS:
        out = round((n + 1) * step, 9)
    return out + 0.0


def _floor_step(value: float, step: float) -> float:
    n = math.floor(value / step + STEP_SNAP_EPS)
    out = round(n * step, 9)
    if out > value + BOUNDARY_EPS:
        out = round((n - 1) * step, 9)
    return out + 0.0


def _beam_common(obj: Mapping[str, object], label: str, errors: List[str]) -> Tuple[Optional[str], bool]:
    process = _choice(obj, "process", label, errors, sorted(VALID_PROCESSES))
    orientation = "xy_in_plane"
    if process == "fdm":
        orientation = str(_choice(obj, "layer_orientation", label, errors, LAYER_ORIENTATIONS, "xy_in_plane"))
    elif "layer_orientation" in obj:
        errors.append(f"{label}.layer_orientation: is only used with process 'fdm'")
    return (None if process is None else str(process)), orientation == "z_interlayer"


def _cantilever(obj: Mapping[str, object], label: str, check_id: str, errors: List[str]) -> Tuple[Dict[str, object], List[CheckFinding]]:
    _unknown_keys(obj, CANTILEVER_KEYS, label, errors)
    process, z_layers = _beam_common(obj, label, errors)
    length = _num(obj, "length_mm", label, errors, gt=0.0)
    width = _num(obj, "width_mm", label, errors, gt=0.0)
    force = _num(obj, "tip_force_n", label, errors, gt=0.0)
    modulus = _num(obj, "elastic_modulus_mpa", label, errors, gt=0.0)
    yield_s = _num(obj, "yield_strength_mpa", label, errors, gt=0.0)
    height = _num(obj, "height_mm", label, errors, None, gt=0.0)
    sf = _num(obj, "safety_factor", label, errors, DEFAULT_BEAM_SF, ge=MIN_BEAM_SF)
    max_defl = _num(obj, "max_deflection_mm", label, errors, None, gt=0.0)
    for key in ("z_strength_ratio", "z_modulus_ratio"):
        if key in obj and process != "fdm":
            errors.append(f"{label}.{key}: is only used with process 'fdm'")
    k_sigma = _num(obj, "z_strength_ratio", label, errors, DEFAULT_Z_STRENGTH_RATIO, gt=0.0, le=1.0)
    k_e = _num(obj, "z_modulus_ratio", label, errors, DEFAULT_Z_MODULUS_RATIO, gt=0.0, le=1.0)
    proc_min_default = DEFAULT_MIN_THICKNESS_MM.get(process or "", DEFAULT_MIN_THICKNESS_OTHER_MM)
    h_proc = _num(obj, "min_process_thickness_mm", label, errors, proc_min_default, gt=0.0)
    step = _num(obj, "round_step_mm", label, errors, DEFAULT_BEAM_STEP_MM, gt=0.0)
    if errors:
        return {}, []
    assert None not in (length, width, force, modulus, yield_s, sf, k_sigma, k_e, h_proc, step)
    if not z_layers:
        k_sigma = k_e = 1.0
    sigma_allow = yield_s * k_sigma / sf
    e_eff = modulus * k_e
    delta_allow = max_defl if max_defl is not None else DEFAULT_DEFLECTION_RATIO * length
    h_sigma = math.sqrt(6.0 * force * length / (width * sigma_allow))
    h_delta = (4.0 * force * length ** 3 / (e_eff * width * delta_allow)) ** (1.0 / 3.0)
    if not (math.isfinite(h_sigma) and math.isfinite(h_delta)):
        raise SynthValidationError([f"{label}: non-finite required thickness; check beam dimensions and loads"])
    h_min = max(h_sigma, h_delta, h_proc)
    h_rec = _ceil_step(h_min, step)

    def stress(h: float) -> float:
        return 6.0 * force * length / (width * h * h)

    def deflection(h: float) -> float:
        return 4.0 * force * length ** 3 / (e_eff * width * h ** 3)

    result: Dict[str, object] = {
        "kind": "cantilever_load", "process": process, "layer_orientation": "z_interlayer" if z_layers else "xy_in_plane",
        "sigma_allow_mpa": _r(sigma_allow), "e_eff_mpa": _r(e_eff), "deflection_allow_mm": _r(delta_allow),
        "h_sigma_mm": _r(h_sigma), "h_delta_mm": _r(h_delta), "h_process_min_mm": h_proc, "h_min_exact_mm": _r(h_min),
        "h_recommended_mm": h_rec, "stress_at_recommended_mpa": _r(stress(h_rec)),
        "deflection_at_recommended_mm": _r(deflection(h_rec)), "height_mm": height,
    }
    findings: List[CheckFinding] = []
    beam_id = str(obj.get("id"))
    if height is not None:
        result.update({"stress_at_height_mpa": _r(stress(height)), "deflection_at_height_mm": _r(deflection(height))})
        if height < h_min - BOUNDARY_EPS:
            findings.append(_finding(
                check_id, "BEAM-INSUFFICIENT", "blocker",
                {"beam_id": beam_id, "height_mm": height, "h_min_exact_mm": _r(h_min), "h_sigma_mm": _r(h_sigma),
                 "h_delta_mm": _r(h_delta), "h_process_min_mm": h_proc},
                "section height >= max(strength height, deflection height, process minimum)",
                f"Make beam {beam_id!r} at least {h_rec:g} mm thick, shorten it, or widen it.",
                source=BEAM_CARD_SOURCE,
            ))
    if z_layers:
        findings.append(_finding(
            check_id, "FDM-Z-TENSION", "advisory",
            {"beam_id": beam_id, "z_strength_ratio": k_sigma, "z_modulus_ratio": k_e},
            "FDM bending stress should run along the layers (xy_in_plane)",
            f"Beam {beam_id!r} bends across the FDM layers: the size already uses the reduced strength, but "
            "printing it on its side (load along the layers) is stronger.",
            source=BEAM_CARD_SOURCE,
        ))
    return result, findings


def _snap_hook(obj: Mapping[str, object], label: str, check_id: str, errors: List[str]) -> Tuple[Dict[str, object], List[CheckFinding]]:
    _unknown_keys(obj, SNAP_KEYS, label, errors)
    process, z_layers = _beam_common(obj, label, errors)
    length = _num(obj, "length_mm", label, errors, gt=0.0)
    width = _num(obj, "width_mm", label, errors, gt=0.0)
    undercut = _num(obj, "undercut_mm", label, errors, gt=0.0)
    modulus = _num(obj, "elastic_modulus_mpa", label, errors, gt=0.0)
    strain = _num(obj, "allowable_strain", label, errors, gt=0.0, le=MAX_SNAP_STRAIN)
    thickness = _num(obj, "thickness_mm", label, errors, None, gt=0.0)
    angle = _num(obj, "lead_in_angle_deg", label, errors, DEFAULT_LEAD_IN_DEG, gt=5.0, lt=80.0)
    mu = _num(obj, "friction_coeff", label, errors, DEFAULT_SNAP_FRICTION, ge=0.0, le=1.0)
    h_proc = _num(obj, "min_process_thickness_mm", label, errors, DEFAULT_SNAP_MIN_THICKNESS_MM, gt=0.0)
    step = _num(obj, "round_step_mm", label, errors, DEFAULT_SNAP_STEP_MM, gt=0.0)
    if errors:
        return {}, []
    assert None not in (length, width, undercut, modulus, strain, angle, mu, h_proc, step)
    beam_id = str(obj.get("id"))
    h_max = 2.0 * strain * length ** 2 / (3.0 * undercut)
    jam = 1.0 - mu * math.tan(math.radians(angle))

    def strain_at(h: float) -> float:
        return 3.0 * h * undercut / (2.0 * length ** 2)

    def length_min(h: float) -> float:
        return math.sqrt(3.0 * h * undercut / (2.0 * strain))

    result: Dict[str, object] = {
        "kind": "snap_hook", "process": process, "layer_orientation": "z_interlayer" if z_layers else "xy_in_plane",
        "h_max_strain_mm": _r(h_max), "h_process_min_mm": h_proc, "jam_margin": _r(jam), "thickness_mm": thickness,
        "h_recommended_mm": None,
    }
    findings: List[CheckFinding] = []
    if z_layers:
        findings.append(_finding(
            check_id, "SNAP-FDM-Z-FORBIDDEN", "blocker",
            {"beam_id": beam_id, "layer_orientation": "z_interlayer"},
            "an FDM snap hook must bend along the layers (z_interlayer is not allowed)",
            f"Re-orient snap hook {beam_id!r} so that its arm lies in the print plane; across the layers it "
            "delaminates on the first assembly.",
        ))
    if jam <= SNAP_JAM_MARGIN + BOUNDARY_EPS:
        findings.append(_finding(
            check_id, "SNAP-JAM", "blocker",
            {"beam_id": beam_id, "lead_in_angle_deg": angle, "friction_coeff": mu, "jam_margin": _r(jam)},
            f"1 - mu tan(lead-in angle) > {SNAP_JAM_MARGIN}",
            f"Snap hook {beam_id!r} self-locks during insertion: reduce the lead-in angle or the friction.",
        ))
    spec_h = max(thickness, h_proc) if thickness is not None else h_proc
    if h_max < h_proc - BOUNDARY_EPS or (thickness is not None and thickness > h_max + BOUNDARY_EPS):
        findings.append(_finding(
            check_id, "SNAP-OVERSTRAIN", "blocker",
            {"beam_id": beam_id, "h_max_strain_mm": _r(h_max), "thickness_mm": thickness, "h_process_min_mm": h_proc,
             "min_arm_length_mm": _r(length_min(spec_h)), "strain_at_thickness": _r(strain_at(spec_h))},
            "snap hook thickness <= 2 e L^2 / (3 y)",
            f"Lengthen the arm of snap hook {beam_id!r} to at least {length_min(spec_h):.2f} mm, reduce the "
            "undercut, or use a material with a larger allowable strain.",
        ))
    if thickness is not None and thickness < h_proc - BOUNDARY_EPS:
        findings.append(_finding(
            check_id, "SNAP-THIN", "blocker",
            {"beam_id": beam_id, "thickness_mm": thickness, "h_process_min_mm": h_proc},
            f"snap hook thickness >= process minimum ({h_proc:g} mm)",
            f"Snap hook {beam_id!r} is thinner than the process can build reliably: thicken it to at least "
            f"{h_proc:g} mm and lengthen the arm to keep the strain.",
        ))
    if h_proc <= h_max + BOUNDARY_EPS:
        target = min(h_max, max(h_proc, SNAP_TARGET_RATIO * h_max))
        h_rec = _floor_step(target, step)
        if h_rec < h_proc - BOUNDARY_EPS:
            # 理由: 仕様書 §2-3 (2) は区間 [h_proc, h_max] に格子点が無いときだけ中点を使う。切り捨てが h_proc を割っても、h_proc の切り上げが h_max 以下なら格子点がある
            h_rec = _ceil_step(h_proc, step)
            if h_rec > h_max + BOUNDARY_EPS:
                h_rec = 0.5 * (h_proc + h_max)
        result.update({"h_recommended_mm": _r(h_rec), "strain_at_recommended": _r(strain_at(h_rec))})
    if thickness is not None:
        result["strain_at_thickness"] = _r(strain_at(thickness))
    return result, findings


def _fastener_beam_tool(request: Mapping[str, object], context: SynthContext) -> SynthToolResult:
    check_id = FREE_SYNTH_TOOLS["fastener_beam"]
    errors: List[str] = []
    req = _as_obj(request, "fastener_beam", errors)
    _raise_if(errors)
    assert req is not None
    _unknown_keys(req, ("fasteners", "beams"), "fastener_beam", errors)
    has_f = req.get("fasteners") not in (None, [])
    has_b = req.get("beams") not in (None, [])
    if not has_f and not has_b:
        errors.append("fastener_beam: give at least one of 'fasteners' or 'beams'")
    _raise_if(errors)
    values, _ = _doc_values(context.params_doc)
    items = _doc_items(context.params_doc)
    gaps = dict(context.upstream_gaps)
    parsed: List[_FastenerReq] = []
    if has_f:
        entries = _as_list(req["fasteners"], "fastener_beam.fasteners", errors, min_len=1)
        seen: Set[str] = set()
        prefixes: Set[str] = set()
        for i, entry in enumerate(entries or []):
            fq = _parse_fastener(entry, f"fastener_beam.fasteners[{i}]", values, items, seen, errors, gaps)
            if fq is None:
                continue
            parsed.append(fq)
            if fq.param_prefix is not None:
                if fq.param_prefix in prefixes:
                    errors.append(f"fastener_beam.fasteners[{i}].param_prefix: {fq.param_prefix!r} is used twice")
                prefixes.add(fq.param_prefix)
    beam_entries: List[Tuple[str, Dict[str, object]]] = []
    if has_b:
        entries = _as_list(req["beams"], "fastener_beam.beams", errors, min_len=1)
        seen_beams: Set[str] = set()
        for i, entry in enumerate(entries or []):
            label = f"fastener_beam.beams[{i}]"
            obj = _as_obj(entry, label, errors)
            if obj is None:
                continue
            bid = _text(obj, "id", label, errors, required=True)
            if bid is not None:
                if bid in seen_beams:
                    errors.append(f"{label}.id: duplicate beam id {bid!r}")
                seen_beams.add(bid)
            _choice(obj, "kind", label, errors, BEAM_KINDS)
            beam_entries.append((label, obj))
    _raise_if(errors)

    findings: List[CheckFinding] = []
    patch = _empty_patch()
    patch_params = patch["params"]
    assert isinstance(patch_params, dict)
    fastener_results: List[Dict[str, object]] = []
    for fq in parsed:
        entry_result, entry_findings, entry_patch = _size_fastener(fq, values, check_id)
        fastener_results.append(entry_result)
        findings.extend(entry_findings)
        if entry_patch is not None:
            key, item = entry_patch
            patch_params[key] = item
    beam_results: List[Dict[str, object]] = []
    for label, obj in beam_entries:
        runner = _cantilever if obj["kind"] == "cantilever_load" else _snap_hook
        beam_result, beam_findings = runner(obj, label, check_id, errors)
        _raise_if(errors)
        beam_result = {"id": obj["id"], **beam_result}
        beam_results.append(beam_result)
        findings.extend(beam_findings)
    result = {"fasteners": fastener_results, "beams": beam_results}
    return SynthToolResult("fastener_beam", result, tuple(findings), patch)


def register_core_synth_solvers() -> Tuple[SynthSolverSpec, ...]:
    return (
        register_synth_solver("tolerance", FREE_SYNTH_TOOLS["tolerance"], "free", _tolerance_tool),
        register_synth_solver("fastener_beam", FREE_SYNTH_TOOLS["fastener_beam"], "free", _fastener_beam_tool),
    )


def build_synthesis_envelope(
    version: str,
    tier_evaluated: str,
    requested_tools: Sequence[str],
    findings: Sequence[CheckFinding],
    *,
    core_results: Optional[Mapping[str, object]] = None,
    pro_results: Optional[Mapping[str, object]] = None,
    pro_status: str = "not_requested",
    params_patch: Optional[Mapping[str, object]] = None,
) -> Dict[str, object]:
    if isinstance(requested_tools, str) or any(t not in _TOOL_CHECK_IDS for t in requested_tools):
        raise ValueError(f"requested_tools must be a sequence of {list(SYNTH_TOOL_ORDER)}")
    if pro_status not in PRO_STATUS_VALUES:
        raise ValueError(f"pro_status must be one of {list(PRO_STATUS_VALUES)}, got {pro_status!r}")
    evaluated = [_TOOL_CHECK_IDS[t] for t in SYNTH_TOOL_ORDER if t in set(requested_tools)]
    for finding in findings:
        if not isinstance(finding, CheckFinding) or finding.id.split("-", 1)[0] not in evaluated:
            raise ValueError(f"finding {getattr(finding, 'id', finding)!r} does not belong to the requested tools")
    report = assemble_checks_report(version, findings, evaluated, tier_evaluated=tier_evaluated)
    core: Dict[str, object] = {tool: None for tool in FREE_SYNTH_TOOLS}
    core.update(dict(core_results or {}))
    pro: Dict[str, object] = {"status": pro_status, **{tool: None for tool in PRO_SYNTH_TOOLS}}
    pro.update({k: v for k, v in dict(pro_results or {}).items() if k != "status"})
    patch = _empty_patch()
    if params_patch is not None:
        patch.update(copy.deepcopy(dict(params_patch)))
    return {
        "schema_version": report["schema_version"],
        "version": report["version"],
        "tier_evaluated": report["tier_evaluated"],
        "gate_passed": report["gate_passed"],
        "evaluated_checks": report["evaluated_checks"],
        "summary": report["summary"],
        "core_results": core,
        "pro_results": pro,
        "params_patch": patch,
        "findings": report["findings"],
    }


def _pro_unverified(tool: str) -> CheckFinding:
    check_id = PRO_SYNTH_TOOLS[tool]
    return CheckFinding(
        id=check_id,
        severity="unverified",
        parts=(),
        measured={"reason": "pro_tier_required", "tool": tool},
        rule={"source": SPEC_Y1_SOURCE, "limit": f"Pro tier required for {tool} synthesis"},
        suggested_action="Run with --tier pro when mnx_pro is installed.",
    )


def _resolve_tier(tier: str) -> str:
    if tier not in TIER_CHOICES:
        raise SynthValidationError([f"tier: must be one of {list(TIER_CHOICES)}, got {tier!r}"])
    has_pro = any(spec.tier == "pro" for spec in _SYNTH_REGISTRY.values())
    if tier == "auto":
        return "pro" if has_pro else "free"
    if tier == "pro" and not has_pro:
        raise SynthTierError("tier 'pro' needs mnx_pro (register_pro_synth_solvers) but no Pro solver is registered")
    return tier


def _merge_bundle_patch(
    combined: Dict[str, object], owners: Dict[Tuple[str, str], str], tool: str, patch: Mapping[str, object]
) -> None:
    errors: List[str] = []
    for section in ("fab", "params"):
        target = combined[section]
        other = combined["params" if section == "fab" else "fab"]
        source = patch[section]
        assert isinstance(target, dict) and isinstance(other, dict) and isinstance(source, dict)
        for key, item in source.items():
            if key in other:
                errors.append(f"bundle: {tool} writes {key!r} to {section} but {owners[('key', key)]} wrote it to "
                              f"{'params' if section == 'fab' else 'fab'}")
            elif key in target and target[key] != item:
                errors.append(f"bundle: {tool} and {owners[('key', key)]} give {key!r} different definitions")
    stacks = combined["tolerance_stacks"]
    assert isinstance(stacks, list)
    by_id = {s["id"]: s for s in stacks}
    patch_stacks = patch["tolerance_stacks"]
    assert isinstance(patch_stacks, list)
    for stack in patch_stacks:
        if stack["id"] in by_id and by_id[stack["id"]] != stack:
            errors.append(f"bundle: {tool} and {owners[('stack', stack['id'])]} give stack {stack['id']!r} different "
                          "definitions")
    _raise_if(errors)
    for section in ("fab", "params"):
        target = combined[section]
        source = patch[section]
        assert isinstance(target, dict) and isinstance(source, dict)
        for key, item in source.items():
            if key not in target:
                target[key] = copy.deepcopy(item)
                owners[("key", key)] = tool
    for stack in patch_stacks:
        if stack["id"] not in by_id:
            stacks.append(copy.deepcopy(stack))
            owners[("stack", stack["id"])] = tool


def run_synthesis_bundle(
    request: Mapping[str, object],
    *,
    base_params_doc: Optional[Mapping[str, object]] = None,
    tier: str = "auto",
    parent_params_doc: Optional[Mapping[str, object]] = None,
    mnx_home: Optional[Path] = None,
) -> Dict[str, object]:
    register_core_synth_solvers()
    errors: List[str] = []
    req = _as_obj(request, "request", errors)
    _raise_if(errors)
    assert req is not None
    _unknown_keys(req, SYNTH_TOOL_ORDER, "request", errors)
    requested = [t for t in SYNTH_TOOL_ORDER if req.get(t) is not None]
    if not requested:
        errors.append(f"request: give at least one of {list(SYNTH_TOOL_ORDER)}")
    _raise_if(errors)
    resolved = _resolve_tier(tier)
    if base_params_doc is not None:
        base_errors = validate_params_doc(base_params_doc)
        if base_errors:
            raise SynthValidationError([f"base params: {e}" for e in base_errors])
        working: Dict[str, object] = copy.deepcopy(dict(base_params_doc))
        skeleton = False
    else:
        working = {"schema_version": SCHEMA_VERSION, "version": DEFAULT_VERSION, "parents": [], "fab": {},
                   "params": {}, "tolerance_stacks": []}
        skeleton = True
    version = str(working["version"])
    assert VERSION_RE.match(version)

    combined = _empty_patch()
    owners: Dict[Tuple[str, str], str] = {}
    findings: List[CheckFinding] = []
    core: Dict[str, object] = {}
    pro: Dict[str, object] = {}
    ran_pro = skipped_pro = any_blocker = False
    gaps: Dict[str, str] = {}
    for tool in BUNDLE_EXECUTION_ORDER:
        section = req.get(tool)
        if section is None:
            continue
        if tool == "shop_limits" and isinstance(section, Mapping):
            keys = shop_limit_keys(section.get("process"), section.get("param_prefix", ""))
            if keys:
                gaps.update(dict.fromkeys(keys - _doc_items(working).keys(), tool))
        if tool in PRO_SYNTH_TOOLS and resolved == "free":
            findings.append(_pro_unverified(tool))
            skipped_pro = True
            continue
        spec = _SYNTH_REGISTRY.get(tool)
        if spec is None:
            raise SynthTierError(f"no solver is registered for {tool!r} (install mnx_pro for Pro tools)")
        context = SynthContext(params_doc=working, tier=resolved, skeleton=skeleton, mnx_home=mnx_home,
                               upstream_gaps=tuple(sorted(gaps.items())))
        try:
            outcome = spec.fn(section, context)
        except ArithmeticError as exc:
            raise SynthValidationError([f"{tool}: input outside the numeric range ({exc})"]) from None
        if not isinstance(outcome, SynthToolResult) or outcome.tool_id != tool:
            raise TypeError(f"solver for {tool!r} must return SynthToolResult for that tool")
        findings.extend(outcome.findings)
        (core if tool in FREE_SYNTH_TOOLS else pro)[tool] = dict(outcome.result)
        ran_pro = ran_pro or tool in PRO_SYNTH_TOOLS
        shaped = _check_patch_shape(outcome.params_patch)
        blocked = any(f.severity == "blocker" for f in outcome.findings)
        any_blocker = any_blocker or blocked
        if tool == "tolerance":
            parameters = section.get("parameters", {})
            gaps.update(dict.fromkeys(parameters.keys() - _doc_items(working).keys(), tool))
            for loop in section.get("loops") or ():
                if "target_param" in loop:
                    gaps[loop["target_param"]] = tool
        if not blocked and (shaped["fab"] or shaped["params"] or shaped["tolerance_stacks"]):
            _merge_bundle_patch(combined, owners, tool, shaped)
            merged = _merge_patch(working, shaped)
            fab_patch, params_patch = shaped["fab"], shaped["params"]
            assert isinstance(fab_patch, dict) and isinstance(params_patch, dict)
            _verify_merged(merged, shaped, parent_doc=parent_params_doc, allow_empty_params=skeleton,
                           k7_scope=frozenset(f"param:{k}" for k in (*fab_patch, *params_patch)))
            working = merged
            for name in (*fab_patch, *params_patch):
                gaps.pop(name, None)
    # 理由: 途中の確認はパッチ自身の項目だけなので、Blocker が無いときは最後にパッチ全体を K7 の全件で見る。apply_params_patch で拒否されるパッチを gate_passed true で返さないため（仕様書 §1-1 の 3・§2-1 (5)）。parent_params_doc を渡されたときは、パッチが空でも版のつながり（K7-parent）を見る
    if not any_blocker and (combined["fab"] or combined["params"] or combined["tolerance_stacks"]
                            or parent_params_doc is not None):
        _verify_merged(working, combined, parent_doc=parent_params_doc, allow_empty_params=skeleton)
    if ran_pro and resolved == "pro":
        pro_status = "evaluated"
    elif skipped_pro:
        pro_status = "unverified_tier_free"
    else:
        pro_status = "not_requested"
    return build_synthesis_envelope(
        version, resolved, requested, findings, core_results=core, pro_results=pro, pro_status=pro_status,
        params_patch=combined,
    )


def solve_tolerance_and_dof(
    request: Mapping[str, object], *, base_params_doc: Optional[Mapping[str, object]] = None
) -> Dict[str, object]:
    return run_synthesis_bundle({"tolerance": request}, base_params_doc=base_params_doc, tier="free")


def size_fastener_and_beam(
    request: Mapping[str, object], *, base_params_doc: Optional[Mapping[str, object]] = None
) -> Dict[str, object]:
    return run_synthesis_bundle({"fastener_beam": request}, base_params_doc=base_params_doc, tier="free")
