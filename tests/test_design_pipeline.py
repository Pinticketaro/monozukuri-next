#!/usr/bin/env python3
from __future__ import annotations

import csv
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "monozukuri-next"
PLUGIN_PYTHON_DIR = PLUGIN_ROOT / "python"
DESIGN_SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "monozukuri-next-design" / "scripts"
AUDIT_SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "monozukuri-next-audit" / "scripts"

if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

import mnx_pro
import test_manifests as repo_gate
from cad_delegation import CadDelegation, clean_env, main
from mnx_core import audit_manifest as am
from mnx_core import pipeline as pl
from mnx_core import section_render as sr
from mnx_core.cad import AssemblyResult, JointEntry, Keepout, PartEntry
from mnx_core.library_store import COUPON_CSV_HEADERS
from mnx_core.params_dag import validate_params_doc

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    from build123d import Align, Box, Compound, Cylinder, Location, Pos, export_step


def _png_size(path: Path) -> Tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"not a PNG: {path}"
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def _check_no_forbidden_comments(py_path: Path) -> List[str]:
    return repo_gate.check_python_comments([py_path])


class HostPipelineTests(unittest.TestCase):
    def test_tc01_scaffold_project_normal_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ("fdm_ja", dict(title="Test Enclosure", tier=2, processes=["fdm"], lang="ja", init_git=False)),
                ("laser_en", dict(title="Laser Frame", tier=1, processes=["laser"], lang="en", init_git=False)),
                ("cnc_git", dict(title="CNC Block", tier=2, processes=["cnc_mill"], lang="en", init_git=True)),
                ("sheet_git", dict(title="Sheet Bracket", tier=2, processes=["sheet_metal"], lang="ja", init_git=True)),
            ]
            for name, kwargs in cases:
                with self.subTest(case=name):
                    dest = root / name
                    res = pl.scaffold_project(dest, **kwargs)
                    self.assertEqual(res.version, "v01")
                    self.assertEqual(res.git_initialized, kwargs["init_git"])
                    for rel in (
                        "project.json", "params/v01.json", "design/spec_v01.json", "model.py",
                        "refs/sources.md", "measurements/coupons.csv", "docs/decisions.md", ".gitignore",
                    ):
                        self.assertTrue((dest / rel).is_file(), f"missing {rel}")
                    params_doc = json.loads((dest / "params/v01.json").read_text(encoding="utf-8"))
                    self.assertEqual(validate_params_doc(params_doc, expected_version="v01"), [])
                    fab = params_doc["fab"]
                    proc = kwargs["processes"][0]
                    if proc == "fdm":
                        for k in ("bed_x", "bed_y", "bed_z", "clr_fit", "nozzle_d", "layer_h", "insert_hole_m3"):
                            self.assertIn(k, fab)
                    elif proc == "laser":
                        for k in ("laser_x", "laser_y", "kerf_mm", "slot_fit_mm", "sheet_t"):
                            self.assertIn(k, fab)
                    elif proc == "cnc_mill":
                        for k in ("envelope_x", "envelope_y", "envelope_z", "clr_fit", "cnc_min_tool_r"):
                            self.assertIn(k, fab)
                    elif proc == "sheet_metal":
                        for k in ("envelope_x", "envelope_y", "envelope_z", "sheet_t", "bend_r_min", "k_factor"):
                            self.assertIn(k, fab)

                    csv_lines = (dest / "measurements/coupons.csv").read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(csv_lines), 1)
                    self.assertEqual(csv_lines[0], ",".join(COUPON_CSV_HEADERS))

                    self.assertEqual(_check_no_forbidden_comments(dest / "model.py"), [])
                    ai_errs = repo_gate.check_ai_words([dest / "docs/decisions.md", dest / "refs/sources.md"])
                    self.assertEqual(ai_errs, [], ai_errs)

                    if kwargs["init_git"]:
                        self.assertTrue((dest / ".git").is_dir())
                    else:
                        self.assertFalse((dest / ".git").exists())

    def test_tc02_scaffold_project_error_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nonempty = root / "existing"
            nonempty.mkdir()
            sentinel = nonempty / "keep.txt"
            sentinel.write_text("precious", encoding="utf-8")
            with self.assertRaises(pl.PipelineValidationError):
                pl.scaffold_project(nonempty, title="Proj", tier=1, processes=["fdm"], overwrite=False)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "precious")

            with self.assertRaises(pl.PipelineValidationError):
                pl.scaffold_project(root / "bad_proc", title="Proj", tier=1, processes=["injection"])

            legacy_path = Path.home() / ".monozukuri" / "test_proj_should_fail"
            with self.assertRaises(pl.PipelineValidationError):
                pl.scaffold_project(legacy_path, title="Proj", tier=1, processes=["fdm"])

            with self.assertRaises(pl.PipelineValidationError):
                pl.scaffold_project(root / "bad_slug", title="Proj", tier=1, processes=["fdm"], slug="con")

    def test_review_repro_scaffold_overwrite_preserves_coupons_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "proj_preserve"
            pl.scaffold_project(dest, title="Preserve Test", tier=1, processes=["fdm"])
            csv_path = dest / "measurements" / "coupons.csv"
            measured_row = "c01,machines,prusa_mk4,clr_fit,mm,0.19,0.20,0.21,0.20,caliper,PLA 0.2mm,2026-12-21\n"
            original_bytes = csv_path.read_bytes() + measured_row.encode("utf-8")
            csv_path.write_bytes(original_bytes)
            pl.scaffold_project(dest, title="Preserve Test 2", tier=2, processes=["fdm"], overwrite=True)
            self.assertEqual(csv_path.read_bytes(), original_bytes)


@CAD.case
class CadPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        mnx_pro.register_pro_pipeline_hooks()

    def test_tc03_zero_touch_scaffold_builds_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for proc in ("fdm", "laser"):
                with self.subTest(process=proc):
                    proj = root / f"proj_{proc}"
                    pl.scaffold_project(proj, title=f"Zero Touch {proc}", tier=2, processes=[proc], lang="en")
                    res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
                    self.assertTrue(res.gate_passed, res.summary)
                    self.assertEqual(res.summary["blocker"], 0, res.summary)
                    rep = json.loads(res.report_path.read_text(encoding="utf-8"))
                    unverified_ids = {f["id"] for f in rep["findings"] if f["severity"] == "unverified"}
                    self.assertNotIn("K8-envelope", unverified_ids, rep["findings"])
                    self.assertTrue(unverified_ids <= {"K2", "K2-io", "K3"}, unverified_ids)
                    out_dir = proj / "out" / "v01"
                    self.assertTrue((out_dir / "model.glb").is_file())
                    self.assertTrue((out_dir / "checks_report.json").is_file())
                    self.assertTrue((out_dir / "mfg" / "step" / "assembly_v01.step").is_file())
                    self.assertTrue((out_dir / "views" / "preview.svg").is_file())
                    self.assertTrue((out_dir / "views" / "plan.svg").is_file())
                    self.assertTrue((proj / "docs" / "bom.csv").is_file())
                    self.assertTrue((proj / "docs" / "assembly.md").is_file())
                    if proc == "fdm":
                        self.assertTrue((out_dir / "mfg" / "print" / "base.3mf").is_file())
                    else:
                        self.assertTrue((out_dir / "mfg" / "cut2d" / "base.svg").is_file())
                        self.assertTrue((out_dir / "mfg" / "cut2d" / "base.dxf").is_file())

    def test_tc04_free_tier_in_memory_brep_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "free_proj"
            pl.scaffold_project(proj, title="Free Two Parts", tier=2, processes=["fdm"])
            model_ok = (
                "from build123d import Align, Box, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "def build_project(prm):\n"
                "    P = prm.P\n"
                "    skel = build_skeleton(w=P.body_w)\n"
                "    a = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    b = Box(30.0, 30.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 10.0))\n"
                "    return AssemblyResult(skeleton=skel, parts=(\n"
                "        PartEntry('part_a', a, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
                "        PartEntry('part_b', b, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
                "    ))\n"
            )
            (proj / "model.py").write_text(model_ok, encoding="utf-8")
            res_ok = pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertEqual(res_ok.tier_evaluated, "free")
            self.assertTrue(res_ok.gate_passed)
            self.assertFalse((proj / "out/v01/mfg/step").exists())
            rep_ok = json.loads(res_ok.report_path.read_text(encoding="utf-8"))
            unverified_ids = {f["id"] for f in rep_ok["findings"] if f["severity"] == "unverified"}
            self.assertFalse(unverified_ids & {"K1", "K7", "K8", "K9-graph", "K10-hole"})
            for f in rep_ok["findings"]:
                if f["severity"] == "unverified":
                    self.assertEqual(f["measured"]["reason"], "pro_tier_required")

            model_bad = model_ok.replace("Pos(0, 0, 10.0)", "Pos(0, 0, 5.0)")
            (proj / "model.py").write_text(model_bad, encoding="utf-8")
            old_hook = pl._PRO_EXPORT_HOOK
            try:
                pl._PRO_EXPORT_HOOK = None
                res_bad = pl.build_project_version(proj, "v01", tier="auto", use_chromium=False)
            finally:
                pl._PRO_EXPORT_HOOK = old_hook
            self.assertEqual(res_bad.tier_evaluated, "free")
            self.assertFalse(res_bad.gate_passed)
            self.assertFalse((proj / "out/v01/mfg/step").exists())
            rep_bad = json.loads(res_bad.report_path.read_text(encoding="utf-8"))
            k1_findings = [f for f in rep_bad["findings"] if f["id"] == "K1" and f["severity"] == "blocker"]
            self.assertTrue(k1_findings)
            self.assertTrue(k1_findings[0]["auto_section"].startswith("views/section_K1_"))
            self.assertTrue((proj / "out/v01" / k1_findings[0]["auto_section"]).is_file())

    def test_tc05_pro_tier_and_standalone_run_audit_exact_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "pro_enclosure"
            pl.scaffold_project(proj, title="Split Enclosure", tier=2, processes=["fdm"])
            spec = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec["datums"]["root"] = "case_bottom"
            spec["assembly_sequence"] = [
                {"step": 1, "part": "case_bottom", "insert_dir": [0, 0, 0]},
                {"step": 2, "part": "case_top", "insert_dir": [0, 0, -1], "fastener_ids": ["f_lid"], "service_cover": True},
            ]
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            model_code = (
                "from build123d import Align, Box, Location, Plane, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton, fastener_pair, io_cutout_pair, lip_groove_pair\n"
                "def build_project(prm):\n"
                "    P = prm.P\n"
                "    skel = build_skeleton(w=P.body_w, d=P.body_d)\n"
                "    outer_b = Box(60.0, 44.0, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    inner_b = Box(48.0, 32.0, 12.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 3.0))\n"
                "    bottom = outer_b - inner_b\n"
                "    outer_t = Box(60.0, 44.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 14.0))\n"
                "    inner_t = Box(48.0, 32.0, 8.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 13.0))\n"
                "    top = outer_t - inner_t\n"
                "    bottom, top = lip_groove_pair(bottom, top, split_plane=Location((0, 0, 14.0)), lip_h=1.6, lip_w=1.6, clr_fit=P.clr_fit, clr_z=0.2)\n"
                "    fp_res = fastener_pair(top, bottom, Location((27.0, 0.0, 24.0), (0, 180, 0)), 'M3', 12.0, "
                "        through_thickness_mm=10.0, target_kind='insert', recess='counterbore', fab=P, "
                "        fastener_id='f_lid', fastener_part_key='m3_lid', target_part_key='case_bottom', through_part_key='case_top', "
                "        target_material_category='thermoplastic', resting_plane_z=0.0)\n"
                "    top, bottom = fp_res.part_through, fp_res.part_target\n"
                "    io_loc = Plane(origin=(0.0, -16.0, 8.0), x_dir=(1, 0, 0), z_dir=(0, -1, 0)).location\n"
                "    io_res = io_cutout_pair(bottom, io_loc, 'usb_c', max_wall_recess_mm=8.0, "
                "        interface_id='usb_main', panel_part_key='case_bottom')\n"
                "    bottom = io_res.panel_part\n"
                "    return AssemblyResult(\n"
                "        skeleton=skel,\n"
                "        parts=(\n"
                "            PartEntry('case_bottom', bottom, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
                "            PartEntry('case_top', top, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, -1)),\n"
                "            PartEntry('m3_lid', fp_res.hw_solid, role='cots', material_category='steel'),\n"
                "        ),\n"
                "        keepouts=(fp_res.tool_keepout, io_res.plug_keepout),\n"
                "        fasteners=(fp_res.fastener_meta,),\n"
                "        external_interfaces=(io_res.interface_meta,),\n"
                "    )\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")
            res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep = json.loads(res.report_path.read_text(encoding="utf-8"))
            self.assertTrue(res.gate_passed, rep["findings"])
            self.assertEqual(res.summary["blocker"], 0, rep["findings"])
            self.assertEqual(res.summary["unverified"], 0, rep["findings"])
            merged = json.loads(res.audit_manifest_path.read_text(encoding="utf-8"))
            for p_cfg in merged["parts"].values():
                self.assertIn("is_pcb", p_cfg)
                self.assertFalse(p_cfg["is_pcb"])

            audit_out = Path(tmp) / "standalone_audit_out"
            proc = subprocess.run(
                [sys.executable, str(AUDIT_SCRIPTS_DIR / "run_audit.py"), str(proj),
                 "--version", "v01", "--out", str(audit_out), "--tier", "pro", "--no-chromium", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            standalone_rep = json.loads(proc.stdout)
            self.assertEqual(standalone_rep["summary"], rep["summary"])

    def test_tc06_merge_native_audit_manifest_normalization_and_conflicts(self) -> None:
        box = Box(20.0, 20.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        part_a = PartEntry("base", box, role="manufactured", process="fdm", material_category="thermoplastic", print_up=(0.0, 0.0, 1.0))
        part_b = PartEntry("rotor", box.moved(Pos(0, 0, 15.0)), role="manufactured", process="fdm", material_category="thermoplastic")
        joint = JointEntry(
            id="j_main",
            parent="base",
            child="rotor",
            kind="revolute",
            origin_mm=(10.0 + 1e-16, 0.0, 5.0),
            axis=(1.0, 0.0, 0.0),
            range_deg=(0.0, 360.0),
            moving_parts=(),
            metadata={"is_motorized": True, "extra_debug": "drop_me"},
        )
        iface = {"id": "usb1", "part": "base", "kind": "usb_c", "direction": (0.0, 1.0, 0.0), "tongue_depth_mm": 2.5}
        asm = AssemblyResult(skeleton=None, parts=(part_a, part_b), joints=(joint,), external_interfaces=(iface,))
        project_doc = {"schema_version": 1, "title": "T", "slug": "t", "tier": 2, "default_lang": "en", "expertise": "standard", "processes": ["fdm"], "target_suppliers": []}
        params_doc = {"schema_version": 1, "version": "v01", "parents": [], "fab": {"bed_x": {"value": 200.0, "unit": "mm", "status": "initial", "basis": "b", "label": "x"}, "bed_y": {"value": 200.0, "unit": "mm", "status": "initial", "basis": "b", "label": "y"}, "bed_z": {"value": 200.0, "unit": "mm", "status": "initial", "basis": "b", "label": "z"}}, "params": {}}
        spec_doc = {
            "tier": 2,
            "datums": {"root": "base"},
            "flows": {"signal_and_io": {"external_interfaces": [{"id": "usb1", "part": "base", "dir": [0, 1, 0]}]}},
            "joints_and_drives": [{"id": "j_main", "parent": "base", "child": "rotor", "kind": "revolute", "origin_mm": [10.0, 0.0, 5.0], "axis": "x", "is_motorized": True}],
        }
        merged = pl.merge_native_audit_manifest(project_doc, params_doc, spec_doc, asm)
        self.assertEqual(am.validate_audit_manifest(merged), [])
        j_out = merged["joints"][0]
        self.assertNotIn("metadata", j_out)
        self.assertNotIn("moving_parts", j_out)
        self.assertTrue(j_out["is_motorized"])
        ctx = am.build_audit_context_from_manifest(merged)
        self.assertEqual(ctx.joints[0].moving_parts, ("rotor",))
        self.assertEqual(merged["external_interfaces"][0]["kind"], "usb_c")
        self.assertEqual(merged["external_interfaces"][0]["tongue_depth_mm"], 2.5)

        conflict_spec = {**spec_doc, "joints_and_drives": [{**spec_doc["joints_and_drives"][0], "origin_mm": [15.0, 0.0, 5.0]}]}
        with self.assertRaises(pl.PipelineValidationError):
            pl.merge_native_audit_manifest(project_doc, params_doc, conflict_spec, asm)

        ghost_spec = {**spec_doc, "parts": {"ghost_part": {"is_pcb": False}}}
        with self.assertRaises(pl.PipelineValidationError):
            pl.merge_native_audit_manifest(project_doc, params_doc, ghost_spec, asm)

        bad_flag_part = PartEntry("base", box, role="manufactured", process="fdm", audit_flags={"unknown_typo_flag": True})
        bad_asm = AssemblyResult(skeleton=None, parts=(bad_flag_part,))
        with self.assertRaises(pl.PipelineValidationError):
            pl.merge_native_audit_manifest(project_doc, params_doc, spec_doc, bad_asm)

    def test_tc07_resting_plane_z_default_detects_k3_protrusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "protrusion_proj"
            pl.scaffold_project(proj, title="Protrusion Test", tier=2, processes=["fdm"])
            spec = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec["datums"].pop("resting_plane_z", None)
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            model_code = (
                "from build123d import Align, Box, Location, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton, fastener_pair\n"
                "def build_project(prm):\n"
                "    P = prm.P\n"
                "    skel = build_skeleton(w=P.body_w)\n"
                "    a = Box(40.0, 40.0, 4.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    b = Box(40.0, 40.0, 12.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 4.0))\n"
                "    fp = fastener_pair(a, b, Location((0, 0, 0), (0, 0, 0)), 'M3', 12.0, "
                "        through_thickness_mm=4.0, target_kind='insert', recess='none', fab=P, "
                "        fastener_id='f_bot', fastener_part_key='m3_bot', target_part_key='upper', through_part_key='lower', "
                "        target_material_category='thermoplastic', resting_plane_z=None)\n"
                "    return AssemblyResult(skeleton=skel, parts=(\n"
                "        PartEntry('lower', fp.part_through, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('upper', fp.part_target, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('m3_bot', fp.hw_solid, role='cots', material_category='steel'),\n"
                "    ), fasteners=(fp.fastener_meta,))\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")
            res1 = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep1 = json.loads(res1.report_path.read_text(encoding="utf-8"))
            k3_pro = [f for f in rep1["findings"] if f["id"] == "K3-protrusion" and f["severity"] == "blocker"]
            self.assertTrue(k3_pro, rep1["findings"])

            spec["datums"]["resting_plane_z"] = None
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            res2 = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep2 = json.loads(res2.report_path.read_text(encoding="utf-8"))
            k3_pro2 = [f for f in rep2["findings"] if f["id"] == "K3-protrusion" and f["severity"] == "blocker"]
            self.assertEqual(k3_pro2, [], rep2["findings"])

    def test_tc08_import_cots_step_modes_and_pcb_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "pcb_proj"
            pl.scaffold_project(proj, title="PCB Test", tier=2, processes=["fdm"])
            refs_dir = proj / "refs"
            refs_dir.mkdir(exist_ok=True)

            board = Box(40.0, 30.0, 1.6, align=(Align.CENTER, Align.CENTER, Align.MIN))
            smd1 = Box(4.0, 4.0, 1.2, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(-10, -5, 2.0))
            smd2 = Box(4.0, 4.0, 1.2, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 5, 2.0))
            smd3 = Box(4.0, 4.0, 1.2, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(10, -5, 2.0))
            conn = Box(8.0, 6.0, 8.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(14, 0, 2.0))
            step_path = refs_dir / "board.step"
            export_step(Compound(children=[board, smd1, smd2, smd3, conn]), str(step_path))

            imp = pl.import_cots_step(
                "refs/board.step", part_key="main_pcb", project_root=proj,
                loc=Pos(0, 0, 6.0), mode="largest_solid", exclude_parts=("m3_pcb_screw",),
            )
            self.assertEqual(imp.source_solid_count, 5)
            self.assertEqual(len(imp.solid.solids()), 1)
            self.assertAlmostEqual(imp.solid.volume, 40.0 * 30.0 * 1.6, delta=1.0)
            self.assertEqual(imp.envelope_keepout.kind, "cots_max")
            self.assertEqual(imp.envelope_keepout.exclude_parts, ("main_pcb", "m3_pcb_screw"))
            origin = imp.envelope_keepout.spec["origin_mm"]
            expected_center = [
                (imp.aabb_min_mm[i] + imp.aabb_max_mm[i]) / 2.0 for i in range(3)
            ]
            for a, b in zip(origin, expected_center):
                self.assertAlmostEqual(a, b, places=5)

            imp_aabb = pl.import_cots_step(step_path, part_key="main_pcb", project_root=proj, mode="aabb")
            self.assertEqual(len(imp_aabb.solid.solids()), 1)

            with self.assertRaises(pl.PipelineGeometryError):
                pl.import_cots_step(step_path, part_key="main_pcb", project_root=proj, mode="fuse")

            touch_step = refs_dir / "touch.step"
            b1 = Box(10.0, 10.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
            b2 = Box(10.0, 10.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(5.0, 0, 0))
            export_step(Compound(children=[b1, b2]), str(touch_step))
            imp_fuse = pl.import_cots_step(touch_step, part_key="fused_mod", project_root=proj, mode="fuse")
            self.assertEqual(len(imp_fuse.solid.solids()), 1)

            model_code = (
                "from build123d import Align, Box, Cylinder, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "from mnx_core.pipeline import import_cots_step\n"
                "def build_project(prm):\n"
                "    skel = build_skeleton(z_pcb=6.0)\n"
                "    pcb_imp = import_cots_step('refs/board.step', part_key='main_pcb', loc=Pos(0, 0, 6.0), mode='largest_solid', exclude_parts=('m3_pcb_screw',))\n"
                "    base = Box(50.0, 40.0, 2.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    screw = Cylinder(1.5, 5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(-14, 0, 7.6))\n"
                "    lid_hit = Box(10.0, 10.0, 4.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(14, 0, 13.0))\n"
                "    return AssemblyResult(\n"
                "        skeleton=skel,\n"
                "        parts=(\n"
                "            PartEntry('base', base, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "            PartEntry('main_pcb', pcb_imp.solid, role='cots', material_category='other', audit_flags={'is_pcb': True, 'board_bottom_normal': [0, 0, -1], 'tht_lead_mm': 1.5}),\n"
                "            PartEntry('m3_pcb_screw', screw, role='cots', material_category='steel', audit_flags={'is_fastener': True}),\n"
                "            PartEntry('lid_hit', lid_hit, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        ),\n"
                "        keepouts=(pcb_imp.envelope_keepout,),\n"
                "    )\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")
            res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep = json.loads(res.report_path.read_text(encoding="utf-8"))
            k2_parts = [set(f["parts"]) for f in rep["findings"] if f["id"].startswith("K2") and f["severity"] == "blocker"]
            self.assertTrue(any("lid_hit" in p for p in k2_parts), rep["findings"])
            self.assertFalse(any("m3_pcb_screw" in p for p in k2_parts), rep["findings"])
            k6_blockers = [f for f in rep["findings"] if f["id"].startswith("K6") and f["severity"] == "blocker"]
            self.assertEqual(k6_blockers, [], rep["findings"])

    def test_tc09_import_cots_step_active_project_root_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.step"
            export_step(Box(10.0, 10.0, 10.0), str(outside))
            proj = root / "proj"
            pl.scaffold_project(proj, title="Boundary Test", tier=1, processes=["fdm"])
            symlink_step = proj / "refs" / "escape.step"
            symlink_step.symlink_to(outside)

            for label, expr in (
                ("symlink", "'refs/escape.step'"),
                ("parent_rel", "'../outside.step'"),
                ("legacy_home", "str(Path.home() / '.monozukuri' / 'foo.step')"),
            ):
                with self.subTest(case=label):
                    model_code = (
                        "from pathlib import Path\n"
                        "from mnx_core.pipeline import import_cots_step\n"
                        "def build_project(prm):\n"
                        f"    import_cots_step({expr}, part_key='pcb')\n"
                        "    return {}\n"
                    )
                    (proj / "model.py").write_text(model_code, encoding="utf-8")
                    with self.assertRaises(pl.PipelineValidationError):
                        pl.build_project_version(proj, "v01", tier="free", use_chromium=False)

    def test_tc10_fdm_bridge_counterbore_end_to_end(self) -> None:
        from mnx_core.synth import size_fastener_and_beam

        synth_res = size_fastener_and_beam({
            "fasteners": [{
                "id": "f_bridge",
                "thread": "M3",
                "head": "socket",
                "recess": "bridge_counterbore",
                "bridge_layer_height_mm": 0.20,
                "through_parts_mm": [6.0],
                "target_kind": "insert",
                "blind_hole_depth_mm": 7.5,
            }]
        })
        self.assertTrue(synth_res["gate_passed"], synth_res["findings"])
        selected_len = synth_res["core_results"]["fastener_beam"]["fasteners"][0]["selected_length_mm"]
        self.assertIsNotNone(selected_len)

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "bridge_proj"
            pl.scaffold_project(proj, title="Bridge CB Test", tier=2, processes=["fdm"])
            model_code = (
                "from build123d import Align, Box, Location, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton, fastener_pair\n"
                "def build_project(prm):\n"
                "    P = prm.P\n"
                "    skel = build_skeleton(w=P.body_w)\n"
                "    bottom = Box(30.0, 30.0, 12.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    top = Box(30.0, 30.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 12.0))\n"
                f"    fp = fastener_pair(top, bottom, Location((0, 0, 18.0), (0, 180, 0)), 'M3', {selected_len!r}, "
                "        through_thickness_mm=6.0, target_kind='insert', recess='bridge_counterbore', bridge_layer_height_mm=0.20, "
                "        fab=P, fastener_id='f_bridge', fastener_part_key='m3_bridge', target_part_key='bottom', through_part_key='top', "
                "        target_material_category='thermoplastic', resting_plane_z=0.0)\n"
                "    return AssemblyResult(skeleton=skel, parts=(\n"
                "        PartEntry('bottom', fp.part_target, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
                "        PartEntry('top', fp.part_through, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, -1)),\n"
                "        PartEntry('m3_bridge', fp.hw_solid, role='cots', material_category='steel'),\n"
                "    ), keepouts=(fp.tool_keepout,), fasteners=(fp.fastener_meta,))\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")
            res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep = json.loads(res.report_path.read_text(encoding="utf-8"))
            k1_k3 = [f for f in rep["findings"] if f["id"].startswith(("K1", "K3")) and f["severity"] == "blocker"]
            self.assertEqual(k1_k3, [], k1_k3)
            self.assertTrue((proj / "out/v01/mfg/print/top.3mf").is_file())
            import trimesh
            mesh = trimesh.load(str(proj / "out/v01/mfg/print/top.3mf"), force="mesh")
            self.assertAlmostEqual(float(mesh.bounds[0][2]), 0.0, delta=0.05)

    def test_tc11_model_execution_error_and_k7_cycle_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "err_proj"
            pl.scaffold_project(proj, title="Error Test", tier=1, processes=["fdm"])

            (proj / "model.py").write_text("def build_project(prm):\n    return 1 / 0\n", encoding="utf-8")
            with self.assertRaises(pl.PipelineExecutionError):
                pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertFalse((proj / "out/v01/mfg").exists())

            (proj / "model.py").write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(pl.PipelineExecutionError):
                pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertFalse((proj / "out/v01/mfg").exists())

            params_doc = json.loads((proj / "params/v01.json").read_text(encoding="utf-8"))
            params_doc["params"]["a"] = {"expr": "b + 1", "unit": "mm", "status": "calculated", "basis": "cycle", "label": "A"}
            params_doc["params"]["b"] = {"expr": "a + 1", "unit": "mm", "status": "calculated", "basis": "cycle", "label": "B"}
            (proj / "params/v01.json").write_text(json.dumps(params_doc, indent=2), encoding="utf-8")

            res = pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertFalse(res.gate_passed)
            rep = json.loads(res.report_path.read_text(encoding="utf-8"))
            k7_cyc = [f for f in rep["findings"] if f["id"] == "K7-cycle"]
            self.assertTrue(k7_cyc, rep["findings"])
            self.assertEqual(k7_cyc[0]["severity"], "blocker")
            self.assertEqual(k7_cyc[0]["resolution_mode"], "auto_repair")

            proc = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"), str(proj), "v01", "--tier", "free", "--no-chromium"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)

    def test_tc12_model_snapshot_sequential_builds_and_k7_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "seq_proj"
            pl.scaffold_project(proj, title="Seq Test", tier=1, processes=["fdm"])
            v1_params = json.loads((proj / "params/v01.json").read_text(encoding="utf-8"))
            v1_params["params"]["screw_len"] = {
                "value": 10.0, "unit": "mm", "status": "standard", "basis": "v01", "label": "Screw length",
                "depends": ["body_w"], "verified_with": {"body_w": 60.0},
            }
            (proj / "params/v01.json").write_text(json.dumps(v1_params, indent=2), encoding="utf-8")
            res1 = pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertTrue(res1.gate_passed)
            snap1 = (proj / "out/v01/model_snapshot.py").read_text(encoding="utf-8")

            v2_params = json.loads(json.dumps(v1_params))
            v2_params["version"] = "v02"
            v2_params["parents"] = ["v01"]
            v2_params["params"]["body_w"]["value"] = 80.0
            (proj / "params/v02.json").write_text(json.dumps(v2_params, indent=2), encoding="utf-8")
            spec2 = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec2["version"] = "v02"
            (proj / "design/spec_v02.json").write_text(json.dumps(spec2, indent=2), encoding="utf-8")

            new_model = (proj / "model.py").read_text(encoding="utf-8").replace("skel.body_h", "skel.body_h + 5.0")
            (proj / "model.py").write_text(new_model, encoding="utf-8")

            res2 = pl.build_project_version(proj, "v02", tier="free", use_chromium=False)
            self.assertFalse(res2.gate_passed)
            snap2 = (proj / "out/v02/model_snapshot.py").read_text(encoding="utf-8")
            self.assertNotEqual(snap1, snap2)
            self.assertIn("+ 5.0", snap2)
            scene2 = json.loads((proj / "out/v02/scene.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(scene2["parts"][0]["aabb_max_mm"][2], 25.0, delta=0.1)
            rep2 = json.loads(res2.report_path.read_text(encoding="utf-8"))
            self.assertTrue(any(f["id"] == "K7-stale" and f["severity"] == "blocker" for f in rep2["findings"]))

            v2_params["params"]["screw_len"]["verified_with"]["body_w"] = 80.0
            (proj / "params/v02.json").write_text(json.dumps(v2_params, indent=2), encoding="utf-8")
            res2_fixed = pl.build_project_version(proj, "v02", tier="free", use_chromium=False)
            self.assertTrue(res2_fixed.gate_passed)

    def test_tc13_views_preview_plan_and_kc_sections_coexist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "views_proj"
            pl.scaffold_project(proj, title="Views Test", tier=2, processes=["fdm"])
            spec = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec["kcs"] = [
                {"id": "kc_lid_gap", "kind": "clearance_range", "parts": ["case_bottom", "case_top"], "min_mm": 0.0, "max_mm": 1.0},
                {"id": "kc_window", "kind": "window_aperture", "parts": ["case_top", "display"], "max_mm": 1.0, "view_axis": "+z", "measure_axis": "+y"},
                {"id": "kc/a", "kind": "clearance_range", "parts": ["case_bottom", "display"], "min_mm": 0.0, "max_mm": 5.0},
            ]
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            model_code = (
                "from build123d import Align, Box, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "def build_project(prm):\n"
                "    skel = build_skeleton()\n"
                "    bottom = Box(50.0, 40.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    top = Box(50.0, 40.0, 4.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 10.2)) - Box(20.0, 14.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 9.0))\n"
                "    disp = Box(18.0, 12.0, 3.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 6.0))\n"
                "    return AssemblyResult(skeleton=skel, parts=(\n"
                "        PartEntry('case_bottom', bottom, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('case_top', top, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('display', disp, role='cots', material_category='other'),\n"
                "    ))\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")

            res_svg = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            views_dir = proj / "out/v01/views"
            for fname in ("preview.svg", "plan.svg", "section_kc_kc_lid_gap.svg", "section_kc_kc_window.svg", "section_kc_kc_a.svg"):
                self.assertTrue((views_dir / fname).is_file(), f"missing {fname}")
            plan_svg = (views_dir / "plan.svg").read_text(encoding="utf-8")
            self.assertIn('width="960" height="640"', plan_svg)
            win_svg = (views_dir / "section_kc_kc_window.svg").read_text(encoding="utf-8")
            self.assertIn('data-plane="YZ"', win_svg)

            if sr._chromium_ready(sr._browsers_dir()):
                res_png = pl.build_project_version(proj, "v01", tier="pro", use_chromium=True)
                self.assertTrue((views_dir / "preview.png").is_file())
                self.assertTrue((views_dir / "plan.png").is_file())
                self.assertEqual(_png_size(views_dir / "preview.png"), (640, 640))
                self.assertEqual(_png_size(views_dir / "plan.png"), (960, 640))
                self.assertTrue((views_dir / "section_kc_kc_window.png").is_file())
                self.assertTrue((views_dir / "section_kc_kc_a.png").is_file())

    def test_tc14_manifest_json_creation_and_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "manifest_proj"
            pl.scaffold_project(proj, title="Manifest Test", tier=2, processes=["fdm"])
            params_doc = json.loads((proj / "params/v01.json").read_text(encoding="utf-8"))
            params_doc["fab"]["clr_fit"]["critical_fit"] = True
            (proj / "params/v01.json").write_text(json.dumps(params_doc, indent=2), encoding="utf-8")

            res1 = pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            m_path = proj / "out/v01/manifest.json"
            m1 = json.loads(m_path.read_text(encoding="utf-8"))
            self.assertEqual(m1["gate_passed"], res1.gate_passed)
            self.assertEqual(m1["unverified_critical_fits"], ["clr_fit"])
            self.assertEqual(m1["questions"], [])

            m1["summary"] = "User reviewed initial fit"
            m1["questions"] = [{"id": "q1", "text": "Confirm wall thickness"}]
            m_path.write_text(json.dumps(m1, indent=2), encoding="utf-8")

            pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            m2 = json.loads(m_path.read_text(encoding="utf-8"))
            self.assertEqual(m2["summary"], "User reviewed initial fit")
            self.assertEqual(m2["questions"], [{"id": "q1", "text": "Confirm wall thickness"}])
            self.assertEqual(m2["unverified_critical_fits"], ["clr_fit"])

    def test_tc15_bom_csv_and_assembly_md_ja_terminology(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "bom_proj"
            pl.scaffold_project(proj, title="筐体テスト", tier=2, processes=["fdm"], lang="ja")
            spec = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec["datums"]["root"] = "case_bottom"
            spec["assembly_sequence"] = [
                {"step": 1, "part": "case_bottom", "insert_dir": [0, 0, 0]},
                {"step": 2, "part": "case_top", "insert_dir": [0, 0, -1], "service_cover": True},
            ]
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            model_code = (
                "from build123d import Align, Box, Cylinder, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "def build_project(prm):\n"
                "    skel = build_skeleton()\n"
                "    b = Box(40.0, 40.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    t = Box(40.0, 40.0, 6.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 10.0))\n"
                "    c1 = Box(10.0, 10.0, 5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(60, 0, 0))\n"
                "    c2 = Box(10.0, 10.0, 5.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(80, 0, 0))\n"
                "    bolt_bom = {'part_number': 'JIS B 1176 M3x10', 'source': 'catalog'}\n"
                "    bolts = tuple(\n"
                "        PartEntry(f'm3_bolt_{i}', Cylinder(1.5, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(100 + i * 5, 0, 0)), role='cots', material_category='steel', bom_spec=bolt_bom)\n"
                "        for i in range(1, 5)\n"
                "    )\n"
                "    return AssemblyResult(skeleton=skel, parts=(\n"
                "        PartEntry('case_bottom', b, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('case_top', t, role='manufactured', process='fdm', material_category='thermoplastic'),\n"
                "        PartEntry('bearing_a', c1, role='cots', material_category='steel', bom_spec={'part_number': '608ZZ'}),\n"
                "        PartEntry('bearing_b', c2, role='cots', material_category='steel', bom_spec={'part_number': '625ZZ'}),\n"
                "        *bolts,\n"
                "    ))\n"
            )
            (proj / "model.py").write_text(model_code, encoding="utf-8")
            pl.build_project_version(proj, "v01", tier="free", use_chromium=False)

            bom_path = proj / "docs/bom.csv"
            asm_path = proj / "docs/assembly.md"
            self.assertTrue(bom_path.is_file())
            self.assertTrue(asm_path.is_file())

            with open(bom_path, encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
            bolt_rows = [r for r in rows if "JIS B 1176 M3x10" in r["spec"]]
            self.assertEqual(len(bolt_rows), 1)
            self.assertEqual(int(bolt_rows[0]["quantity"]), 4)
            mfg_rows = [r for r in rows if r["role"] == "manufactured"]
            self.assertEqual(len(mfg_rows), 2)

            asm_text = asm_path.read_text(encoding="utf-8")
            self.assertIn("case_bottom", asm_text)
            self.assertIn("case_top", asm_text)
            self.assertEqual(repo_gate.check_ai_words([bom_path, asm_path]), [])

    def test_tc20_cli_exit_codes_and_pythonpath_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "cli_proj"
            decoy_root = root / "decoy_py"
            (decoy_root / "mnx_core").mkdir(parents=True)
            (decoy_root / "mnx_core" / "__init__.py").write_text("raise RuntimeError('decoy loaded')\n", encoding="utf-8")

            env_polluted = clean_env(PYTHONPATH=str(decoy_root))
            p_scaf = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "scaffold.py"),
                 "--dest", str(proj), "--title", "CLI Test", "--tier", "1", "--processes", "fdm", "--json"],
                capture_output=True, text=True, env=env_polluted, check=False,
            )
            self.assertEqual(p_scaf.returncode, 0, p_scaf.stderr + p_scaf.stdout)

            p_ok = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"),
                 str(proj), "v01", "--tier", "free", "--no-chromium", "--json"],
                capture_output=True, text=True, env=env_polluted, check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr + p_ok.stdout)

            (proj / "model.py").write_text(
                "from build123d import Align, Box, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "def build_project(prm):\n"
                "    a = Box(20, 20, 10, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    b = Box(20, 20, 10, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 2))\n"
                "    return AssemblyResult(skeleton=build_skeleton(), parts=(\n"
                "        PartEntry('a', a, role='manufactured', process='fdm'),\n"
                "        PartEntry('b', b, role='manufactured', process='fdm'),\n"
                "    ))\n",
                encoding="utf-8",
            )
            p_blk = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"),
                 str(proj), "v01", "--tier", "free", "--no-chromium"],
                capture_output=True, text=True, env=env_polluted, check=False,
            )
            self.assertEqual(p_blk.returncode, 3, p_blk.stderr + p_blk.stdout)
            self.assertTrue((proj / "out/v01/checks_report.json").is_file())

            (proj / "model.py").write_text("def build_project(:\n", encoding="utf-8")
            p_err = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"),
                 str(proj), "v01", "--tier", "free", "--no-chromium"],
                capture_output=True, text=True, env=env_polluted, check=False,
            )
            self.assertEqual(p_err.returncode, 1, p_err.stderr + p_err.stdout)

            p_arg = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"),
                 str(proj), "v01", "--bogus-flag"],
                capture_output=True, text=True, env=env_polluted, check=False,
            )
            self.assertEqual(p_arg.returncode, 2, p_arg.stderr + p_arg.stdout)

    def test_review_repro_detect_native_process_override_and_envelope(self) -> None:
        from mnx_core.audit_run import detect_target

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            laser_proj = root / "laser_proj"
            pl.scaffold_project(laser_proj, title="Laser Override", tier=1, processes=["laser"])
            pl.build_project_version(laser_proj, "v01", tier="pro", use_chromium=False)
            target_3d = detect_target(laser_proj, version="v01", process="fdm")
            self.assertEqual(target_3d.context.default_process, "fdm")
            self.assertEqual(target_3d.context.parts["base"].process, "fdm")
            self.assertIsNone(target_3d.context.envelope_mm)

            fdm_proj = root / "fdm_proj"
            pl.scaffold_project(fdm_proj, title="FDM Override", tier=1, processes=["fdm"])
            pl.build_project_version(fdm_proj, "v01", tier="pro", use_chromium=False)
            target_2d = detect_target(fdm_proj, version="v01", process="laser")
            self.assertEqual(target_2d.context.default_process, "laser")
            self.assertEqual(target_2d.context.parts["base"].process, "laser")

    def test_review_repro_merge_manifest_rejects_non_bool_is_pcb(self) -> None:
        box = Box(20.0, 20.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        project_doc = {"schema_version": 1, "title": "T", "slug": "t", "tier": 2, "default_lang": "en", "expertise": "standard", "processes": ["fdm"], "target_suppliers": []}
        params_doc = {"schema_version": 1, "version": "v01", "parents": [], "fab": {}, "params": {}}

        bad_part = PartEntry("base", box, role="manufactured", process="fdm", audit_flags={"is_pcb": "false"})
        with self.assertRaises(pl.PipelineValidationError):
            pl.merge_native_audit_manifest(project_doc, params_doc, None, AssemblyResult(skeleton=None, parts=(bad_part,)))

        ok_part = PartEntry("base", box, role="manufactured", process="fdm")
        bad_spec = {"tier": 2, "parts": {"base": {"is_pcb": "false"}}}
        with self.assertRaises(pl.PipelineValidationError):
            pl.merge_native_audit_manifest(project_doc, params_doc, bad_spec, AssemblyResult(skeleton=None, parts=(ok_part,)))

    def test_review_repro_kc_section_safe_id_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "kc_coll_proj"
            pl.scaffold_project(proj, title="KC Collision", tier=2, processes=["fdm"])
            spec = json.loads((proj / "design/spec_v01.json").read_text(encoding="utf-8"))
            spec["kcs"] = [
                {"id": "kc/a", "kind": "clearance_range", "parts": ["a", "b"], "min_mm": 0.0, "max_mm": 5.0},
                {"id": "kc:a", "kind": "clearance_range", "parts": ["a", "b"], "min_mm": 0.0, "max_mm": 5.0},
                {"id": "kc_a__2", "kind": "clearance_range", "parts": ["a", "b"], "min_mm": 0.0, "max_mm": 5.0},
            ]
            (proj / "design/spec_v01.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
            (proj / "model.py").write_text(
                "from build123d import Align, Box, Pos\n"
                "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
                "def build_project(prm):\n"
                "    a = Box(20, 20, 10, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
                "    b = Box(20, 20, 10, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, 11))\n"
                "    return AssemblyResult(skeleton=build_skeleton(), parts=(\n"
                "        PartEntry('a', a, role='manufactured', process='fdm'),\n"
                "        PartEntry('b', b, role='manufactured', process='fdm'),\n"
                "    ))\n",
                encoding="utf-8",
            )
            res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            kc_views = [v for v in res.view_files if "section_kc_" in v]
            self.assertEqual(len(kc_views), 3, kc_views)
            self.assertEqual(len(set(kc_views)), 3, kc_views)
            for rel in kc_views:
                self.assertTrue((proj / "out/v01" / rel).is_file(), rel)


class CadDelegationTests(unittest.TestCase):
    def test_cad_suite_delegates_to_venv(self) -> None:
        CAD.assert_delegates(self, (CadPipelineTests,), min_tc_tests=14)


if __name__ == "__main__":
    main((CadPipelineTests,))
