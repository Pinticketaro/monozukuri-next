from __future__ import annotations

from typing import Any, FrozenSet

from mnx_core.cad import (
    DRIVE_LOCK_TYPES,
    FREE_EXPORT_FORMATS,
    HOLE_CALLOUT_KINDS,
    AssemblyResult,
    BearingSeatResult,
    CadError,
    CadGeometryError,
    CadRuntimeError,
    CadSafetyError,
    CadTierError,
    CadValidationError,
    FastenerPairResult,
    FlatPatternEntry,
    HoleCallout,
    IoCutoutResult,
    JointEntry,
    Keepout,
    PartEntry,
    SkeletonDatums,
    attach_linear_joint,
    attach_revolute_joint,
    attach_rigid_joint,
    bearing_seat_pair,
    build_skeleton,
    catalog_part,
    connect_joints,
    export_free_formats,
    extrusion_frame,
    fastener_pair,
    gt2_pulley,
    io_cutout_pair,
    lip_groove_pair,
    normalize_project_output,
    shaft_hub_pair,
    tab_slot_pair,
)
from mnx_core.catalog import (
    CATALOG_CATEGORIES,
    CatalogError,
    CatalogItem,
    CatalogNotFoundError,
    get_catalog_item,
    get_fastener_spec,
    get_standard_gt2_belt_teeth,
    list_catalog_items,
)
from mnx_core.pipeline import ImportedCotsStep, import_cots_step

_pro_cad: Any
try:
    from mnx_pro import cad as _pro_cad
except ModuleNotFoundError as exc:
    if exc.name not in {"mnx_pro", "mnx_pro.cad"}:
        raise
    _pro_cad = None


def _pro_tier_stub(name: str) -> Any:
    def _stub(*args: Any, **kwargs: Any) -> Any:
        raise CadTierError(f"Pro tier (mnx_pro) is required for {name}")

    _stub.__name__ = name
    return _stub


PRO_EXPORT_FORMATS: FrozenSet[str] = (
    _pro_cad.PRO_EXPORT_FORMATS
    if _pro_cad is not None
    else frozenset({"step", "step_parts", "dxf", "sheet_dxf", "hole_callouts"})
)

export_pro_formats = (
    _pro_cad.export_pro_formats
    if _pro_cad is not None
    else _pro_tier_stub("export_pro_formats")
)

__all__ = [
    "AssemblyResult",
    "BearingSeatResult",
    "CATALOG_CATEGORIES",
    "CadError",
    "CadGeometryError",
    "CadRuntimeError",
    "CadSafetyError",
    "CadTierError",
    "CadValidationError",
    "CatalogError",
    "CatalogItem",
    "CatalogNotFoundError",
    "DRIVE_LOCK_TYPES",
    "FREE_EXPORT_FORMATS",
    "FastenerPairResult",
    "FlatPatternEntry",
    "HOLE_CALLOUT_KINDS",
    "HoleCallout",
    "ImportedCotsStep",
    "IoCutoutResult",
    "JointEntry",
    "Keepout",
    "PRO_EXPORT_FORMATS",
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
    "export_pro_formats",
    "extrusion_frame",
    "fastener_pair",
    "get_catalog_item",
    "get_fastener_spec",
    "get_standard_gt2_belt_teeth",
    "gt2_pulley",
    "import_cots_step",
    "io_cutout_pair",
    "lip_groove_pair",
    "list_catalog_items",
    "normalize_project_output",
    "shaft_hub_pair",
    "tab_slot_pair",
]
