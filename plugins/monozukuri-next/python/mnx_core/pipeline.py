from __future__ import annotations

import csv
import dataclasses
import importlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union
from xml.sax.saxutils import escape as _xml_escape

from . import audit_manifest as am
from . import env_setup
from . import section_render as sr
from .audit_run import AUDIT_MANIFEST_NAME, REPORT_NAME, pro_tier_findings
from .cad import (
    FREE_EXPORT_FORMATS,
    KERF_MODES,
    CadError,
    CadGeometryError,
    CadSafetyError,
    CadValidationError,
    Keepout,
    _validate_part_key,
    export_free_formats,
    normalize_project_output,
)
from .checks_report import PRO_CHECK_IDS, assemble_checks_report, list_checkers
from .library_store import COUPON_CSV_HEADERS
from .params_dag import (
    LIBRARY_ID_RE,
    UNCERTAIN_STATUSES,
    VALID_PROCESSES,
    VERSION_RE,
    CheckFinding,
    ParamsCycleError,
    ParamsError,
    ParamsValidationError,
    _no_duplicate_keys,
    _reject_constant,
    check_k7,
    evaluate_params,
    is_windows_reserved_stem,
    load_params_doc,
    validate_params_doc,
)
from .safe_expr import is_finite_real

__all__ = [
    "BuildVersionResult",
    "ImportedCotsStep",
    "PipelineError",
    "PipelineExecutionError",
    "PipelineGeometryError",
    "PipelineTierError",
    "PipelineValidationError",
    "ScaffoldResult",
    "build_project_version",
    "import_cots_step",
    "merge_native_audit_manifest",
    "render_assembly_views",
    "scaffold_project",
]

Vec3 = Tuple[float, float, float]

PROJECT_SCHEMA_VERSION = 1
PROJECT_KEYS = frozenset(
    {"schema_version", "title", "slug", "tier", "default_lang", "expertise", "processes", "target_suppliers"}
)
PROJECT_REQUIRED_KEYS = ("schema_version", "title", "slug", "tier", "default_lang", "expertise", "processes")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
LANG_CHOICES = frozenset({"en", "ja"})
EXPERTISE_CHOICES = frozenset({"standard", "expert"})
TIER_CHOICES = frozenset({"auto", "free", "pro"})
COTS_MODES = frozenset({"largest_solid", "fuse", "aabb"})
MERGE_TOL = 1e-5
LARGEST_SOLID_VOL_TOL = 1e-6

PREVIEW_CANVAS_PX = 640
PLAN_CANVAS_W = 960
PLAN_CANVAS_H = 640
CREASE_ANGLE_RAD = math.radians(25.0)
LEGEND_MAX_PARTS = 12
MFG_PALETTE: Tuple[str, ...] = (
    "#3b82f6", "#2563eb", "#0284c7", "#0d9488", "#6366f1", "#4f46e5",
    "#0891b2", "#2563eb", "#7c3aed", "#059669", "#d97706", "#db2777",
)
COLOR_COTS = "#64748b"
COLOR_PCB = "#15803d"
COLOR_FASTENER = "#94a3b8"

AXIS_FIELD_NAMES = frozenset({"axis", "direction", "up_axis", "set_screw_axis", "flat_normal"})
KEEP_NULL_FASTENER_KEYS = frozenset({"hole_depth_mm"})
KEEP_NULL_KEEPOUT_KEYS = frozenset({"parent_part", "interface_id", "direction", "up_axis"})

_ACTIVE_CONTEXT = threading.local()
_PRO_EXPORT_HOOK: Optional[Callable[..., Dict[str, object]]] = None


class PipelineError(ValueError):
    pass


class PipelineValidationError(PipelineError):
    pass


class PipelineExecutionError(PipelineError):
    pass


class PipelineGeometryError(PipelineError):
    pass


class PipelineTierError(PipelineError):
    pass


@dataclass(frozen=True)
class ScaffoldResult:
    project_dir: Path
    version: str
    created_files: Tuple[str, ...]
    git_initialized: bool


@dataclass(frozen=True)
class ImportedCotsStep:
    part_key: str
    solid: Any
    envelope_keepout: Keepout
    source_solid_count: int
    aabb_min_mm: Tuple[float, float, float]
    aabb_max_mm: Tuple[float, float, float]


@dataclass(frozen=True)
class BuildVersionResult:
    project_dir: Path
    version: str
    tier_evaluated: str
    gate_passed: bool
    summary: Mapping[str, int]
    exported_files: Tuple[Mapping[str, object], ...]
    view_files: Tuple[str, ...]
    report_path: Path
    audit_manifest_path: Path
    unverified_critical_fits: Tuple[str, ...]
    warnings: Tuple[str, ...]


def register_pro_exporter(exporter: Callable[..., Dict[str, object]]) -> None:
    global _PRO_EXPORT_HOOK
    if not callable(exporter):
        raise PipelineValidationError("Pro exporter hook must be callable")
    if _PRO_EXPORT_HOOK is not None and _PRO_EXPORT_HOOK is not exporter:
        raise PipelineValidationError("Pro exporter hook is already registered with a different callable")
    _PRO_EXPORT_HOOK = exporter


def get_pro_exporter() -> Optional[Callable[..., Dict[str, object]]]:
    return _PRO_EXPORT_HOOK


def _check_not_legacy(path: Union[Path, str], label: str) -> Path:
    raw = str(path)
    if not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise PipelineValidationError(f"{label} must be a valid single-line path, got {raw!r}")
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    resolved = Path(os.path.realpath(str(expanded)))
    if len(resolved.parts) <= 1:
        raise PipelineValidationError(f"{label} must not be the filesystem root: {resolved}")
    legacy_resolved = Path(os.path.realpath(str(Path.home() / ".monozukuri")))
    cand_fold = tuple(part.casefold() for part in resolved.parts)
    leg_fold = tuple(part.casefold() for part in legacy_resolved.parts)
    if len(cand_fold) >= len(leg_fold) and cand_fold[: len(leg_fold)] == leg_fold:
        raise PipelineValidationError(
            f"{label} must not point to or inside legacy ~/.monozukuri: {raw!r} -> {resolved}"
        )
    return resolved


def _is_inside_root(candidate: Path, root: Path) -> bool:
    cand_real = Path(os.path.realpath(str(candidate)))
    root_real = Path(os.path.realpath(str(root)))
    for ancestor in (cand_real, *cand_real.parents):
        try:
            if os.path.samefile(ancestor, root_real):
                return True
        except OSError:
            continue
    cand_fold = tuple(p.casefold() for p in cand_real.parts)
    root_fold = tuple(p.casefold() for p in root_real.parts)
    return len(cand_fold) >= len(root_fold) and cand_fold[: len(root_fold)] == root_fold


def _checked_project_file(
    project_root: Path, rel_path: Union[Path, str], label: str, *, must_exist: bool = True
) -> Path:
    raw = str(rel_path)
    if not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise PipelineValidationError(f"{label}: invalid path {raw!r}")
    p = Path(raw).expanduser()
    candidate = p if p.is_absolute() else project_root / p
    resolved = _check_not_legacy(candidate, label)
    if not _is_inside_root(resolved, project_root):
        raise PipelineValidationError(f"{label}: path escapes project boundary {project_root}: {raw!r}")
    if must_exist and not resolved.is_file():
        raise PipelineValidationError(f"{label}: file not found: {resolved}")
    return resolved


@contextmanager
def _active_project_root(root: Path) -> Iterator[None]:
    prev = getattr(_ACTIVE_CONTEXT, "project_root", None)
    _ACTIVE_CONTEXT.project_root = Path(os.path.realpath(str(root)))
    try:
        yield
    finally:
        _ACTIVE_CONTEXT.project_root = prev


def _read_json_strict(path: Path, label: str) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise PipelineValidationError(f"{label} ({path}): cannot read: {exc}") from None
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise PipelineValidationError(f"{label} ({path}): invalid JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise PipelineValidationError(f"{label} ({path}): must be a JSON object")
    return doc


def _validate_project_doc(doc: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(doc, Mapping):
        raise PipelineValidationError("project.json must be a JSON object")
    unknown = sorted(str(k) for k in doc if k not in PROJECT_KEYS)
    if unknown:
        raise PipelineValidationError(f"project.json has unknown keys: {unknown}")
    missing = [k for k in PROJECT_REQUIRED_KEYS if k not in doc]
    if missing:
        raise PipelineValidationError(f"project.json is missing required keys: {missing}")
    if type(doc["schema_version"]) is not int or doc["schema_version"] != PROJECT_SCHEMA_VERSION:
        raise PipelineValidationError(f"project.json schema_version must be integer {PROJECT_SCHEMA_VERSION}")
    title = doc["title"]
    if type(title) is not str or not title.strip():
        raise PipelineValidationError("project.json title must be a non-empty string")
    slug = doc["slug"]
    if type(slug) is not str or not SLUG_RE.match(slug) or is_windows_reserved_stem(slug):
        raise PipelineValidationError(f"project.json slug is invalid: {slug!r}")
    tier = doc["tier"]
    if type(tier) is not int or tier not in (1, 2, 3):
        raise PipelineValidationError(f"project.json tier must be integer 1, 2, or 3, got {tier!r}")
    lang = doc["default_lang"]
    if type(lang) is not str or lang not in LANG_CHOICES:
        raise PipelineValidationError(f"project.json default_lang must be one of {sorted(LANG_CHOICES)}, got {lang!r}")
    expertise = doc["expertise"]
    if type(expertise) is not str or expertise not in EXPERTISE_CHOICES:
        raise PipelineValidationError(
            f"project.json expertise must be one of {sorted(EXPERTISE_CHOICES)}, got {expertise!r}"
        )
    procs = doc["processes"]
    if not isinstance(procs, list) or not procs or not all(type(p) is str and p in VALID_PROCESSES for p in procs):
        raise PipelineValidationError(f"project.json processes must be a non-empty list of {sorted(VALID_PROCESSES)}")
    if len(set(procs)) != len(procs):
        raise PipelineValidationError(f"project.json processes must not contain duplicates: {procs!r}")
    suppliers = doc.get("target_suppliers", [])
    if not isinstance(suppliers, list) or not all(
        type(s) is str and LIBRARY_ID_RE.match(s) and not is_windows_reserved_stem(s) for s in suppliers
    ):
        raise PipelineValidationError("project.json target_suppliers must be a list of valid library IDs")
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "title": title,
        "slug": slug,
        "tier": tier,
        "default_lang": lang,
        "expertise": expertise,
        "processes": list(procs),
        "target_suppliers": list(suppliers),
    }


def _slugify(title: str) -> str:
    raw = re.sub(r"[^a-z0-9_-]+", "-", title.strip().lower()).strip("_-")
    raw = re.sub(r"-{2,}", "-", raw)[:64].rstrip("_-")
    if not raw or not SLUG_RE.match(raw) or is_windows_reserved_stem(raw):
        return "project"
    return raw


def _make_fab_item(value: float, unit: str, label: str, label_ja: str, basis: str, lang: str) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "value": value,
        "unit": unit,
        "status": "initial",
        "basis": basis,
        "label": label,
    }
    if lang == "ja":
        item["label_ja"] = label_ja
    return item


def _build_initial_fab(processes: Sequence[str], lang: str) -> Dict[str, Dict[str, Any]]:
    fab: Dict[str, Dict[str, Any]] = {}

    def put(key: str, value: float, unit: str, label: str, label_ja: str, basis: str) -> None:
        if key not in fab:
            fab[key] = _make_fab_item(value, unit, label, label_ja, basis, lang)

    for proc in processes:
        if proc in ("fdm", "sla", "sls"):
            put("bed_x", 220.0, "mm", "Build volume X", "造形範囲 X", "Standard desktop 3D printer envelope X")
            put("bed_y", 220.0, "mm", "Build volume Y", "造形範囲 Y", "Standard desktop 3D printer envelope Y")
            put("bed_z", 220.0, "mm", "Build volume Z", "造形範囲 Z", "Standard desktop 3D printer envelope Z")
            put("clr_fit", 0.20, "mm", "Locating fit clearance", "はめあいクリアランス", "Initial locating fit clearance")
            put("hole_xy_comp", 0.15, "mm", "XY hole diameter compensation", "XY 穴径補正", "Initial XY hole shrinkage compensation")
            put("insert_hole_m3", 4.0, "mm", "M3 heat-set insert pilot diameter", "M3 インサート下穴径", "Initial M3 heat-set insert pilot hole")
            put("insert_len_m3", 5.7, "mm", "M3 heat-set insert length", "M3 インサート長さ", "Standard M3 heat-set insert length")
            if proc == "fdm":
                put("nozzle_d", 0.4, "mm", "Nozzle diameter", "ノズル径", "Standard 0.4 mm FDM nozzle")
                put("layer_h", 0.2, "mm", "Layer height", "レイヤーの高さ", "Standard 0.2 mm FDM layer height")
        elif proc == "laser":
            put("laser_x", 400.0, "mm", "Laser bed X", "加工範囲 X", "Standard desktop laser bed X")
            put("laser_y", 300.0, "mm", "Laser bed Y", "加工範囲 Y", "Standard desktop laser bed Y")
            put("kerf_mm", 0.15, "mm", "Laser kerf width", "カーフ幅", "Initial laser kerf width")
            put("slot_fit_mm", 0.05, "mm", "Slot fit clearance", "スロットはめあいクリアランス", "Initial tab-slot clearance")
            put("sheet_t", 3.0, "mm", "Sheet thickness", "板厚", "Nominal 3.0 mm sheet stock")
        elif proc == "cnc_2d":
            put("envelope_x", 300.0, "mm", "CNC 2D envelope X", "加工範囲 X", "Standard desktop CNC work area X")
            put("envelope_y", 300.0, "mm", "CNC 2D envelope Y", "加工範囲 Y", "Standard desktop CNC work area Y")
            put("envelope_z", 50.0, "mm", "CNC 2D envelope Z", "加工範囲 Z", "Standard desktop CNC work height Z")
            put("slot_fit_mm", 0.05, "mm", "Slot fit clearance", "スロットはめあいクリアランス", "Initial CNC 2D slot clearance")
            put("sheet_t", 3.0, "mm", "Sheet thickness", "板厚", "Nominal 3.0 mm plate stock")
            put("cnc_min_tool_r", 1.5, "mm", "Minimum internal corner radius", "最小内隅R", "3.0 mm endmill radius")
        elif proc in ("cnc_mill", "cnc_turn"):
            put("envelope_x", 200.0, "mm", "CNC envelope X", "加工範囲 X", "Standard CNC machining envelope X")
            put("envelope_y", 200.0, "mm", "CNC envelope Y", "加工範囲 Y", "Standard CNC machining envelope Y")
            put("envelope_z", 100.0, "mm", "CNC envelope Z", "加工範囲 Z", "Standard CNC machining envelope Z")
            put("clr_fit", 0.05, "mm", "Locating fit clearance", "はめあいクリアランス", "Initial machined clearance fit")
            put("cnc_min_tool_r", 1.5, "mm", "Minimum internal corner radius", "最小内隅R", "3.0 mm endmill radius")
        elif proc == "sheet_metal":
            put("envelope_x", 300.0, "mm", "Sheet metal envelope X", "加工範囲 X", "Standard sheet metal envelope X")
            put("envelope_y", 300.0, "mm", "Sheet metal envelope Y", "加工範囲 Y", "Standard sheet metal envelope Y")
            put("envelope_z", 100.0, "mm", "Sheet metal envelope Z", "加工範囲 Z", "Standard sheet metal envelope Z")
            put("sheet_t", 1.5, "mm", "Sheet thickness", "板厚", "Nominal 1.5 mm sheet metal thickness")
            put("bend_r_min", 1.5, "mm", "Minimum bend inside radius", "最小曲げ内半径", "1.0x sheet thickness minimum bend radius")
            put("k_factor", 0.44, "ratio", "Sheet metal K-factor", "Kファクター", "Standard air-bending K-factor")
    return fab


def _build_initial_model_py(primary_process: str) -> str:
    if primary_process in ("laser", "cnc_2d", "sheet_metal"):
        mat = {"laser": "acrylic", "cnc_2d": "wood_engineered", "sheet_metal": "aluminum"}[primary_process]
        laser_safe_arg = "True" if primary_process == "laser" else "None"
        kerf_expr = "P.kerf_mm" if primary_process == "laser" else "0.0"
        slot_expr = "P.slot_fit_mm" if primary_process in ("laser", "cnc_2d") else "0.0"
        return (
            "from __future__ import annotations\n\n"
            "from build123d import Align, Box, Rectangle\n"
            "from mnx_cad import AssemblyResult, FlatPatternEntry, PartEntry, build_skeleton\n\n\n"
            "def build_project(prm):\n"
            "    P = prm.P\n\n"
            "    skel = build_skeleton(\n"
            "        body_w=P.body_w,\n"
            "        body_d=P.body_d,\n"
            "        sheet_t=P.sheet_t,\n"
            "    )\n\n"
            "    base_solid = Box(\n"
            "        skel.body_w,\n"
            "        skel.body_d,\n"
            "        skel.sheet_t,\n"
            "        align=(Align.CENTER, Align.CENTER, Align.MIN),\n"
            "    )\n"
            "    outer_wire = Rectangle(skel.body_w, skel.body_d).wire()\n\n"
            "    parts = (\n"
            "        PartEntry(\n"
            "            key=\"base\",\n"
            "            solid=base_solid,\n"
            "            role=\"manufactured\",\n"
            f"            process={primary_process!r},\n"
            f"            material_category={mat!r},\n"
            f"            laser_safe={laser_safe_arg},\n"
            "        ),\n"
            "    )\n"
            "    flat_patterns = (\n"
            "        FlatPatternEntry(\n"
            "            part_key=\"base\",\n"
            f"            process={primary_process!r},\n"
            "            outer_wires=(outer_wire,),\n"
            "            inner_wires=(),\n"
            "            thickness_mm=skel.sheet_t,\n"
            f"            kerf_mm={kerf_expr},\n"
            f"            slot_fit_mm={slot_expr},\n"
            f"            laser_safe={laser_safe_arg},\n"
            "        ),\n"
            "    )\n"
            "    return AssemblyResult(skeleton=skel, parts=parts, flat_patterns=flat_patterns)\n"
        )

    mat_map = {
        "fdm": "thermoplastic",
        "sla": "thermoset_resin",
        "sls": "thermoplastic",
        "cnc_mill": "aluminum",
        "cnc_turn": "aluminum",
    }
    mat = mat_map.get(primary_process, "other")
    print_up_line = "            print_up=(0.0, 0.0, 1.0),\n" if primary_process in ("fdm", "sla", "sls") else ""
    return (
        "from __future__ import annotations\n\n"
        "from build123d import Align, Box\n"
        "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n\n\n"
        "def build_project(prm):\n"
        "    P = prm.P\n\n"
        "    skel = build_skeleton(\n"
        "        body_w=P.body_w,\n"
        "        body_d=P.body_d,\n"
        "        body_h=P.body_h,\n"
        "    )\n\n"
        "    base_solid = Box(\n"
        "        skel.body_w,\n"
        "        skel.body_d,\n"
        "        skel.body_h,\n"
        "        align=(Align.CENTER, Align.CENTER, Align.MIN),\n"
        "    )\n\n"
        "    parts = (\n"
        "        PartEntry(\n"
        "            key=\"base\",\n"
        "            solid=base_solid,\n"
        "            role=\"manufactured\",\n"
        f"            process={primary_process!r},\n"
        f"            material_category={mat!r},\n"
        f"{print_up_line}"
        "        ),\n"
        "    )\n"
        "    return AssemblyResult(skeleton=skel, parts=parts)\n"
    )


def _write_text_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(normalized)


def scaffold_project(
    dest_dir: Union[Path, str],
    *,
    title: str,
    tier: int,
    processes: Sequence[str],
    lang: str = "en",
    expertise: str = "standard",
    target_suppliers: Sequence[str] = (),
    slug: Optional[str] = None,
    init_git: bool = False,
    overwrite: bool = False,
) -> ScaffoldResult:
    resolved_dest = _check_not_legacy(dest_dir, "dest_dir")
    if type(title) is not str or not title.strip():
        raise PipelineValidationError("title must be a non-empty string")
    if type(tier) is not int or tier not in (1, 2, 3):
        raise PipelineValidationError(f"tier must be integer 1, 2, or 3, got {tier!r}")
    if type(lang) is not str or lang not in LANG_CHOICES:
        raise PipelineValidationError(f"lang must be one of {sorted(LANG_CHOICES)}, got {lang!r}")
    if type(expertise) is not str or expertise not in EXPERTISE_CHOICES:
        raise PipelineValidationError(f"expertise must be one of {sorted(EXPERTISE_CHOICES)}, got {expertise!r}")
    if isinstance(processes, str) or not processes:
        raise PipelineValidationError("processes must be a non-empty sequence of process names")
    proc_list: List[str] = []
    for p in processes:
        if type(p) is not str or p not in VALID_PROCESSES:
            raise PipelineValidationError(f"unknown process {p!r}; expected one of {sorted(VALID_PROCESSES)}")
        if p in proc_list:
            raise PipelineValidationError(f"duplicate process {p!r}")
        proc_list.append(p)
    if isinstance(target_suppliers, str):
        raise PipelineValidationError("target_suppliers must be a sequence of library IDs, not a string")
    sup_list: List[str] = []
    for s in target_suppliers:
        if type(s) is not str or not LIBRARY_ID_RE.match(s) or is_windows_reserved_stem(s):
            raise PipelineValidationError(f"invalid target_supplier ID: {s!r}")
        if s not in sup_list:
            sup_list.append(s)
    if slug is None:
        resolved_slug = _slugify(title)
    else:
        if type(slug) is not str or not SLUG_RE.match(slug) or is_windows_reserved_stem(slug):
            raise PipelineValidationError(f"invalid slug: {slug!r}")
        resolved_slug = slug
    if type(init_git) is not bool:
        raise PipelineValidationError("init_git must be a bool")
    if type(overwrite) is not bool:
        raise PipelineValidationError("overwrite must be a bool")

    if resolved_dest.exists():
        if not resolved_dest.is_dir():
            raise PipelineValidationError(f"dest_dir exists and is not a directory: {resolved_dest}")
        existing = [p.name for p in resolved_dest.iterdir() if p.name != ".DS_Store"]
        if existing and not overwrite:
            raise PipelineValidationError(
                f"dest_dir is not empty ({len(existing)} items); pass overwrite=True to overwrite"
            )

    project_doc: Dict[str, Any] = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "title": title.strip(),
        "slug": resolved_slug,
        "tier": tier,
        "default_lang": lang,
        "expertise": expertise,
        "processes": proc_list,
        "target_suppliers": sup_list,
    }
    _validate_project_doc(project_doc)

    params_doc: Dict[str, Any] = {
        "schema_version": 1,
        "version": "v01",
        "parents": [],
        "fab": _build_initial_fab(proc_list, lang),
        "params": {
            "body_w": _make_fab_item(60.0, "mm", "Outer width", "外形幅", "Initial bounding width", lang),
            "body_d": _make_fab_item(40.0, "mm", "Outer depth", "外形奥行", "Initial bounding depth", lang),
            "body_h": _make_fab_item(20.0, "mm", "Outer height", "外形高さ", "Initial bounding height", lang),
            "wall_t": _make_fab_item(2.4, "mm", "Wall thickness", "肉厚", "Initial structural wall thickness", lang),
        },
    }
    param_errors = validate_params_doc(params_doc, expected_version="v01")
    if param_errors:
        raise PipelineValidationError(f"initial params/v01.json validation failed: {'; '.join(param_errors)}")

    spec_doc: Dict[str, Any] = {
        "schema_version": 1,
        "version": "v01",
        "tier": tier,
        "flows": {
            "material": {
                "payload": "none",
                "min_cross_section_mm": None,
            },
            "signal_and_io": {
                "homing": None,
                "external_interfaces": [],
            },
        },
        "datums": {
            "root": "base",
            "resting_plane_z": 0.0,
        },
        "joints_and_drives": [],
        "fasteners": [],
        "kcs": [],
        "assembly_sequence": [
            {
                "step": 1,
                "part": "base",
                "insert_dir": [0, 0, 0],
            }
        ],
    }

    if lang == "ja":
        sources_md = (
            f"# 出典台帳（{title.strip()}）\n\n"
            "| ID | 対象 | 出典 | 確認日 | 備考 |\n"
            "|---|---|---|---|---|\n"
        )
        decisions_md = (
            f"# 設計判断記録（{title.strip()}）\n\n"
            "## 判断一覧\n\n"
            "| 日付 | 版 | 項目 | 結論 | 根拠 |\n"
            "|---|---|---|---|---|\n"
        )
    else:
        sources_md = (
            f"# Sources Ledger ({title.strip()})\n\n"
            "| ID | Target | Source | Checked Date | Notes |\n"
            "|---|---|---|---|---|\n"
        )
        decisions_md = (
            f"# Design Decisions ({title.strip()})\n\n"
            "## Decision Log\n\n"
            "| Date | Version | Topic | Decision | Basis |\n"
            "|---|---|---|---|---|\n"
        )

    coupons_csv = ",".join(COUPON_CSV_HEADERS) + "\n"
    gitignore = "__pycache__/\n*.pyc\n.DS_Store\n"
    model_py = _build_initial_model_py(proc_list[0])

    resolved_dest.mkdir(parents=True, exist_ok=True)
    files_to_write: Dict[str, str] = {
        "project.json": json.dumps(project_doc, indent=2, ensure_ascii=False) + "\n",
        "params/v01.json": json.dumps(params_doc, indent=2, ensure_ascii=False) + "\n",
        "design/spec_v01.json": json.dumps(spec_doc, indent=2, ensure_ascii=False) + "\n",
        "model.py": model_py,
        "refs/sources.md": sources_md,
        "measurements/coupons.csv": coupons_csv,
        "docs/decisions.md": decisions_md,
        ".gitignore": gitignore,
    }
    created_files: List[str] = []
    for rel, content in files_to_write.items():
        if rel == "measurements/coupons.csv" and (resolved_dest / rel).exists():
            continue
        _write_text_lf(resolved_dest / rel, content)
        created_files.append(rel)

    git_initialized = False
    if init_git:
        try:
            subprocess.run(
                ["git", "init"],
                cwd=str(resolved_dest),
                check=True,
                capture_output=True,
                text=True,
            )
            git_initialized = True
        except (OSError, subprocess.SubprocessError) as exc:
            raise PipelineError(f"git init failed in {resolved_dest}: {exc}") from None

    return ScaffoldResult(
        project_dir=resolved_dest,
        version="v01",
        created_files=tuple(sorted(created_files)),
        git_initialized=git_initialized,
    )


def import_cots_step(
    step_path: Union[Path, str],
    *,
    part_key: str,
    project_root: Optional[Union[Path, str]] = None,
    loc: Optional[Any] = None,
    mode: str = "largest_solid",
    scale_to_mm: float = 1.0,
    keepout_margin_mm: float = 0.0,
    exclude_parts: Sequence[str] = (),
) -> ImportedCotsStep:
    try:
        _validate_part_key(part_key, "part_key")
    except CadValidationError as exc:
        raise PipelineValidationError(str(exc)) from None
    if type(mode) is not str or mode not in COTS_MODES:
        raise PipelineValidationError(f"mode must be one of {sorted(COTS_MODES)}, got {mode!r}")
    if not is_finite_real(scale_to_mm) or float(scale_to_mm) <= 0.0:
        raise PipelineValidationError(f"scale_to_mm must be a finite number > 0, got {scale_to_mm!r}")
    if not is_finite_real(keepout_margin_mm) or float(keepout_margin_mm) < 0.0:
        raise PipelineValidationError(f"keepout_margin_mm must be a finite number >= 0, got {keepout_margin_mm!r}")
    if isinstance(exclude_parts, str) or not isinstance(exclude_parts, (tuple, list)):
        raise PipelineValidationError("exclude_parts must be a sequence of part keys")
    validated_excl: List[str] = []
    for ep in exclude_parts:
        try:
            validated_excl.append(_validate_part_key(ep, "exclude_parts"))
        except CadValidationError as exc:
            raise PipelineValidationError(str(exc)) from None

    effective_root: Optional[Path] = None
    if project_root is not None:
        effective_root = _check_not_legacy(project_root, "project_root")
    else:
        active = getattr(_ACTIVE_CONTEXT, "project_root", None)
        if active is not None:
            effective_root = active

    raw_step = str(step_path)
    if not raw_step.strip() or "\x00" in raw_step or "\n" in raw_step or "\r" in raw_step:
        raise PipelineValidationError(f"step_path must be a valid single-line path, got {raw_step!r}")
    step_p = Path(raw_step).expanduser()
    if not step_p.is_absolute():
        base = effective_root if effective_root is not None else Path.cwd()
        step_p = base / step_p
    resolved_step = _check_not_legacy(step_p, "step_path")
    if effective_root is not None and not _is_inside_root(resolved_step, effective_root):
        raise PipelineValidationError(
            f"step_path escapes project_root {effective_root}: {raw_step!r} -> {resolved_step}"
        )
    if not resolved_step.is_file():
        raise PipelineGeometryError(f"STEP file not found: {resolved_step}")

    try:
        import build123d as b3d
    except ImportError as exc:
        raise PipelineExecutionError(
            "build123d is required for import_cots_step; run inside ~/.monozukuri-next/venv"
        ) from exc

    try:
        root_shape = b3d.import_step(str(resolved_step))
    except Exception as exc:
        raise PipelineGeometryError(f"failed to import STEP {resolved_step}: {exc}") from None

    raw_solids = list(root_shape.solids()) if hasattr(root_shape, "solids") else []
    if not raw_solids:
        raise PipelineGeometryError(f"STEP file contains no solids: {resolved_step}")

    scale = float(scale_to_mm)
    target_loc = None
    if loc is not None:
        target_loc = loc.location if hasattr(loc, "location") and not hasattr(loc, "x_axis") else loc

    transformed: List[Any] = []
    for s in raw_solids:
        cur = s
        if abs(scale - 1.0) > 1e-12:
            cur = cur.scale(scale)
        if target_loc is not None:
            cur = cur.moved(target_loc)
        transformed.append(cur)

    bbs = [s.bounding_box() for s in transformed]
    xmin = min(float(bb.min.X) for bb in bbs)
    ymin = min(float(bb.min.Y) for bb in bbs)
    zmin = min(float(bb.min.Z) for bb in bbs)
    xmax = max(float(bb.max.X) for bb in bbs)
    ymax = max(float(bb.max.Y) for bb in bbs)
    zmax = max(float(bb.max.Z) for bb in bbs)

    cx = (xmin + xmax) / 2.0
    cy = (ymin + ymax) / 2.0
    cz = (zmin + zmax) / 2.0
    dx = xmax - xmin
    dy = ymax - ymin
    dz = zmax - zmin
    margin = float(keepout_margin_mm)
    sx = dx + 2.0 * margin
    sy = dy + 2.0 * margin
    sz = dz + 2.0 * margin
    if sx <= 0.0 or sy <= 0.0 or sz <= 0.0:
        raise PipelineGeometryError(f"STEP bounding box has non-positive extent: {(dx, dy, dz)}")

    ko_id = f"ko_{part_key}_env"
    excl = list(dict.fromkeys([part_key, *validated_excl]))
    ko_box = b3d.Box(sx, sy, sz).moved(b3d.Pos(cx, cy, cz)).solids()[0]
    envelope_keepout = Keepout(
        id=ko_id,
        kind="cots_max",
        parent_part=part_key,
        exclude_parts=tuple(excl),
        solid=ko_box,
        spec={
            "id": ko_id,
            "kind": "cots_max",
            "parent_part": part_key,
            "exclude_parts": excl,
            "shape": "box",
            "origin_mm": [cx, cy, cz],
            "size_mm": [sx, sy, sz],
        },
    )

    if mode == "largest_solid":
        scored: List[Tuple[float, Tuple[float, float, float], Any]] = []
        for s, bb in zip(transformed, bbs):
            vol = float(s.volume)
            center = ((float(bb.min.X) + float(bb.max.X)) / 2.0,
                      (float(bb.min.Y) + float(bb.max.Y)) / 2.0,
                      (float(bb.min.Z) + float(bb.max.Z)) / 2.0)
            scored.append((vol, center, s))
        max_vol = max(v for v, _, _ in scored)
        tied = [item for item in scored if max_vol - item[0] <= LARGEST_SOLID_VOL_TOL]
        tied.sort(key=lambda item: item[1])
        chosen = tied[0][2].solids()[0]
    elif mode == "fuse":
        fused = transformed[0]
        for s in transformed[1:]:
            fused = fused.fuse(s)
        if hasattr(fused, "clean"):
            fused = fused.clean()
        fused_solids = list(fused.solids()) if hasattr(fused, "solids") else []
        if len(fused_solids) != 1:
            raise PipelineGeometryError(
                "disconnected_solids_after_fuse: use mode='largest_solid' or mode='aabb'"
            )
        chosen = fused_solids[0]
    else:
        if dx <= 0.0 or dy <= 0.0 or dz <= 0.0:
            raise PipelineGeometryError(f"STEP AABB has non-positive extent for mode='aabb': {(dx, dy, dz)}")
        chosen = b3d.Box(dx, dy, dz).moved(b3d.Pos(cx, cy, cz)).solids()[0]

    if len(chosen.solids()) != 1 or float(chosen.volume) <= 0.0:
        raise PipelineGeometryError(f"import_cots_step did not produce a valid single solid for {part_key!r}")

    return ImportedCotsStep(
        part_key=part_key,
        solid=chosen,
        envelope_keepout=envelope_keepout,
        source_solid_count=len(raw_solids),
        aabb_min_mm=(xmin, ymin, zmin),
        aabb_max_mm=(xmax, ymax, zmax),
    )


def _to_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _to_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_value(v) for v in value]
    return value


def _normalize_axis_in_item(key: str, value: Any) -> Any:
    if key in AXIS_FIELD_NAMES and type(value) is str:
        norm = value.strip().lower()
        if norm in am.AXIS_VECTORS:
            return list(am.AXIS_VECTORS[norm])
    return value


def _values_compatible(a: Any, b: Any, tol: float = MERGE_TOL) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is bool and type(b) is bool and a == b
    if is_finite_real(a) and is_finite_real(b):
        return abs(float(a) - float(b)) <= tol
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        if len(a) != len(b):
            return False
        return all(_values_compatible(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_values_compatible(a[k], b[k], tol) for k in a)
    return a == b


def _normalize_entry_axes(item: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in item.items():
        val = _to_json_value(v)
        val = _normalize_axis_in_item(k, val)
        out[k] = val
    return out


def _merge_by_id(
    spec_items: Sequence[Mapping[str, Any]],
    asm_items: Sequence[Mapping[str, Any]],
    label: str,
) -> List[Dict[str, Any]]:
    spec_by_id: Dict[str, Dict[str, Any]] = {}
    spec_order: List[str] = []
    for idx, raw in enumerate(spec_items):
        if not isinstance(raw, Mapping):
            raise PipelineValidationError(f"spec.{label}[{idx}] must be an object")
        norm = _normalize_entry_axes(raw)
        rid = norm.get("id")
        if type(rid) is not str or not rid.strip():
            raise PipelineValidationError(f"spec.{label}[{idx}].id must be a non-empty string")
        if rid in spec_by_id:
            raise PipelineValidationError(f"spec.{label}: duplicate id {rid!r}")
        spec_by_id[rid] = norm
        spec_order.append(rid)

    asm_by_id: Dict[str, Dict[str, Any]] = {}
    asm_order: List[str] = []
    for idx, raw in enumerate(asm_items):
        if not isinstance(raw, Mapping):
            raise PipelineValidationError(f"assembly.{label}[{idx}] must be an object")
        norm = _normalize_entry_axes(raw)
        rid = norm.get("id")
        if type(rid) is not str or not rid.strip():
            raise PipelineValidationError(f"assembly.{label}[{idx}].id must be a non-empty string")
        if rid in asm_by_id:
            raise PipelineValidationError(f"assembly.{label}: duplicate id {rid!r}")
        asm_by_id[rid] = norm
        asm_order.append(rid)

    merged_list: List[Dict[str, Any]] = []
    handled: Set[str] = set()
    for rid in spec_order:
        s_item = dict(spec_by_id[rid])
        if rid in asm_by_id:
            a_item = asm_by_id[rid]
            for k, av in a_item.items():
                if k not in s_item or s_item[k] is None:
                    s_item[k] = av
                elif av is None:
                    continue
                elif k == "kind" and s_item[k] == am.NATIVE_UNSPECIFIED_KIND:
                    s_item[k] = av
                elif k == "kind" and av == am.NATIVE_UNSPECIFIED_KIND:
                    continue
                elif not _values_compatible(s_item[k], av):
                    raise PipelineValidationError(
                        f"{label} id={rid!r} conflict on {k!r}: spec={s_item[k]!r} vs assembly={av!r}"
                    )
            handled.add(rid)
        merged_list.append(s_item)

    for rid in asm_order:
        if rid not in handled:
            merged_list.append(dict(asm_by_id[rid]))
    return merged_list


def _joint_entry_to_manifest_dict(entry: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": entry.id,
        "parent": entry.parent,
        "child": entry.child,
        "kind": entry.kind,
        "origin_mm": [float(c) for c in entry.origin_mm],
    }
    optional_vec_or_val = (
        "axis", "range_deg", "range_mm", "drive_lock", "shaft_id",
        "bearing_role", "bearing_support", "set_screw_origin_mm",
        "set_screw_axis", "flat_origin_mm", "flat_normal",
    )
    for field_name in optional_vec_or_val:
        val = getattr(entry, field_name, None)
        if val is not None:
            out[field_name] = _to_json_value(val)
    if entry.moving_parts:
        out["moving_parts"] = list(entry.moving_parts)
    if entry.excluded_contact_pairs:
        out["excluded_contact_pairs"] = [list(p) for p in entry.excluded_contact_pairs]
    meta = getattr(entry, "metadata", None)
    if isinstance(meta, Mapping) and type(meta.get("is_motorized")) is bool:
        out["is_motorized"] = meta["is_motorized"]
    return out


def _keepout_to_manifest_dict(ko: Keepout) -> Dict[str, Any]:
    raw = _to_json_value(dict(ko.spec))
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        if v is None and k not in KEEP_NULL_KEEPOUT_KEYS:
            continue
        out[k] = v
    out.setdefault("id", ko.id)
    out.setdefault("kind", ko.kind)
    if ko.parent_part is not None:
        out.setdefault("parent_part", ko.parent_part)
    out.setdefault("exclude_parts", list(ko.exclude_parts))
    return out


def _fastener_to_manifest_dict(f: Mapping[str, Any]) -> Dict[str, Any]:
    raw = _to_json_value(dict(f))
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        if v is None and k not in KEEP_NULL_FASTENER_KEYS:
            continue
        out[k] = v
    return out


def _interface_to_manifest_dict(iface: Mapping[str, Any]) -> Dict[str, Any]:
    raw = _to_json_value(dict(iface))
    return {k: v for k, v in raw.items() if v is not None}


def merge_native_audit_manifest(
    project_doc: Mapping[str, Any],
    params_doc: Mapping[str, Any],
    spec_doc: Optional[Mapping[str, Any]],
    assembly_result: Any,
    *,
    evaluated_params: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    if not isinstance(project_doc, Mapping):
        raise PipelineValidationError("project_doc must be a mapping")
    if not isinstance(params_doc, Mapping):
        raise PipelineValidationError("params_doc must be a mapping")
    if spec_doc is not None and not isinstance(spec_doc, Mapping):
        raise PipelineValidationError("spec_doc must be a mapping or None")
    try:
        asm = normalize_project_output(assembly_result)
    except CadError as exc:
        raise PipelineValidationError(f"invalid assembly_result: {exc}") from None

    spec: Mapping[str, Any] = spec_doc if spec_doc is not None else {}
    processes_raw = project_doc.get("processes", [])
    if not isinstance(processes_raw, list) or not all(type(p) is str and p in VALID_PROCESSES for p in processes_raw):
        raise PipelineValidationError(f"project.processes must be a list of {sorted(VALID_PROCESSES)}")
    processes = list(dict.fromkeys(processes_raw))

    fab, _ = am._native_fab(params_doc, evaluated_params)
    envelope, _ = am._native_envelope(fab, processes)

    flows = spec.get("flows", {})
    if not isinstance(flows, Mapping):
        raise PipelineValidationError("spec.flows must be an object")
    signal = flows.get("signal_and_io", {})
    if not isinstance(signal, Mapping):
        raise PipelineValidationError("spec.flows.signal_and_io must be an object")
    datums = spec.get("datums", {})
    if not isinstance(datums, Mapping):
        raise PipelineValidationError("spec.datums must be an object")

    if "resting_plane_z" not in datums:
        resting_plane_z: Optional[float] = 0.0
    elif datums["resting_plane_z"] is None:
        resting_plane_z = None
    elif is_finite_real(datums["resting_plane_z"]):
        resting_plane_z = float(datums["resting_plane_z"])
    else:
        raise PipelineValidationError(
            f"spec.datums.resting_plane_z must be a finite number or null, got {datums['resting_plane_z']!r}"
        )

    has_feet_raw = datums.get("has_feet", False)
    if type(has_feet_raw) is not bool:
        raise PipelineValidationError(f"spec.datums.has_feet must be bool, got {has_feet_raw!r}")

    parts_dict: Dict[str, Dict[str, Any]] = {}
    for entry in asm.parts:
        unknown_flags = sorted(str(k) for k in entry.audit_flags if k not in am.PART_KEYS)
        if unknown_flags:
            raise PipelineValidationError(
                f"PartEntry({entry.key!r}).audit_flags has unknown keys: {unknown_flags}"
            )
        p_obj: Dict[str, Any] = _to_json_value(dict(entry.audit_flags))
        p_obj["role"] = entry.role
        p_obj["material_category"] = entry.material_category
        if entry.role == "manufactured":
            p_obj["process"] = entry.process
        else:
            p_obj.pop("process", None)
        if entry.print_up is not None:
            p_obj["print_up"] = [float(c) for c in entry.print_up]
        p_obj.setdefault("is_pcb", False)
        parts_dict[entry.key] = p_obj

    spec_parts = spec.get("parts", {})
    if not isinstance(spec_parts, Mapping):
        raise PipelineValidationError("spec.parts must be an object")
    for pkey, sp_raw in spec_parts.items():
        if pkey not in parts_dict:
            raise PipelineValidationError(f"spec.parts references unknown part key not in assembly: {pkey!r}")
        if not isinstance(sp_raw, Mapping):
            raise PipelineValidationError(f"spec.parts.{pkey} must be an object")
        unknown_sp = sorted(str(k) for k in sp_raw if k not in am.PART_KEYS)
        if unknown_sp:
            raise PipelineValidationError(f"spec.parts.{pkey} has unknown keys: {unknown_sp}")
        target = parts_dict[pkey]
        if "role" in sp_raw and sp_raw["role"] != target["role"]:
            raise PipelineValidationError(
                f"spec.parts.{pkey}.role ({sp_raw['role']!r}) conflicts with assembly ({target['role']!r})"
            )
        if (
            "process" in sp_raw
            and sp_raw["process"] is not None
            and target.get("process") is not None
            and sp_raw["process"] != target["process"]
        ):
            raise PipelineValidationError(
                f"spec.parts.{pkey}.process ({sp_raw['process']!r}) conflicts with assembly ({target['process']!r})"
            )
        for k, v in sp_raw.items():
            target[k] = _to_json_value(v)
        target.setdefault("is_pcb", False)

    spec_joints_raw, j_errs = am._native_joints(spec.get("joints_and_drives", []))
    if j_errs:
        raise PipelineValidationError("; ".join(f"spec.{e}" for e in j_errs))
    if not isinstance(spec_joints_raw, list):
        raise PipelineValidationError("spec.joints_and_drives must be a list")
    asm_joints = [_joint_entry_to_manifest_dict(j) for j in asm.joints]
    merged_joints = _merge_by_id(spec_joints_raw, asm_joints, "joints")

    spec_ifaces_raw, i_errs = am._native_interfaces(signal.get("external_interfaces", []))
    if i_errs:
        raise PipelineValidationError("; ".join(f"spec.{e}" for e in i_errs))
    if not isinstance(spec_ifaces_raw, list):
        raise PipelineValidationError("spec.flows.signal_and_io.external_interfaces must be a list")
    asm_ifaces = [_interface_to_manifest_dict(i) for i in asm.external_interfaces]
    merged_ifaces = _merge_by_id(spec_ifaces_raw, asm_ifaces, "external_interfaces")

    spec_keepouts = spec.get("keepouts", [])
    if not isinstance(spec_keepouts, list):
        raise PipelineValidationError("spec.keepouts must be a list")
    asm_keepouts = [_keepout_to_manifest_dict(ko) for ko in asm.keepouts]
    merged_keepouts = _merge_by_id(spec_keepouts, asm_keepouts, "keepouts")

    spec_fasteners = spec.get("fasteners", [])
    if not isinstance(spec_fasteners, list):
        raise PipelineValidationError("spec.fasteners must be a list")
    asm_fasteners = [_fastener_to_manifest_dict(f) for f in asm.fasteners]
    merged_fasteners = _merge_by_id(spec_fasteners, asm_fasteners, "fasteners")

    for f_entry in merged_fasteners:
        fpart = f_entry.get("fastener_part")
        if isinstance(fpart, str) and fpart in parts_dict:
            parts_dict[fpart]["is_fastener"] = True

    manifest: Dict[str, Any] = {
        "schema_version": am.SCHEMA_VERSION,
        "version": params_doc.get("version", am.DEFAULT_VERSION),
        "tier": spec.get("tier", project_doc.get("tier")),
        "unit": "mm",
        "default_process": processes[0] if len(processes) == 1 else None,
        "envelope_mm": envelope,
        "fab_overrides": {"clr_fit": fab["clr_fit"]} if "clr_fit" in fab else {},
        "resting_plane_z": resting_plane_z,
        "has_feet": has_feet_raw,
        "payload": _to_json_value(am._native_payload(flows.get("material"))),
        "parts": parts_dict,
        "overlap_ok": _to_json_value(spec.get("overlap_ok", [])),
        "actuators": _to_json_value(spec.get("actuators", [])),
        "homing": _to_json_value(signal.get("homing")),
        "external_interfaces": merged_ifaces,
        "joints": merged_joints,
        "keepouts": merged_keepouts,
        "fasteners": merged_fasteners,
        "assembly_sequence": _to_json_value(spec.get("assembly_sequence", [])),
        "kcs": _to_json_value(spec.get("kcs", [])),
    }
    if "requires_service_cover" in spec:
        manifest["requires_service_cover"] = spec["requires_service_cover"]

    errors = am.validate_audit_manifest(manifest)
    if errors:
        raise PipelineValidationError(f"merged audit manifest invalid: {'; '.join(errors)}")
    return manifest


def _hex_to_rgb(color_hex: str) -> Tuple[int, int, int]:
    h = color_hex.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _shade_hex(color_hex: str, factor: float) -> str:
    r, g, b = _hex_to_rgb(color_hex)
    f = max(0.0, min(1.0, factor))
    return f"#{int(round(r * f)):02x}{int(round(g * f)):02x}{int(round(b * f)):02x}"


def _resolve_part_colors(
    assembly: Any,
    context: am.AuditContext,
    explicit: Optional[Mapping[str, str]],
) -> Dict[str, str]:
    colors: Dict[str, str] = {}
    mfg_idx = 0
    for part in sorted(assembly.parts, key=lambda p: p.part_key):
        key = part.part_key
        if explicit and key in explicit and explicit[key]:
            colors[key] = explicit[key]
            continue
        cfg = context.part_config(key)
        if cfg.is_pcb:
            colors[key] = COLOR_PCB
        elif cfg.is_fastener:
            colors[key] = COLOR_FASTENER
        elif cfg.role == "cots":
            colors[key] = COLOR_COTS
        else:
            colors[key] = MFG_PALETTE[mfg_idx % len(MFG_PALETTE)]
            mfg_idx += 1
    return colors


def _project_triangles_svg(
    assembly: Any,
    colors: Mapping[str, str],
    right_vec: Tuple[float, float, float],
    up_vec: Tuple[float, float, float],
    view_vec: Tuple[float, float, float],
    x_offset: float,
    y_offset: float,
    box_w: float,
    box_h: float,
    *,
    scale_override: Optional[float] = None,
    light_vec: Tuple[float, float, float] = (0.4, -0.6, 0.8),
) -> Tuple[List[str], float]:
    import numpy as np

    rv = np.asarray(right_vec, dtype=np.float64)
    uv = np.asarray(up_vec, dtype=np.float64)
    vv = np.asarray(view_vec, dtype=np.float64)
    lv = np.asarray(light_vec, dtype=np.float64)
    lv = lv / np.linalg.norm(lv)

    all_u: List[np.ndarray] = []
    all_v: List[np.ndarray] = []
    part_data: List[Tuple[str, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    crease_segments: List[Tuple[float, float, float, float]] = []

    for part in assembly.parts:
        mesh = part.trimesh_mesh
        if mesh is None or len(mesh.faces) == 0:
            continue
        verts = np.asarray(mesh.vertices, dtype=np.float64)
        faces = np.asarray(mesh.faces, dtype=np.int64)
        normals = np.asarray(mesh.face_normals, dtype=np.float64)
        proj_u = verts @ rv
        proj_v = verts @ uv
        proj_d = verts @ vv
        all_u.append(proj_u)
        all_v.append(proj_v)

        front_mask = (normals @ vv) > 0.0
        if not np.any(front_mask):
            front_mask = np.ones(len(faces), dtype=bool)
        sel_faces = faces[front_mask]
        sel_normals = normals[front_mask]
        depths = proj_d[sel_faces].mean(axis=1)
        shades = 0.35 + 0.65 * np.maximum(0.0, sel_normals @ lv)
        part_data.append((part.part_key, proj_u, proj_v, sel_faces, np.column_stack((depths, shades))))

        if hasattr(mesh, "face_adjacency") and len(mesh.face_adjacency) > 0:
            adj = np.asarray(mesh.face_adjacency, dtype=np.int64)
            angles = np.asarray(mesh.face_adjacency_angles, dtype=np.float64)
            edges = np.asarray(mesh.face_adjacency_edges, dtype=np.int64)
            f0 = front_mask[adj[:, 0]]
            f1 = front_mask[adj[:, 1]]
            keep_edge = (f0 != f1) | ((f0 | f1) & (angles >= CREASE_ANGLE_RAD))
            for e0, e1 in edges[keep_edge]:
                crease_segments.append((float(proj_u[e0]), float(proj_v[e0]), float(proj_u[e1]), float(proj_v[e1])))

    if not all_u:
        return [], 1.0

    u_min = min(float(a.min()) for a in all_u)
    u_max = max(float(a.max()) for a in all_u)
    v_min = min(float(a.min()) for a in all_v)
    v_max = max(float(a.max()) for a in all_v)
    u_span = max(1e-3, u_max - u_min)
    v_span = max(1e-3, v_max - v_min)
    pad = 0.82
    scale = scale_override if scale_override is not None else min((box_w * pad) / u_span, (box_h * pad) / v_span)
    u_mid = (u_min + u_max) / 2.0
    v_mid = (v_min + v_max) / 2.0
    cx = x_offset + box_w / 2.0
    cy = y_offset + box_h / 2.0

    draw_items: List[Tuple[float, str]] = []
    for pkey, pu, pv, sel_faces, ds in part_data:
        base_color = colors.get(pkey, COLOR_COTS)
        xs = cx + (pu - u_mid) * scale
        ys = cy - (pv - v_mid) * scale
        for idx in range(len(sel_faces)):
            i0, i1, i2 = int(sel_faces[idx, 0]), int(sel_faces[idx, 1]), int(sel_faces[idx, 2])
            fill = _shade_hex(base_color, float(ds[idx, 1]))
            pts = f"{xs[i0]:.2f},{ys[i0]:.2f} {xs[i1]:.2f},{ys[i1]:.2f} {xs[i2]:.2f},{ys[i2]:.2f}"
            draw_items.append((float(ds[idx, 0]), f'<polygon points="{pts}" fill="{fill}" stroke="{fill}" stroke-width="0.25" />'))

    draw_items.sort(key=lambda item: item[0])
    elements = [elem for _, elem in draw_items]

    if crease_segments:
        path_parts: List[str] = []
        for u0, v0, u1, v1 in crease_segments:
            x0 = cx + (u0 - u_mid) * scale
            y0 = cy - (v0 - v_mid) * scale
            x1 = cx + (u1 - u_mid) * scale
            y1 = cy - (v1 - v_mid) * scale
            path_parts.append(f"M{x0:.2f},{y0:.2f}L{x1:.2f},{y1:.2f}")
        elements.append(
            f'<path d="{" ".join(path_parts)}" fill="none" stroke="#1e293b" stroke-width="0.65" stroke-linecap="round" />'
        )
    return elements, scale


def _render_preview_svg(assembly: Any, context: am.AuditContext, colors: Mapping[str, str]) -> str:
    inv_s3 = 1.0 / math.sqrt(3.0)
    inv_s2 = 1.0 / math.sqrt(2.0)
    inv_s6 = 1.0 / math.sqrt(6.0)
    v_iso = (inv_s3, -inv_s3, inv_s3)
    right = (inv_s2, inv_s2, 0.0)
    up = (-inv_s6, inv_s6, 2.0 * inv_s6)
    elems, scale = _project_triangles_svg(
        assembly, colors, right, up, v_iso, 0.0, 28.0, float(PREVIEW_CANVAS_PX), float(PREVIEW_CANVAS_PX - 64)
    )
    view_mm = PREVIEW_CANVAS_PX / max(scale, 1e-6)
    bar_mm = sr._nice_length(view_mm)
    bar_px = bar_mm * scale

    legend_lines: List[str] = []
    for idx, part in enumerate(sorted(assembly.parts, key=lambda p: p.part_key)[:LEGEND_MAX_PARTS]):
        ly = 44 + idx * 16
        c = colors.get(part.part_key, COLOR_COTS)
        legend_lines.append(
            f'<rect x="12" y="{ly - 10}" width="10" height="10" fill="{c}" stroke="#1e293b" stroke-width="0.5" />'
            f'<text x="28" y="{ly - 1}" font-family="sans-serif" font-size="11" fill="#111827">'
            f'{_xml_escape(part.part_key)}</text>'
        )

    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{PREVIEW_CANVAS_PX}" height="{PREVIEW_CANVAS_PX}" '
        f'viewBox="0 0 {PREVIEW_CANVAS_PX} {PREVIEW_CANVAS_PX}" data-view="preview">',
        f'<rect width="{PREVIEW_CANVAS_PX}" height="{PREVIEW_CANVAS_PX}" fill="#ffffff" />',
        *elems,
        f'<rect width="{PREVIEW_CANVAS_PX}" height="28" fill="#ffffff" fill-opacity="0.88" />',
        f'<text x="12" y="19" font-family="sans-serif" font-size="13" fill="#111827">'
        f'Isometric Preview | {_xml_escape(context.version)} ({len(assembly.parts)} parts)</text>',
        *legend_lines,
        f'<g data-scale-mm="{sr._num(bar_mm)}">'
        f'<line x1="16" y1="{PREVIEW_CANVAS_PX - 18}" x2="{sr._num(16 + bar_px)}" y2="{PREVIEW_CANVAS_PX - 18}" '
        f'stroke="#111827" stroke-width="3" />'
        f'<text x="16" y="{PREVIEW_CANVAS_PX - 26}" font-family="sans-serif" font-size="12" fill="#111827">'
        f'{sr._num(bar_mm)} mm</text></g>',
        "</svg>",
    ])


def _render_plan_svg(assembly: Any, context: am.AuditContext, colors: Mapping[str, str]) -> str:
    if assembly.parts:
        xmin = min(p.aabb_min_mm[0] for p in assembly.parts)
        ymin = min(p.aabb_min_mm[1] for p in assembly.parts)
        zmin = min(p.aabb_min_mm[2] for p in assembly.parts)
        xmax = max(p.aabb_max_mm[0] for p in assembly.parts)
        ymax = max(p.aabb_max_mm[1] for p in assembly.parts)
        zmax = max(p.aabb_max_mm[2] for p in assembly.parts)
        w_mm, d_mm, h_mm = max(1e-3, xmax - xmin), max(1e-3, ymax - ymin), max(1e-3, zmax - zmin)
    else:
        w_mm = d_mm = h_mm = 1.0

    qw, qh = PLAN_CANVAS_W / 2.0, PLAN_CANVAS_H / 2.0
    pad = 0.76
    shared_scale = min(
        (qw * pad) / max(w_mm, d_mm),
        (qh * pad) / max(d_mm, h_mm),
    )

    top_elems, _ = _project_triangles_svg(
        assembly, colors, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0),
        0.0, 0.0, qw, qh, scale_override=shared_scale,
    )
    front_elems, _ = _project_triangles_svg(
        assembly, colors, (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0),
        0.0, qh, qw, qh, scale_override=shared_scale,
    )
    right_elems, _ = _project_triangles_svg(
        assembly, colors, (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0),
        qw, qh, qw, qh, scale_override=shared_scale,
    )

    bar_mm = sr._nice_length(qw / max(shared_scale, 1e-6))
    bar_px = bar_mm * shared_scale

    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{PLAN_CANVAS_W}" height="{PLAN_CANVAS_H}" '
        f'viewBox="0 0 {PLAN_CANVAS_W} {PLAN_CANVAS_H}" data-view="plan">',
        f'<rect width="{PLAN_CANVAS_W}" height="{PLAN_CANVAS_H}" fill="#ffffff" />',
        f'<line x1="{qw}" y1="0" x2="{qw}" y2="{PLAN_CANVAS_H}" stroke="#cbd5e1" stroke-width="1" />',
        f'<line x1="0" y1="{qh}" x2="{PLAN_CANVAS_W}" y2="{qh}" stroke="#cbd5e1" stroke-width="1" />',
        *top_elems,
        *front_elems,
        *right_elems,
        '<text x="12" y="20" font-family="sans-serif" font-size="12" fill="#334155">TOP (XY)</text>',
        f'<text x="12" y="{qh + 20}" font-family="sans-serif" font-size="12" fill="#334155">FRONT (XZ)</text>',
        f'<text x="{qw + 12}" y="{qh + 20}" font-family="sans-serif" font-size="12" fill="#334155">RIGHT (YZ)</text>',
        f'<text x="{qw + 24}" y="44" font-family="sans-serif" font-size="15" font-weight="bold" fill="#111827">'
        f'Third-Angle Orthographic Plan</text>',
        f'<text x="{qw + 24}" y="72" font-family="sans-serif" font-size="13" fill="#1e293b">'
        f'Version: {_xml_escape(context.version)}</text>',
        f'<text x="{qw + 24}" y="96" font-family="sans-serif" font-size="13" fill="#1e293b">'
        f'Envelope [W, D, H]: [{w_mm:.2f}, {d_mm:.2f}, {h_mm:.2f}] mm</text>',
        f'<text x="{qw + 24}" y="120" font-family="sans-serif" font-size="13" fill="#1e293b">'
        f'Parts: {len(assembly.parts)}</text>',
        f'<g data-scale-mm="{sr._num(bar_mm)}">'
        f'<line x1="{qw + 24}" y1="{qh - 36}" x2="{sr._num(qw + 24 + bar_px)}" y2="{qh - 36}" '
        f'stroke="#111827" stroke-width="3" />'
        f'<text x="{qw + 24}" y="{qh - 44}" font-family="sans-serif" font-size="12" fill="#111827">'
        f'{sr._num(bar_mm)} mm</text></g>',
        "</svg>",
    ])


def _kc_section_plane_and_loc(
    kc: am.KeyCharacteristic,
    assembly: Any,
) -> Tuple[str, Vec3]:
    targets = [assembly.part_map[k] for k in kc.parts if k in assembly.part_map]

    if kc.section_plane is not None:
        normal_axis = kc.section_plane
    elif kc.kind == "window_aperture" and kc.view_axis is not None and kc.measure_axis is not None:
        vx, vy, vz = kc.view_axis
        ux, uy, uz = kc.measure_axis
        wx = vy * uz - vz * uy
        wy = vz * ux - vx * uz
        wz = vx * uy - vy * ux
        comps = (abs(wx), abs(wy), abs(wz))
        idx = comps.index(max(comps))
        normal_axis = ("X", "Y", "Z")[idx]
    else:
        box = sr._target_box(targets)
        if box is None:
            normal_axis = "Y"
        else:
            lo, hi = box
            extents = [hi[i] - lo[i] for i in range(3)]
            plane_name = min(
                sr.PLANE_TIE_ORDER,
                key=lambda name: (extents[sr.SECTION_PLANES[name][0]], sr.PLANE_TIE_ORDER.index(name)),
            )
            normal_axis = ("X", "Y", "Z")[sr.SECTION_PLANES[plane_name][0]]

    if len(targets) >= 2:
        a, b = targets[0], targets[1]
        loc_list: List[float] = []
        overlap_all = True
        for i in range(3):
            ilo = max(a.aabb_min_mm[i], b.aabb_min_mm[i])
            ihi = min(a.aabb_max_mm[i], b.aabb_max_mm[i])
            if ilo <= ihi:
                loc_list.append((ilo + ihi) / 2.0)
            else:
                overlap_all = False
                break
        if not overlap_all:
            loc_list = [
                ((a.aabb_min_mm[i] + a.aabb_max_mm[i]) / 2.0 + (b.aabb_min_mm[i] + b.aabb_max_mm[i]) / 2.0) / 2.0
                for i in range(3)
            ]
    elif len(targets) == 1:
        p = targets[0]
        loc_list = [(p.aabb_min_mm[i] + p.aabb_max_mm[i]) / 2.0 for i in range(3)]
    elif assembly.parts:
        loc_list = [
            (min(p.aabb_min_mm[i] for p in assembly.parts) + max(p.aabb_max_mm[i] for p in assembly.parts)) / 2.0
            for i in range(3)
        ]
    else:
        loc_list = [0.0, 0.0, 0.0]

    if kc.section_coord_mm is not None:
        loc_list["XYZ".index(normal_axis)] = float(kc.section_coord_mm)

    return normal_axis, (loc_list[0], loc_list[1], loc_list[2])


def _rasterize_variable(jobs: Sequence[Tuple[str, Path, int, int]], browsers_dir: Path) -> List[str]:
    blocked: List[str] = []
    previous = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir)
    try:
        from playwright.sync_api import sync_playwright

        def _route(route: Any) -> None:
            url = route.request.url
            if url.startswith("data:") or url.startswith("about:"):
                route.continue_()
            else:
                blocked.append(url)
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": PREVIEW_CANVAS_PX, "height": PREVIEW_CANVAS_PX}, device_scale_factor=1)
                page.route("**/*", _route)
                for svg, png_path, w_px, h_px in jobs:
                    page.set_viewport_size({"width": w_px, "height": h_px})
                    page.set_content(
                        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>html,body{margin:0;padding:0;'
                        'overflow:hidden;background:#fff}svg{display:block}</style></head>'
                        f"<body>{svg}</body></html>"
                    )
                    png_path.write_bytes(
                        page.screenshot(type="png", clip={"x": 0, "y": 0, "width": w_px, "height": h_px})
                    )
            finally:
                browser.close()
    finally:
        if previous is None:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        else:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = previous
    return blocked


def render_assembly_views(
    assembly: Any,
    context: am.AuditContext,
    out_dir: Union[Path, str],
    *,
    part_colors: Optional[Mapping[str, str]] = None,
    use_chromium: bool = True,
) -> Tuple[str, ...]:
    views_dir = Path(out_dir) / sr.VIEWS_DIR
    if views_dir.is_dir():
        for pattern in ("preview.png", "preview.svg", "plan.png", "plan.svg", "section_kc_*.png", "section_kc_*.svg"):
            for stale in views_dir.glob(pattern):
                stale.unlink()
    views_dir.mkdir(parents=True, exist_ok=True)

    colors = _resolve_part_colors(assembly, context, part_colors)
    jobs: List[Tuple[str, str, int, int]] = [
        ("preview", _render_preview_svg(assembly, context, colors), PREVIEW_CANVAS_PX, PREVIEW_CANVAS_PX),
        ("plan", _render_plan_svg(assembly, context, colors), PLAN_CANVAS_W, PLAN_CANVAS_H),
    ]

    used_safe_ids: Set[str] = set()
    for kc in context.kcs:
        base_id = sr.FILE_NAME_UNSAFE.sub("_", kc.id).strip("_") or "kc"
        safe_id = base_id
        count = 1
        while safe_id in used_safe_ids:
            count += 1
            safe_id = f"{base_id}__{count}"
        used_safe_ids.add(safe_id)
        normal_axis, loc_mm = _kc_section_plane_and_loc(kc, assembly)
        pseudo = CheckFinding(
            id=f"KC-{safe_id}",
            severity="advisory",
            parts=kc.parts,
            measured={"section_plane": normal_axis, "kc_id": kc.id},
            rule={"source": "kc", "limit": kc.kind},
            suggested_action="",
            location_mm=loc_mm,
        )
        svg_text = sr.render_section_svg(pseudo, assembly)
        jobs.append((f"section_kc_{safe_id}", svg_text, sr.CANVAS_PX, sr.CANVAS_PX))

    browsers_dir = sr._browsers_dir() if use_chromium else None
    as_png = use_chromium and sr._chromium_ready(browsers_dir)
    suffix = ".svg"
    if as_png and browsers_dir is not None:
        try:
            _rasterize_variable(
                [(svg, views_dir / f"{stem}.png", w_px, h_px) for stem, svg, w_px, h_px in jobs],
                browsers_dir,
            )
            suffix = ".png"
        except Exception as exc:
            for stem, _, _, _ in jobs:
                (views_dir / f"{stem}.png").unlink(missing_ok=True)
            warnings.warn(
                f"Chromium could not rasterize assembly views, saved SVG instead: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
    if suffix == ".svg":
        for stem, svg, _, _ in jobs:
            (views_dir / f"{stem}.svg").write_text(svg, encoding="utf-8")

    return tuple(f"{sr.VIEWS_DIR}/{stem}{suffix}" for stem, _, _, _ in jobs)


def _compute_unverified_critical_fits(params_doc: Mapping[str, Any]) -> Tuple[str, ...]:
    found: List[str] = []
    for section in ("fab", "params"):
        block = params_doc.get(section, {})
        if not isinstance(block, Mapping):
            continue
        for key, item in block.items():
            if isinstance(item, Mapping) and item.get("critical_fit") is True:
                if item.get("status") in UNCERTAIN_STATUSES:
                    found.append(str(key))
    return tuple(sorted(set(found)))


def _resolve_tier_and_hooks(tier: str) -> Tuple[str, Optional[Callable[..., Dict[str, object]]]]:
    from .checks_core import register_core_checkers

    register_core_checkers()
    if tier == "free":
        return "free", None
    exporter = get_pro_exporter()
    if exporter is None:
        if tier == "pro":
            raise PipelineTierError(
                "--tier pro requires mnx_pro (register hooks via mnx_pro.register_pro_pipeline_hooks())"
            )
        return "free", None
    return "pro", exporter


def _load_and_run_model(model_path: Path, version: str, proj_root: Path, evaluated: Any) -> Any:
    mod_name = f"_mnx_project_model_{version}_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(mod_name, str(model_path))
    if spec is None or spec.loader is None:
        raise PipelineExecutionError(f"cannot load module spec from {model_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        with _active_project_root(proj_root):
            try:
                spec.loader.exec_module(module)
            except (PipelineError, CadSafetyError):
                raise
            except Exception as exc:
                raise PipelineExecutionError(f"model.py import/execution failed: {type(exc).__name__}: {exc}") from None
            build_fn = getattr(module, "build_project", None)
            if not callable(build_fn):
                raise PipelineExecutionError("model.py must define a callable build_project(prm)")
            try:
                return build_fn(evaluated)
            except (PipelineError, CadSafetyError):
                raise
            except Exception as exc:
                raise PipelineExecutionError(f"build_project(prm) failed: {type(exc).__name__}: {exc}") from None
    finally:
        sys.modules.pop(mod_name, None)


def _update_version_manifest(
    out_dir: Path,
    version: str,
    *,
    gate_passed: bool,
    blocker_count: int,
    unverified_critical_fits: Sequence[str],
) -> None:
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            doc = _read_json_strict(manifest_path, "manifest.json")
        except PipelineValidationError:
            doc = {}
    else:
        doc = {
            "schema_version": 1,
            "version": version,
            "stage": "build",
            "summary": "",
            "changes": [],
            "questions": [],
        }
    doc["version"] = version
    doc["gate_passed"] = bool(gate_passed)
    doc["blocker_count"] = int(blocker_count)
    doc["unverified_critical_fits"] = list(unverified_critical_fits)
    doc.setdefault("schema_version", 1)
    doc.setdefault("stage", "build")
    doc.setdefault("summary", "")
    doc.setdefault("changes", [])
    doc.setdefault("questions", [])
    env_setup.atomic_write_json(manifest_path, doc)


def _write_scene_json(
    out_dir: Path,
    version: str,
    assembly_result: Any,
    loaded_assembly: Any,
    view_files: Sequence[str],
) -> None:
    part_entries = {p.key: p for p in assembly_result.parts}
    parts_meta: List[Dict[str, Any]] = []
    for lp in loaded_assembly.parts:
        entry = part_entries.get(lp.part_key)
        parts_meta.append(
            {
                "key": lp.part_key,
                "role": entry.role if entry is not None else "manufactured",
                "process": entry.process if entry is not None else None,
                "material_category": entry.material_category if entry is not None else "other",
                "color": entry.color if entry is not None else None,
                "aabb_min_mm": [round(c, 6) for c in lp.aabb_min_mm],
                "aabb_max_mm": [round(c, 6) for c in lp.aabb_max_mm],
                "volume_mm3": round(float(lp.volume_mm3), 6),
            }
        )
    scene_doc: Dict[str, Any] = {
        "schema_version": 1,
        "version": version,
        "glb": "model.glb",
        "parts": parts_meta,
        "views": list(view_files),
    }
    env_setup.atomic_write_json(out_dir / "scene.json", scene_doc)


def _write_bom_csv(proj_root: Path, assembly_result: Any) -> None:
    rows: List[Tuple[str, str, str, str, int, str, str]] = []
    grouped_cots: Dict[str, List[Any]] = {}
    cots_order: List[str] = []

    for entry in assembly_result.parts:
        if entry.role == "cots" and entry.bom_spec:
            spec_sig = json.dumps(dict(entry.bom_spec), sort_keys=True, ensure_ascii=False)
            if spec_sig not in grouped_cots:
                grouped_cots[spec_sig] = []
                cots_order.append(spec_sig)
            grouped_cots[spec_sig].append(entry)
        else:
            spec_text = json.dumps(dict(entry.bom_spec), sort_keys=True, ensure_ascii=False) if entry.bom_spec else ""
            source_text = str(entry.bom_spec.get("source", "")) if entry.bom_spec else ""
            rows.append((
                entry.key,
                entry.role,
                entry.process or "",
                entry.material_category,
                1,
                spec_text,
                source_text,
            ))

    for sig in cots_order:
        entries = grouped_cots[sig]
        first = entries[0]
        bom = dict(first.bom_spec) if first.bom_spec else {}
        keys = ";".join(e.key for e in entries)
        spec_label = str(bom.get("part_number") or bom.get("catalog_id") or bom.get("name") or sig)
        source_label = str(bom.get("source") or bom.get("supplier") or "")
        rows.append((
            keys,
            first.role,
            first.process or "",
            first.material_category,
            len(entries),
            spec_label,
            source_label,
        ))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["part_key", "role", "process", "material_category", "quantity", "spec", "source"])
    for row in rows:
        writer.writerow(row)
    _write_text_lf(proj_root / "docs" / "bom.csv", buf.getvalue())


def _write_assembly_md(
    proj_root: Path,
    project_doc: Mapping[str, Any],
    version: str,
    context: am.AuditContext,
    assembly_result: Any,
) -> None:
    lang = project_doc.get("default_lang", "en")
    title = project_doc.get("title", "Project")
    lines: List[str] = []
    if lang == "ja":
        lines.append(f"# 組立手順（{title} / {version}）")
        lines.append("")
        lines.append("## 部品一覧")
        lines.append("")
        lines.append("| 部品キー | 区分 | 加工方法 | 材料分類 |")
        lines.append("|---|---|---|---|")
        for entry in assembly_result.parts:
            role_ja = "製造部品" if entry.role == "manufactured" else "市販部品"
            lines.append(f"| `{entry.key}` | {role_ja} | `{entry.process or '-'}` | `{entry.material_category}` |")
        lines.append("")
        lines.append("## 組付順序")
        lines.append("")
        if context.assembly_sequence:
            lines.append("| 手順 | 部品 | 挿入方向 | 締結 ID | 保守カバー |")
            lines.append("|---|---|---|---|---|")
            for step in sorted(context.assembly_sequence, key=lambda s: (s.step, s.part)):
                idir = f"[{step.insert_dir[0]:.2f}, {step.insert_dir[1]:.2f}, {step.insert_dir[2]:.2f}]"
                fids = ", ".join(step.fastener_ids) if step.fastener_ids else "-"
                sc = "対象" if step.service_cover else "-"
                lines.append(f"| {step.step} | `{step.part}` | `{idir}` | {fids} | {sc} |")
        else:
            lines.append("組付順序は未定義です。")
    else:
        lines.append(f"# Assembly Guide ({title} / {version})")
        lines.append("")
        lines.append("## Parts List")
        lines.append("")
        lines.append("| Part Key | Role | Process | Material Category |")
        lines.append("|---|---|---|---|")
        for entry in assembly_result.parts:
            lines.append(f"| `{entry.key}` | `{entry.role}` | `{entry.process or '-'}` | `{entry.material_category}` |")
        lines.append("")
        lines.append("## Assembly Sequence")
        lines.append("")
        if context.assembly_sequence:
            lines.append("| Step | Part | Insert Direction | Fastener IDs | Service Cover |")
            lines.append("|---|---|---|---|---|")
            for step in sorted(context.assembly_sequence, key=lambda s: (s.step, s.part)):
                idir = f"[{step.insert_dir[0]:.2f}, {step.insert_dir[1]:.2f}, {step.insert_dir[2]:.2f}]"
                fids = ", ".join(step.fastener_ids) if step.fastener_ids else "-"
                sc = "yes" if step.service_cover else "-"
                lines.append(f"| {step.step} | `{step.part}` | `{idir}` | {fids} | {sc} |")
        else:
            lines.append("No assembly sequence declared.")
    lines.append("")
    _write_text_lf(proj_root / "docs" / "assembly.md", "\n".join(lines))


def build_project_version(
    project_dir: Union[Path, str],
    version: str,
    *,
    tier: str = "auto",
    kerf_mode: str = "slicer_lightburn",
    use_chromium: bool = True,
) -> BuildVersionResult:
    if type(tier) is not str or tier not in TIER_CHOICES:
        raise PipelineValidationError(f"tier must be one of {sorted(TIER_CHOICES)}, got {tier!r}")
    if type(kerf_mode) is not str or kerf_mode not in KERF_MODES:
        raise PipelineValidationError(f"kerf_mode must be one of {sorted(KERF_MODES)}, got {kerf_mode!r}")
    if type(version) is not str or not VERSION_RE.match(version) or is_windows_reserved_stem(version):
        raise PipelineValidationError(f"version must match {VERSION_RE.pattern}, got {version!r}")

    proj_root = _check_not_legacy(project_dir, "project_dir")
    if not proj_root.is_dir():
        raise PipelineValidationError(f"project_dir is not an existing directory: {proj_root}")

    tier_evaluated, pro_exporter = _resolve_tier_and_hooks(tier)
    checkers = list_checkers(tier_evaluated)

    project_path = _checked_project_file(proj_root, "project.json", "project.json")
    project_doc = _validate_project_doc(_read_json_strict(project_path, "project.json"))

    params_path = _checked_project_file(proj_root, Path("params") / f"{version}.json", f"params/{version}.json")
    try:
        params_doc = load_params_doc(params_path)
    except ParamsValidationError as exc:
        raise PipelineValidationError(f"params/{version}.json: {exc}") from None

    parent_doc: Optional[Dict[str, Any]] = None
    parents = params_doc.get("parents") or []
    if parents:
        parent_rel = Path("params") / f"{parents[0]}.json"
        if (proj_root / parent_rel).exists():
            parent_path = _checked_project_file(proj_root, parent_rel, f"params/{parents[0]}.json")
            parent_doc = _read_json_strict(parent_path, f"params/{parents[0]}.json")

    spec_rel = Path("design") / f"spec_{version}.json"
    spec_doc: Optional[Dict[str, Any]] = None
    if (proj_root / spec_rel).exists():
        spec_path = _checked_project_file(proj_root, spec_rel, f"design/spec_{version}.json")
        spec_doc = _read_json_strict(spec_path, f"design/spec_{version}.json")

    out_dir = proj_root / "out" / version
    report_path = out_dir / REPORT_NAME
    audit_manifest_path = out_dir / AUDIT_MANIFEST_NAME
    unverified_fits = _compute_unverified_critical_fits(params_doc)

    k7_findings = list(check_k7(params_doc, parent_doc, require_parent_when_declared=True))
    try:
        evaluated = evaluate_params(params_doc)
    except ParamsCycleError:
        cycle_findings: List[CheckFinding] = list(k7_findings)
        evaluated_ids: List[str] = ["K7"]
        if tier_evaluated == "free":
            cycle_findings.extend(pro_tier_findings())
            evaluated_ids.extend(PRO_CHECK_IDS)
        evaluated_ids.extend(spec.check_id for spec in checkers)
        for spec in checkers:
            cycle_findings.append(
                CheckFinding(
                    id=spec.check_id,
                    severity="unverified",
                    parts=(),
                    measured={"reason": "params_cycle_blocked_model_build"},
                    rule={"source": "monozukuri-next-audit/references/checks-k0-k12.md#K7", "limit": "params DAG must be acyclic"},
                    suggested_action="Break the parameter dependency cycle reported by K7-cycle and re-run build_version.",
                )
            )
        report = assemble_checks_report(version, cycle_findings, evaluated_ids, tier_evaluated=tier_evaluated)
        report["target"] = {"mode": "native", "path": os.path.realpath(str(proj_root))}
        out_dir.mkdir(parents=True, exist_ok=True)
        env_setup.atomic_write_json(report_path, report)
        _update_version_manifest(
            out_dir,
            version,
            gate_passed=report["gate_passed"],
            blocker_count=report["summary"]["blocker"],
            unverified_critical_fits=unverified_fits,
        )
        return BuildVersionResult(
            project_dir=proj_root,
            version=version,
            tier_evaluated=tier_evaluated,
            gate_passed=bool(report["gate_passed"]),
            summary=dict(report["summary"]),
            exported_files=(),
            view_files=(),
            report_path=report_path,
            audit_manifest_path=audit_manifest_path,
            unverified_critical_fits=unverified_fits,
            warnings=(),
        )
    except ParamsError as exc:
        raise PipelineValidationError(f"params/{version}.json evaluation failed: {exc}") from None

    unverified_fits = tuple(sorted(set(evaluated.unverified_critical_fits)))

    model_path = _checked_project_file(proj_root, "model.py", "model.py")
    model_source = model_path.read_text(encoding="utf-8")

    raw_output = _load_and_run_model(model_path, version, proj_root, evaluated)
    try:
        assembly_result = normalize_project_output(raw_output)
    except CadValidationError as exc:
        raise PipelineExecutionError(f"invalid build_project return value: {exc}") from None
    except CadGeometryError as exc:
        raise PipelineGeometryError(str(exc)) from None

    merged_manifest = merge_native_audit_manifest(
        project_doc, params_doc, spec_doc, assembly_result, evaluated_params=evaluated.values
    )
    datums = spec_doc.get("datums", {}) if isinstance(spec_doc, Mapping) else {}
    datum_root = datums.get("root") if isinstance(datums, Mapping) and isinstance(datums.get("root"), str) and datums.get("root").strip() else None
    base_ctx = am.build_audit_context_from_manifest(merged_manifest)
    context = dataclasses.replace(base_ctx, source_mode="native", datum_root=datum_root)

    out_dir.mkdir(parents=True, exist_ok=True)
    mfg_dir = out_dir / "mfg"
    if mfg_dir.exists():
        shutil.rmtree(mfg_dir)

    exported_files: List[Mapping[str, object]] = []
    warnings_out: List[str] = []
    try:
        free_res = export_free_formats(
            assembly_result.parts,
            out_dir,
            formats=("3mf", "stl", "glb", "svg"),
            flat_patterns=assembly_result.flat_patterns,
            kerf_mode=kerf_mode,
            version=version,
        )
        exported_files.extend(free_res.get("files", []))
        warnings_out.extend(free_res.get("warnings", []))

        if tier_evaluated == "pro" and pro_exporter is not None:
            pro_res = pro_exporter(
                assembly_result.parts,
                out_dir,
                flat_patterns=assembly_result.flat_patterns,
                kerf_mode=kerf_mode,
                version=version,
            )
            exported_files.extend(pro_res.get("files", []))
            warnings_out.extend(pro_res.get("warnings", []))
    except Exception:
        if mfg_dir.exists():
            shutil.rmtree(mfg_dir, ignore_errors=True)
        raise

    env_setup.atomic_write_json(audit_manifest_path, merged_manifest)
    _write_text_lf(out_dir / "model_snapshot.py", model_source)

    from . import geometry_io as gio

    loaded_parts = [
        gio.part_from_brep(entry.key, entry.solid.solids()[0], model_path)
        for entry in assembly_result.parts
    ]
    loaded_assembly = gio.make_assembly(loaded_parts, unit_applied="mm")

    findings: List[CheckFinding] = list(k7_findings)
    evaluated_ids = ["K7"]
    if tier_evaluated == "free":
        findings.extend(pro_tier_findings())
        evaluated_ids.extend(PRO_CHECK_IDS)
    evaluated_ids.extend(spec.check_id for spec in checkers)
    for spec in checkers:
        findings.extend(spec.runner(loaded_assembly, context))

    findings = list(sr.attach_auto_sections(findings, loaded_assembly, out_dir, use_chromium=use_chromium))
    part_colors = {entry.key: entry.color for entry in assembly_result.parts if entry.color is not None}
    view_files = render_assembly_views(
        loaded_assembly,
        context,
        out_dir,
        part_colors=part_colors,
        use_chromium=use_chromium,
    )

    report = assemble_checks_report(version, findings, evaluated_ids, tier_evaluated=tier_evaluated)
    report["target"] = {"mode": "native", "path": os.path.realpath(str(proj_root))}
    env_setup.atomic_write_json(report_path, report)

    _write_scene_json(out_dir, version, assembly_result, loaded_assembly, view_files)
    _update_version_manifest(
        out_dir,
        version,
        gate_passed=report["gate_passed"],
        blocker_count=report["summary"]["blocker"],
        unverified_critical_fits=unverified_fits,
    )
    _write_bom_csv(proj_root, assembly_result)
    _write_assembly_md(proj_root, project_doc, version, context, assembly_result)

    return BuildVersionResult(
        project_dir=proj_root,
        version=version,
        tier_evaluated=tier_evaluated,
        gate_passed=bool(report["gate_passed"]),
        summary=dict(report["summary"]),
        exported_files=tuple(exported_files),
        view_files=view_files,
        report_path=report_path,
        audit_manifest_path=audit_manifest_path,
        unverified_critical_fits=unverified_fits,
        warnings=tuple(warnings_out),
    )
