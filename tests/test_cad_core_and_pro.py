#!/usr/bin/env python3
from __future__ import annotations

import ast
import json
import math
import re
import subprocess
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Tuple, cast

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
WORKSPACE_ROOT = REPO_ROOT.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"

# 理由: 単体テストから mnx_core と mnx_pro を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
# 理由: venv へ委譲したとき（-I で起動）も cad_delegation.py を読み込めるようにするため
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

import mnx_cad
from mnx_core import audit_manifest as am
from mnx_core import cad
from mnx_core import catalog as mnx_catalog
from mnx_core.catalog import get_catalog_item
from mnx_pro import cad as pro_cad
from mnx_pro import checks_function_fastener_rot as k_rot
from mnx_pro import checks_keepout_pcb as k_ko

from cad_delegation import CadDelegation, main

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    import ezdxf
    import trimesh
    from build123d import Align, Axis, Box, Circle, Cylinder, Location, Plane, Pos, Rectangle, Rot
    from mnx_core import audit_run, checks_core, checks_report
    from mnx_core import geometry_io as gio
    from mnx_pro import register_pro_checkers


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

            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part], out_path, formats=("unknown_fmt",))
            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part, part], out_path, formats=("step",))
            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part], escape_dir, formats=("step",))
            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part], legacy_dir, formats=("step",))
            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part], sym_out, formats=("step",))
            with self.assertRaises(cad.CadValidationError):
                pro_cad.export_pro_formats([part], sub_out, formats=("step",))

    def test_tc26_mnx_cad_facade_and_pro_absent_degradation(self) -> None:
        expected_symbols = (
            set(mnx_catalog.__all__)
            | set(cad.__all__)
            | set(pro_cad.__all__)
        )
        for sym in sorted(expected_symbols):
            with self.subTest(symbol=sym):
                self.assertTrue(hasattr(mnx_cad, sym), f"mnx_cad missing {sym}")
                self.assertIn(sym, mnx_cad.__all__)
        self.assertEqual(mnx_cad.PRO_EXPORT_FORMATS, pro_cad.PRO_EXPORT_FORMATS)
        self.assertIs(mnx_cad.export_pro_formats, pro_cad.export_pro_formats)

        probe_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(PLUGIN_PYTHON_DIR)!r})\n"
            "class _BlockPro:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'mnx_pro' or fullname.startswith('mnx_pro.'):\n"
            "            raise ModuleNotFoundError('mnx_pro intentionally hidden', name=fullname)\n"
            "        return None\n"
            "sys.meta_path.insert(0, _BlockPro())\n"
            "import mnx_cad\n"
            "item = mnx_cad.get_catalog_item('bearing', '608zz')\n"
            "assert item.item_id == '608zz'\n"
            "skel = mnx_cad.build_skeleton(x=10.0)\n"
            "assert skel.x == 10.0\n"
            "assert 'stl' in mnx_cad.FREE_EXPORT_FORMATS\n"
            "assert 'step' in mnx_cad.PRO_EXPORT_FORMATS\n"
            "try:\n"
            "    mnx_cad.export_pro_formats([], '/tmp/unused')\n"
            "except mnx_cad.CadTierError as exc:\n"
            "    assert 'mnx_pro' in str(exc)\n"
            "else:\n"
            "    raise AssertionError('expected CadTierError when mnx_pro is absent')\n"
            "print('OK')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe_code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), "OK")

        broken_pro_code = (
            "import importlib.abc, importlib.machinery, sys\n"
            f"sys.path.insert(0, {str(PLUGIN_PYTHON_DIR)!r})\n"
            "class _BrokenProLoader(importlib.abc.Loader):\n"
            "    def create_module(self, spec):\n"
            "        return None\n"
            "    def exec_module(self, module):\n"
            "        if module.__name__ == 'mnx_pro.cad':\n"
            "            raise ModuleNotFoundError('missing internal dependency', name='nonexistent_internal_dep')\n"
            "class _BrokenProFinder(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'mnx_pro':\n"
            "            return importlib.machinery.ModuleSpec(fullname, _BrokenProLoader(), is_package=True)\n"
            "        if fullname == 'mnx_pro.cad':\n"
            "            return importlib.machinery.ModuleSpec(fullname, _BrokenProLoader(), is_package=False)\n"
            "        return None\n"
            "sys.meta_path.insert(0, _BrokenProFinder())\n"
            "try:\n"
            "    import mnx_cad\n"
            "except ModuleNotFoundError as exc:\n"
            "    assert exc.name == 'nonexistent_internal_dep', f'unexpected name: {exc.name!r}'\n"
            "    print('PROPAGATED')\n"
            "else:\n"
            "    raise AssertionError('expected internal ModuleNotFoundError to propagate, not degrade to stub')\n"
        )
        proc_broken = subprocess.run(
            [sys.executable, "-I", "-c", broken_pro_code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc_broken.returncode, 0, f"stderr={proc_broken.stderr}\nstdout={proc_broken.stdout}")
        self.assertEqual(proc_broken.stdout.strip(), "PROPAGATED")

    def test_tc28_core_ast_isolation_and_contract_check(self) -> None:
        core_cad_path = PLUGIN_PYTHON_DIR / "mnx_core" / "cad.py"
        tree = ast.parse(core_cad_path.read_text(encoding="utf-8"), filename=str(core_cad_path))
        forbidden_names = {"export_step", "ExportDXF", "ezdxf", "mnx_pro", "mnx_cad"}
        violations: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in forbidden_names or alias.name in forbidden_names:
                        violations.append(f"line {node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod_root = (node.module or "").split(".", 1)[0]
                if mod_root in forbidden_names:
                    violations.append(f"line {node.lineno}: from {node.module} import ...")
                for alias in node.names:
                    if alias.name in forbidden_names:
                        violations.append(f"line {node.lineno}: from {node.module} import {alias.name}")
        self.assertEqual(violations, [], f"Forbidden imports in mnx_core/cad.py: {violations}")

        contract_script = WORKSPACE_ROOT / "scripts" / "contract_check.py"
        if contract_script.is_file():
            proc = subprocess.run(
                [sys.executable, str(contract_script), "check"],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"contract_check failed:\n{proc.stdout}\n{proc.stderr}")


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

    def test_tc24_export_pro_formats_step_assembly_and_parts_roundtrip(self) -> None:
        s_base = Box(40.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        s_bracket = Box(20.0, 15.0, 2.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, 10.0))
        s_motor, _, _ = mnx_cad.catalog_part("actuator", "28byj48", loc=Pos(35.0, 0.0, 0.0))

        p_base = mnx_cad.PartEntry(
            key="base_frame", solid=s_base, role="manufactured", process="cnc_mill", material_category="aluminum"
        )
        p_bracket = mnx_cad.PartEntry(
            key="mount_bracket",
            solid=s_bracket,
            role="manufactured",
            process="sheet_metal",
            material_category="steel",
        )
        p_motor = mnx_cad.PartEntry(
            key="motor_28byj48", solid=s_motor, role="cots", process=None, material_category="other"
        )
        parts = [p_base, p_bracket, p_motor]

        with tempfile.TemporaryDirectory() as tmp:
            res = mnx_cad.export_pro_formats(parts, tmp, formats=("step", "step_parts"), version="v01")
            self.assertEqual(res["tier"], "pro")
            asm_path = Path(tmp) / "mfg" / "step" / "assembly_v01.step"
            self.assertTrue(asm_path.is_file())
            self.assertTrue((Path(tmp) / "mfg" / "step" / "base_frame.step").is_file())
            self.assertTrue((Path(tmp) / "mfg" / "step" / "mount_bracket.step").is_file())
            self.assertTrue((Path(tmp) / "mfg" / "sheet_metal" / "mount_bracket.step").is_file())
            self.assertFalse((Path(tmp) / "mfg" / "step" / "motor_28byj48.step").is_file())

            loaded = gio.load_assembly(asm_path)
            expected_keys = {p.key for p in parts}
            self.assertEqual(len(loaded.parts), 3)
            self.assertEqual(set(loaded.part_map.keys()), expected_keys)
            for p in parts:
                lp = loaded.part_map[p.key]
                self.assertAlmostEqual(lp.volume_mm3, float(p.solid.volume), delta=max(1.0, float(p.solid.volume) * 0.005))
                orig_bb = p.solid.bounding_box()
                self.assertAlmostEqual(lp.aabb_max_mm[0] - lp.aabb_min_mm[0], float(orig_bb.size.X), delta=0.05)
                self.assertAlmostEqual(lp.aabb_max_mm[1] - lp.aabb_min_mm[1], float(orig_bb.size.Y), delta=0.05)
                self.assertAlmostEqual(lp.aabb_max_mm[2] - lp.aabb_min_mm[2], float(orig_bb.size.Z), delta=0.05)

    def test_tc25_export_pro_formats_dxf_sheet_dxf_and_hole_callouts(self) -> None:
        outer_rect = [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0), (0.0, 0.0)]
        circle_10 = [
            (50.0 + 5.0 * math.cos(2.0 * math.pi * i / 64), 25.0 + 5.0 * math.sin(2.0 * math.pi * i / 64))
            for i in range(65)
        ]
        engrave_line = [(10.0, 10.0), (30.0, 10.0)]
        fp_laser = mnx_cad.FlatPatternEntry(
            part_key="laser_panel",
            process="laser",
            outer_wires=(outer_rect,),
            inner_wires=(circle_10,),
            engrave_wires=(engrave_line,),
            thickness_mm=3.0,
            kerf_mm=0.2,
            slot_fit_mm=-0.1,
            laser_safe=True,
        )
        fp_sheet = mnx_cad.FlatPatternEntry(
            part_key="sm_bracket",
            process="sheet_metal",
            outer_wires=([(0.0, 0.0), (86.46, 0.0), (86.46, 40.0), (0.0, 40.0), (0.0, 0.0)],),
            inner_wires=(circle_10,),
            bend_lines=(
                {
                    "start_mm": (30.0, 0.0),
                    "end_mm": (30.0, 40.0),
                    "direction": "up",
                    "angle_deg": 90.0,
                    "inner_radius_mm": 2.0,
                    "k_factor": 0.42,
                },
                {
                    "start_mm": (60.0, 0.0),
                    "end_mm": (60.0, 40.0),
                    "direction": "down",
                    "angle_deg": -90.0,
                    "inner_radius_mm": 2.0,
                    "k_factor": 0.42,
                },
            ),
            thickness_mm=2.0,
        )

        hc_b = mnx_cad.HoleCallout(
            hole_id="B02",
            part_key="z_housing",
            kind="bearing_bore",
            spec="phi22 H7",
            pilot_diameter_mm=22.0,
            depth_mm=7.0,
            through=False,
            origin_mm=(0.0, 0.0, 10.0),
            axis="+z",
            tolerance_class="H7",
        )
        hc_a2 = mnx_cad.HoleCallout(
            hole_id="H02",
            part_key="a_plate",
            kind="tapped",
            spec="M3x0.5",
            pilot_diameter_mm=2.5,
            depth_mm=8.0,
            through=False,
            origin_mm=(10.0, 0.0, 0.0),
            axis="-z",
        )
        hc_a1 = mnx_cad.HoleCallout(
            hole_id="H01",
            part_key="a_plate",
            kind="tapped",
            spec="M3x0.5",
            pilot_diameter_mm=2.5,
            depth_mm=8.0,
            through=False,
            origin_mm=(-10.0, 0.0, 0.0),
            axis="-z",
        )
        p_z = mnx_cad.PartEntry(
            key="z_housing",
            solid=Box(30.0, 30.0, 10.0),
            role="manufactured",
            process="cnc_mill",
            material_category="aluminum",
            hole_callouts=(hc_b,),
        )
        p_a = mnx_cad.PartEntry(
            key="a_plate",
            solid=Box(30.0, 30.0, 10.0).moved(Pos(50.0, 0.0, 0.0)),
            role="manufactured",
            process="cnc_mill",
            material_category="aluminum",
            hole_callouts=(hc_a2, hc_a1),
        )

        with tempfile.TemporaryDirectory() as tmp:
            pre_dir = Path(tmp) / "pre"
            mnx_cad.export_pro_formats(
                [p_z, p_a],
                pre_dir,
                formats=("dxf", "sheet_dxf", "hole_callouts"),
                flat_patterns=[fp_laser, fp_sheet],
                kerf_mode="precompensated",
                version="v02",
            )

            dxf_pre = ezdxf.readfile(str(pre_dir / "mfg" / "cut2d" / "laser_panel.dxf"))
            self.assertEqual(dxf_pre.header["$INSUNITS"], 4)
            self.assertEqual(dxf_pre.layers.get("CUT_OUTER").color, 5)
            self.assertEqual(dxf_pre.layers.get("CUT_INNER").color, 1)
            self.assertEqual(dxf_pre.layers.get("ENGRAVE").color, 3)
            outer_ents = [e for e in dxf_pre.modelspace() if e.dxf.layer == "CUT_OUTER"]
            inner_ents = [e for e in dxf_pre.modelspace() if e.dxf.layer == "CUT_INNER"]
            engrave_ents = [e for e in dxf_pre.modelspace() if e.dxf.layer == "ENGRAVE"]
            self.assertEqual(len(outer_ents), 1)
            self.assertEqual(len(inner_ents), 1)
            self.assertEqual(len(engrave_ents), 1)
            o_pts = list(outer_ents[0].get_points("xy"))
            self.assertAlmostEqual(max(p[0] for p in o_pts) - min(p[0] for p in o_pts), 100.2, delta=0.02)
            self.assertAlmostEqual(max(p[1] for p in o_pts) - min(p[1] for p in o_pts), 50.2, delta=0.02)
            i_pts = list(inner_ents[0].get_points("xy"))
            self.assertAlmostEqual(max(p[0] for p in i_pts) - min(p[0] for p in i_pts), 9.8, delta=0.05)

            nom_dir = Path(tmp) / "nom"
            mnx_cad.export_pro_formats(
                [], nom_dir, formats=("dxf",), flat_patterns=[fp_laser], kerf_mode="slicer_lightburn"
            )
            dxf_nom = ezdxf.readfile(str(nom_dir / "mfg" / "cut2d" / "laser_panel.dxf"))
            nom_o_pts = list([e for e in dxf_nom.modelspace() if e.dxf.layer == "CUT_OUTER"][0].get_points("xy"))
            self.assertAlmostEqual(max(p[0] for p in nom_o_pts) - min(p[0] for p in nom_o_pts), 100.0, delta=0.02)
            self.assertAlmostEqual(max(p[1] for p in nom_o_pts) - min(p[1] for p in nom_o_pts), 50.0, delta=0.02)

            sdxf = ezdxf.readfile(str(pre_dir / "mfg" / "sheet_metal" / "sm_bracket_flat.dxf"))
            self.assertEqual(sdxf.header["$INSUNITS"], 4)
            self.assertEqual(sdxf.layers.get("OUTER_CUT").color, 7)
            self.assertEqual(sdxf.layers.get("INNER_CUT").color, 1)
            self.assertEqual(sdxf.layers.get("BEND_UP").color, 4)
            self.assertEqual(sdxf.layers.get("BEND_UP").dxf.linetype.upper(), "DASHED")
            self.assertEqual(sdxf.layers.get("BEND_DOWN").color, 6)
            self.assertEqual(sdxf.layers.get("BEND_DOWN").dxf.linetype.upper(), "CENTER")
            layer_counts = {}
            for ent in sdxf.modelspace():
                layer_counts[ent.dxf.layer] = layer_counts.get(ent.dxf.layer, 0) + 1
            self.assertEqual(layer_counts, {"OUTER_CUT": 1, "INNER_CUT": 1, "BEND_UP": 1, "BEND_DOWN": 1})

            hc_doc = json.loads((pre_dir / "mfg" / "hole_callouts.json").read_text(encoding="utf-8"))
            self.assertEqual(hc_doc["schema_version"], 1)
            self.assertEqual(hc_doc["version"], "v02")
            order = [(c["part_key"], c["hole_id"]) for c in hc_doc["callouts"]]
            self.assertEqual(order, [("a_plate", "H01"), ("a_plate", "H02"), ("z_housing", "B02")])

            fp_pvc = mnx_cad.FlatPatternEntry(
                part_key="pvc_sheet",
                process="laser",
                outer_wires=(outer_rect,),
                inner_wires=(),
                kerf_mm=0.2,
                laser_safe=False,
            )
            pvc_dir = Path(tmp) / "pvc_dxf"
            with self.assertRaises(mnx_cad.CadSafetyError):
                mnx_cad.export_pro_formats([], pvc_dir, formats=("dxf",), flat_patterns=[fp_pvc])
            self.assertFalse(pvc_dir.exists())

    def test_tc27_full_mnx_cad_step_export_and_audit_run_integration(self) -> None:
        outer_w, outer_d, wall = 60.0, 50.0, 3.2
        inner_w, inner_d = outer_w - 2.0 * wall, outer_d - 2.0 * wall
        lower_raw = Box(outer_w, outer_d, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN)) - Box(
            inner_w, inner_d, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)
        ).moved(Pos(0.0, 0.0, 2.0))
        upper_raw = (
            Box(outer_w, outer_d, 15.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
            - Box(inner_w, inner_d, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0.0, 0.0, -1.0))
        ).moved(Pos(0.0, 0.0, 15.0))
        lower_case, upper_case = mnx_cad.lip_groove_pair(
            lower_raw, upper_raw, Plane.XY.offset(15.0), lip_h=1.5, lip_w=1.2, reveal_gap=0.4, clr_fit=0.20, clr_z=0.20
        )

        # 理由: 筐体前面（Y=-25, 壁厚 3.2 mm）から外側 -Y へ奥まり 0.8 mm（<= 1.5 mm）の位置に USB-C 開口と段付きプラグ空間を配置する
        usb_plane = Plane(origin=(0.0, -outer_d / 2.0 + 0.8, 8.0), x_dir=(1.0, 0.0, 0.0), z_dir=(0.0, -1.0, 0.0))
        io_res = mnx_cad.io_cutout_pair(
            lower_case,
            usb_plane.location,
            "usb_c",
            panel_clr=0.8,
            cut_depth_mm=10.0,
            plug_ext_mm=30.0,
            panel_part_key="lower_case",
            interface_id="usb_main",
        )
        lower_case = io_res.panel_part

        top_raw = Box(24.0, 24.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(70.0, 0.0, 10.0))
        bot_raw = Box(24.0, 24.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(70.0, 0.0, 0.0))
        fast_res = mnx_cad.fastener_pair(
            top_raw,
            bot_raw,
            Location((70.0, 0.0, 16.0), (180.0, 0.0, 0.0)),
            "M3",
            10.0,
            head="socket",
            recess="counterbore",
            target_kind="tapped",
            target_material_category="aluminum",
            through_part_key="top_bracket",
            target_part_key="bot_block",
            fastener_part_key="m3_bolt",
            hole_id="H01",
            fastener_id="F01",
        )

        brg_x = -70.0
        brg_housing_raw = Box(36.0, 36.0, 36.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(brg_x, 0.0, 0.0)
        ) - Cylinder(radius=9.0, height=40.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(brg_x, 0.0, -2.0)
        )
        main_shaft_raw = Cylinder(radius=4.5, height=34.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(brg_x, 0.0, 1.0)
        )
        brg_axis = ((brg_x, 0.0, 0.0), "+z")
        brg_loc = mnx_cad.bearing_seat_pair(
            brg_housing_raw,
            main_shaft_raw,
            brg_axis,
            8.0,
            "608zz",
            role="locating",
            housing_fit_clr=0.10,
            shaft_fit_clr=0.05,
            shoulder_side=-1,
            housing_process="cnc_mill",
            housing_part_key="brg_housing",
            shaft_part_key="main_shaft",
            shaft_id="main_shaft",
            joint_id="brg_loc",
            hole_id="B01",
        )
        brg_float = mnx_cad.bearing_seat_pair(
            brg_loc.housing_part,
            brg_loc.shaft_part,
            brg_axis,
            28.0,
            "608zz",
            role="non_locating",
            housing_fit_clr=0.10,
            shaft_fit_clr=0.05,
            axial_float_mm=1.0,
            shoulder_side=1,
            housing_process="cnc_mill",
            housing_part_key="brg_housing",
            shaft_part_key="main_shaft",
            shaft_id="main_shaft",
            joint_id="brg_float",
            hole_id="B02",
        )

        dd_origin = (-20.0, 60.0, 0.0)
        shaft_dd = cad._make_d_shaft_solid(5.0, 16.0, drive="double_d", flat_across_mm=3.0).moved(Pos(*dd_origin))
        hub_dd_raw = Cylinder(radius=8.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(dd_origin[0], dd_origin[1], 3.0)
        )
        hub_dd, j_dd, _ = mnx_cad.shaft_hub_pair(
            hub_dd_raw,
            (dd_origin, "+z"),
            (3.0, 13.0),
            5.0,
            drive="double_d",
            flat_across=3.0,
            fit_clr=0.15,
            hub_part_key="hub_dd",
            shaft_part_key="shaft_dd",
            joint_id="drive_dd",
        )

        ss_origin = (20.0, 60.0, 0.0)
        shaft_ss = cad._make_d_shaft_solid(5.0, 16.0, drive="single_d", flat_across_mm=4.5).moved(Pos(*ss_origin))
        hub_ss_raw = Cylinder(radius=8.0, height=10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(
            Pos(ss_origin[0], ss_origin[1], 3.0)
        )
        hub_ss, j_ss, callouts_ss = mnx_cad.shaft_hub_pair(
            hub_ss_raw,
            (ss_origin, "+z"),
            (3.0, 13.0),
            5.0,
            drive="set_screw_flat",
            flat_across=4.5,
            set_screw_size="M3",
            fit_clr=0.15,
            hub_part_key="hub_ss",
            shaft_part_key="shaft_ss",
            joint_id="drive_ss",
        )

        entries = [
            mnx_cad.PartEntry(key="lower_case", solid=lower_case, role="manufactured", process="fdm", material_category="thermoplastic"),
            mnx_cad.PartEntry(key="upper_case", solid=upper_case, role="manufactured", process="fdm", material_category="thermoplastic"),
            mnx_cad.PartEntry(key="top_bracket", solid=fast_res.part_through, role="manufactured", process="cnc_mill", material_category="aluminum"),
            mnx_cad.PartEntry(key="bot_block", solid=fast_res.part_target, role="manufactured", process="cnc_mill", material_category="aluminum", hole_callouts=fast_res.hole_callouts),
            mnx_cad.PartEntry(key="m3_bolt", solid=fast_res.hw_solid, role="cots", process=None, material_category="steel"),
            mnx_cad.PartEntry(key="brg_housing", solid=brg_float.housing_part, role="manufactured", process="cnc_mill", material_category="aluminum", hole_callouts=brg_loc.hole_callouts + brg_float.hole_callouts),
            mnx_cad.PartEntry(key="main_shaft", solid=brg_float.shaft_part, role="manufactured", process="cnc_turn", material_category="steel"),
            mnx_cad.PartEntry(key="brg_608_loc", solid=brg_loc.brg_solid, role="cots", process=None, material_category="steel"),
            mnx_cad.PartEntry(key="brg_608_float", solid=brg_float.brg_solid, role="cots", process=None, material_category="steel"),
            mnx_cad.PartEntry(key="shaft_dd", solid=shaft_dd, role="cots", process=None, material_category="steel"),
            mnx_cad.PartEntry(key="hub_dd", solid=hub_dd, role="manufactured", process="fdm", material_category="thermoplastic"),
            mnx_cad.PartEntry(key="shaft_ss", solid=shaft_ss, role="cots", process=None, material_category="steel"),
            mnx_cad.PartEntry(key="hub_ss", solid=hub_ss, role="manufactured", process="fdm", material_category="thermoplastic", hole_callouts=callouts_ss),
        ]

        def _jsonable(val: Any) -> Any:
            if isinstance(val, dict) or hasattr(val, "items"):
                return {k: _jsonable(v) for k, v in val.items()}
            if isinstance(val, (tuple, list)):
                return [_jsonable(v) for v in val]
            return val

        def _ko_to_dict(ko: mnx_cad.Keepout) -> Dict[str, Any]:
            doc: Dict[str, Any] = {
                "id": ko.id,
                "kind": ko.kind,
                "exclude_parts": list(ko.exclude_parts),
            }
            if ko.parent_part is not None:
                doc["parent_part"] = ko.parent_part
            doc.update(_jsonable(ko.spec))
            return doc

        def _joint_to_dict(j: mnx_cad.JointEntry) -> Dict[str, Any]:
            doc: Dict[str, Any] = {
                "id": j.id,
                "parent": j.parent,
                "child": j.child,
                "kind": j.kind,
                "origin_mm": list(j.origin_mm),
            }
            if j.axis is not None:
                doc["axis"] = list(j.axis)
            if j.range_deg is not None:
                doc["range_deg"] = list(j.range_deg)
            if j.drive_lock is not None:
                doc["drive_lock"] = j.drive_lock
            if j.shaft_id is not None:
                doc["shaft_id"] = j.shaft_id
            if j.bearing_role is not None:
                doc["bearing_role"] = j.bearing_role
            if j.bearing_support is not None:
                doc["bearing_support"] = j.bearing_support
            if j.set_screw_origin_mm is not None:
                doc["set_screw_origin_mm"] = list(j.set_screw_origin_mm)
                doc["set_screw_axis"] = list(j.set_screw_axis)
                doc["flat_origin_mm"] = list(j.flat_origin_mm)
                doc["flat_normal"] = list(j.flat_normal)
            return doc

        with tempfile.TemporaryDirectory() as tmp:
            export_dir = Path(tmp) / "export"
            audit_out = Path(tmp) / "audit_out"
            mnx_cad.export_pro_formats(entries, export_dir, formats=("step",), version="v01")
            asm_step = export_dir / "mfg" / "step" / "assembly_v01.step"
            self.assertTrue(asm_step.is_file())

            manifest_doc: Dict[str, Any] = {
                "schema_version": 1,
                "version": "v01",
                "resting_plane_z": 0.0,
                "envelope_mm": {"x": 220.0, "y": 220.0, "z": 220.0},
                "parts": {
                    e.key: (
                        {"role": e.role, "process": e.process, "material_category": e.material_category}
                        if e.role == "manufactured"
                        else {"role": e.role, "material_category": e.material_category}
                    )
                    for e in entries
                },
                "keepouts": [_ko_to_dict(io_res.plug_keepout), _ko_to_dict(fast_res.tool_keepout)],
                "joints": [
                    _joint_to_dict(brg_loc.joint_entry),
                    _joint_to_dict(brg_float.joint_entry),
                    _joint_to_dict(j_dd),
                    _joint_to_dict(j_ss),
                ],
                "fasteners": [_jsonable(fast_res.fastener_meta)],
                "external_interfaces": [_jsonable(io_res.interface_meta)],
            }
            manifest_path = Path(tmp) / "audit_manifest.json"
            manifest_path.write_text(json.dumps(manifest_doc, indent=2), encoding="utf-8")

            checks_core.register_core_checkers()
            register_pro_checkers()
            target_ids = ("K0", "K1", "K2", "K2-io", "K3", "K8", "K9-rot")
            selected = [checks_report.get_checker(cid) for cid in target_ids]
            audit_target = audit_run.detect_target(asm_step, manifest=manifest_path)
            report = audit_run.run_audit(audit_target, selected, audit_out, tier="pro", use_chromium=False)

            blockers = [f for f in report["findings"] if f["severity"] == "blocker"]
            unverified = [f for f in report["findings"] if f["severity"] == "unverified"]
            self.assertEqual(blockers, [], f"Unexpected blocker findings: {json.dumps(blockers, indent=2)}")
            self.assertEqual(unverified, [], f"Unexpected unverified findings: {json.dumps(unverified, indent=2)}")
            self.assertEqual(report["summary"]["blocker"], 0)
            self.assertEqual(report["summary"]["unverified"], 0)
            for cid in target_ids:
                self.assertIn(cid, report["evaluated_checks"])


class TestCadDelegationIntegrity(unittest.TestCase):
    def test_cad_suite_delegates_to_venv(self) -> None:
        CAD.assert_delegates(self, (TestCadCoreBrep,), min_tc_tests=15)


if __name__ == "__main__":
    main((TestCadCoreBrep,))
