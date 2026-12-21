from __future__ import annotations

import ast
import math
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Set

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PYTHON = REPO_ROOT / "plugins" / "monozukuri-next" / "python"
CATALOG_PATH = PLUGIN_PYTHON / "mnx_core" / "catalog.py"

if str(PLUGIN_PYTHON) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON))

from mnx_core import catalog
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


class TestStandardCatalog(unittest.TestCase):
    def test_tc01_coverage_immutability_and_deterministic_search(self) -> None:
        expected_categories = (
            "fastener",
            "bearing",
            "linear_bushing",
            "shaft",
            "extrusion",
            "pulley_belt",
            "actuator",
            "io_connector",
        )
        self.assertEqual(CATALOG_CATEGORIES, expected_categories)

        all_items = list_catalog_items()
        self.assertGreater(len(all_items), 40)
        keys = [(item.category, item.item_id) for item in all_items]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), len(set(keys)))

        for cat in CATALOG_CATEGORIES:
            cat_items = list_catalog_items(category=cat)
            self.assertGreater(len(cat_items), 0, f"category {cat!r} must not be empty")
            self.assertEqual(
                [(i.category, i.item_id) for i in cat_items],
                sorted((i.category, i.item_id) for i in cat_items),
            )
            for item in cat_items:
                self.assertIsInstance(item, CatalogItem)
                self.assertEqual(item.category, cat)
                self.assertEqual(len(item.max_dims_mm), 3)
                self.assertTrue(all(v > 0 for v in item.max_dims_mm))

        m3_upper = get_catalog_item("FASTENER", " M3 ")
        m3_lower = get_catalog_item("fastener", "m3")
        self.assertEqual(m3_upper, m3_lower)

        with self.assertRaises(TypeError):
            m3_lower.dims_mm["tap_drill_mm"] = 9.9
        with self.assertRaises(TypeError):
            m3_lower.dims_mm["clearance_mm"][2] = 9.9
        with self.assertRaises(TypeError):
            m3_lower.metadata["kind"] = "mutated"
        with self.assertRaises(AttributeError):
            m3_lower.item_id = "mutated"

        nema = get_catalog_item("actuator", "nema17_40mm")
        self.assertIsInstance(nema.dims_mm["mount_pattern"]["holes_mm"], tuple)
        with self.assertRaises(TypeError):
            nema.dims_mm["mount_pattern"]["thread"] = "M4"

        query_hits = list_catalog_items(query="608ZZ")
        self.assertEqual(
            [item.item_id for item in query_hits],
            ["608zz", "f608zz"],
        )
        self.assertEqual(list_catalog_items(category="bearing", query="608"), query_hits)
        self.assertEqual(list_catalog_items(query=""), all_items)
        self.assertEqual(list_catalog_items(query="   "), all_items)

    def test_tc02_jis_fastener_specs_match_dfm_rules_and_invariants(self) -> None:
        expected = {
            "M2": (2.0, 0.4, 1.6, {1: 2.2, 2: 2.4, 3: 2.6}, (3.8, 2.0), 4.5, (4.0, 4.6, 1.6), 8.5, (3.2, 3.0, 1.3)),
            "M2.5": (2.5, 0.45, 2.05, {1: 2.7, 2: 2.9, 3: 3.1}, (4.5, 2.5), 5.4, (5.0, 5.8, 2.0), 10.0, (4.0, 4.0, 1.6)),
            "M3": (3.0, 0.5, 2.5, {1: 3.2, 2: 3.4, 3: 3.6}, (5.5, 3.0), 6.5, (5.5, 6.4, 2.4), 11.5, (4.0, 4.0, 1.6)),
            "M4": (4.0, 0.7, 3.3, {1: 4.3, 2: 4.5, 3: 4.8}, (7.0, 4.0), 8.5, (7.0, 8.1, 3.2), 14.5, (5.6, 6.0, 2.1)),
            "M5": (5.0, 0.8, 4.2, {1: 5.3, 2: 5.5, 3: 5.8}, (8.5, 5.0), 10.5, (8.0, 9.2, 4.7), 16.5, (6.4, 7.0, 2.5)),
            "M6": (6.0, 1.0, 5.0, {1: 6.4, 2: 6.6, 3: 7.0}, (10.0, 6.0), 12.5, (10.0, 11.5, 5.2), 19.5, (8.0, 8.0, 3.0)),
        }
        expected_extra = {
            "M2": ((4.0, 1.2), (5.0, 0.3), (4.0, 1.6), (4.0, 1.4)),
            "M2.5": ((5.0, 1.5), (6.0, 0.5), (5.0, 2.0), (5.0, 1.7)),
            "M3": ((6.0, 1.7), (7.0, 0.5), (6.0, 2.4), (5.5, 2.0)),
            "M4": ((8.0, 2.3), (9.0, 0.8), (8.0, 3.1), (7.0, 2.8)),
            "M5": ((10.0, 2.8), (10.0, 1.0), (10.0, 3.8), (8.0, 3.5)),
            "M6": ((12.0, 3.3), (12.0, 1.6), (12.0, 4.6), (10.0, 4.0)),
        }
        prev_d = 0.0
        for size, (nom_d, pitch, tap_d, clr, sock, cb_d, nut, tool_od, ins) in expected.items():
            spec = get_fastener_spec(size)
            csk_exp, washer_exp, pan_exp, hex_exp = expected_extra[size]
            self.assertEqual(get_fastener_spec(size.lower()), spec)
            self.assertEqual(spec["nominal_d_mm"], nom_d)
            self.assertEqual(spec["pitch_mm"], pitch)
            self.assertEqual(spec["tap_drill_mm"], tap_d)
            self.assertEqual(dict(spec["clearance_mm"]), clr)
            self.assertEqual((spec["socket_head"]["dk"], spec["socket_head"]["k"]), sock)
            self.assertEqual((spec["csk_head"]["dk"], spec["csk_head"]["k"]), csk_exp)
            self.assertEqual((spec["washer"]["od"], spec["washer"]["t"]), washer_exp)
            self.assertEqual((spec["pan_head"]["dk"], spec["pan_head"]["k"]), pan_exp)
            self.assertEqual((spec["hex_head"]["s"], spec["hex_head"]["k"]), hex_exp)
            self.assertEqual(spec["counterbore_d_mm"], cb_d)
            self.assertEqual((spec["nut"]["s"], spec["nut"]["e"], spec["nut"]["m"]), nut)
            self.assertEqual(spec["tool_keepout_od_mm"], tool_od)
            self.assertEqual(
                (spec["insert"]["pilot_d"], spec["insert"]["len"], spec["insert"]["min_wall"]),
                ins,
            )
            item = get_catalog_item("fastener", size.lower().replace(".", "_"))
            self.assertGreaterEqual(item.max_dims_mm[0], nut[1])
            self.assertGreaterEqual(item.max_dims_mm[1], nut[1])
            self.assertGreater(nom_d, prev_d)
            prev_d = nom_d
            self.assertTrue(
                spec["tap_drill_mm"]
                < spec["nominal_d_mm"]
                < spec["clearance_mm"][1]
                < spec["clearance_mm"][2]
                < spec["clearance_mm"][3]
                < spec["counterbore_d_mm"]
                < spec["tool_keepout_od_mm"]
            )
            lengths = spec["standard_lengths_mm"]
            self.assertIsInstance(lengths, tuple)
            self.assertEqual(list(lengths), sorted(lengths))
            self.assertGreater(len(lengths), 5)

        self.assertEqual(get_fastener_spec("m2_5"), get_fastener_spec("M2.5"))
        for pin_id in ("dowel_pin_2", "dowel_pin_3", "dowel_pin_4", "dowel_pin_5", "dowel_pin_6"):
            pin = get_catalog_item("fastener", pin_id)
            self.assertGreater(pin.dims_mm["nominal_d_mm"], 0.0)
        expected_e_rings = {
            "e_ring_3": ("E-2.3", 2.3),
            "e_ring_4": ("E-3", 3.0),
            "e_ring_5": ("E-4", 4.0),
            "e_ring_6": ("E-5", 5.0),
            "e_ring_8": ("E-7", 7.0),
            "e_ring_10": ("E-9", 9.0),
        }
        for ring_id, (bom_code, groove_d) in expected_e_rings.items():
            ring = get_catalog_item("fastener", ring_id)
            self.assertEqual(ring.bom_name, f"JIS B 2808 {bom_code}")
            self.assertEqual(ring.dims_mm["groove_d_mm"], groove_d)
            self.assertTrue(
                ring.dims_mm["groove_d_mm"] < ring.dims_mm["shaft_d_mm"] < ring.dims_mm["od_mm"]
            )
            self.assertLess(ring.dims_mm["thickness_mm"], ring.dims_mm["groove_w_mm"])
        for ring_id in ("c_ring_5", "c_ring_6", "c_ring_8", "c_ring_10"):
            ring = get_catalog_item("fastener", ring_id)
            self.assertTrue(
                ring.dims_mm["groove_d_mm"] < ring.dims_mm["shaft_d_mm"] < ring.dims_mm["od_mm"]
            )
            self.assertLess(ring.dims_mm["thickness_mm"], ring.dims_mm["groove_w_mm"])

    def test_tc03_bearing_linear_bushing_and_shaft_invariants(self) -> None:
        bearings = list_catalog_items(category="bearing")
        bearing_ids = {item.item_id for item in bearings}
        for required in ("623zz", "624zz", "625zz", "608zz", "688zz", "693zz", "6000zz", "6001zz", "f608zz"):
            self.assertIn(required, bearing_ids)

        for item in bearings:
            d = item.dims_mm
            self.assertTrue(
                d["id_mm"] < d["inner_shoulder_od_mm"] < d["outer_shoulder_id_mm"] < d["od_mm"],
                f"bearing shoulder invariant failed for {item.item_id}",
            )
            self.assertGreater(d["width_mm"], 0.0)
            self.assertGreater(d["c0r_n"], 0.0)
            self.assertEqual(item.metadata["housing_fit"], "H7")
            self.assertEqual(item.metadata["shaft_fit"], "g6")

        f608 = get_catalog_item("bearing", "f608zz")
        self.assertGreater(f608.dims_mm["flange_od_mm"], f608.dims_mm["od_mm"])
        self.assertGreater(f608.dims_mm["flange_w_mm"], 0.0)

        bushings = list_catalog_items(category="linear_bushing")
        for required in ("lm6uu", "lm8uu", "lm8luu", "lm10uu", "lm12uu"):
            b = get_catalog_item("linear_bushing", required)
            self.assertLess(b.dims_mm["shaft_d_mm"], b.dims_mm["od_mm"])
            self.assertLess(b.dims_mm["groove_span_mm"], b.dims_mm["length_mm"])
            self.assertEqual(b.metadata["housing_fit"], "H7")
        self.assertGreaterEqual(len(bushings), 5)

        for required in ("shaft_3mm", "shaft_4mm", "shaft_5mm", "shaft_6mm", "shaft_8mm", "shaft_10mm", "shaft_12mm"):
            s = get_catalog_item("shaft", required)
            nom = s.dims_mm["nominal_d_mm"]
            self.assertEqual(s.metadata["tolerance_class"], "g6")
            self.assertTrue(0.5 * nom < s.dims_mm["default_single_d_flat_mm"] < nom)
            self.assertTrue(0.0 < s.dims_mm["default_double_d_flat_mm"] < nom)

    def test_tc04_extrusion_gt2_actuator_and_io_connector_specs(self) -> None:
        p1515 = get_catalog_item("extrusion", "1515_profile")
        self.assertEqual(p1515.dims_mm["width_mm"], 15.0)
        self.assertEqual(p1515.metadata["center_tap"], "M4")

        p2020 = get_catalog_item("extrusion", "2020_profile")
        self.assertEqual(p2020.dims_mm["width_mm"], 20.0)
        self.assertEqual(p2020.dims_mm["height_mm"], 20.0)
        self.assertEqual(p2020.metadata["center_tap"], "M5")

        p2040 = get_catalog_item("extrusion", "2040_profile")
        self.assertEqual(p2040.dims_mm["width_mm"], 20.0)
        self.assertEqual(p2040.dims_mm["height_mm"], 40.0)
        for prof in (p1515, p2020, p2040):
            tap_spec = get_fastener_spec(prof.metadata["center_tap"])
            self.assertEqual(prof.dims_mm["center_bore_d_mm"], tap_spec["tap_drill_mm"])
        self.assertEqual(get_catalog_item("extrusion", "tnut_2020_m4").metadata["thread"], "M4")
        self.assertEqual(get_catalog_item("extrusion", "tnut_2020_m5").metadata["thread"], "M5")
        self.assertEqual(get_catalog_item("extrusion", "corner_bracket_2020").metadata["mount_thread"], "M5")

        pulleys = list_catalog_items(category="pulley_belt")
        pulley_ids = {p.item_id for p in pulleys}
        for req_pulley in ("gt2_16t_b5", "gt2_20t_b5", "gt2_20t_b8", "gt2_30t_b5", "gt2_40t_b5", "gt2_60t_b8"):
            self.assertIn(req_pulley, pulley_ids)
        for p in pulleys:
            d = p.dims_mm
            expected_pd = (2.0 * d["teeth"]) / math.pi
            self.assertAlmostEqual(d["pitch_d_mm"], expected_pd, places=9)
            self.assertAlmostEqual(d["od_mm"], expected_pd - 0.508, places=9)
            self.assertTrue(d["bore_d_mm"] < d["od_mm"] < d["flange_od_mm"])

        gt2_20 = get_catalog_item("pulley_belt", "gt2_20t_b5")
        self.assertEqual(gt2_20.dims_mm["teeth"], 20)
        self.assertEqual(gt2_20.dims_mm["bore_d_mm"], 5.0)
        self.assertEqual(gt2_20.metadata["set_screw"], "M3")

        belt_teeth = get_standard_gt2_belt_teeth()
        self.assertEqual(len(belt_teeth), 45)
        self.assertEqual(list(belt_teeth), sorted(set(belt_teeth)))
        self.assertTrue(all(isinstance(t, int) and t > 0 for t in belt_teeth))

        nema = get_catalog_item("actuator", "nema17_40mm")
        self.assertEqual(nema.metadata["kind"], "stepper")
        self.assertEqual(nema.metadata["shaft_drive"], "single_d")
        self.assertTrue(nema.metadata["homing_required"])
        self.assertEqual(len(nema.dims_mm["mount_pattern"]["holes_mm"]), 4)
        self.assertEqual(nema.max_dims_mm[2], 64.0)

        byj = get_catalog_item("actuator", "28byj48")
        self.assertEqual(byj.metadata["shaft_drive"], "double_d")
        self.assertEqual(byj.dims_mm["shaft_d_mm"], 5.0)
        self.assertEqual(byj.dims_mm["shaft_flat_mm"], 3.0)
        self.assertEqual(byj.max_dims_mm[2], 29.0)

        sg90 = get_catalog_item("actuator", "sg90")
        self.assertEqual(sg90.metadata["kind"], "servo")
        self.assertEqual(sg90.metadata["max_travel_deg"], 180.0)
        self.assertFalse(sg90.metadata["homing_required"])
        self.assertEqual(get_catalog_item("actuator", "mg90s").metadata["max_travel_deg"], 180.0)
        for act in list_catalog_items(category="actuator"):
            body_z = act.dims_mm.get("body_len_mm", act.dims_mm.get("body_h_mm"))
            self.assertGreaterEqual(act.max_dims_mm[2], body_z + act.dims_mm["shaft_len_mm"])

        usbc = get_catalog_item("io_connector", "usb_c")
        self.assertEqual(usbc.metadata["cutout_shape"], "obround")
        self.assertEqual(usbc.dims_mm["plug_overmold_w_mm"], 12.4)
        self.assertEqual(usbc.dims_mm["plug_overmold_h_mm"], 6.6)
        self.assertEqual(usbc.dims_mm["max_wall_recess_mm"], 1.5)
        for io_id in ("usb_c", "micro_usb", "dc_barrel_5521", "tact_switch_6x6", "sd_slot"):
            io_item = get_catalog_item("io_connector", io_id)
            d = io_item.dims_mm
            self.assertIn(io_item.metadata["cutout_shape"], ("obround", "rect", "circle"))
            self.assertTrue(0.0 < d["cutout_r_mm"] <= min(d["cutout_w_mm"], d["cutout_h_mm"]) / 2.0)
            self.assertTrue(d["plug_tongue_w_mm"] < d["cutout_w_mm"] < d["plug_overmold_w_mm"])
            self.assertTrue(d["plug_tongue_h_mm"] < d["cutout_h_mm"] < d["plug_overmold_h_mm"])
            self.assertTrue(0.0 < d["max_wall_recess_mm"] < d["tongue_depth_mm"])

    def test_tc05_invalid_inputs_and_unknown_ids_rejected(self) -> None:
        with self.assertRaises(CatalogNotFoundError):
            get_catalog_item("unknown", "m3")
        with self.assertRaises(CatalogNotFoundError):
            get_catalog_item("fastener", "m99")
        with self.assertRaises(CatalogNotFoundError):
            get_catalog_item("fastener", "")
        with self.assertRaises(CatalogNotFoundError):
            get_catalog_item("fastener", "   ")
        with self.assertRaises(CatalogNotFoundError):
            get_catalog_item("   ", "m3")
        with self.assertRaises(CatalogNotFoundError):
            list_catalog_items(category="unknown")
        with self.assertRaises(CatalogNotFoundError):
            get_fastener_spec("M99")
        with self.assertRaises(CatalogNotFoundError):
            get_fastener_spec("dowel_pin_3")
        with self.assertRaises(CatalogNotFoundError):
            get_fastener_spec("   ")
        with self.assertRaises(CatalogError):
            list_catalog_items(query=123)
        for bad in (None, 123, True):
            with self.assertRaises(CatalogNotFoundError):
                get_catalog_item(bad, "m3")
            with self.assertRaises(CatalogNotFoundError):
                get_catalog_item("fastener", bad)
            with self.assertRaises(CatalogNotFoundError):
                get_fastener_spec(bad)
            if bad is not None:
                with self.assertRaises(CatalogNotFoundError):
                    list_catalog_items(category=bad)

        for bad_kwargs in (
            dict(category="invalid", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(1.0, 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="  ", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(1.0, 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm="bad", max_dims_mm=(1.0, 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(1.0, 1.0, 1.0, 2.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(True, 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(-1.0, 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(float("nan"), 1.0, 1.0), metadata={}),
            dict(category="fastener", item_id="x", standard="s", display_name="d", bom_name="b", dims_mm={}, max_dims_mm=(float("inf"), 1.0, 1.0), metadata={}),
        ):
            with self.assertRaises(CatalogError):
                CatalogItem(**bad_kwargs)

        frozen_item = CatalogItem(
            category="fastener",
            item_id="custom_test",
            standard="STD",
            display_name="Test",
            bom_name="BOM",
            dims_mm={"tags": {"a", "b"}},
            max_dims_mm=(1.0, 2.0, 3.0),
            metadata={"flags": {"x"}},
        )
        self.assertIsInstance(frozen_item.dims_mm["tags"], frozenset)
        self.assertIsInstance(frozen_item.metadata["flags"], frozenset)

    def test_tc06_stdlib_only_no_forbidden_imports_and_isolated_import(self) -> None:
        source = CATALOG_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(CATALOG_PATH))
        imported_roots: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    self.fail("mnx_core/catalog.py should not need relative imports")
                if node.module:
                    imported_roots.add(node.module.split(".")[0])

        allowed_stdlib = {"__future__", "dataclasses", "math", "types", "typing"}
        self.assertTrue(
            imported_roots.issubset(allowed_stdlib),
            f"unexpected imports in catalog.py: {sorted(imported_roots - allowed_stdlib)}",
        )
        for forbidden in ("mnx_pro", "mnx_cad", "build123d", "OCP", "ezdxf", "shapely", "trimesh"):
            self.assertNotIn(forbidden, imported_roots)

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(PLUGIN_PYTHON)!r}); "
                    "import mnx_core.catalog as c; "
                    "assert c.get_fastener_spec('M3')['tap_drill_mm'] == 2.5; "
                    "assert len(c.CATALOG_CATEGORIES) == 8"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"isolated import failed: {proc.stderr}")
        self.assertEqual(set(catalog.__all__), {
            "CATALOG_CATEGORIES",
            "CatalogError",
            "CatalogItem",
            "CatalogNotFoundError",
            "get_catalog_item",
            "get_fastener_spec",
            "get_standard_gt2_belt_teeth",
            "list_catalog_items",
        })


if __name__ == "__main__":
    unittest.main()
