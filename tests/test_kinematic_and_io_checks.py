#!/usr/bin/env python3
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import re
import struct
import math
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from typing import Any, Dict, List, Optional, Sequence, Tuple

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"
MNX_CORE_DIR = PLUGIN_PYTHON_DIR / "mnx_core"
MNX_PRO_DIR = PLUGIN_PYTHON_DIR / "mnx_pro"
CAD_MODULE_ROOTS = ("numpy", "trimesh", "manifold3d", "build123d", "shapely", "scipy", "networkx", "OCP")

# 理由: 単体テストから mnx_core と mnx_pro を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
# 理由: venv へ委譲したとき（-I で起動）も cad_delegation.py を読み込めるようにするため
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

import mnx_pro
from mnx_core import audit_manifest as am
from mnx_core import checks_report as cr
from mnx_core import section_render as sr
from mnx_core.library_store import MATERIAL_CATEGORIES
from mnx_core.params_dag import CheckFinding
from mnx_pro import checks_function_fastener_rot as pro
from mnx_pro import checks_keepout_pcb as kp
from mnx_pro import checks_play_assembly_sweep as ps

from cad_delegation import CadDelegation, main

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    from build123d import Align, Box, Compound, Cylinder, Pos, Rot, export_step

    from mnx_core import checks_core as cc
    from mnx_core import geometry_io as gio


def _ctx(**doc: Any) -> am.AuditContext:
    return am.build_audit_context_from_manifest({"schema_version": 1, **doc})


def _stub_boxes(boxes: Dict[str, Tuple[Sequence[float], Sequence[float]]], invalid: Sequence[str] = ()) -> Any:
    parts = tuple(
        types.SimpleNamespace(
            part_key=k,
            manifold_valid=k not in invalid,
            manifold_status="NotManifold" if k in invalid else "NoError",
            aabb_min_mm=tuple(float(c) for c in lo),
            aabb_max_mm=tuple(float(c) for c in hi),
            volume_mm3=math.prod(float(h) - float(l) for l, h in zip(lo, hi)),
        )
        for k, (lo, hi) in boxes.items()
    )
    return types.SimpleNamespace(parts=parts, part_map={p.part_key: p for p in parts})


def _stub_assembly(*keys: str, invalid: Sequence[str] = ()) -> Any:
    return _stub_boxes({k: ((0.0, 0.0, 0.0), (1.0, 1.0, 1.0)) for k in keys}, invalid=invalid)


def _kinds(findings: Sequence[CheckFinding]) -> List[Tuple[str, str, Optional[object]]]:
    return sorted((f.id, f.severity, f.measured.get("check")) for f in findings)


def _ids(findings: Sequence[CheckFinding]) -> List[Tuple[str, str]]:
    return sorted((f.id, f.severity) for f in findings)


def _fastener(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "id": "f1", "fastener_part": "screw", "target_part": "plate", "nominal_d_mm": 3.0,
        "target_kind": "tapped", "engagement_mm": 6.0, "target_material_category": "steel",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None or k == "target_material_category"}


def _k3(*fasteners: Dict[str, Any], **doc: Any) -> List[CheckFinding]:
    keys = {k for f in fasteners for k in (f.get("fastener_part"), f["target_part"]) if k}
    context = _ctx(fasteners=list(fasteners), has_feet=True, **doc)
    return list(pro.check_k3(_stub_assembly(*sorted(keys)), context))


def _top_level_import_roots(path: Path) -> List[str]:
    roots: List[str] = []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            roots.extend(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.append("." if node.level else str(node.module).split(".")[0])
    return roots


class ProRegistryAndMetadataTests(unittest.TestCase):
    def test_tc01_pro_registry_is_idempotent_and_one_way(self) -> None:
        first = mnx_pro.register_pro_checkers()
        listed_once = cr.list_checkers("pro")
        second = mnx_pro.register_pro_checkers()
        self.assertIsInstance(first, tuple)
        self.assertEqual(first, second)
        self.assertEqual(cr.list_checkers("pro"), listed_once)
        self.assertEqual(first, tuple(cr.get_checker(check_id) for check_id, _ in mnx_pro.PRO_CHECKERS))
        implemented = list(cr.PRO_CHECK_IDS)
        self.assertEqual([s.check_id for s in first], implemented)
        self.assertEqual([s.runner for s in first], [pro.check_k0, kp.check_k2, kp.check_k2_io, pro.check_k3,
                                                     ps.check_k4, ps.check_k5, kp.check_k6, pro.check_k9_rot,
                                                     ps.check_k10_sweep])
        self.assertTrue(all(s.tier == "pro" and not s.requires_manifest for s in first))
        self.assertTrue(set(s.check_id for s in first) <= set(cr.PRO_CHECK_IDS))
        listed = [s.check_id for s in cr.list_checkers("pro")]
        self.assertTrue(set(implemented) <= set(listed))
        self.assertEqual([c for c in listed if c in implemented], implemented)
        self.assertFalse(set(implemented) & {s.check_id for s in cr.list_checkers("free")})
        for check_id, tier, runner, needs in (
            ("K0", "pro", lambda a, c: [], False),
            ("K3", "free", pro.check_k3, False),
            ("K9-rot", "pro", pro.check_k9_rot, True),
            ("K2", "pro", kp.check_k2_io, False),
            ("K2-io", "free", kp.check_k2_io, False),
            ("K6", "pro", kp.check_k6, True),
            ("K4", "pro", ps.check_k5, False),
            ("K5", "free", ps.check_k5, False),
            ("K10-sweep", "pro", ps.check_k10_sweep, True),
        ):
            with self.subTest(check_id=check_id, tier=tier):
                with self.assertRaises(ValueError):
                    cr.register_checker(check_id, tier, runner, requires_manifest=needs)
        self.assertIs(cr.get_checker("K0").runner, pro.check_k0)
        for path in sorted(MNX_CORE_DIR.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                else:
                    continue
                with self.subTest(file=path.name, line=node.lineno):
                    self.assertFalse(any(n.split(".")[0] == "mnx_pro" for n in names))
        for path in sorted(MNX_PRO_DIR.glob("*.py")):
            with self.subTest(file=path.name):
                allowed = {"__future__", "math", "typing", "mnx_core", "."}
                if path.name == "synth.py":
                    allowed.update(("dataclasses", "fractions", "pathlib"))
                elif path.name == "cad.py":
                    allowed.update(("copy", "pathlib"))
                self.assertTrue(
                    set(_top_level_import_roots(path)) <= allowed,
                    _top_level_import_roots(path),
                )
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); import mnx_pro; mnx_pro.register_pro_checkers();"
            f"print(sorted(m for m in sys.modules if m.split('.')[0] in {set(CAD_MODULE_ROOTS)!r}))"
        )
        res = subprocess.run([sys.executable, "-I", "-c", probe, str(PLUGIN_PYTHON_DIR)], capture_output=True,
                             text=True, timeout=120)
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "[]"), res.stderr)

    def test_tc02_k0_homing_blocks_an_indexing_motor_without_a_sensor(self) -> None:
        stepper = {"id": "stepper", "part": "motor", "kind": "stepper", "indexes_positions": True,
                   "rated_torque_n_mm": 34.3, "peak_load_torque_n_mm": 10.0}
        empty = _stub_assembly()
        for name, homing in (("method null", {"method": None}), ("no homing", None)):
            with self.subTest(case=name):
                findings = list(pro.check_k0(empty, _ctx(tier=3, actuators=[stepper], homing=homing)))
                self.assertEqual(_ids(findings), [("K0-homing", "blocker")])
                self.assertEqual(findings[0].parts, ("motor",))
                self.assertEqual(dict(findings[0].measured), {"actuator_ids": ["stepper"], "homing_method": None})
                self.assertIsNone(findings[0].location_mm)
        self.assertEqual(list(pro.check_k0(empty, _ctx(
            tier=3, actuators=[stepper], homing={"method": "hall_sensor"}))), [])
        servo = {**stepper, "id": "servo", "kind": "continuous_servo"}
        self.assertEqual(_ids(pro.check_k0(empty, _ctx(tier=3, actuators=[servo]))), [("K0-homing", "blocker")])
        for actuator in ({**stepper, "indexes_positions": False}, {**stepper, "kind": "servo"}):
            with self.subTest(actuator=actuator["kind"], indexes=actuator["indexes_positions"]):
                self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, actuators=[actuator]))), [])
        with self.assertRaises(am.AuditManifestValidationError):
            _ctx(tier=3, actuators=[stepper], homing={"method": "  "})

    def test_tc03_k0_io_bearing_roles_plastic_rubbing_and_torque_bounds(self) -> None:
        empty = _stub_assembly()
        usb = {"id": "usb_c", "part": "driver_pcb", "kind": "usb_c", "direction": [0, 1, 0]}
        plug = {"kind": "io_plug", "shape": "box", "origin_mm": [0, 30, 10], "size_mm": [12.4, 6.6, 20.0],
                "direction": [0, 1, 0]}
        missing = list(pro.check_k0(empty, _ctx(tier=3, external_interfaces=[usb])))
        self.assertEqual(_ids(missing), [("K0-io", "blocker")])
        self.assertEqual(missing[0].parts, ("driver_pcb",))
        report = cr.assemble_checks_report("v01", missing, ["K0"])
        self.assertEqual(report["findings"][0]["resolution_mode"], "auto_repair")
        self.assertEqual(report["summary"]["pass"], 0)
        for name, keepout in (
            ("same id", {**plug, "id": "usb_c"}),
            ("interface_id", {**plug, "id": "usb_plug", "interface_id": "usb_c"}),
        ):
            with self.subTest(case=name):
                self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, external_interfaces=[usb], keepouts=[keepout]))), [])
        cots = {"id": "usb_c", "kind": "cots_max", "shape": "box", "origin_mm": [0, 0, 0], "size_mm": [1, 1, 1]}
        self.assertEqual(_ids(pro.check_k0(empty, _ctx(tier=3, external_interfaces=[usb], keepouts=[cots]))),
                         [("K0-io", "blocker")])

        def bearing(jid: str, role: Optional[str], **extra: Any) -> Dict[str, Any]:
            entry = {"id": jid, "parent": f"bearing_{jid}", "child": "shaft", "kind": "revolute", "axis": "x",
                     "shaft_id": "s1", "bearing_support": "commercial_bearing", **extra}
            if role is not None:
                entry["bearing_role"] = role
            return entry

        for roles, expected in (
            (("locating", "locating"), (2, [])),
            (("non_locating", "non_locating"), (0, [])),
            (("locating", None), (1, ["b2"])),
        ):
            with self.subTest(roles=roles):
                joints = [bearing("b1", roles[0]), bearing("b2", roles[1])]
                findings = list(pro.check_k0(empty, _ctx(tier=3, joints=joints)))
                self.assertEqual(_ids(findings), [("K0-bearing", "blocker")])
                measured = findings[0].measured
                self.assertEqual((measured["locating_count"], measured["joints_without_role"]), expected)
                self.assertEqual((measured["shaft_id"], measured["total_bearings"]), ("s1", 2))
        self.assertEqual(list(pro.check_k0(empty, _ctx(
            tier=3, joints=[bearing("b1", "locating"), bearing("b2", "non_locating")]))), [])
        self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, joints=[bearing("b1", None)]))), [])
        role_only = {"id": "slide", "parent": "frame", "child": "shaft", "kind": "linear", "axis": "x",
                     "shaft_id": "s1", "bearing_support": "metal_shaft", "bearing_role": "locating"}
        for name, joints, expected in (
            ("3 bearings, 1 locating", [bearing("b1", "locating"), bearing("b2", "non_locating"),
                                        bearing("b3", "non_locating")], None),
            ("3 bearings, 2 locating", [bearing("b1", "locating"), bearing("b2", "locating"),
                                        bearing("b3", "non_locating")], (2, 3, [])),
            ("entry by bearing_role only", [role_only, bearing("b2", None)], (1, 2, ["b2"])),
            ("separate shafts", [bearing("b1", "locating"), bearing("b2", "locating", shaft_id="s2")], None),
            ("no shaft_id", [bearing("b1", "locating"), {**bearing("b2", "locating"), "shaft_id": None}], None),
        ):
            with self.subTest(case=name):
                findings = list(pro.check_k0(empty, _ctx(tier=3, joints=joints)))
                if expected is None:
                    self.assertEqual(findings, [])
                    continue
                self.assertEqual(_ids(findings), [("K0-bearing", "blocker")])
                measured = findings[0].measured
                self.assertEqual((measured["locating_count"], measured["total_bearings"],
                                  measured["joints_without_role"]), expected)
        with self.assertRaises(am.AuditManifestValidationError):
            _ctx(tier=3, joints=[bearing("b1", "locating", shaft_id=" ")])

        for kind in ("revolute", "linear", "cylindrical", "driven_rigid"):
            for support, expected in ((None, [("K0-drive", "blocker")]), ("plastic_direct", [("K0-drive", "blocker")]),
                                      ("commercial_bearing", []), ("bushing", []), ("metal_shaft", [])):
                with self.subTest(kind=kind, bearing_support=support):
                    joint = {"id": "spin", "parent": "frame", "child": "rotor", "kind": kind, "axis": "x",
                             "is_motorized": True, "bearing_support": support}
                    self.assertEqual(_ids(pro.check_k0(empty, _ctx(tier=3, joints=[joint]))), expected)
        rigid = {"id": "spin", "parent": "frame", "child": "rotor", "kind": "rigid", "is_motorized": True}
        self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, joints=[rigid]))), [])
        rubbing = {"id": "spin", "parent": "frame", "child": "rotor", "kind": "revolute", "axis": "x",
                   "is_motorized": True}
        self.assertEqual(_ids(pro.check_k0(empty, _ctx(tier=3, parts={"rotor": {"is_reference": True}},
                                                       joints=[rubbing]))), [("K0-drive", "blocker")])
        idle = {"id": "spin", "parent": "frame", "child": "rotor", "kind": "revolute", "axis": "x"}
        self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, joints=[idle]))), [])

        def torque(rated: Optional[float], peak: Optional[float], kind: str = "dc_motor") -> List[CheckFinding]:
            actuator = {"id": "m1", "part": "motor", "kind": kind, "rated_torque_n_mm": rated,
                        "peak_load_torque_n_mm": peak}
            return list(pro.check_k0(empty, _ctx(tier=3, actuators=[actuator])))

        for kind in ("solenoid", "manual"):
            with self.subTest(actuator_kind=kind):
                self.assertEqual(_ids(torque(12.0, 10.0, kind)), [("K0-drive", "blocker")])
                self.assertEqual(_ids(torque(None, None, kind)), [("K0-drive", "unverified")])

        for rated, peak, expected in (
            (12.0, 10.0, [("K0-drive", "blocker")]),
            (20.0, 10.0, [("K0-drive", "advisory")]),
            (30.0, 10.0, []),
            (15.0, 10.0, [("K0-drive", "advisory")]),
            (25.0, 10.0, []),
            (2.1, 0.84, []),
            (None, 10.0, [("K0-drive", "unverified")]),
            (30.0, None, [("K0-drive", "unverified")]),
        ):
            with self.subTest(rated=rated, peak=peak):
                findings = torque(rated, peak)
                self.assertEqual(_ids(findings), expected)
                if expected and expected[0][1] == "unverified":
                    self.assertEqual(findings[0].measured["reason"], "torque_spec_missing")
                elif expected:
                    self.assertAlmostEqual(findings[0].measured["safety_factor"], rated / peak, places=6)

    def test_k0_without_declarations_is_unverified(self) -> None:
        empty = _stub_assembly()
        for tier in (None, 1):
            with self.subTest(tier=tier):
                findings = list(pro.check_k0(empty, _ctx(tier=tier)))
                self.assertEqual(_ids(findings), [("K0", "unverified")])
                self.assertEqual(findings[0].measured["reason"], "function_not_declared")
                report = cr.assemble_checks_report("v01", findings, ["K0"])
                self.assertEqual(report["summary"]["pass"], 0)
        for doc in ({"tier": 2}, {"tier": 3}, {"joints": []}):
            with self.subTest(doc=doc):
                self.assertEqual(list(pro.check_k0(empty, _ctx(**doc))), [])
        window = {"id": "window", "kind": "window_aperture", "parts": ["bezel", "stopper"], "view_axis": "y",
                  "measure_axis": "z"}
        gap = {"id": "gap", "parts": ["drum", "frame"], "min_mm": 0.5}
        bare = {"id": "bare", "parts": ["drum", "frame"]}
        for doc in ({"kcs": [window, gap, bare]}, {"tier": 3, "kcs": [bare, gap, window]}):
            with self.subTest(kcs_with_tier=doc.get("tier")):
                findings = list(pro.check_k0(empty, _ctx(**doc)))
                self.assertEqual(_ids(findings), [("K0-kc", "unverified")])
                self.assertEqual(dict(findings[0].measured), {
                    "reason": "referenced_part_not_loaded", "missing_parts": ["bezel", "drum", "frame", "stopper"],
                    "kc_ids": ["gap", "window"]})
                self.assertEqual(findings[0].parts, ("bezel", "drum", "frame", "stopper"))
                report = cr.assemble_checks_report("v01", findings, ["K0"])
                self.assertEqual(report["summary"]["pass"], 0)
        self.assertEqual(list(pro.check_k0(empty, _ctx(tier=3, kcs=[bare]))), [])

    def test_tc04_k3_tip_clearance_and_tapped_engagement_for_all_materials(self) -> None:
        tip = _k3(_fastener(hole_depth_mm=6.2, engagement_mm=6.0))
        self.assertEqual(_kinds(tip), [("K3", "blocker", "tip_clearance")])
        self.assertAlmostEqual(tip[0].measured["tip_clearance_mm"], 0.2, places=6)
        self.assertEqual(tip[0].parts, ("plate", "screw"))
        self.assertEqual(_k3(_fastener(hole_depth_mm=6.3, engagement_mm=6.0)), [])
        self.assertEqual(_kinds(_k3(_fastener(target_kind="insert", insert_length_mm=6.0, hole_depth_mm=6.1))),
                         [("K3", "blocker", "tip_clearance")])
        cases = (
            ("thermoplastic", 4.0, [("K3", "blocker", "tapped_engagement")]),
            ("aluminum", 4.0, [("K3", "blocker", "tapped_engagement")]),
            ("thermoplastic", 4.5, []),
            ("copper_alloy", 3.3, [("K3", "blocker", "tapped_engagement")]),
            ("copper_alloy", 3.7, []),
            ("copper_alloy", 3.6, []),
            ("steel", 3.2, []),
            ("stainless_steel", 3.2, []),
            ("steel", 2.9, [("K3", "blocker", "tapped_engagement")]),
            ("acrylic", 5.0, [("K3", "advisory", "acrylic_direct_tap")]),
            ("acrylic", 4.0, [("K3", "advisory", "acrylic_direct_tap"), ("K3", "blocker", "tapped_engagement")]),
        )
        for material, eng, expected in cases:
            with self.subTest(material=material, engagement=eng):
                self.assertEqual(_kinds(_k3(_fastener(target_material_category=material, engagement_mm=eng))), expected)
        missing = _k3(_fastener(target_material_category=None))
        self.assertEqual(_kinds(missing), [("K3", "unverified", "tapped_engagement")])
        self.assertEqual(missing[0].measured["reason"], "target_material_missing")
        self.assertEqual(set(pro.TAPPED_MIN_RATIO), set(MATERIAL_CATEGORIES))
        for material in sorted(MATERIAL_CATEGORIES):
            need = pro.TAPPED_MIN_RATIO[material] * 2.2
            extra = [("K3", "advisory", "acrylic_direct_tap")] if material == "acrylic" else []
            with self.subTest(material=material):
                at_limit = _k3(_fastener(target_material_category=material, nominal_d_mm=2.2, engagement_mm=round(need, 6)))
                self.assertEqual(_kinds(at_limit), extra)
                short = _k3(_fastener(target_material_category=material, nominal_d_mm=2.2, engagement_mm=need - 0.01))
                self.assertEqual(_kinds(short), sorted(extra + [("K3", "blocker", "tapped_engagement")]))
        inherited = list(pro.check_k3(_stub_assembly("plate", "screw"), _ctx(
            has_feet=True, parts={"plate": {"material_category": "copper_alloy"}},
            fasteners=[{k: v for k, v in _fastener(engagement_mm=3.3).items() if k != "target_material_category"}],
        )))
        self.assertEqual(_kinds(inherited), [("K3", "blocker", "tapped_engagement")])
        self.assertEqual(inherited[0].measured["material_category"], "copper_alloy")
        for kind in ("nut_trap", "through_nut"):
            with self.subTest(target_kind=kind):
                self.assertEqual(_k3(_fastener(target_kind=kind, engagement_mm=0.5, hole_depth_mm=0.6)), [])

    def test_tc05_k3_heat_set_insert_engagement_bounds(self) -> None:
        for eng, expected in (
            (3.4, [("K3", "blocker", "insert_engagement")]),
            (3.5, [("K3", "advisory", "insert_engagement")]),
            (3.7, [("K3", "advisory", "insert_engagement")]),
            (4.0, []),
            (5.0, []),
        ):
            with self.subTest(engagement=eng):
                findings = _k3(_fastener(target_kind="insert", insert_length_mm=4.0, engagement_mm=eng,
                                         target_material_category="thermoplastic"))
                self.assertEqual(_kinds(findings), expected)
                if expected:
                    self.assertAlmostEqual(findings[0].measured["shortfall_mm"], 4.0 - eng, places=6)
        unknown = _k3(_fastener(target_kind="insert", engagement_mm=4.0))
        self.assertEqual(_kinds(unknown), [("K3", "unverified", "insert_engagement")])
        self.assertEqual(unknown[0].measured["reason"], "insert_length_missing")

    def test_k3_protrusion_from_declared_head_z(self) -> None:
        def run(head_z: float, **doc: Any) -> List[CheckFinding]:
            fastener = _fastener(fastener_part=None, target_kind="through_nut", head_z_min_mm=head_z,
                                 origin_mm=[12.0, 4.0, 0.0])
            context = _ctx(fasteners=[fastener], **doc)
            return list(pro.check_k3(_stub_assembly("plate"), context))

        self.assertEqual(run(-0.04, resting_plane_z=0.0), [])
        self.assertEqual(run(4.96, resting_plane_z=5.0), [])
        for z0 in (0.0, 0.2, 0.07, -7.93):
            with self.subTest(resting_plane_z=z0, head_z=round(z0 - 0.05, 2)):
                self.assertEqual(run(round(z0 - 0.05, 2), resting_plane_z=z0), [])
        blocked = run(-0.06, resting_plane_z=0.0)
        self.assertEqual(_kinds(blocked), [("K3-protrusion", "blocker", "resting_plane_protrusion")])
        self.assertEqual(blocked[0].location_mm, (12.0, 4.0, -0.06))
        self.assertEqual(blocked[0].parts, ("plate",))
        self.assertEqual(run(-3.0, resting_plane_z=0.0, has_feet=True), [])
        self.assertEqual(_ids(run(-3.0)), [("K3-protrusion", "unverified")])
        no_head = _fastener(fastener_part=None, target_kind="through_nut")
        self.assertEqual(list(pro.check_k3(_stub_assembly("plate"), _ctx(fasteners=[no_head]))), [])

    def test_missing_invalid_and_undeclared_parts_are_unverified_not_passed(self) -> None:
        for doc in ({}, {"fasteners": []}):
            with self.subTest(doc=doc):
                findings = list(pro.check_k3(_stub_assembly(), _ctx(**doc)))
                self.assertEqual(_ids(findings), [("K3", "unverified")])
                self.assertEqual(findings[0].measured["reason"], "fasteners_not_declared")
        ghost = _fastener(id="ghost", fastener_part="ghost_screw", engagement_mm=1.0)
        good = _fastener(id="good", target_kind="tapped", engagement_mm=1.0)
        bad = _fastener(id="bad", fastener_part="bad_screw", engagement_mm=1.0)
        assembly = _stub_assembly("plate", "screw", "bad_screw", invalid=("bad_screw",))
        findings = list(pro.check_k3(assembly, _ctx(has_feet=True, fasteners=[ghost, good, bad])))
        self.assertEqual(_kinds(findings), [("K3", "blocker", "tapped_engagement")] * 3 + [
            ("K3", "unverified", None), ("K3", "unverified", None),
        ])
        by_reason = {f.measured.get("reason"): f for f in findings if f.severity == "unverified"}
        self.assertEqual(by_reason["referenced_part_not_loaded"].measured["missing_parts"], ["ghost_screw"])
        self.assertEqual(by_reason["referenced_part_not_loaded"].measured["fastener_ids"], ["ghost"])
        self.assertEqual(by_reason["invalid_manifold"].measured["fastener_ids"], ["bad"])
        self.assertEqual(by_reason["invalid_manifold"].measured["manifold_status"], {"bad_screw": "NotManifold"})
        self.assertEqual(sorted(f.measured["fastener_id"] for f in findings if f.severity == "blocker"),
                         ["bad", "ghost", "good"])
        low_screw = types.SimpleNamespace(part_key="ghost_screw", manifold_valid=False, manifold_status="NotManifold",
                                          aabb_min_mm=(0.0, 0.0, -5.0), aabb_max_mm=(1.0, 1.0, 1.0))
        broken = types.SimpleNamespace(parts=(low_screw,), part_map={"ghost_screw": low_screw, **assembly.part_map})
        on_floor = list(pro.check_k3(broken, _ctx(resting_plane_z=0.0, fasteners=[
            _fastener(id="ghost", fastener_part="ghost_screw", target_kind="through_nut")])))
        self.assertEqual(_kinds(on_floor), [("K3", "unverified", None)])
        self.assertEqual(on_floor[0].measured["reason"], "invalid_manifold")

        joint = {"id": "drive", "parent": "motor", "child": "hub", "kind": "driven_rigid", "origin_mm": [0, 0, 0],
                 "axis": [0, 0, 1], "drive_lock": "double_d"}
        for assembly, reason in (
            (_stub_assembly("motor"), "referenced_part_not_loaded"),
            (_stub_assembly("motor", "hub", invalid=("hub",)), "invalid_manifold"),
        ):
            with self.subTest(reason=reason):
                findings = list(pro.check_k9_rot(assembly, _ctx(joints=[joint])))
                self.assertEqual(_ids(findings), [("K9-rot", "unverified")])
                self.assertEqual((findings[0].measured["reason"], findings[0].measured["joint_ids"]), (reason, ["drive"]))
        no_lock = list(pro.check_k9_rot(_stub_assembly(), _ctx(joints=[{**joint, "drive_lock": "none"}])))
        self.assertEqual(_ids(no_lock), [("K9-rot", "blocker")])
        no_axis = {k: v for k, v in joint.items() if k not in ("origin_mm", "axis")}
        unverified = list(pro.check_k9_rot(_stub_assembly("motor", "hub"), _ctx(joints=[no_axis])))
        self.assertEqual([(f.id, f.severity, f.measured["reason"]) for f in unverified],
                         [("K9-rot", "unverified", "rotation_axis_missing")])

    def test_reference_parts_named_by_a_fastener_or_joint_are_excluded_and_unverified(self) -> None:
        reference = {"desk_screw": {"is_reference": True}, "motor": {"is_reference": True}}
        screw = _fastener(id="ref", fastener_part="desk_screw", engagement_mm=1.0)
        for name, assembly in (
            ("loaded", _stub_assembly("plate", "desk_screw")),
            ("not loaded", _stub_assembly("plate")),
            ("invalid", _stub_assembly("plate", "desk_screw", invalid=("desk_screw",))),
        ):
            with self.subTest(fastener_part=name):
                findings = list(pro.check_k3(assembly, _ctx(
                    resting_plane_z=0.5, has_feet=False, parts=reference, fasteners=[screw])))
                self.assertEqual(_kinds(findings), [("K3", "blocker", "tapped_engagement"), ("K3", "unverified", None)])
                excluded = [f for f in findings if f.severity == "unverified"][0]
                self.assertEqual(dict(excluded.measured), {"reason": "reference_part_excluded",
                                                           "reference_parts": ["desk_screw"], "fastener_ids": ["ref"]})
                self.assertEqual(excluded.parts, ("desk_screw",))
        joint = {"id": "drive", "parent": "motor", "child": "hub", "kind": "driven_rigid", "origin_mm": [0, 0, 0],
                 "axis": [0, 0, 1], "drive_lock": "double_d"}
        for name, assembly in (("loaded", _stub_assembly("motor", "hub")), ("not loaded", _stub_assembly("hub"))):
            with self.subTest(parent=name):
                findings = list(pro.check_k9_rot(assembly, _ctx(parts=reference, joints=[joint])))
                self.assertEqual([(f.id, f.severity, dict(f.measured)) for f in findings], [(
                    "K9-rot", "unverified",
                    {"reason": "reference_part_excluded", "reference_parts": ["motor"], "joint_ids": ["drive"]},
                )])


def _unverified_rows(findings: Sequence[CheckFinding]) -> List[Tuple[str, str, Dict[str, Any]]]:
    return sorted((f.id, f.measured["reason"], dict(f.measured)) for f in findings if f.severity == "unverified")


class KeepoutPcbBoundaryTests(unittest.TestCase):
    PLUG = {"id": "usb_c", "kind": "io_plug", "shape": "stepped_prism", "origin_mm": [0, 0, 0], "direction": [0, 1, 0],
            "tongue_size_mm": [8.4, 2.6, 6.65], "overmold_size_mm": [12.4, 6.6, 20.0]}

    def test_tc15_keepout_and_pcb_manifest_errors_missing_parts_and_unverified(self) -> None:
        tool = {"id": "tool", "kind": "tool_access", "shape": "cylinder", "origin_mm": [0, 0, 0], "axis": [0, 0, 1],
                "length_mm": 10.0, "diameter_mm": 6.0}
        for name, keepout, field in (
            ("io_plug zero direction", {**self.PLUG, "direction": [0, 0, 0]}, "direction"),
            ("tongue wider than overmold", {**self.PLUG, "tongue_size_mm": [13.0, 2.6, 6.65]}, "tongue_size_mm"),
            ("tongue taller than overmold", {**self.PLUG, "tongue_size_mm": [8.4, 7.0, 6.65]}, "tongue_size_mm"),
            ("io_plug up_axis parallel", {**self.PLUG, "up_axis": [0, -1, 0]}, "up_axis"),
            ("io_plug as cylinder", {**tool, "kind": "io_plug"}, "shape"),
            ("tool_access zero axis", {**tool, "axis": [0, 0, 0]}, "axis"),
            ("box size not positive", {"id": "b", "kind": "cots_max", "shape": "box", "origin_mm": [0, 0, 0],
                                       "size_mm": [10, 0, 5]}, "size_mm"),
            ("box up_axis along the default +z direction", {"id": "b", "kind": "cots_max", "shape": "box",
                                                             "origin_mm": [0, 0, 0], "size_mm": [4, 4, 4],
                                                             "up_axis": [0, 0, -1]}, "up_axis"),
        ):
            with self.subTest(case=name):
                errors = am.validate_audit_manifest({"schema_version": 1, "keepouts": [keepout]})
                self.assertTrue(any(field in e for e in errors), errors)
                if "default +z" in name:
                    self.assertTrue(any("default direction +z" in e for e in errors), errors)
                with self.assertRaises(am.AuditManifestValidationError):
                    _ctx(keepouts=[keepout])

        empty = _stub_boxes({})
        no_pcb = list(kp.check_k6(empty, _ctx()))
        self.assertEqual(_unverified_rows(no_pcb), [("K6", "pcb_not_declared", {"reason": "pcb_not_declared"})])
        self.assertEqual(cr.assemble_checks_report("v01", no_pcb, ["K6"])["summary"]["pass"], 0)
        for name, parts in (("is_pcb false", {"bracket": {"is_pcb": False}}),
                            ("only a reference board", {"dev_board": {"is_pcb": True, "is_reference": True}})):
            with self.subTest(declared=name):
                self.assertEqual(list(kp.check_k6(empty, _ctx(parts=parts))), [])
        usb = {"id": "usb_c", "part": "driver_pcb", "kind": "usb_c", "direction": [0, 1, 0]}
        for check, doc, expected in (
            (kp.check_k2, {}, ("K2", "keepouts_not_declared")),
            (kp.check_k2, {"keepouts": [self.PLUG]}, ("K2", "keepouts_not_declared")),
            (kp.check_k2_io, {}, ("K2-io", "io_plugs_not_declared")),
            (kp.check_k2_io, {"external_interfaces": [usb], "keepouts": [tool]}, ("K2-io", "io_plugs_not_declared")),
        ):
            with self.subTest(check=expected[0], doc=sorted(doc)):
                findings = list(check(empty, _ctx(**doc)))
                self.assertEqual([(f.id, f.severity, f.measured["reason"]) for f in findings], [(*expected[:1], "unverified", expected[1])])
                self.assertEqual(cr.assemble_checks_report("v01", findings, [expected[0]])["summary"]["pass"], 0)
                if expected[0] == "K2-io":
                    self.assertEqual(findings[0].measured["external_interface_ids"], ["usb_c"] if "external_interfaces" in doc else [])

        unit = ((0, 0, 0), (10, 10, 10))
        far = ((100, 100, 100), (110, 110, 110))
        named = {**tool, "id": "named", "parent_part": "ghost_parent", "exclude_parts": ["ghost_cable", "desk"]}
        flat = {"id": "flat", "kind": "cots_max", "shape": "box", "origin_mm": [5, 5, 5], "size_mm": [4, 4, 4],
                "up_axis": [0, 1, 0]}
        reach = {**tool, "id": "reach", "origin_mm": [5, 5, 0]}
        assembly = _stub_boxes({"frame": ((20, 20, 20), (30, 30, 30)), "cracked": unit, "far_cracked": far},
                               invalid=("cracked", "far_cracked"))
        parsed = _ctx(parts={"desk": {"is_reference": True}}, keepouts=[named, flat, reach])
        context = dataclasses.replace(parsed, keepouts=tuple(
            dataclasses.replace(k, size_mm=None) if k.id == "flat" else k for k in parsed.keepouts))
        findings = list(kp.check_k2(assembly, context))
        self.assertTrue(all(f.severity == "unverified" for f in findings))
        self.assertEqual(_unverified_rows(findings), [
            ("K2", "invalid_manifold", {"reason": "invalid_manifold", "manifold_status": {"cracked": "NotManifold"},
                                        "keepout_ids": ["reach"]}),
            ("K2", "keepout_shape_undefined", {"reason": "keepout_shape_undefined", "keepout_ids": ["flat"]}),
            ("K2", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded",
                                                  "missing_parts": ["ghost_cable", "ghost_parent"],
                                                  "keepout_ids": ["named"]}),
        ])
        self.assertEqual(cr.assemble_checks_report("v01", findings, ["K2"])["summary"]["pass"], 0)
        plug = {**self.PLUG, "origin_mm": [5, 5, 5], "parent_part": "ghost_pcb"}
        self.assertEqual(_unverified_rows(kp.check_k2_io(assembly, _ctx(keepouts=[plug]))), [
            ("K2-io", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded",
                                                     "missing_parts": ["ghost_pcb"], "keepout_ids": ["usb_c"]}),
        ])
        self.assertEqual(_unverified_rows(kp.check_k2_io(assembly, _ctx(keepouts=[{**plug, "parent_part": None}]))), [
            ("K2-io", "invalid_manifold", {"reason": "invalid_manifold", "manifold_status": {"cracked": "NotManifold"},
                                           "keepout_ids": ["usb_c"]}),
        ])

        board_box = ((0, 0, 10), (50, 40, 11.6))
        parts = {
            "main_pcb": {"is_pcb": True, "pcb_exclude_parts": ["standoff"]},
            "aux_pcb": {"is_pcb": True, "pcb_exclude_parts": ["ghost_screw"]},
            "metal_lid": {"is_conductive": True},
            "metal_rail": {"is_conductive": True},
        }
        stubs = {
            "main_pcb": board_box, "aux_pcb": ((200, 0, 0), (210, 10, 1.6)), "standoff": ((0, 0, 6.5), (6, 6, 10)),
            "case_floor": ((-5, -5, 4), (55, 45, 6.6)), "metal_lid": ((0, 0, 12.6), (50, 40, 13.6)),
            "metal_rail": ((0, 60, 10), (50, 62, 11.6)), "far_wall": ((0, 0, -20), (50, 40, -18)),
        }
        cracked = _stub_boxes(stubs, invalid=("case_floor", "metal_lid", "far_wall", "metal_rail"))
        findings = list(kp.check_k6(cracked, _ctx(parts=parts)))
        self.assertTrue(all(f.severity == "unverified" for f in findings))
        self.assertEqual(_unverified_rows(findings), [
            ("K6", "invalid_manifold", {"reason": "invalid_manifold",
                                        "manifold_status": {"case_floor": "NotManifold", "metal_lid": "NotManifold"},
                                        "board_ids": ["main_pcb"]}),
            ("K6", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded",
                                                  "missing_parts": ["ghost_screw"], "board_ids": ["aux_pcb"]}),
        ])
        no_board = _stub_boxes({k: v for k, v in stubs.items() if k != "main_pcb"})
        rows = _unverified_rows(kp.check_k6(no_board, _ctx(parts={**parts, "ghost_plate": {"is_conductive": True}})))
        self.assertEqual(rows[0][2]["missing_parts"], ["ghost_plate", "ghost_screw", "main_pcb"])
        self.assertEqual(rows[0][2]["board_ids"], ["aux_pcb", "main_pcb"])
        bad_board = _stub_boxes(stubs, invalid=("main_pcb",))
        self.assertEqual(_unverified_rows(kp.check_k6(bad_board, _ctx(parts={"main_pcb": parts["main_pcb"]}))), [
            ("K6", "invalid_manifold", {"reason": "invalid_manifold", "manifold_status": {"main_pcb": "NotManifold"},
                                        "board_ids": ["main_pcb"]}),
        ])


class PlayAssemblySweepBoundaryTests(unittest.TestCase):
    CASE = ((0, 0, 0), (40, 16, 8))

    def test_k4_datum_single_body_missing_and_invalid_parts(self) -> None:
        self.assertEqual(list(ps.check_k4(_stub_boxes({}), _ctx())), [])
        self.assertEqual(list(ps.check_k4(_stub_boxes({"case": self.CASE}), _ctx())), [])
        stubs = {"case": self.CASE, "led": ((10, 5, 2), (30, 11, 3.6)), "cracked": ((12, 6, 3.6), (14, 8, 4))}
        assembly = _stub_boxes(stubs, invalid=("cracked",))
        findings = list(ps.check_k4(assembly, _ctx(parts={"led": {"alignment_critical": True},
                                                          "ghost": {"free_dirs": ["+z"]}})))
        self.assertTrue(all(f.severity == "unverified" for f in findings))
        self.assertEqual(_unverified_rows(findings), [
            ("K4", "invalid_manifold", {"reason": "invalid_manifold", "manifold_status": {"cracked": "NotManifold"},
                                        "target_parts": ["cracked", "led"]}),
            ("K4", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded", "missing_parts": ["ghost"],
                                                  "referenced_by": ["parts.ghost"]}),
        ])
        self.assertEqual(cr.assemble_checks_report("v01", findings, ["K4"])["summary"]["pass"], 0)
        bodies = [assembly.part_map[k] for k in ("case", "led")]
        for doc, expected in (
            ({}, "case"),
            ({"assembly_sequence": [{"step": 1, "part": "led", "insert_dir": [0, 0, 0]}]}, "led"),
            ({"assembly_sequence": [{"step": 1, "part": "ghost", "insert_dir": [0, 0, 0]}]}, "case"),
            ({"assembly_sequence": [{"step": 1, "part": "led", "insert_dir": [0, 0, -1]}]}, "case"),
        ):
            with self.subTest(datum=expected, doc=doc):
                self.assertEqual(ps._datum(_ctx(**doc), bodies), expected)
        self.assertEqual(ps._datum(dataclasses.replace(_ctx(), datum_root="led"), bodies), "led")
        fastened = _ctx(fasteners=[
            _fastener(id="f1", fastener_part="s1", target_part="case", through_parts=["led"]),
            _fastener(id="f2", fastener_part="knob", target_part="lid"),
        ])
        self.assertEqual(ps._fastened(fastened), {"case", "led"})

    def test_k5_sequence_cover_missing_and_invalid_parts(self) -> None:
        far = {"case": self.CASE, "led": ((100, 0, 0), (120, 10, 2)), "lid": ((-100, 0, 0), (-60, 16, 2)),
               "screw": ((10, 10, 8), (12, 12, 10))}
        assembly = _stub_boxes(far)
        self.assertEqual(list(ps.check_k5(_stub_boxes({"case": self.CASE}), _ctx())), [])
        pair = _stub_boxes({"case": self.CASE, "led": far["led"]})
        self.assertEqual(_kinds(ps.check_k5(pair, _ctx(requires_service_cover=False))), [("K5", "blocker", "sequence_missing")])
        screw = _fastener(id="f1", fastener_part="screw", target_part="case", through_parts=["lid"])
        missing_seq = list(ps.check_k5(assembly, _ctx(fasteners=[screw], requires_service_cover=False)))
        self.assertEqual(_kinds(missing_seq), [("K5", "blocker", "sequence_missing")])
        self.assertEqual(missing_seq[0].parts, ("case", "led", "lid"))
        self.assertEqual(missing_seq[0].measured["assembly_sequence_declared"], False)
        self.assertEqual(cr.assemble_checks_report("v01", missing_seq, ["K5"])["summary"]["pass"], 0)
        down = [0, 0, -1]
        disorder = [
            {"step": 1, "part": "case", "insert_dir": [0, 0, 0]},
            {"step": 3, "part": "led", "insert_dir": down},
            {"step": 2, "part": "led", "insert_dir": down},
        ]
        rows = list(ps.check_k5(assembly, _ctx(assembly_sequence=disorder, fasteners=[screw], requires_service_cover=False)))
        self.assertEqual(_kinds(rows), [("K5", "blocker", "sequence_order")])
        self.assertEqual(rows[0].parts, ("led", "lid"))
        self.assertEqual({k: rows[0].measured[k] for k in ("parts_not_in_sequence", "duplicate_parts", "non_ascending_steps")},
                         {"parts_not_in_sequence": ["lid"], "duplicate_parts": ["led"], "non_ascending_steps": [2]})
        complete = [
            {"step": 1, "part": "case", "insert_dir": [0, 0, 0], "fastener_ids": ["f1", "f9", "f2"]},
            {"step": 2, "part": "led", "insert_dir": down},
            {"step": 3, "part": "lid", "insert_dir": down},
            {"step": 4, "part": "ghost", "insert_dir": down},
        ]
        ghost_screw = _fastener(id="f2", fastener_part="ghost_screw", target_part="case")
        findings = list(ps.check_k5(assembly, _ctx(assembly_sequence=complete, fasteners=[screw, ghost_screw],
                                                   requires_service_cover=False)))
        self.assertTrue(all(f.severity == "unverified" for f in findings))
        self.assertEqual(_unverified_rows(findings), [
            ("K5", "fastener_ids_not_declared", {"reason": "fastener_ids_not_declared", "fastener_ids": ["f9"]}),
            ("K5", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded",
                                                  "missing_parts": ["ghost", "ghost_screw"],
                                                  "sequence_parts": ["case", "ghost"]}),
        ])
        self.assertEqual(cr.assemble_checks_report("v01", findings, ["K5"])["summary"]["pass"], 0)
        clean = [dict(complete[0], fastener_ids=["f1"]), *complete[1:3]]
        no_cover = list(ps.check_k5(assembly, _ctx(assembly_sequence=clean, fasteners=[screw],
                                                   requires_service_cover=True)))
        self.assertEqual(_kinds(no_cover), [("K5", "blocker", "service_cover_missing")])
        base_cover = [dict(clean[0], service_cover=True), *clean[1:]]
        self.assertEqual(_unverified_rows(ps.check_k5(assembly, _ctx(assembly_sequence=base_cover, fasteners=[screw],
                                                                      requires_service_cover=True))), [
            ("K5", "service_cover_without_insert_dir", {"reason": "service_cover_without_insert_dir", "step": 1}),
        ])
        overhead = _stub_boxes({**far, "cracked": ((105, 2, 20), (110, 6, 22))}, invalid=("cracked",))
        blocked = [clean[0], {"step": 2, "part": "cracked", "insert_dir": [1, 0, 0]},
                   {"step": 3, "part": "led", "insert_dir": down}, {"step": 4, "part": "lid", "insert_dir": [0, 1, 0]}]
        self.assertEqual(_unverified_rows(ps.check_k5(overhead, _ctx(assembly_sequence=blocked, fasteners=[screw],
                                                                      requires_service_cover=False))), [
            ("K5", "invalid_manifold", {"reason": "invalid_manifold", "manifold_status": {"cracked": "NotManifold"},
                                        "sequence_parts": ["cracked", "led"]}),
        ])

    def test_k10_sweep_undeclared_undefined_missing_and_invalid_joints(self) -> None:
        empty = _stub_boxes({})
        self.assertEqual(_unverified_rows(ps.check_k10_sweep(empty, _ctx())), [
            ("K10-sweep", "joints_not_declared", {"reason": "joints_not_declared"}),
        ])
        self.assertEqual(list(ps.check_k10_sweep(empty, _ctx(joints=[]))), [])
        hinge = {"id": "hinge", "parent": "frame", "child": "flap", "kind": "revolute", "origin_mm": [0, 0, 0],
                 "axis": [1, 0, 0], "range_deg": [0, 90]}
        slide = {"id": "slide", "parent": "rail", "child": "carriage", "kind": "linear", "origin_mm": [0, 0, 0],
                 "axis": [1, 0, 0], "range_mm": [0, 10]}
        spin = {"id": "spin", "parent": "frame", "child": "drum", "kind": "cylindrical", "axis": [0, 0, 1],
                "range_deg": [0, 360]}
        undefined = [{k: v for k, v in hinge.items() if k != "range_deg"},
                     {k: v for k, v in slide.items() if k != "range_mm"}, spin,
                     {**spin, "id": "loose", "origin_mm": [0, 0, 0], "range_deg": None}]
        rows = _unverified_rows(ps.check_k10_sweep(empty, _ctx(joints=undefined)))
        self.assertEqual(rows, [("K10-sweep", "joint_motion_undefined", {
            "reason": "joint_motion_undefined", "joint_ids": ["hinge", "loose", "slide", "spin"],
            "missing_fields": {"hinge": ["range_deg"], "loose": ["range_deg or range_mm"], "slide": ["range_mm"],
                               "spin": ["origin_mm"]},
        })])
        stubs = {"carriage": ((0, 0, 0), (10, 10, 10)), "rail": ((100, 100, 100), (110, 110, 110)),
                 "near_cracked": ((24, 0, 0), (30, 10, 10)), "far_cracked": ((60, 0, 0), (70, 10, 10)),
                 "bad_flap": ((0, 50, 0), (5, 55, 5))}
        assembly = _stub_boxes(stubs, invalid=("near_cracked", "far_cracked", "bad_flap"))
        joints = [slide, {**hinge, "parent": "rail", "child": "bad_flap"}, {**hinge, "id": "lost", "child": "ghost_flap"},
                  {"id": "drive", "parent": "near_cracked", "child": "carriage", "kind": "driven_rigid"}]
        findings = list(ps.check_k10_sweep(assembly, _ctx(joints=joints)))
        self.assertTrue(all(f.severity == "unverified" for f in findings))
        self.assertEqual(_unverified_rows(findings), [
            ("K10-sweep", "invalid_manifold", {"reason": "invalid_manifold",
                                               "manifold_status": {"bad_flap": "NotManifold"},
                                               "joint_ids": ["hinge"]}),
            ("K10-sweep", "referenced_part_not_loaded", {"reason": "referenced_part_not_loaded",
                                                         "missing_parts": ["frame", "ghost_flap"],
                                                         "joint_ids": ["lost"]}),
        ])
        flap_stubs = _stub_boxes({"frame": ((0, 0, 0), (40, 40, 2)), "flap": ((0, 0, 3), (10, 10, 4))})
        nothing_moves = [{**hinge, "id": "empty", "moving_parts": []}, {**hinge, "id": "ghostly", "child": "dummy"}]
        rows = _unverified_rows(ps.check_k10_sweep(flap_stubs, _ctx(joints=nothing_moves,
                                                                     parts={"dummy": {"is_reference": True}})))
        self.assertEqual(rows, [("K10-sweep", "joint_motion_undefined", {
            "reason": "joint_motion_undefined", "joint_ids": ["empty", "ghostly"],
            "missing_fields": {"empty": ["moving_parts"], "ghostly": ["moving_parts"]},
        })])
        without_drive = list(ps.check_k10_sweep(assembly, _ctx(joints=joints[:3])))
        self.assertEqual(_unverified_rows(without_drive)[0][2]["manifold_status"],
                         {"bad_flap": "NotManifold", "near_cracked": "NotManifold"})
        self.assertEqual(_unverified_rows(without_drive)[0][2]["joint_ids"], ["hinge", "slide"])
        self.assertEqual(cr.assemble_checks_report("v01", without_drive, ["K10-sweep"])["summary"]["pass"], 0)


def _labelled(name: str, shape: Any) -> Any:
    shape.label = name
    return shape


def _write_step(path: Path, named: Sequence[Tuple[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    export_step(Compound(children=[_labelled(n, s) for n, s in named], label=path.stem), str(path))
    return path


def _column(radius: float, z0: float, z1: float) -> Any:
    return Pos(0, 0, z0) * Cylinder(radius, z1 - z0, align=(Align.CENTER, Align.CENTER, Align.MIN))


def _slab(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> Any:
    return Pos((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2) * Box(x1 - x0, y1 - y0, z1 - z0)


def _profile(kind: str, radius: float, flat: float, z0: float, z1: float) -> Any:
    round_part = _column(radius, z0, z1)
    if kind == "round":
        return round_part
    if kind == "double_d":
        return round_part & _slab(-radius, radius, -flat, flat, z0, z1)
    return round_part & _slab(-radius, flat, -radius, radius, z0, z1)


def _drive_pair(shaft: str, bore: str, *, shaft_flat: float = 1.5, bore_r: float = 2.6, bore_flat: float = 1.6,
                place: Any = None) -> List[Tuple[str, Any]]:
    motor = _column(14.0, -19.0, 0.0) + _profile(shaft, 2.5, shaft_flat, -0.5, 10.0)
    hub = _column(6.0, 1.0, 9.0) - _profile(bore, bore_r, bore_flat, 0.0, 10.0)
    if place is not None:
        motor, hub = place * motor, place * hub
    return [("motor", motor), ("hub", hub)]


def _sector(radius: float, start_deg: float, span_deg: float, z0: float, z1: float) -> Any:
    wedge = Cylinder(radius, z1 - z0, arc_size=span_deg, align=(Align.NONE, Align.NONE, Align.MIN))
    return Pos(0, 0, z0) * Rot(0, 0, start_deg) * wedge


def _keyed_pair(slot_start_deg: float) -> List[Tuple[str, Any]]:
    shaft = _column(2.5, -0.5, 10.0) + _sector(3.5, -10.0, 20.0, -0.5, 10.0)
    motor = _column(14.0, -19.0, 0.0) + shaft
    hub = _column(6.0, 1.0, 9.0) - (_column(2.6, 0.0, 10.0) + _sector(3.6, slot_start_deg, 75.0, 0.0, 10.0))
    return [("motor", motor), ("hub", hub)]



def _kc_window(**overrides: Any) -> Dict[str, Any]:
    kc: Dict[str, Any] = {"id": "window", "kind": "window_aperture", "parts": ["bezel", "stopper"], "view_axis": "y",
                          "measure_axis": "z"}
    kc.update(overrides)
    return {k: v for k, v in kc.items() if v is not None}


class SectionAndKcBoundaryTests(unittest.TestCase):
    def test_tc23_k0_kc_reference_invalid_and_axis_errors_are_unverified(self) -> None:
        bezel = _stub_assembly("bezel", "stopper", invalid=("stopper",))
        findings = list(pro.check_k0(bezel, _ctx(kcs=[_kc_window()])))
        self.assertEqual(_ids(findings), [("K0-kc", "unverified")])
        self.assertEqual(findings[0].measured["reason"], "invalid_manifold")
        reference = list(pro.check_k0(_stub_assembly("bezel", "stopper"),
                                      _ctx(kcs=[_kc_window()], parts={"stopper": {"is_reference": True}})))
        self.assertEqual([f.measured["reason"] for f in reference], ["reference_part_excluded"])
        for kc, reason in (
            (_kc_window(view_axis=None), "kc_axes_missing"),
            (_kc_window(measure_axis=None), "kc_axes_missing"),
            (_kc_window(measure_axis="-y"), "measure_axis_parallel_to_view_axis"),
            (_kc_window(min_mm=1.0), "window_limit_unsupported"),
            (_kc_window(target_mm=[0.0, 0.5]), "window_limit_unsupported"),
        ):
            with self.subTest(reason=reason, kc=kc):
                found = list(pro.check_k0(_stub_assembly("bezel", "stopper"), _ctx(kcs=[kc])))
                self.assertEqual(_ids(found), [("K0-kc", "unverified")])
                self.assertEqual(found[0].measured, {"reason": reason, "kc_id": "window"})
                self.assertIsNone(found[0].location_mm)
                self.assertEqual(cr.assemble_checks_report("v01", found, ["K0"])["summary"]["pass"], 0)

    def test_tc22_findings_without_a_place_are_left_alone_and_nothing_is_written(self) -> None:
        findings = (
            CheckFinding(id="K0", severity="blocker", parts=(), measured={}, rule={}, suggested_action="x"),
            CheckFinding(id="K1", severity="unverified", parts=("a",), measured={}, rule={}, suggested_action="x",
                         location_mm=(0.0, 0.0, 0.0)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(sr.attach_auto_sections(findings, _stub_assembly("a"), Path(tmp)), findings)
            self.assertFalse((Path(tmp) / "views").exists())
        with self.assertRaises(ValueError):
            sr.render_section_svg(findings[0], _stub_assembly("a"))
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); import mnx_core.section_render;"
            f"print(sorted(m for m in sys.modules if m.split('.')[0] in {set(CAD_MODULE_ROOTS + ('playwright',))!r}))"
        )
        res = subprocess.run([sys.executable, "-I", "-c", probe, str(PLUGIN_PYTHON_DIR)], capture_output=True,
                             text=True, timeout=120)
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "[]"), res.stderr)


def _drive_joint(**overrides: Any) -> Dict[str, Any]:
    joint: Dict[str, Any] = {"id": "drive", "parent": "motor", "child": "hub", "kind": "driven_rigid",
                             "origin_mm": [0, 0, 0], "axis": [0, 0, 1], "drive_lock": "double_d"}
    joint.update(overrides)
    return joint


class _StepFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assembly(self, named: Sequence[Tuple[str, Any]], name: str = "asm") -> Any:
        return gio.load_assembly(_write_step(self.base / f"{name}.step", named))


@CAD.case
class KinematicCadTests(_StepFixture):
    def test_sweep_threshold_matches_core(self) -> None:
        self.assertEqual(pro.V_SWEEP_MIN_MM3, cc.V_SWEEP_MIN_MM3)

    def test_tc06_k3_resting_plane_protrusion_and_acrylic_edge_distance(self) -> None:
        base = ("base", _slab(0, 40, 0, 20, 0, 3))
        screw = ("m3_screw", Pos(10, 10, 0) * (_column(2.75, -2.0, 0.0) + _column(1.5, 0.0, 6.0)))
        assembly = self._assembly([base, screw])
        fastener = {"id": "f1", "fastener_part": "m3_screw", "target_part": "base", "nominal_d_mm": 3.0,
                    "target_kind": "through_nut", "engagement_mm": 3.0}
        protruding = list(pro.check_k3(assembly, _ctx(resting_plane_z=0.0, has_feet=False, fasteners=[fastener])))
        self.assertEqual(_kinds(protruding), [("K3-protrusion", "blocker", "resting_plane_protrusion")])
        self.assertAlmostEqual(protruding[0].measured["z_min_mm"], -2.0, places=3)
        self.assertAlmostEqual(protruding[0].measured["protrusion_mm"], 2.0, places=3)
        self.assertTrue(all(math.isclose(a, b, abs_tol=1e-3)
                            for a, b in zip(protruding[0].location_mm, (10.0, 10.0, -2.0))))
        self.assertEqual(cr.assemble_checks_report("v01", protruding, ["K3"])["summary"]["pass"], 0)
        self.assertEqual(list(pro.check_k3(assembly, _ctx(resting_plane_z=0.0, has_feet=True, fasteners=[fastener]))), [])
        undeclared = list(pro.check_k3(assembly, _ctx(has_feet=False, fasteners=[fastener])))
        self.assertEqual(_ids(undeclared), [("K3-protrusion", "unverified")])
        self.assertEqual(dict(undeclared[0].measured), {"reason": "resting_plane_not_declared", "fastener_ids": ["f1"]})
        flush = self._assembly([base, ("m3_screw", Pos(10, 10, 0) * (_column(2.75, 0.0, 1.5) + _column(1.5, 1.5, 6.0)))],
                               name="flush")
        self.assertEqual(list(pro.check_k3(flush, _ctx(resting_plane_z=0.0, has_feet=False, fasteners=[fastener]))), [])
        for edge, expected in ((5.0, [("K3", "blocker", "acrylic_edge_distance")]), (6.0, [])):
            with self.subTest(edge_distance_mm=edge):
                acrylic = {**fastener, "id": "f2", "target_material_category": "acrylic",
                           "hole_diameter_mm": 4.0, "edge_distance_mm": edge}
                findings = list(pro.check_k3(assembly, _ctx(resting_plane_z=0.0, has_feet=True, fasteners=[acrylic])))
                self.assertEqual(_kinds(findings), expected)

    def test_tc07_k9_rot_round_bore_press_fit_and_missing_lock_are_blockers(self) -> None:
        round_bore = self._assembly(_drive_pair("double_d", "round", bore_r=2.7), name="round")
        for lock in ("double_d", None, "none"):
            with self.subTest(drive_lock=lock):
                findings = list(pro.check_k9_rot(round_bore, _ctx(joints=[_drive_joint(drive_lock=lock)])))
                self.assertEqual(_ids(findings), [("K9-rot", "blocker")])
                self.assertEqual(findings[0].parts, ("hub", "motor"))
                if lock == "double_d":
                    measured = findings[0].measured
                    self.assertEqual(measured["v0_mm3"], 0.0)
                    self.assertLess(max(measured["delta_v_plus_mm3"], measured["delta_v_minus_mm3"]), 1e-2)
                    self.assertEqual([v["angle_deg"] for v in measured["volumes_mm3"]], list(pro.K9_ROT_ANGLES_DEG))
                    self.assertTrue(all(math.isclose(a, b, abs_tol=1e-6)
                                        for a, b in zip(findings[0].location_mm, (0.0, 0.0, 5.0))))
        press = self._assembly(_drive_pair("round", "round", bore_r=2.4), name="press")
        findings = list(pro.check_k9_rot(press, _ctx(joints=[_drive_joint(drive_lock="spline")])))
        self.assertEqual(_ids(findings), [("K9-rot", "blocker")])
        self.assertGreater(findings[0].measured["v0_mm3"], 10.0)
        self.assertLess(abs(findings[0].measured["delta_v_plus_mm3"]), 1e-2)
        self.assertLess(abs(findings[0].measured["delta_v_minus_mm3"]), 1e-2)
        for slot_start, locked_key, free_key in ((-10.0, "delta_v_plus_mm3", "delta_v_minus_mm3"),
                                                 (-65.0, "delta_v_minus_mm3", "delta_v_plus_mm3")):
            with self.subTest(one_sided_key=locked_key):
                keyed = self._assembly(_keyed_pair(slot_start), name="keyed")
                findings = list(pro.check_k9_rot(keyed, _ctx(joints=[_drive_joint(drive_lock="keyway")])))
                self.assertEqual(_ids(findings), [("K9-rot", "blocker")])
                self.assertGreater(findings[0].measured[locked_key], 1.0)
                self.assertLess(findings[0].measured[free_key], 1e-2)
        stepper = {"id": "stepper", "part": "motor", "kind": "stepper"}
        for doc, expected in (
            ({"actuators": [stepper], "joints": []}, [("K9-rot", "unverified")]),
            ({}, [("K9-rot", "unverified")]),
            ({"actuators": [stepper]}, [("K9-rot", "unverified")]),
            ({"joints": []}, []),
            ({"joints": [], "actuators": [{"id": "sol", "kind": "solenoid"}]}, []),
        ):
            with self.subTest(doc=sorted(doc)):
                findings = list(pro.check_k9_rot(press, _ctx(**doc)))
                self.assertEqual(_ids(findings), expected)
                if expected:
                    self.assertEqual(findings[0].measured["reason"], "driven_rigid_not_declared")

    def test_tc08_k9_rot_double_d_fit_passes_on_x_and_oblique_axes(self) -> None:
        oblique_axis = [math.sqrt(0.5), math.sqrt(0.5), 0.0]
        for name, place, origin, axis in (
            ("x axis", Rot(0, 90, 0), [0, 0, 0], [1, 0, 0]),
            ("oblique off origin", Pos(10, -5, 3) * Rot(0, 0, 45) * Rot(0, 90, 0), [10, -5, 3], oblique_axis),
        ):
            with self.subTest(case=name):
                fit = self._assembly(_drive_pair("double_d", "double_d", place=place), name="fit")
                joint = _drive_joint(origin_mm=origin, axis=axis)
                self.assertEqual(list(pro.check_k9_rot(fit, _ctx(joints=[joint]))), [])
                driver, follower = fit.part_map["motor"].manifold, fit.part_map["hub"].manifold
                self.assertLess((driver ^ follower).volume(), 1e-3)
                for deg in (10.0, -10.0, 45.0, -45.0):
                    turned = follower.transform(pro._rotation_3x4(tuple(origin), tuple(axis), deg))
                    self.assertGreater((driver ^ turned).volume(), 1e-2)
                spinning = self._assembly(_drive_pair("double_d", "round", bore_r=2.7, place=place), name="spin")
                self.assertEqual(_ids(pro.check_k9_rot(spinning, _ctx(joints=[joint]))), [("K9-rot", "blocker")])

    def test_tc09_k9_rot_set_screw_must_land_square_on_the_flat(self) -> None:
        assembly = self._assembly(_drive_pair("single_d", "single_d", shaft_flat=2.0, bore_flat=2.1), name="flat")
        def tilted(deg: float) -> Dict[str, Any]:
            tilt = math.radians(deg)
            return {"set_screw_axis": [-math.cos(tilt), 0.0, -math.sin(tilt)],
                    "set_screw_origin_mm": [2 + 4 * math.cos(tilt), 0, 5 + 4 * math.sin(tilt)]}

        base = {"drive_lock": "set_screw_flat", "set_screw_origin_mm": [6, 0, 5], "set_screw_axis": [-1, 0, 0],
                "flat_origin_mm": [2, 0, 5], "flat_normal": [1, 0, 0]}
        for name, change in (("square", {}), ("hit 0.20 mm from the flat", {"flat_origin_mm": [1.8, 0, 5]}),
                             ("axis 15.0 deg off the normal", tilted(15.0))):
            with self.subTest(passes=name):
                self.assertEqual(list(pro.check_k9_rot(assembly, _ctx(joints=[_drive_joint(**{**base, **change})]))), [])
        for name, change, expect in (
            ("ray misses the shaft", {"set_screw_origin_mm": [6, 10, 5]}, {"ray_hit": False}),
            ("hit 0.3 mm from the flat", {"flat_origin_mm": [1.7, 0, 5]}, {"plane_distance_mm": 0.3}),
            ("hit 0.21 mm from the flat", {"flat_origin_mm": [1.79, 0, 5]}, {"plane_distance_mm": 0.21}),
            ("axis 25 deg off the normal", tilted(25.0), {"axis_angle_deg": 25.0}),
            ("axis 15.5 deg off the normal", tilted(15.5), {"axis_angle_deg": 15.5}),
        ):
            with self.subTest(case=name):
                findings = list(pro.check_k9_rot(assembly, _ctx(joints=[_drive_joint(**{**base, **change})])))
                self.assertEqual(_ids(findings), [("K9-rot", "blocker")])
                for key, value in expect.items():
                    if isinstance(value, bool):
                        self.assertIs(findings[0].measured[key], value)
                    else:
                        self.assertAlmostEqual(findings[0].measured[key], value, places=4)
                if findings[0].measured["ray_hit"]:
                    self.assertTrue(all(math.isclose(a, b, abs_tol=1e-4)
                                        for a, b in zip(findings[0].measured["hit_point_mm"], (2.0, 0.0, 5.0))))
        absent = list(pro.check_k9_rot(assembly, _ctx(joints=[_drive_joint(
            **{k: v for k, v in base.items() if k != "flat_normal"})])))
        self.assertEqual([(f.id, f.severity, f.measured["reason"], f.measured["missing_fields"]) for f in absent],
                         [("K9-rot", "unverified", "set_screw_geometry_missing", ["flat_normal"])])


def _close(a: Optional[Sequence[float]], b: Sequence[float], tol: float = 1e-3) -> bool:
    return a is not None and all(math.isclose(x, y, abs_tol=tol) for x, y in zip(a, b))


def _by_keepout(findings: Sequence[CheckFinding]) -> Dict[str, CheckFinding]:
    return {f.measured["keepout_id"]: f for f in findings}


def _battery_case(rib_x0: float, wall_x0: float, wall_y0: float) -> Any:
    return (
        _slab(0, wall_x0 + 2, 0, wall_y0 + 2, 0, 2)
        + _slab(wall_x0, wall_x0 + 2, 0, wall_y0 + 2, 2, 30)
        + _slab(0, wall_x0 + 2, wall_y0, wall_y0 + 2, 2, 30)
        + _slab(rib_x0, rib_x0 + 4, 0, 12, 2, 15)
    )


def _usb_parts(wall_y0: float, wall_y1: float) -> List[Tuple[str, Any]]:
    wall = _slab(-30, 30, wall_y0, wall_y1, -10, 20) - _slab(-5, 5, wall_y0 - 1, wall_y1 + 1, -0.9, 4.1)
    return [
        ("case_back", wall),
        ("usb_receptacle", _slab(-4.5, 4.5, -7.5, 0, 0, 3.2)),
        ("driver_pcb", _slab(-20, 20, -30, -1.5, -1.6, 0)),
    ]


def _board_parts(case_top: float, *extra: Tuple[str, Any]) -> List[Tuple[str, Any]]:
    standoffs = [(f"standoff_{i}", Pos(x, y, 0) * _column(3.0, case_top, 10.0))
                 for i, (x, y) in enumerate(((5, 5), (45, 5), (5, 35), (45, 35)), start=1)]
    return [("main_pcb", _slab(0, 50, 0, 40, 10, 11.6)), ("case", _slab(-5, 55, -5, 45, case_top - 2.6, case_top)),
            *standoffs, *extra]


STANDOFFS = ["standoff_1", "standoff_2", "standoff_3", "standoff_4"]


@CAD.case
class KeepoutPcbCadTests(_StepFixture):
    def test_keepout_thresholds_match_core(self) -> None:
        self.assertEqual(kp.V_STATIC_MIN_MM3, cc.V_STATIC_MIN_MM3)
        self.assertEqual(kp.DISTANCE_EPS_MM, cc.DISTANCE_EPS_MM)

    def test_tc10_k2_cots_max_wire_bend_and_slack_bay(self) -> None:
        keepouts = [
            {"id": "battery_max", "kind": "cots_max", "shape": "box", "origin_mm": [15, 20, 12.5],
             "size_mm": [30, 20, 21], "parent_part": "battery"},
            {"id": "wire_bend", "kind": "wire_bend", "shape": "cylinder", "origin_mm": [50, 20, 10], "axis": [1, 0, 0],
             "length_mm": 10, "diameter_mm": 8},
            {"id": "slack", "kind": "wire_slack_bay", "shape": "box", "origin_mm": [45, 35, 10], "size_mm": [8, 6, 6],
             "direction": [1, 0, 0], "up_axis": [0, 0, 1]},
        ]
        battery = ("battery", Pos(15, 20, 2) * _column(8.0, 0.0, 18.0))
        flawed = self._assembly([("case", _battery_case(28, 58, 38)), battery], name="flawed")
        findings = list(kp.check_k2(flawed, _ctx(keepouts=keepouts)))
        self.assertEqual(_ids(findings), [("K2", "blocker")] * 3)
        got = _by_keepout(findings)
        segments = kp._circle_segments(4.0)
        polygon_area = segments / 2.0 * 16.0 * math.sin(2.0 * math.pi / segments)
        for kid, parts, volume, location in (
            ("battery_max", ("battery", "case"), 52.0, (29.0, 11.0, 8.5)),
            ("slack", ("case",), 36.0, (45.0, 38.5, 10.0)),
            ("wire_bend", ("case",), 2.0 * polygon_area, (59.0, 20.0, 10.0)),
        ):
            with self.subTest(keepout=kid):
                self.assertEqual(got[kid].parts, parts)
                self.assertEqual(got[kid].measured["colliding_part"], "case")
                self.assertAlmostEqual(got[kid].measured["intersection_volume_mm3"], volume, places=2)
                self.assertTrue(_close(got[kid].location_mm, location), got[kid].location_mm)
        self.assertGreater(2.0 * polygon_area, 0.99 * 2.0 * math.pi * 16.0)
        report = cr.assemble_checks_report("v01", findings, ["K2"])
        self.assertEqual((report["summary"]["blocker"], report["summary"]["pass"]), (3, 0))
        self.assertTrue(all(f["resolution_mode"] == "design_decision" for f in report["findings"]))
        fixed = self._assembly([("case", _battery_case(32, 62, 42)), battery], name="fixed")
        self.assertEqual(list(kp.check_k2(fixed, _ctx(keepouts=keepouts))), [])

    def test_tc11_k2_tool_access_hits_a_neighbouring_drum_not_only_the_case(self) -> None:
        import manifold3d

        tilt = [0.5, 0.0, math.sqrt(0.75)]
        tool = {"id": "socket", "kind": "tool_access", "shape": "cylinder", "origin_mm": [0, 0, 8], "axis": tilt,
                "length_mm": 80, "diameter_mm": 14, "parent_part": "frame", "exclude_parts": ["m5_nut"]}
        base = [("frame", _slab(-20, 20, -20, 20, 0, 10)), ("m5_nut", _column(4.6, 10.0, 14.0)),
                ("shelf", _slab(-50, 80, -20, 20, 60, 62))]
        drum = Pos(22, 0, 40) * Rot(90, 0, 0) * Cylinder(8.0, 20.0)
        parts = {"shelf": {"is_reference": True}}
        blocked = self._assembly(base + [("drum_a", drum)], name="blocked")
        findings = list(kp.check_k2(blocked, _ctx(parts=parts, keepouts=[tool])))
        self.assertEqual(_ids(findings), [("K2", "blocker")])
        self.assertEqual((findings[0].parts, findings[0].measured["colliding_part"]), (("drum_a", "frame"), "drum_a"))
        self.assertGreater(findings[0].measured["intersection_volume_mm3"], 1.0)
        loc = findings[0].location_mm
        self.assertLessEqual(math.hypot(loc[0] - 22.0, loc[2] - 40.0), 8.0)
        rel = [loc[0], loc[1], loc[2] - 8.0]
        along = sum(rel[i] * tilt[i] for i in range(3))
        self.assertLessEqual(math.sqrt(sum((rel[i] - along * tilt[i]) ** 2 for i in range(3))), 7.0)

        clear = self._assembly(base, name="clear")
        context = _ctx(parts=parts, keepouts=[tool])
        self.assertEqual(list(kp.check_k2(clear, context)), [])
        solid = kp._shape_solid(manifold3d, kp._keepout_shape(context.keepouts[0], kp._diagonal(clear)))
        for key in ("frame", "m5_nut", "shelf"):
            with self.subTest(really_overlaps=key):
                self.assertGreater((solid ^ clear.part_map[key].manifold).volume(), 1.0)
        for name, doc, colliding in (
            ("nut not excluded", {"parts": parts, "keepouts": [{**tool, "exclude_parts": []}]}, "m5_nut"),
            ("shelf not a reference", {"keepouts": [tool]}, "shelf"),
            ("no parent_part", {"parts": parts, "keepouts": [{**tool, "parent_part": None}]}, "frame"),
        ):
            with self.subTest(case=name):
                findings = list(kp.check_k2(clear, _ctx(**doc)))
                self.assertEqual([(f.id, f.severity, f.measured["colliding_part"]) for f in findings],
                                 [("K2", "blocker", colliding)])
        straight = {**tool, "origin_mm": [0, 0, 14], "axis": [0, 0, 1], "length_mm": 40, "exclude_parts": []}
        moved = self._assembly(base[:2] + [("drum_a", Pos(40, 0, 30) * Rot(90, 0, 0) * Cylinder(8.0, 20.0))],
                               name="moved")
        self.assertEqual(list(kp.check_k2(moved, _ctx(keepouts=[straight]))), [])
        self.assertEqual(list(kp.check_k2(moved, _ctx(keepouts=[tool]))), [])

    def test_tc12_k2_io_stepped_plug_recess_and_parallel_up_axis(self) -> None:
        plug = {"id": "usb_c", "kind": "io_plug", "shape": "stepped_prism", "origin_mm": [0, 0, 1.6],
                "direction": [0, 1, 0], "up_axis": [0, 0, 1], "tongue_size_mm": [8.4, 2.6, 6.65],
                "overmold_size_mm": [12.4, 6.6, 20.0], "parent_part": "driver_pcb", "interface_id": "usb_c"}
        usb = {"id": "usb_c", "part": "driver_pcb", "kind": "usb_c", "direction": [0, 1, 0]}
        box_plug = {k: v for k, v in plug.items() if k not in ("shape", "tongue_size_mm", "overmold_size_mm")}
        box_plug.update(shape="box", size_mm=[12.4, 6.6, 20.0])
        recessed = self._assembly(_usb_parts(21.5, 23.5), name="recessed")
        span = kp._diagonal(recessed)
        for name, keepout in (("stepped_prism", plug), ("box from library_store", box_plug)):
            with self.subTest(shape=name):
                findings = list(kp.check_k2_io(recessed, _ctx(external_interfaces=[usb], keepouts=[keepout])))
                self.assertEqual(_ids(findings), [("K2-io", "blocker")])
                self.assertEqual(findings[0].parts, ("case_back", "driver_pcb"))
                measured = findings[0].measured
                self.assertAlmostEqual(measured["intersection_volume_mm3"], (12.4 * 6.6 - 10.0 * 5.0) * 2.0, places=2)
                self.assertEqual((measured["interface_id"], measured["max_wall_recess_mm"]), ("usb_c", 1.5))
                self.assertAlmostEqual(measured["plug_reach_mm"], span + 20.0, places=4)
                self.assertTrue(_close(findings[0].location_mm, (0.0, 22.5, 1.6)), findings[0].location_mm)
        self.assertEqual(list(pro.check_k0(recessed, _ctx(tier=3, external_interfaces=[usb], keepouts=[plug]))), [])

        near = self._assembly(_usb_parts(-1.0, 1.0) + [("header", _slab(-3, 3, -14, -10, 0, 8))], name="near")
        self.assertEqual(list(kp.check_k2_io(near, _ctx(keepouts=[plug]))), [])
        for outer, recess, expected in ((1.4, None, []), (1.6, None, [("K2-io", "blocker")]), (1.6, 2.0, [])):
            with self.subTest(outer_face_mm=outer, max_wall_recess_mm=recess):
                wall = self._assembly(_usb_parts(outer - 2.0, outer), name="edge")
                keepout = plug if recess is None else {**plug, "max_wall_recess_mm": recess}
                findings = list(kp.check_k2_io(wall, _ctx(keepouts=[keepout])))
                self.assertEqual(_ids(findings), expected)
                if expected:
                    self.assertAlmostEqual(findings[0].measured["intersection_volume_mm3"],
                                           (12.4 * 6.6 - 10.0 * 5.0) * 0.1, places=2)
        for up in ([0, 1, 0], [0.0, 0.995, math.sqrt(1 - 0.995 ** 2)]):
            with self.subTest(up_axis=up):
                errors = am.validate_audit_manifest({"schema_version": 1, "keepouts": [{**plug, "up_axis": up}]})
                self.assertTrue(any("up_axis" in e and "parallel" in e for e in errors), errors)
                with self.assertRaises(am.AuditManifestValidationError):
                    _ctx(keepouts=[{**plug, "up_axis": up}])

    def test_tc13_k6_tht_leads_board_subtraction_and_lead_override(self) -> None:
        pcb = {"is_pcb": True, "pcb_exclude_parts": STANDOFFS}
        flawed = self._assembly(_board_parts(6.6), name="flawed")
        findings = list(kp.check_k6(flawed, _ctx(parts={"main_pcb": pcb})))
        self.assertEqual(_ids(findings), [("K6", "blocker")])
        self.assertEqual(findings[0].parts, ("case", "main_pcb"))
        measured = findings[0].measured
        self.assertEqual((measured["check"], measured["colliding_part"], measured["tht_lead_mm"], measured["step_mm"]),
                         ("tht_lead", "case", 3.5, 0.25))
        self.assertEqual(measured["board_bottom_normal"], [0.0, 0.0, -1.0])
        self.assertAlmostEqual(measured["intersection_volume_mm3"], 0.1 * 50 * 40, places=1)
        self.assertTrue(_close(findings[0].location_mm, (25.0, 20.0, 6.55)), findings[0].location_mm)
        unexcluded = list(kp.check_k6(flawed, _ctx(parts={"main_pcb": {"is_pcb": True}})))
        self.assertEqual(sorted(f.measured["colliding_part"] for f in unexcluded), ["case"] + STANDOFFS)

        label = ("label", _slab(10, 20, 10, 20, 9.97, 10.0))
        display = ("display", _slab(5, 45, 5, 35, 11.6, 14.0))
        fixed = self._assembly(_board_parts(6.0, label, display), name="fixed")
        self.assertEqual(list(kp.check_k6(fixed, _ctx(parts={"main_pcb": pcb}))), [])
        for name, extra in (("tht_lead_mm 0", {"tht_lead_mm": 0.0}), ("tht_lead_mm 3.0", {"tht_lead_mm": 3.0}),
                            ("leads point up", {"board_bottom_normal": [0, 0, 1]})):
            with self.subTest(case=name):
                self.assertEqual(list(kp.check_k6(flawed, _ctx(parts={"main_pcb": {**pcb, **extra}}))), [])
        for lead, expected in ((3.3, []), (3.45, [("K6", "blocker")])):
            with self.subTest(tht_lead_mm=lead):
                found = list(kp.check_k6(flawed, _ctx(parts={"main_pcb": {**pcb, "tht_lead_mm": lead}})))
                self.assertEqual(_ids(found), expected)
                if found:
                    self.assertAlmostEqual(found[0].measured["intersection_volume_mm3"], 0.05 * 50 * 40, places=1)
        thin = self._assembly([("main_pcb", _slab(0, 50, 0, 40, 10, 10.4)), ("case", _slab(-5, 55, -5, 45, 4.0, 6.6))],
                              name="thin")
        found = list(kp.check_k6(thin, _ctx(parts={"main_pcb": {"is_pcb": True}})))
        self.assertEqual([(f.id, f.severity, f.measured["step_mm"]) for f in found], [("K6", "blocker", 0.2)])
        self.assertAlmostEqual(found[0].measured["intersection_volume_mm3"], 0.1 * 50 * 40, places=1)
        clip = ("clip", _slab(10, 20, 10, 20, 9.0, 9.5))
        found = list(kp.check_k6(self._assembly(_board_parts(6.0, clip), name="clip"), _ctx(parts={"main_pcb": pcb})))
        self.assertEqual([(f.id, f.severity, f.measured["colliding_part"]) for f in found], [("K6", "blocker", "clip")])
        self.assertAlmostEqual(found[0].measured["intersection_volume_mm3"], 0.5 * 10 * 10, places=1)

        real_slab = kp._tht_slab
        diagonal = kp._diagonal(flawed)

        def bounded_slab(m: Any, board: Any, normal: Any, lead: float) -> Any:
            self.assertLessEqual(lead, diagonal + 1e-9)
            return real_slab(m, board, normal, lead)

        long_pcb = {"main_pcb": {**pcb, "tht_lead_mm": 1e6}}
        with mock.patch.object(kp, "_tht_slab", side_effect=bounded_slab):
            longest = list(kp.check_k6(flawed, _ctx(parts=long_pcb)))
        reference = list(kp.check_k6(flawed, _ctx(parts={"main_pcb": {**pcb, "tht_lead_mm": 2 * diagonal}})))
        self.assertEqual([(f.id, f.severity, f.measured["colliding_part"]) for f in longest],
                         [("K6", "blocker", "case")])
        self.assertEqual(longest[0].measured["tht_lead_mm"], 1e6)
        self.assertAlmostEqual(longest[0].measured["intersection_volume_mm3"],
                               reference[0].measured["intersection_volume_mm3"], places=3)
        self.assertAlmostEqual(longest[0].measured["intersection_volume_mm3"], 2.6 * 50 * 40, places=1)

        cover = ("top_cover", _slab(-5, 55, -5, 45, 15.0, 17.0))
        upside = self._assembly(_board_parts(6.0, cover), name="upside")
        self.assertEqual(list(kp.check_k6(upside, _ctx(parts={"main_pcb": pcb}))), [])
        up = list(kp.check_k6(upside, _ctx(parts={"main_pcb": {**pcb, "board_bottom_normal": [0, 0, 1]}})))
        self.assertEqual([(f.id, f.severity, f.measured["colliding_part"]) for f in up], [("K6", "blocker", "top_cover")])
        self.assertTrue(_close(up[0].location_mm, (25.0, 20.0, 15.05)), up[0].location_mm)

    def test_tc14_k6_clearance_to_a_conductive_part_without_insulator(self) -> None:
        board = ("main_pcb", _slab(0, 50, 0, 40, 10, 11.6))

        def lid(gap: float) -> Any:
            return self._assembly([board, ("metal_lid", _slab(0, 50, 0, 40, 11.6 + gap, 12.6 + gap))], name="lid")

        metal = {"is_conductive": True}
        close = lid(1.0)
        findings = list(kp.check_k6(close, _ctx(parts={"main_pcb": {"is_pcb": True}, "metal_lid": metal})))
        self.assertEqual(_ids(findings), [("K6", "blocker")])
        self.assertEqual(findings[0].parts, ("main_pcb", "metal_lid"))
        measured = findings[0].measured
        self.assertEqual((measured["check"], measured["conductive_part"], measured["includes_tht_slab"]),
                         ("conductive_clearance", "metal_lid", True))
        self.assertAlmostEqual(measured["min_clearance_mm"], 1.0, places=4)
        self.assertAlmostEqual(findings[0].location_mm[2], 12.1, places=3)
        for name, parts in (
            ("has_insulator", {"main_pcb": {"is_pcb": True}, "metal_lid": {**metal, "has_insulator": True}}),
            ("pcb_exclude_parts", {"main_pcb": {"is_pcb": True, "pcb_exclude_parts": ["metal_lid"]}, "metal_lid": metal}),
            ("not conductive", {"main_pcb": {"is_pcb": True}, "metal_lid": {}}),
        ):
            with self.subTest(passes=name):
                self.assertEqual(list(kp.check_k6(close, _ctx(parts=parts))), [])
        for gap in (2.0, 1.5):
            with self.subTest(gap_mm=gap):
                self.assertEqual(list(kp.check_k6(lid(gap), _ctx(parts={"main_pcb": {"is_pcb": True},
                                                                         "metal_lid": metal}))), [])
        for gap, expected in ((1.5, []), (1.4, [("K6", "blocker")])):
            with self.subTest(bracket_gap_mm=gap):
                bracket = _slab(0, 53, 0, 40, 11.6 + gap, 12.6 + gap) + _slab(52, 53, 0, 40, 0, 11.6 + gap)
                found = list(kp.check_k6(self._assembly([board, ("metal_bracket", bracket)], name=f"bracket_{gap}"),
                                         _ctx(parts={"main_pcb": {"is_pcb": True}, "metal_bracket": metal})))
                self.assertEqual(_ids(found), expected)
                if found:
                    self.assertAlmostEqual(found[0].measured["min_clearance_mm"], gap, places=4)
        under =self._assembly([board, ("metal_plate", _slab(0, 50, 0, 40, 4.5, 5.5))], name="under")
        parts = {"main_pcb": {"is_pcb": True}, "metal_plate": metal}
        findings = list(kp.check_k6(under, _ctx(parts=parts)))
        self.assertEqual([(f.id, f.severity, f.measured["check"]) for f in findings],
                         [("K6", "blocker", "conductive_clearance")])
        self.assertAlmostEqual(findings[0].measured["min_clearance_mm"], 1.0, places=4)
        self.assertAlmostEqual(findings[0].location_mm[2], 6.0, places=3)
        self.assertEqual(list(kp.check_k6(under, _ctx(parts={**parts, "main_pcb": {"is_pcb": True,
                                                                                   "tht_lead_mm": 0.0}}))), [])


def _cavity_case(*ribs: Any) -> Any:
    case = _slab(-20, 20, -8, 8, 0, 8) - _slab(-16, 16, -5, 5, 2, 3.8)
    for rib in ribs:
        case = case + rib
    return case


def _box_panels(lid_holes: bool = True) -> List[Tuple[str, Any]]:
    lid = _slab(0, 60, 0, 40, 30, 33)
    if lid_holes:
        lid = lid - Pos(1.5, 20, 0) * _column(1.7, 30, 33) - Pos(58.5, 20, 0) * _column(1.7, 30, 33)
    return [
        ("base", _slab(0, 60, 0, 40, 0, 3)),
        ("front", _slab(0, 60, 0, 3, 3, 30)),
        ("back", _slab(0, 60, 37, 40, 3, 30)),
        ("left", _slab(0, 3, 3, 37, 3, 30)),
        ("right", _slab(57, 60, 3, 37, 3, 30)),
        ("lid", lid),
        ("screw_l", Pos(1.5, 20, 0) * (_column(1.5, 20, 33) + _column(2.75, 33, 35))),
        ("screw_r", Pos(58.5, 20, 0) * (_column(1.5, 20, 33) + _column(2.75, 33, 35))),
    ]


def _box_sequence(**lid: Any) -> List[Dict[str, Any]]:
    seq: List[Dict[str, Any]] = [{"step": 1, "part": "base", "insert_dir": [0, 0, 0]}]
    seq += [{"step": i + 2, "part": p, "insert_dir": [0, 0, -1]} for i, p in enumerate(("front", "back", "left", "right"))]
    seq.append({"step": 6, "part": "lid", "insert_dir": [0, 0, -1], **lid})
    return seq


def _bayonet_ring(passage_r: float, twist: float = 60.0) -> Any:
    ring = _column(14.0, 0.0, 10.0) - _column(10.0, 0.0, 10.0)
    ring = ring - _sector(12.0, twist, 15.0, 4.0, 10.0)
    ring = ring - _sector(12.0, 0.0, 15.0, 4.0, 6.0)
    return ring - _sector(passage_r, min(0.0, twist), 75.0, 4.0, 6.0)


def _bayonet_cap(lug_r: float) -> Any:
    lug = _sector(lug_r, 0.0, 15.0, 4.2, 5.8) - _column(9.5, 4.2, 5.8)
    return _column(9.8, 1.0, 13.0) + lug + _column(9.6, 4.2, 5.8)


@CAD.case
class PlayAssemblySweepCadTests(_StepFixture):
    LED = ("led_pcb", _slab(-10, 10, -5, 5, 2, 3.6)) if HAS_CAD else None
    BISECTION = 0.25 / 2 ** 7

    def test_play_assembly_sweep_constants_match_core(self) -> None:
        self.assertEqual(ps.THREAD_VOLUME_FACTOR, cc.THREAD_VOLUME_FACTOR)
        self.assertEqual(ps.V_STATIC_MIN_MM3, cc.V_STATIC_MIN_MM3)
        self.assertEqual(ps.V_SWEEP_MIN_MM3, cc.V_SWEEP_MIN_MM3)

    def _one(self, findings: Sequence[CheckFinding], check_id: str, severity: str) -> CheckFinding:
        self.assertEqual([(f.id, f.severity) for f in findings], [(check_id, severity)], [dict(f.measured) for f in findings])
        return findings[0]

    def test_tc16_k4_two_stage_play_search_thin_rib_free_dirs_and_initial_overlap(self) -> None:
        knob = ("knob_screw", Pos(5, 0, 0) * _column(1.0, 2.0, 3.6))
        assembly = self._assembly([("case", _cavity_case()), self.LED, knob])
        follower = _fastener(id="k1", fastener_part="knob_screw", target_part="led_pcb", nominal_d_mm=2.0,
                             engagement_mm=1.6)
        critical = {"led_pcb": {"alignment_critical": True}}
        finding = self._one(list(ps.check_k4(assembly, _ctx(parts=critical, fasteners=[follower]))), "K4", "blocker")
        m = finding.measured
        self.assertEqual(finding.parts, ("led_pcb",))
        self.assertEqual((m["play_mm"]["+x"], m["play_mm"]["-x"], m["delta_x_mm"], m["max_axis"]), (6.0, 6.0, 12.0, "x"))
        self.assertEqual((m["delta_max_mm"], m["delta_y_mm"], m["play_mm"]["-z"]), (12.0, 0.0, 0.0))
        self.assertTrue(0.2 - self.BISECTION <= m["play_mm"]["+z"] <= 0.2, m["play_mm"])
        self.assertEqual((m["alignment_critical"], m["initial_interference_dirs"], m["barrier_parts"]),
                         (True, [], ["case"]))
        self.assertTrue(all(math.isclose(a, b, abs_tol=1e-3) for a, b in zip(finding.location_mm, (0.0, 0.0, 2.8))))
        self.assertEqual(cr.assemble_checks_report("v01", [finding], ["K4"])["summary"]["pass"], 0)
        loose = self._one(list(ps.check_k4(assembly, _ctx(fasteners=[follower]))), "K4", "advisory")
        self.assertEqual(loose.measured["delta_x_mm"], 12.0)
        through = _fastener(id="f1", fastener_part="knob_screw", target_part="case", through_parts=["led_pcb"],
                            nominal_d_mm=2.0, engagement_mm=1.6)
        self.assertEqual(list(ps.check_k4(assembly, _ctx(parts=critical, fasteners=[through]))), [])

        ribs = (_slab(-2.9, -2.4, -5, 5, 2, 3.8), _slab(2.4, 2.9, -5, 5, 2, 3.8))
        ribbed = self._assembly([("case", _cavity_case(*ribs)), ("card_pcb", _slab(-0.4, 0.4, -5, 5, 2, 3.8))],
                                name="ribbed")
        rib = self._one(list(ps.check_k4(ribbed, _ctx())), "K4", "advisory").measured
        self.assertEqual((rib["play_mm"]["-x"], rib["play_mm"]["+x"], rib["delta_x_mm"]), (2.0, 2.0, 4.0))
        self.assertEqual((rib["delta_y_mm"], rib["delta_z_mm"]), (0.0, 0.0))
        with mock.patch.object(ps, "K4_SCAN_STEP_MM", 2.0):
            coarse = self._one(list(ps.check_k4(ribbed, _ctx())), "K4", "advisory").measured
        self.assertGreater(coarse["play_mm"]["-x"], 15.0)

        tray = _slab(-20, 20, -8, 8, 0, 8) - _slab(-10, 10, -5, 5, 2, 8)
        trayed = self._assembly([("tray", tray), ("battery", _slab(-9.6, 9.6, -4.7, 4.7, 2, 6))], name="tray")
        self.assertEqual(list(ps.check_k4(trayed, _ctx(parts={"battery": {"free_dirs": ["+z"]}}))), [])
        open_top = self._one(list(ps.check_k4(trayed, _ctx())), "K4", "advisory").measured
        self.assertEqual((open_top["saturated_dirs"], open_top["delta_z_mm"], open_top["max_axis"]), (["+z"], 20.0, "z"))
        self.assertIs(open_top["saturated_at_20mm"], True)
        self.assertIs(m["saturated_at_20mm"], False)
        for gap, expected in ((0.5, []), (0.55, [("K4", "advisory")])):
            with self.subTest(gap_each_side=gap):
                exact = self._assembly([("tray", tray), ("battery", _slab(-10 + gap, 10 - gap, -4.7, 4.7, 2, 6))],
                                       name=f"tray_{gap}")
                found = list(ps.check_k4(exact, _ctx(parts={"battery": {"free_dirs": ["+z"]}})))
                self.assertEqual([(f.id, f.severity) for f in found], expected, [dict(f.measured) for f in found])
                if not found:
                    battery, walls = exact.part_map["battery"], [exact.part_map["tray"]]
                    self.assertEqual(ps._k4_play(battery, walls, ("+z",)).play_mm["+x"], 0.5)
        self.assertTrue(0.8 - 2 * self.BISECTION <= open_top["delta_x_mm"] <= 0.8, open_top)
        self.assertTrue(0.6 - 2 * self.BISECTION <= open_top["delta_y_mm"] <= 0.6, open_top)

        pipe = ("light_pipe", _slab(-1, 1, -1, 1, 3.0, 3.8))
        overlapped = self._assembly([("case", _cavity_case()), self.LED, pipe], name="overlap")
        self.assertEqual(list(ps.check_k4(overlapped, _ctx(parts=critical))), [])
        led, barriers = overlapped.part_map["led_pcb"], [overlapped.part_map[k] for k in ("case", "light_pipe")]
        names = tuple(name for name, _ in ps.SEARCH_DIRECTIONS)
        stuck = ps._k4_play(led, barriers, ())
        self.assertEqual((stuck.initial_interference_dirs, dict(stuck.play_mm)), (names, {n: 0.0 for n in names}))
        self.assertEqual(ps._k4_play(led, barriers, ("+z",)).initial_interference_dirs,
                         tuple(n for n in names if n != "+z"))
        allowed = [{"parts": ["led_pcb", "light_pipe"], "reason": "light pipe pressed onto the LED"}]
        findings = sorted(ps.check_k4(overlapped, _ctx(parts=critical, overlap_ok=allowed)), key=lambda f: f.parts)
        self.assertEqual([(f.id, f.severity, f.parts) for f in findings],
                         [("K4", "blocker", ("led_pcb",)), ("K4", "advisory", ("light_pipe",))])
        self.assertEqual((findings[0].measured["delta_x_mm"], findings[0].measured["initial_interference_dirs"],
                          findings[0].measured["barrier_parts"]), (12.0, [], ["case"]))

    def test_tc17_k5_missing_sequence_and_service_cover(self) -> None:
        assembly = self._assembly(_box_panels())
        screws = [
            _fastener(id="s_l", fastener_part="screw_l", target_part="left", through_parts=["lid"], engagement_mm=10.0),
            _fastener(id="s_r", fastener_part="screw_r", target_part="right", through_parts=["lid"], engagement_mm=10.0),
        ]
        panels = ["back", "base", "front", "left", "lid", "right"]
        empty = list(ps.check_k5(assembly, _ctx(assembly_sequence=[], fasteners=screws, requires_service_cover=False)))
        self.assertEqual(_kinds(empty), [("K5", "blocker", "sequence_missing")])
        self.assertEqual((list(empty[0].parts), empty[0].measured["assembly_sequence_declared"]), (panels, True))
        self.assertEqual(cr.assemble_checks_report("v01", empty, ["K5"])["summary"]["pass"], 0)
        short = list(ps.check_k5(assembly, _ctx(assembly_sequence=_box_sequence()[:5], fasteners=screws,
                                               requires_service_cover=False)))
        self.assertEqual(_kinds(short), [("K5", "blocker", "sequence_order")])
        self.assertEqual(short[0].measured["parts_not_in_sequence"], ["lid"])

        two_parts = {"base": {}, "lid": {}}
        auto = _ctx(assembly_sequence=_box_sequence(fastener_ids=["s_l", "s_r"]), fasteners=screws, parts=two_parts)
        self.assertTrue(auto.requires_service_cover)
        self.assertEqual(_kinds(ps.check_k5(assembly, auto)), [("K5", "blocker", "service_cover_missing")])
        one_part = _ctx(assembly_sequence=_box_sequence(), fasteners=screws, parts={"lid": {}})
        self.assertFalse(one_part.requires_service_cover)
        self.assertEqual(list(ps.check_k5(assembly, one_part)), [])

        covered = _box_sequence(service_cover=True, fastener_ids=["s_l", "s_r"])
        for doc in ({"parts": two_parts}, {"requires_service_cover": True}):
            with self.subTest(doc=doc):
                self.assertEqual(list(ps.check_k5(assembly, _ctx(assembly_sequence=covered, fasteners=screws, **doc))), [])
        unlinked = [{**f, "through_parts": []} for f in screws]
        own_steps = _box_sequence(service_cover=True) + [
            {"step": 7, "part": "screw_l", "insert_dir": [0, 0, -1]},
            {"step": 8, "part": "screw_r", "insert_dir": [0, 0, -1]},
        ]
        stuck = list(ps.check_k5(assembly, _ctx(assembly_sequence=own_steps, fasteners=unlinked,
                                               requires_service_cover=True)))
        self.assertEqual(_kinds(stuck), [("K5", "blocker", "service_removal")] * 2)
        self.assertEqual(sorted(f.parts for f in stuck), [("lid", "screw_l"), ("lid", "screw_r")])
        self.assertEqual(list(ps.check_k5(assembly, _ctx(assembly_sequence=_box_sequence(), fasteners=screws,
                                                        requires_service_cover=False))), [])
        plated = self._assembly(_box_panels() + [("name_plate", _slab(6, 20, 14, 26, 33, 35))], name="plated")
        slide_in = _box_sequence(fastener_ids=["s_l", "s_r"]) + [{"step": 7, "part": "name_plate", "insert_dir": [1, 0, 0]}]
        late = list(ps.check_k5(plated, _ctx(assembly_sequence=slide_in, fasteners=screws, requires_service_cover=False)))
        self.assertEqual(_kinds(late), [("K5", "blocker", "insertion_path")])
        self.assertEqual(late[0].parts, ("name_plate", "screw_l"))

    def test_tc18_k5_insertion_path_bayonet_twist_and_long_insertion(self) -> None:
        posts = _slab(-20, -18, -20, 20, 2, 12) + _slab(18, 20, -20, 20, 2, 12)
        assembly = self._assembly([("base", _slab(-20, 20, -20, 20, 0, 2) + posts),
                                   ("bridge", _slab(-20, 20, -5, 5, 12, 14)), ("pcb", _slab(-10, 10, -10, 10, 2, 3.6))])

        def run(order: Sequence[str], pcb_dir: Sequence[int] = (0, 0, -1), **doc: Any) -> List[CheckFinding]:
            seq = [{"step": 1, "part": order[0], "insert_dir": [0, 0, 0]}]
            seq += [{"step": i + 2, "part": p, "insert_dir": list(pcb_dir) if p == "pcb" else [0, 0, -1]}
                    for i, p in enumerate(order[1:])]
            return list(ps.check_k5(assembly, _ctx(assembly_sequence=seq, requires_service_cover=False, **doc)))

        blocked = self._one(run(["base", "bridge", "pcb"]), "K5", "blocker")
        m = blocked.measured
        self.assertEqual((blocked.parts, m["check"], m["step"], m["colliding_part"], m["insert_dir"]),
                         (("bridge", "pcb"), "insertion_path", 3, "bridge", [0.0, 0.0, -1.0]))
        self.assertGreater(m["intersection_volume_mm3"], ps.V_SWEEP_MIN_MM3)
        self.assertTrue(8.4 <= m["travel_mm"] <= 12.4 + 1.0, m)
        self.assertTrue(12.0 <= blocked.location_mm[2] <= 14.0 and abs(blocked.location_mm[1]) < 1e-3, blocked.location_mm)
        self.assertEqual(cr.assemble_checks_report("v01", [blocked], ["K5"])["summary"]["pass"], 0)
        self.assertEqual(run(["base", "pcb", "bridge"]), [])
        allowed = {"parts": ["bridge", "pcb"], "reason": "flex board bends under the bridge"}
        self.assertEqual(run(["base", "bridge", "pcb"], overlap_ok=[allowed]), [])
        self.assertEqual(run(["base", "bridge", "pcb"], overlap_ok=[{**allowed, "max_volume_mm3": 1000.0}]), [])
        capped = self._one(run(["base", "bridge", "pcb"], overlap_ok=[{**allowed, "max_volume_mm3": 1.0}]), "K5", "blocker")
        self.assertEqual(capped.measured["overlap_ok_max_volume_mm3"], 1.0)
        listed = [{"step": 1, "part": "base", "insert_dir": [0, 0, 0]}, {"step": 3, "part": "pcb", "insert_dir": [0, 0, -1]},
                  {"step": 2, "part": "bridge", "insert_dir": [0, 0, -1]}]
        by_step = list(ps.check_k5(assembly, _ctx(assembly_sequence=listed, requires_service_cover=False)))
        self.assertEqual(_kinds(by_step), [("K5", "blocker", "insertion_path"), ("K5", "blocker", "sequence_order")])
        self.assertEqual([(f.parts, f.measured["step"]) for f in by_step if "step" in f.measured], [(("bridge", "pcb"), 3)])
        upward = self._one(run(["base", "pcb", "bridge"], (0, 0, 1)), "K5", "blocker")
        self.assertEqual((upward.parts, upward.measured["colliding_part"]), (("base", "pcb"), "base"))

        place = Pos(30, 20, 0)
        twist = {"step": 2, "part": "cap", "insert_dir": [0, 0, -1], "twist_deg": 60, "twist_axis": [0, 0, 1],
                 "twist_origin_mm": [30, 20, 0]}
        for lug, origin, expected, turn in ((11.65, [30, 20, 0], "turning", 60), (11.3, [30, 20, 0], None, 60),
                                            (11.3, [0, 0, 0], "wrong_origin", 60), (11.65, [30, 20, 0], "turning", -60),
                                            (11.3, [30, 20, 0], None, -60)):
            with self.subTest(lug_r=lug, origin=origin, twist_deg=turn):
                bayonet = self._assembly([("ring", place * _bayonet_ring(11.5, turn)), ("cap", place * _bayonet_cap(lug))],
                                         name=f"bayonet_{lug}_{origin[0]}_{turn}")
                seq = [{"step": 1, "part": "ring", "insert_dir": [0, 0, 0]},
                       {**twist, "twist_origin_mm": origin, "twist_deg": turn}]
                findings = list(ps.check_k5(bayonet, _ctx(assembly_sequence=seq, requires_service_cover=False)))
                if expected is None:
                    self.assertEqual(findings, [])
                    continue
                hit = self._one(findings, "K5", "blocker").measured
                self.assertEqual((hit["colliding_part"], hit["check"]), ("ring", "insertion_path"))
                self.assertGreater(hit["intersection_volume_mm3"], ps.V_SWEEP_MIN_MM3)
                if expected == "turning":
                    self.assertEqual(hit["travel_mm"], 0.0)
                    self.assertTrue(0.0 < hit["twist_angle_deg"] / turn < 1.0, hit)
                    cover = [seq[0], {**seq[1], "service_cover": True}]
                    once = list(ps.check_k5(bayonet, _ctx(assembly_sequence=cover, requires_service_cover=True)))
                    self.assertEqual(_kinds(once), [("K5", "blocker", "insertion_path")])
        cap = self._assembly([("cap", place * _bayonet_cap(11.3))], name="cap_only").part_map["cap"]
        default_pivot = am.AssemblyStep(step=2, part="cap", insert_dir=(0.0, 0.0, -1.0), twist_deg=60.0,
                                        twist_axis=None, twist_origin_mm=None, fastener_ids=(), service_cover=False)
        center = ps._center(kp._part_box(cap))
        for pose in ps._k5_poses(cap, default_pivot, 30.0):
            if pose.travel_mm == 0.0:
                moved = [sum(pose.matrix[r][c] * (center[c] if c < 3 else 1.0) for c in range(4)) for r in range(3)]
                self.assertTrue(all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(moved, center)), (pose, moved))

        tube = self._assembly([("tube", _column(5.0, 0.0, 80.0) - _column(3.2, 2.0, 80.0)),
                               ("rod", _column(3.0, 2.0, 80.0))], name="tube")
        seq = [{"step": 1, "part": "tube", "insert_dir": [0, 0, 0]}, {"step": 2, "part": "rod", "insert_dir": [0, 0, -1]}]
        self.assertEqual(list(ps.check_k5(tube, _ctx(assembly_sequence=seq, requires_service_cover=False))), [])
        lo, hi = ps._union_box([kp._part_box(p) for p in tube.parts])
        span = math.dist(lo, hi) + ps.K5_SPAN_MARGIN_MM
        self.assertGreater(span, 64.0)
        step = am.AssemblyStep(step=2, part="rod", insert_dir=(0.0, 0.0, -1.0), twist_deg=0.0, twist_axis=None,
                               twist_origin_mm=None, fastener_ids=(), service_cover=False)
        travel = [p.travel_mm for p in ps._k5_poses(tube.part_map["rod"], step, span)]
        self.assertEqual(travel[-1], ps.K5_FINAL_RETREAT_MM)
        self.assertAlmostEqual(travel[0], span, places=9)
        self.assertGreaterEqual(len(travel) - 1, math.ceil(span))
        self.assertLessEqual(max(a - b for a, b in zip(travel, travel[1:])), ps.K5_PATH_STEP_MAX_MM + 1e-9)
        lip = _slab(-20, 20, -20, 20, -5, 0.5) - _slab(-10, 10, -10, 10, 0, 0.3) - _slab(-8, 10, -10, 10, 0.3, 0.5)
        snapped = self._assembly([("base", lip), ("tile", _slab(-10, 10, -10, 10, 0, 0.3))], name="lip")
        seq = [{"step": 1, "part": "base", "insert_dir": [0, 0, 0]}, {"step": 2, "part": "tile", "insert_dir": [0, 0, -1]}]
        last = self._one(list(ps.check_k5(snapped, _ctx(assembly_sequence=seq, requires_service_cover=False))),
                         "K5", "blocker").measured
        self.assertEqual((last["colliding_part"], last["travel_mm"]), ("base", ps.K5_FINAL_RETREAT_MM))
        self.assertGreater(last["intersection_volume_mm3"], ps.V_SWEEP_MIN_MM3)

    def _rotor_joint(self, **overrides: Any) -> Dict[str, Any]:
        joint: Dict[str, Any] = {"id": "drum", "parent": "holder", "child": "rotor", "kind": "revolute",
                                 "origin_mm": [0, 0, 0], "axis": [0, 0, 1], "range_deg": [0, 360],
                                 "moving_parts": ["rotor", "tie_bolt"]}
        joint.update(overrides)
        return joint

    @staticmethod
    def _slide_scene(stop_x: float) -> List[Tuple[str, Any]]:
        return [("rail", _slab(-5, 45, -10, 10, -5, 0)), ("carriage", _slab(0, 10, -5, 5, 0, 5)),
                ("stop", _slab(stop_x, stop_x + 3, -10, 10, 0, 10))]

    def test_tc19_k10_sweep_tie_bolt_contact_pairs_driven_rigid_and_undefined_range(self) -> None:
        holder = _slab(-20, 20, -20, 20, -5, -0.5) + _slab(-2, 2, 11, 15, -0.5, 8)
        head = Pos(13, 0, 0) * _column(2.75, 3.0, 5.0)
        assembly = self._assembly([("holder", holder), ("rotor", _column(10.0, 0.0, 3.0)), ("tie_bolt", head)])
        for name, joint, contact in (
            ("moving part", self._rotor_joint(), False),
            ("excluded_contact_pairs", self._rotor_joint(excluded_contact_pairs=[["tie_bolt", "holder"]]), True),
        ):
            with self.subTest(case=name):
                hit = self._one(list(ps.check_k10_sweep(assembly, _ctx(joints=[joint]))), "K10-sweep", "blocker")
                m = hit.measured
                self.assertEqual((hit.parts, m["moving_part"], m["contact_pair"]), (("holder", "tie_bolt"), "tie_bolt",
                                                                                     contact))
                self.assertGreater(m["max_intersection_volume_mm3"], ps.V_SWEEP_MIN_MM3)
                self.assertTrue(70.0 < m["critical_angle_deg"] < 110.0, m)
                self.assertTrue(math.isclose(m["angle_step_deg"], math.degrees(1.0 / 15.75), abs_tol=1e-3), m)
                self.assertEqual(m["sample_count"], math.ceil(360.0 / math.degrees(1.0 / 15.75)) + 1)
                self.assertIsNone(m["critical_position_mm"])
                self.assertEqual(cr.assemble_checks_report("v01", [hit], ["K10-sweep"])["summary"]["pass"], 0)
        allowed = {"parts": ["tie_bolt", "holder"], "reason": "rubbing seal"}
        self.assertEqual(list(ps.check_k10_sweep(assembly, _ctx(joints=[self._rotor_joint()], overlap_ok=[allowed]))), [])
        capped = self._one(list(ps.check_k10_sweep(assembly, _ctx(joints=[self._rotor_joint()],
                                                                  overlap_ok=[{**allowed, "max_volume_mm3": 1.0}]))),
                           "K10-sweep", "blocker")
        self.assertEqual(capped.measured["overlap_ok_max_volume_mm3"], 1.0)
        merged = self._assembly([("holder", holder), ("rotor", _column(10.0, 0.0, 3.0) + _slab(9, 13, -1, 1, 0, 3) + head)],
                                name="merged")
        self.assertEqual(sorted(merged.part_map), ["holder", "rotor"])
        direct = self._one(list(ps.check_k10_sweep(merged, _ctx(joints=[self._rotor_joint(moving_parts=["rotor"])]))),
                           "K10-sweep", "blocker")
        self.assertEqual((direct.parts, direct.measured["contact_pair"]), (("holder", "rotor"), True))

        bearing = _column(11.0, 0.0, 7.0) - _column(4.0, 0.0, 7.0)
        shaft = _column(3.9, -5.0, 15.0) + _column(6.0, 7.0, 9.0)
        frame = _slab(-30, 30, -30, 30, -40, -38)
        seated = self._assembly([("bearing", bearing), ("shaft", shaft), ("frame", frame)], name="seated")
        spin = {"id": "spin", "parent": "bearing", "child": "shaft", "kind": "revolute", "origin_mm": [0, 0, 0],
                "axis": [0, 0, 1], "range_deg": [0, 360]}
        self.assertEqual(list(ps.check_k10_sweep(seated, _ctx(joints=[spin]))), [])
        framed = {**spin, "parent": "frame"}
        near = self._one(list(ps.check_k10_sweep(seated, _ctx(joints=[framed]))), "K10-sweep", "advisory").measured
        self.assertEqual((near["stationary_part"], near["limit_source"]), ("bearing", "fab_overrides.sweep_clearance_min_mm"))
        self.assertLess(near["min_clearance_mm"], 0.2)
        self.assertEqual(list(ps.check_k10_sweep(seated, _ctx(joints=[{**framed, "excluded_contact_pairs": [
            ["shaft", "bearing"]]}]))), [])

        drive = self._assembly(_drive_pair("double_d", "double_d") + [("frame", frame)], name="drive")
        rotate = {"id": "spin", "parent": "frame", "child": "hub", "kind": "revolute", "origin_mm": [0, 0, 0],
                  "axis": [0, 0, 1], "range_deg": [0, 180]}
        free = self._one(list(ps.check_k10_sweep(drive, _ctx(joints=[rotate]))), "K10-sweep", "blocker")
        self.assertEqual(free.parts, ("hub", "motor"))
        self.assertEqual(list(ps.check_k10_sweep(drive, _ctx(joints=[rotate, _drive_joint()]))), [])

        rail = self._assembly(self._slide_scene(32.0), name="rail")
        for kind, ranges, critical in (("linear", {"range_mm": [0, 25]}, (None, 25.0)),
                                       ("cylindrical", {"range_mm": [0, 25]}, (None, 25.0)),
                                       ("cylindrical", {"range_deg": [0, 90]}, ("angle", None))):
            with self.subTest(kind=kind, ranges=sorted(ranges)):
                slide = {"id": "slide", "parent": "rail", "child": "carriage", "kind": kind, "origin_mm": [0, 0, 0],
                         "axis": [1, 0, 0], **ranges}
                hit = self._one(list(ps.check_k10_sweep(rail, _ctx(joints=[slide]))), "K10-sweep", "blocker").measured
                self.assertEqual(hit["critical_position_mm"], critical[1])
                if critical[0] is None:
                    self.assertEqual((hit["stationary_part"], hit["critical_angle_deg"], hit["angle_step_deg"]),
                                     ("stop", None, None))
                    self.assertEqual(hit["sample_count"], 26)
                    self.assertTrue(math.isclose(hit["max_intersection_volume_mm3"], 3 * 10 * 5, rel_tol=1e-6), hit)
                else:
                    self.assertEqual(hit["stationary_part"], "rail")
                    self.assertIsNotNone(hit["critical_angle_deg"])
        undefined = list(ps.check_k10_sweep(assembly, _ctx(joints=[self._rotor_joint(range_deg=None)])))
        self.assertEqual(_unverified_rows(undefined), [("K10-sweep", "joint_motion_undefined", {
            "reason": "joint_motion_undefined", "joint_ids": ["drum"], "missing_fields": {"drum": ["range_deg"]}})])
        self.assertEqual(cr.assemble_checks_report("v01", undefined, ["K10-sweep"])["summary"]["pass"], 0)

    def test_tc20_k10_sweep_minimum_clearance_through_the_stroke(self) -> None:
        hinge = {"id": "flap", "parent": "hub", "child": "flap", "kind": "revolute", "origin_mm": [0, 0, 0],
                 "axis": [1, 0, 0], "range_deg": [0, 180]}
        tip = math.hypot(20.0, 0.5)
        for top, expected in ((22.0, "advisory"), (23.2, None)):
            with self.subTest(top=top):
                assembly = self._assembly([("frame", _slab(-10, 10, -25, 25, top, top + 2)),
                                           ("flap", _slab(-5, 5, 2, 20, -0.5, 0.5)),
                                           ("hub", Rot(0, 90, 0) * _column(1.5, -6.0, 6.0))], name=f"flap_{top}")
                findings = list(ps.check_k10_sweep(assembly, _ctx(joints=[hinge])))
                if expected is None:
                    self.assertEqual(findings, [])
                    tight = {"id": "kc_flap", "parts": ["flap", "frame"], "min_mm": 3.5}
                    kc = self._one(list(ps.check_k10_sweep(assembly, _ctx(joints=[hinge], kcs=[tight]))),
                                   "K10-sweep", "advisory").measured
                    self.assertEqual((kc["limit_mm"], kc["limit_source"]), (3.5, "kcs.kc_flap"))
                    continue
                near = self._one(findings, "K10-sweep", "advisory")
                m = near.measured
                self.assertEqual((near.parts, m["limit_mm"], m["limit_source"]),
                                 (("flap", "frame"), 2.5, "fab_overrides.sweep_clearance_min_mm"))
                self.assertTrue(math.isclose(m["min_clearance_mm"], top - tip, abs_tol=0.02), m)
                self.assertTrue(85.0 <= m["critical_angle_deg"] <= 92.0, m)
                self.assertTrue(math.isclose(near.location_mm[2], top - m["min_clearance_mm"] / 2, abs_tol=0.1),
                                near.location_mm)
                self.assertEqual(cr.assemble_checks_report("v01", [near], ["K10-sweep"])["summary"]["pass"], 0)
        slide = {"id": "slide", "parent": "rail", "child": "carriage", "kind": "linear", "origin_mm": [0, 0, 0],
                 "axis": [1, 0, 0], "range_mm": [0, 25]}
        for stop_x, expected in ((36.5, 1.5), (37.6, None)):
            with self.subTest(stop_x=stop_x):
                rail = self._assembly(self._slide_scene(stop_x), name=f"rail_{stop_x}")
                findings = list(ps.check_k10_sweep(rail, _ctx(joints=[slide])))
                if expected is None:
                    self.assertEqual(findings, [])
                    continue
                m = self._one(findings, "K10-sweep", "advisory").measured
                self.assertEqual((m["stationary_part"], m["critical_position_mm"], m["critical_angle_deg"]),
                                 ("stop", 25.0, None))
                self.assertTrue(math.isclose(m["min_clearance_mm"], expected, abs_tol=1e-6), m)



def _bezel(window_top: float = 118.0) -> Any:
    return _slab(-30, 30, 0, 3, 100, 130) - _slab(-20, 20, -1, 4, 105, window_top)


def _svg_paths(svg: str) -> Dict[str, str]:
    return dict(re.findall(r'<path data-part="([^"]+)" d="([^"]+)"', svg))


def _svg_points(d: str) -> List[Tuple[float, float]]:
    nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", d)]
    return list(zip(nums[0::2], nums[1::2]))


def _png_size(data: bytes) -> Tuple[int, int]:
    return struct.unpack(">II", data[16:24])


@CAD.case
class SectionRenderCadTests(_StepFixture):
    def _holed(self) -> Any:
        plate = ("plate", _slab(-20, 20, -5, 5, 0, 30) - _slab(-5, 5, -6, 6, 10, 20))
        rod = ("rod", _slab(-2, 2, -8, 8, 18, 40))
        base = ("base", _slab(-40, 40, -20, 20, -5, 0))
        return self._assembly([plate, rod, base], name="holed")

    def _finding(self, **measured: Any) -> CheckFinding:
        return CheckFinding(id="K1", severity="blocker", parts=("plate", "rod"), measured=measured, rule={},
                            suggested_action="x", location_mm=(0.0, 0.0, 25.0))

    def test_tc21_section_svg_is_flipped_holed_and_zoomed(self) -> None:
        from trimesh.path import Path2D

        self.assertIsNone(importlib.util.find_spec("rtree"))
        assembly = self._holed()
        with mock.patch.object(Path2D, "polygons_full", new_callable=mock.PropertyMock,
                               side_effect=AssertionError("polygons_full needs rtree")):
            svg = sr.render_section_svg(self._finding(section_plane="Y", intersection_volume_mm3=400.0), assembly)
            auto = sr.render_section_svg(self._finding(), assembly)
        self.assertIn('width="640" height="640"', svg)
        self.assertIn('data-plane="XZ"', svg)
        self.assertIn('data-plane="YZ"', auto)
        self.assertIn('viewBox="-15 -40 30 30"', svg)
        self.assertIn("intersection_volume_mm3=400", svg)
        paths = _svg_paths(svg)
        self.assertEqual(sorted(paths), ["base", "plate", "rod"])
        self.assertEqual(paths["plate"].count("M "), 2)
        self.assertEqual(svg.count('fill-rule="evenodd"'), 3)
        for key, color in (("plate", "#dc2626"), ("rod", "#2563eb"), ("base", "#94a3b8")):
            with self.subTest(part=key):
                self.assertRegex(svg, f'data-part="{key}"[^>]*fill="{color}"')
        plate = _svg_points(paths["plate"])
        self.assertAlmostEqual(min(v for _, v in plate), -30.0, places=4)
        self.assertAlmostEqual(max(v for _, v in plate), 0.0, places=4)
        self.assertGreater(min(v for _, v in _svg_points(paths["base"])), -1e-6)
        self.assertLess(max(v for _, v in _svg_points(paths["rod"])), -17.9)
        apart = self._assembly([("a", _slab(0, 2, 0, 2, 0, 2)), ("b", _slab(30, 32, 0, 2, 0, 2))], name="apart")
        gap = CheckFinding(id="K1", severity="advisory", parts=("a", "b"), measured={"section_plane": "Z"}, rule={},
                           suggested_action="x", location_mm=(16.0, 1.0, 1.0))
        self.assertIn('viewBox="-19 -36 70 70"', sr.render_section_svg(gap, apart))

    def test_tc22_png_offline_and_svg_fallback_with_numbered_names(self) -> None:
        assembly = self._holed()
        second = dataclasses.replace(self._finding(), location_mm=(0.0, 0.0, 22.0))
        odd = dataclasses.replace(self._finding(), id="K0-kc/x:y", severity="advisory")
        skip = dataclasses.replace(self._finding(), severity="unverified")
        findings = (self._finding(), skip, second, odd)
        expected = ["views/section_K1_001", None, "views/section_K1_002", "views/section_K0-kc_x_y_001"]
        browsers = sr._browsers_dir()
        for label, patch in (
            ("no_chromium_flag", None),
            ("chromium_missing", mock.patch.object(sr, "_browsers_dir", return_value=self.base / "empty")),
        ):
            with self.subTest(label=label):
                out_dir = self.base / label
                if patch is None:
                    out = sr.attach_auto_sections(findings, assembly, out_dir, use_chromium=False)
                else:
                    with patch:
                        out = sr.attach_auto_sections(findings, assembly, out_dir)
                self.assertEqual([f.auto_section for f in out], [None if e is None else e + ".svg" for e in expected])
                self.assertEqual([dataclasses.replace(f, auto_section=None) for f in out], list(findings))
                self.assertEqual(sorted(p.name for p in (out_dir / "views").iterdir()),
                                 ["section_K0-kc_x_y_001.svg", "section_K1_001.svg", "section_K1_002.svg"])
                self.assertTrue((out_dir / out[0].auto_section).read_text(encoding="utf-8").startswith("<svg"))
        stale = self.base / "stale"
        sr.attach_auto_sections(findings, assembly, stale, use_chromium=False)
        (stale / "views" / "keep.txt").write_text("x", encoding="utf-8")
        (stale / "views" / "section_K9-rot_001.png").write_bytes(b"old")
        sr.attach_auto_sections(findings[:1], assembly, stale, use_chromium=False)
        self.assertEqual(sorted(p.name for p in (stale / "views").iterdir()), ["keep.txt", "section_K1_001.svg"])
        def _half_written(jobs: Sequence[Tuple[str, Path]], _browsers: Path) -> List[str]:
            jobs[0][1].write_bytes(b"partial")
            raise RuntimeError("no display")

        with mock.patch.object(sr, "_chromium_ready", return_value=True), \
                mock.patch.object(sr, "_rasterize", side_effect=_half_written):
            with self.assertWarnsRegex(RuntimeWarning, "no display"):
                failed = sr.attach_auto_sections(findings, assembly, self.base / "failed")
        self.assertEqual([f.auto_section for f in failed], [None if e is None else e + ".svg" for e in expected])
        self.assertEqual(sorted(p.name for p in (self.base / "failed" / "views").iterdir()),
                         ["section_K0-kc_x_y_001.svg", "section_K1_001.svg", "section_K1_002.svg"])
        if not sr._chromium_ready(browsers):
            self.skipTest("Playwright Chromium is not installed under <mnx_home>/browsers")
        out = sr.attach_auto_sections(findings, assembly, self.base / "png")
        self.assertEqual([f.auto_section for f in out], [None if e is None else e + ".png" for e in expected])
        data = (self.base / "png" / out[0].auto_section).read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(_png_size(data), (640, 640))
        outside = '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="640"><image href="http://example.invalid/a.png" width="9" height="9" /></svg>'
        blocked = sr._rasterize([(outside, self.base / "outside.png")], browsers)
        self.assertEqual(blocked, ["http://example.invalid/a.png"])
        self.assertEqual(_png_size((self.base / "outside.png").read_bytes()), (640, 640))

    def test_tc23_k0_kc_window_overhang_of_defect_8_and_its_section(self) -> None:
        stopper = lambda bottom: ("stopper", _slab(-25, 25, 5, 8, bottom, 122))
        flawed = self._assembly([("bezel", _bezel()), stopper(117.1)], name="flawed")
        findings = list(pro.check_k0(flawed, _ctx(kcs=[_kc_window()])))
        self.assertEqual(_kinds(findings), [("K0-kc", "advisory", "window_aperture")])
        m = findings[0].measured
        self.assertTrue(math.isclose(m["protrusion_mm"], 0.9, abs_tol=1e-3), m)
        self.assertEqual((m["limit_mm"], m["section_plane"], m["kc_id"]), (0.05, "X", "window"))
        self.assertTrue(all(math.isclose(a, b, abs_tol=1e-3) for a, b in zip(findings[0].location_mm, (0, 1.5, 117.55))))
        for max_mm, expected in ((0.5, [("K0-kc", "blocker", "window_aperture")]), (0.9 + 1e-4, [])):
            with self.subTest(max_mm=max_mm):
                self.assertEqual(_kinds(pro.check_k0(flawed, _ctx(kcs=[_kc_window(max_mm=max_mm)]))), expected)
        placed = list(pro.check_k0(flawed, _ctx(kcs=[_kc_window(section_plane="Z", section_coord_mm=117.5)])))
        self.assertEqual(placed[0].measured["section_plane"], "Z")
        self.assertAlmostEqual(placed[0].location_mm[2], 117.5)
        out = sr.attach_auto_sections(findings, flawed, self.base / "audit", use_chromium=False)
        svg = (self.base / "audit" / out[0].auto_section).read_text(encoding="utf-8")
        self.assertEqual(out[0].auto_section, "views/section_K0-kc_001.svg")
        self.assertIn('data-plane="YZ"', svg)
        self.assertEqual(sorted(_svg_paths(svg)), ["bezel", "stopper"])
        self.assertAlmostEqual(min(v for _, v in _svg_points(_svg_paths(svg)["stopper"])), -122.0, places=3)
        self.assertAlmostEqual(max(v for _, v in _svg_points(_svg_paths(svg)["stopper"])), -117.1, places=3)
        for bottom in (118.0, 118.2):
            with self.subTest(fixed_bottom=bottom):
                fixed = self._assembly([("bezel", _bezel()), stopper(bottom)], name=f"fixed{bottom}")
                self.assertEqual(list(pro.check_k0(fixed, _ctx(kcs=[_kc_window()]))), [])
        legs = _slab(-25, 25, 5, 8, 119, 121) + _slab(-20.5, -19.9, 5, 8, 110, 121) + _slab(19.9, 20.5, 5, 8, 110, 121)
        teeth = self._assembly([("bezel", _bezel()), ("stopper", legs)], name="teeth")
        across = _kc_window(measure_axis="x")
        self.assertEqual(list(pro.check_k0(teeth, _ctx(kcs=[{**across, "max_mm": 0.15}]))), [])
        tooth = list(pro.check_k0(teeth, _ctx(kcs=[{**across, "max_mm": 0.05}])))
        self.assertEqual(_kinds(tooth), [("K0-kc", "blocker", "window_aperture")])
        self.assertTrue(math.isclose(tooth[0].measured["protrusion_mm"], 0.1, abs_tol=1e-3), tooth[0].measured)
        x, _, z = tooth[0].location_mm
        self.assertTrue(19.9 - 1e-6 <= abs(x) <= 20.0 + 1e-6 and 110.0 <= z <= 118.0, tooth[0].location_mm)
        self.assertEqual(tooth[0].measured["section_plane"], "Z")
        solid = self._assembly([("bezel", _slab(-30, 30, 0, 3, 100, 130)), stopper(117.1)], name="solid")
        self.assertEqual([f.measured.get("reason") for f in pro.check_k0(solid, _ctx(kcs=[_kc_window()]))],
                         ["no_window_aperture"])
        pair = self._assembly([("drum", _slab(0, 10, 0, 10, 0, 10)), ("frame", _slab(0, 10, 0, 10, 12, 20))], name="kc")
        for kc, expected in (
            ({"min_mm": 1.5}, []),
            ({"min_mm": 2.5}, [("K0-kc", "blocker", "clearance_range")]),
            ({"max_mm": 1.5}, [("K0-kc", "blocker", "clearance_range")]),
            ({"target_mm": [1.5, 3.0]}, []),
            ({"target_mm": [2.5, 3.0]}, [("K0-kc", "advisory", "clearance_range")]),
            ({"target_mm": [2.5, 3.0], "measure_axis": "z"}, [("K0-kc", "advisory", "clearance_range")]),
            ({"min_mm": 1.0, "measure_axis": "-z"}, []),
            ({"target_mm": [1.5, 3.0], "max_mm": 1.5}, [("K0-kc", "blocker", "clearance_range")]),
        ):
            with self.subTest(kc=kc):
                found = list(pro.check_k0(pair, _ctx(kcs=[{"id": "gap", "parts": ["drum", "frame"], **kc}])))
                self.assertEqual(_kinds(found), expected)
                for f in found:
                    self.assertTrue(math.isclose(f.measured["clearance_mm"], 2.0, abs_tol=1e-6), f.measured)
                    self.assertTrue(math.isclose(f.location_mm[2], 11.0, abs_tol=1e-6), f.location_mm)

    def test_tc23_pro_registry_layers_and_synced_documents(self) -> None:
        import test_manifests as gate

        specs = mnx_pro.register_pro_checkers()
        self.assertEqual([s.check_id for s in specs], list(cr.PRO_CHECK_IDS))
        self.assertEqual(len(specs), 9)
        py_files = sorted(MNX_CORE_DIR.glob("*.py")) + sorted(MNX_PRO_DIR.glob("*.py"))
        self.assertIn(MNX_CORE_DIR / "section_render.py", py_files)
        self.assertEqual(gate.check_python_comments(py_files), [])
        skills = PLUGIN_PYTHON_DIR.parent / "skills"
        docs = [skills / "monozukuri-next-audit" / "SKILL.md",
                skills / "monozukuri-next-audit" / "references" / "checks-k0-k12.md",
                skills / "monozukuri-next-design" / "references" / "mech-v-model.md"]
        self.assertEqual(gate.check_markdown_links(docs, boundary_root=REPO_ROOT), [])
        self.assertEqual(gate.check_ai_words(docs), [])
        text = {p.name: p.read_text(encoding="utf-8") for p in docs}
        self.assertIn("views/section_<finding_id>_<NNN>.png", text["SKILL.md"])
        self.assertIn("`3` = finished with at least one blocker", text["SKILL.md"])
        for needle in ("along `+insert_dir`", '"wire_slack_bay"', "L_{\\text{insert}} - 0.5", "SF < 1.5",
                       "`K0-kc`", "finding_key", "resolution_mode", '"twist_origin_mm"', '"none"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text["checks-k0-k12.md"])
        self.assertNotIn("along `-insert_dir` in", text["checks-k0-k12.md"])
        self.assertIn('"insert_dir", "twist_deg", "twist_axis", "twist_origin_mm", "fastener_ids", "service_cover"',
                      text["mech-v-model.md"])
        self.assertNotIn("insert_vec", text["mech-v-model.md"])


CAD_TEST_CLASSES = (KinematicCadTests, KeepoutPcbCadTests, PlayAssemblySweepCadTests, SectionRenderCadTests)


class DelegationTests(unittest.TestCase):
    def test_cad_tests_delegate_to_the_venv(self) -> None:
        CAD.assert_delegates(self, CAD_TEST_CLASSES, min_tc_tests=18)


if __name__ == "__main__":
    main(CAD_TEST_CLASSES)
