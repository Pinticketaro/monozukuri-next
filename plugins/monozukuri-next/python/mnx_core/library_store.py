from __future__ import annotations

import copy
import csv
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import env_setup
from .params_dag import (
    FAB_STATUSES,
    LIBRARY_ID_RE,
    LIBRARY_KINDS,
    PROCESSES_3D,
    VALID_PROCESSES,
    VALID_UNITS,
    _is_valid_date,
    _no_duplicate_keys,
    _reject_constant,
    _validate_tolerance,
    is_windows_reserved_stem,
)
from .safe_expr import IDENTIFIER_RE, is_finite_real, is_reserved_identifier

SCHEMA_VERSION = 1
RECORD_STATUSES: FrozenSet[str] = FAB_STATUSES
DEFAULT_LOCK_TIMEOUT_SEC = 30.0
LOCK_FILENAME = ".library.lock"
LOCK_INFO_FILENAME = ".library.lock.info.json"
# 理由: 測り直しの経緯を追える長さを残しつつ、1 レコードの JSON が際限なく育たないようにする上限（仕様書 §2-3 の 4）
MAX_HISTORY_PER_KEY = 20
ADOPTED_VALUE_DIGITS = 4
# 理由: 単位ベクトルの 3 成分を小数 2〜3 桁で手書きしたときの丸めを許し、ゼロ軸や長さの誤記は拒む幅（仕様書 §2-3 の 3）
AXIS_NORM_MIN = 0.99
AXIS_NORM_MAX = 1.01
# 理由: coupon_id は citation の `<CSV 名>#<coupon_id>` として一覧や確認ページに 1 行で出るため、ライブラリ ID（64 文字）の 2 倍までにする
MAX_COUPON_ID_LENGTH = 128

UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UTC_TIMESTAMP_LENGTH = 20

COMMON_REQUIRED: Tuple[str, ...] = ("schema_version", "id", "kind", "name", "status", "source", "updated_at")
COMMON_OPTIONAL: FrozenSet[str] = frozenset({"measurement_meta", "measurement_history"})
SOURCE_KEYS: FrozenSet[str] = frozenset({"citation", "accessed_or_measured_date", "url", "version_or_year"})
MEASUREMENT_META_KEYS: FrozenSet[str] = frozenset(
    {
        "measured_date", "instrument", "sample_count", "conditions",
        "samples", "coupon_id", "machine_id", "material_id",
    }
)
MEASUREMENT_META_REQUIRED: Tuple[str, ...] = ("measured_date", "instrument", "sample_count", "conditions")
SPEC_VALUE_KEYS: FrozenSet[str] = frozenset(
    {"value", "unit", "status", "label", "label_ja", "tolerance", "source", "measurement_meta"}
)
HISTORY_ENTRY_KEYS: FrozenSet[str] = frozenset({"param_key", "archived_at", "spec"})

KIND_REQUIRED: Mapping[str, Tuple[str, ...]] = {
    "machines": ("process", "envelope_mm"),
    "materials": ("category", "processes"),
    "parts": ("category", "part_number", "max_dims_mm"),
    "suppliers": ("processes", "envelope_max_mm"),
}
KIND_OPTIONAL: Mapping[str, FrozenSet[str]] = {
    "machines": frozenset({"specs", "settings"}),
    "materials": frozenset({"specs", "laser_safe", "hazard_note"}),
    "parts": frozenset({"specs", "joints", "keepouts"}),
    "suppliers": frozenset({"specs", "rules"}),
}

MATERIAL_CATEGORIES: FrozenSet[str] = frozenset(
    {
        "thermoplastic", "thermoset_resin", "elastomer", "acrylic", "wood_engineered",
        "aluminum", "steel", "stainless_steel", "copper_alloy", "other",
    }
)
KERF_MODES: FrozenSet[str] = frozenset({"precompensated", "slicer_lightburn"})
JOINT_KINDS: FrozenSet[str] = frozenset({"rigid", "revolute", "linear", "cylindrical", "driven_rigid"})
JOINT_REQUIRED: Tuple[str, ...] = ("id", "kind", "origin_mm", "axis")
JOINT_KEYS: FrozenSet[str] = frozenset(JOINT_REQUIRED) | {"limits", "drive_lock"}
KEEPOUT_KINDS: FrozenSet[str] = frozenset({"cots_max", "wire_bend", "wire_slack_bay", "tool_access", "io_plug"})
KEEPOUT_BASE_KEYS: Tuple[str, ...] = ("id", "kind", "shape", "origin_mm")
KEEPOUT_SHAPE_KEYS: Mapping[str, Tuple[str, ...]] = {
    "box": ("size_mm",),
    "cylinder": ("diameter_mm", "length_mm", "axis"),
}
RULE_REQUIRED: Tuple[str, ...] = ("value", "unit", "comparator", "severity", "description")
RULE_KEYS: FrozenSet[str] = frozenset(RULE_REQUIRED) | {"process", "material_category"}
RULE_COMPARATORS: FrozenSet[str] = frozenset({">=", "<=", "=="})
RULE_SEVERITIES: FrozenSet[str] = frozenset({"blocker", "advisory"})
XYZ_KEYS: Tuple[str, ...] = ("x", "y", "z")

COUPON_CSV_HEADERS: Tuple[str, ...] = (
    "coupon_id", "target_kind", "target_id", "param_key", "unit",
    "m1", "m2", "m3", "adopted_value", "instrument", "conditions", "measured_date",
)

# 理由: float() は '1_0' や全角数字も受け取るため、CSV の測定値は ASCII の 10 進表記だけに限る
CSV_DECIMAL_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")

STATUS_PRIORITY: Tuple[str, ...] = ("measured", "supplier", "standard", "guideline", "initial")
SNAPSHOT_KIND_PRIORITY: Tuple[str, ...] = ("materials", "machines", "suppliers")


class LibraryError(Exception):
    pass


class LibraryValidationError(LibraryError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: Tuple[str, ...] = tuple(errors)
        super().__init__("; ".join(self.errors))


class LibraryNotFoundError(LibraryError):
    pass


class LibraryConflictError(LibraryError):
    pass


def _is_nonempty_str(value: object) -> bool:
    return type(value) is str and value.strip() != ""


def _is_single_line(value: str) -> bool:
    return not any(ch in value for ch in ("\n", "\r", "\x00"))


def is_valid_library_id(value: object) -> bool:
    return type(value) is str and bool(LIBRARY_ID_RE.match(value)) and not is_windows_reserved_stem(value)


def is_valid_utc_timestamp(value: object) -> bool:
    if type(value) is not str or len(value) != UTC_TIMESTAMP_LENGTH:
        return False
    try:
        datetime.strptime(value, UTC_TIMESTAMP_FORMAT)
    except ValueError:
        return False
    return True


def _is_spec_key(key: object) -> bool:
    return type(key) is str and bool(IDENTIFIER_RE.match(key)) and not is_reserved_identifier(key)


def _is_unit(value: object) -> bool:
    return type(value) is str and value in VALID_UNITS


def _is_status(value: object) -> bool:
    return type(value) is str and value in RECORD_STATUSES


def _check_keys(
    label: str, obj: Mapping[object, object], required: Sequence[str], allowed: FrozenSet[str], errors: List[str]
) -> None:
    unknown = sorted((str(k) for k in set(obj) - allowed))
    if unknown:
        errors.append(f"{label}: unknown keys {unknown}")
    missing = [k for k in required if k not in obj]
    if missing:
        errors.append(f"{label}: missing keys {missing}")


def _validate_vec3(label: str, raw: object, errors: List[str], *, unit_vector: bool = False) -> None:
    if not isinstance(raw, list) or len(raw) != 3 or not all(is_finite_real(v) for v in raw):
        errors.append(f"{label}: must be a list of 3 finite numbers")
        return
    if unit_vector:
        norm = math.sqrt(sum(float(v) * float(v) for v in raw))
        if not (AXIS_NORM_MIN <= norm <= AXIS_NORM_MAX):
            errors.append(f"{label}: must be a unit vector (norm {norm:.4g} not in [{AXIS_NORM_MIN}, {AXIS_NORM_MAX}])")


def _validate_positive(label: str, raw: object, errors: List[str]) -> None:
    if not (is_finite_real(raw) and raw > 0):
        errors.append(f"{label}: must be a finite number > 0")


def _validate_source(label: str, source: object, effective_status: Optional[str], errors: List[str]) -> None:
    if not isinstance(source, dict):
        errors.append(f"{label}: must be an object")
        return
    _check_keys(label, source, ("citation", "accessed_or_measured_date"), SOURCE_KEYS, errors)
    if "citation" in source and not _is_nonempty_str(source["citation"]):
        errors.append(f"{label}.citation: must be a non-empty string")
    if "accessed_or_measured_date" in source and not _is_valid_date(source["accessed_or_measured_date"]):
        errors.append(f"{label}.accessed_or_measured_date: must be a real date YYYY-MM-DD")
    if "url" in source and not _is_nonempty_str(source["url"]):
        errors.append(f"{label}.url: must be a non-empty string")
    if "version_or_year" in source and not (
        _is_nonempty_str(source["version_or_year"]) or type(source["version_or_year"]) is int
    ):
        errors.append(f"{label}.version_or_year: must be a non-empty string or an integer year")
    if effective_status == "supplier" and not (
        _is_nonempty_str(source.get("url"))
        or _is_nonempty_str(source.get("version_or_year"))
        or type(source.get("version_or_year")) is int
    ):
        errors.append(f"{label}: status 'supplier' needs 'version_or_year' or 'url'")


def _validate_measurement_meta(label: str, meta: object, errors: List[str]) -> None:
    if not isinstance(meta, dict):
        errors.append(f"{label}: must be an object")
        return
    _check_keys(label, meta, MEASUREMENT_META_REQUIRED, MEASUREMENT_META_KEYS, errors)
    if "measured_date" in meta and not _is_valid_date(meta["measured_date"]):
        errors.append(f"{label}.measured_date: must be a real date YYYY-MM-DD")
    for key in ("instrument", "conditions"):
        if key in meta and not _is_nonempty_str(meta[key]):
            errors.append(f"{label}.{key}: must be a non-empty string")
    count = meta.get("sample_count")
    count_ok = type(count) is int and count >= 1
    if "sample_count" in meta and not count_ok:
        errors.append(f"{label}.sample_count: must be an integer >= 1")
    samples = meta.get("samples")
    if samples is not None:
        if not isinstance(samples, list) or not samples or not all(is_finite_real(v) for v in samples):
            errors.append(f"{label}.samples: must be null or a non-empty list of finite numbers")
        elif count_ok and len(samples) != count:
            errors.append(f"{label}.samples: has {len(samples)} values but sample_count is {count}")
    coupon_id = meta.get("coupon_id")
    if coupon_id is not None and not _is_coupon_id(coupon_id):
        errors.append(f"{label}.coupon_id: must be null or a single-line string of 1..{MAX_COUPON_ID_LENGTH} chars")
    for key in ("machine_id", "material_id"):
        if meta.get(key) is not None and not is_valid_library_id(meta[key]):
            errors.append(f"{label}.{key}: must be null or a library id")


def _is_coupon_id(value: object) -> bool:
    return (
        _is_nonempty_str(value)
        and len(value) <= MAX_COUPON_ID_LENGTH
        and _is_single_line(value)
        and value == value.strip()
    )


def _validate_spec_value(
    label: str,
    spec: object,
    *,
    record_status: Optional[str],
    record_source: Optional[object],
    record_meta: Optional[object],
    errors: List[str],
) -> None:
    if not isinstance(spec, dict):
        errors.append(f"{label}: must be an object")
        return
    _check_keys(label, spec, ("value", "unit"), SPEC_VALUE_KEYS, errors)
    if "value" in spec and not is_finite_real(spec["value"]):
        errors.append(f"{label}.value: must be a finite number (booleans are not numbers)")
    if "unit" in spec and not _is_unit(spec["unit"]):
        errors.append(f"{label}.unit: {spec['unit']!r} is not a valid unit")
    if "status" in spec:
        if not _is_status(spec["status"]):
            errors.append(f"{label}.status: must be one of {sorted(RECORD_STATUSES)}")
        status = spec["status"] if _is_status(spec["status"]) else None
    else:
        status = record_status
        if record_status is None:
            errors.append(f"{label}.status: is required here (nothing to inherit)")
    for key in ("label", "label_ja"):
        if key in spec and not _is_nonempty_str(spec[key]):
            errors.append(f"{label}.{key}: must be a non-empty string")
    if "tolerance" in spec:
        _validate_tolerance(f"{label}.tolerance", spec["tolerance"], fixed_value=spec.get("value"), errors=errors)
    if "source" in spec:
        _validate_source(f"{label}.source", spec["source"], status, errors)
    elif record_source is None:
        errors.append(f"{label}.source: is required here (nothing to inherit)")
    elif status == "supplier" and record_status != "supplier":
        _validate_source(f"{label} (inherited source)", record_source, status, errors)
    if "measurement_meta" in spec:
        _validate_measurement_meta(f"{label}.measurement_meta", spec["measurement_meta"], errors)
    elif status == "measured" and record_meta is None:
        errors.append(f"{label}: 'measurement_meta' is required when status is 'measured'")


def _validate_specs(record: Mapping[str, object], errors: List[str]) -> None:
    specs = record.get("specs", {})
    if not isinstance(specs, dict):
        errors.append("specs: must be an object")
        return
    record_status = record.get("status") if _is_status(record.get("status")) else None
    record_source = record.get("source") if isinstance(record.get("source"), dict) else None
    record_meta = record.get("measurement_meta") if isinstance(record.get("measurement_meta"), dict) else None
    for key in sorted(specs, key=str):
        if not _is_spec_key(key):
            errors.append(
                f"specs.{key}: key must match {IDENTIFIER_RE.pattern} and not be reserved "
                "(it becomes a fab key in params)"
            )
            continue
        _validate_spec_value(
            f"specs.{key}",
            specs[key],
            record_status=record_status,
            record_source=record_source,
            record_meta=record_meta,
            errors=errors,
        )


def _validate_history(record: Mapping[str, object], errors: List[str]) -> None:
    history = record.get("measurement_history", [])
    if not isinstance(history, list):
        errors.append("measurement_history: must be a list")
        return
    counts: Dict[str, int] = {}
    for i, entry in enumerate(history):
        label = f"measurement_history[{i}]"
        if not isinstance(entry, dict):
            errors.append(f"{label}: must be an object")
            continue
        _check_keys(label, entry, tuple(sorted(HISTORY_ENTRY_KEYS)), HISTORY_ENTRY_KEYS, errors)
        key = entry.get("param_key")
        if not _is_spec_key(key):
            errors.append(f"{label}.param_key: must be a spec key")
        else:
            counts[key] = counts.get(key, 0) + 1
        if "archived_at" in entry and not is_valid_utc_timestamp(entry["archived_at"]):
            errors.append(f"{label}.archived_at: must be a UTC timestamp {UTC_TIMESTAMP_FORMAT}")
        if "spec" in entry:
            _validate_spec_value(
                f"{label}.spec", entry["spec"], record_status=None, record_source=None, record_meta=None,
                errors=errors,
            )
    for key, count in sorted(counts.items()):
        if count > MAX_HISTORY_PER_KEY:
            errors.append(f"measurement_history: {count} entries for {key!r} (at most {MAX_HISTORY_PER_KEY})")


def _validate_process_list(label: str, raw: object, errors: List[str]) -> List[str]:
    if (
        not isinstance(raw, list)
        or not raw
        or not all(type(p) is str and p in VALID_PROCESSES for p in raw)
    ):
        errors.append(f"{label}: must be a non-empty list of {sorted(VALID_PROCESSES)}")
        return []
    if len(set(raw)) != len(raw):
        errors.append(f"{label}: duplicate entries")
    return list(raw)


def _validate_machine(record: Mapping[str, object], errors: List[str]) -> None:
    process = record.get("process")
    process_ok = type(process) is str and process in VALID_PROCESSES
    if "process" in record and not process_ok:
        errors.append(f"process: must be one of {sorted(VALID_PROCESSES)}")
    env = record.get("envelope_mm")
    if "envelope_mm" in record:
        if not isinstance(env, dict):
            errors.append("envelope_mm: must be an object")
        else:
            _check_keys("envelope_mm", env, ("x", "y"), frozenset(XYZ_KEYS), errors)
            for axis in ("x", "y"):
                if axis in env:
                    _validate_positive(f"envelope_mm.{axis}", env[axis], errors)
            if process_ok and process in PROCESSES_3D:
                if env.get("z") is None:
                    errors.append(f"envelope_mm.z: is required for 3D process {process!r}")
                else:
                    _validate_positive("envelope_mm.z", env["z"], errors)
            elif env.get("z") is not None:
                _validate_positive("envelope_mm.z", env["z"], errors)
    settings = record.get("settings", {})
    if not isinstance(settings, dict):
        errors.append("settings: must be an object")
        return
    for key in sorted(settings, key=str):
        if not (type(key) is str and IDENTIFIER_RE.match(key)):
            errors.append(f"settings.{key}: key must match {IDENTIFIER_RE.pattern}")
        elif not _is_nonempty_str(settings[key]):
            errors.append(f"settings.{key}: must be a non-empty string")
    kerf_mode = settings.get("kerf_mode")
    if "kerf_mode" in settings and not (type(kerf_mode) is str and kerf_mode in KERF_MODES):
        errors.append(f"settings.kerf_mode: must be one of {sorted(KERF_MODES)}")


def _validate_material(record: Mapping[str, object], errors: List[str]) -> None:
    category = record.get("category")
    if "category" in record and not (type(category) is str and category in MATERIAL_CATEGORIES):
        errors.append(f"category: must be one of {sorted(MATERIAL_CATEGORIES)}")
    processes = _validate_process_list("processes", record.get("processes"), errors) if "processes" in record else []
    laser_safe = record.get("laser_safe")
    if laser_safe is not None and type(laser_safe) is not bool:
        errors.append("laser_safe: must be true, false or null")
    hazard = record.get("hazard_note")
    if hazard is not None and not _is_nonempty_str(hazard):
        errors.append("hazard_note: must be null or a non-empty string")
    if laser_safe is False:
        if not _is_nonempty_str(hazard):
            errors.append("hazard_note: is required when laser_safe is false")
        if "laser" in processes:
            errors.append("processes: 'laser' is listed but laser_safe is false")


def _validate_joints(raw: object, errors: List[str]) -> None:
    if not isinstance(raw, list):
        errors.append("joints: must be a list")
        return
    seen: Dict[str, int] = {}
    for i, joint in enumerate(raw):
        label = f"joints[{i}]"
        if not isinstance(joint, dict):
            errors.append(f"{label}: must be an object")
            continue
        _check_keys(label, joint, JOINT_REQUIRED, JOINT_KEYS, errors)
        _validate_element_id(label, joint.get("id"), seen, i, errors, present="id" in joint)
        kind = joint.get("kind")
        if "kind" in joint and not (type(kind) is str and kind in JOINT_KINDS):
            errors.append(f"{label}.kind: must be one of {sorted(JOINT_KINDS)}")
        if "origin_mm" in joint:
            _validate_vec3(f"{label}.origin_mm", joint["origin_mm"], errors)
        if "axis" in joint:
            _validate_vec3(f"{label}.axis", joint["axis"], errors, unit_vector=True)
        limits = joint.get("limits")
        if limits is not None:
            if not isinstance(limits, list) or len(limits) != 2 or not all(is_finite_real(v) for v in limits):
                errors.append(f"{label}.limits: must be null or [min, max]")
            elif limits[0] > limits[1]:
                errors.append(f"{label}.limits: min must be <= max")
        lock = joint.get("drive_lock")
        if lock is not None and not _is_nonempty_str(lock):
            errors.append(f"{label}.drive_lock: must be null or a non-empty string")


def _validate_element_id(
    label: str, raw: object, seen: Dict[str, int], index: int, errors: List[str], *, present: bool
) -> None:
    if not present:
        return
    if not (type(raw) is str and IDENTIFIER_RE.match(raw)):
        errors.append(f"{label}.id: must match {IDENTIFIER_RE.pattern}")
        return
    if raw in seen:
        errors.append(f"{label}.id: {raw!r} is already used by entry {seen[raw]}")
    else:
        seen[raw] = index


def _validate_keepouts(raw: object, errors: List[str]) -> None:
    if not isinstance(raw, list):
        errors.append("keepouts: must be a list")
        return
    seen: Dict[str, int] = {}
    for i, keepout in enumerate(raw):
        label = f"keepouts[{i}]"
        if not isinstance(keepout, dict):
            errors.append(f"{label}: must be an object")
            continue
        kind = keepout.get("kind")
        shape = keepout.get("shape")
        kind_ok = type(kind) is str and kind in KEEPOUT_KINDS
        shape_ok = type(shape) is str and shape in KEEPOUT_SHAPE_KEYS
        required = list(KEEPOUT_BASE_KEYS)
        if shape_ok:
            required.extend(KEEPOUT_SHAPE_KEYS[shape])
        if kind == "io_plug":
            required.append("direction")
        _check_keys(label, keepout, required, frozenset(required), errors)
        _validate_element_id(label, keepout.get("id"), seen, i, errors, present="id" in keepout)
        if "kind" in keepout and not kind_ok:
            errors.append(f"{label}.kind: must be one of {sorted(KEEPOUT_KINDS)}")
        if "shape" in keepout and not shape_ok:
            errors.append(f"{label}.shape: must be one of {sorted(KEEPOUT_SHAPE_KEYS)}")
        if "origin_mm" in keepout:
            _validate_vec3(f"{label}.origin_mm", keepout["origin_mm"], errors)
        if shape == "box" and "size_mm" in keepout:
            size = keepout["size_mm"]
            _validate_vec3(f"{label}.size_mm", size, errors)
            if isinstance(size, list) and len(size) == 3 and not all(is_finite_real(v) and v > 0 for v in size):
                errors.append(f"{label}.size_mm: every size must be > 0")
        if shape == "cylinder":
            for key in ("diameter_mm", "length_mm"):
                if key in keepout:
                    _validate_positive(f"{label}.{key}", keepout[key], errors)
            if "axis" in keepout:
                _validate_vec3(f"{label}.axis", keepout["axis"], errors, unit_vector=True)
        if kind == "io_plug" and "direction" in keepout:
            _validate_vec3(f"{label}.direction", keepout["direction"], errors, unit_vector=True)


def _validate_part(record: Mapping[str, object], errors: List[str]) -> None:
    category = record.get("category")
    if "category" in record and not (type(category) is str and IDENTIFIER_RE.match(category)):
        errors.append(f"category: must match {IDENTIFIER_RE.pattern}")
    if "part_number" in record and not _is_nonempty_str(record["part_number"]):
        errors.append("part_number: must be a non-empty string")
    dims = record.get("max_dims_mm")
    if "max_dims_mm" in record:
        if not isinstance(dims, dict):
            errors.append("max_dims_mm: must be an object")
        else:
            _check_keys("max_dims_mm", dims, XYZ_KEYS, frozenset(XYZ_KEYS), errors)
            for axis in XYZ_KEYS:
                if axis in dims:
                    _validate_positive(f"max_dims_mm.{axis}", dims[axis], errors)
    _validate_joints(record.get("joints", []), errors)
    _validate_keepouts(record.get("keepouts", []), errors)


def _validate_supplier(record: Mapping[str, object], errors: List[str]) -> None:
    processes = _validate_process_list("processes", record.get("processes"), errors) if "processes" in record else []
    env = record.get("envelope_max_mm")
    if "envelope_max_mm" in record:
        if not isinstance(env, dict):
            errors.append("envelope_max_mm: must be an object")
        else:
            for proc in sorted(env, key=str):
                label = f"envelope_max_mm.{proc}"
                if proc not in processes:
                    errors.append(f"{label}: key must be one of this supplier's processes {processes}")
                box = env[proc]
                if not isinstance(box, dict):
                    errors.append(f"{label}: must be an object")
                    continue
                _check_keys(label, box, (), frozenset(XYZ_KEYS), errors)
                for axis in XYZ_KEYS:
                    if box.get(axis) is not None:
                        _validate_positive(f"{label}.{axis}", box[axis], errors)
    rules = record.get("rules", {})
    if not isinstance(rules, dict):
        errors.append("rules: must be an object")
        return
    for key in sorted(rules, key=str):
        label = f"rules.{key}"
        if not (type(key) is str and IDENTIFIER_RE.match(key)):
            errors.append(f"{label}: key must match {IDENTIFIER_RE.pattern}")
            continue
        rule = rules[key]
        if not isinstance(rule, dict):
            errors.append(f"{label}: must be an object")
            continue
        _check_keys(label, rule, RULE_REQUIRED, RULE_KEYS, errors)
        if "value" in rule and not is_finite_real(rule["value"]):
            errors.append(f"{label}.value: must be a finite number")
        if "unit" in rule and not _is_unit(rule["unit"]):
            errors.append(f"{label}.unit: {rule['unit']!r} is not a valid unit")
        if "comparator" in rule and not (type(rule["comparator"]) is str and rule["comparator"] in RULE_COMPARATORS):
            errors.append(f"{label}.comparator: must be one of {sorted(RULE_COMPARATORS)}")
        if "severity" in rule and not (type(rule["severity"]) is str and rule["severity"] in RULE_SEVERITIES):
            errors.append(f"{label}.severity: must be one of {sorted(RULE_SEVERITIES)}")
        if "description" in rule and not _is_nonempty_str(rule["description"]):
            errors.append(f"{label}.description: must be a non-empty string")
        proc = rule.get("process")
        if proc is not None and not (type(proc) is str and proc in processes):
            errors.append(f"{label}.process: must be null or one of this supplier's processes {processes}")
        cat = rule.get("material_category")
        if cat is not None and not (type(cat) is str and cat in MATERIAL_CATEGORIES):
            errors.append(f"{label}.material_category: must be null or one of {sorted(MATERIAL_CATEGORIES)}")


_KIND_VALIDATORS = {
    "machines": _validate_machine,
    "materials": _validate_material,
    "parts": _validate_part,
    "suppliers": _validate_supplier,
}


def validate_record(
    record: object, *, expected_kind: Optional[str] = None, expected_id: Optional[str] = None
) -> List[str]:
    if not isinstance(record, dict):
        return ["record: must be a JSON object"]
    errors: List[str] = []
    kind = record.get("kind")
    kind_ok = type(kind) is str and kind in LIBRARY_KINDS
    if "kind" in record and not kind_ok:
        errors.append(f"kind: must be one of {sorted(LIBRARY_KINDS)}")
    if expected_kind is not None and kind != expected_kind:
        errors.append(f"kind: {kind!r} does not match {expected_kind!r}")
    allowed = frozenset(COMMON_REQUIRED) | COMMON_OPTIONAL
    required: Tuple[str, ...] = COMMON_REQUIRED
    if kind_ok:
        allowed = allowed | frozenset(KIND_REQUIRED[kind]) | KIND_OPTIONAL[kind]
        required = COMMON_REQUIRED + KIND_REQUIRED[kind]
    _check_keys("record", record, required, allowed, errors)

    if "schema_version" in record and not (
        type(record["schema_version"]) is int and record["schema_version"] == SCHEMA_VERSION
    ):
        errors.append(f"schema_version: must be the integer {SCHEMA_VERSION}")
    record_id = record.get("id")
    if "id" in record and not is_valid_library_id(record_id):
        errors.append(f"id: {record_id!r} must match {LIBRARY_ID_RE.pattern} and not be a Windows reserved name")
    if expected_id is not None and record_id != expected_id:
        errors.append(f"id: {record_id!r} does not match the file name {expected_id!r}")
    if "name" in record and not _is_nonempty_str(record["name"]):
        errors.append("name: must be a non-empty string")
    status = record.get("status")
    if "status" in record and not _is_status(status):
        errors.append(f"status: must be one of {sorted(RECORD_STATUSES)}")
    if "source" in record:
        _validate_source("source", record["source"], status if _is_status(status) else None, errors)
    if "updated_at" in record and not is_valid_utc_timestamp(record["updated_at"]):
        errors.append(f"updated_at: must be a UTC timestamp {UTC_TIMESTAMP_FORMAT}")
    if "measurement_meta" in record:
        _validate_measurement_meta("measurement_meta", record["measurement_meta"], errors)
    elif status == "measured":
        errors.append("measurement_meta: is required when status is 'measured'")
    _validate_specs(record, errors)
    _validate_history(record, errors)
    if kind_ok:
        _KIND_VALIDATORS[kind](record, errors)
    return errors


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except (OSError, ValueError):
        return False


def is_within(path: Path, root: Path) -> bool:
    # 理由: 文字列の比較では、macOS の大文字小文字を区別しないボリュームや別の綴りのシンボリックリンクで判定がずれるため、実体の同一性で比べる
    real = Path(os.path.realpath(str(path)))
    return any(_same_file(ancestor, root) for ancestor in (real,) + tuple(real.parents))


def is_library_location(path: Path, library_dir: Path) -> bool:
    path = Path(os.path.abspath(str(path)))
    return (
        is_within(path, library_dir)
        or is_within(path.parent, library_dir)
        or _same_file(path.parent.parent, library_dir)
    )


def stored_record_errors(path: Path, library_dir: Path, kind: str, record: object) -> List[str]:
    path = Path(path)
    kind_dir = library_dir / kind
    errors: List[str] = []
    if not _same_file(path.parent, kind_dir):
        errors.append(f"{path}: a {kind} record must be stored under {kind_dir}")
    else:
        record_id = record.get("id") if isinstance(record, dict) else None
        if is_valid_library_id(record_id) and path.name != f"{record_id}.json":
            errors.append(f"{path}: id {record_id!r} does not match the file name {path.name!r}")
    if not is_within(path, library_dir):
        errors.append(f"{path} resolves outside the library {library_dir}")
    return errors


def _kind_dir(library_dir: Path, kind: str) -> Path:
    if kind not in LIBRARY_KINDS:
        raise LibraryError(f"unknown library kind {kind!r}; use one of {sorted(LIBRARY_KINDS)}")
    directory = library_dir / kind
    if directory.exists() and not is_within(directory, library_dir):
        raise LibraryError(f"{directory} resolves outside the library {library_dir}")
    return directory


def record_path(library_dir: Path, kind: str, record_id: str) -> Path:
    if not is_valid_library_id(record_id):
        raise LibraryError(f"invalid library id {record_id!r}; it must match {LIBRARY_ID_RE.pattern}")
    path = _kind_dir(library_dir, kind) / f"{record_id}.json"
    if path.exists() and not is_within(path, library_dir):
        raise LibraryError(f"{path} resolves outside the library {library_dir}")
    return path


def load_json_file(path: Path) -> object:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise LibraryError(f"{path}: cannot read: {exc}") from None
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise LibraryValidationError([f"{path}: invalid JSON: {exc}"]) from None


def load_record(library_dir: Path, kind: str, record_id: str) -> Dict[str, object]:
    path = record_path(library_dir, kind, record_id)
    if not path.is_file():
        raise LibraryNotFoundError(f"{kind}/{record_id} is not in the library ({path})")
    record = load_json_file(path)
    errors = validate_record(record, expected_kind=kind, expected_id=record_id)
    if errors:
        raise LibraryValidationError([f"{kind}/{record_id}: {e}" for e in errors])
    assert isinstance(record, dict)
    return record


@dataclass(frozen=True)
class LibraryEntry:
    kind: str
    id: str
    path: Path
    name: Optional[str]
    status: Optional[str]
    updated_at: Optional[str]
    errors: Tuple[str, ...]

    @property
    def valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> Dict[str, object]:
        return {
            "kind": self.kind,
            "id": self.id,
            "path": str(self.path),
            "name": self.name,
            "status": self.status,
            "updated_at": self.updated_at,
            "valid": self.valid,
            "errors": list(self.errors),
        }


def list_records(library_dir: Path, kinds: Optional[Sequence[str]] = None) -> List[LibraryEntry]:
    entries: List[LibraryEntry] = []
    for kind in sorted(LIBRARY_KINDS) if kinds is None else list(kinds):
        directory = _kind_dir(library_dir, kind)
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if path.name.startswith(".") or not path.name.lower().endswith(".json"):
                continue
            stem = path.stem
            try:
                record = load_json_file(path)
            except LibraryValidationError as exc:
                entries.append(LibraryEntry(kind, stem, path, None, None, None, exc.errors))
                continue
            except LibraryError as exc:
                entries.append(LibraryEntry(kind, stem, path, None, None, None, (str(exc),)))
                continue
            errors = stored_record_errors(path, library_dir, kind, record)
            errors.extend(validate_record(record, expected_kind=kind))
            meta = record if isinstance(record, dict) else {}
            entries.append(
                LibraryEntry(
                    kind,
                    stem,
                    path,
                    meta.get("name") if _is_nonempty_str(meta.get("name")) else None,
                    meta.get("status") if _is_status(meta.get("status")) else None,
                    meta.get("updated_at") if is_valid_utc_timestamp(meta.get("updated_at")) else None,
                    tuple(errors),
                )
            )
    return entries


def _library_lock(library_dir: Path, timeout_sec: float) -> env_setup.SetupFileLock:
    return env_setup.SetupFileLock(
        library_dir / LOCK_FILENAME, library_dir / LOCK_INFO_FILENAME, timeout_sec=timeout_sec
    )


def stamp_record(record: Mapping[str, object], now: Optional[str] = None) -> Dict[str, object]:
    stamped = copy.deepcopy(dict(record))
    stamped["updated_at"] = env_setup.utc_now_iso() if now is None else now
    return stamped


@dataclass(frozen=True)
class PutResult:
    kind: str
    id: str
    path: Path
    overwritten: bool
    updated_at: str


def put_record(
    library_dir: Path,
    kind: str,
    record: object,
    *,
    overwrite: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SEC,
    now: Optional[str] = None,
) -> PutResult:
    if kind not in LIBRARY_KINDS:
        raise LibraryError(f"unknown library kind {kind!r}; use one of {sorted(LIBRARY_KINDS)}")
    if not isinstance(record, dict):
        raise LibraryValidationError(["record: must be a JSON object"])
    stamped = stamp_record(record, now)
    errors = validate_record(stamped, expected_kind=kind)
    if errors:
        raise LibraryValidationError(errors)
    record_id = stamped["id"]
    assert isinstance(record_id, str)
    path = record_path(library_dir, kind, record_id)
    with _library_lock(library_dir, lock_timeout):
        path.parent.mkdir(parents=True, exist_ok=True)
        path = record_path(library_dir, kind, record_id)
        existed = path.exists()
        if existed and not overwrite:
            raise LibraryConflictError(f"{kind}/{record_id} already exists ({path}); pass --overwrite to replace it")
        env_setup.atomic_write_json(path, stamped)
    return PutResult(kind, record_id, path, existed, str(stamped["updated_at"]))


@dataclass(frozen=True)
class CouponRow:
    line: int
    coupon_id: str
    target_kind: str
    target_id: str
    param_key: str
    unit: str
    samples: Tuple[float, float, float]
    adopted_value: float
    instrument: str
    conditions: str
    measured_date: str

    def identity(self) -> Tuple[object, ...]:
        return (self.coupon_id, self.measured_date, list(self.samples), self.adopted_value)

    def measurement_meta(self) -> Dict[str, object]:
        return {
            "measured_date": self.measured_date,
            "instrument": self.instrument,
            "sample_count": len(self.samples),
            "conditions": self.conditions,
            "samples": list(self.samples),
            "coupon_id": self.coupon_id,
        }


def _parse_float_cell(label: str, raw: str, errors: List[str]) -> Optional[float]:
    text = raw.strip()
    if not CSV_DECIMAL_RE.match(text):
        errors.append(f"{label}: {raw!r} is not a decimal number")
        return None
    value = float(text)
    if not math.isfinite(value):
        errors.append(f"{label}: {raw!r} is not a finite number")
        return None
    return value


def _parse_coupon_row(line: int, row: Mapping[str, Optional[str]], errors: List[str]) -> Optional[CouponRow]:
    before = len(errors)
    cells: Dict[str, str] = {}
    for header in COUPON_CSV_HEADERS:
        raw = row.get(header)
        cells[header] = "" if raw is None else raw
    label = f"coupons.csv line {line}"
    if None in row:
        errors.append(f"{label}: has more cells than headers")
    for header in COUPON_CSV_HEADERS:
        if header != "adopted_value" and cells[header].strip() == "":
            errors.append(f"{label}: '{header}' is empty")
    coupon_id = cells["coupon_id"].strip()
    if coupon_id and not _is_coupon_id(coupon_id):
        errors.append(f"{label}.coupon_id: must be a single-line string of 1..{MAX_COUPON_ID_LENGTH} chars")
    target_kind = cells["target_kind"].strip()
    if target_kind and target_kind not in LIBRARY_KINDS:
        errors.append(f"{label}.target_kind: {target_kind!r} must be one of {sorted(LIBRARY_KINDS)}")
    target_id = cells["target_id"].strip()
    if target_id and not is_valid_library_id(target_id):
        errors.append(f"{label}.target_id: {target_id!r} is not a valid library id")
    param_key = cells["param_key"].strip()
    if param_key and not _is_spec_key(param_key):
        errors.append(f"{label}.param_key: {param_key!r} must match {IDENTIFIER_RE.pattern} and not be reserved")
    unit = cells["unit"].strip()
    if unit and unit not in VALID_UNITS:
        errors.append(f"{label}.unit: {unit!r} is not a valid unit")
    samples: List[float] = []
    for key in ("m1", "m2", "m3"):
        if cells[key].strip():
            value = _parse_float_cell(f"{label}.{key}", cells[key], errors)
            if value is not None:
                samples.append(value)
    adopted: Optional[float] = None
    if cells["adopted_value"].strip():
        adopted = _parse_float_cell(f"{label}.adopted_value", cells["adopted_value"], errors)
    elif len(samples) == 3:
        adopted = round(sum(samples) / 3.0, ADOPTED_VALUE_DIGITS)
        if not math.isfinite(adopted):
            errors.append(f"{label}.adopted_value: m1 + m2 + m3 overflows; enter adopted_value directly")
            adopted = None
    for key in ("instrument", "conditions"):
        if not _is_single_line(cells[key]):
            errors.append(f"{label}.{key}: must be a single line")
    measured_date = cells["measured_date"].strip()
    if measured_date and not _is_valid_date(measured_date):
        errors.append(f"{label}.measured_date: {measured_date!r} must be a real date YYYY-MM-DD")
    if len(errors) != before or adopted is None or len(samples) != 3:
        return None
    return CouponRow(
        line=line,
        coupon_id=coupon_id,
        target_kind=target_kind,
        target_id=target_id,
        param_key=param_key,
        unit=unit,
        samples=(samples[0], samples[1], samples[2]),
        adopted_value=adopted,
        instrument=cells["instrument"].strip(),
        conditions=cells["conditions"].strip(),
        measured_date=measured_date,
    )


def _is_blank_row(row: Mapping[Optional[str], object]) -> bool:
    for value in row.values():
        cells = value if isinstance(value, list) else [value]
        if any(type(cell) is str and cell.strip() for cell in cells):
            return False
    return True


def read_coupons_csv(csv_path: Path) -> List[CouponRow]:
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh, strict=True)
            headers = list(reader.fieldnames or [])
            errors: List[str] = []
            named = [h for h in headers if h.strip()]
            duplicated = sorted({h for h in named if named.count(h) > 1})
            if duplicated:
                errors.append(f"coupons.csv: duplicate headers {duplicated}")
            missing = [h for h in COUPON_CSV_HEADERS if h not in headers]
            if missing:
                errors.append(f"coupons.csv: missing headers {missing}")
            if errors:
                raise LibraryValidationError(errors)
            rows: List[CouponRow] = []
            for row in reader:
                if _is_blank_row(row):
                    continue
                parsed = _parse_coupon_row(reader.line_num, row, errors)
                if parsed is not None:
                    rows.append(parsed)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise LibraryError(f"{csv_path}: cannot read: {exc}") from None
    if errors:
        raise LibraryValidationError(errors)
    return rows


def _effective(spec: Mapping[str, object], record: Mapping[str, object], key: str) -> object:
    return spec.get(key, record.get(key))


def _archived_spec(spec: Mapping[str, object], record: Mapping[str, object]) -> Dict[str, object]:
    archived = copy.deepcopy(dict(spec))
    status = _effective(spec, record, "status")
    archived["status"] = status
    archived["source"] = copy.deepcopy(_effective(spec, record, "source"))
    if status == "measured":
        archived["measurement_meta"] = copy.deepcopy(_effective(spec, record, "measurement_meta"))
    return archived


def _spec_identity(spec: Mapping[str, object], record: Optional[Mapping[str, object]]) -> Optional[Tuple[object, ...]]:
    status = spec.get("status", record.get("status") if record is not None else None)
    if status != "measured":
        return None
    meta = spec.get("measurement_meta", record.get("measurement_meta") if record is not None else None)
    if not isinstance(meta, dict):
        return None
    return (meta.get("coupon_id"), meta.get("measured_date"), meta.get("samples"), spec.get("value"))


@dataclass(frozen=True)
class CouponOutcome:
    line: int
    coupon_id: str
    target: str
    param_key: str
    action: str
    value: float

    def to_dict(self) -> Dict[str, object]:
        return {
            "line": self.line,
            "coupon_id": self.coupon_id,
            "target": self.target,
            "param_key": self.param_key,
            "action": self.action,
            "value": self.value,
        }


def apply_coupon_row(record: Dict[str, object], row: CouponRow, now: str, csv_name: str) -> str:
    specs = record.setdefault("specs", {})
    assert isinstance(specs, dict)
    current = specs.get(row.param_key)
    history = record.setdefault("measurement_history", [])
    assert isinstance(history, list)
    if isinstance(current, dict):
        if current.get("unit") != row.unit:
            raise LibraryValidationError(
                [
                    f"coupons.csv line {row.line}: unit {row.unit!r} does not match "
                    f"{row.target_kind}/{row.target_id} specs.{row.param_key}.unit {current.get('unit')!r}"
                ]
            )
        identity = row.identity()
        if _spec_identity(current, record) == identity:
            return "unchanged"
        for entry in history:
            if (
                isinstance(entry, dict)
                and entry.get("param_key") == row.param_key
                and isinstance(entry.get("spec"), dict)
                and _spec_identity(entry["spec"], None) == identity
            ):
                return "already_in_history"
        current_meta = _effective(current, record, "measurement_meta")
        if (
            _effective(current, record, "status") == "measured"
            and isinstance(current_meta, dict)
            and type(current_meta.get("measured_date")) is str
            and row.measured_date < current_meta["measured_date"]
        ):
            return "older_than_current"
        history.append({"param_key": row.param_key, "archived_at": now, "spec": _archived_spec(current, record)})
        same_key = [i for i, e in enumerate(history) if isinstance(e, dict) and e.get("param_key") == row.param_key]
        for index in reversed(same_key[: max(0, len(same_key) - MAX_HISTORY_PER_KEY)]):
            del history[index]
        updated = {k: copy.deepcopy(v) for k, v in current.items() if k in ("label", "label_ja", "tolerance")}
        action = "updated"
    else:
        updated = {}
        action = "added"
    updated.update(
        value=row.adopted_value,
        unit=row.unit,
        status="measured",
        source={"citation": f"{csv_name}#{row.coupon_id}", "accessed_or_measured_date": row.measured_date},
        measurement_meta=row.measurement_meta(),
    )
    if "tolerance" in updated:
        tol_errors: List[str] = []
        _validate_tolerance(
            f"coupons.csv line {row.line}: {row.target_kind}/{row.target_id} specs.{row.param_key}.tolerance",
            updated["tolerance"],
            fixed_value=row.adopted_value,
            errors=tol_errors,
        )
        if tol_errors:
            raise LibraryValidationError(tol_errors)
    specs[row.param_key] = updated
    return action


def record_coupon_measurements(
    library_dir: Path,
    csv_path: Path,
    *,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SEC,
    now: Optional[str] = None,
) -> List[CouponOutcome]:
    rows = read_coupons_csv(csv_path)
    stamp = env_setup.utc_now_iso() if now is None else now
    with _library_lock(library_dir, lock_timeout):
        records: Dict[Tuple[str, str], Dict[str, object]] = {}
        for row in rows:
            key = (row.target_kind, row.target_id)
            if key not in records:
                records[key] = load_record(library_dir, row.target_kind, row.target_id)
        outcomes: List[CouponOutcome] = []
        changed: Dict[Tuple[str, str], bool] = {}
        for row in rows:
            key = (row.target_kind, row.target_id)
            action = apply_coupon_row(records[key], row, stamp, Path(csv_path).name)
            if action in ("added", "updated"):
                changed[key] = True
            outcomes.append(
                CouponOutcome(
                    row.line, row.coupon_id, f"{row.target_kind}/{row.target_id}", row.param_key, action,
                    row.adopted_value,
                )
            )
        errors: List[str] = []
        for key in sorted(changed):
            records[key]["updated_at"] = stamp
            errors.extend(f"{key[0]}/{key[1]}: {e}" for e in validate_record(records[key]))
        if errors:
            raise LibraryValidationError(errors)
        for key in sorted(changed):
            env_setup.atomic_write_json(record_path(library_dir, key[0], key[1]), records[key])
    return outcomes


def _default_label(key: str) -> str:
    text = key.replace("_", " ")
    return text[:1].upper() + text[1:]


def _fab_item(kind: str, record: Mapping[str, object], key: str, spec: Mapping[str, object]) -> Dict[str, object]:
    status = _effective(spec, record, "status")
    source = _effective(spec, record, "source")
    assert isinstance(source, dict) and isinstance(status, str)
    record_id = record["id"]
    source_ref: Dict[str, object] = {
        "library_kind": kind,
        "library_id": record_id,
        "citation": source["citation"],
    }
    for ref_key in ("url", "version_or_year"):
        if ref_key in source:
            source_ref[ref_key] = source[ref_key]
    if status == "measured":
        meta = _effective(spec, record, "measurement_meta")
        assert isinstance(meta, dict)
        source_ref.update(
            recorded_at=meta["measured_date"],
            instrument=meta["instrument"],
            sample_count=meta["sample_count"],
            conditions=meta["conditions"],
        )
    else:
        source_ref["recorded_at"] = source["accessed_or_measured_date"]
    item: Dict[str, object] = {
        "value": spec["value"],
        "unit": spec["unit"],
        "status": status,
        "basis": f"{kind}/{record_id}: {source['citation']}",
        "label": spec.get("label", _default_label(key)),
    }
    for opt in ("label_ja", "tolerance"):
        if opt in spec:
            item[opt] = copy.deepcopy(spec[opt])
    item["source_ref"] = source_ref
    return item


@dataclass(frozen=True)
class FabSnapshot:
    fab: Dict[str, Dict[str, object]]
    sources: Tuple[str, ...]
    conflicts: Tuple[Dict[str, object], ...]

    def to_dict(self) -> Dict[str, object]:
        return {"fab": self.fab, "sources": list(self.sources), "conflicts": list(self.conflicts)}


def _priority(kind: str, status: str) -> Tuple[int, int]:
    return (STATUS_PRIORITY.index(status), SNAPSHOT_KIND_PRIORITY.index(kind))


def build_fab_entries(records: Sequence[Tuple[str, Mapping[str, object]]]) -> FabSnapshot:
    candidates: Dict[str, List[Tuple[Tuple[int, int], str, Dict[str, object]]]] = {}
    sources: List[str] = []
    for kind, record in records:
        if kind not in SNAPSHOT_KIND_PRIORITY:
            raise LibraryError(f"fab snapshots take machines, materials or suppliers, not {kind!r}")
        errors = validate_record(record, expected_kind=kind)
        if errors:
            rid = record.get("id") if isinstance(record, dict) else None
            raise LibraryValidationError([f"{kind}/{rid}: {e}" for e in errors])
        origin = f"{kind}/{record['id']}"
        if origin in sources:
            raise LibraryError(f"{origin} is given twice")
        sources.append(origin)
        specs = record.get("specs", {})
        assert isinstance(specs, dict)
        for key in sorted(specs):
            item = _fab_item(kind, record, key, specs[key])
            candidates.setdefault(key, []).append((_priority(kind, str(item["status"])), origin, item))
    unit_clashes = [
        f"{key}: the same key has different units "
        + ", ".join(f"{origin}={item['unit']}" for _, origin, item in candidates[key])
        for key in sorted(candidates)
        if len({item["unit"] for _, _, item in candidates[key]}) > 1
    ]
    if unit_clashes:
        raise LibraryValidationError(unit_clashes)
    fab: Dict[str, Dict[str, object]] = {}
    conflicts: List[Dict[str, object]] = []
    for key in sorted(candidates):
        ranked = sorted(candidates[key], key=lambda c: c[0])
        fab[key] = ranked[0][2]
        if len(ranked) > 1:
            conflicts.append(
                {
                    "key": key,
                    "chosen": {"from": ranked[0][1], "status": ranked[0][2]["status"], "value": ranked[0][2]["value"],
                               "unit": ranked[0][2]["unit"]},
                    "dropped": [
                        {"from": c[1], "status": c[2]["status"], "value": c[2]["value"], "unit": c[2]["unit"]}
                        for c in ranked[1:]
                    ],
                }
            )
    return FabSnapshot(fab=fab, sources=tuple(sources), conflicts=tuple(conflicts))


def snapshot_fab_entries(
    library_dir: Path,
    *,
    machine_id: Optional[str] = None,
    material_id: Optional[str] = None,
    supplier_id: Optional[str] = None,
) -> FabSnapshot:
    wanted = [("machines", machine_id), ("materials", material_id), ("suppliers", supplier_id)]
    picked = [(kind, rid) for kind, rid in wanted if rid is not None]
    if not picked:
        raise LibraryError("give at least one of machine, material or supplier")
    return build_fab_entries([(kind, load_record(library_dir, kind, rid)) for kind, rid in picked])
