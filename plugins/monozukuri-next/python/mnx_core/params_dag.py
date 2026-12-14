from __future__ import annotations

import copy
import heapq
import json
import math
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from .safe_expr import (
    IDENTIFIER_RE,
    CompiledExpr,
    ExprError,
    compile_expr,
    evaluate_expr,
    is_finite_real,
    is_reserved_identifier,
)

WINDOWS_RESERVED_STEMS: FrozenSet[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)

VALID_PROCESSES: FrozenSet[str] = frozenset(
    {"fdm", "sla", "sls", "laser", "cnc_2d", "cnc_mill", "cnc_turn", "sheet_metal"}
)
PROCESSES_3D: FrozenSet[str] = frozenset({"fdm", "sla", "sls", "cnc_mill", "cnc_turn"})

VALID_UNITS: FrozenSet[str] = frozenset(
    {
        "mm", "mm2", "mm3", "mm4",
        "deg", "rad", "s", "Hz", "rpm", "rad_per_s",
        "mm_per_s", "mm_per_s2",
        "g", "kg", "g_per_cm3", "kg_per_m3", "kg_mm2",
        "N", "N_mm", "N_m", "N_per_mm", "Pa", "kPa", "MPa",
        "L_per_min", "mm3_per_s", "m3_per_h",
        "C", "K", "1_per_K", "W", "K_per_W", "W_per_m_K", "W_per_m2_K",
        "V", "A", "pct", "ratio", "count",
    }
)

STATUS_VALUES: Tuple[str, ...] = (
    "measured", "supplier", "standard", "guideline", "calculated", "provisional", "initial",
)
FAB_STATUSES: FrozenSet[str] = frozenset({"measured", "supplier", "standard", "guideline", "initial"})
EXPR_STATUSES: FrozenSet[str] = frozenset({"calculated"})
SOURCE_REQUIRED_STATUSES: FrozenSet[str] = frozenset({"measured", "supplier"})
UNCERTAIN_STATUSES: FrozenSet[str] = frozenset({"initial", "provisional"})
LIBRARY_KINDS: FrozenSet[str] = frozenset({"machines", "materials", "parts", "suppliers"})

SCHEMA_VERSION = 1
VERSION_RE = re.compile(r"^v[0-9]{2,3}(?:[a-z0-9_-]{0,28})?\Z")
LIBRARY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
# 理由: 共同編集 Step 2 までは複数親の合流を扱わないため、v0.1.0 では親を 1 つまでに制限する（04 の 36）
MAX_PARENTS = 1
# 理由: 無理数を含む上流を JSON に小数 6 桁程度で記録した丸め差を吸収し、1e-3 mm の実設計変更は確実に捕まえる幅（仕様書 §2-2 (3)）
STALE_ABS_TOL = 1e-6
STALE_REL_TOL = 1e-6
PARENT_SAME_VALUE_TOL = 1e-6
VERIFIED_WITH_DIGITS = 9
# 理由: 公差連鎖の合否で 2 進浮動小数の和の丸め（1e-12 mm 程度）だけを吸収する幅。加工の分解能 1e-3 mm より十分小さい
STACK_COMPARE_EPS = 1e-9

TOP_KEYS: FrozenSet[str] = frozenset(
    {"schema_version", "version", "parents", "fab", "params", "tolerance_stacks"}
)
TOP_REQUIRED: FrozenSet[str] = TOP_KEYS - {"tolerance_stacks"}
COMMON_REQUIRED: Tuple[str, ...] = ("unit", "status", "basis", "label")
COMMON_OPTIONAL: FrozenSet[str] = frozenset({"label_ja", "critical_fit", "tolerance", "source_ref"})
_COMMON_KEYS: FrozenSet[str] = frozenset(COMMON_REQUIRED) | COMMON_OPTIONAL
FAB_KEYS: FrozenSet[str] = _COMMON_KEYS | {"value"}
FIXED_KEYS: FrozenSet[str] = _COMMON_KEYS | {"value", "depends", "verified_with", "decoupled_from"}
EXPR_KEYS: FrozenSet[str] = _COMMON_KEYS | {"expr"}
SOURCE_REF_KEYS: FrozenSet[str] = frozenset(
    {
        "library_kind", "library_id", "citation", "url", "version_or_year",
        "recorded_at", "instrument", "sample_count", "conditions",
    }
)
STACK_KEYS: FrozenSet[str] = frozenset({"id", "label", "terms", "min_req", "max_allow", "basis"})
STACK_REQUIRED: Tuple[str, ...] = ("id", "label", "terms", "basis")
TERM_KEYS: FrozenSet[str] = frozenset({"param", "sign", "scale"})

K7_RULE_SOURCE = "monozukuri-next-audit/references/checks-k0-k12.md#K7"


def is_windows_reserved_stem(stem: str) -> bool:
    return stem.lower() in WINDOWS_RESERVED_STEMS


class ParamsError(ValueError):
    pass


class ParamsValidationError(ParamsError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: Tuple[str, ...] = tuple(errors)
        super().__init__("; ".join(self.errors))


class ParamsCycleError(ParamsError):
    def __init__(self, cycle_path: Sequence[str]) -> None:
        self.cycle_path: Tuple[str, ...] = tuple(cycle_path)
        super().__init__("dependency cycle: " + " -> ".join(self.cycle_path))


class ParamsEvalError(ParamsError):
    pass


@dataclass(frozen=True)
class CheckFinding:
    id: str
    severity: str
    parts: Tuple[str, ...]
    measured: Mapping[str, object]
    rule: Mapping[str, str]
    suggested_action: str
    location_mm: Optional[Tuple[float, float, float]] = None
    auto_section: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "severity": self.severity,
            "parts": list(self.parts),
            "location_mm": list(self.location_mm) if self.location_mm is not None else None,
            "measured": dict(self.measured),
            "rule": dict(self.rule),
            "suggested_action": self.suggested_action,
            "auto_section": self.auto_section,
        }


def _is_nonempty_str(value: object) -> bool:
    return type(value) is str and value.strip() != ""


def _is_valid_date(value: object) -> bool:
    if type(value) is not str or not DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _validate_key(section: str, key: object, errors: List[str]) -> bool:
    if type(key) is not str or not IDENTIFIER_RE.match(key):
        errors.append(f"{section}.{key}: key must match {IDENTIFIER_RE.pattern}")
        return False
    if is_reserved_identifier(key):
        errors.append(f"{section}.{key}: key is reserved (Python keyword, 'pi', or a function name)")
        return False
    return True


def _validate_tolerance(
    label: str, tol: object, *, fixed_value: Optional[object], errors: List[str]
) -> None:
    if not isinstance(tol, dict):
        errors.append(f"{label}: must be an object")
        return
    kind = tol.get("kind")
    if kind == "sym":
        allowed, required = {"kind", "tol"}, ("tol",)
    elif kind == "asym":
        allowed, required = {"kind", "lower", "upper", "code"}, ("lower", "upper")
    elif kind == "bounds":
        allowed, required = {"kind", "min", "max"}, ("min", "max")
    else:
        errors.append(f"{label}.kind: must be one of ['asym', 'bounds', 'sym']")
        return
    unknown = sorted(set(tol) - allowed, key=str)
    if unknown:
        errors.append(f"{label}: unknown keys {unknown}")
    bad = [k for k in required if not is_finite_real(tol.get(k))]
    if bad:
        errors.append(f"{label}: {bad} must be finite numbers")
        return
    if kind == "sym":
        if tol["tol"] < 0:
            errors.append(f"{label}.tol: must be >= 0")
    elif kind == "asym":
        if tol["lower"] > tol["upper"]:
            errors.append(f"{label}: lower must be <= upper")
        if "code" in tol and not _is_nonempty_str(tol["code"]):
            errors.append(f"{label}.code: must be a non-empty string")
    elif fixed_value is None:
        errors.append(f"{label}: 'bounds' is only allowed on fixed values (not on expr items)")
    elif tol["min"] > tol["max"]:
        errors.append(f"{label}: min must be <= max")
    elif is_finite_real(fixed_value) and not (tol["min"] <= fixed_value <= tol["max"]):
        errors.append(f"{label}: value must lie within [min, max]")


def _validate_source_ref(label: str, ref: object, errors: List[str]) -> None:
    if not isinstance(ref, dict):
        errors.append(f"{label}: must be an object")
        return
    unknown = sorted(set(ref) - SOURCE_REF_KEYS, key=str)
    if unknown:
        errors.append(f"{label}: unknown keys {unknown}")
    if not _is_nonempty_str(ref.get("citation")):
        errors.append(f"{label}.citation: must be a non-empty string")
    if "library_kind" in ref and not (type(ref["library_kind"]) is str and ref["library_kind"] in LIBRARY_KINDS):
        errors.append(f"{label}.library_kind: must be one of {sorted(LIBRARY_KINDS)}")
    if "library_id" in ref and not (
        type(ref["library_id"]) is str
        and LIBRARY_ID_RE.match(ref["library_id"])
        and not is_windows_reserved_stem(ref["library_id"])
    ):
        errors.append(f"{label}.library_id: must match {LIBRARY_ID_RE.pattern} and not be a Windows reserved name")
    if "recorded_at" in ref and not _is_valid_date(ref["recorded_at"]):
        errors.append(f"{label}.recorded_at: must be a real date YYYY-MM-DD")
    for key in ("url", "instrument", "conditions"):
        if key in ref and not _is_nonempty_str(ref[key]):
            errors.append(f"{label}.{key}: must be a non-empty string")
    if "version_or_year" in ref and not (
        _is_nonempty_str(ref["version_or_year"]) or type(ref["version_or_year"]) is int
    ):
        errors.append(f"{label}.version_or_year: must be a non-empty string or an integer year")
    if "sample_count" in ref and not (type(ref["sample_count"]) is int and ref["sample_count"] >= 1):
        errors.append(f"{label}.sample_count: must be an integer >= 1")


def _validate_item(
    section: str, key: str, item: object, all_keys: Set[str], errors: List[str]
) -> None:
    label = f"{section}.{key}"
    if not isinstance(item, dict):
        errors.append(f"{label}: must be an object")
        return
    has_value = "value" in item
    has_expr = "expr" in item
    if section == "fab":
        allowed, statuses, kind_name = FAB_KEYS, FAB_STATUSES, "a fab item"
        if not has_value:
            errors.append(f"{label}: 'value' is required")
    elif has_value and has_expr:
        errors.append(f"{label}: 'value' and 'expr' are mutually exclusive")
        return
    elif not has_value and not has_expr:
        errors.append(f"{label}: needs either 'value' or 'expr'")
        return
    elif has_expr:
        allowed, statuses, kind_name = EXPR_KEYS, EXPR_STATUSES, "an expr item"
    else:
        allowed, statuses, kind_name = FIXED_KEYS, frozenset(STATUS_VALUES), "a fixed item"

    for extra in sorted(set(item) - allowed, key=str):
        if extra in FIXED_KEYS | EXPR_KEYS:
            hint = " (dependencies are read from expr)" if extra == "depends" and has_expr else ""
            errors.append(f"{label}: '{extra}' is not allowed on {kind_name}{hint}")
        else:
            errors.append(f"{label}: unknown key '{extra}'")
    for req in COMMON_REQUIRED:
        if req not in item:
            errors.append(f"{label}: '{req}' is required")

    if "unit" in item and not (type(item["unit"]) is str and item["unit"] in VALID_UNITS):
        errors.append(f"{label}.unit: {item['unit']!r} is not a valid unit")
    if "status" in item:
        status = item["status"]
        if not (type(status) is str and status in statuses):
            hint = " (use 'initial' or 'guideline')" if status == "rule_of_thumb" else ""
            errors.append(f"{label}.status: {status!r} is not allowed on {kind_name}{hint}")
    for text_key in ("basis", "label"):
        if text_key in item and not _is_nonempty_str(item[text_key]):
            errors.append(f"{label}.{text_key}: must be a non-empty string")
    if "label_ja" in item and not _is_nonempty_str(item["label_ja"]):
        errors.append(f"{label}.label_ja: must be a non-empty string")
    if "critical_fit" in item and type(item["critical_fit"]) is not bool:
        errors.append(f"{label}.critical_fit: must be true or false")
    if has_value and not is_finite_real(item["value"]):
        errors.append(f"{label}.value: must be a finite number (booleans are not numbers)")
    if "tolerance" in item:
        _validate_tolerance(
            f"{label}.tolerance",
            item["tolerance"],
            fixed_value=item.get("value") if has_value else None,
            errors=errors,
        )
    if "source_ref" in item:
        _validate_source_ref(f"{label}.source_ref", item["source_ref"], errors)
    elif section == "fab" and type(item.get("status")) is str and item["status"] in SOURCE_REQUIRED_STATUSES:
        errors.append(f"{label}: 'source_ref' is required when status is {item.get('status')!r}")

    if section == "params" and has_expr:
        expr = item["expr"]
        if not _is_nonempty_str(expr):
            errors.append(f"{label}.expr: must be a non-empty string")
            return
        try:
            compiled = compile_expr(expr, allow_tables=False)
        except ExprError as exc:
            errors.append(f"{label}.expr: {exc}")
            return
        undefined = sorted(compiled.refs - all_keys)
        if undefined:
            errors.append(f"{label}.expr: undefined names {undefined}")
        return
    if section == "params":
        _validate_fixed_links(label, key, item, all_keys, errors)


def _validate_fixed_links(
    label: str, key: str, item: Mapping[str, object], all_keys: Set[str], errors: List[str]
) -> None:
    deps_raw = item.get("depends", [])
    deps: List[str] = []
    if not isinstance(deps_raw, list) or any(type(d) is not str for d in deps_raw):
        errors.append(f"{label}.depends: must be a list of parameter names")
    elif len(set(deps_raw)) != len(deps_raw):
        errors.append(f"{label}.depends: duplicate names")
    elif key in deps_raw:
        errors.append(f"{label}.depends: an item cannot depend on itself")
    else:
        deps = list(deps_raw)
        undefined = sorted(set(deps) - all_keys)
        if undefined:
            errors.append(f"{label}.depends: undefined names {undefined}")
    if not deps:
        if "verified_with" in item and not (isinstance(deps_raw, list) and deps_raw):
            errors.append(f"{label}.verified_with: only allowed together with a non-empty 'depends'")
    elif "verified_with" not in item:
        errors.append(
            f"{label}.verified_with: required when 'depends' is set (record the upstream values you checked)"
        )
    else:
        vw = item["verified_with"]
        if not isinstance(vw, dict):
            errors.append(f"{label}.verified_with: must be an object")
        else:
            if set(vw) != set(deps):
                errors.append(f"{label}.verified_with: keys must equal 'depends' {sorted(deps)}")
            bad = sorted(k for k, v in vw.items() if not is_finite_real(v))
            if bad:
                errors.append(f"{label}.verified_with: values for {bad} must be finite numbers")
    if "decoupled_from" in item:
        dec = item["decoupled_from"]
        if (
            not isinstance(dec, list)
            or not dec
            or any(type(d) is not str or not IDENTIFIER_RE.match(d) for d in dec)
        ):
            errors.append(f"{label}.decoupled_from: must be a non-empty list of parameter names")
        elif len(set(dec)) != len(dec) or key in dec:
            errors.append(f"{label}.decoupled_from: duplicate names or self reference")
        elif set(dec) & set(deps):
            errors.append(f"{label}.decoupled_from: names also listed in 'depends'")


def _validate_stacks(doc: Mapping[str, object], items: Mapping[str, object], errors: List[str]) -> None:
    stacks = doc.get("tolerance_stacks", [])
    if not isinstance(stacks, list):
        errors.append("tolerance_stacks: must be a list")
        return
    seen_ids: Set[str] = set()
    for i, stack in enumerate(stacks):
        label = f"tolerance_stacks[{i}]"
        if not isinstance(stack, dict):
            errors.append(f"{label}: must be an object")
            continue
        unknown = sorted(set(stack) - STACK_KEYS, key=str)
        if unknown:
            errors.append(f"{label}: unknown keys {unknown}")
        missing = [k for k in STACK_REQUIRED if k not in stack]
        if missing:
            errors.append(f"{label}: missing keys {missing}")
        sid = stack.get("id")
        if "id" in stack:
            if type(sid) is not str or not IDENTIFIER_RE.match(sid):
                errors.append(f"{label}.id: must match {IDENTIFIER_RE.pattern}")
            elif sid in seen_ids:
                errors.append(f"{label}.id: duplicate stack id {sid!r}")
            else:
                seen_ids.add(sid)
        for text_key in ("label", "basis"):
            if text_key in stack and not _is_nonempty_str(stack[text_key]):
                errors.append(f"{label}.{text_key}: must be a non-empty string")
        bounds = {k: stack.get(k) for k in ("min_req", "max_allow")}
        for k, v in bounds.items():
            if v is not None and not is_finite_real(v):
                errors.append(f"{label}.{k}: must be a finite number or null")
        if bounds["min_req"] is None and bounds["max_allow"] is None:
            errors.append(f"{label}: at least one of min_req / max_allow is required")
        elif (
            is_finite_real(bounds["min_req"])
            and is_finite_real(bounds["max_allow"])
            and bounds["min_req"] > bounds["max_allow"]
        ):
            errors.append(f"{label}: min_req must be <= max_allow")
        terms = stack.get("terms")
        if "terms" not in stack:
            continue
        if not isinstance(terms, list) or not terms:
            errors.append(f"{label}.terms: must be a non-empty list")
            continue
        seen_params: Set[str] = set()
        terms_ok = True
        any_tolerance = False
        for j, term in enumerate(terms):
            tlabel = f"{label}.terms[{j}]"
            if not isinstance(term, dict):
                errors.append(f"{tlabel}: must be an object")
                terms_ok = False
                continue
            unknown_t = sorted(set(term) - TERM_KEYS, key=str)
            if unknown_t:
                errors.append(f"{tlabel}: unknown keys {unknown_t}")
            param = term.get("param")
            if type(param) is not str or param not in items:
                errors.append(f"{tlabel}.param: {param!r} is not a defined parameter")
                terms_ok = False
            elif param in seen_params:
                errors.append(f"{tlabel}.param: {param!r} appears twice in the same stack")
                terms_ok = False
            else:
                seen_params.add(param)
                item = items[param]
                if isinstance(item, dict):
                    if "tolerance" in item:
                        any_tolerance = True
                    elif "expr" in item:
                        errors.append(
                            f"{tlabel}.param: expr item {param!r} has no own tolerance; "
                            "list its upstream terms instead"
                        )
                        terms_ok = False
            sign = term.get("sign")
            if not (type(sign) is int and sign in (1, -1)):
                errors.append(f"{tlabel}.sign: must be 1 or -1")
            if "scale" in term and not (is_finite_real(term["scale"]) and term["scale"] > 0):
                errors.append(f"{tlabel}.scale: must be a finite number > 0")
        if terms_ok and not any_tolerance:
            errors.append(
                f"{label}: no term has a tolerance (all variations are 0); add tolerances to avoid a false pass"
            )


def validate_params_doc(doc: object, *, expected_version: Optional[str] = None) -> List[str]:
    errors: List[str] = []
    if not isinstance(doc, dict):
        return ["document: must be a JSON object"]
    unknown = sorted(set(doc) - TOP_KEYS, key=str)
    if unknown:
        errors.append(f"document: unknown keys {unknown}")
    missing = sorted(TOP_REQUIRED - set(doc))
    if missing:
        errors.append(f"document: missing keys {missing}")

    if "schema_version" in doc and not (
        type(doc["schema_version"]) is int and doc["schema_version"] == SCHEMA_VERSION
    ):
        errors.append(f"schema_version: must be the integer {SCHEMA_VERSION}")

    version = doc.get("version")
    version_ok = type(version) is str and bool(VERSION_RE.match(version)) and not is_windows_reserved_stem(version)
    if "version" in doc and not version_ok:
        errors.append(f"version: {version!r} must match {VERSION_RE.pattern}")
    if expected_version is not None and version != expected_version:
        errors.append(f"version: {version!r} must equal the file name stem {expected_version!r}")

    if "parents" in doc:
        parents = doc["parents"]
        if not isinstance(parents, list) or any(type(p) is not str for p in parents):
            errors.append("parents: must be a list of version names")
        else:
            for p in parents:
                if not VERSION_RE.match(p) or is_windows_reserved_stem(p):
                    errors.append(f"parents: {p!r} must match {VERSION_RE.pattern}")
            if version_ok and version in parents:
                errors.append("parents: a version cannot be its own parent")
            if len(set(parents)) != len(parents):
                errors.append("parents: duplicate entries")
            if len(parents) > MAX_PARENTS:
                errors.append(
                    f"parents: at most {MAX_PARENTS} parent is allowed in v0.1.0 (merging is not supported yet)"
                )

    sections: Dict[str, Dict[object, object]] = {}
    for section in ("fab", "params"):
        if section not in doc:
            continue
        value = doc[section]
        if not isinstance(value, dict):
            errors.append(f"{section}: must be an object")
            continue
        sections[section] = value
    if "params" in sections and not sections["params"]:
        errors.append("params: needs at least 1 item")

    valid_keys: Dict[str, Set[str]] = {}
    for section, entries in sections.items():
        valid_keys[section] = {k for k in entries if _validate_key(section, k, errors)}
    overlap = sorted(valid_keys.get("fab", set()) & valid_keys.get("params", set()))
    if overlap:
        errors.append(f"fab/params: keys defined in both sections {overlap}")
    all_keys: Set[str] = set().union(*valid_keys.values()) if valid_keys else set()

    items: Dict[str, object] = {}
    for section, entries in sections.items():
        for key in sorted(valid_keys[section]):
            _validate_item(section, key, entries[key], all_keys, errors)
            items.setdefault(key, entries[key])
    _validate_stacks(doc, items, errors)
    return errors


def _no_duplicate_keys(pairs: Sequence[Tuple[str, object]]) -> Dict[str, object]:
    out: Dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> object:
    raise ValueError(f"{name} is not allowed in params JSON")


def load_params_doc(path: Path) -> Dict[str, object]:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ParamsValidationError([f"{path}: cannot read: {exc}"]) from None
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ParamsValidationError([f"{path}: invalid JSON: {exc}"]) from None
    errors = validate_params_doc(doc, expected_version=path.stem)
    if errors:
        raise ParamsValidationError(errors)
    return doc


def _require_valid(doc: object, label: str) -> Mapping[str, object]:
    errors = validate_params_doc(doc)
    if errors:
        raise ParamsValidationError([f"{label}: {e}" for e in errors])
    assert isinstance(doc, dict)
    return doc


class _Graph:
    def __init__(self, doc: Mapping[str, object]) -> None:
        items: Dict[str, Mapping[str, object]] = {}
        sections: Dict[str, str] = {}
        for section in ("fab", "params"):
            for key, item in doc[section].items():
                items[key] = item
                sections[key] = section
        self.items: Mapping[str, Mapping[str, object]] = items
        self.sections: Mapping[str, str] = sections
        self.compiled: Dict[str, CompiledExpr] = {}
        preds: Dict[str, Set[str]] = {k: set() for k in items}
        succ: Dict[str, Set[str]] = {k: set() for k in items}
        for key, item in items.items():
            if "expr" in item:
                compiled = compile_expr(item["expr"], allow_tables=False)
                self.compiled[key] = compiled
                upstream: Set[str] = set(compiled.refs)
            else:
                upstream = set(item.get("depends", []))
            for u in upstream:
                preds[key].add(u)
                succ[u].add(key)
        self.preds: Mapping[str, FrozenSet[str]] = {k: frozenset(v) for k, v in preds.items()}
        self.succ: Mapping[str, FrozenSet[str]] = {k: frozenset(v) for k, v in succ.items()}
        indeg = {k: len(v) for k, v in self.preds.items()}
        heap = [k for k, d in indeg.items() if d == 0]
        heapq.heapify(heap)
        order: List[str] = []
        while heap:
            u = heapq.heappop(heap)
            order.append(u)
            for v in self.succ[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    heapq.heappush(heap, v)
        self.order: Tuple[str, ...] = tuple(order)
        self.remaining: FrozenSet[str] = frozenset(items) - frozenset(order)

    def is_fixed(self, key: str) -> bool:
        return "expr" not in self.items[key]

    def ancestors(self, key: str) -> Set[str]:
        seen: Set[str] = set()
        stack = list(self.preds[key])
        while stack:
            u = stack.pop()
            if u in seen:
                continue
            seen.add(u)
            stack.extend(self.preds[u])
        seen.discard(key)
        return seen

    def _sccs(self, members: FrozenSet[str]) -> List[List[str]]:
        finished: List[str] = []
        seen: Set[str] = set()
        for start in sorted(members):
            if start in seen:
                continue
            seen.add(start)
            stack: List[Tuple[str, Iterator[str]]] = [(start, iter(sorted(self.succ[start] & members)))]
            while stack:
                node, it = stack[-1]
                nxt = next(it, None)
                if nxt is None:
                    stack.pop()
                    finished.append(node)
                elif nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, iter(sorted(self.succ[nxt] & members))))
        comps: List[List[str]] = []
        assigned: Set[str] = set()
        for start in reversed(finished):
            if start in assigned:
                continue
            assigned.add(start)
            comp: List[str] = []
            todo = [start]
            while todo:
                node = todo.pop()
                comp.append(node)
                for w in self.preds[node] & members:
                    if w not in assigned:
                        assigned.add(w)
                        todo.append(w)
            comps.append(sorted(comp))
        return comps

    def _shortest_cycle_through(self, start: str, members: FrozenSet[str]) -> Optional[List[str]]:
        parent: Dict[str, Optional[str]] = {start: None}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            for nxt in sorted(self.succ[node] & members):
                if nxt == start:
                    path = [node]
                    while parent[path[-1]] is not None:
                        path.append(parent[path[-1]])
                    path.reverse()
                    return path + [start]
                if nxt not in parent:
                    parent[nxt] = node
                    queue.append(nxt)
        return None

    def cycles(self) -> List[Tuple[str, ...]]:
        found: List[Tuple[str, ...]] = []
        for comp in self._sccs(self.remaining):
            members = frozenset(comp)
            if len(comp) == 1 and comp[0] not in self.succ[comp[0]]:
                continue
            best: Optional[Tuple[int, Tuple[str, ...]]] = None
            for start in comp:
                path = self._shortest_cycle_through(start, members)
                if path is None:
                    continue
                ring = path[:-1]
                i = ring.index(min(ring))
                canon = tuple(ring[i:] + ring[:i] + [ring[i]])
                cand = (len(canon), canon)
                if best is None or cand < best:
                    best = cand
            if best is not None:
                found.append(best[1])
        return sorted(found)

    def evaluate_partial(self) -> Tuple[Dict[str, float], Dict[str, str]]:
        values: Dict[str, float] = {
            k: float(item["value"]) for k, item in self.items.items() if "value" in item
        }
        unavailable: Dict[str, str] = {}
        for key in self.order:
            if key not in self.compiled:
                continue
            refs = self.compiled[key].refs
            blocked = sorted(r for r in refs if r not in values)
            if blocked:
                unavailable[key] = f"upstream {blocked} could not be evaluated"
                continue
            try:
                values[key] = evaluate_expr(self.compiled[key], {r: values[r] for r in refs})
            except ExprError as exc:
                unavailable[key] = str(exc)
        for key in sorted(self.remaining):
            if key in self.compiled:
                unavailable[key] = "in or downstream of a dependency cycle"
        return values, unavailable


class ParamNamespace:
    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, float]) -> None:
        object.__setattr__(self, "_values", MappingProxyType(dict(values)))

    def __getattr__(self, name: str) -> float:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(f"unknown parameter '{name}'") from None

    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("parameters are read-only; change params/<ver>.json instead")

    def __delattr__(self, name: str) -> None:
        raise TypeError("parameters are read-only; change params/<ver>.json instead")

    def __getitem__(self, key: str) -> float:
        return self._values[key]

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __dir__(self) -> List[str]:
        return sorted(self._values)

    def __repr__(self) -> str:
        return f"ParamNamespace({dict(self._values)!r})"


@dataclass(frozen=True)
class StackResult:
    id: str
    g_min: float
    g_max: float
    min_req: Optional[float]
    max_allow: Optional[float]
    passed: bool
    terms: Tuple[Tuple[str, int, float, float, float], ...]


@dataclass(frozen=True)
class EvaluatedParams:
    version: str
    P: ParamNamespace
    values: Mapping[str, float]
    order: Tuple[str, ...]
    uncertain_ancestors: Mapping[str, Tuple[str, ...]]
    unverified_critical_fits: Tuple[str, ...]
    tolerance_stacks: Tuple[StackResult, ...] = field(default=())


def _interval(item: Mapping[str, object], value: float) -> Tuple[float, float]:
    tol = item.get("tolerance")
    if tol is None:
        return value, value
    assert isinstance(tol, dict)
    if tol["kind"] == "sym":
        return value - tol["tol"], value + tol["tol"]
    if tol["kind"] == "asym":
        return value + tol["lower"], value + tol["upper"]
    return float(tol["min"]), float(tol["max"])


def _evaluate_stacks(
    doc: Mapping[str, object], graph: _Graph, values: Mapping[str, float]
) -> Tuple[StackResult, ...]:
    results: List[StackResult] = []
    for stack in doc.get("tolerance_stacks", []):
        g_min = 0.0
        g_max = 0.0
        terms: List[Tuple[str, int, float, float, float]] = []
        for term in stack["terms"]:
            param = term["param"]
            sign = term["sign"]
            scale = float(term.get("scale", 1.0))
            lo, hi = _interval(graph.items[param], values[param])
            if sign == 1:
                g_min += scale * lo
                g_max += scale * hi
            else:
                g_min -= scale * hi
                g_max -= scale * lo
            terms.append((param, sign, scale, lo, hi))
        min_req = stack.get("min_req")
        max_allow = stack.get("max_allow")
        passed = (min_req is None or g_min >= min_req - STACK_COMPARE_EPS) and (
            max_allow is None or g_max <= max_allow + STACK_COMPARE_EPS
        )
        results.append(
            StackResult(
                id=stack["id"],
                g_min=g_min,
                g_max=g_max,
                min_req=None if min_req is None else float(min_req),
                max_allow=None if max_allow is None else float(max_allow),
                passed=passed,
                terms=tuple(terms),
            )
        )
    return tuple(results)


def evaluate_params(doc: object) -> EvaluatedParams:
    valid = _require_valid(doc, "params")
    graph = _Graph(valid)
    if graph.remaining:
        raise ParamsCycleError(graph.cycles()[0])
    values: Dict[str, float] = {}
    uncertain: Dict[str, Tuple[str, ...]] = {}
    for key in graph.order:
        item = graph.items[key]
        if key in graph.compiled:
            compiled = graph.compiled[key]
            try:
                values[key] = evaluate_expr(compiled, {r: values[r] for r in compiled.refs})
            except ExprError as exc:
                raise ParamsEvalError(f"{graph.sections[key]}.{key}.expr: {exc}") from None
        else:
            values[key] = float(item["value"])
        acc: Set[str] = {key} if item.get("status") in UNCERTAIN_STATUSES else set()
        for u in graph.preds[key]:
            acc.update(uncertain[u])
        uncertain[key] = tuple(sorted(acc))
    critical = tuple(
        sorted(k for k in graph.order if graph.items[k].get("critical_fit") is True and uncertain[k])
    )
    return EvaluatedParams(
        version=valid["version"],
        P=ParamNamespace({k: values[k] for k in graph.order}),
        values=MappingProxyType({k: values[k] for k in graph.order}),
        order=graph.order,
        uncertain_ancestors=MappingProxyType(uncertain),
        unverified_critical_fits=critical,
        tolerance_stacks=_evaluate_stacks(valid, graph, values),
    )


def sync_verified_with(doc: object) -> Dict[str, object]:
    evaluated = evaluate_params(doc)
    synced = copy.deepcopy(doc)
    assert isinstance(synced, dict)
    for item in synced["params"].values():
        deps = item.get("depends") if "value" in item else None
        if deps:
            item["verified_with"] = {u: round(evaluated.values[u], VERIFIED_WITH_DIGITS) for u in deps}
    return synced


def _changed(current: float, previous: float) -> bool:
    return abs(current - previous) > max(STALE_ABS_TOL, STALE_REL_TOL * abs(current))


def _stale_rule() -> Dict[str, str]:
    return {
        "source": K7_RULE_SOURCE,
        "limit": "abs(current - verified_with) <= max(1e-6, 1e-6 * abs(current)) for every upstream",
    }


def _cycle_finding(path: Tuple[str, ...]) -> CheckFinding:
    members = tuple(dict.fromkeys(path))
    return CheckFinding(
        id="K7-cycle",
        severity="blocker",
        parts=tuple(f"param:{k}" for k in members),
        measured={"cycle_path": list(path)},
        rule={"source": K7_RULE_SOURCE, "limit": "the parameter dependency graph must be acyclic"},
        suggested_action=(
            "Break the loop: make one of "
            + ", ".join(members)
            + " a fixed value (with depends + verified_with) or derive it from upstream values only."
        ),
    )


def _parent_finding(severity: str, measured: Dict[str, object], action: str) -> CheckFinding:
    return CheckFinding(
        id="K7-parent",
        severity=severity,
        parts=(),
        measured=measured,
        rule={"source": K7_RULE_SOURCE, "limit": "the declared parent version must be supplied and valid"},
        suggested_action=action,
    )


def _check_parent(
    current: Mapping[str, object], parent_doc: object, require_parent: bool
) -> Tuple[List[CheckFinding], bool]:
    parents = current["parents"]
    assert isinstance(parents, list)
    if not parents:
        if parent_doc is None:
            return [], False
        return [
            _parent_finding(
                "blocker",
                {"declared_parents": [], "supplied_parent_version": _version_of(parent_doc)},
                "Declare the parent in 'parents' or stop passing a parent document.",
            )
        ], False
    declared = parents[0]
    if parent_doc is None:
        return [
            _parent_finding(
                "blocker" if require_parent else "unverified",
                {"declared_parents": [declared], "supplied_parent_version": None},
                f"Supply params/{declared}.json so stale values can be compared against the parent.",
            )
        ], False
    errors = validate_params_doc(parent_doc)
    if errors:
        return [
            _parent_finding(
                "blocker",
                {"declared_parents": [declared], "parent_errors": errors[:10]},
                f"Fix params/{declared}.json so that it passes validation.",
            )
        ], False
    supplied = _version_of(parent_doc)
    if supplied != declared:
        return [
            _parent_finding(
                "blocker",
                {"declared_parents": [declared], "supplied_parent_version": supplied},
                f"Supply params/{declared}.json (the supplied document is {supplied!r}).",
            )
        ], False
    return [], True


def _version_of(doc: object) -> Optional[str]:
    if isinstance(doc, dict) and type(doc.get("version")) is str:
        return doc["version"]
    return None


def check_k7(
    current_doc: object,
    parent_doc: object = None,
    *,
    require_parent_when_declared: bool = False,
) -> List[CheckFinding]:
    current = _require_valid(current_doc, "current")
    graph = _Graph(current)
    findings: List[CheckFinding] = [_cycle_finding(p) for p in graph.cycles()]

    parent_findings, parent_ok = _check_parent(current, parent_doc, require_parent_when_declared)
    findings.extend(parent_findings)

    values, unavailable = graph.evaluate_partial()
    mismatches: Dict[str, List[Dict[str, object]]] = {}
    blocked: Dict[str, Dict[str, str]] = {}
    for key in sorted(k for k in graph.items if graph.sections[k] == "params" and graph.is_fixed(k)):
        item = graph.items[key]
        deps = item.get("depends") or []
        verified = item.get("verified_with") or {}
        for u in deps:
            if u not in values:
                blocked.setdefault(key, {})[u] = unavailable.get(u, "not evaluated")
                continue
            recorded = float(verified[u])
            if _changed(values[u], recorded):
                mismatches.setdefault(key, []).append(
                    {"upstream": u, "verified_with": recorded, "current": values[u]}
                )

    dropped: Dict[str, List[Dict[str, object]]] = {}
    if parent_ok:
        assert isinstance(parent_doc, dict)
        pgraph = _Graph(parent_doc)
        pvalues, _ = pgraph.evaluate_partial()
        for key in sorted(k for k in graph.items if graph.is_fixed(k)):
            if key not in pgraph.items or key not in pvalues:
                continue
            if abs(values[key] - pvalues[key]) > PARENT_SAME_VALUE_TOL:
                continue
            item = graph.items[key]
            new_ancestors = graph.ancestors(key)
            decoupled = set(item.get("decoupled_from", []))
            basis_updated = str(item["basis"]).strip() != str(pgraph.items[key]["basis"]).strip()
            for u in sorted(pgraph.ancestors(key)):
                if u not in graph.items or u in new_ancestors:
                    continue
                if u not in values or u not in pvalues or not _changed(values[u], pvalues[u]):
                    continue
                if u in decoupled and basis_updated:
                    continue
                dropped.setdefault(key, []).append(
                    {
                        "upstream": u,
                        "parent_value": pvalues[u],
                        "current": values[u],
                        "declared_decoupled": u in decoupled,
                        "basis_updated": basis_updated,
                    }
                )

    for key in sorted(set(mismatches) | set(dropped)):
        measured: Dict[str, object] = {"param": key, "value": values[key]}
        if key in mismatches:
            measured["verified_with_mismatches"] = mismatches[key]
        if key in dropped:
            measured["dropped_ancestors"] = dropped[key]
        findings.append(
            CheckFinding(
                id="K7-stale",
                severity="blocker",
                parts=(f"param:{key}",),
                measured=measured,
                rule=_stale_rule(),
                suggested_action=(
                    f"Re-check '{key}' against the changed upstream values and update its value; "
                    "then refresh verified_with (sync_verified_with). If the dependency was removed on purpose, "
                    "keep the item in params, list the upstream in decoupled_from and update basis."
                ),
            )
        )
    for key in sorted(set(blocked) - set(mismatches) - set(dropped)):
        findings.append(
            CheckFinding(
                id="K7-stale",
                severity="unverified",
                parts=(f"param:{key}",),
                measured={"param": key, "value": values[key], "unavailable_upstream": blocked[key]},
                rule=_stale_rule(),
                suggested_action=f"Fix the upstream of '{key}' so it can be evaluated, then re-run K7.",
            )
        )
    return findings


_DIFF_FIELDS: Tuple[str, ...] = ("section", "value", "expr", "unit", "status", "tolerance", "depends")


@dataclass(frozen=True)
class ParamsDiff:
    old_version: str
    new_version: str
    added: Tuple[str, ...]
    removed: Tuple[str, ...]
    changed: Mapping[str, Mapping[str, Tuple[object, object]]]
    impacted_downstream: Mapping[str, Tuple[str, ...]]


def diff_params_versions(old_doc: object, new_doc: object) -> ParamsDiff:
    old = _require_valid(old_doc, "old")
    new = _require_valid(new_doc, "new")
    old_graph = _Graph(old)
    new_graph = _Graph(new)
    old_keys = set(old_graph.items)
    new_keys = set(new_graph.items)
    changed: Dict[str, Dict[str, Tuple[object, object]]] = {}
    for key in sorted(old_keys & new_keys):
        before = dict(old_graph.items[key], section=old_graph.sections[key])
        after = dict(new_graph.items[key], section=new_graph.sections[key])
        delta = {
            f: (before.get(f), after.get(f)) for f in _DIFF_FIELDS if before.get(f) != after.get(f)
        }
        if delta:
            changed[key] = delta
    paths: Dict[str, Tuple[str, ...]] = {}
    queue = deque()
    for key in sorted(changed):
        paths[key] = (key,)
        queue.append(key)
    while queue:
        node = queue.popleft()
        for nxt in sorted(new_graph.succ[node]):
            if nxt not in paths:
                paths[nxt] = paths[node] + (nxt,)
                queue.append(nxt)
    impacted = {k: p for k, p in sorted(paths.items()) if k not in changed}
    return ParamsDiff(
        old_version=old["version"],
        new_version=new["version"],
        added=tuple(sorted(new_keys - old_keys)),
        removed=tuple(sorted(old_keys - new_keys)),
        changed=MappingProxyType({k: MappingProxyType(v) for k, v in changed.items()}),
        impacted_downstream=MappingProxyType(impacted),
    )
