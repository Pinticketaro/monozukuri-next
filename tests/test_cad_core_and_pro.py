#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import sys
import types
import unittest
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

from cad_delegation import CadDelegation, main

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    from build123d import Align, Axis, Box, Cylinder, Location, Plane, Pos, Rot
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


class TestCadDelegationIntegrity(unittest.TestCase):
    def test_cad_suite_delegates_to_venv(self) -> None:
        CAD.assert_delegates(self, (TestCadCoreBrep,), min_tc_tests=7)


if __name__ == "__main__":
    main((TestCadCoreBrep,))
