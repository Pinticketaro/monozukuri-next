#!/usr/bin/env python3
from __future__ import annotations

import ast
import math
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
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
from mnx_core.library_store import MATERIAL_CATEGORIES
from mnx_core.params_dag import CheckFinding
from mnx_pro import checks_function_fastener_rot as pro

from cad_delegation import CadDelegation, main

CAD = CadDelegation(__file__)
HAS_CAD = CAD.has_cad

if HAS_CAD:
    from build123d import Align, Box, Compound, Cylinder, Pos, Rot, export_step

    from mnx_core import checks_core as cc
    from mnx_core import geometry_io as gio


def _ctx(**doc: Any) -> am.AuditContext:
    return am.build_audit_context_from_manifest({"schema_version": 1, **doc})


def _stub_assembly(*keys: str, invalid: Sequence[str] = ()) -> Any:
    parts = tuple(
        types.SimpleNamespace(
            part_key=k,
            manifold_valid=k not in invalid,
            manifold_status="NotManifold" if k in invalid else "NoError",
            aabb_min_mm=(0.0, 0.0, 0.0),
            aabb_max_mm=(1.0, 1.0, 1.0),
        )
        for k in keys
    )
    return types.SimpleNamespace(parts=parts, part_map={p.part_key: p for p in parts})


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
        self.assertEqual([s.check_id for s in first], ["K0", "K3", "K9-rot"])
        self.assertEqual([s.runner for s in first], [pro.check_k0, pro.check_k3, pro.check_k9_rot])
        self.assertTrue(all(s.tier == "pro" and not s.requires_manifest for s in first))
        self.assertTrue(set(s.check_id for s in first) <= set(cr.PRO_CHECK_IDS))
        listed = [s.check_id for s in cr.list_checkers("pro")]
        self.assertTrue({"K0", "K3", "K9-rot"} <= set(listed))
        self.assertFalse({"K0", "K3", "K9-rot"} & {s.check_id for s in cr.list_checkers("free")})
        for check_id, tier, runner, needs in (
            ("K0", "pro", lambda a, c: [], False),
            ("K3", "free", pro.check_k3, False),
            ("K9-rot", "pro", pro.check_k9_rot, True),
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
                self.assertTrue(
                    set(_top_level_import_roots(path)) <= {"__future__", "math", "typing", "mnx_core", "."},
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
                self.assertEqual(dict(findings[0].measured), {"reason": "kc_check_not_available",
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


def _drive_joint(**overrides: Any) -> Dict[str, Any]:
    joint: Dict[str, Any] = {"id": "drive", "parent": "motor", "child": "hub", "kind": "driven_rigid",
                             "origin_mm": [0, 0, 0], "axis": [0, 0, 1], "drive_lock": "double_d"}
    joint.update(overrides)
    return joint


@CAD.case
class KinematicCadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assembly(self, named: Sequence[Tuple[str, Any]], name: str = "asm") -> Any:
        return gio.load_assembly(_write_step(self.base / f"{name}.step", named))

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


CAD_TEST_CLASSES = (KinematicCadTests,)


class DelegationTests(unittest.TestCase):
    def test_cad_tests_delegate_to_the_venv(self) -> None:
        CAD.assert_delegates(self, CAD_TEST_CLASSES, min_tc_tests=4)


if __name__ == "__main__":
    main(CAD_TEST_CLASSES)
