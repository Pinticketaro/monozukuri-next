#!/usr/bin/env python3
from __future__ import annotations

import ast
import csv
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from unittest import mock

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
from mnx_core import library_store
from mnx_core.cad import AssemblyResult, CadSafetyError, JointEntry, Keepout, PartEntry
from mnx_core.library_store import COUPON_CSV_HEADERS
from mnx_core.params_dag import LIBRARY_KINDS, validate_params_doc
from mnx_core.safe_expr import IDENTIFIER_RE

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


# 理由: テストピースと部分試作の STL は _export_coupon_mesh_pair の弦公差 0.02 mm で書き出すので、断面から測る穴径の許容差もこの値にする
STL_CHORD_TOL_MM = 0.02
DESIGN_SKILL_DIR = PLUGIN_ROOT / "skills" / "monozukuri-next-design"
WORKSPACE_CONTRACT_CHECK = REPO_ROOT.parent / "scripts" / "contract_check.py"
CORE_FORBIDDEN_IMPORTS = frozenset({"mnx_pro", "mnx_cad", "ezdxf"})
CLI_FORBIDDEN_IMPORTS = frozenset({"OCP", "build123d", "ezdxf", "manifold3d", "playwright", "shapely", "trimesh"})
NOW_ISO = "2026-12-20T09:00:00Z"

SPLIT_CASE_MODEL = (
    "from build123d import Align, Box, Pos\n"
    "from mnx_cad import AssemblyResult, PartEntry, build_skeleton\n"
    "def build_project(prm):\n"
    "    skel = build_skeleton(w=60.0, d=40.0, wall=3.0, floor=2.0, split_z=15.0, top_z=23.0)\n"
    "    inner_w, inner_d = skel.w - 2 * skel.wall, skel.d - 2 * skel.wall\n"
    "    bottom = Box(skel.w, skel.d, skel.split_z, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
    "    bottom = bottom - Box(inner_w, inner_d, skel.split_z, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.floor))\n"
    "    top = Box(skel.w, skel.d, skel.top_z - skel.split_z, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.split_z))\n"
    "    top = top - Box(inner_w, inner_d, skel.top_z - skel.split_z - skel.floor, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.split_z))\n"
    "    return AssemblyResult(skeleton=skel, parts=(\n"
    "        PartEntry('case_bottom', bottom, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
    "        PartEntry('case_top', top, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, -1)),\n"
    "    ))\n"
)

LASER_PANEL_MODEL = (
    "from build123d import Align, Box\n"
    "from mnx_cad import AssemblyResult, FlatPatternEntry, PartEntry, build_skeleton\n"
    "def build_project(prm):\n"
    "    P = prm.P\n"
    "    plate = Box(40.0, 30.0, P.sheet_t, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
    "    outline = ((-20.0, -15.0), (20.0, -15.0), (20.0, 15.0), (-20.0, 15.0), (-20.0, -15.0))\n"
    "    return AssemblyResult(skeleton=build_skeleton(), parts=(\n"
    "        PartEntry('panel', plate, role='manufactured', process='laser', material_category='thermoplastic'{laser_safe}),\n"
    "    ), flat_patterns=(\n"
    "        FlatPatternEntry(part_key='panel', process='laser', outer_wires=(outline,), inner_wires=(), thickness_mm=P.sheet_t),\n"
    "    ))\n"
)

E2E_SYNTH_REQUEST = {
    "fasteners": [
        {"id": "f_lid", "thread": "M3", "head": "socket", "recess": "bridge_counterbore",
         "bridge_layer_height_mm": 0.20, "through_parts_mm": [10.0], "target_kind": "insert",
         "blind_hole_depth_mm": 7.5},
        {"id": "f_pcb", "thread": "M3", "head": "socket", "recess": "none",
         "through_parts_mm": [1.6, 2.0], "target_kind": "insert", "blind_hole_depth_mm": 7.5},
    ]
}

E2E_ENCLOSURE_MODEL = (
    "from build123d import Align, Box, Cylinder, Location, Plane, Pos\n"
    "from mnx_cad import (\n"
    "    AssemblyResult, Keepout, PartEntry, build_skeleton, fastener_pair, import_cots_step, io_cutout_pair,\n"
    "    lip_groove_pair,\n"
    ")\n"
    "\n"
    "\n"
    "def installed_before(ko, later_part):\n"
    "    excl = (*ko.exclude_parts, later_part)\n"
    "    return Keepout(id=ko.id, kind=ko.kind, parent_part=ko.parent_part, exclude_parts=excl, solid=ko.solid,\n"
    "                   spec={**dict(ko.spec), 'exclude_parts': list(excl)})\n"
    "\n"
    "\n"
    "def build_project(prm):\n"
    "    P = prm.P\n"
    "    skel = build_skeleton(\n"
    "        w=P.body_w, d=P.body_d, split_z=20.0, top_z=P.body_h, wall=P.wall_t, floor=3.0, plate=3.0,\n"
    "        boss_x=30.0, boss_y=20.0, boss_d=8.0,\n"
    "        pcb_x=-4.0, pcb_y=-5.0, pcb_z=P.pcb_z, pcb_t=1.6, pcb_hole_dx=16.0, pcb_hole_dy=16.0,\n"
    "        usb_y=-26.5, usb_h=3.3, win_x=26.0, win_w=12.0, win_d=20.0, spacer_h=2.0, spacer_od=6.0, spacer_id=3.4,\n"
    "    )\n"
    "    inner_w, inner_d = skel.w - 2 * skel.wall, skel.d - 2 * skel.wall\n"
    "    lid_pts = [(sx * skel.boss_x, sy * skel.boss_y) for sx in (-1, 1) for sy in (-1, 1)]\n"
    "    pcb_pts = [(skel.pcb_x + sx * skel.pcb_hole_dx, skel.pcb_y + sy * skel.pcb_hole_dy) for sx in (-1, 1) for sy in (-1, 1)]\n"
    "    pcb_screws = tuple(f'm3_pcb_{i}' for i in range(1, len(pcb_pts) + 1))\n"
    "    spacer_keys = tuple(f'pcb_spacer_{i}' for i in range(1, len(pcb_pts) + 1))\n"
    "\n"
    "    pcb = import_cots_step('refs/main_pcb.step', part_key='main_pcb', loc=Pos(skel.pcb_x, skel.pcb_y, skel.pcb_z),\n"
    "                           mode='largest_solid', exclude_parts=pcb_screws)\n"
    "\n"
    "    bottom = Box(skel.w, skel.d, skel.split_z, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
    "    bottom = bottom - Box(inner_w, inner_d, skel.split_z, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.floor))\n"
    "    top_h = skel.top_z - skel.split_z\n"
    "    top = Box(skel.w, skel.d, top_h, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.split_z))\n"
    "    top = top - Box(inner_w, inner_d, top_h - skel.plate + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, skel.split_z - 1.0))\n"
    "    bottom, top = lip_groove_pair(bottom, top, split_plane=Location((0, 0, skel.split_z)), lip_h=1.6, lip_w=1.2,\n"
    "                                  clr_fit=P.clr_fit, clr_z=0.2)\n"
    "    for x, y in lid_pts:\n"
    "        bottom = bottom + Cylinder(skel.boss_d / 2, skel.split_z - skel.floor + 0.5, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(x, y, skel.floor - 0.5))\n"
    "        top = top + Cylinder(skel.boss_d / 2, top_h - skel.plate + 0.5, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(x, y, skel.split_z))\n"
    "    for x, y in pcb_pts:\n"
    "        bottom = bottom + Cylinder(skel.boss_d / 2, skel.pcb_z - skel.spacer_h - skel.floor + 0.5, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(x, y, skel.floor - 0.5))\n"
    "    top = top - Box(skel.win_w, skel.win_d, skel.plate + 2.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(skel.win_x, 0, skel.top_z - skel.plate - 1.0))\n"
    "\n"
    "    board = pcb.solid\n"
    "    fasteners, hardware, keepouts = [], [], [pcb.envelope_keepout]\n"
    "    for i, (x, y) in enumerate(lid_pts, start=1):\n"
    "        fp = fastener_pair(top, bottom, Location((x, y, skel.top_z), (0, 180, 0)), 'M3', P.lid_screw_len,\n"
    "                           through_thickness_mm=top_h, target_kind='insert', recess='bridge_counterbore',\n"
    "                           bridge_layer_height_mm=P.layer_h, fab=P, fastener_id=f'f_lid_{i}', fastener_part_key=f'm3_lid_{i}',\n"
    "                           target_part_key='case_bottom', through_part_key='case_top', hole_id=f'H{i:02d}',\n"
    "                           target_material_category='thermoplastic', resting_plane_z=0.0)\n"
    "        top, bottom = fp.part_through, fp.part_target\n"
    "        fasteners.append(fp.fastener_meta)\n"
    "        hardware.append(PartEntry(f'm3_lid_{i}', fp.hw_solid, role='cots', material_category='steel'))\n"
    "        keepouts.append(fp.tool_keepout)\n"
    "    for i, (x, y) in enumerate(pcb_pts, start=1):\n"
    "        fp = fastener_pair(board, bottom, Location((x, y, skel.pcb_z + skel.pcb_t), (0, 180, 0)), 'M3', P.pcb_screw_len,\n"
    "                           through_thickness_mm=skel.pcb_t + skel.spacer_h, target_kind='insert', recess='none', fab=P,\n"
    "                           fastener_id=f'f_pcb_{i}', fastener_part_key=pcb_screws[i - 1],\n"
    "                           target_part_key='case_bottom', through_part_key='main_pcb', hole_id=f'H{i + 4:02d}',\n"
    "                           target_material_category='thermoplastic', resting_plane_z=0.0)\n"
    "        board, bottom = fp.part_through, fp.part_target\n"
    "        fasteners.append(fp.fastener_meta)\n"
    "        hardware.append(PartEntry(pcb_screws[i - 1], fp.hw_solid, role='cots', material_category='steel'))\n"
    "        spacer = Cylinder(skel.spacer_od / 2, skel.spacer_h, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
    "        spacer = spacer - Cylinder(skel.spacer_id / 2, skel.spacer_h + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(0, 0, -0.5))\n"
    "        hardware.append(PartEntry(spacer_keys[i - 1], spacer.moved(Pos(x, y, skel.pcb_z - skel.spacer_h)), role='cots',\n"
    "                                  material_category='thermoplastic', bom_spec={'part_number': 'M3 nylon spacer 6 x 3.4 x 2 mm'}))\n"
    "        keepouts.append(installed_before(fp.tool_keepout, 'case_top'))\n"
    "    usb_loc = Plane(origin=(skel.pcb_x, skel.usb_y, skel.pcb_z + skel.pcb_t + skel.usb_h / 2),\n"
    "                    x_dir=(1, 0, 0), z_dir=(0, -1, 0)).location\n"
    "    io = io_cutout_pair(bottom, usb_loc, 'usb_c', max_wall_recess_mm=8.0, interface_id='usb_main', panel_part_key='case_bottom')\n"
    "    bottom = io.panel_part\n"
    "    keepouts.append(io.plug_keepout)\n"
    "\n"
    "    pcb_flags = {'is_pcb': True, 'board_bottom_normal': [0, 0, -1], 'tht_lead_mm': P.pcb_tht_lead,\n"
    "                 'pcb_exclude_parts': [*spacer_keys, *pcb_screws]}\n"
    "    return AssemblyResult(\n"
    "        skeleton=skel,\n"
    "        parts=(\n"
    "            PartEntry('case_bottom', bottom, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, 1)),\n"
    "            PartEntry('case_top', top, role='manufactured', process='fdm', material_category='thermoplastic', print_up=(0, 0, -1)),\n"
    "            PartEntry('main_pcb', board, role='cots', material_category='other', audit_flags=pcb_flags),\n"
    "            *hardware,\n"
    "        ),\n"
    "        keepouts=tuple(keepouts),\n"
    "        fasteners=tuple(fasteners),\n"
    "        external_interfaces=(io.interface_meta,),\n"
    "    )\n"
)


def _make_e2e_project(test: unittest.TestCase, proj: Path, *, pcb_z: float = 10.0, pcb_tht_lead: float = 1.5) -> None:
    pl.scaffold_project(proj, title="E2E Enclosure", tier=2, processes=["fdm"])

    board = Box(40.0, 40.0, 1.6, align=(Align.CENTER, Align.CENTER, Align.MIN))
    smd = [Box(4.0, 4.0, 1.2, align=(Align.CENTER, Align.CENTER, Align.MIN)).moved(Pos(x, y, 1.6))
           for x, y in ((-8.0, 0.0), (0.0, 8.0), (8.0, 0.0))]
    usb = Box(9.0, 7.5, 3.3, align=(Align.CENTER, Align.MIN, Align.MIN)).moved(Pos(0.0, -21.5, 1.6))
    export_step(Compound(children=[board, *smd, usb]), str(proj / "refs" / "main_pcb.step"))

    req_path = proj / "design" / "synth_request.json"
    req_path.write_text(json.dumps(E2E_SYNTH_REQUEST, indent=2), encoding="utf-8")
    synth_out = proj / "design" / "synth_report.json"
    p_syn = subprocess.run(
        [sys.executable, str(DESIGN_SCRIPTS_DIR / "synthesize.py"), "fastener_beam",
         "--input", str(req_path), "--out", str(synth_out), "--json"],
        capture_output=True, text=True, env=clean_env(), check=False,
    )
    test.assertEqual(p_syn.returncode, 0, p_syn.stderr + p_syn.stdout)
    synth = json.loads(synth_out.read_text(encoding="utf-8"))
    lens = {f["id"]: f["selected_length_mm"] for f in synth["core_results"]["fastener_beam"]["fasteners"]}

    params_path = proj / "params" / "v01.json"
    params_doc = json.loads(params_path.read_text(encoding="utf-8"))
    for key, value in (("body_w", 80.0), ("body_d", 60.0), ("body_h", 30.0), ("wall_t", 3.0)):
        params_doc["params"][key]["value"] = value
    for key, value, label in (
        ("pcb_z", pcb_z, "Board underside height"), ("pcb_tht_lead", pcb_tht_lead, "THT lead length below the board"),
    ):
        params_doc["params"][key] = {"value": value, "unit": "mm", "status": "initial", "label": label, "basis": "PCB datasheet"}
    for key, fid, label in (("lid_screw_len", "f_lid", "Lid screw length"), ("pcb_screw_len", "f_pcb", "PCB screw length")):
        params_doc["params"][key] = {
            "value": lens[fid], "unit": "mm", "status": "standard", "label": label,
            "basis": f"design/synth_report.json fastener_beam {fid} selected_length_mm",
        }
    params_path.write_text(json.dumps(params_doc, indent=2), encoding="utf-8")

    spec_path = proj / "design" / "spec_v01.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["datums"]["root"] = "case_bottom"
    spec["kcs"] = [
        {"id": "kc_window", "kind": "window_aperture", "parts": ["case_top", "main_pcb"], "max_mm": 0.5,
         "view_axis": "-z", "measure_axis": "+x"},
        {"id": "kc_lip", "kind": "clearance_range", "parts": ["case_bottom", "case_top"], "min_mm": 0.0, "max_mm": 0.5},
    ]
    spec["assembly_sequence"] = [
        {"step": 1, "part": "case_bottom", "insert_dir": [0, 0, 0]},
        *({"step": 1 + i, "part": f"pcb_spacer_{i}", "insert_dir": [0, 0, -1]} for i in range(1, 5)),
        {"step": 6, "part": "main_pcb", "insert_dir": [0, 0, -1],
         "fastener_ids": ["f_pcb_1", "f_pcb_2", "f_pcb_3", "f_pcb_4"]},
        {"step": 7, "part": "case_top", "insert_dir": [0, 0, -1],
         "fastener_ids": ["f_lid_1", "f_lid_2", "f_lid_3", "f_lid_4"], "service_cover": True},
    ]
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    (proj / "model.py").write_text(E2E_ENCLOSURE_MODEL, encoding="utf-8")


def _section_loops(mesh_path: Path, z: float) -> List[Tuple[float, float]]:
    import numpy as np
    import trimesh

    mesh = trimesh.load(str(mesh_path), force="mesh")
    sec = mesh.section(plane_origin=[0.0, 0.0, z], plane_normal=[0.0, 0.0, 1.0])
    loops: List[Tuple[float, float]] = []
    for pts in ([] if sec is None else sec.discrete):
        x, y = pts[:, 0], pts[:, 1]
        area = 0.5 * abs(float(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1))))
        loops.append((float(x.mean()), 2.0 * math.sqrt(area / math.pi)))
    return sorted(loops)


def _assert_printable_mesh(test: unittest.TestCase, mesh_path: Path) -> Any:
    import trimesh

    mesh = trimesh.load(str(mesh_path), force="mesh")
    test.assertTrue(mesh.is_watertight, f"{mesh_path.name} is not watertight")
    test.assertEqual(len(mesh.split(only_watertight=False)), 1, f"{mesh_path.name} is not one body")
    test.assertAlmostEqual(float(mesh.bounds[0][2]), 0.0, delta=1e-6, msg=f"{mesh_path.name} is not grounded")
    return mesh


def _imported_roots(py_path: Path) -> Set[str]:
    roots: Set[str] = set()
    for node in ast.walk(ast.parse(py_path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def _fdm_machine_record(machine_id: str) -> Dict[str, object]:
    return {
        "schema_version": 1,
        "id": machine_id,
        "kind": "machines",
        "name": "Test FDM printer",
        "status": "supplier",
        "source": {"citation": "Vendor datasheet", "accessed_or_measured_date": "2026-12-01", "version_or_year": "2024"},
        "updated_at": NOW_ISO,
        "process": "fdm",
        "envelope_mm": {"x": 256.0, "y": 256.0, "z": 256.0},
        "specs": {"nozzle_d": {"value": 0.4, "unit": "mm", "label": "Nozzle diameter"}},
        "settings": {"slicer": "Test slicer 1.0"},
    }


def _unsafe_material_record(material_id: str) -> Dict[str, object]:
    return {
        "schema_version": 1,
        "id": material_id,
        "kind": "materials",
        "name": "PVC sheet 3 mm",
        "status": "supplier",
        "source": {"citation": "Vendor SDS", "accessed_or_measured_date": "2026-12-01", "version_or_year": "2024"},
        "updated_at": NOW_ISO,
        "category": "thermoplastic",
        "processes": ["cnc_2d"],
        "laser_safe": False,
        "hazard_note": "Releases hydrogen chloride when laser cut",
        "specs": {"density": {"value": 1.4, "unit": "g_per_cm3"}},
    }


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

    def test_tc24_contract_layers_cli_imports_and_doc_rules(self) -> None:
        core_files = sorted((PLUGIN_PYTHON_DIR / "mnx_core").glob("*.py"))
        self.assertTrue(core_files)
        for py in core_files:
            with self.subTest(core=py.name):
                self.assertEqual(_imported_roots(py) & CORE_FORBIDDEN_IMPORTS, set())
        cli_files = [DESIGN_SCRIPTS_DIR / n for n in ("scaffold.py", "build_version.py", "coupons.py")]
        for py in cli_files:
            with self.subTest(cli=py.name):
                self.assertEqual(_imported_roots(py) & CLI_FORBIDDEN_IMPORTS, set())

        cad_init = PLUGIN_PYTHON_DIR / "mnx_cad" / "__init__.py"
        tree = ast.parse(cad_init.read_text(encoding="utf-8"))
        from_pipeline = {
            alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "mnx_core.pipeline" for alias in node.names
        }
        exported = next(
            ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "__all__" for t in node.targets)
        )
        for name in ("ImportedCotsStep", "import_cots_step"):
            self.assertIn(name, from_pipeline)
            self.assertIn(name, exported)
        for name in ("SliceSpec", "CouponGenResult", "generate_project_coupons", "COUPON_KINDS"):
            self.assertIn(name, pl.__all__)

        touched = [
            PLUGIN_PYTHON_DIR / "mnx_core" / "pipeline.py", PLUGIN_PYTHON_DIR / "mnx_pro" / "pipeline.py", cad_init,
            *cli_files, Path(__file__).resolve(),
        ]
        self.assertEqual(repo_gate.check_python_syntax_floor(touched), [])
        self.assertEqual(repo_gate.check_python_comments(touched), [])
        docs = [
            DESIGN_SKILL_DIR / "SKILL.md",
            DESIGN_SKILL_DIR / "references" / "build123d-patterns.md",
            DESIGN_SKILL_DIR / "references" / "mech-v-model.md",
        ]
        self.assertEqual(repo_gate.check_ai_words(docs), [])

        if not WORKSPACE_CONTRACT_CHECK.is_file():
            self.skipTest("contract_check.py lives in the development workspace only")
        proc = subprocess.run(
            [sys.executable, str(WORKSPACE_CONTRACT_CHECK), "check"],
            capture_output=True, text=True, env=clean_env(), check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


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


    def test_tc16_standard_coupons_insert_fit_and_laser_kerf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "coupon_proj"
            pl.scaffold_project(proj, title="Coupon Test", tier=2, processes=["fdm", "laser"])
            csv_before = (proj / "measurements" / "coupons.csv").read_bytes()
            res = pl.generate_project_coupons(proj, "v01", insert_sizes=("M3", "M2.5"))
            cdir = proj / "out" / "coupons"
            self.assertEqual(res.coupons_dir, Path(os.path.realpath(cdir)))
            self.assertEqual(res.warnings, ())
            for name in (
                "coupon_fdm_insert_m3.3mf", "coupon_fdm_insert_m3.stl", "coupon_fdm_insert_m2_5.3mf",
                "coupon_fdm_insert_m2_5.stl", "coupon_fdm_fit.3mf", "coupon_fdm_fit.stl", "coupon_laser_kerf.svg",
                "coupons_manifest.json",
            ):
                self.assertTrue((cdir / name).is_file(), f"missing {name}")
            self.assertEqual(sorted(p.name for p in cdir.glob("slice_*")), [])

            man = json.loads(res.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(man["kinds"], ["fdm_insert", "fdm_fit", "laser_kerf"])
            params_doc = json.loads((proj / "params/v01.json").read_text(encoding="utf-8"))
            fab = params_doc["fab"]
            by_kind = {(c["kind"], c.get("size_slug")): c for c in man["coupons"]}
            from mnx_core.catalog import get_fastener_spec

            bases = {"m3": fab["insert_hole_m3"]["value"], "m2_5": get_fastener_spec("M2.5")["insert"]["pilot_d"]}
            for slug, base in bases.items():
                with self.subTest(insert=slug):
                    info = by_kind[("fdm_insert", slug)]
                    expected = [round(base + d, 4) for d in pl.INSERT_DELTAS_MM]
                    self.assertEqual([h["diameter_mm"] for h in info["holes"]], expected)
                    stl = cdir / f"coupon_fdm_insert_{slug}.stl"
                    _assert_printable_mesh(self, stl)
                    loops = _section_loops(stl, info["boss_height_mm"] - 1.0)
                    holes = sorted((x, d) for x, d in loops if d < max(expected) + 0.5)
                    self.assertEqual(len(holes), len(expected), loops)
                    for (x, d), h in zip(holes, info["holes"]):
                        self.assertAlmostEqual(x, h["center_x_mm"], delta=0.05)
                        self.assertAlmostEqual(d, h["diameter_mm"], delta=STL_CHORD_TOL_MM)
                    below = _section_loops(stl, info["boss_height_mm"] - info["hole_depth_mm"] - 0.5)
                    self.assertEqual(len(below), 1, f"holes must be blind: {below}")

            fit = by_kind[("fdm_fit", None)]
            clr = fab["clr_fit"]["value"]
            self.assertEqual(
                [s_["slot_width_mm"] for s_ in fit["slots"]],
                [round(fit["peg_width_mm"] + 2.0 * round(clr + d, 4), 4) for d in pl.FIT_DELTAS_MM],
            )
            _assert_printable_mesh(self, cdir / "coupon_fdm_fit.stl")

            kerf = by_kind[("laser_kerf", None)]
            sheet_t = fab["sheet_t"]["value"]
            self.assertEqual([s_["slot_width_mm"] for s_ in kerf["slots"]], [round(sheet_t + d, 4) for d in pl.KERF_COMB_DELTAS_MM])
            svg = (cdir / "coupon_laser_kerf.svg").read_text(encoding="utf-8")
            self.assertIn('id="CUT_OUTER"', svg)
            self.assertIn('"kerf_applied_in_cad": false', svg)
            self.assertRegex(svg, r'width="[0-9.]+mm" height="22\.0000mm"')
            cut_outer = svg.split('id="CUT_OUTER"', 1)[1].split("</g>", 1)[0]
            loops = [
                [(float(a), float(b)) for a, b in re.findall(r"(-?[0-9.]+) (-?[0-9.]+)", d)]
                for d in re.findall(r'd="([^"]+)"', cut_outer)
            ]
            self.assertEqual(len(loops), 2)
            comb, square = loops
            for axis in (0, 1):
                span = max(pt[axis] for pt in square) - min(pt[axis] for pt in square)
                self.assertAlmostEqual(span, pl.KERF_TEST_SQUARE_MM, places=4)
            slot_floor = sorted({y for _, y in comb})[1]
            widths = [round(b[0] - a[0], 4) for a, b in zip(comb, comb[1:]) if a[1] == b[1] == slot_floor]
            self.assertEqual(widths, [s_["slot_width_mm"] for s_ in kerf["slots"]])

            templates = man["csv_row_templates"]
            self.assertEqual(
                {t["param_key"] for t in templates},
                {"insert_hole_m3", "insert_hole_m2_5", "clr_fit", "kerf_mm", "slot_fit_mm"},
            )
            for t in templates:
                self.assertRegex(t["param_key"], IDENTIFIER_RE)
                self.assertIn(t["target_kind"], LIBRARY_KINDS)
                self.assertEqual(t["unit"], "mm")
                self.assertIn("as m1, m2, m3", t["recommended_measurement"])
            self.assertEqual(man["csv_headers"], list(COUPON_CSV_HEADERS))
            self.assertEqual((proj / "measurements" / "coupons.csv").read_bytes(), csv_before)
            self.assertEqual(library_store.read_coupons_csv(res.csv_path), [])

    def test_tc17_cli_slices_auto_numbering_split_order_and_grounding(self) -> None:
        import importlib.util

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "slice_proj"
            pl.scaffold_project(proj, title="Slice Test", tier=2, processes=["fdm"])
            (proj / "model.py").write_text(SPLIT_CASE_MODEL, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "coupons.py"), str(proj), "v01",
                 "--slice", "case_bottom:-31,-21,-1:-20,21,16",
                 "--slice", "case_top:-31,-5,14:28.5,5,20.5",
                 "--slice", "case_top:20,10,14:31,21,24", "--json"],
                capture_output=True, text=True, env=clean_env(), check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            cdir = proj / "out" / "coupons"
            self.assertEqual(sorted(p.name for p in cdir.glob("coupon_*")), [])
            stems = sorted({f["stem"] for f in payload["generated_files"]})
            self.assertEqual(
                stems,
                ["slice_sub01_case_bottom", "slice_sub02_case_top__1", "slice_sub02_case_top__2", "slice_sub03_case_top"],
            )
            self.assertEqual(payload["warnings"], ["slice 'sub02' part 'case_top' split into 2 components"])

            man = json.loads((cdir / "coupons_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(man["kinds"], [])
            top_meta = next(m for m in man["slices"] if m["part_key"] == "case_top")
            vols = top_meta["component_volumes_mm3"]
            self.assertEqual(len(vols), 2)
            self.assertGreater(vols[0], vols[1])
            self.assertEqual(top_meta["print_up"], [0.0, 0.0, -1.0])

            _assert_printable_mesh(self, cdir / "slice_sub01_case_bottom.stl")
            big = _assert_printable_mesh(self, cdir / "slice_sub02_case_top__1.stl")
            small = _assert_printable_mesh(self, cdir / "slice_sub02_case_top__2.stl")
            for mesh in (big, small):
                self.assertAlmostEqual(float(mesh.extents[2]), 20.5 - 15.0, delta=1e-4)
            self.assertAlmostEqual(float(big.extents[0]), 3.0, delta=1e-4)
            self.assertAlmostEqual(float(small.extents[0]), 1.5, delta=1e-4)
            self.assertTrue((cdir / "slice_sub02_case_top__1.3mf").is_file())
            corner = _assert_printable_mesh(self, cdir / "slice_sub03_case_top.stl")
            self.assertAlmostEqual(float(corner.extents[2]), 23.0 - 15.0, delta=1e-4)
            plate_cut = _section_loops(cdir / "slice_sub03_case_top.stl", 1.0)
            self.assertEqual(len(plate_cut), 1, plate_cut)
            self.assertAlmostEqual(plate_cut[0][1], 2.0 * math.sqrt(10.0 * 10.0 / math.pi), delta=0.05)

            bad = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "coupons.py"), str(proj), "v01", "--slice", "case_top:1,2:3,4,5"],
                capture_output=True, text=True, env=clean_env(), check=False,
            )
            self.assertEqual(bad.returncode, 2, bad.stderr + bad.stdout)

            spec = importlib.util.spec_from_file_location("_mnx_coupons_cli", DESIGN_SCRIPTS_DIR / "coupons.py")
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)
            parsed = cli._parse_slices(["a:0,0,0:2,2,2", "b:0,0,0:2,2,2:sub01", "c:0,0,0:2,2,2"])
            self.assertEqual([s_.slice_id for s_ in parsed], ["sub02", "sub01", "sub03"])

    def test_tc18_slice_error_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "slice_err_proj"
            pl.scaffold_project(proj, title="Slice Errors", tier=2, processes=["fdm"])
            (proj / "model.py").write_text(SPLIT_CASE_MODEL, encoding="utf-8")
            S = pl.SliceSpec
            geometry_cases = {
                "outside_model": S(("case_bottom",), (100.0, 100.0, 100.0), (110.0, 110.0, 110.0)),
                "sliver_only": S(("case_bottom",), (30.0 - 2e-6, -10.0, 1.0), (31.0, 10.0, 11.0)),
            }
            for label, sl in geometry_cases.items():
                with self.subTest(case=label):
                    with self.assertRaises(pl.PipelineGeometryError):
                        pl.generate_project_coupons(proj, "v01", slices=(sl,))
            validation_cases = {
                "narrow_bbox": dict(slices=(S(("case_bottom",), (0.0, 0.0, 0.0), (0.5, 10.0, 10.0)),)),
                "unknown_part": dict(slices=(S(("no_such_part",), (0.0, 0.0, 0.0), (5.0, 5.0, 5.0)),)),
                "bad_slice_id": dict(slices=(S(("case_bottom",), (0.0, 0.0, 0.0), (5.0, 5.0, 5.0), slice_id="../bad"),)),
                "duplicate_pair": dict(slices=(
                    S(("case_bottom",), (0.0, 0.0, 0.0), (5.0, 5.0, 5.0), slice_id="s1"),
                    S(("case_bottom",), (5.0, 5.0, 5.0), (9.0, 9.0, 9.0), slice_id="s1"),
                )),
                "nothing_selected": dict(kinds=(), slices=()),
                "non_finite_bbox": dict(slices=(S(("case_bottom",), (0.0, 0.0, float("nan")), (5.0, 5.0, 5.0)),)),
            }
            for label, kwargs in validation_cases.items():
                with self.subTest(case=label):
                    with self.assertRaises(pl.PipelineValidationError):
                        pl.generate_project_coupons(proj, "v01", **kwargs)
            self.assertFalse((proj / "out" / "coupons").exists())

    def test_tc19_coupons_csv_preserved_and_record_snapshot_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "roundtrip_proj"
            pl.scaffold_project(proj, title="Roundtrip", tier=2, processes=["fdm"])
            v1_path = proj / "params" / "v01.json"
            v1 = json.loads(v1_path.read_text(encoding="utf-8"))
            for key in ("clr_fit", "insert_hole_m3"):
                v1["fab"][key]["critical_fit"] = True
            v1_path.write_text(json.dumps(v1, indent=2), encoding="utf-8")

            res1 = pl.generate_project_coupons(proj, "v01")
            csv_path = res1.csv_path
            self.assertEqual(csv_path.read_text(encoding="utf-8"), ",".join(COUPON_CSV_HEADERS) + "\n")
            templates = {
                t["param_key"]: t
                for t in json.loads(res1.manifest_path.read_text(encoding="utf-8"))["csv_row_templates"]
            }
            samples = {"clr_fit": ("0.18", "0.19", "0.20"), "insert_hole_m3": ("4.10", "4.10", "4.12")}
            with open(csv_path, "a", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, lineterminator="\n")
                for key, (m1, m2, m3) in samples.items():
                    t = templates[key]
                    writer.writerow([t["coupon_id"], t["target_kind"], "test_fdm", key, t["unit"], m1, m2, m3, "",
                                     "Digital caliper 0.01 mm", "PLA 0.2 mm layer", "2026-12-20"])
            filled = csv_path.read_bytes()

            pl.generate_project_coupons(proj, "v01")
            self.assertEqual(csv_path.read_bytes(), filled)

            library_dir = root / "mnx_home" / "library"
            library_store.put_record(library_dir, "machines", _fdm_machine_record("test_fdm"), now=NOW_ISO)
            outcomes = library_store.record_coupon_measurements(library_dir, csv_path, now=NOW_ISO)
            self.assertEqual(sorted(o.param_key for o in outcomes), ["clr_fit", "insert_hole_m3"])
            self.assertTrue(all(o.action in ("added", "updated") for o in outcomes), [o.to_dict() for o in outcomes])
            snap = library_store.snapshot_fab_entries(library_dir, machine_id="test_fdm")
            self.assertEqual(snap.fab["clr_fit"]["status"], "measured")
            self.assertAlmostEqual(snap.fab["clr_fit"]["value"], 0.19, places=6)
            self.assertEqual(snap.fab["insert_hole_m3"]["status"], "measured")

            v2 = json.loads(json.dumps(v1))
            v2["version"] = "v02"
            v2["parents"] = ["v01"]
            for key, item in snap.fab.items():
                keep = {"critical_fit": True} if v1["fab"].get(key, {}).get("critical_fit") else {}
                v2["fab"][key] = {**item, **keep}
            self.assertEqual(validate_params_doc(v2, expected_version="v02"), [])
            (proj / "params" / "v02.json").write_text(json.dumps(v2, indent=2), encoding="utf-8")

            res_v1 = pl.build_project_version(proj, "v01", tier="free", use_chromium=False)
            self.assertEqual(res_v1.unverified_critical_fits, ("clr_fit", "insert_hole_m3"))
            res_v2 = pl.build_project_version(proj, "v02", tier="free", use_chromium=False)
            self.assertTrue(res_v2.gate_passed, res_v2.summary)
            self.assertEqual(res_v2.unverified_critical_fits, ())
            manifest_v2 = json.loads((proj / "out" / "v02" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_v2["unverified_critical_fits"], [])

    def test_tc21_laser_unsafe_material_blocks_build_and_kerf_coupon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mnx_home = root / "mnx_home"
            library_store.put_record(mnx_home / "library", "materials", _unsafe_material_record("pvc_sheet_3mm"), now=NOW_ISO)

            def make_project(name: str, laser_safe: str, material_ref: bool) -> Path:
                proj = root / name
                pl.scaffold_project(proj, title=f"Laser {name}", tier=1, processes=["laser"])
                (proj / "model.py").write_text(LASER_PANEL_MODEL.format(laser_safe=laser_safe), encoding="utf-8")
                if material_ref:
                    params_path = proj / "params" / "v01.json"
                    doc = json.loads(params_path.read_text(encoding="utf-8"))
                    doc["fab"]["sheet_t"]["source_ref"] = {
                        "citation": "Personal library PVC sheet", "library_kind": "materials", "library_id": "pvc_sheet_3mm",
                    }
                    params_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
                return proj

            env_patch = {"MNX_HOME": str(mnx_home)}
            cases = {
                "part_flag": make_project("part_flag", ", laser_safe=False", material_ref=False),
                "library_material": make_project("library_material", "", material_ref=True),
            }
            for label, proj in cases.items():
                with self.subTest(case=label), mock.patch.dict(os.environ, env_patch):
                    with self.assertRaises(CadSafetyError):
                        pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
                    with self.assertRaises(CadSafetyError):
                        pl.generate_project_coupons(proj, "v01", kinds=["laser_kerf"])
                    cut_files = [p for p in proj.rglob("*") if p.suffix.lower() in (".svg", ".dxf")]
                    self.assertEqual(cut_files, [])
                    for script, extra in (("build_version.py", ["--tier", "pro", "--no-chromium"]),
                                          ("coupons.py", ["--kinds", "laser_kerf"])):
                        proc = subprocess.run(
                            [sys.executable, str(DESIGN_SCRIPTS_DIR / script), str(proj), "v01", *extra],
                            capture_output=True, text=True, env=clean_env(**env_patch), check=False,
                        )
                        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
                        self.assertIn("laser_safe", proc.stderr)
                    self.assertEqual([p for p in proj.rglob("*") if p.suffix.lower() in (".svg", ".dxf")], [])

            safe = make_project("safe_control", "", material_ref=False)
            with mock.patch.dict(os.environ, env_patch):
                res = pl.build_project_version(safe, "v01", tier="pro", use_chromium=False)
                self.assertTrue((safe / "out" / "v01" / "mfg" / "cut2d" / "panel.svg").is_file(), res.exported_files)
                pl.generate_project_coupons(safe, "v01", kinds=["laser_kerf"])
                self.assertTrue((safe / "out" / "coupons" / "coupon_laser_kerf.svg").is_file())

    def test_tc22_fdm_enclosure_end_to_end(self) -> None:
        import trimesh

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "e2e_enclosure"
            _make_e2e_project(self, proj)
            self.assertEqual(_check_no_forbidden_comments(proj / "model.py"), [])

            use_png = sr._chromium_ready(sr._browsers_dir())
            p_build = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "build_version.py"), str(proj), "v01", "--tier", "pro", "--json",
                 *([] if use_png else ["--no-chromium"])],
                capture_output=True, text=True, env=clean_env(), check=False,
            )
            self.assertEqual(p_build.returncode, 0, p_build.stderr + p_build.stdout)
            build = json.loads(p_build.stdout)
            report = json.loads(Path(build["report_path"]).read_text(encoding="utf-8"))
            self.assertEqual(build["tier_evaluated"], "pro")
            self.assertEqual(
                sorted(report["evaluated_checks"]),
                sorted(["K7", "K0", "K1", "K2", "K2-io", "K3", "K4", "K5", "K6", "K8", "K9-graph", "K9-rot", "K10-hole", "K10-sweep"]),
            )
            self.assertEqual(report["findings"], [])
            self.assertEqual(build["summary"], {"blocker": 0, "advisory": 0, "unverified": 0, "pass": 14})

            merged = json.loads(Path(build["audit_manifest_path"]).read_text(encoding="utf-8"))
            self.assertTrue(merged["parts"]["main_pcb"]["is_pcb"])
            self.assertEqual(merged["resting_plane_z"], 0.0)
            self.assertEqual(len(merged["fasteners"]), 8)
            self.assertIn("ko_main_pcb_env", {k["id"] for k in merged["keepouts"]})

            out = proj / "out" / "v01"
            self.assertTrue((out / "mfg" / "step" / "assembly_v01.step").is_file())
            for part in ("case_bottom", "case_top"):
                for ext in ("3mf", "stl"):
                    self.assertTrue((out / "mfg" / "print" / f"{part}.{ext}").is_file(), f"{part}.{ext}")
            top_mesh = _assert_printable_mesh(self, out / "mfg" / "print" / "case_top.stl")
            self.assertAlmostEqual(float(top_mesh.extents[2]), 30.0 - 20.0, delta=1e-3)
            plate_loops = _section_loops(out / "mfg" / "print" / "case_top.stl", 1.5)
            self.assertEqual(len([d for _, d in plate_loops if d > 60.0]), 1, f"lid must print plate-down: {plate_loops}")
            top_3mf = trimesh.load(str(out / "mfg" / "print" / "case_top.3mf"), force="mesh")
            self.assertAlmostEqual(float(top_3mf.bounds[0][2]), 0.0, delta=0.05)

            ext = "png" if use_png else "svg"
            views = {Path(v).name for v in build["view_files"]}
            for name in ("preview", "plan", "section_kc_kc_window", "section_kc_kc_lip"):
                self.assertIn(f"{name}.{ext}", views)
                self.assertTrue((out / "views" / f"{name}.{ext}").is_file(), name)
            if use_png:
                self.assertEqual(_png_size(out / "views" / "preview.png"), (640, 640))
                self.assertEqual(_png_size(out / "views" / "plan.png"), (960, 640))
                self.assertEqual(_png_size(out / "views" / "section_kc_kc_window.png"), (640, 640))

            p_cpn = subprocess.run(
                [sys.executable, str(DESIGN_SCRIPTS_DIR / "coupons.py"), str(proj), "v01",
                 "--slice", "case_bottom:-14,-31,-1:6,-20,21:usb_corner", "--json"],
                capture_output=True, text=True, env=clean_env(), check=False,
            )
            self.assertEqual(p_cpn.returncode, 0, p_cpn.stderr + p_cpn.stdout)
            cpn = json.loads(p_cpn.stdout)
            self.assertEqual(cpn["warnings"], [])
            cdir = proj / "out" / "coupons"
            self.assertEqual(sorted(p.name for p in cdir.iterdir() if p.name.startswith(("slice_", "coupon_"))),
                             ["slice_usb_corner_case_bottom.3mf", "slice_usb_corner_case_bottom.stl"])
            corner = _assert_printable_mesh(self, cdir / "slice_usb_corner_case_bottom.stl")
            self.assertLessEqual(float(corner.extents[0]), 20.0 + 1e-6)
            self.assertLessEqual(float(corner.extents[1]), 11.0 + 1e-6)

    def test_review_repro_coupon_output_symlink_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "symlink_proj"
            pl.scaffold_project(proj, title="Symlink Output", tier=2, processes=["fdm"])
            victim = root / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            cdir = proj / "out" / "coupons"
            cdir.mkdir(parents=True)
            (cdir / "coupon_fdm_fit.stl").symlink_to(victim)
            with self.assertRaises(pl.PipelineValidationError):
                pl.generate_project_coupons(proj, "v01", kinds=["fdm_fit"])
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            self.assertFalse((cdir / "coupon_fdm_fit.3mf").exists())
            self.assertFalse((cdir / "coupons_manifest.json").exists())

    def test_review_repro_laser_refusal_removes_stale_cut_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mnx_home = root / "mnx_home"
            library_store.put_record(mnx_home / "library", "materials", _unsafe_material_record("pvc_sheet_3mm"), now=NOW_ISO)
            proj = root / "stale_proj"
            pl.scaffold_project(proj, title="Stale Laser", tier=1, processes=["laser"])
            (proj / "model.py").write_text(LASER_PANEL_MODEL.format(laser_safe=""), encoding="utf-8")
            with mock.patch.dict(os.environ, {"MNX_HOME": str(mnx_home)}):
                pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
                pl.generate_project_coupons(proj, "v01", kinds=["laser_kerf"])
                cut_dir = proj / "out" / "v01" / "mfg" / "cut2d"
                kerf_svg = proj / "out" / "coupons" / "coupon_laser_kerf.svg"
                self.assertTrue((cut_dir / "panel.svg").is_file())
                self.assertTrue((cut_dir / "panel.dxf").is_file())
                self.assertTrue(kerf_svg.is_file())

                params_path = proj / "params" / "v01.json"
                doc = json.loads(params_path.read_text(encoding="utf-8"))
                doc["fab"]["sheet_t"]["source_ref"] = {
                    "citation": "Personal library PVC sheet", "library_kind": "materials", "library_id": "pvc_sheet_3mm",
                }
                params_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
                with self.assertRaises(CadSafetyError):
                    pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
                with self.assertRaises(CadSafetyError):
                    pl.generate_project_coupons(proj, "v01", kinds=["laser_kerf"])
            left = [p for p in (proj / "out").rglob("*") if p.suffix.lower() in (".svg", ".dxf") and "views" not in p.parts]
            self.assertEqual(left, [])

    def test_review_repro_slice_output_name_collision_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "collide_proj"
            pl.scaffold_project(proj, title="Slice Collision", tier=2, processes=["fdm"])
            (proj / "model.py").write_text(SPLIT_CASE_MODEL, encoding="utf-8")
            S = pl.SliceSpec
            slices = (
                S(("case_bottom",), (-31.0, -21.0, -1.0), (-20.0, 21.0, 16.0), slice_id="Sub01"),
                S(("case_bottom",), (20.0, -21.0, -1.0), (31.0, 21.0, 16.0), slice_id="sub01"),
            )
            with self.assertRaises(pl.PipelineValidationError):
                pl.generate_project_coupons(proj, "v01", slices=slices)
            self.assertFalse((proj / "out" / "coupons").exists())

    def test_review_repro_e2e_k6_still_checks_enclosure_under_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "k6_live_proj"
            _make_e2e_project(self, proj, pcb_tht_lead=3.0)
            res = pl.build_project_version(proj, "v01", tier="pro", use_chromium=False)
            rep = json.loads(res.report_path.read_text(encoding="utf-8"))
            k6 = [f for f in rep["findings"] if f["id"] == "K6" and f["severity"] == "blocker"]
            self.assertTrue(any("case_bottom" in f["parts"] for f in k6), rep["findings"])

class CadDelegationTests(unittest.TestCase):
    def test_cad_suite_delegates_to_venv(self) -> None:
        CAD.assert_delegates(self, (CadPipelineTests,), min_tc_tests=20)


if __name__ == "__main__":
    main((CadPipelineTests,))
