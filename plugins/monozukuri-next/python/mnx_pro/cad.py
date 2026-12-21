from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from mnx_core.cad import (
    CUT2D_PROCESSES,
    KERF_MODES,
    CadGeometryError,
    CadRuntimeError,
    CadSafetyError,
    CadValidationError,
    FlatPatternEntry,
    HoleCallout,
    PartEntry,
    _b3d,
    _compensate_flat_pattern,
    _require_finite,
    _require_nonempty_str,
    _safe_child_path,
    _validate_out_dir,
)
from mnx_core.env_setup import atomic_write_json

__all__ = [
    "PRO_EXPORT_FORMATS",
    "export_pro_formats",
]

PRO_EXPORT_FORMATS: FrozenSet[str] = frozenset({"step", "step_parts", "dxf", "sheet_dxf", "hole_callouts"})

BEND_DIRECTIONS: FrozenSet[str] = frozenset({"up", "down"})


def _ezdxf() -> Any:
    try:
        import ezdxf
    except ImportError as exc:
        raise CadRuntimeError(
            "ezdxf is required for DXF export; run inside ~/.monozukuri-next/venv"
        ) from exc
    return ezdxf


def _clone_labeled_solid(entry: PartEntry) -> Any:
    raw_solid = entry.solid.solids()[0]
    cloned = raw_solid.copy() if hasattr(raw_solid, "copy") else copy.copy(raw_solid)
    cloned.label = entry.key
    return cloned


def _validate_version_token(version: object) -> str:
    ver = _require_nonempty_str(version, "version")
    if "/" in ver or "\\" in ver or ".." in ver:
        raise CadValidationError(f"version must not contain path separators or '..': {ver!r}")
    return ver


def _validate_point2(value: object, label: str) -> Tuple[float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise CadValidationError(f"{label} must be a 2-element numeric sequence, got {value!r}")
    return (_require_finite(value[0], f"{label}[0]"), _require_finite(value[1], f"{label}[1]"))


def _validate_bend_lines(
    fp: FlatPatternEntry,
) -> List[Tuple[Tuple[float, float], Tuple[float, float], str]]:
    validated: List[Tuple[Tuple[float, float], Tuple[float, float], str]] = []
    for idx, item in enumerate(fp.bend_lines):
        if not isinstance(item, Mapping):
            raise CadValidationError(f"{fp.part_key}.bend_lines[{idx}] must be a mapping")
        start = _validate_point2(item.get("start_mm"), f"{fp.part_key}.bend_lines[{idx}].start_mm")
        end = _validate_point2(item.get("end_mm"), f"{fp.part_key}.bend_lines[{idx}].end_mm")
        if (start[0] - end[0]) ** 2 + (start[1] - end[1]) ** 2 <= 1e-12:
            raise CadGeometryError(f"{fp.part_key}.bend_lines[{idx}] has zero length")
        direction = item.get("direction")
        if type(direction) is not str or direction not in BEND_DIRECTIONS:
            raise CadValidationError(
                f"{fp.part_key}.bend_lines[{idx}].direction must be one of {sorted(BEND_DIRECTIONS)}, got {direction!r}"
            )
        validated.append((start, end, direction))
    return validated


def _poly_ring_points(poly: Any) -> List[Tuple[float, float]]:
    coords = [(float(x), float(y)) for x, y, *_ in poly.exterior.coords]
    if len(coords) >= 2 and coords[0] == coords[-1]:
        return coords[:-1]
    return coords


def _extents_2d(
    outers: Sequence[Any],
    inners: Sequence[Any],
    engraves: Sequence[Any],
    thickness_mm: float,
) -> List[float]:
    all_geoms = list(outers) + list(inners) + list(engraves)
    min_x = min(float(g.bounds[0]) for g in all_geoms)
    min_y = min(float(g.bounds[1]) for g in all_geoms)
    max_x = max(float(g.bounds[2]) for g in all_geoms)
    max_y = max(float(g.bounds[3]) for g in all_geoms)
    return [round(max(1e-3, max_x - min_x), 6), round(max(1e-3, max_y - min_y), 6), round(thickness_mm, 6)]


def _write_cut2d_dxf(
    out_path: Path,
    outers: Sequence[Any],
    inners: Sequence[Any],
    engraves: Sequence[Any],
) -> None:
    ezdxf = _ezdxf()
    doc = ezdxf.new("R2000")
    doc.header["$INSUNITS"] = 4
    doc.layers.add("CUT_OUTER", color=5)
    doc.layers.add("CUT_INNER", color=1)
    doc.layers.add("ENGRAVE", color=3)
    msp = doc.modelspace()
    for poly in outers:
        msp.add_lwpolyline(_poly_ring_points(poly), close=True, dxfattribs={"layer": "CUT_OUTER"})
    for poly in inners:
        msp.add_lwpolyline(_poly_ring_points(poly), close=True, dxfattribs={"layer": "CUT_INNER"})
    for ls in engraves:
        pts = [(float(x), float(y)) for x, y, *_ in ls.coords]
        msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": "ENGRAVE"})
    doc.saveas(str(out_path))


def _write_sheet_dxf(
    out_path: Path,
    outers: Sequence[Any],
    inners: Sequence[Any],
    bends: Sequence[Tuple[Tuple[float, float], Tuple[float, float], str]],
) -> None:
    ezdxf = _ezdxf()
    doc = ezdxf.new("R2000", setup=True)
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTER_CUT", color=7)
    doc.layers.add("INNER_CUT", color=1)
    doc.layers.add("BEND_UP", color=4, linetype="DASHED")
    doc.layers.add("BEND_DOWN", color=6, linetype="CENTER")
    msp = doc.modelspace()
    for poly in outers:
        msp.add_lwpolyline(_poly_ring_points(poly), close=True, dxfattribs={"layer": "OUTER_CUT"})
    for poly in inners:
        msp.add_lwpolyline(_poly_ring_points(poly), close=True, dxfattribs={"layer": "INNER_CUT"})
    for start, end, direction in bends:
        layer = "BEND_UP" if direction == "up" else "BEND_DOWN"
        msp.add_line(start, end, dxfattribs={"layer": layer})
    doc.saveas(str(out_path))


def export_pro_formats(
    parts: Sequence[PartEntry],
    out_dir: Union[Path, str],
    *,
    formats: Sequence[str] = ("step", "step_parts", "dxf", "sheet_dxf", "hole_callouts"),
    flat_patterns: Optional[Sequence[FlatPatternEntry]] = None,
    kerf_mode: str = "slicer_lightburn",
    version: str = "v01",
) -> Dict[str, object]:
    """Export Pro-tier deliverables (labeled STEP, kerf/sheet DXF, and hole_callouts.json)."""
    if not isinstance(formats, (tuple, list, set, frozenset)) or len(formats) == 0:
        raise CadValidationError("formats must be a non-empty sequence of format names")
    fmt_list: List[str] = []
    for raw_fmt in formats:
        if type(raw_fmt) is not str or not raw_fmt.strip():
            raise CadValidationError(f"format name must be a non-empty string, got {raw_fmt!r}")
        f_norm = raw_fmt.strip().lower()
        if f_norm not in PRO_EXPORT_FORMATS:
            raise CadValidationError(
                f"unknown Pro export format {raw_fmt!r}; supported formats are {sorted(PRO_EXPORT_FORMATS)}"
            )
        if f_norm not in fmt_list:
            fmt_list.append(f_norm)

    if type(kerf_mode) is not str or kerf_mode not in KERF_MODES:
        raise CadValidationError(f"kerf_mode must be one of {sorted(KERF_MODES)}, got {kerf_mode!r}")
    ver = _validate_version_token(version)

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

    mfg_parts = [entry for entry in parts if entry.role == "manufactured"]
    cut2d_fps = [fp for fp in fp_list if fp.process in CUT2D_PROCESSES]
    sheet_fps = [fp for fp in fp_list if fp.process == "sheet_metal"]

    if "step" in fmt_list and parts:
        _safe_child_path(base_dir, "mfg", "step", f"assembly_{ver}.step")
    if "step_parts" in fmt_list and mfg_parts:
        for entry in mfg_parts:
            _safe_child_path(base_dir, "mfg", "step", f"{entry.key}.step")
            if entry.process == "sheet_metal":
                _safe_child_path(base_dir, "mfg", "sheet_metal", f"{entry.key}.step")
    if "dxf" in fmt_list and cut2d_fps:
        for fp in cut2d_fps:
            _safe_child_path(base_dir, "mfg", "cut2d", f"{fp.part_key}.dxf")
    if "sheet_dxf" in fmt_list and sheet_fps:
        for fp in sheet_fps:
            _safe_child_path(base_dir, "mfg", "sheet_metal", f"{fp.part_key}_flat.dxf")
    if "hole_callouts" in fmt_list:
        _safe_child_path(base_dir, "mfg", "hole_callouts.json")

    cut2d_prepared: List[Tuple[FlatPatternEntry, List[Any], List[Any], List[Any], List[float]]] = []
    if "dxf" in fmt_list:
        for fp in cut2d_fps:
            linked_part = part_map.get(fp.part_key)
            if fp.laser_safe is False or (linked_part is not None and linked_part.laser_safe is False):
                raise CadSafetyError(
                    f"laser_safe is False for part {fp.part_key!r}; refusing to export 2D laser DXF"
                )
            outers, inners, engraves = _compensate_flat_pattern(fp, kerf_mode)
            extents = _extents_2d(outers, inners, engraves, fp.thickness_mm)
            cut2d_prepared.append((fp, outers, inners, engraves, extents))

    sheet_prepared: List[
        Tuple[FlatPatternEntry, List[Any], List[Any], List[Tuple[Tuple[float, float], Tuple[float, float], str]], List[float]]
    ] = []
    if "sheet_dxf" in fmt_list:
        for fp in sheet_fps:
            outers, inners, engraves = _compensate_flat_pattern(fp, "slicer_lightburn")
            bends = _validate_bend_lines(fp)
            extents = _extents_2d(outers, inners, engraves, fp.thickness_mm)
            sheet_prepared.append((fp, outers, inners, bends, extents))

    files_out: List[Dict[str, object]] = []
    warnings_out: List[str] = []

    if "step" in fmt_list and parts:
        b3d = _b3d()
        step_dir = _safe_child_path(base_dir, "mfg", "step")
        step_dir.mkdir(parents=True, exist_ok=True)
        out_asm = _safe_child_path(base_dir, "mfg", "step", f"assembly_{ver}.step")
        children = [_clone_labeled_solid(entry) for entry in parts]
        asm_compound = b3d.Compound(label="assembly", children=children)
        b3d.export_step(asm_compound, str(out_asm))
        bb = asm_compound.bounding_box()
        files_out.append(
            {
                "format": "step",
                "part_key": "__assembly__",
                "path": str(out_asm),
                "size_bytes": out_asm.stat().st_size,
                "extents_mm": [
                    round(float(bb.size.X), 6),
                    round(float(bb.size.Y), 6),
                    round(float(bb.size.Z), 6),
                ],
            }
        )

    if "step_parts" in fmt_list and mfg_parts:
        b3d = _b3d()
        step_dir = _safe_child_path(base_dir, "mfg", "step")
        step_dir.mkdir(parents=True, exist_ok=True)
        for entry in mfg_parts:
            labeled = _clone_labeled_solid(entry)
            bb = labeled.bounding_box()
            extents = [round(float(bb.size.X), 6), round(float(bb.size.Y), 6), round(float(bb.size.Z), 6)]
            out_part = _safe_child_path(base_dir, "mfg", "step", f"{entry.key}.step")
            b3d.export_step(labeled, str(out_part))
            files_out.append(
                {
                    "format": "step_parts",
                    "part_key": entry.key,
                    "path": str(out_part),
                    "size_bytes": out_part.stat().st_size,
                    "extents_mm": extents,
                }
            )
            if entry.process == "sheet_metal":
                sm_dir = _safe_child_path(base_dir, "mfg", "sheet_metal")
                sm_dir.mkdir(parents=True, exist_ok=True)
                out_sm_step = _safe_child_path(base_dir, "mfg", "sheet_metal", f"{entry.key}.step")
                b3d.export_step(labeled, str(out_sm_step))
                files_out.append(
                    {
                        "format": "step_parts",
                        "part_key": entry.key,
                        "path": str(out_sm_step),
                        "size_bytes": out_sm_step.stat().st_size,
                        "extents_mm": extents,
                    }
                )

    if "dxf" in fmt_list and cut2d_prepared:
        cut_dir = _safe_child_path(base_dir, "mfg", "cut2d")
        cut_dir.mkdir(parents=True, exist_ok=True)
        for fp, outers, inners, engraves, extents in cut2d_prepared:
            out_dxf = _safe_child_path(base_dir, "mfg", "cut2d", f"{fp.part_key}.dxf")
            _write_cut2d_dxf(out_dxf, outers, inners, engraves)
            files_out.append(
                {
                    "format": "dxf",
                    "part_key": fp.part_key,
                    "path": str(out_dxf),
                    "size_bytes": out_dxf.stat().st_size,
                    "extents_mm": extents,
                }
            )

    if "sheet_dxf" in fmt_list and sheet_prepared:
        sm_dir = _safe_child_path(base_dir, "mfg", "sheet_metal")
        sm_dir.mkdir(parents=True, exist_ok=True)
        for fp, outers, inners, bends, extents in sheet_prepared:
            out_sdxf = _safe_child_path(base_dir, "mfg", "sheet_metal", f"{fp.part_key}_flat.dxf")
            _write_sheet_dxf(out_sdxf, outers, inners, bends)
            files_out.append(
                {
                    "format": "sheet_dxf",
                    "part_key": fp.part_key,
                    "path": str(out_sdxf),
                    "size_bytes": out_sdxf.stat().st_size,
                    "extents_mm": extents,
                }
            )

    if "hole_callouts" in fmt_list:
        mfg_dir = _safe_child_path(base_dir, "mfg")
        mfg_dir.mkdir(parents=True, exist_ok=True)
        out_json = _safe_child_path(base_dir, "mfg", "hole_callouts.json")
        all_callouts: List[HoleCallout] = []
        for entry in parts:
            all_callouts.extend(entry.hole_callouts)
        all_callouts.sort(key=lambda c: (c.part_key, c.hole_id))
        payload: Dict[str, object] = {
            "schema_version": 1,
            "version": ver,
            "callouts": [c.to_dict() for c in all_callouts],
        }
        atomic_write_json(out_json, payload)
        files_out.append(
            {
                "format": "hole_callouts",
                "part_key": "__assembly__",
                "path": str(out_json),
                "size_bytes": out_json.stat().st_size,
                "callout_count": len(all_callouts),
            }
        )

    return {
        "tier": "pro",
        "version": ver,
        "kerf_mode": kerf_mode,
        "files": files_out,
        "warnings": warnings_out,
    }
