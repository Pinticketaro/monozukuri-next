#!/usr/bin/env python3
from __future__ import annotations

import ast
import copy
import dataclasses
import functools
import importlib.util
import json
import operator
import os
import random
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"
MNX_CORE_DIR = PLUGIN_PYTHON_DIR / "mnx_core"
SPEC_PATH = REPO_ROOT.parent / "specs" / "v0.1.0_geometry_checks_core.md"
NEW_MODULES = ("audit_manifest.py", "checks_report.py", "geometry_io.py", "checks_core.py")
PURE_MODULES = ("audit_manifest.py", "checks_report.py")

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
# 理由: TC23 で test_manifests.py のコメント規約と AI ワードの検査を使い回すため
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

from mnx_core import audit_manifest as am
from mnx_core import checks_report as cr
from mnx_core.params_dag import CheckFinding

import test_manifests as gate

CAD_MODULES = ("build123d", "manifold3d", "trimesh", "networkx", "shapely", "scipy", "numpy")
FORCE_DELEGATION_ENV = "MNX_TEST_FORCE_CAD_DELEGATION"
VENV_PYTHON_ENV = "MNX_TEST_VENV_PYTHON"
RUN_CAD_SUITE_FLAG = "--mnx-run-cad-suite"
# 理由: venv の CAD テスト一式はこの Mac で 1 分ほどなので、遅いマシンでも打ち切られない上限にする
CAD_SUITE_TIMEOUT_SEC = 1800


def _has_cad() -> bool:
    if os.environ.get(FORCE_DELEGATION_ENV) == "1":
        return False
    return all(importlib.util.find_spec(name) is not None for name in CAD_MODULES)


HAS_CAD = _has_cad()

if HAS_CAD:
    import manifold3d
    import numpy as np
    import trimesh
    from build123d import Align, Box, Compound, Cylinder, Pos, Rot, Solid, export_step, export_stl

    from mnx_core import checks_core as cc
    from mnx_core import geometry_io as gio


def _clean_env(**extra: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", FORCE_DELEGATION_ENV)}
    env.update(extra)
    return env


def _venv_python() -> Optional[str]:
    home = Path(os.environ.get("MNX_HOME") or Path.home() / ".monozukuri-next")
    candidates = (
        os.environ.get(VENV_PYTHON_ENV, ""),
        str(home / "venv" / "bin" / "python"),
        str(home / "venv" / "Scripts" / "python.exe"),
    )
    probe = "import " + ", ".join(CAD_MODULES)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            res = subprocess.run([candidate, "-I", "-c", probe], capture_output=True, timeout=300, env=_clean_env())
            if res.returncode == 0:
                return candidate
    return None


@functools.lru_cache(maxsize=None)
def _delegated_results() -> Optional[Dict[str, Dict[str, str]]]:
    python = _venv_python()
    if python is None:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "cad_results.json"
        res = subprocess.run(
            [python, "-I", str(Path(__file__).resolve()), RUN_CAD_SUITE_FLAG, str(out)],
            capture_output=True, text=True, timeout=CAD_SUITE_TIMEOUT_SEC, env=_clean_env(),
        )
        if res.returncode != 0 or not out.is_file():
            return {"__error__": {"status": "error", "detail": (res.stdout + res.stderr)[-4000:]}}
        return json.loads(out.read_text(encoding="utf-8"))


def _cad_case(cls: type) -> type:
    for name in [n for n in vars(cls) if n.startswith("test_")]:
        original = getattr(cls, name)

        def wrapper(self: unittest.TestCase, _original: Callable = original, _name: str = name) -> None:
            if HAS_CAD:
                _original(self)
                return
            results = _delegated_results()
            if results is None:
                self.skipTest(
                    "CAD packages are missing here and no venv was found "
                    f"(set {VENV_PYTHON_ENV} or install ~/.monozukuri-next/venv)"
                )
            entry = results.get(_name) or results.get("__error__") or {"status": "error", "detail": "not run"}
            if entry["status"] == "ok":
                return
            if entry["status"] == "skip":
                self.skipTest(entry["detail"])
            self.fail(f"delegated run in the venv: {entry['status']}: {entry['detail']}")

        setattr(cls, name, functools.wraps(original)(wrapper))
    return cls


def _full_manifest() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "version": "v01",
        "tier": 3,
        "unit": "mm",
        "default_process": "fdm",
        "envelope_mm": {"x": 256.0, "y": 256.0, "z": 256.0},
        "fab_overrides": {"clr_fit": 0.25, "contact_tol_mm": 0.15, "sweep_clearance_min_mm": 2.5},
        "resting_plane_z": 0.0,
        "has_feet": False,
        "requires_service_cover": None,
        "payload": {"name": "chopsticks", "min_cross_section_mm": 2.5, "max_envelope_mm": [20.0, 20.0, 230.0]},
        "parts": {
            "body_shell": {
                "file": "body_shell.stl",
                "role": "manufactured",
                "process": "fdm",
                "material_category": "thermoplastic",
                "print_up": [0, 0, 2],
                "is_fastener": False,
                "is_reference": False,
                "is_conductive": False,
                "has_insulator": False,
                "alignment_critical": False,
                "free_dirs": ["+z", "+z", "-x"],
                "is_pcb": False,
                "board_bottom_normal": None,
                "tht_lead_mm": 3.5,
                "pcb_exclude_parts": [],
                "hole_openings": [
                    {"axis": "-z", "slab_depth_mm": None, "ignore_fastener_holes": True},
                    {"axis": "x", "slab_depth_mm": 3.0, "ignore_fastener_holes": False},
                ],
            },
            "lid": {"file": "parts/lid.stl", "print_up": "-Z"},
            "driver_pcb": {
                "role": "cots", "is_pcb": True, "board_bottom_normal": [0, 0, -1], "tht_lead_mm": 3.0,
                "pcb_exclude_parts": ["usb_cable"],
            },
            "m3_screw": {"role": "cots", "is_fastener": True},
            "desk": {"is_reference": True},
        },
        "overlap_ok": [{"parts": ["housing", "gasket"], "max_volume_mm3": 12.0, "reason": "Compressed silicone gasket"}],
        "actuators": [
            {"id": "stepper", "part": "motor", "kind": "stepper", "indexes_positions": True,
             "rated_torque_n_mm": 34.3, "peak_load_torque_n_mm": 10.0},
        ],
        "homing": {"method": "hall_sensor_plus_magnet", "target_part": "rotor", "sensor_part": "hall_pcb"},
        "external_interfaces": [
            {"id": "usb_c", "part": "driver_pcb", "kind": "usb_c", "direction": [0, 1, 0],
             "plug_w_mm": 12.4, "plug_h_mm": 6.6, "tongue_depth_mm": 6.5},
        ],
        "joints": [
            {"id": "rotor_drive", "parent": "motor", "child": "rotor", "kind": "driven_rigid",
             "origin_mm": [0, 0, 68], "axis": "x", "drive_lock": "double_d", "shaft_id": "s1", "is_motorized": True},
            {"id": "rotor_bearing", "parent": "bearing", "child": "rotor", "kind": "revolute", "axis": [1, 0, 0],
             "limits": [0, 360], "bearing_role": "non_locating", "bearing_support": "commercial_bearing",
             "excluded_contact_pairs": [["rotor", "flap"]]},
            {"id": "slider", "parent": "rail", "child": "carriage", "kind": "linear", "axis": "+y", "limits": [0, 50],
             "moving_parts": ["carriage", "belt_clamp"]},
            {"id": "lid_hinge", "parent": "body_shell", "child": "lid", "kind": "cylindrical",
             "range_deg": [0, 90], "range_mm": [0, 2], "set_screw_origin_mm": [1, 2, 3], "set_screw_axis": [0, 0, 1],
             "flat_origin_mm": [1, 2, 3], "flat_normal": [0, 1, 0]},
        ],
        "keepouts": [
            {"id": "usb_box", "kind": "io_plug", "shape": "box", "origin_mm": [0, 30, 10],
             "size_mm": [12.4, 6.6, 20.0], "direction": [0, 1, 0]},
            {"id": "usb_from_iface", "kind": "io_plug", "shape": "box", "origin_mm": [0, 30, 10],
             "size_mm": [12.4, 6.6, 2.0], "interface_id": "usb_c"},
            {"id": "usb_prism", "kind": "io_plug", "shape": "stepped_prism", "origin_mm": [0, 30, 10],
             "direction": [0, 1, 0], "up_axis": [0, 0, 1], "tongue_size_mm": [8.4, 2.6, 6.5],
             "overmold_size_mm": [12.4, 6.6, 20.0], "max_wall_recess_mm": 1.0, "interface_id": "usb_c"},
            {"id": "wrench", "kind": "tool_access", "shape": "cylinder", "origin_mm": [10, 0, 0], "diameter_mm": 10.0,
             "length_mm": 40.0, "axis": [0, 0, 1], "parent_part": "frame", "exclude_parts": ["m3_screw"]},
            {"id": "battery", "kind": "cots_max", "shape": "box", "origin_mm": [0, 0, 5], "size_mm": [50, 34, 10]},
        ],
        "fasteners": [
            {"id": "f1", "fastener_part": "m3_screw", "target_part": "body_shell", "through_parts": ["lid"],
             "nominal_d_mm": 3.0, "target_kind": "insert", "hole_depth_mm": 8.0, "engagement_mm": 5.0,
             "insert_length_mm": 5.7, "head_z_min_mm": 0.5, "edge_distance_mm": 6.0, "hole_diameter_mm": 4.0,
             "origin_mm": [10, 0, 0], "axis": [0, 0, 1]},
        ],
        "assembly_sequence": [
            {"step": 1, "part": "body_shell", "insert_dir": [0, 0, 0]},
            {"step": 2, "part": "lid", "insert_dir": [0, 0, -1], "twist_deg": 15.0, "twist_axis": [0, 0, 1],
             "twist_origin_mm": [0, 0, 0], "fastener_ids": ["f1"], "service_cover": True},
        ],
        "kcs": [
            {"id": "kc_window", "kind": "window_aperture", "parts": ["stopper", "bezel"], "min_mm": 0.5, "max_mm": 2.0,
             "target_mm": [1.0, 1.5], "view_axis": "-y", "measure_axis": "z", "section_plane": "X",
             "section_coord_mm": 0.0, "basis": "visible window"},
            {"id": "kc_gap", "parts": ["rotor", "frame"], "min_mm": 1.5},
        ],
    }


def _finding(
    fid: str, severity: str, parts: Sequence[str] = (), location: Optional[Tuple[float, float, float]] = None,
    **measured: object,
) -> CheckFinding:
    return CheckFinding(
        id=fid, severity=severity, parts=tuple(parts), measured=dict(measured),
        rule={"source": "test", "limit": "test"}, suggested_action="test", location_mm=location,
    )


def _params_doc(fab: Dict[str, object], params: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    def item(value: float, status: str) -> Dict[str, object]:
        return {"value": value, "unit": "mm", "status": status, "basis": "test basis", "label": "Test item"}

    return {
        "schema_version": 1,
        "version": "v02",
        "parents": [],
        "fab": {k: item(v, s) for k, (v, s) in fab.items()},
        "params": params if params is not None else {"wall": item(2.0, "initial")},
    }


class AuditManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, text: str) -> Path:
        path = self.base / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_tc01_full_manifest_validates_loads_and_normalizes(self) -> None:
        doc = _full_manifest()
        self.assertEqual(len(doc), 21)
        self.assertEqual(set(doc), set(am.TOP_KEYS))
        self.assertEqual(am.validate_audit_manifest(doc), [])
        loaded = am.load_audit_manifest(self._write("audit_manifest.json", json.dumps(doc)))
        self.assertEqual(loaded, doc)
        ctx = am.build_audit_context_from_manifest(loaded)
        self.assertIs(am.normalize_audit_manifest, am.build_audit_context_from_manifest)
        self.assertEqual((ctx.source_mode, ctx.version, ctx.tier, ctx.unit, ctx.default_process), ("manifest", "v01", 3, "mm", "fdm"))
        self.assertEqual(ctx.envelope_mm, am.EnvelopeMM(256.0, 256.0, 256.0))
        self.assertEqual((ctx.clr_fit, ctx.contact_tol_mm, ctx.fab_overrides.sweep_clearance_min_mm), (0.25, 0.15, 2.5))
        self.assertEqual(ctx.clr_fit_source, "manifest.fab_overrides.clr_fit")
        self.assertEqual(ctx.contact_tol_source, "manifest.fab_overrides.contact_tol_mm")
        self.assertTrue(ctx.requires_service_cover)
        self.assertEqual(ctx.payload, am.Payload("chopsticks", 2.5, (20.0, 20.0, 230.0)))
        body = ctx.parts["body_shell"]
        self.assertEqual(body.print_up, (0.0, 0.0, 1.0))
        self.assertEqual(body.free_dirs, ("+z", "-x"))
        self.assertEqual(body.hole_openings[0].directions, ((0.0, 0.0, -1.0),))
        self.assertEqual(body.hole_openings[1].directions, ((1.0, 0.0, 0.0), (-1.0, 0.0, 0.0)))
        self.assertEqual(body.hole_openings[1].slab_depth_mm, 3.0)
        self.assertFalse(body.hole_openings[1].ignore_fastener_holes)
        self.assertEqual(ctx.parts["lid"].print_up, (0.0, 0.0, -1.0))
        self.assertEqual(ctx.parts["lid"].process, "fdm")
        self.assertEqual(ctx.parts["driver_pcb"].board_bottom_normal, (0.0, 0.0, -1.0))
        self.assertTrue(ctx.parts["desk"].is_reference)
        self.assertEqual(ctx.part_config("unknown_part"), am.PartConfig(process="fdm"))
        self.assertEqual(ctx.overlap_ok[0].parts, ("gasket", "housing"))
        joints = {j.id: j for j in ctx.joints}
        self.assertEqual(joints["rotor_drive"].axis, (1.0, 0.0, 0.0))
        self.assertEqual(joints["rotor_drive"].moving_parts, ("rotor",))
        self.assertEqual(joints["rotor_bearing"].range_deg, (0.0, 360.0))
        self.assertEqual(joints["rotor_bearing"].excluded_contact_pairs, (("rotor", "flap"),))
        self.assertEqual(joints["slider"].range_mm, (0.0, 50.0))
        self.assertEqual(joints["slider"].axis, (0.0, 1.0, 0.0))
        self.assertEqual((joints["lid_hinge"].range_deg, joints["lid_hinge"].range_mm), ((0.0, 90.0), (0.0, 2.0)))
        keepouts = {k.id: k for k in ctx.keepouts}
        self.assertEqual(keepouts["usb_box"].shape, "stepped_prism")
        self.assertEqual(keepouts["usb_box"].tongue_size_mm, (12.4, 6.6, 3.0))
        self.assertEqual(keepouts["usb_box"].overmold_size_mm, (12.4, 6.6, 20.0))
        self.assertEqual(keepouts["usb_box"].max_wall_recess_mm, 1.5)
        self.assertIsNone(keepouts["usb_box"].size_mm)
        self.assertEqual(keepouts["usb_from_iface"].direction, (0.0, 1.0, 0.0))
        self.assertEqual(keepouts["usb_from_iface"].tongue_size_mm, (12.4, 6.6, 2.0))
        self.assertEqual(keepouts["usb_prism"].max_wall_recess_mm, 1.0)
        self.assertEqual(keepouts["battery"].size_mm, (50.0, 34.0, 10.0))
        self.assertEqual(ctx.fasteners[0].target_material_category, "thermoplastic")
        self.assertEqual(ctx.assembly_sequence[0].insert_dir, (0.0, 0.0, 0.0))
        self.assertEqual(ctx.assembly_sequence[1].fastener_ids, ("f1",))
        kcs = {k.id: k for k in ctx.kcs}
        self.assertEqual(kcs["kc_window"].view_axis, (0.0, -1.0, 0.0))
        self.assertEqual(kcs["kc_window"].measure_axis, (0.0, 0.0, 1.0))
        self.assertEqual(kcs["kc_gap"].kind, "clearance_range")
        self.assertEqual(ctx.homing.method, "hall_sensor_plus_magnet")
        self.assertEqual(ctx.actuators[0].kind, "stepper")
        self.assertEqual(ctx.external_interfaces[0].direction, (0.0, 1.0, 0.0))
        self.assertTrue(ctx.joints_declared and ctx.fasteners_declared and ctx.pcb_declared and ctx.assembly_sequence_declared)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(ctx, "version", "v02")
        with self.assertRaises(TypeError):
            operator.setitem(ctx.parts, "x", am.PartConfig())

        minimal = am.build_audit_context_from_manifest({"schema_version": 1, "parts": {"a": {}, "b": {"is_fastener": True}}})
        self.assertEqual((minimal.version, minimal.unit, minimal.clr_fit, minimal.contact_tol_mm), ("v01", "mm", 0.2, 0.15))
        self.assertEqual(minimal.clr_fit_source, am.CLR_FIT_GUIDELINE_SOURCE)
        self.assertEqual(minimal.contact_tol_source, am.CONTACT_TOL_GUIDELINE_SOURCE)
        self.assertFalse(minimal.requires_service_cover)
        self.assertIsNone(minimal.envelope_mm)
        self.assertFalse(minimal.joints_declared or minimal.fasteners_declared or minimal.pcb_declared)
        laser = am.build_audit_context_from_manifest(
            {"schema_version": 1, "default_process": "laser", "envelope_mm": {"x": 600, "y": 400}}
        )
        self.assertEqual(laser.envelope_mm, am.EnvelopeMM(600.0, 400.0, None))

    def test_tc02_invalid_manifests_are_rejected_with_messages(self) -> None:
        def mutated(change: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
            doc = _full_manifest()
            change(doc)
            return doc

        def set_path(*path_and_value: object) -> Callable[[Dict[str, Any]], None]:
            *path, value = path_and_value

            def change(doc: Dict[str, Any]) -> None:
                node: Any = doc
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = value
            return change

        cases: List[Tuple[str, Dict[str, Any], str]] = [
            ("unknown key", mutated(set_path("colour", "red")), "unknown keys ['colour']"),
            ("bool clr_fit", mutated(set_path("fab_overrides", "clr_fit", True)), "fab_overrides.clr_fit: must be a finite number"),
            ("bool tier", mutated(set_path("tier", True)), "tier: must be 1, 2, 3"),
            ("string tier", mutated(set_path("tier", "tier3")), "tier: must be 1, 2, 3"),
            ("NaN", mutated(set_path("envelope_mm", "x", float("nan"))), "envelope_mm.x: must be a finite number"),
            ("inf", mutated(set_path("resting_plane_z", float("inf"))), "resting_plane_z: must be a finite number"),
            ("-inf", mutated(set_path("payload", "min_cross_section_mm", float("-inf"))), "payload.min_cross_section_mm"),
            ("same pair", mutated(set_path("overlap_ok", 0, "parts", ["a", "a"])), "the 2 names must differ"),
            ("pair twice", mutated(lambda d: d["overlap_ok"].append(
                {"parts": ["gasket", "housing"], "reason": "again"})), "is listed twice"),
            ("3D without z", mutated(set_path("envelope_mm", "z", None)), "envelope_mm.z: is required"),
            ("zero insert_dir", mutated(set_path("assembly_sequence", 1, "insert_dir", [0, 0, 0])), "assembly_sequence[1].insert_dir: must be a unit vector"),
            ("parallel up_axis", mutated(set_path("keepouts", 2, "up_axis", [0, 1, 0])), "is (nearly) parallel"),
            ("tongue > overmold", mutated(set_path("keepouts", 2, "tongue_size_mm", [13.0, 2.6, 6.5])), "tongue_size_mm[0:2] must be <="),
            ("escape file", mutated(set_path("parts", "body_shell", "file", "../escape.stl")), "must be a relative path"),
            ("absolute file", mutated(set_path("parts", "body_shell", "file", "/etc/passwd")), "must be a relative path"),
            ("windows file", mutated(set_path("parts", "body_shell", "file", "C:\\x.stl")), "must be a relative path"),
            ("bad part key", mutated(set_path("parts", "bad key!", {})), "part key must match"),
            ("dotdot part key", mutated(set_path("parts", "a..b", {})), "part key must match"),
            ("bool schema", mutated(set_path("schema_version", True)), "schema_version: must be the integer 1"),
            ("no schema", mutated(lambda d: d.pop("schema_version")), "missing keys ['schema_version']"),
            ("bad unit", mutated(set_path("unit", "ft")), "unit: must be one of"),
            ("bad version", mutated(set_path("version", "CON")), "version:"),
            ("parent == child", mutated(set_path("joints", 0, "child", "motor")), "parent and child must differ"),
            ("limits conflict", mutated(set_path("joints", 1, "range_deg", [0, 180])), "conflicts with range_deg"),
            ("cylindrical limits", mutated(set_path("joints", 3, "limits", [0, 1])), "only allowed on revolute or linear"),
            ("joint id twice", mutated(set_path("joints", 1, "id", "rotor_drive")), "is used twice"),
            ("drive lock", mutated(set_path("joints", 0, "drive_lock", "glue")), "drive_lock: must be one of"),
            ("non-unit axis", mutated(set_path("joints", 1, "axis", [2, 0, 0])), "must be a unit vector"),
            ("io_plug no direction", mutated(lambda d: d["keepouts"][0].pop("direction")), "is required for io_plug"),
            ("prism not io_plug", mutated(set_path("keepouts", 2, "kind", "cots_max")), "'stepped_prism' is only allowed"),
            ("cylinder io_plug", mutated(set_path("keepouts", 3, "kind", "io_plug")), "must use 'box' or 'stepped_prism'"),
            ("box with diameter", mutated(set_path("keepouts", 4, "diameter_mm", 3.0)), "unknown keys ['diameter_mm']"),
            ("fastener kind", mutated(set_path("fasteners", 0, "target_kind", "glue")), "target_kind: must be one of"),
            ("fastener d", mutated(set_path("fasteners", 0, "nominal_d_mm", 0)), "nominal_d_mm: must be > 0"),
            ("step zero", mutated(set_path("assembly_sequence", 0, "step", 0)), "step: must be an integer >= 1"),
            ("kc min > max", mutated(set_path("kcs", 0, "min_mm", 3.0)), "min_mm must be <= max_mm"),
            ("print_up zero", mutated(set_path("parts", "body_shell", "print_up", [0, 0, 0])), "must not be the zero vector"),
            ("free_dirs", mutated(set_path("parts", "body_shell", "free_dirs", ["z"])), "free_dirs: must be a list of"),
            ("empty openings", mutated(set_path("parts", "body_shell", "hole_openings", [])), "must be null or a non-empty list"),
            ("payload extra", mutated(set_path("payload", "colour", "red")), "payload: unknown keys ['colour']"),
            ("tht negative", mutated(set_path("parts", "driver_pcb", "tht_lead_mm", -1.0)), "tht_lead_mm: must be >= 0"),
            ("surrogate", mutated(set_path("payload", "name", "\ud800")), "lone surrogate"),
            ("surrogate key", mutated(set_path("parts", "\udc80", {})), "lone surrogate"),
            ("not object", [], "document: must be a JSON object"),
        ]
        for name, doc, expected in cases:
            with self.subTest(case=name):
                errors = am.validate_audit_manifest(doc)
                self.assertTrue(any(expected in e for e in errors), errors)
                with self.assertRaises(am.AuditManifestValidationError) as ctx:
                    am.build_audit_context_from_manifest(doc)
                self.assertTrue(ctx.exception.errors)

        deep: Any = 1
        for _ in range(5000):
            deep = [deep]
        doc = _full_manifest()
        doc["payload"] = deep
        errors = am.validate_audit_manifest(doc)
        self.assertTrue(any("nesting is deeper than" in e for e in errors), errors)

        text_cases = {
            "duplicate key": ('{"schema_version": 1, "unit": "mm", "unit": "cm"}', "duplicate key"),
            "NaN literal": ('{"schema_version": 1, "resting_plane_z": NaN}', "invalid JSON"),
            "Infinity literal": ('{"schema_version": 1, "resting_plane_z": -Infinity}', "invalid JSON"),
            "deep 250": ('{"schema_version": 1, "payload": ' + "[" * 250 + "]" * 250 + "}", "nesting is deeper than"),
            "deep 100000": ('{"schema_version": 1, "payload": ' + "[" * 100000 + "]" * 100000 + "}", ""),
            "lone surrogate": ('{"schema_version": 1, "payload": {"name": "\\ud800"}}', "lone surrogate"),
            "tier text": ('{"schema_version": 1, "tier": "tier3"}', "tier: must be"),
            "bad utf-8": (None, "cannot read"),
        }
        for name, (text, expected) in text_cases.items():
            with self.subTest(case=name):
                path = self.base / "m.json"
                if text is None:
                    path.write_bytes(b'{"schema_version": 1, "version": "\xff"}')
                else:
                    path.write_text(text, encoding="utf-8", errors="surrogatepass")
                with self.assertRaises(am.AuditManifestValidationError) as ctx:
                    am.load_audit_manifest(path)
                self.assertTrue(any(expected in e for e in ctx.exception.errors), ctx.exception.errors)

    def test_tc03_native_project_to_context_and_cycle_fallback(self) -> None:
        library = self.base / "home" / ".monozukuri-next" / "library" / "machines"
        library.mkdir(parents=True)
        (library / "printer.json").write_text(json.dumps({"specs": {"clr_fit": {"value": 0.9}}}), encoding="utf-8")
        old_home = os.environ.get("MNX_HOME")
        os.environ["MNX_HOME"] = str(self.base / "home" / ".monozukuri-next")
        self.addCleanup(lambda: os.environ.__setitem__("MNX_HOME", old_home) if old_home is not None else os.environ.pop("MNX_HOME", None))

        project = {"title": "Cutlery stand", "tier": 2, "processes": ["fdm"]}
        params = _params_doc({
            "clr_fit": (0.3, "guideline"), "bed_x": (256.0, "standard"), "bed_y": (256.0, "standard"),
            "bed_z": (256.0, "standard"),
        })
        spec = {
            "tier": 2,
            "flows": {
                "energy": "none",
                "material": {"payload": "chopsticks", "min_cross_section_mm": 2.5},
                "signal_and_io": {
                    "homing": None,
                    "external_interfaces": [{"id": "usb", "part": "pcb", "dir": [0, 1, 0], "plug_w": 12.4, "plug_h": 6.6}],
                },
            },
            "datums": {"root": "base", "dfc": [["base", "lid", "hinge"]]},
            "joints_and_drives": [
                {"parent": "base", "child": "lid", "kind": "revolute", "axis": "x", "center_yz": [0.0, 50.0], "range_deg": [0, 110]},
            ],
            "keepouts": [{"id": "plug", "kind": "io_plug", "shape": "box", "origin_mm": [0, 40, 5],
                          "size_mm": [12.4, 6.6, 20], "interface_id": "usb"}],
            "assembly_sequence": [{"step": 1, "part": "base", "insert_dir": [0, 0, 0]},
                                  {"step": 2, "part": "lid", "insert_dir": [0, 0, -1], "service_cover": True}],
            "parts": {"pcb": {"role": "cots", "is_pcb": True}},
        }
        ctx = am.build_audit_context_from_native(project, params, spec)
        self.assertEqual((ctx.source_mode, ctx.version, ctx.tier, ctx.default_process), ("native", "v02", 2, "fdm"))
        self.assertEqual(ctx.clr_fit, 0.3)
        self.assertEqual(ctx.clr_fit_source, "params.fab.clr_fit (guideline)")
        self.assertEqual(ctx.envelope_mm, am.EnvelopeMM(256.0, 256.0, 256.0))
        self.assertEqual(ctx.envelope_source, "params.fab.bed_x/bed_y/bed_z")
        self.assertEqual(ctx.payload, am.Payload("chopsticks", 2.5, None))
        self.assertEqual(ctx.datum_root, "base")
        self.assertEqual(ctx.joints[0].id, "joint_01")
        self.assertEqual(ctx.joints[0].origin_mm, (0.0, 0.0, 50.0))
        self.assertEqual(ctx.joints[0].range_deg, (0.0, 110.0))
        self.assertEqual(ctx.external_interfaces[0].kind, am.NATIVE_UNSPECIFIED_KIND)
        self.assertEqual(ctx.external_interfaces[0].plug_w_mm, 12.4)
        self.assertEqual(ctx.keepouts[0].direction, (0.0, 1.0, 0.0))
        self.assertTrue(ctx.joints_declared and ctx.assembly_sequence_declared and ctx.pcb_declared)
        self.assertFalse(ctx.fasteners_declared or ctx.fab_fallback)
        self.assertIsNone(ctx.homing)

        given = am.build_audit_context_from_native(project, params, spec, evaluated_params={"clr_fit": 0.35, "bed_x": 200.0,
                                                                                              "bed_y": 200.0, "bed_z": 180.0})
        self.assertEqual((given.clr_fit, given.envelope_mm), (0.35, am.EnvelopeMM(200.0, 200.0, 180.0)))

        no_payload = copy.deepcopy(spec)
        no_payload["flows"]["material"] = {"payload": "none", "min_cross_section_mm": None}
        self.assertIsNone(am.build_audit_context_from_native(project, params, no_payload).payload)
        only_spec = am.build_audit_context_from_native({"processes": ["fdm", "laser"]}, _params_doc({}), None)
        self.assertEqual((only_spec.clr_fit_source, only_spec.envelope_mm, only_spec.default_process),
                         (am.CLR_FIT_GUIDELINE_SOURCE, None, None))
        self.assertEqual(only_spec.clr_fit, am.DEFAULT_CLR_FIT_MM)
        self.assertEqual(only_spec.contact_tol_source, am.CONTACT_TOL_GUIDELINE_SOURCE)

        cyclic = _params_doc({"clr_fit": (0.4, "guideline")}, params={
            "a": {"expr": "b + 1", "unit": "mm", "status": "calculated", "basis": "x", "label": "A"},
            "b": {"expr": "a + 1", "unit": "mm", "status": "calculated", "basis": "x", "label": "B"},
        })
        fallback = am.build_audit_context_from_native(project, cyclic, spec)
        self.assertTrue(fallback.fab_fallback)
        self.assertEqual(fallback.clr_fit, 0.4)
        self.assertEqual(fallback.clr_fit_source, "params.fab.clr_fit (guideline)")
        self.assertEqual(fallback.contact_tol_source, am.CONTACT_TOL_GUIDELINE_SOURCE)
        self.assertIsNone(fallback.envelope_mm)

        broken = copy.deepcopy(spec)
        broken["joints_and_drives"][0]["kind"] = "hinge"
        with self.assertRaises(am.AuditManifestValidationError) as raised:
            am.build_audit_context_from_native(project, params, broken)
        self.assertTrue(any(e.startswith("native: joints[0].kind") for e in raised.exception.errors))
        with self.assertRaises(am.AuditManifestValidationError):
            am.build_audit_context_from_native({"processes": ["printing"]}, params, spec)


class ChecksReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.added: List[str] = []

    def tearDown(self) -> None:
        for check_id in self.added:
            cr._REGISTRY.pop(check_id, None)

    def test_tc04_report_order_keys_modes_and_registry(self) -> None:
        findings = [
            _finding("K1", "advisory", ("b", "a"), (1.0, 0.0, 0.0), min_clearance_mm=0.1),
            _finding("K8-envelope", "unverified", ("a",), reason="envelope_not_given"),
            _finding("K1", "blocker", ("a", "b"), (5.0, 0.0, 0.0), intersection_volume_mm3=2.0),
            _finding("K1", "blocker", ("a", "b"), (1.0, 0.0, 0.0), intersection_volume_mm3=1.0),
            _finding("K8-mesh", "blocker", ("c",), None, is_watertight=False),
            _finding("K7-stale", "blocker", ("param:x",)),
            _finding("K9-graph", "blocker", (), None, component_count=2),
            _finding("K1", "blocker", ("a", "b"), None, intersection_volume_mm3=3.0),
            _finding("K1", "advisory", ("b", "a"), (1.0, 0.0, 0.0), min_clearance_mm=0.05),
        ]
        report = cr.assemble_checks_report("v01", findings, ["K1", "K8", "K9-graph", "K10-hole", "K1"])
        rows = report["findings"]
        self.assertEqual([(r["id"], r["severity"]) for r in rows], [
            ("K1", "blocker"), ("K1", "blocker"), ("K1", "blocker"), ("K7-stale", "blocker"), ("K8-mesh", "blocker"),
            ("K9-graph", "blocker"), ("K1", "advisory"), ("K1", "advisory"), ("K8-envelope", "unverified"),
        ])
        self.assertEqual([r["location_mm"] for r in rows[:3]], [[1.0, 0.0, 0.0], [5.0, 0.0, 0.0], None])
        self.assertEqual(rows[2]["measured"], {"intersection_volume_mm3": 3.0})
        self.assertEqual([r["measured"]["min_clearance_mm"] for r in rows[6:8]], [0.05, 0.1])
        self.assertEqual([r["finding_key"] for r in rows], [
            "K1:a+b:001", "K1:a+b:002", "K1:a+b:003", "K7-stale:param:x:001", "K8-mesh:c:001",
            "K9-graph:project:001", "K1:a+b:004", "K1:a+b:005", "K8-envelope:a:001",
        ])
        self.assertEqual([r["resolution_mode"] for r in rows], [
            "design_decision", "design_decision", "design_decision", "auto_repair", "auto_repair", "design_decision",
            "design_decision", "design_decision", "missing_context",
        ])
        self.assertTrue(all(set(r) == {"id", "finding_key", "severity", "resolution_mode", "parts", "location_mm",
                                        "measured", "rule", "suggested_action", "auto_section"} for r in rows))
        self.assertTrue(all("finding_key" not in r["measured"] and r["auto_section"] is None for r in rows))
        self.assertEqual(report["evaluated_checks"], ["K1", "K8", "K9-graph", "K10-hole"])
        self.assertEqual(set(report), {"schema_version", "version", "tier_evaluated", "gate_passed", "evaluated_checks",
                                       "summary", "findings"})
        expected_json = json.dumps(report, sort_keys=True)
        for seed in range(20):
            shuffled = list(findings)
            random.Random(seed).shuffle(shuffled)
            again = cr.assemble_checks_report("v01", shuffled, ["K1", "K8", "K9-graph", "K10-hole"])
            self.assertEqual(json.dumps(again, sort_keys=True), expected_json)
        reversed_report = cr.assemble_checks_report("v01", findings[::-1], ["K1", "K8", "K9-graph", "K10-hole"])
        self.assertEqual(json.dumps(reversed_report, sort_keys=True), expected_json)
        json.dumps(report, allow_nan=False)
        for bad in (
            lambda: cr.assemble_checks_report("v01", [_finding("K1", "fatal")], ["K1"]),
            lambda: cr.assemble_checks_report("v01", [_finding("K1", "blocker", value=float("nan"))], ["K1"]),
            lambda: cr.assemble_checks_report("v01", [{"id": "K1"}], ["K1"]),
            lambda: cr.assemble_checks_report("bad version", [], ["K1"]),
            lambda: cr.assemble_checks_report("v01", [], ["K1"], tier_evaluated="gold"),
            lambda: cr.assemble_checks_report("v01", [], "K1"),
        ):
            with self.assertRaises(ValueError):
                bad()

        def runner_a(assembly: object, context: object) -> List[CheckFinding]:
            return []

        def runner_b(assembly: object, context: object) -> List[CheckFinding]:
            return []

        self.added += ["TEST-free", "TEST-pro"]
        cr.register_checker("TEST-free", "free", runner_a)
        cr.register_checker("TEST-free", "free", runner_a)
        cr.register_checker("TEST-pro", "pro", runner_b, requires_manifest=True)
        for args, kwargs in (
            (("TEST-free", "free", runner_b), {}),
            (("TEST-free", "pro", runner_a), {}),
            (("TEST-free", "free", runner_a), {"requires_manifest": True}),
            (("", "free", runner_a), {}),
            (("TEST-x", "gold", runner_a), {}),
            (("TEST-x", "free", "not callable"), {}),
            (("K1", "pro", runner_a), {}),
            (("K0", "free", runner_a), {}),
        ):
            with self.subTest(args=args[:2], kwargs=kwargs):
                with self.assertRaises(ValueError):
                    cr.register_checker(*args, **kwargs)
        free_ids = [s.check_id for s in cr.list_checkers("free")]
        all_ids = [s.check_id for s in cr.list_checkers()]
        self.assertIn("TEST-free", free_ids)
        self.assertNotIn("TEST-pro", free_ids)
        self.assertTrue({"TEST-free", "TEST-pro"} <= set(all_ids))
        self.assertEqual([s.check_id for s in cr.list_checkers("pro")], all_ids)
        self.assertTrue(all(s.tier == "free" for s in cr.list_checkers("free")))
        self.assertEqual(cr.get_checker("TEST-pro"), cr.CheckerSpec("TEST-pro", "pro", runner_b, True))
        self.assertIsNone(cr.get_checker("TEST-none"))
        with self.assertRaises(ValueError):
            cr.list_checkers("gold")
        self.assertIs(cr.CheckFinding, CheckFinding)
        self.assertEqual(len(cr.FREE_CHECK_IDS), 4)
        self.assertEqual(len(cr.PRO_CHECK_IDS), 9)

    def test_tc05_unverified_is_never_pass_and_sub_ids_roll_up(self) -> None:
        evaluated = ["K1", "K8", "K9-graph", "K10-hole"]
        report = cr.assemble_checks_report("v01", [_finding("K8-envelope", "unverified", ("a",))], evaluated, tier_evaluated="free")
        self.assertEqual(report["summary"], {"blocker": 0, "advisory": 0, "pass": 3, "unverified": 1})
        self.assertTrue(report["gate_passed"])
        self.assertEqual(report["tier_evaluated"], "free")

        sub = cr.assemble_checks_report(
            "v01",
            [_finding("K0-homing", "advisory", ("motor",)), _finding("K9-rot", "unverified"), _finding("K7-stale", "blocker")],
            ["K0", "K9-graph", "K9-rot", "K10-sweep"],
        )
        self.assertEqual(sub["summary"], {"blocker": 1, "advisory": 1, "pass": 2, "unverified": 1})
        self.assertFalse(sub["gate_passed"])

        blocked = cr.assemble_checks_report("v01", [_finding("K1", "blocker", ("a", "b"))], evaluated)
        self.assertEqual(blocked["summary"], {"blocker": 1, "advisory": 0, "pass": 3, "unverified": 0})
        self.assertFalse(blocked["gate_passed"])
        clean = cr.assemble_checks_report("v01", [], evaluated)
        self.assertEqual(clean["summary"]["pass"], 4)
        self.assertTrue(clean["gate_passed"])


def _native_spec(**extra: Any) -> Dict[str, Any]:
    return {"tier": 2, "flows": {"signal_and_io": {}}, **extra}


class ReviewReproTests(unittest.TestCase):
    def test_review_repro_vector_length_does_not_overflow_or_underflow(self) -> None:
        for raw, expected in (([1e200, 0, 0], (1.0, 0.0, 0.0)), ([1e-200, 0, 0], (1.0, 0.0, 0.0)),
                              ([3e-170, 4e-170, 0], (0.6, 0.8, 0.0)), ([0, -1e300, 1e300], (0.0, -0.7071068, 0.7071068)),
                ([1.7e308, 1.7e308, 1.7e308], (0.5773503, 0.5773503, 0.5773503)),
                ([-1.7e308, 0, 5e-324], (-1.0, 0.0, 0.0))):
            with self.subTest(raw=raw):
                doc = {"schema_version": 1, "parts": {"p": {"print_up": raw}}}
                self.assertEqual(am.validate_audit_manifest(doc), [])
                got = am.build_audit_context_from_manifest(doc).parts["p"].print_up
                for g, e in zip(got, expected):
                    self.assertAlmostEqual(g, e, places=6)
        self.assertTrue(am.validate_audit_manifest({"schema_version": 1, "parts": {"p": {"print_up": [0, 0, 0]}}}))

    def test_review_repro_error_strings_never_carry_lone_surrogates(self) -> None:
        for doc in (
            {"schema_version": 1, "parts": {"\udc80": {"file": "\ud800"}}},
            {"schema_version": 1, "parts": {"\udc80": {}}},
            {"schema_version": 1, "payload": {"\ud800": 1}},
            {"schema_version": 1, "joints": [{"id": "\ud800", "parent": "a", "child": "b", "kind": "rigid"}]},
        ):
            with self.subTest(doc=ascii(doc)):
                errors = am.validate_audit_manifest(doc)
                self.assertTrue(errors)
                for error in errors:
                    error.encode("utf-8")
                with self.assertRaises(am.AuditManifestValidationError) as raised:
                    am.build_audit_context_from_manifest(doc)
                str(raised.exception).encode("utf-8")
                for error in raised.exception.errors:
                    error.encode("utf-8")

    def test_review_repro_fab_fallback_drops_non_positive_values(self) -> None:
        cyclic = _params_doc({"clr_fit": (-1.0, "guideline"), "bed_x": (0.0, "standard")}, params={
            "a": {"expr": "b + 1", "unit": "mm", "status": "calculated", "basis": "x", "label": "A"},
            "b": {"expr": "a + 1", "unit": "mm", "status": "calculated", "basis": "x", "label": "B"},
        })
        ctx = am.build_audit_context_from_native({"processes": ["fdm"]}, cyclic, _native_spec())
        self.assertTrue(ctx.fab_fallback)
        self.assertEqual(ctx.clr_fit, am.DEFAULT_CLR_FIT_MM)
        self.assertEqual(ctx.clr_fit_source, am.CLR_FIT_GUIDELINE_SOURCE)
        self.assertIsNone(ctx.envelope_mm)

    def test_review_repro_native_alias_and_canonical_key_together_are_rejected(self) -> None:
        pairs = (("dir", [1, 0, 0], "direction", [0, 1, 0]), ("plug_w", 12.0, "plug_w_mm", 13.0),
                 ("plug_h", 6.0, "plug_h_mm", 7.0), ("tongue_depth", 6.0, "tongue_depth_mm", 7.0))
        for alias, a_value, canonical, c_value in pairs:
            for order in ((alias, a_value, canonical, c_value), (canonical, c_value, alias, a_value)):
                with self.subTest(order=order[::2]):
                    item: Dict[str, Any] = {"id": "u", "part": "pcb"}
                    item[order[0]] = order[1]
                    item[order[2]] = order[3]
                    spec = _native_spec(flows={"signal_and_io": {"external_interfaces": [item]}})
                    with self.assertRaises(am.AuditManifestValidationError) as raised:
                        am.build_audit_context_from_native({"processes": ["fdm"]}, _params_doc({}), spec)
                    self.assertTrue(any(alias in e and canonical in e for e in raised.exception.errors),
                                    raised.exception.errors)

    def test_review_repro_native_service_cover_counts_assembly_sequence_parts(self) -> None:
        def ctx(**extra: Any) -> am.AuditContext:
            return am.build_audit_context_from_native({"processes": ["fdm"]}, _params_doc({}), _native_spec(**extra))

        three = [{"step": 1, "part": "base", "insert_dir": [0, 0, 0]},
                 {"step": 2, "part": "board", "insert_dir": [0, 0, -1]},
                 {"step": 3, "part": "lid", "insert_dir": [0, 0, -1], "service_cover": True}]
        self.assertTrue(ctx(assembly_sequence=three).requires_service_cover)
        self.assertFalse(ctx(assembly_sequence=three[:1]).requires_service_cover)
        self.assertFalse(ctx().requires_service_cover)
        screwed = [three[0], {"step": 2, "part": "m3", "insert_dir": [0, 0, -1]}]
        fasteners = [{"id": "f", "fastener_part": "m3", "target_part": "base", "nominal_d_mm": 3.0,
                      "target_kind": "tapped", "engagement_mm": 5.0}]
        self.assertFalse(ctx(assembly_sequence=screwed, fasteners=fasteners).requires_service_cover)
        declared = ctx(assembly_sequence=three, parts={"base": {}})
        self.assertFalse(declared.requires_service_cover)

    def test_review_repro_report_rejects_malformed_findings(self) -> None:
        def make(**change: Any) -> CheckFinding:
            return dataclasses.replace(_finding("K1", "blocker", ("a", "b"), (1.0, 2.0, 3.0)), **change)

        for name, finding in (
            ("unhashable severity", make(severity=["blocker"])),
            ("None in location", make(location_mm=(1.0, None, 2.0))),
            ("text in location", make(location_mm=("1", 2.0, 3.0))),
            ("bool in location", make(location_mm=(True, 2.0, 3.0))),
            ("two numbers", make(location_mm=(1.0, 2.0))),
            ("parts as text", make(parts="motor")),
            ("parts with a number", make(parts=("a", 3))),
            ("empty part name", make(parts=("a", ""))),
            ("empty id", make(id="")),
            ("id not text", make(id=3)),
        ):
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    cr.assemble_checks_report("v01", [finding], ["K1"])


def _box(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> Any:
    return Pos((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2) * Box(x1 - x0, y1 - y0, z1 - z0)


def _labelled(name: str, shape: Any) -> Any:
    shape.label = name
    return shape


def _write_step(path: Path, named: Sequence[Tuple[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    export_step(Compound(children=[_labelled(n, s) for n, s in named], label=path.stem), str(path))
    return path


def _open_box_mesh(extents: Sequence[float] = (10.0, 10.0, 10.0), offset: Sequence[float] = (0.0, 0.0, 0.0)) -> Any:
    mesh = trimesh.creation.box(extents=list(extents))
    mesh.apply_translation(offset)
    return trimesh.Trimesh(vertices=mesh.vertices, faces=mesh.faces[1:], process=True)


def _ctx(**doc: Any) -> am.AuditContext:
    return am.build_audit_context_from_manifest({"schema_version": 1, **doc})


@_cad_case
class GeometryCadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assembly(self, named: Sequence[Tuple[str, Any]], context: Optional[am.AuditContext] = None) -> Any:
        return gio.load_assembly(_write_step(self.base / "asm.step", named), context)

    def _ids(self, findings: Sequence[CheckFinding]) -> List[Tuple[str, str]]:
        return [(f.id, f.severity) for f in findings]

    def test_core_checkers_register_as_free_tier(self) -> None:
        first = cc.register_core_checkers()
        second = cc.register_core_checkers()
        self.assertEqual(first, second)
        self.assertEqual([s.check_id for s in first], list(cr.FREE_CHECK_IDS))
        self.assertTrue(all(s.tier == "free" and not s.requires_manifest for s in first))
        self.assertEqual([s.check_id for s in cr.list_checkers("free")][:4], list(cr.FREE_CHECK_IDS))

    def test_tc06_step_children_labels_duplicates_and_merge(self) -> None:
        anonymous = _box(40, 45, 0, 5, 0, 5)
        step = self.base / "asm.step"
        step.parent.mkdir(parents=True, exist_ok=True)
        export_step(Compound(children=[
            _labelled("flange", _box(0, 10, 0, 10, 0, 10)),
            _labelled("standoff", _box(20, 25, 0, 5, 0, 5)),
            _labelled("standoff", _box(30, 35, 0, 5, 0, 5)),
            anonymous,
            _labelled("sub", Compound(children=[_labelled("", _box(50, 55, 0, 5, 0, 5))])),
        ], label="motor_mount"), str(step))
        asm = gio.load_assembly(step)
        self.assertEqual([p.part_key for p in asm.parts], ["flange", "standoff", "standoff__2", "motor_mount", "sub"])
        self.assertTrue(all(p.manifold_valid and p.manifold_status == "NoError" for p in asm.parts))
        self.assertTrue(all(p.source_format == "step" and p.brep_solid is not None for p in asm.parts))
        self.assertAlmostEqual(asm.part_map["flange"].volume_mm3, 1000.0, places=6)
        self.assertEqual(asm.part_map["standoff__2"].aabb_min_mm, (30.0, 0.0, 0.0))
        self.assertTrue(asm.part_map["flange"].trimesh_mesh.is_watertight)

        verts, tris = _box(0, 10, 0, 10, 0, 10).tessellate(gio.TESSELLATION_TOL_MM, gio.TESSELLATION_ANGULAR_RAD)
        raw = manifold3d.Mesh(vert_properties=np.array([[v.X, v.Y, v.Z] for v in verts], dtype=np.float32),
                              tri_verts=np.array(tris, dtype=np.uint32))
        self.assertNotEqual(manifold3d.Manifold(raw).status(), manifold3d.Error.NoError)
        raw.merge()
        self.assertEqual(manifold3d.Manifold(raw).status(), manifold3d.Error.NoError)

        single = self.base / "lone_part.step"
        export_step(_box(0, 1, 0, 1, 0, 1), str(single))
        self.assertEqual([p.part_key for p in gio.load_assembly(single).parts], ["lone_part"])
        ctx = _ctx(parts={"bracket": {"file": "lone_part.step"}})
        self.assertEqual([p.part_key for p in gio.load_assembly(single, ctx).parts], ["bracket"])
        self.assertEqual(gio.sanitize_part_key("本体 ケース"), "part")
        self.assertEqual(gio.sanitize_part_key("..a b/c.."), "a_b_c")

    def test_tc07_single_stl_inch_to_mm(self) -> None:
        stl = self.base / "cube.stl"
        trimesh.creation.box(extents=[1.0, 1.0, 1.0]).export(str(stl))
        asm = gio.load_assembly(stl, _ctx(unit="inch"))
        part = asm.part_map["cube"]
        self.assertEqual(asm.unit_applied, "inch")
        np.testing.assert_allclose(part.trimesh_mesh.extents, [25.4, 25.4, 25.4], atol=1e-9)
        np.testing.assert_allclose(np.array(part.aabb_max_mm) - np.array(part.aabb_min_mm), [25.4] * 3, atol=1e-5)
        self.assertIsNone(part.brep_solid)
        self.assertEqual(part.source_format, "stl")
        self.assertTrue(part.manifold_valid)
        self.assertAlmostEqual(part.volume_mm3, 25.4 ** 3, delta=1e-2)
        self.assertEqual(gio.load_assembly(stl).part_map["cube"].trimesh_mesh.extents.tolist(), [1.0, 1.0, 1.0])

        scene = trimesh.Scene()
        scene.add_geometry(trimesh.creation.box(extents=[1, 1, 1]), node_name="left")
        scene.add_geometry(trimesh.creation.box(extents=[1, 1, 1]), node_name="right",
                           transform=trimesh.transformations.translation_matrix([5, 0, 0]))
        three = self.base / "pair.3mf"
        scene.export(str(three))
        parts = gio.load_assembly(three, _ctx(unit="cm")).parts
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(p.source_format == "3mf" and p.manifold_valid for p in parts))
        np.testing.assert_allclose(sorted(p.aabb_min_mm[0] for p in parts), [-5.0, 45.0], atol=1e-5)

    def test_tc08_path_boundary_and_empty_folder(self) -> None:
        root = self.base / "input"
        root.mkdir()
        outside = self.base / "outside.stl"
        trimesh.creation.box(extents=[1, 1, 1]).export(str(outside))
        (root / "linked.stl").symlink_to(outside)
        with self.assertRaises(gio.GeometryPathError):
            gio.load_assembly(root)
        (root / "linked.stl").unlink()
        trimesh.creation.box(extents=[1, 1, 1]).export(str(root / "ok.stl"))
        escape = dataclasses.replace(_ctx(), parts={"evil": am.PartConfig(file="../outside.stl")})
        with self.assertRaises(gio.GeometryPathError):
            gio.load_assembly(root, escape)
        absolute = dataclasses.replace(_ctx(), parts={"evil": am.PartConfig(file=str(outside))})
        with self.assertRaises(gio.GeometryPathError):
            gio.load_assembly(root, absolute)
        (root / "sub").mkdir()
        (root / "sub" / "hop.stl").symlink_to(outside)
        hop = dataclasses.replace(_ctx(), parts={"evil": am.PartConfig(file="sub/hop.stl")})
        with self.assertRaises(gio.GeometryPathError):
            gio.load_assembly(root, hop)
        self.assertTrue(am.validate_audit_manifest({"schema_version": 1, "parts": {"evil": {"file": "../outside.stl"}}}))
        declared = gio.load_assembly(root, _ctx(parts={"base": {"file": "ok.stl"}}))
        self.assertEqual([p.part_key for p in declared.parts], ["base"])
        missing = dataclasses.replace(_ctx(), parts={"ghost": am.PartConfig(file="ghost.stl")})
        with self.assertRaises(gio.GeometryLoadError):
            gio.load_assembly(root, missing)

        empty = self.base / "empty"
        empty.mkdir()
        (empty / "notes.txt").write_text("not a model", encoding="utf-8")
        with self.assertRaises(gio.GeometryLoadError):
            gio.load_assembly(empty)
        with self.assertRaises(gio.GeometryLoadError):
            gio.load_assembly(empty / "notes.txt")

    def test_tc09_k1_flange_standoff_overlap_blocker(self) -> None:
        asm = self._assembly([
            ("motor_flange", _box(-42.0, -34.2, -4.0, 4.0, 0.0, 1.0)),
            ("standoff", _box(-35.2, -31.2, -3.0, 3.0, -10.0, 0.5)),
        ])
        findings = cc.check_k1(asm, _ctx())
        self.assertEqual(self._ids(findings), [("K1", "blocker")])
        f = findings[0]
        self.assertEqual(f.parts, ("motor_flange", "standoff"))
        self.assertAlmostEqual(f.measured["intersection_volume_mm3"], 1.0 * 6.0 * 0.5, places=3)
        self.assertGreater(f.measured["intersection_volume_mm3"], cc.V_STATIC_MIN_MM3)
        self.assertAlmostEqual(f.location_mm[0], -34.7, places=3)
        report = cr.assemble_checks_report("v01", findings, ["K1"])
        self.assertEqual(report["findings"][0]["resolution_mode"], "design_decision")
        self.assertEqual(report["findings"][0]["finding_key"], "K1:motor_flange+standoff:001")

    def test_tc10_k1_face_contact_is_silent_and_one_micron_is_caught(self) -> None:
        touching = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(10, 20, 0, 10, 0, 10))])
        self.assertEqual(cc.check_k1(touching, _ctx()), [])
        sunk = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(9.999, 19.999, 0, 10, 0, 10))])
        findings = cc.check_k1(sunk, _ctx())
        self.assertEqual(self._ids(findings), [("K1", "blocker")])
        self.assertAlmostEqual(findings[0].measured["intersection_volume_mm3"], 0.1, delta=1e-3)
        mesh_root = self.base / "meshes"
        mesh_root.mkdir()
        export_stl(_box(0, 10, 0, 10, 0, 10), str(mesh_root / "a.stl"))
        export_stl(_box(10, 20, 0, 10, 0, 10), str(mesh_root / "b.stl"))
        self.assertEqual(cc.check_k1(gio.load_assembly(mesh_root), _ctx()), [])

    def test_tc11_k1_overlap_ok_limits_and_thread_engagement(self) -> None:
        def pair(overlap: float) -> Any:
            return self._assembly([("gasket", _box(0, 10, 0, 10, 0, 10)), ("housing", _box(10 - overlap, 20, 0, 10, 0, 10))])

        allowed = _ctx(overlap_ok=[{"parts": ["housing", "gasket"], "max_volume_mm3": 15.0, "reason": "foam gasket"}])
        self.assertEqual(cc.check_k1(pair(0.05), allowed), [])
        over = cc.check_k1(pair(0.2), allowed)
        self.assertEqual(self._ids(over), [("K1", "blocker")])
        self.assertAlmostEqual(over[0].measured["intersection_volume_mm3"], 20.0, places=3)
        self.assertEqual(over[0].measured["overlap_ok_max_volume_mm3"], 15.0)
        unlimited = _ctx(overlap_ok=[{"parts": ["gasket", "housing"], "reason": "press fit"}])
        self.assertEqual(cc.check_k1(pair(0.2), unlimited), [])

        screw = Pos(5, 5, 4) * Cylinder(1.5, 12, align=(Align.CENTER, Align.CENTER, Align.MIN))
        asm = self._assembly([
            ("block", _box(0, 10, 0, 10, 0, 10)),
            ("screw", screw),
            ("cover", _box(4, 6, 4, 6, 15, 17)),
        ])
        thread = _ctx(fasteners=[{"id": "m3", "fastener_part": "screw", "target_part": "block", "nominal_d_mm": 3.0,
                                  "target_kind": "tapped", "engagement_mm": 6.0}])
        findings = cc.check_k1(asm, thread)
        self.assertEqual([(f.id, f.severity, f.parts) for f in findings], [("K1", "blocker", ("cover", "screw"))])
        bare = cc.check_k1(asm, _ctx())
        self.assertIn(("block", "screw"), [f.parts for f in bare if f.severity == "blocker"])
        short = _ctx(fasteners=[{"id": "m3", "fastener_part": "screw", "target_part": "block", "nominal_d_mm": 3.0,
                                 "target_kind": "tapped", "engagement_mm": 2.0}])
        self.assertIn(("block", "screw"), [f.parts for f in cc.check_k1(asm, short) if f.severity == "blocker"])

    def test_tc12_k1_narrow_clearance_advisory_unless_joined(self) -> None:
        asm = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(10.12, 20, 0, 10, 0, 10))])
        findings = cc.check_k1(asm, _ctx())
        self.assertEqual(self._ids(findings), [("K1", "advisory")])
        self.assertAlmostEqual(findings[0].measured["min_clearance_mm"], 0.12, places=4)
        self.assertEqual(findings[0].rule["source"], am.CLR_FIT_GUIDELINE_SOURCE)
        self.assertEqual(findings[0].rule["limit"], "clearance >= 0.200 mm")
        self.assertAlmostEqual(findings[0].location_mm[0], 10.06, places=3)
        joined = _ctx(joints=[{"id": "j", "parent": "a", "child": "b", "kind": "rigid"}])
        self.assertEqual(cc.check_k1(asm, joined), [])
        screwed = _ctx(fasteners=[{"id": "f", "target_part": "a", "through_parts": ["b"], "nominal_d_mm": 3.0,
                                   "target_kind": "tapped", "engagement_mm": 5.0}])
        self.assertEqual(cc.check_k1(asm, screwed), [])
        self.assertEqual(cc.check_k1(asm, _ctx(fab_overrides={"clr_fit": 0.1})), [])
        mesh_root = self.base / "meshes"
        mesh_root.mkdir()
        export_stl(_box(0, 10, 0, 10, 0, 10), str(mesh_root / "a.stl"))
        export_stl(_box(10.12, 20, 0, 10, 0, 10), str(mesh_root / "b.stl"))
        mesh_findings = cc.check_k1(gio.load_assembly(mesh_root), _ctx())
        self.assertEqual(self._ids(mesh_findings), [("K1", "advisory")])
        self.assertAlmostEqual(mesh_findings[0].measured["min_clearance_mm"], 0.12, delta=1e-4)

    def test_tc13_k1_invalid_mesh_is_unverified_not_pass(self) -> None:
        broken = gio.part_from_mesh("broken", _open_box_mesh(offset=(5, 5, 5)), self.base / "broken.stl")
        good = gio.part_from_mesh("good", trimesh.creation.box(extents=[10, 10, 10]), self.base / "good.stl")
        self.assertFalse(broken.manifold_valid)
        self.assertEqual(broken.manifold.volume(), 0.0)
        findings = cc.check_k1(gio.make_assembly([broken, good]), _ctx())
        self.assertEqual(self._ids(findings), [("K1", "unverified")])
        self.assertEqual(findings[0].measured["reason"], "invalid_manifold")
        self.assertEqual(findings[0].parts, ("broken",))
        report = cr.assemble_checks_report("v01", findings, ["K1"])
        self.assertEqual((report["summary"]["pass"], report["findings"][0]["resolution_mode"]), (0, "missing_context"))

    def test_tc14_k8_valid_solid_passes_and_broken_brep_blocks(self) -> None:
        ctx = _ctx(envelope_mm={"x": 256, "y": 256, "z": 256})
        self.assertEqual(cc.check_k8(self._assembly([("plate", _box(0, 50, 0, 50, 0, 5))]), ctx), [])

        from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing
        from OCP.TopoDS import TopoDS

        sewing = BRepBuilderAPI_Sewing(1e-6)
        for face in _box(0, 10, 0, 10, 0, 10).faces()[:-1]:
            sewing.Add(face.wrapped)
        sewing.Perform()
        open_solid = Solid(BRepBuilderAPI_MakeSolid(TopoDS.Shell(sewing.SewedShape())).Solid())
        bad = gio.part_from_brep("open_shell", open_solid, self.base / "open.step")
        findings = cc.check_k8(gio.make_assembly([bad]), ctx)
        self.assertIn(("K8-brep", "blocker"), self._ids(findings))
        brep = next(f for f in findings if f.id == "K8-brep")
        self.assertFalse(brep.measured["brep_check_valid"])
        modes = {r["id"]: r["resolution_mode"] for r in cr.assemble_checks_report("v01", findings, ["K8"])["findings"]}
        self.assertEqual(modes["K8-brep"], "auto_repair")

        inverted = Solid(_box(0, 10, 0, 10, 0, 10).wrapped.Reversed())
        flipped = cc.check_k8(gio.make_assembly([gio.part_from_brep("inverted", inverted, self.base / "inv.step")]), ctx)
        self.assertIn(("K8-brep", "blocker"), self._ids(flipped))

    def test_tc15_k8_non_watertight_mesh_blocks(self) -> None:
        stl = self.base / "switch_cover.stl"
        _open_box_mesh().export(str(stl))
        findings = cc.check_k8(gio.load_assembly(stl), _ctx(envelope_mm={"x": 256, "y": 256, "z": 256}))
        mesh = [f for f in findings if f.id == "K8-mesh"]
        self.assertEqual([(f.severity, f.parts) for f in mesh], [("blocker", ("switch_cover",))])
        self.assertFalse(mesh[0].measured["is_watertight"])
        self.assertFalse(mesh[0].measured["manifold_valid"])
        row = next(r for r in cr.assemble_checks_report("v01", findings, ["K8"])["findings"] if r["id"] == "K8-mesh")
        self.assertEqual(row["resolution_mode"], "auto_repair")

    def test_tc16_k8_envelope_excess_rotation_and_minus_z(self) -> None:
        tall = self._assembly([("stand", _box(0, 50, 0, 50, 0, 264.5))])
        findings = cc.check_k8(tall, _ctx(default_process="fdm", envelope_mm={"x": 256, "y": 256, "z": 256}))
        self.assertEqual(self._ids(findings), [("K8-envelope", "blocker")])
        self.assertEqual(findings[0].measured["excess_mm"], {"x": 0.0, "y": 0.0, "z": 8.5})
        self.assertEqual(findings[0].measured["part_dims_mm"], [50.0, 50.0, 264.5])
        self.assertEqual(cr.assemble_checks_report("v01", findings, ["K8"])["findings"][0]["resolution_mode"], "design_decision")

        env = {"x": 100, "y": 200, "z": 100}
        turned = self._assembly([("flat", _box(0, 180, 0, 80, 0, 50))])
        self.assertEqual(cc.check_k8(turned, _ctx(envelope_mm=env)), [])
        lying = self._assembly([("lying", _box(0, 90, 0, 60, 0, 180))])
        self.assertEqual(self._ids(cc.check_k8(lying, _ctx(envelope_mm=env))), [("K8-envelope", "blocker")])
        self.assertEqual(cc.check_k8(lying, _ctx(envelope_mm=env, parts={"lying": {"print_up": "x"}})), [])
        np.testing.assert_allclose(cc._rotation_to_z((0.0, 0.0, -1.0)), np.diag([1.0, -1.0, -1.0]))
        np.testing.assert_allclose(cc._rotation_to_z((1.0, 0.0, 0.0)) @ np.array([1.0, 0.0, 0.0]), [0.0, 0.0, 1.0], atol=1e-12)
        upside = self._assembly([("upside", _box(0, 90, 0, 150, 0, 80))])
        self.assertEqual(cc.check_k8(upside, _ctx(envelope_mm=env, parts={"upside": {"print_up": "-z"}})), [])
        skewed = _ctx(envelope_mm=env, parts={"upside": {"print_up": [0.0, 1.0, 1.0]}})
        self.assertIn(("K8-envelope", "blocker"), self._ids(cc.check_k8(upside, skewed)))

    def test_tc17_k8_missing_envelope_and_mesh_only_are_unverified(self) -> None:
        plate = self._assembly([("plate", _box(0, 50, 0, 50, 0, 5))])
        findings = cc.check_k8(plate, _ctx(envelope_mm=None))
        self.assertEqual(self._ids(findings), [("K8-envelope", "unverified")])
        self.assertEqual(findings[0].measured["reason"], "envelope_not_given")
        stl = self.base / "mesh_only.stl"
        trimesh.creation.box(extents=[20, 20, 20]).export(str(stl))
        mesh_findings = cc.check_k8(gio.load_assembly(stl), _ctx(envelope_mm={"x": 256, "y": 256, "z": 256}))
        self.assertEqual(self._ids(mesh_findings), [("K8-brep", "unverified")])
        self.assertEqual(mesh_findings[0].measured["reason"], "no_brep_mesh_only_input")
        summary = cr.assemble_checks_report("v01", mesh_findings, ["K8"])["summary"]
        self.assertEqual((summary["pass"], summary["unverified"]), (0, 1))
        cots = self._assembly([("motor", _box(0, 300, 0, 10, 0, 10))])
        self.assertEqual(cc.check_k8(cots, _ctx(envelope_mm={"x": 256, "y": 256, "z": 256}, parts={"motor": {"role": "cots"}})), [])

    def test_tc18_k9_connected_passes_and_floating_parts_block(self) -> None:
        connected = self._assembly([
            ("base", _box(-50, 50, -50, 50, 0, 5)),
            ("post", _box(-5, 5, -5, 5, 5, 55)),
            ("lid", _box(-15, 15, -15, 15, 57, 60)),
        ])
        fastened = _ctx(fasteners=[{"id": "f", "target_part": "post", "through_parts": ["lid"], "nominal_d_mm": 3.0,
                                    "target_kind": "tapped", "engagement_mm": 6.0}])
        self.assertEqual(cc.check_k9_graph(connected, fastened), [])

        floating = self._assembly([
            ("body", _box(-30, 30, -20, 20, 0, 40)),
            ("front_plate", _box(-30, 30, -22, -20, 0, 40)),
            ("front_bezel", _box(-25, 25, -25.5, -23.5, 5, 35)),
            ("handlebar_clamp", _box(50, 70, -10, 10, 0, 10)),
        ])
        findings = cc.check_k9_graph(floating, _ctx())
        self.assertEqual(self._ids(findings), [("K9-graph", "blocker"), ("K9-graph", "blocker")])
        by_part = {f.parts: f for f in findings}
        bezel = by_part[("front_bezel",)]
        clamp = by_part[("handlebar_clamp",)]
        self.assertAlmostEqual(bezel.measured["min_gap_mm"], 1.5, places=4)
        self.assertEqual(bezel.measured["nearest_pair"], ["front_bezel", "front_plate"])
        self.assertAlmostEqual(bezel.location_mm[1], -22.75, places=3)
        self.assertAlmostEqual(clamp.measured["min_gap_mm"], 20.0, places=4)
        self.assertEqual(clamp.measured["main_component"], ["body", "front_plate"])
        self.assertEqual(clamp.measured["component_count"], 3)
        self.assertAlmostEqual(clamp.location_mm[0], 40.0, places=3)
        rooted = cc.check_k9_graph(floating, dataclasses.replace(_ctx(), datum_root="handlebar_clamp"))
        self.assertEqual(sorted(f.parts for f in rooted), [("body", "front_plate"), ("front_bezel",)])

    def test_tc19_k9_reference_tolerance_fastener_and_missing_part(self) -> None:
        named = [("base", _box(0, 20, 0, 20, 0, 5)), ("desk", _box(-100, 100, -100, 100, -50, -40))]
        self.assertEqual(cc.check_k9_graph(self._assembly(named), _ctx(parts={"desk": {"is_reference": True}})), [])
        self.assertEqual(self._ids(cc.check_k9_graph(self._assembly(named), _ctx())), [("K9-graph", "blocker")])

        mesh_root = self.base / "meshes"
        mesh_root.mkdir()
        export_stl(_box(0, 10, 0, 10, 0, 10), str(mesh_root / "a.stl"))
        export_stl(_box(10.15, 20, 0, 10, 0, 10), str(mesh_root / "b.stl"))
        self.assertEqual(cc.check_k9_graph(gio.load_assembly(mesh_root), _ctx()), [])
        exact = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(10.15, 20, 0, 10, 0, 10))])
        self.assertEqual(cc.check_k9_graph(exact, _ctx()), [])
        wider = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(10.2, 20, 0, 10, 0, 10))])
        self.assertEqual(self._ids(cc.check_k9_graph(wider, _ctx())), [("K9-graph", "blocker")])

        apart = self._assembly([("a", _box(0, 10, 0, 10, 0, 10)), ("b", _box(15, 25, 0, 10, 0, 10))])
        bolted = _ctx(fasteners=[{"id": "f", "fastener_part": None, "target_part": "a", "through_parts": ["b"],
                                  "nominal_d_mm": 3.0, "target_kind": "through_nut", "engagement_mm": 4.0}])
        self.assertEqual(cc.check_k9_graph(apart, bolted), [])

        ghost = _ctx(joints=[{"id": "j", "parent": "a", "child": "ghost_part", "kind": "rigid"}])
        findings = cc.check_k9_graph(apart, ghost)
        self.assertEqual(self._ids(findings), [("K9-graph", "unverified")])
        self.assertEqual(findings[0].measured, {"reason": "referenced_part_not_loaded", "missing_parts": ["ghost_part"]})

        broken = gio.part_from_mesh("broken", _open_box_mesh(offset=(40, 0, 0)), self.base / "broken.stl")
        solid = gio.part_from_mesh("solid", trimesh.creation.box(extents=[10, 10, 10]), self.base / "solid.stl")
        lonely = cc.check_k9_graph(gio.make_assembly([broken, solid]), _ctx())
        self.assertEqual(self._ids(lonely), [("K9-graph", "unverified")])

    def _stand(self, floor_cut: Optional[Any] = None, *, top: bool = True) -> Any:
        outer = _box(-30, 30, -20, 20, 0, 50)
        inner = _box(-28, 28, -18, 18, 2, 48 if top else 51)
        shell = outer - inner
        if floor_cut is not None:
            shell = shell - floor_cut
        return shell

    def test_tc20_k10_hole_through_floor_under_a_top_plate_and_rib_islands(self) -> None:
        payload = {"name": "chopsticks", "min_cross_section_mm": 2.5}
        hole = Pos(10, 0, 1) * Cylinder(4.5, 6)
        asm = self._assembly([("stand", self._stand(hole))])
        findings = cc.check_k10_hole(asm, _ctx(payload=payload))
        self.assertEqual(self._ids(findings), [("K10-hole", "blocker")])
        f = findings[0]
        self.assertAlmostEqual(f.measured["max_inscribed_diameter_mm"], 9.0, delta=0.05)
        self.assertEqual(f.measured["opening_count"], 1)
        np.testing.assert_allclose(f.location_mm, [10.0, 0.0, 0.0], atol=0.05)
        self.assertEqual(cr.assemble_checks_report("v01", findings, ["K10-hole"])["findings"][0]["resolution_mode"],
                         "design_decision")

        window = _box(-15, 15, -15, 15, -1, 3)
        ribs = _box(-1, 1, -15, 15, 0, 2) + _box(-15, 15, -1, 1, 0, 2)
        ribbed = self._assembly([("tray", self._stand(window) + ribs)])
        rib_findings = cc.check_k10_hole(ribbed, _ctx(payload={"min_cross_section_mm": 10.0}))
        self.assertEqual(self._ids(rib_findings), [("K10-hole", "blocker")])
        self.assertAlmostEqual(rib_findings[0].measured["max_inscribed_diameter_mm"], 14.0, delta=0.05)
        self.assertEqual(rib_findings[0].measured["opening_count"], 4)
        self.assertEqual(cc.check_k10_hole(ribbed, _ctx(payload={"min_cross_section_mm": 16.5})), [])

        open_top = self._assembly([("cup", self._stand(top=False))])
        self.assertEqual(self._ids(cc.check_k10_hole(open_top, _ctx(payload=payload))), [("K10-hole", "blocker")])
        drop_only = _ctx(payload=payload, parts={"cup": {"hole_openings": [{"axis": "-z"}]}})
        self.assertEqual(cc.check_k10_hole(open_top, drop_only), [])
        self.assertEqual(cc.check_k10_hole(asm, _ctx(payload=None)), [])

    def test_tc21_k10_advisory_band_small_slit_and_blind_hole(self) -> None:
        payload = {"name": "chopsticks", "min_cross_section_mm": 2.5}
        floor_only = {"stand": {"hole_openings": [{"axis": "-z"}]}}

        def stand_with(cut: Any) -> Any:
            return self._assembly([("stand", self._stand(cut))])

        advisory = cc.check_k10_hole(stand_with(_box(-1.1, 1.1, -10, 10, -1, 3)), _ctx(payload=payload, parts=floor_only))
        self.assertEqual(self._ids(advisory), [("K10-hole", "advisory")])
        self.assertAlmostEqual(advisory[0].measured["max_inscribed_diameter_mm"], 2.2, delta=0.02)
        self.assertEqual(cc.check_k10_hole(stand_with(_box(-0.9, 0.9, -10, 10, -1, 3)), _ctx(payload=payload, parts=floor_only)), [])
        blind = Pos(10, 0, -1) * Cylinder(4.5, 3)
        self.assertEqual(cc.check_k10_hole(stand_with(blind), _ctx(payload=payload, parts=floor_only)), [])
        self.assertEqual(cc.check_k10_hole(stand_with(blind), _ctx(payload=payload)), [])
        shallow_slab = {"stand": {"hole_openings": [{"axis": "-z", "slab_depth_mm": 0.5}]}}
        self.assertEqual(cc.check_k10_hole(stand_with(blind), _ctx(payload=payload, parts=shallow_slab)), [])

    def test_tc22_k10_fastener_holes_are_skipped_and_missing_size_is_unverified(self) -> None:
        payload = {"name": "chopsticks", "min_cross_section_mm": 2.5}
        stand = self._stand(Pos(10, 0, 1) * Cylinder(1.7, 6))
        screw = Pos(10, 0, -2) * Cylinder(1.2, 8, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with_screw = self._assembly([("stand", stand), ("m3_screw", screw)])
        floor_only = {"hole_openings": [{"axis": "-z", "ignore_fastener_holes": True}]}
        ctx = _ctx(payload=payload, parts={"stand": floor_only, "m3_screw": {"is_fastener": True, "role": "cots"}})
        self.assertEqual(cc.check_k10_hole(with_screw, ctx), [])
        bare = self._assembly([("stand", stand)])
        meta = _ctx(payload=payload, parts={"stand": floor_only}, fasteners=[
            {"id": "f", "target_part": "stand", "nominal_d_mm": 3.0, "target_kind": "nut_trap", "engagement_mm": 3.0,
             "origin_mm": [10, 0, 0], "axis": [0, 0, 1]}])
        self.assertEqual(cc.check_k10_hole(bare, meta), [])
        sideways = dataclasses.replace(meta, fasteners=(dataclasses.replace(meta.fasteners[0], axis=(1.0, 0.0, 0.0)),))
        self.assertEqual(self._ids(cc.check_k10_hole(bare, sideways)), [("K10-hole", "blocker")])
        counted = _ctx(payload=payload, parts={"stand": {"hole_openings": [{"axis": "-z", "ignore_fastener_holes": False}]},
                                               "m3_screw": {"is_fastener": True, "role": "cots"}})
        counted_findings = cc.check_k10_hole(with_screw, counted)
        self.assertEqual(self._ids(counted_findings), [("K10-hole", "blocker")])
        self.assertAlmostEqual(counted_findings[0].measured["max_inscribed_diameter_mm"], 3.4, delta=0.03)

        unknown = cc.check_k10_hole(bare, _ctx(payload={"name": "chopsticks", "min_cross_section_mm": None}))
        self.assertEqual(self._ids(unknown), [("K10-hole", "unverified")])
        self.assertEqual(unknown[0].measured["reason"], "min_cross_section_not_given")
        self.assertEqual(cc.check_k10_hole(bare, _ctx(payload={"name": "none"})), [])
        broken = gio.part_from_mesh("broken", _open_box_mesh(), self.base / "broken.stl")
        invalid = cc.check_k10_hole(gio.make_assembly([broken]), _ctx(payload=payload))
        self.assertEqual(self._ids(invalid), [("K10-hole", "unverified")])


@_cad_case
class GeometryReviewReproTests(unittest.TestCase):
    payload = {"name": "chopsticks", "min_cross_section_mm": 2.5}

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assembly(self, named: Sequence[Tuple[str, Any]], context: Optional[am.AuditContext] = None) -> Any:
        return gio.load_assembly(_write_step(self.base / "asm.step", named), context)

    def _closed_box(self) -> Any:
        return _box(-30, 30, -20, 20, 0, 50) - _box(-28, 28, -18, 18, 2, 48)

    def test_review_repro_k10_same_through_hole_from_both_sides_counts_once(self) -> None:
        plate = _box(-10, 10, -10, 10, 0, 3) - Pos(0, 0, 1.5) * Cylinder(4.5, 5)
        findings = cc.check_k10_hole(self._assembly([("plate", plate)]), _ctx(payload=self.payload))
        self.assertEqual([(f.id, f.severity) for f in findings], [("K10-hole", "blocker")])
        self.assertEqual(findings[0].measured["opening_count"], 1)

    def test_review_repro_k10_fastener_exclusion_checks_position_along_axis_and_hole_size(self) -> None:
        floor_hole = self._closed_box() - Pos(10, 0, 1) * Cylinder(4.5, 6)
        top_screw = _ctx(payload=self.payload, parts={"stand": {"hole_openings": [{"axis": "-z"}]}}, fasteners=[
            {"id": "lid", "target_part": "stand", "nominal_d_mm": 3.0, "target_kind": "tapped", "engagement_mm": 5.0,
             "origin_mm": [10, 0, 50], "axis": [0, 0, 1]}])
        found = cc.check_k10_hole(self._assembly([("stand", floor_hole)]), top_screw)
        self.assertEqual([(f.id, f.severity) for f in found], [("K10-hole", "blocker")])

        window = self._closed_box() - Pos(0, 0, 1) * Cylinder(15, 6)
        centered = _ctx(payload=self.payload, parts={"stand": {"hole_openings": [{"axis": "-z"}]}}, fasteners=[
            {"id": "f", "target_part": "stand", "nominal_d_mm": 3.0, "target_kind": "tapped", "engagement_mm": 5.0,
             "origin_mm": [0, 0, 0], "axis": [0, 0, 1]}])
        big = cc.check_k10_hole(self._assembly([("stand", window)]), centered)
        self.assertEqual([(f.id, f.severity) for f in big], [("K10-hole", "blocker")])
        self.assertAlmostEqual(big[0].measured["max_inscribed_diameter_mm"], 30.0, delta=0.1)
        sized = dataclasses.replace(centered, fasteners=(dataclasses.replace(centered.fasteners[0], hole_diameter_mm=30.0),))
        self.assertEqual(cc.check_k10_hole(self._assembly([("stand", window)]), sized), [])

        screw = Pos(0, 0, -2) * Cylinder(1.5, 60, align=(Align.CENTER, Align.CENTER, Align.MIN))
        through = _ctx(payload=self.payload, parts={"stand": {"hole_openings": [{"axis": "-z"}]},
                                                    "rod_screw": {"is_fastener": True, "role": "cots"}})
        rod = cc.check_k10_hole(self._assembly([("stand", window), ("rod_screw", screw)]), through)
        self.assertEqual([(f.id, f.severity) for f in rod], [("K10-hole", "blocker")])

    def test_review_repro_k10_slab_depth_limits_and_their_workarounds(self) -> None:
        legs = [_box(x0, x0 + 4, y0, y0 + 4, 0, 10) for x0 in (-30, 26) for y0 in (-20, 16)]
        raised = _box(-30, 30, -20, 20, 10, 60) - _box(-28, 28, -18, 18, 13, 58) - Pos(10, 0, 11.5) * Cylinder(4.5, 5)
        stand = raised
        for leg in legs:
            stand = stand + leg
        asm = self._assembly([("stand", stand)])
        self.assertEqual(cc.check_k10_hole(asm, _ctx(payload=self.payload)), [])
        deep = _ctx(payload=self.payload, parts={"stand": {"hole_openings": [{"axis": "-z", "slab_depth_mm": 14.0}]}})
        self.assertEqual([(f.id, f.severity) for f in cc.check_k10_hole(asm, deep)], [("K10-hole", "blocker")])

        block = _box(-15, 15, -15, 15, 0, 12) - Pos(0, 0, 7.5) * Cylinder(4.5, 9)
        blind = self._assembly([("block", block)])
        self.assertEqual([(f.id, f.severity) for f in cc.check_k10_hole(blind, _ctx(payload=self.payload))],
                         [("K10-hole", "blocker")])
        drop_only = _ctx(payload=self.payload, parts={"block": {"hole_openings": [{"axis": "-z"}]}})
        self.assertEqual(cc.check_k10_hole(blind, drop_only), [])

    def test_review_repro_k10_locations_for_side_and_top_holes(self) -> None:
        part = (self._closed_box()
                - Pos(29, 0, 25) * Rot(0, 90, 0) * Cylinder(4.5, 6)
                - Pos(0, 19, 25) * Rot(90, 0, 0) * Cylinder(4.5, 6)
                - Pos(-10, 0, 49) * Cylinder(4.5, 6))
        findings = cc.check_k10_hole(self._assembly([("box", part)]), _ctx(payload=self.payload))
        self.assertEqual([(f.id, f.severity) for f in findings], [("K10-hole", "blocker")])
        openings = findings[0].measured["openings"]
        self.assertEqual(len(openings), 3)
        for expected_dir, expected_loc in (([1, 0, 0], [30, 0, 25]), ([0, 1, 0], [0, 20, 25]), ([0, 0, 1], [-10, 0, 50])):
            with self.subTest(direction=expected_dir):
                match = [o for o in openings if o["direction"] == [float(c) for c in expected_dir]]
                self.assertEqual(len(match), 1, openings)
                np.testing.assert_allclose(match[0]["location_mm"], expected_loc, atol=0.05)
                self.assertAlmostEqual(match[0]["inscribed_diameter_mm"], 9.0, delta=0.05)

    def test_review_repro_k1_invalid_part_is_reported_once(self) -> None:
        broken = gio.part_from_mesh("broken", _open_box_mesh(offset=(5, 5, 5)), self.base / "broken.stl")
        left_mesh = trimesh.creation.box(extents=[10, 10, 10])
        left_mesh.apply_translation([-3, 5, 5])
        left = gio.part_from_mesh("left", left_mesh, self.base / "left.stl")
        right_mesh = trimesh.creation.box(extents=[10, 10, 10])
        right_mesh.apply_translation([13, 5, 5])
        right = gio.part_from_mesh("right", right_mesh, self.base / "right.stl")
        findings = cc.check_k1(gio.make_assembly([broken, left, right]), _ctx())
        self.assertEqual([(f.id, f.severity, f.parts) for f in findings], [("K1", "unverified", ("broken",))])

    def test_review_repro_mesh_gap_location_is_between_the_closest_faces(self) -> None:
        root = self.base / "meshes"
        root.mkdir()
        export_stl(_box(-50, 50, -50, 50, 0, 2), str(root / "base.stl"))
        export_stl(_box(-10, 10, -10, 10, 2.1, 4.1), str(root / "pad.stl"))
        findings = cc.check_k1(gio.load_assembly(root), _ctx())
        self.assertEqual([(f.id, f.severity) for f in findings], [("K1", "advisory")])
        x, y, z = findings[0].location_mm
        self.assertTrue(abs(x) <= 10 and abs(y) <= 10 and 2.0 - 1e-6 <= z <= 2.1 + 1e-6, findings[0].location_mm)

        apart = self.base / "apart"
        apart.mkdir()
        export_stl(_box(-50, 50, -50, 50, 0, 2), str(apart / "base.stl"))
        export_stl(_box(-10, 10, -10, 10, 2.5, 4.5), str(apart / "pad.stl"))
        graph = cc.check_k9_graph(gio.load_assembly(apart), _ctx())
        self.assertEqual([(f.id, f.severity) for f in graph], [("K9-graph", "blocker")])
        self.assertAlmostEqual(graph[0].measured["min_gap_mm"], 0.5, delta=1e-4)
        x, y, z = graph[0].location_mm
        self.assertTrue(abs(x) <= 10 and abs(y) <= 10 and 2.0 - 1e-6 <= z <= 2.5 + 1e-6, graph[0].location_mm)

    def test_review_repro_mesh_gap_location_finds_a_thin_pin_tip(self) -> None:
        root = self.base / "pin"
        root.mkdir()
        export_stl(_box(-150, 150, -150, 150, 0, 2), str(root / "base.stl"))
        flange = _box(-60, 60, -60, 60, 3, 5) + _box(37.05, 37.55, -21.35, -20.85, 2.05, 3.5)
        export_stl(flange, str(root / "flange.stl"))
        asm = gio.load_assembly(root)
        findings = cc.check_k1(asm, _ctx())
        self.assertEqual([(f.id, f.severity) for f in findings], [("K1", "advisory")])
        self.assertAlmostEqual(findings[0].measured["min_clearance_mm"], 0.05, delta=1e-4)
        np.testing.assert_allclose(findings[0].location_mm, [37.3, -21.1, 2.025], atol=0.3)
        apart = cc.check_k9_graph(asm, _ctx(fab_overrides={"contact_tol_mm": 0.01}))
        self.assertEqual([(f.id, f.severity) for f in apart], [("K9-graph", "blocker")])
        self.assertAlmostEqual(apart[0].measured["min_gap_mm"], 0.05, delta=1e-4)
        np.testing.assert_allclose(apart[0].location_mm, [37.3, -21.1, 2.025], atol=0.3)

    def test_review_repro_declared_file_with_unsupported_suffix_is_rejected(self) -> None:
        root = self.base / "input"
        root.mkdir()
        trimesh.creation.box(extents=[1, 1, 1]).export(str(root / "ok.stl"))
        trimesh.creation.box(extents=[1, 1, 1]).export(str(root / "shape.obj"))
        with self.assertRaises(gio.GeometryLoadError):
            gio.load_assembly(root, _ctx(parts={"a": {"file": "shape.obj"}}))
        self.assertEqual([p.part_key for p in gio.load_assembly(root).parts], ["ok"])


CAD_TEST_CLASSES = (GeometryCadTests, GeometryReviewReproTests)


def _is_stdlib(name: str) -> bool:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return name in names
    if name in sys.builtin_module_names:
        return True
    spec = importlib.util.find_spec(name)
    if spec is None or spec.origin is None:
        return False
    origin = Path(spec.origin).resolve()
    stdlib = Path(sysconfig.get_paths()["stdlib"]).resolve()
    return stdlib in origin.parents and "site-packages" not in origin.parts


def _imports(tree: ast.AST) -> List[ast.stmt]:
    return [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]


class BoundaryAndDelegationTests(unittest.TestCase):
    def test_tc23_layer_boundary_stdlib_comments_and_ai_words(self) -> None:
        py_files = [MNX_CORE_DIR / name for name in NEW_MODULES] + [Path(__file__).resolve()]
        for path in py_files:
            for node in _imports(ast.parse(path.read_text(encoding="utf-8"))):
                module = getattr(node, "module", None) or ""
                names = [alias.name for alias in node.names]
                with self.subTest(file=path.name, line=node.lineno):
                    self.assertFalse(module.startswith("mnx_pro") or any(n.startswith("mnx_pro") for n in names))
        for path in sorted(MNX_CORE_DIR.glob("*.py")):
            for node in _imports(ast.parse(path.read_text(encoding="utf-8"))):
                module = getattr(node, "module", None) or ""
                self.assertFalse(module.startswith("mnx_pro") or any(a.name.startswith("mnx_pro") for a in node.names),
                                 f"{path.name}:{node.lineno}")
        for name in PURE_MODULES:
            tree = ast.parse((MNX_CORE_DIR / name).read_text(encoding="utf-8"))
            for node in _imports(tree):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                roots = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [
                    str(node.module).split(".")[0]]
                for root in roots:
                    with self.subTest(file=name, root=root):
                        self.assertTrue(_is_stdlib(root), f"{name}: import {root}")
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "import mnx_core.audit_manifest, mnx_core.checks_report;"
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'numpy','trimesh','manifold3d','build123d','shapely','scipy','networkx','OCP'}); print(bad)"
        )
        res = subprocess.run([sys.executable, "-I", "-c", probe, str(PLUGIN_PYTHON_DIR)], capture_output=True,
                             text=True, timeout=120)
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "[]"), res.stderr)
        self.assertEqual(gate.check_python_comments(py_files), [])
        banned = gate.load_banned_ai_words()
        found = [
            f"{path.name}:{lineno}: {word}"
            for path in py_files
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            for word, _ in banned
            if word in line
        ]
        self.assertEqual(found, [])
        if SPEC_PATH.is_file():
            self.assertEqual(gate.check_ai_words([SPEC_PATH]), [])

    def test_tc24_system_python_delegates_cad_tests_to_the_venv(self) -> None:
        cad_tests = sorted(n for c in CAD_TEST_CLASSES for n in vars(c) if n.startswith("test_"))
        self.assertEqual(len(cad_tests), len(set(cad_tests)))
        self.assertGreaterEqual(len([n for n in cad_tests if n.startswith("test_tc")]), 17)
        if not HAS_CAD:
            results = _delegated_results()
            if results is None:
                self.skipTest(f"no venv with the CAD packages (set {VENV_PYTHON_ENV} or install ~/.monozukuri-next/venv)")
            self.assertNotIn("__error__", results, results.get("__error__"))
            self.assertEqual(sorted(results), cad_tests)
            self.assertEqual({n: r["status"] for n, r in results.items()}, {n: "ok" for n in cad_tests})
            return
        venv = _venv_python()
        if venv is None:
            self.skipTest("the CAD packages are importable here but no venv python was found to delegate to")
        res = subprocess.run(
            [sys.executable, "-m", "unittest", "-v", *(f"{Path(__file__).stem}.{c.__name__}" for c in CAD_TEST_CLASSES)],
            cwd=str(TESTS_DIR), capture_output=True, text=True, timeout=CAD_SUITE_TIMEOUT_SEC,
            env=_clean_env(**{FORCE_DELEGATION_ENV: "1", VENV_PYTHON_ENV: venv}),
        )
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, output[-4000:])
        self.assertIn(f"Ran {len(cad_tests)} tests", output)
        self.assertNotIn("(skipped=", output)
        self.assertIn("\nOK\n", output)


class _CollectingResult(unittest.TestResult):
    def __init__(self) -> None:
        super().__init__()
        self.outcome: Dict[str, Dict[str, str]] = {}

    def _put(self, test: unittest.TestCase, status: str, detail: str = "") -> None:
        self.outcome[test._testMethodName] = {"status": status, "detail": detail[-4000:]}

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._put(test, "ok")

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addFailure(test, err)
        self._put(test, "fail", self._exc_info_to_string(err, test))

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        super().addError(test, err)
        self._put(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._put(test, "skip", reason)

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._put(test, "fail", self._exc_info_to_string(err, test))


def _run_cad_suite(out_path: str) -> int:
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in CAD_TEST_CLASSES)
    result = _CollectingResult()
    suite.run(result)
    Path(out_path).write_text(json.dumps(result.outcome, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == RUN_CAD_SUITE_FLAG:
        sys.exit(_run_cad_suite(sys.argv[2]))
    unittest.main()
