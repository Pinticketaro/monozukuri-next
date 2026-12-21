from __future__ import annotations

import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

__all__ = [
    "CATALOG_CATEGORIES",
    "CatalogError",
    "CatalogItem",
    "CatalogNotFoundError",
    "get_catalog_item",
    "get_fastener_spec",
    "get_standard_gt2_belt_teeth",
    "list_catalog_items",
]

CATALOG_CATEGORIES: Tuple[str, ...] = (
    "fastener",
    "bearing",
    "linear_bushing",
    "shaft",
    "extrusion",
    "pulley_belt",
    "actuator",
    "io_connector",
)

_STANDARD_GT2_BELT_TEETH: Tuple[int, ...] = (
    48,
    50,
    55,
    56,
    58,
    60,
    61,
    63,
    65,
    68,
    70,
    72,
    75,
    76,
    79,
    80,
    82,
    85,
    90,
    94,
    96,
    100,
    104,
    110,
    114,
    120,
    125,
    130,
    140,
    150,
    160,
    175,
    180,
    190,
    200,
    225,
    250,
    280,
    300,
    305,
    350,
    380,
    400,
    426,
    450,
)


class CatalogError(ValueError):
    """Base error for built-in standard component catalog operations."""


class CatalogNotFoundError(CatalogError):
    """Raised when a catalog category or item_id does not exist."""


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(v) for v in value)
    return value


def _validate_positive_finite(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CatalogError(f"{label} must be a finite positive number, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise CatalogError(f"{label} must be a finite positive number, got {value!r}")
    return num


@dataclass(frozen=True)
class CatalogItem:
    category: str
    item_id: str
    standard: str
    display_name: str
    bom_name: str
    dims_mm: Mapping[str, object]
    max_dims_mm: Tuple[float, float, float]
    metadata: Mapping[str, object]

    def __post_init__(self) -> None:
        if type(self.category) is not str or self.category not in CATALOG_CATEGORIES:
            raise CatalogError(f"invalid catalog category: {self.category!r}")
        for field_name in ("item_id", "standard", "display_name", "bom_name"):
            val = getattr(self, field_name)
            if type(val) is not str or not val.strip():
                raise CatalogError(f"{field_name} must be a non-empty string, got {val!r}")
        if not isinstance(self.dims_mm, Mapping):
            raise CatalogError(f"dims_mm must be a mapping, got {type(self.dims_mm).__name__}")
        if not isinstance(self.metadata, Mapping):
            raise CatalogError(f"metadata must be a mapping, got {type(self.metadata).__name__}")
        if not isinstance(self.max_dims_mm, (tuple, list)) or len(self.max_dims_mm) != 3:
            raise CatalogError(f"max_dims_mm must be a 3-tuple of positive floats, got {self.max_dims_mm!r}")
        dims_3 = (
            _validate_positive_finite(self.max_dims_mm[0], "max_dims_mm[0]"),
            _validate_positive_finite(self.max_dims_mm[1], "max_dims_mm[1]"),
            _validate_positive_finite(self.max_dims_mm[2], "max_dims_mm[2]"),
        )
        object.__setattr__(self, "dims_mm", _freeze_value(self.dims_mm))
        object.__setattr__(self, "max_dims_mm", dims_3)
        object.__setattr__(self, "metadata", _freeze_value(self.metadata))


def _make_metric_fastener(
    item_id: str,
    thread: str,
    nominal_d: float,
    pitch: float,
    tap_drill: float,
    clearance: Tuple[float, float, float],
    socket_head: Tuple[float, float],
    pan_head: Tuple[float, float],
    csk_head: Tuple[float, float],
    hex_head: Tuple[float, float],
    counterbore_d: float,
    nut: Tuple[float, float, float],
    washer: Tuple[float, float],
    tool_keepout_od: float,
    insert: Tuple[float, float, float],
    standard_lengths: Sequence[float],
) -> CatalogItem:
    lengths = tuple(float(v) for v in standard_lengths)
    dims: Dict[str, object] = {
        "thread": thread,
        "nominal_d_mm": float(nominal_d),
        "pitch_mm": float(pitch),
        "tap_drill_mm": float(tap_drill),
        "clearance_mm": {
            1: float(clearance[0]),
            2: float(clearance[1]),
            3: float(clearance[2]),
        },
        "socket_head": {"dk": float(socket_head[0]), "k": float(socket_head[1])},
        "pan_head": {"dk": float(pan_head[0]), "k": float(pan_head[1])},
        "csk_head": {"dk": float(csk_head[0]), "k": float(csk_head[1])},
        "hex_head": {"s": float(hex_head[0]), "k": float(hex_head[1])},
        "counterbore_d_mm": float(counterbore_d),
        "nut": {"s": float(nut[0]), "e": float(nut[1]), "m": float(nut[2])},
        "washer": {"od": float(washer[0]), "t": float(washer[1])},
        "tool_keepout_od_mm": float(tool_keepout_od),
        "insert": {
            "pilot_d": float(insert[0]),
            "len": float(insert[1]),
            "min_wall": float(insert[2]),
        },
        "standoff": {"hex_s": float(nut[0]), "od": float(nut[1])},
        "standard_lengths_mm": lengths,
    }
    max_d = max(float(socket_head[0]), float(pan_head[0]), float(csk_head[0]), float(nut[1]))
    ref_len = lengths[0] + float(socket_head[1])
    return CatalogItem(
        category="fastener",
        item_id=item_id,
        standard="ISO 4762 / JIS B 1176 / JIS B 1001",
        display_name=f"{thread} Metric Fastener Family",
        bom_name=f"ISO 4762 {thread}",
        dims_mm=dims,
        max_dims_mm=(max_d, max_d, ref_len),
        metadata={
            "kind": "metric_screw",
            "thread": thread,
            "clearance_standard": "JIS B 1001",
            "insert_basis": "CNC Kitchen / ruthex",
            "tool_keepout_od_mm": float(tool_keepout_od),
        },
    )


def _make_dowel_pin(d_mm: float, standard_lengths: Sequence[float]) -> CatalogItem:
    tag = str(int(d_mm))
    lengths = tuple(float(v) for v in standard_lengths)
    return CatalogItem(
        category="fastener",
        item_id=f"dowel_pin_{tag}",
        standard="JIS B 1354 / ISO 2338",
        display_name=f"Dowel Pin phi{tag} mm",
        bom_name=f"JIS B 1354 {tag}m6",
        dims_mm={
            "nominal_d_mm": float(d_mm),
            "standard_lengths_mm": lengths,
        },
        max_dims_mm=(float(d_mm), float(d_mm), lengths[0]),
        metadata={
            "kind": "dowel_pin",
            "tolerance_class": "m6",
            "hole_fit_press": "H7",
            "hole_fit_slip": "F7",
        },
    )


def _make_retaining_ring(
    ring_kind: str,
    shaft_d: float,
    groove_d: float,
    groove_w: float,
    thickness: float,
    od: float,
    designation: Optional[str] = None,
) -> CatalogItem:
    tag = str(int(shaft_d))
    is_e = ring_kind == "e_ring"
    std = "JIS B 2808" if is_e else "JIS B 2804"
    label = "E-Ring" if is_e else "C-Ring (External)"
    code = designation if designation is not None else (f"E-{groove_d:g}" if is_e else f"S-{tag}")
    bom = f"{std} {code}"
    return CatalogItem(
        category="fastener",
        item_id=f"{ring_kind}_{tag}",
        standard=std,
        display_name=f"{label} {code} for phi{tag} mm Shaft",
        bom_name=bom,
        dims_mm={
            "shaft_d_mm": float(shaft_d),
            "groove_d_mm": float(groove_d),
            "groove_w_mm": float(groove_w),
            "thickness_mm": float(thickness),
            "od_mm": float(od),
        },
        max_dims_mm=(float(od), float(od), float(thickness)),
        metadata={
            "kind": ring_kind,
            "designation": code,
            "shaft_d_mm": float(shaft_d),
        },
    )


def _make_bearing(
    item_id: str,
    display_name: str,
    id_mm: float,
    od_mm: float,
    width_mm: float,
    inner_shoulder_od_mm: float,
    outer_shoulder_id_mm: float,
    c0r_n: float,
    *,
    flange_od_mm: Optional[float] = None,
    flange_w_mm: Optional[float] = None,
) -> CatalogItem:
    dims: Dict[str, object] = {
        "id_mm": float(id_mm),
        "od_mm": float(od_mm),
        "width_mm": float(width_mm),
        "inner_shoulder_od_mm": float(inner_shoulder_od_mm),
        "outer_shoulder_id_mm": float(outer_shoulder_id_mm),
        "c0r_n": float(c0r_n),
    }
    env_d = float(od_mm)
    if flange_od_mm is not None and flange_w_mm is not None:
        dims["flange_od_mm"] = float(flange_od_mm)
        dims["flange_w_mm"] = float(flange_w_mm)
        env_d = max(env_d, float(flange_od_mm))
    return CatalogItem(
        category="bearing",
        item_id=item_id,
        standard="JIS B 1521 / ISO 15",
        display_name=display_name,
        bom_name=f"Deep Groove Ball Bearing {item_id.upper()}",
        dims_mm=dims,
        max_dims_mm=(env_d, env_d, float(width_mm)),
        metadata={
            "housing_fit": "H7",
            "shaft_fit": "g6",
            "c0r_n": float(c0r_n),
            "flanged": flange_od_mm is not None,
        },
    )


def _make_linear_bushing(
    item_id: str,
    shaft_d_mm: float,
    od_mm: float,
    length_mm: float,
    groove_span_mm: float,
) -> CatalogItem:
    return CatalogItem(
        category="linear_bushing",
        item_id=item_id,
        standard="MISUMI / THK LM-UU Series",
        display_name=f"Linear Bushing {item_id.upper()}",
        bom_name=f"Linear Bushing {item_id.upper()}",
        dims_mm={
            "shaft_d_mm": float(shaft_d_mm),
            "od_mm": float(od_mm),
            "length_mm": float(length_mm),
            "groove_span_mm": float(groove_span_mm),
        },
        max_dims_mm=(float(od_mm), float(od_mm), float(length_mm)),
        metadata={
            "housing_fit": "H7",
            "shaft_fit": "g6",
        },
    )


def _make_shaft(
    nominal_d_mm: float,
    single_d_flat_mm: float,
    double_d_flat_mm: float,
) -> CatalogItem:
    tag = str(int(nominal_d_mm))
    return CatalogItem(
        category="shaft",
        item_id=f"shaft_{tag}mm",
        standard="JIS B 0401 g6 Precision Shaft",
        display_name=f"Precision Shaft phi{tag} mm (g6)",
        bom_name=f"Precision Linear Shaft phi{tag} g6",
        dims_mm={
            "nominal_d_mm": float(nominal_d_mm),
            "default_single_d_flat_mm": float(single_d_flat_mm),
            "default_double_d_flat_mm": float(double_d_flat_mm),
        },
        max_dims_mm=(float(nominal_d_mm), float(nominal_d_mm), 100.0),
        metadata={
            "tolerance_class": "g6",
            "reference_length_mm": 100.0,
        },
    )


def _make_gt2_pulley(
    teeth: int,
    bore_d_mm: float,
    flange_od_mm: float,
    hub_od_mm: float,
    total_w_mm: float,
    set_screw: str,
    belt_w_mm: float = 6.0,
) -> CatalogItem:
    pitch_mm = 2.0
    pitch_d_mm = (pitch_mm * float(teeth)) / math.pi
    # 理由: Gates PowerGrip 2GT 規格のピッチライン差 2 * PLD (2 * 0.254 = 0.508 mm) から歯先外径を一意算出するため
    od_mm = pitch_d_mm - 0.508
    bore_tag = str(int(bore_d_mm))
    return CatalogItem(
        category="pulley_belt",
        item_id=f"gt2_{teeth}t_b{bore_tag}",
        standard="Gates 2GT (2 mm Pitch)",
        display_name=f"GT2 Timing Pulley {teeth}T Bore {bore_tag} mm",
        bom_name=f"GT2-{teeth}T-B{bore_tag}-W{int(belt_w_mm)}",
        dims_mm={
            "pitch_mm": pitch_mm,
            "teeth": int(teeth),
            "pitch_d_mm": pitch_d_mm,
            "od_mm": od_mm,
            "flange_od_mm": float(flange_od_mm),
            "hub_od_mm": float(hub_od_mm),
            "belt_w_mm": float(belt_w_mm),
            "total_w_mm": float(total_w_mm),
            "bore_d_mm": float(bore_d_mm),
        },
        max_dims_mm=(float(flange_od_mm), float(flange_od_mm), float(total_w_mm)),
        metadata={
            "set_screw": set_screw,
            "belt_profile": "2GT",
        },
    )


def _build_catalog() -> Mapping[Tuple[str, str], CatalogItem]:
    items: Sequence[CatalogItem] = (
        _make_metric_fastener(
            "m2",
            "M2",
            2.0,
            0.4,
            1.6,
            (2.2, 2.4, 2.6),
            (3.8, 2.0),
            (4.0, 1.6),
            (4.0, 1.2),
            (4.0, 1.4),
            4.5,
            (4.0, 4.6, 1.6),
            (5.0, 0.3),
            8.5,
            (3.2, 3.0, 1.3),
            (3, 4, 5, 6, 8, 10, 12, 14, 16, 20),
        ),
        _make_metric_fastener(
            "m2_5",
            "M2.5",
            2.5,
            0.45,
            2.05,
            (2.7, 2.9, 3.1),
            (4.5, 2.5),
            (5.0, 2.0),
            (5.0, 1.5),
            (5.0, 1.7),
            5.4,
            (5.0, 5.8, 2.0),
            (6.0, 0.5),
            10.0,
            (4.0, 4.0, 1.6),
            (4, 5, 6, 8, 10, 12, 14, 16, 20, 25),
        ),
        _make_metric_fastener(
            "m3",
            "M3",
            3.0,
            0.5,
            2.5,
            (3.2, 3.4, 3.6),
            (5.5, 3.0),
            (6.0, 2.4),
            (6.0, 1.7),
            (5.5, 2.0),
            6.5,
            (5.5, 6.4, 2.4),
            (7.0, 0.5),
            11.5,
            (4.0, 4.0, 1.6),
            (4, 5, 6, 8, 10, 12, 14, 16, 18, 20, 22, 25, 30, 35, 40),
        ),
        _make_metric_fastener(
            "m4",
            "M4",
            4.0,
            0.7,
            3.3,
            (4.3, 4.5, 4.8),
            (7.0, 4.0),
            (8.0, 3.1),
            (8.0, 2.3),
            (7.0, 2.8),
            8.5,
            (7.0, 8.1, 3.2),
            (9.0, 0.8),
            14.5,
            (5.6, 6.0, 2.1),
            (5, 6, 8, 10, 12, 14, 16, 18, 20, 25, 30, 35, 40, 45, 50),
        ),
        _make_metric_fastener(
            "m5",
            "M5",
            5.0,
            0.8,
            4.2,
            (5.3, 5.5, 5.8),
            (8.5, 5.0),
            (10.0, 3.8),
            (10.0, 2.8),
            (8.0, 3.5),
            10.5,
            (8.0, 9.2, 4.7),
            (10.0, 1.0),
            16.5,
            (6.4, 7.0, 2.5),
            (6, 8, 10, 12, 14, 16, 18, 20, 25, 30, 35, 40, 45, 50, 60),
        ),
        _make_metric_fastener(
            "m6",
            "M6",
            6.0,
            1.0,
            5.0,
            (6.4, 6.6, 7.0),
            (10.0, 6.0),
            (12.0, 4.6),
            (12.0, 3.3),
            (10.0, 4.0),
            12.5,
            (10.0, 11.5, 5.2),
            (12.0, 1.6),
            19.5,
            (8.0, 8.0, 3.0),
            (8, 10, 12, 14, 16, 18, 20, 25, 30, 35, 40, 45, 50, 60, 70),
        ),
        _make_dowel_pin(2.0, (6, 8, 10, 12, 16, 20)),
        _make_dowel_pin(3.0, (6, 8, 10, 12, 16, 20, 25)),
        _make_dowel_pin(4.0, (8, 10, 12, 16, 20, 25, 30)),
        _make_dowel_pin(5.0, (10, 12, 16, 20, 25, 30, 40)),
        _make_dowel_pin(6.0, (10, 12, 16, 20, 25, 30, 40, 50)),
        _make_retaining_ring("e_ring", 3.0, 2.3, 0.7, 0.6, 6.0, "E-2.3"),
        _make_retaining_ring("e_ring", 4.0, 3.0, 0.7, 0.6, 7.0, "E-3"),
        _make_retaining_ring("e_ring", 5.0, 4.0, 0.7, 0.6, 9.0, "E-4"),
        _make_retaining_ring("e_ring", 6.0, 5.0, 0.9, 0.8, 11.0, "E-5"),
        _make_retaining_ring("e_ring", 8.0, 7.0, 0.9, 0.8, 14.0, "E-7"),
        _make_retaining_ring("e_ring", 10.0, 9.0, 1.15, 1.0, 18.0, "E-9"),
        _make_retaining_ring("c_ring", 5.0, 4.7, 0.7, 0.6, 10.3),
        _make_retaining_ring("c_ring", 6.0, 5.7, 0.8, 0.7, 11.7),
        _make_retaining_ring("c_ring", 8.0, 7.6, 0.9, 0.8, 14.7),
        _make_retaining_ring("c_ring", 10.0, 9.6, 1.15, 1.0, 17.0),
        _make_bearing("623zz", "Deep Groove Ball Bearing 623ZZ", 3.0, 10.0, 4.0, 5.0, 8.0, 218.0),
        _make_bearing("624zz", "Deep Groove Ball Bearing 624ZZ", 4.0, 13.0, 5.0, 6.2, 10.8, 485.0),
        _make_bearing("625zz", "Deep Groove Ball Bearing 625ZZ", 5.0, 16.0, 5.0, 7.5, 13.5, 670.0),
        _make_bearing("608zz", "Deep Groove Ball Bearing 608ZZ", 8.0, 22.0, 7.0, 11.2, 18.8, 1370.0),
        _make_bearing("688zz", "Deep Groove Ball Bearing 688ZZ", 8.0, 16.0, 5.0, 10.0, 14.0, 590.0),
        _make_bearing("693zz", "Deep Groove Ball Bearing 693ZZ", 3.0, 8.0, 4.0, 4.5, 6.5, 180.0),
        _make_bearing("6000zz", "Deep Groove Ball Bearing 6000ZZ", 10.0, 26.0, 8.0, 13.5, 22.5, 1960.0),
        _make_bearing("6001zz", "Deep Groove Ball Bearing 6001ZZ", 12.0, 28.0, 8.0, 15.5, 24.5, 2370.0),
        _make_bearing(
            "f608zz",
            "Flanged Deep Groove Ball Bearing F608ZZ",
            8.0,
            22.0,
            7.0,
            11.2,
            18.8,
            1370.0,
            flange_od_mm=25.0,
            flange_w_mm=1.5,
        ),
        _make_linear_bushing("lm6uu", 6.0, 12.0, 19.0, 13.5),
        _make_linear_bushing("lm8uu", 8.0, 15.0, 24.0, 17.5),
        _make_linear_bushing("lm8luu", 8.0, 15.0, 45.0, 35.0),
        _make_linear_bushing("lm10uu", 10.0, 19.0, 29.0, 22.0),
        _make_linear_bushing("lm12uu", 12.0, 21.0, 30.0, 23.0),
        _make_shaft(3.0, 2.5, 2.0),
        _make_shaft(4.0, 3.5, 3.0),
        _make_shaft(5.0, 4.5, 3.0),
        _make_shaft(6.0, 5.5, 4.5),
        _make_shaft(8.0, 7.2, 6.0),
        _make_shaft(10.0, 9.0, 8.0),
        _make_shaft(12.0, 11.0, 10.0),
        CatalogItem(
            category="extrusion",
            item_id="1515_profile",
            standard="MISUMI HFS3-1515 Series",
            display_name="1515 Aluminum T-Slot Extrusion",
            bom_name="Aluminum Extrusion 1515",
            dims_mm={
                "width_mm": 15.0,
                "height_mm": 15.0,
                "slot_w_mm": 3.4,
                "slot_depth_mm": 4.2,
                "center_bore_d_mm": 3.3,
                "corner_r_mm": 1.0,
            },
            max_dims_mm=(15.0, 15.0, 100.0),
            metadata={
                "kind": "profile",
                "center_tap": "M4",
                "reference_length_mm": 100.0,
            },
        ),
        CatalogItem(
            category="extrusion",
            item_id="2020_profile",
            standard="MISUMI HFS5-2020 / V-Slot 2020",
            display_name="2020 Aluminum T-Slot Extrusion",
            bom_name="Aluminum Extrusion 2020",
            dims_mm={
                "width_mm": 20.0,
                "height_mm": 20.0,
                "slot_w_mm": 6.2,
                "slot_depth_mm": 6.0,
                "center_bore_d_mm": 4.2,
                "corner_r_mm": 1.5,
            },
            max_dims_mm=(20.0, 20.0, 100.0),
            metadata={
                "kind": "profile",
                "center_tap": "M5",
                "reference_length_mm": 100.0,
            },
        ),
        CatalogItem(
            category="extrusion",
            item_id="2040_profile",
            standard="MISUMI HFS5-2040 / V-Slot 2040",
            display_name="2040 Aluminum T-Slot Extrusion",
            bom_name="Aluminum Extrusion 2040",
            dims_mm={
                "width_mm": 20.0,
                "height_mm": 40.0,
                "slot_w_mm": 6.2,
                "slot_depth_mm": 6.0,
                "center_bore_d_mm": 4.2,
                "corner_r_mm": 1.5,
            },
            max_dims_mm=(20.0, 40.0, 100.0),
            metadata={
                "kind": "profile",
                "center_tap": "M5",
                "reference_length_mm": 100.0,
            },
        ),
        CatalogItem(
            category="extrusion",
            item_id="tnut_2020_m4",
            standard="2020 Series Drop-In T-Nut",
            display_name="2020 Series T-Nut M4",
            bom_name="2020 Drop-In T-Nut M4",
            dims_mm={
                "body_w_mm": 10.0,
                "body_h_mm": 4.5,
                "body_l_mm": 10.0,
            },
            max_dims_mm=(10.0, 10.0, 4.5),
            metadata={
                "kind": "t_nut",
                "profile_series": "2020",
                "thread": "M4",
            },
        ),
        CatalogItem(
            category="extrusion",
            item_id="tnut_2020_m5",
            standard="2020 Series Drop-In T-Nut",
            display_name="2020 Series T-Nut M5",
            bom_name="2020 Drop-In T-Nut M5",
            dims_mm={
                "body_w_mm": 10.0,
                "body_h_mm": 4.5,
                "body_l_mm": 10.0,
            },
            max_dims_mm=(10.0, 10.0, 4.5),
            metadata={
                "kind": "t_nut",
                "profile_series": "2020",
                "thread": "M5",
            },
        ),
        CatalogItem(
            category="extrusion",
            item_id="corner_bracket_2020",
            standard="2020 Series Cast Corner Bracket",
            display_name="2020 Series Corner Bracket",
            bom_name="2020 Cast Aluminum Corner Bracket",
            dims_mm={
                "width_mm": 20.0,
                "height_mm": 20.0,
                "depth_mm": 17.0,
                "slot_tab_w_mm": 5.8,
            },
            max_dims_mm=(20.0, 20.0, 17.0),
            metadata={
                "kind": "corner_bracket",
                "profile_series": "2020",
                "mount_thread": "M5",
            },
        ),
        _make_gt2_pulley(16, 5.0, 13.0, 13.0, 14.0, "M3"),
        _make_gt2_pulley(20, 5.0, 16.0, 16.0, 16.0, "M3"),
        _make_gt2_pulley(20, 8.0, 16.0, 16.0, 16.0, "M3"),
        _make_gt2_pulley(30, 5.0, 22.0, 16.0, 16.0, "M3"),
        _make_gt2_pulley(40, 5.0, 28.0, 18.0, 16.0, "M4"),
        _make_gt2_pulley(60, 8.0, 42.0, 22.0, 17.0, "M4"),
        CatalogItem(
            category="actuator",
            item_id="nema17_40mm",
            standard="NEMA ICS 16 Size 17 (40 mm Body)",
            display_name="NEMA 17 Stepper Motor (40 mm)",
            bom_name="NEMA 17 Bipolar Stepper 17HS4401 (40 mm)",
            dims_mm={
                "body_w_mm": 42.3,
                "body_h_mm": 42.3,
                "body_len_mm": 40.0,
                "pilot_boss_d_mm": 22.0,
                "pilot_boss_h_mm": 2.0,
                "shaft_d_mm": 5.0,
                "shaft_len_mm": 24.0,
                "shaft_flat_mm": 4.5,
                "shaft_offset_mm": (0.0, 0.0),
                "mount_pattern": {
                    "thread": "M3",
                    "pitch_mm": 31.0,
                    "holes_mm": (
                        (-15.5, -15.5),
                        (15.5, -15.5),
                        (15.5, 15.5),
                        (-15.5, 15.5),
                    ),
                },
            },
            max_dims_mm=(42.3, 42.3, 64.0),
            metadata={
                "kind": "stepper",
                "shaft_drive": "single_d",
                "rated_torque_n_mm": 400.0,
                "homing_required": True,
                "max_travel_deg": None,
            },
        ),
        CatalogItem(
            category="actuator",
            item_id="28byj48",
            standard="28BYJ-48 5V Geared Stepper",
            display_name="28BYJ-48 5V Geared Stepper Motor",
            bom_name="28BYJ-48 5V Stepper Motor",
            dims_mm={
                "body_d_mm": 28.0,
                "body_len_mm": 19.0,
                "flange_span_mm": 42.0,
                "shaft_d_mm": 5.0,
                "shaft_len_mm": 10.0,
                "shaft_flat_mm": 3.0,
                "shaft_offset_mm": (0.0, 8.0),
                "mount_pattern": {
                    "thread": "M4",
                    "pitch_mm": 35.0,
                    "holes_mm": (
                        (-17.5, 0.0),
                        (17.5, 0.0),
                    ),
                },
            },
            max_dims_mm=(42.0, 28.0, 29.0),
            metadata={
                "kind": "stepper",
                "shaft_drive": "double_d",
                "rated_torque_n_mm": 34.3,
                "homing_required": True,
                "max_travel_deg": None,
            },
        ),
        CatalogItem(
            category="actuator",
            item_id="sg90",
            standard="TowerPro SG90 Micro Servo",
            display_name="SG90 9g Micro Servo",
            bom_name="SG90 Micro Servo (180 deg)",
            dims_mm={
                "body_l_mm": 22.5,
                "body_w_mm": 12.2,
                "body_h_mm": 22.7,
                "flange_l_mm": 32.2,
                "shaft_d_mm": 4.8,
                "shaft_len_mm": 4.0,
                "shaft_flat_mm": None,
                "shaft_offset_mm": (5.9, 0.0),
                "mount_pattern": {
                    "thread": "M2",
                    "pitch_mm": 27.5,
                    "holes_mm": (
                        (-13.75, 0.0),
                        (13.75, 0.0),
                    ),
                },
            },
            max_dims_mm=(32.2, 12.2, 29.0),
            metadata={
                "kind": "servo",
                "shaft_drive": "spline",
                "rated_torque_n_mm": 176.5,
                "homing_required": False,
                "max_travel_deg": 180.0,
            },
        ),
        CatalogItem(
            category="actuator",
            item_id="mg90s",
            standard="TowerPro MG90S Metal-Gear Micro Servo",
            display_name="MG90S Metal-Gear Micro Servo",
            bom_name="MG90S Metal-Gear Micro Servo (180 deg)",
            dims_mm={
                "body_l_mm": 22.8,
                "body_w_mm": 12.2,
                "body_h_mm": 22.8,
                "flange_l_mm": 32.2,
                "shaft_d_mm": 4.8,
                "shaft_len_mm": 4.0,
                "shaft_flat_mm": None,
                "shaft_offset_mm": (5.9, 0.0),
                "mount_pattern": {
                    "thread": "M2",
                    "pitch_mm": 27.5,
                    "holes_mm": (
                        (-13.75, 0.0),
                        (13.75, 0.0),
                    ),
                },
            },
            max_dims_mm=(32.2, 12.2, 29.0),
            metadata={
                "kind": "servo",
                "shaft_drive": "spline",
                "rated_torque_n_mm": 215.7,
                "homing_required": False,
                "max_travel_deg": 180.0,
            },
        ),
        CatalogItem(
            category="io_connector",
            item_id="usb_c",
            standard="USB Type-C Spec R2.1",
            display_name="USB Type-C Receptacle Cutout & Plug",
            bom_name="USB Type-C Receptacle",
            dims_mm={
                "cutout_w_mm": 9.2,
                "cutout_h_mm": 3.4,
                "cutout_r_mm": 1.2,
                "plug_tongue_w_mm": 8.4,
                "plug_tongue_h_mm": 2.6,
                "plug_overmold_w_mm": 12.4,
                "plug_overmold_h_mm": 6.6,
                "tongue_depth_mm": 6.5,
                "max_wall_recess_mm": 1.5,
            },
            max_dims_mm=(12.4, 6.6, 6.5),
            metadata={
                "cutout_shape": "obround",
                "max_wall_recess_mm": 1.5,
            },
        ),
        CatalogItem(
            category="io_connector",
            item_id="micro_usb",
            standard="USB Micro-B Spec",
            display_name="Micro-USB Receptacle Cutout & Plug",
            bom_name="Micro-USB Type-B Receptacle",
            dims_mm={
                "cutout_w_mm": 8.0,
                "cutout_h_mm": 3.2,
                "cutout_r_mm": 0.5,
                "plug_tongue_w_mm": 7.0,
                "plug_tongue_h_mm": 2.2,
                "plug_overmold_w_mm": 11.0,
                "plug_overmold_h_mm": 6.5,
                "tongue_depth_mm": 5.5,
                "max_wall_recess_mm": 1.5,
            },
            max_dims_mm=(11.0, 6.5, 5.5),
            metadata={
                "cutout_shape": "rect",
                "max_wall_recess_mm": 1.5,
            },
        ),
        CatalogItem(
            category="io_connector",
            item_id="dc_barrel_5521",
            standard="EIAJ / 5.5x2.1 mm DC Barrel Jack",
            display_name="DC Barrel Jack 5.5x2.1 mm",
            bom_name="DC Barrel Jack 5.5x2.1 mm",
            dims_mm={
                "cutout_w_mm": 8.2,
                "cutout_h_mm": 8.2,
                "cutout_r_mm": 4.1,
                "plug_tongue_w_mm": 5.5,
                "plug_tongue_h_mm": 5.5,
                "plug_overmold_w_mm": 11.0,
                "plug_overmold_h_mm": 11.0,
                "tongue_depth_mm": 9.5,
                "max_wall_recess_mm": 2.0,
            },
            max_dims_mm=(11.0, 11.0, 9.5),
            metadata={
                "cutout_shape": "circle",
                "max_wall_recess_mm": 2.0,
            },
        ),
        CatalogItem(
            category="io_connector",
            item_id="tact_switch_6x6",
            standard="6x6 mm Tactile Switch",
            display_name="6x6 mm Tactile Switch Actuator Cutout",
            bom_name="Tactile Switch 6x6 mm",
            dims_mm={
                "cutout_w_mm": 4.0,
                "cutout_h_mm": 4.0,
                "cutout_r_mm": 2.0,
                "plug_tongue_w_mm": 3.5,
                "plug_tongue_h_mm": 3.5,
                "plug_overmold_w_mm": 6.2,
                "plug_overmold_h_mm": 6.2,
                "tongue_depth_mm": 2.5,
                "max_wall_recess_mm": 1.5,
            },
            max_dims_mm=(6.2, 6.2, 5.0),
            metadata={
                "cutout_shape": "circle",
                "max_wall_recess_mm": 1.5,
            },
        ),
        CatalogItem(
            category="io_connector",
            item_id="sd_slot",
            standard="microSD Card Slot",
            display_name="microSD Card Slot Cutout",
            bom_name="microSD Card Slot",
            dims_mm={
                "cutout_w_mm": 13.0,
                "cutout_h_mm": 2.2,
                "cutout_r_mm": 0.3,
                "plug_tongue_w_mm": 11.0,
                "plug_tongue_h_mm": 1.0,
                "plug_overmold_w_mm": 15.0,
                "plug_overmold_h_mm": 4.0,
                "tongue_depth_mm": 5.0,
                "max_wall_recess_mm": 1.0,
            },
            max_dims_mm=(15.0, 4.0, 5.0),
            metadata={
                "cutout_shape": "rect",
                "max_wall_recess_mm": 1.0,
            },
        ),
    )

    index: Dict[Tuple[str, str], CatalogItem] = {}
    for item in items:
        key = (item.category, item.item_id)
        if item.category not in CATALOG_CATEGORIES:
            raise CatalogError(f"invalid category in catalog definition: {item.category!r}")
        if key in index:
            raise CatalogError(f"duplicate catalog item key: {key!r}")
        index[key] = item
    return MappingProxyType(index)


_CATALOG: Mapping[Tuple[str, str], CatalogItem] = _build_catalog()
_SORTED_ITEMS: Tuple[CatalogItem, ...] = tuple(
    _CATALOG[key] for key in sorted(_CATALOG.keys())
)
_METRIC_FASTENER_IDS: Tuple[str, ...] = ("m2", "m2_5", "m3", "m4", "m5", "m6")


def _normalize_token(value: object, label: str) -> str:
    if type(value) is not str:
        raise CatalogNotFoundError(f"{label} must be a non-empty string, got {type(value).__name__}")
    token = value.strip().lower()
    if not token:
        raise CatalogNotFoundError(f"{label} must be a non-empty string")
    return token


def get_catalog_item(category: str, item_id: str) -> CatalogItem:
    cat = _normalize_token(category, "category")
    if cat not in CATALOG_CATEGORIES:
        raise CatalogNotFoundError(f"unknown catalog category: {category!r}")
    iid = _normalize_token(item_id, "item_id")
    item = _CATALOG.get((cat, iid))
    if item is None:
        raise CatalogNotFoundError(f"unknown catalog item: {category!r}/{item_id!r}")
    return item


def list_catalog_items(
    category: Optional[str] = None,
    query: Optional[str] = None,
) -> Tuple[CatalogItem, ...]:
    cat_filter: Optional[str] = None
    if category is not None:
        cat_filter = _normalize_token(category, "category")
        if cat_filter not in CATALOG_CATEGORIES:
            raise CatalogNotFoundError(f"unknown catalog category: {category!r}")

    q_filter: Optional[str] = None
    if query is not None:
        if type(query) is not str:
            raise CatalogError(f"query must be a string or None, got {type(query).__name__}")
        stripped = query.strip().lower()
        if stripped:
            q_filter = stripped

    matched = []
    for item in _SORTED_ITEMS:
        if cat_filter is not None and item.category != cat_filter:
            continue
        if q_filter is not None:
            haystack = (
                item.category,
                item.item_id,
                item.standard,
                item.display_name,
                item.bom_name,
            )
            if not any(q_filter in field.lower() for field in haystack):
                continue
        matched.append(item)
    return tuple(matched)


def get_fastener_spec(size: str) -> Mapping[str, object]:
    token = _normalize_token(size, "size").replace(".", "_")
    if token not in _METRIC_FASTENER_IDS:
        raise CatalogNotFoundError(f"unknown metric fastener size: {size!r}")
    return _CATALOG[("fastener", token)].dims_mm


def get_standard_gt2_belt_teeth() -> Tuple[int, ...]:
    return _STANDARD_GT2_BELT_TEETH
