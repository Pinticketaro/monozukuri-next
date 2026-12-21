#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import re
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Tuple, cast

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"

# 理由: 単体テストから mnx_core と mnx_pro を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
# 理由: venv へ委譲したとき（-I で起動）も cad_delegation.py を読み込めるようにするため
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

from mnx_core import audit_manifest as am
from mnx_core import cad
from mnx_core.catalog import get_catalog_item
from mnx_pro import checks_function_fastener_rot as k_rot
from mnx_pro import checks_keepout_pcb as k_ko

from cad_delegation import CadDelegation, main

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    import trimesh
    from build123d import Align, Axis, Box, Circle, Cylinder, Location, Plane, Pos, Rectangle, Rot
    from mnx_core import geometry_io as gio


def _fake_solid(*, is_valid: bool = True, solid_count: int = 1, volume: float = 100.0) -> Any:
    return types.SimpleNamespace(
        is_valid=is_valid,
        solids=lambda: tuple(object() for _ in range(solid_count)),
        volume=volume,
    )


def _intersect_volume(a: Any, b: Any) -> float:
    inter = a & b
    if inter is None:
        return 0.0
    solids = inter.solids() if hasattr(inter, "solids") else ()
    if not solids:
        return 0.0
    return float(inter.volume)


class TestCadCoreTypesHost(unittest.TestCase):
    def test_tc07_core_data_types_and_boundary_validation(self) -> None:
        callout = cad.HoleCallout(
            hole_id="H01",
            part_key="bracket_base",
            kind="tapped",
            spec="M3x0.5",
            pilot_diameter_mm=2.5,
            depth_mm=8.0,
            through=False,
            origin_mm=(10.0, 20.0, 0.0),
            axis="+z",
            tolerance_class=None,
            note="blind tap",
        )
        as_json = json.dumps(callout.to_dict())
        parsed = json.loads(as_json)
        self.assertEqual(parsed["hole_id"], "H01")
        self.assertEqual(parsed["axis"], [0.0, 0.0, 1.0])

        part = cad.PartEntry(
            key="bracket_base",
            solid=_fake_solid(),
            role="manufactured",
            process="cnc_mill",
            material_category="aluminum",
            print_up=(0.0, 0.0, 1.0),
            color="#336699",
            hole_callouts=(callout,),
        )
        self.assertEqual(part.key, cad._sanitize_part_key(part.key))
        self.assertEqual(len(part.hole_callouts), 1)

        cots = cad.PartEntry(
            key="motor_28byj48",
            solid=_fake_solid(),
            role="cots",
            process=None,
            material_category="other",
        )
        self.assertIsNone(cots.process)

        skel = cad.build_skeleton(shaft_x=12.5, origin=(0.0, 0.0, 0.0))
        self.assertEqual(skel.shaft_x, 12.5)
        self.assertIn("shaft_x", skel)
        with self.assertRaises((TypeError, AttributeError)):
            setattr(skel, "shaft_x", 99.0)
        with self.assertRaises((TypeError, AttributeError)):
            delattr(skel, "shaft_x")

        for bad_key in ("con", "COM1", "solid", "COMPOUND", "a" * 121, "bad..key", "bad_end_", "bad-end-"):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(cad.CadValidationError):
                    cad.PartEntry(key=bad_key, solid=_fake_solid(), role="manufactured", process="fdm")

        with self.assertRaises(cad.CadValidationError):
            cad.PartEntry(key="ok_part", solid=_fake_solid(), role="manufactured", process="unknown_proc")
        with self.assertRaises(cad.CadValidationError):
            cad.PartEntry(key="ok_cots", solid=_fake_solid(), role="cots", process="fdm")
        with self.assertRaises(cad.CadGeometryError):
            cad.PartEntry(key="split_part", solid=_fake_solid(solid_count=2), role="manufactured", process="fdm")
        with self.assertRaises(cad.CadGeometryError):
            cad.PartEntry(key="split_cots", solid=_fake_solid(solid_count=2), role="cots", process=None)
        with self.assertRaises(cad.CadGeometryError):
            cad.PartEntry(key="invalid_part", solid=_fake_solid(is_valid=False), role="manufactured", process="fdm")
        with self.assertRaises(cad.CadValidationError):
            cad.HoleCallout(
                hole_id="H02",
                part_key="ok_part",
                kind="tapped",
                spec="M3x0.5",
                pilot_diameter_mm=cast(Any, True),
                depth_mm=6.0,
                through=False,
                origin_mm=(0.0, 0.0, 0.0),
                axis="+z",
            )

        asm_res = cad.normalize_project_output(
            {
                "skeleton": skel,
                "parts": [part, cots],
                "fasteners": [{"id": "F01", "nominal_d_mm": 3.0}],
                "external_interfaces": [{"id": "io_1", "part": "bracket_base", "kind": "usb_c", "direction": [0, 0, 1]}],
            }
        )
        self.assertIsInstance(asm_res, cad.AssemblyResult)
        self.assertEqual(len(asm_res.parts), 2)
        self.assertIs(cad.normalize_project_output(asm_res), asm_res)
        with self.assertRaises(cad.CadValidationError):
            cad.normalize_project_output({"parts": [part], "unknown_key": 1})
        with self.assertRaises(cad.CadValidationError):
            cad.normalize_project_output({"parts": [part, part]})

        fp_a = cad.FlatPatternEntry(
            part_key="bracket_base",
            process="laser",
            outer_wires=([(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)],),
            inner_wires=(),
        )
        asm_empty_fp = cad.normalize_project_output({"parts": [part], "flat_patterns": {}})
        self.assertEqual(asm_empty_fp.flat_patterns, ())
        asm_dict_fp = cad.normalize_project_output({"parts": [part], "flat_patterns": {"bracket_base": fp_a}})
        self.assertEqual(asm_dict_fp.flat_patterns, (fp_a,))
        with self.assertRaises(cad.CadValidationError):
            cad.normalize_project_output({"parts": [part], "flat_patterns": {"wrong_key": fp_a}})
        with self.assertRaises(cad.CadValidationError):
            cad.AssemblyResult(skeleton=None, parts=(part,), flat_patterns=(fp_a, fp_a))

    def test_tc20_export_free_formats_tier_and_path_guards(self) -> None:
        part = cad.PartEntry(key="sample_box", solid=_fake_solid(), role="manufactured", process="fdm")
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "out"
            for bad_fmt in (("step",), ("dxf",), ("pdf",)):
                with self.subTest(bad_fmt=bad_fmt):
                    with self.assertRaises(cad.CadTierError):
                        cad.export_free_formats([part], out_path, formats=bad_fmt)
            self.assertFalse(out_path.exists())

            escape_dir = Path(tmp) / "nested" / ".." / "escape"
            with self.assertRaises(cad.CadValidationError):
                cad.export_free_formats([part], escape_dir, formats=("stl",))

            legacy_dir = Path.home() / ".monozukuri" / "should_not_write"
            with self.assertRaises(cad.CadValidationError):
                cad.export_free_formats([part], legacy_dir, formats=("stl",))

            real_dir = Path(tmp) / "real_target"
            real_dir.mkdir()
            sym_out = Path(tmp) / "sym_out"
            sym_out.symlink_to(real_dir)
            with self.assertRaises(cad.CadValidationError):
                cad.export_free_formats([part], sym_out, formats=("stl",))

            ext_dir = Path(tmp) / "external_dir"
            ext_dir.mkdir()
            sub_out = Path(tmp) / "sub_out"
            sub_out.mkdir()
            (sub_out / "mfg").symlink_to(ext_dir)
            with self.assertRaises(cad.CadValidationError):
                cad.export_free_formats([part], sub_out, formats=("stl",))


@CAD.case
class TestCadCoreBrep(unittest.TestCase):
    def test_tc08_joint_wrappers_and_coordinate_tracking(self) -> None:
        base = Box(20.0, 20.0, 10.0)
        child = Box(6.0, 6.0, 6.0)
        j_parent = cad.attach_rigid_joint(
            base, "mount_a", Location((10.0, 0.0, 5.0)), parent_key="base_part", child_key="child_part"
        )
        cad.attach_rigid_joint(
            child, "mount_b", Location((-3.0, 0.0, -3.0)), parent_key="child_part", child_key="base_part"
        )
        cad.connect_joints(base, "mount_a", child, "mount_b")

        bb = child.bounding_box()
        self.assertAlmostEqual(bb.min.X, 10.0, places=3)
        self.assertAlmostEqual(bb.max.X, 16.0, places=3)
        self.assertAlmostEqual(bb.min.Z, 5.0, places=3)
        self.assertAlmostEqual(bb.max.Z, 11.0, places=3)
        self.assertEqual(j_parent.kind, "rigid")
        self.assertEqual(j_parent.origin_mm, (10.0, 0.0, 5.0))

        rotor = Cylinder(radius=5.0, height=10.0)
        j_rev = cad.attach_revolute_joint(
            rotor,
            "spin_axis",
            Axis((0.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
            angular_range=(-90.0, 90.0),
            parent_key="base_part",
            child_key="rotor_part",
            bearing_role="locating",
            bearing_support="commercial_bearing",
            moving_parts=("rotor_part",),
        )
        self.assertEqual(j_rev.kind, "revolute")
        self.assertEqual(j_rev.axis, (0.0, 1.0, 0.0))
        self.assertEqual(j_rev.range_deg, (-90.0, 90.0))

        slider = Box(8.0, 8.0, 8.0)
        j_lin = cad.attach_linear_joint(
            slider,
            "slide_x",
            ((1.0, 2.0, 3.0), "+x"),
            linear_range=(0.0, 40.0),
            parent_key="base_part",
            child_key="slider_part",
            moving_parts=("slider_part",),
        )
        self.assertEqual(j_lin.kind, "linear")
        self.assertEqual(j_lin.range_mm, (0.0, 40.0))
        self.assertEqual(j_lin.origin_mm, (1.0, 2.0, 3.0))

    def test_tc09_catalog_brep_builders(self) -> None:
        for cat, item_id in (("actuator", "28byj48"), ("actuator", "nema17_40mm"), ("bearing", "608zz")):
            with self.subTest(cat=cat, item_id=item_id):
                solid, ko, bom = cad.catalog_part(cat, item_id)
                self.assertTrue(solid.is_valid)
                self.assertEqual(len(solid.solids()), 1)
                self.assertGreater(solid.volume, 0.0)
                self.assertEqual(ko.kind, "cots_max")
                self.assertEqual(bom["item_id"], item_id)
                item = get_catalog_item(cat, item_id)
                bb = solid.bounding_box()
                self.assertAlmostEqual(bb.size.X, item.max_dims_mm[0], delta=0.05)
                self.assertAlmostEqual(bb.size.Y, item.max_dims_mm[1], delta=0.05)
                self.assertAlmostEqual(bb.size.Z, item.max_dims_mm[2], delta=0.05)

        frame = cad.extrusion_frame("2020", 120.0)
        self.assertTrue(frame.is_valid)
        self.assertEqual(len(frame.solids()), 1)
        fbb = frame.bounding_box()
        self.assertAlmostEqual(fbb.size.X, 20.0, delta=0.05)
        self.assertAlmostEqual(fbb.size.Y, 20.0, delta=0.05)
        self.assertAlmostEqual(fbb.size.Z, 120.0, delta=0.05)

        pulley = cad.gt2_pulley(20, 5.0, drive="double_d", flat_across=3.0)
        self.assertTrue(pulley.is_valid)
        self.assertEqual(len(pulley.solids()), 1)
        pbb = pulley.bounding_box()
        p_item = get_catalog_item("pulley_belt", "gt2_20t_b5")
        self.assertAlmostEqual(pbb.size.X, p_item.max_dims_mm[0], delta=0.05)
        self.assertAlmostEqual(pbb.size.Z, p_item.max_dims_mm[2], delta=0.05)

        with self.assertRaises(cad.CadValidationError):
            cad.gt2_pulley(20, 5.0, drive="none")

    def test_tc10_fastener_pair_normal_cases(self) -> None:
        top_plate = Box(30.0, 30.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 10.0))
        bot_block = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        loc_down = Location((0.0, 0.0, 16.0), (180.0, 0.0, 0.0))
        res_tap = cad.fastener_pair(
            top_plate,
            bot_block,
            loc_down,
            "M3",
            10.0,
            head="socket",
            recess="counterbore",
            target_kind="tapped",
            target_material_category="aluminum",
            through_part_key="top_plate",
            target_part_key="bot_block",
            fastener_part_key="m3_bolt",
            hole_id="H01",
            fastener_id="F01",
        )
        self.assertEqual(len(res_tap.part_through.solids()), 1)
        self.assertEqual(len(res_tap.part_target.solids()), 1)
        self.assertEqual(len(res_tap.hw_solid.solids()), 1)
        self.assertEqual(len(res_tap.hole_callouts), 1)
        hc = res_tap.hole_callouts[0]
        self.assertEqual(hc.kind, "tapped")
        self.assertAlmostEqual(hc.pilot_diameter_mm, 2.5, places=4)
        self.assertEqual(res_tap.tool_keepout.kind, "tool_access")
        self.assertEqual(list(res_tap.tool_keepout.spec["axis"]), [0.0, 0.0, 1.0])
        self.assertTrue(set(res_tap.fastener_meta.keys()).issubset(am.FASTENER_KEYS))
        probe_in = Cylinder(radius=1.23, height=5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(0.0, 0.0, 4.0)
        )
        probe_out = Cylinder(radius=1.28, height=5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(0.0, 0.0, 4.0)
        )
        self.assertLessEqual(_intersect_volume(res_tap.part_target, probe_in), 1e-4)
        self.assertGreater(_intersect_volume(res_tap.part_target, probe_out), 0.1)

        res_bridge = cad.fastener_pair(
            top_plate,
            bot_block,
            loc_down,
            "M3",
            10.0,
            head="socket",
            recess="bridge_counterbore",
            target_kind="insert",
            bridge_layer_height_mm=0.20,
            target_material_category="thermoplastic",
            hole_id="H02",
            fastener_id="F02",
        )
        self.assertEqual(len(res_bridge.part_through.solids()), 1)
        self.assertEqual(len(res_bridge.part_target.solids()), 1)
        self.assertEqual(len(res_bridge.hw_solid.solids()), 1)
        self.assertEqual(res_bridge.hole_callouts[0].kind, "insert_pilot")
        self.assertIn("insert_length_mm", res_bridge.fastener_meta)
        step1_z = 16.0 - (3.0 + 0.2 + 0.10)
        probe_x_slot = Box(0.2, 0.2, 0.08).moved(Pos(2.4, 0.0, step1_z))
        probe_y_bridge = Box(0.2, 0.2, 0.08).moved(Pos(0.0, 2.4, step1_z))
        self.assertLessEqual(_intersect_volume(res_bridge.part_through, probe_x_slot), 1e-6)
        self.assertGreater(_intersect_volume(res_bridge.part_through, probe_y_bridge), 1e-4)

        bot_thin = Box(30.0, 30.0, 5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 5.0))
        res_nut = cad.fastener_pair(
            top_plate,
            bot_thin,
            loc_down,
            "M3",
            10.0,
            head="socket",
            recess="counterbore",
            target_kind="nut_trap",
            fastener_id="F03",
        )
        self.assertEqual(len(res_nut.part_target.solids()), 1)
        self.assertEqual(len(res_nut.hw_solid.solids()), 1)

        res_csk = cad.fastener_pair(
            top_plate,
            bot_block,
            loc_down,
            "M3",
            12.0,
            head="countersunk",
            recess="countersink",
            target_kind="tapped",
            target_material_category="aluminum",
            fastener_id="F04",
        )
        self.assertEqual(len(res_csk.part_through.solids()), 1)
        self.assertEqual(len(res_csk.hw_solid.solids()), 1)
        self.assertAlmostEqual(float(res_csk.fastener_meta["engagement_mm"]), 6.2, places=3)

        res_thru = cad.fastener_pair(
            top_plate,
            bot_thin,
            loc_down,
            "M3",
            12.0,
            head="socket",
            recess="counterbore",
            target_kind="through_nut",
            fastener_id="F05",
        )
        self.assertEqual(len(res_thru.part_target.solids()), 1)
        self.assertEqual(len(res_thru.hw_solid.solids()), 1)

    def test_tc11_fastener_pair_error_guards(self) -> None:
        top_plate = Box(30.0, 30.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 10.0))
        bot_block = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        loc_down = Location((0.0, 0.0, 16.0), (180.0, 0.0, 0.0))

        with self.assertRaises(cad.CadGeometryError):
            cad.fastener_pair(
                top_plate,
                bot_block,
                loc_down,
                "M3",
                10.0,
                recess="counterbore",
                target_kind="tapped",
                blind_depth_mm=7.3,
                target_material_category="aluminum",
            )

        thin_plate = Box(30.0, 30.0, 4.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 10.0))
        loc_thin = Location((0.0, 0.0, 14.0), (180.0, 0.0, 0.0))
        with self.assertRaises(cad.CadGeometryError):
            cad.fastener_pair(
                thin_plate,
                bot_block,
                loc_thin,
                "M3",
                10.0,
                recess="counterbore",
                target_kind="tapped",
                target_material_category="aluminum",
            )

        bot_base = Box(30.0, 30.0, 5.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        upper_blk = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 5.0))
        loc_up = Location((0.0, 0.0, 0.0))
        with self.assertRaises(cad.CadGeometryError):
            cad.fastener_pair(
                bot_base,
                upper_blk,
                loc_up,
                "M3",
                10.0,
                recess="none",
                target_kind="tapped",
                resting_plane_z=0.0,
                target_material_category="aluminum",
            )

        with self.assertRaises(cad.CadValidationError):
            cad.fastener_pair(
                top_plate,
                bot_block,
                loc_down,
                "M3",
                10.0,
                head="countersunk",
                recess="counterbore",
                target_kind="tapped",
            )

    def _run_k9_rot(self, shaft_solid: Any, hub_solid: Any, joint: cad.JointEntry) -> Any:
        p_shaft = gio.part_from_brep("shaft", shaft_solid, "mem://shaft.step")
        p_hub = gio.part_from_brep("hub", hub_solid, "mem://hub.step")
        asm = gio.make_assembly((p_shaft, p_hub))
        j_doc: Dict[str, Any] = {
            "id": joint.id,
            "parent": joint.parent,
            "child": joint.child,
            "kind": joint.kind,
            "origin_mm": list(joint.origin_mm),
            "axis": list(joint.axis) if joint.axis is not None else None,
            "drive_lock": joint.drive_lock,
        }
        if joint.set_screw_origin_mm is not None:
            j_doc["set_screw_origin_mm"] = list(joint.set_screw_origin_mm)
            j_doc["set_screw_axis"] = list(joint.set_screw_axis)
            j_doc["flat_origin_mm"] = list(joint.flat_origin_mm)
            j_doc["flat_normal"] = list(joint.flat_normal)
        ctx = am.build_audit_context_from_manifest(
            {
                "schema_version": 1,
                "parts": {
                    "shaft": {"role": "cots", "material_category": "steel"},
                    "hub": {"role": "manufactured", "process": "fdm", "material_category": "thermoplastic"},
                },
                "joints": [j_doc],
            }
        )
        return list(k_rot.check_k9_rot(asm, ctx))

    def test_tc12_shaft_hub_pair_normal_cases_and_k9_rot_pass(self) -> None:
        u_raw = (1.0, 1.0, 2.0)
        u_len = math.sqrt(sum(c * c for c in u_raw))
        u_oblique = tuple(c / u_len for c in u_raw)
        origin = (15.0, -8.0, 12.0)
        n1, _, _ = cad._orthonormal_basis(u_oblique, 0.0)
        plane = Plane(origin=origin, x_dir=n1, z_dir=u_oblique)
        loc = plane.location

        shaft_dd = cad._make_d_shaft_solid(5.0, 16.0, drive="double_d", flat_across_mm=3.0).moved(
            Pos(0.0, 0.0, -2.0)
        ).moved(loc)
        hub_raw = Cylinder(radius=8.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(loc)
        hub_dd, j_dd, _ = cad.shaft_hub_pair(
            hub_raw, (origin, u_oblique), (0.0, 10.0), 5.0, drive="double_d", flat_across=3.0, fit_clr=0.20
        )
        self.assertEqual(len(hub_dd.solids()), 1)
        self.assertEqual(self._run_k9_rot(shaft_dd, hub_dd, j_dd), [])

        shaft_sd = cad._make_d_shaft_solid(6.0, 16.0, drive="single_d", flat_across_mm=5.0).moved(Pos(0.0, 0.0, -2.0))
        hub_z = Cylinder(radius=9.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        hub_sd, j_sd, _ = cad.shaft_hub_pair(
            hub_z, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 6.0, drive="single_d", flat_across=5.0, fit_clr=0.15
        )
        self.assertEqual(self._run_k9_rot(shaft_sd, hub_sd, j_sd), [])

        shaft_kw_base = Cylinder(radius=4.0, height=16.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(0.0, 0.0, -2.0)
        )
        key_bar = Box(5.0, 2.0, 12.0, align=(Align.MIN, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -1.0))
        shaft_kw = cad._as_solid(shaft_kw_base + key_bar, "shaft_kw")
        hub_kw_raw = Cylinder(radius=10.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        hub_kw, j_kw, _ = cad.shaft_hub_pair(
            hub_kw_raw, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 8.0, drive="keyway", fit_clr=0.15
        )
        self.assertEqual(self._run_k9_rot(shaft_kw, hub_kw, j_kw), [])

        shaft_ss = cad._make_d_shaft_solid(5.0, 16.0, drive="single_d", flat_across_mm=4.5).moved(Pos(0.0, 0.0, -2.0))
        hub_ss_raw = Cylinder(radius=8.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        hub_ss, j_ss, callouts_ss = cad.shaft_hub_pair(
            hub_ss_raw,
            ((0.0, 0.0, 0.0), "+z"),
            (0.0, 10.0),
            5.0,
            drive="set_screw_flat",
            flat_across=4.5,
            set_screw_size="M3",
            fit_clr=0.15,
        )
        self.assertEqual(len(callouts_ss), 1)
        self.assertEqual(callouts_ss[0].kind, "tapped")
        self.assertAlmostEqual(callouts_ss[0].pilot_diameter_mm, 2.5, places=4)
        self.assertEqual(self._run_k9_rot(shaft_ss, hub_ss, j_ss), [])

    def test_tc13_shaft_hub_pair_boundary_rejections(self) -> None:
        hub = Cylinder(radius=8.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        for bad_drive in ("none", "round"):
            with self.assertRaises(cad.CadValidationError):
                cad.shaft_hub_pair(hub, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 5.0, drive=bad_drive)

        with self.assertRaises(cad.CadValidationError):
            cad.shaft_hub_pair(hub, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 5.0, drive="double_d", flat_across=5.0)

        with self.assertRaises(cad.CadGeometryError):
            cad.shaft_hub_pair(
                hub, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 5.0, drive="double_d", flat_across=4.6, fit_clr=0.20
            )

        with self.assertRaises(cad.CadValidationError):
            cad.shaft_hub_pair(hub, ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0)), (0.0, 10.0), 5.0, drive="double_d")

    def test_tc14_bearing_seat_pair_locating_and_non_locating(self) -> None:
        housing = Box(40.0, 40.0, 24.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))
        shaft = Cylinder(radius=5.0, height=30.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))

        res_loc = cad.bearing_seat_pair(
            housing,
            shaft,
            ((0.0, 0.0, 0.0), "+z"),
            0.0,
            "608zz",
            role="locating",
            housing_process="cnc_mill",
            shaft_id="main_shaft",
            joint_id="brg_loc",
            hole_id="B01",
        )
        self.assertEqual(len(res_loc.housing_part.solids()), 1)
        self.assertIsNotNone(res_loc.shaft_part)
        self.assertEqual(len(res_loc.shaft_part.solids()), 1)
        self.assertEqual(len(res_loc.brg_solid.solids()), 1)
        self.assertEqual(res_loc.joint_entry.bearing_role, "locating")
        self.assertEqual(res_loc.joint_entry.shaft_id, "main_shaft")
        self.assertEqual(len(res_loc.hole_callouts), 1)
        self.assertEqual(res_loc.hole_callouts[0].spec, "phi22 H7")
        self.assertAlmostEqual(res_loc.hole_callouts[0].depth_mm or 0.0, 7.0, places=4)

        shoulder_probe = Box(0.5, 0.5, 1.0).moved(Pos(10.5, 0.0, -5.0))
        relief_probe = Box(0.5, 0.5, 1.0).moved(Pos(8.5, 0.0, -5.0))
        self.assertGreater(_intersect_volume(res_loc.housing_part, shoulder_probe), 0.1)
        self.assertLessEqual(_intersect_volume(res_loc.housing_part, relief_probe), 1e-6)

        res_nonloc = cad.bearing_seat_pair(
            housing,
            None,
            ((0.0, 0.0, 0.0), "+z"),
            0.0,
            "608zz",
            role="non_locating",
            axial_float_mm=1.0,
            housing_process="cnc_mill",
            shaft_id="main_shaft",
            joint_id="brg_float",
            hole_id="B02",
        )
        self.assertEqual(res_nonloc.joint_entry.bearing_role, "non_locating")
        self.assertAlmostEqual(res_nonloc.hole_callouts[0].depth_mm or 0.0, 9.0, places=4)

        with self.assertRaises(cad.CadValidationError):
            cad.bearing_seat_pair(housing, None, ((0.0, 0.0, 0.0), "+z"), 0.0, "608zz", role="floating")

    def test_review_repro_high_and_medium_findings(self) -> None:
        housing = Box(40.0, 40.0, 24.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))
        shaft = Cylinder(radius=5.0, height=30.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))
        res_loc = cad.bearing_seat_pair(
            housing,
            shaft,
            ((0.0, 0.0, 0.0), "+z"),
            0.0,
            "608zz",
            role="locating",
            housing_process="cnc_mill",
        )
        self.assertLessEqual(_intersect_volume(res_loc.shaft_part, res_loc.brg_solid), 1e-4)

        res_flanged = cad.bearing_seat_pair(
            housing,
            None,
            ((0.0, 0.0, 0.0), "+z"),
            0.0,
            "f608zz",
            role="locating",
            housing_process="fdm",
            shoulder_side=1,
        )
        self.assertLessEqual(_intersect_volume(res_flanged.housing_part, res_flanged.brg_solid), 1e-4)
        with self.assertRaises(cad.CadValidationError):
            cad.bearing_seat_pair(
                housing, None, ((0.0, 0.0, 0.0), "+z"), 0.0, "608zz", role="non_locating", axial_float_mm=0.2
            )

        top_plate = Box(30.0, 30.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 10.0))
        bot_block = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        loc_down = Location((0.0, 0.0, 16.0), (180.0, 0.0, 0.0))
        res_csk = cad.fastener_pair(
            top_plate,
            bot_block,
            loc_down,
            "M3",
            12.0,
            head="countersunk",
            recess="countersink",
            target_kind="tapped",
            target_material_category="aluminum",
        )
        self.assertLessEqual(_intersect_volume(res_csk.hw_solid, res_csk.part_through), 1e-4)
        self.assertIsInstance(res_csk.fastener_meta["through_parts"], tuple)

        res_washer = cad.fastener_pair(
            top_plate,
            bot_block,
            loc_down,
            "M3",
            12.0,
            head="hex",
            recess="none",
            use_washer=True,
            target_kind="tapped",
            target_material_category="aluminum",
        )
        self.assertLessEqual(_intersect_volume(res_washer.hw_solid, res_washer.part_through), 1e-4)

        thin_gapped = Box(30.0, 30.0, 3.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 13.0))
        with self.assertRaises(cad.CadGeometryError):
            cad.fastener_pair(
                thin_gapped,
                bot_block,
                loc_down,
                "M3",
                12.0,
                recess="counterbore",
                target_kind="tapped",
                target_material_category="aluminum",
            )

        bridge_edge_plate = Box(30.0, 30.0, 4.5, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(0.0, 0.0, 10.0)
        )
        loc_bridge_edge = Location((0.0, 0.0, 14.5), (180.0, 0.0, 0.0))
        with self.assertRaises(cad.CadGeometryError):
            cad.fastener_pair(
                bridge_edge_plate,
                bot_block,
                loc_bridge_edge,
                "M3",
                10.0,
                recess="bridge_counterbore",
                bridge_layer_height_mm=0.20,
                target_kind="tapped",
                target_material_category="aluminum",
            )

        with self.assertRaises(cad.CadValidationError):
            cad.fastener_pair(
                top_plate,
                bot_block,
                loc_down,
                "M3",
                12.0,
                head="countersunk",
                recess="countersink",
                use_washer=True,
            )

        with self.assertRaises(cad.CadError):
            cad.fastener_pair(
                top_plate,
                bot_block,
                loc_down,
                "M3",
                12.0,
                fab={"hole_xy_comp": -5.0},
                target_kind="tapped",
                target_material_category="aluminum",
            )
        with self.assertRaises(cad.CadError):
            cad.fastener_pair(
                top_plate,
                bot_block,
                loc_down,
                "M3",
                25.0,
                through_thickness_mm=18.0,
                target_kind="through_nut",
            )

        lever = Box(68.0, 16.0, 10.0, align=(Align.MIN, Align.CENTER, Align.MIN)).moved(Pos(-8.0, 0.0, 0.0))
        lever_cut, j_pin, _ = cad.shaft_hub_pair(
            lever, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 6.0, drive="cross_pin", pin_d_mm=2.0, fit_clr=0.15
        )
        self.assertEqual(j_pin.drive_lock, "cross_pin")
        far_tip_probe = Box(2.0, 0.5, 0.5).moved(Pos(58.0, 0.0, 5.0))
        self.assertLessEqual(_intersect_volume(lever_cut, far_tip_probe), 1e-6)

        hub_spl_raw = Cylinder(radius=10.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        hub_spl, j_spl, _ = cad.shaft_hub_pair(
            hub_spl_raw, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 8.0, drive="spline", spline_teeth=12, fit_clr=0.10
        )
        self.assertEqual(len(hub_spl.solids()), 1)
        self.assertEqual(j_spl.drive_lock, "spline")

        with self.assertRaises(cad.CadGeometryError):
            cad.shaft_hub_pair(
                hub_spl_raw, ((0.0, 0.0, 0.0), "+z"), (0.0, 10.0), 6.0, drive="single_d", flat_across=5.7, fit_clr=0.20
            )

        hub_colon, _, callouts_colon = cad.shaft_hub_pair(
            hub_spl_raw,
            ((0.0, 0.0, 0.0), "+z"),
            (0.0, 10.0),
            5.0,
            drive="set_screw_flat",
            flat_across=4.5,
            joint_id="motor:drive",
        )
        self.assertEqual(len(hub_colon.solids()), 1)
        self.assertEqual(len(callouts_colon), 1)

        pulley_ss = cad.gt2_pulley(20, 5.0, drive="set_screw_flat")
        boss_hole_probe = Box(2.0, 0.5, 0.5).moved(Pos(5.5, 0.0, 3.3))
        tooth_zone_probe = Box(2.0, 0.5, 0.5).moved(Pos(4.5, 0.0, 11.0))
        self.assertLessEqual(_intersect_volume(pulley_ss, boss_hole_probe), 1e-6)
        self.assertGreater(_intersect_volume(pulley_ss, tooth_zone_probe), 0.1)

    def _run_k2_io(self, panel_solid: Any, io_res: cad.IoCutoutResult, panel_key: str = "front_panel") -> Any:
        p_panel = gio.part_from_brep(panel_key, panel_solid, f"mem://{panel_key}.step")
        asm = gio.make_assembly((p_panel,))
        ko = io_res.plug_keepout
        ko_doc: Dict[str, Any] = {
            "id": ko.id,
            "kind": ko.kind,
            "parent_part": ko.parent_part,
            "exclude_parts": list(ko.exclude_parts),
        }
        ko_doc.update({k: list(v) if isinstance(v, tuple) else v for k, v in ko.spec.items()})
        iface_doc = {k: list(v) if isinstance(v, tuple) else v for k, v in io_res.interface_meta.items()}
        ctx = am.build_audit_context_from_manifest(
            {
                "schema_version": 1,
                "parts": {
                    panel_key: {"role": "manufactured", "process": "fdm", "material_category": "thermoplastic"},
                },
                "external_interfaces": [iface_doc],
                "keepouts": [ko_doc],
            }
        )
        return list(k_ko.check_k2_io(asm, ctx))

    def test_tc15_io_cutout_pair_reach_ok_and_deep_recess_blocker(self) -> None:
        panel_ok = Box(40.0, 20.0, 2.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -1.2))
        port_loc = Location((0.0, 0.0, 0.0))
        res_ok = cad.io_cutout_pair(
            panel_ok,
            port_loc,
            "usb_c",
            panel_clr=0.8,
            cut_depth_mm=10.0,
            plug_ext_mm=30.0,
            panel_part_key="front_panel",
            interface_id="usb_main",
        )
        self.assertTrue(res_ok.reach_ok)
        self.assertAlmostEqual(res_ok.measured_wall_recess_mm, 0.8, delta=0.05)
        self.assertEqual(len(res_ok.panel_part.solids()), 1)
        self.assertEqual(res_ok.plug_keepout.kind, "io_plug")
        self.assertEqual(res_ok.plug_keepout.spec["shape"], "stepped_prism")
        self.assertIsNone(res_ok.plug_keepout.parent_part)
        self.assertNotIn("front_panel", res_ok.plug_keepout.exclude_parts)
        self.assertTrue(set(res_ok.interface_meta.keys()).issubset(am.INTERFACE_KEYS))
        probe_open = Box(8.0, 2.0, 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -0.1))
        self.assertLessEqual(_intersect_volume(res_ok.panel_part, probe_open), 1e-6)
        self.assertEqual(self._run_k2_io(res_ok.panel_part, res_ok, "front_panel"), [])

        panel_deep = Box(40.0, 20.0, 2.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 21.5))
        with self.assertRaises(cad.CadGeometryError):
            cad.io_cutout_pair(panel_deep, port_loc, "usb_c", cut_depth_mm=30.0, check_reach=True)

        res_deep = cad.io_cutout_pair(
            panel_deep,
            port_loc,
            "usb_c",
            cut_depth_mm=30.0,
            check_reach=False,
            panel_part_key="front_panel",
            interface_id="usb_deep",
        )
        self.assertFalse(res_deep.reach_ok)
        self.assertAlmostEqual(res_deep.measured_wall_recess_mm, 23.5, delta=0.05)
        deep_findings = self._run_k2_io(res_deep.panel_part, res_deep, "front_panel")
        self.assertTrue(any(f.severity == "blocker" and "front_panel" in f.parts for f in deep_findings))

        with self.assertRaises(cad.CadValidationError):
            cad.io_cutout_pair(
                panel_ok,
                port_loc,
                "custom",
                custom_spec={
                    "cutout_shape": "rect",
                    "cutout_w_mm": 10.0,
                    "cutout_h_mm": 4.0,
                    "plug_tongue_w_mm": 12.0 + 5e-7,
                    "plug_tongue_h_mm": 4.0,
                    "plug_overmold_w_mm": 12.0,
                    "plug_overmold_h_mm": 6.0,
                    "tongue_depth_mm": 5.0,
                },
            )

    def test_tc16_tab_slot_pair_laser_cnc_acrylic_and_overlap_guard(self) -> None:
        plate_tab = Box(60.0, 30.0, 3.0, align=(Align.CENTER, Align.MAX, Align.CENTER))
        plate_slot = Box(60.0, 3.0, 30.0, align=(Align.CENTER, Align.MIN, Align.CENTER))
        edge_loc = Location((0.0, 0.0, 0.0))

        tab_laser, slot_laser = cad.tab_slot_pair(
            plate_tab,
            plate_slot,
            edge_loc,
            60.0,
            3.0,
            3.0,
            tab_count=2,
            tab_width_mm=12.0,
            slot_fit_mm=0.2,
            slot_process="laser",
        )
        self.assertEqual(len(tab_laser.solids()), 1)
        self.assertEqual(len(slot_laser.solids()), 1)
        self.assertLessEqual(_intersect_volume(tab_laser, slot_laser), 1e-4)

        tab_cnc, slot_cnc = cad.tab_slot_pair(
            plate_tab,
            plate_slot,
            edge_loc,
            60.0,
            3.0,
            3.0,
            tab_count=2,
            tab_width_mm=12.0,
            slot_fit_mm=0.2,
            slot_process="cnc_2d",
            router_tool_r_mm=1.5,
        )
        self.assertEqual(len(tab_cnc.solids()), 1)
        self.assertEqual(len(slot_cnc.solids()), 1)
        dogbone_probe = Box(0.4, 2.0, 0.4).moved(Pos(-15.0 + 6.1 + 0.8, 1.5, 1.6 + 0.8))
        self.assertLessEqual(_intersect_volume(slot_cnc, dogbone_probe), 1e-6)

        tab_acr, slot_acr = cad.tab_slot_pair(
            plate_tab,
            plate_slot,
            edge_loc,
            60.0,
            3.0,
            3.0,
            tab_count=2,
            tab_width_mm=12.0,
            slot_fit_mm=0.2,
            slot_process="laser",
            slot_material_category="acrylic",
            acrylic_corner_r_mm=0.5,
        )
        self.assertEqual(len(tab_acr.solids()), 1)
        self.assertEqual(len(slot_acr.solids()), 1)
        corner_probe = Box(0.08, 2.0, 0.08).moved(Pos(-15.0 + 6.06, 1.5, 1.56))
        self.assertGreater(_intersect_volume(slot_acr, corner_probe), 1e-5)

        with self.assertRaises(cad.CadValidationError):
            cad.tab_slot_pair(plate_tab, plate_slot, edge_loc, 24.0, 3.0, 3.0, tab_count=2, tab_width_mm=12.0)

    def test_tc17_lip_groove_pair_normal_and_thin_wall_rejection(self) -> None:
        outer_w = 50.0
        wall_ok = 3.2
        inner_ok = outer_w - 2.0 * wall_ok
        lower_ok = Box(outer_w, outer_w, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN)) - Box(
            inner_ok, inner_ok, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)
        ).moved(Pos(0.0, 0.0, 2.0))
        upper_ok = (
            Box(outer_w, outer_w, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
            - Box(inner_ok, inner_ok, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -1.0))
        ).moved(Pos(0.0, 0.0, 15.0))

        split_p = Plane.XY.offset(15.0)
        low_res, up_res = cad.lip_groove_pair(
            lower_ok, upper_ok, split_p, lip_h=1.5, lip_w=1.2, reveal_gap=0.4, clr_fit=0.20, clr_z=0.20
        )
        self.assertEqual(len(low_res.solids()), 1)
        self.assertEqual(len(up_res.solids()), 1)
        self.assertAlmostEqual(float(low_res.bounding_box().max.Z), 16.5, delta=0.05)
        self.assertLessEqual(_intersect_volume(low_res, up_res), 1e-4)
        reveal_probe = Box(0.2, 2.0, 0.2).moved(Pos(outer_w / 2.0 - 0.15, 0.0, 15.0))
        self.assertLessEqual(_intersect_volume(low_res, reveal_probe), 1e-6)
        self.assertLessEqual(_intersect_volume(up_res, reveal_probe), 1e-6)

        wall_thin = 1.2
        inner_thin = outer_w - 2.0 * wall_thin
        lower_thin = Box(outer_w, outer_w, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN)) - Box(
            inner_thin, inner_thin, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)
        ).moved(Pos(0.0, 0.0, 2.0))
        upper_thin = (
            Box(outer_w, outer_w, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
            - Box(inner_thin, inner_thin, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -1.0))
        ).moved(Pos(0.0, 0.0, 15.0))
        with self.assertRaises(cad.CadGeometryError):
            cad.lip_groove_pair(lower_thin, upper_thin, split_p, lip_h=1.5, lip_w=1.2, reveal_gap=0.4)

    def test_tc18_export_free_formats_3mf_stl_print_up_and_glb_nodes(self) -> None:
        s1 = Box(20.0, 10.0, 30.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 12.0))
        s2 = Box(16.0, 14.0, 8.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(30.0, 0.0, 5.0))
        p1 = cad.PartEntry(
            key="part_side_up",
            solid=s1,
            role="manufactured",
            process="fdm",
            material_category="thermoplastic",
            print_up=(0.0, -1.0, 0.0),
            color="#3366cc",
        )
        p2 = cad.PartEntry(
            key="part_flipped",
            solid=s2,
            role="manufactured",
            process="fdm",
            material_category="thermoplastic",
            print_up=(0.0, 0.0, -1.0),
            color="#cc6633",
        )

        s3 = Box(10.0, 10.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(-25.0, 0.0, 7.0))
        inv_s3 = 1.0 / math.sqrt(3.0)
        p3 = cad.PartEntry(
            key="part_oblique",
            solid=s3,
            role="manufactured",
            process="fdm",
            material_category="thermoplastic",
            print_up=(inv_s3, inv_s3, inv_s3),
            color="#66aa66",
        )

        with tempfile.TemporaryDirectory() as tmp:
            res = cad.export_free_formats([p1, p2, p3], tmp, formats=("3mf", "stl", "glb"), version="v01")
            self.assertEqual(res["tier"], "free")
            files = {f"{f['format']}:{f['part_key']}": f for f in res["files"]}
            self.assertIn("stl:part_side_up", files)
            self.assertIn("3mf:part_side_up", files)
            self.assertIn("stl:part_flipped", files)
            self.assertIn("3mf:part_flipped", files)
            self.assertIn("3mf:part_oblique", files)
            self.assertIn("glb:__assembly__", files)

            m_side = trimesh.load(str(files["stl:part_side_up"]["path"]))
            self.assertAlmostEqual(float(m_side.bounds[0][2]), 0.0, delta=0.05)
            self.assertAlmostEqual(float(m_side.bounds[1][2] - m_side.bounds[0][2]), 10.0, delta=0.1)

            m_side_3mf = trimesh.load(str(files["3mf:part_side_up"]["path"]), force="scene")
            self.assertAlmostEqual(float(m_side_3mf.bounds[0][2]), 0.0, delta=0.05)
            self.assertAlmostEqual(float(m_side_3mf.bounds[1][2] - m_side_3mf.bounds[0][2]), 10.0, delta=0.1)

            m_flip = trimesh.load(str(files["stl:part_flipped"]["path"]))
            self.assertAlmostEqual(float(m_flip.bounds[0][2]), 0.0, delta=0.05)
            self.assertAlmostEqual(float(m_flip.bounds[1][2] - m_flip.bounds[0][2]), 8.0, delta=0.1)

            m_oblique = trimesh.load(str(files["3mf:part_oblique"]["path"]), force="scene")
            self.assertAlmostEqual(float(m_oblique.bounds[0][2]), 0.0, delta=0.05)
            self.assertAlmostEqual(
                float(m_oblique.bounds[1][2] - m_oblique.bounds[0][2]), 10.0 * math.sqrt(3.0), delta=0.15
            )

            scene = trimesh.load(str(files["glb:__assembly__"]["path"]), force="scene")
            node_names = set(scene.graph.nodes_geometry)
            self.assertIn("part_side_up", node_names)
            self.assertIn("part_flipped", node_names)
            self.assertIn("part_oblique", node_names)
            glb_min_z = float(scene.bounds[0][2])
            self.assertAlmostEqual(glb_min_z, 5.0, delta=0.1)

    def test_tc19_export_free_formats_svg_kerf_collapse_and_laser_safety(self) -> None:
        outer_rect = [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0), (0.0, 0.0)]
        circle_10 = [
            (50.0 + 5.0 * math.cos(2.0 * math.pi * i / 64), 25.0 + 5.0 * math.sin(2.0 * math.pi * i / 64))
            for i in range(65)
        ]
        engrave_line = [(10.0, 10.0), (30.0, 10.0)]
        fp_ok = cad.FlatPatternEntry(
            part_key="laser_plate",
            process="laser",
            outer_wires=(outer_rect,),
            inner_wires=(circle_10,),
            engrave_wires=(engrave_line,),
            thickness_mm=3.0,
            kerf_mm=0.2,
            slot_fit_mm=-0.1,
            laser_safe=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            res_pre = cad.export_free_formats(
                [], Path(tmp) / "pre", formats=("svg",), flat_patterns=[fp_ok], kerf_mode="precompensated"
            )
            svg_pre_path = Path(str(res_pre["files"][0]["path"]))
            svg_pre_text = svg_pre_path.read_text(encoding="utf-8")
            root_pre = ET.fromstring(svg_pre_text)
            self.assertAlmostEqual(float(root_pre.attrib["width"].replace("mm", "")), 100.2, delta=0.02)
            self.assertAlmostEqual(float(root_pre.attrib["height"].replace("mm", "")), 50.2, delta=0.02)
            ns = {"svg": "http://www.w3.org/2000/svg"}
            meta = json.loads(root_pre.find("svg:metadata", ns).text or "{}")
            self.assertEqual(meta["kerf_mode"], "precompensated")
            self.assertTrue(meta["kerf_applied_in_cad"])
            g_inner = root_pre.find("svg:g[@id='CUT_INNER']", ns)
            self.assertIsNotNone(root_pre.find("svg:g[@id='CUT_OUTER']", ns))
            self.assertIsNotNone(g_inner)
            self.assertIsNotNone(root_pre.find("svg:g[@id='ENGRAVE']", ns))
            inner_d = g_inner.find("svg:path", ns).attrib["d"]
            coords = [tuple(float(v) for v in m) for m in re.findall(r"[ML]\s*(-?[0-9.]+)\s+(-?[0-9.]+)", inner_d)]
            hole_w = max(c[0] for c in coords) - min(c[0] for c in coords)
            self.assertAlmostEqual(hole_w, 9.8, delta=0.05)

            res_nom = cad.export_free_formats(
                [], Path(tmp) / "nom", formats=("svg",), flat_patterns=[fp_ok], kerf_mode="slicer_lightburn"
            )
            root_nom = ET.fromstring(Path(str(res_nom["files"][0]["path"])).read_text(encoding="utf-8"))
            self.assertAlmostEqual(float(root_nom.attrib["width"].replace("mm", "")), 100.0, delta=0.02)
            self.assertAlmostEqual(float(root_nom.attrib["height"].replace("mm", "")), 50.0, delta=0.02)

            tiny_hole = [
                (50.0 + 0.075 * math.cos(2.0 * math.pi * i / 24), 25.0 + 0.075 * math.sin(2.0 * math.pi * i / 24))
                for i in range(25)
            ]
            fp_tiny = cad.FlatPatternEntry(
                part_key="tiny_hole_plate",
                process="laser",
                outer_wires=(outer_rect,),
                inner_wires=(tiny_hole,),
                thickness_mm=3.0,
                kerf_mm=0.2,
                laser_safe=True,
            )
            with self.assertRaises(cad.CadGeometryError):
                cad.export_free_formats(
                    [], Path(tmp) / "tiny", formats=("svg",), flat_patterns=[fp_tiny], kerf_mode="precompensated"
                )

            fp_pvc = cad.FlatPatternEntry(
                part_key="pvc_plate",
                process="laser",
                outer_wires=(outer_rect,),
                inner_wires=(),
                thickness_mm=3.0,
                kerf_mm=0.2,
                laser_safe=False,
            )
            pvc_dir = Path(tmp) / "pvc"
            with self.assertRaises(cad.CadSafetyError):
                cad.export_free_formats([], pvc_dir, formats=("svg",), flat_patterns=[fp_pvc], kerf_mode="slicer_lightburn")
            self.assertFalse(pvc_dir.exists())

            pvc_part = cad.PartEntry(
                key="pvc_linked",
                solid=Box(10.0, 10.0, 3.0),
                role="manufactured",
                process="laser",
                material_category="other",
                laser_safe=False,
            )
            fp_linked = cad.FlatPatternEntry(
                part_key="pvc_linked",
                process="laser",
                outer_wires=(outer_rect,),
                inner_wires=(),
                thickness_mm=3.0,
                kerf_mm=0.2,
                laser_safe=None,
            )
            linked_dir = Path(tmp) / "pvc_linked"
            with self.assertRaises(cad.CadSafetyError):
                cad.export_free_formats(
                    [pvc_part], linked_dir, formats=("svg",), flat_patterns=[fp_linked], kerf_mode="slicer_lightburn"
                )
            self.assertFalse(linked_dir.exists())

            escape_hole = [(95.0, 20.0), (105.0, 20.0), (105.0, 30.0), (95.0, 30.0), (95.0, 20.0)]
            fp_escape = cad.FlatPatternEntry(
                part_key="escape_hole_plate",
                process="laser",
                outer_wires=(outer_rect,),
                inner_wires=(escape_hole,),
                thickness_mm=3.0,
                kerf_mm=0.2,
                laser_safe=True,
            )
            with self.assertRaises(cad.CadGeometryError):
                cad.export_free_formats(
                    [], Path(tmp) / "escape_hole", formats=("svg",), flat_patterns=[fp_escape], kerf_mode="precompensated"
                )

            b3d_outer = Rectangle(100.0, 50.0).faces()[0]
            b3d_inner = Circle(5.0).faces()[0]
            fp_b3d = cad.FlatPatternEntry(
                part_key="b3d_plate",
                process="laser",
                outer_wires=(b3d_outer,),
                inner_wires=(b3d_inner,),
                thickness_mm=3.0,
                kerf_mm=0.2,
                laser_safe=True,
            )
            res_b3d = cad.export_free_formats(
                [], Path(tmp) / "b3d_svg", formats=("svg",), flat_patterns=[fp_b3d], kerf_mode="precompensated"
            )
            root_b3d = ET.fromstring(Path(str(res_b3d["files"][0]["path"])).read_text(encoding="utf-8"))
            self.assertAlmostEqual(float(root_b3d.attrib["width"].replace("mm", "")), 100.2, delta=0.02)
            self.assertAlmostEqual(float(root_b3d.attrib["height"].replace("mm", "")), 50.2, delta=0.02)
            g_b3d_inner = root_b3d.find("svg:g[@id='CUT_INNER']", ns)
            b3d_coords = [
                tuple(float(v) for v in m)
                for m in re.findall(r"[ML]\s*(-?[0-9.]+)\s+(-?[0-9.]+)", g_b3d_inner.find("svg:path", ns).attrib["d"])
            ]
            self.assertAlmostEqual(max(c[0] for c in b3d_coords) - min(c[0] for c in b3d_coords), 9.8, delta=0.05)


class TestCadDelegationIntegrity(unittest.TestCase):
    def test_cad_suite_delegates_to_venv(self) -> None:
        CAD.assert_delegates(self, (TestCadCoreBrep,), min_tc_tests=12)


if __name__ == "__main__":
    main((TestCadCoreBrep,))
