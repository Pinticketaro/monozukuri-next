#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from typing import Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "monozukuri-next"
PLUGIN_PYTHON_DIR = PLUGIN_ROOT / "python"
BEAM_CARD = PLUGIN_ROOT / "assets" / "theory_bundled" / "beam_cantilever_rect.md"

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import synth, theory
from mnx_core.params_dag import CheckFinding, check_k7, evaluate_params, validate_params_doc
from mnx_core.synth import SynthValidationError
from mnx_pro import register_pro_synth_solvers
from mnx_pro.synth import resolve_shop_limits, size_drive, solve_mechanism


def _param(value: float, tol: Optional[float] = None, *, label: str = "Dimension", status: str = "standard",
           unit: str = "mm") -> Dict[str, object]:
    item: Dict[str, object] = {"value": value, "unit": unit, "status": status, "basis": "test data", "label": label}
    if tol is not None:
        item["tolerance"] = {"kind": "sym", "tol": tol}
    return item


def _doc(params: Dict[str, object], *, version: str = "v01", parents: Sequence[str] = (),
         fab: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    return {"schema_version": 1, "version": version, "parents": list(parents), "fab": fab or {}, "params": params}


def _ids(report: Dict[str, object]) -> List[str]:
    return [f["id"] for f in report["findings"]]


def _by_id(report: Dict[str, object], finding_id: str) -> Dict[str, object]:
    matches = [f for f in report["findings"] if f["id"] == finding_id]
    assert len(matches) == 1, (finding_id, _ids(report))
    return matches[0]


def _dof(parts: Dict[str, str], liaisons: List[Dict[str, object]], *, expected: int, root: str = "base"):
    request = {"dof": {"root": root, "parts": {k: {"material_category": v} for k, v in parts.items()},
                       "expected_dof": expected, "liaisons": liaisons}}
    report = synth.solve_tolerance_and_dof(request)
    return report, report["core_results"]["tolerance"]["dof"]


def _li(lid: str, kind: str, origin: Sequence[float], *, parent: str = "base", child: str = "plate",
        axis: object = None, slot_dir: object = None, compliant: bool = False) -> Dict[str, object]:
    entry: Dict[str, object] = {"id": lid, "parent": parent, "child": child, "kind": kind, "origin_mm": list(origin)}
    if axis is not None:
        entry["axis"] = axis
    if slot_dir is not None:
        entry["slot_dir"] = slot_dir
    if compliant:
        entry["compliant_fastened"] = True
    return entry


def _loop(**kw: object) -> Dict[str, object]:
    return {"loops": [kw]}


def _fastener(**kw: object) -> Dict[str, object]:
    entry: Dict[str, object] = {"id": "f1", "thread": "M3"}
    entry.update(kw)
    return entry


def _fasteners(*entries: Dict[str, object], base: Optional[Dict[str, object]] = None):
    report = synth.size_fastener_and_beam({"fasteners": list(entries)}, base_params_doc=base)
    return report, report["core_results"]["fastener_beam"]["fasteners"]


def _beam(**kw: object):
    entry: Dict[str, object] = {"id": "b1"}
    entry.update(kw)
    report = synth.size_fastener_and_beam({"beams": [entry]})
    return report, report["core_results"]["fastener_beam"]["beams"][0]


class TestDofRank(unittest.TestCase):
    def test_tc01_single_part_and_321_locating_have_zero_mobility_and_redundancy(self) -> None:
        report, dof = _dof({"base": "aluminum"}, [], expected=0)
        self.assertEqual((dof["mobility_actual"], dof["redundant_constraints"], dof["rank"]), (0, 0, 0))
        self.assertEqual(report["findings"], [])
        self.assertTrue(report["gate_passed"])

        locating = [
            _li("datum_a", "planar_contact", (0, 0, 0), axis="+z"),
            _li("datum_b", "pin_in_hole", (10, 0, 0), axis="+z"),
            _li("datum_c", "pin_in_slot", (60, 0, 0), axis="+z", slot_dir="+x"),
        ]
        report, dof = _dof({"base": "aluminum", "plate": "aluminum"}, locating, expected=0)
        self.assertEqual((dof["constraints"], dof["rank"], dof["mobility_actual"], dof["redundant_constraints"]),
                         (6, 6, 0, 0))
        self.assertEqual(report["summary"], {"blocker": 0, "advisory": 0, "unverified": 0, "pass": 1})

    def test_tc02_two_bearing_shafts_locating_pairs_and_coincident_bearings(self) -> None:
        parts = {"base": "aluminum", "shaft": "steel"}

        def run(kind_a: str, kind_b: str, x_b: float):
            return _dof(parts, [
                _li("bearing_a", kind_a, (0, 0, 0), child="shaft", axis="+x"),
                _li("bearing_b", kind_b, (x_b, 0, 0), child="shaft", axis="+x"),
            ], expected=1)

        report, dof = run("bearing_locating", "bearing_non_locating", 60.0)
        self.assertEqual((dof["rank"], dof["mobility_actual"], dof["redundant_constraints"]), (5, 1, 0))
        self.assertEqual(report["findings"], [])

        report, dof = run("bearing_locating", "bearing_locating", 60.0)
        self.assertEqual(_ids(report), ["SYNTH_TOLERANCE-DOF-OVERCONSTRAINED"])
        over = _by_id(report, "SYNTH_TOLERANCE-DOF-OVERCONSTRAINED")
        self.assertEqual(over["severity"], "blocker")
        self.assertEqual(over["measured"]["redundant_constraints"], 1)

        report, dof = run("bearing_non_locating", "bearing_non_locating", 60.0)
        self.assertEqual(_ids(report), ["SYNTH_TOLERANCE-DOF-UNDERCONSTRAINED"])
        under = _by_id(report, "SYNTH_TOLERANCE-DOF-UNDERCONSTRAINED")
        self.assertEqual(under["measured"]["mobility_actual"], 2)
        sliding = [m for m in under["measured"]["free_motions"] if abs(m["tx"]) > 0.5]
        self.assertTrue(sliding, under["measured"]["free_motions"])

        report, dof = run("bearing_locating", "bearing_non_locating", 0.0)
        self.assertEqual(sorted(_ids(report)),
                         ["SYNTH_TOLERANCE-DOF-OVERCONSTRAINED", "SYNTH_TOLERANCE-DOF-UNDERCONSTRAINED"])
        self.assertEqual((dof["mobility_actual"], dof["redundant_constraints"]), (3, 2))
        self.assertEqual(report["summary"]["blocker"], 2)

    def test_tc03_two_stage_elimination_is_order_and_frame_invariant_and_finds_acrylic_loops(self) -> None:
        parts = {"base": "aluminum", "plate": "aluminum"}

        def bracket(shift: Sequence[float], swap_xy: bool) -> List[Dict[str, object]]:
            def at(x: float, y: float, z: float) -> List[float]:
                p = (y, x, z) if swap_xy else (x, y, z)
                return [p[0] + shift[0], p[1] + shift[1], p[2] + shift[2]]

            ax = "+y" if swap_xy else "+x"
            return [
                _li("datum_a", "planar_contact", at(0, 0, 0), axis="+z"),
                _li("datum_b", "pin_in_hole", at(2, 0, 0), axis="+z"),
                _li("datum_c", "pin_in_slot", at(6, 0, 0), axis="+z", slot_dir=ax),
                _li("bolt_1", "rigid", at(400, 300, 0), compliant=True),
                _li("bolt_2", "rigid", at(-400, -300, 0), compliant=True),
            ]

        outcomes = []
        for shift, swap in (((0, 0, 0), False), ((1500, -800, 40), True)):
            for order in (1, -1):
                report, dof = _dof(parts, bracket(shift, swap)[::order], expected=0)
                over = _by_id(report, "SYNTH_TOLERANCE-DOF-OVERCONSTRAINED")
                outcomes.append((over["severity"], dof["rank"], dof["redundant_constraints"],
                                 len(over["measured"]["hard_redundant_rows"])))
                self.assertEqual(report["summary"]["blocker"], 0)
        self.assertEqual(set(outcomes), {("advisory", 6, 12, 0)})

        loop = [
            _li("glued", "rigid", (0, 0, 0), parent="base", child="panel"),
            _li("panel_bolt", "rigid", (80, 0, 0), parent="panel", child="bracket", compliant=True),
            _li("frame_bolt", "rigid", (80, 50, 0), parent="bracket", child="base", compliant=True),
        ]
        for order in (1, -1):
            report, _ = _dof({"base": "aluminum", "panel": "acrylic", "bracket": "aluminum"}, loop[::order],
                             expected=0)
            over = _by_id(report, "SYNTH_TOLERANCE-DOF-OVERCONSTRAINED")
            self.assertEqual(over["severity"], "blocker")
            self.assertEqual(over["measured"]["hard_redundant_rows"], [])
            self.assertEqual(len(over["measured"]["acrylic_loop_rows"]), 6)
        report, _ = _dof({"base": "aluminum", "panel": "aluminum", "bracket": "aluminum"}, loop, expected=0)
        self.assertEqual(_by_id(report, "SYNTH_TOLERANCE-DOF-OVERCONSTRAINED")["severity"], "advisory")

    def test_tc04_disconnected_part_and_locked_mechanism(self) -> None:
        report, dof = _dof({"base": "aluminum", "arm": "thermoplastic", "lost": "thermoplastic"},
                           [_li("hinge", "revolute", (0, 0, 0), child="arm", axis="+z")], expected=1)
        finding = _by_id(report, "SYNTH_TOLERANCE-DOF-DISCONNECTED")
        self.assertEqual((finding["severity"], finding["measured"]["unreachable_parts"]), ("blocker", ["lost"]))
        self.assertEqual(dof["analysis"], "skipped_disconnected")

        report, dof = _dof({"base": "aluminum", "arm": "thermoplastic"},
                           [_li("weld", "rigid", (0, 0, 0), child="arm")], expected=1)
        self.assertEqual(_ids(report), ["SYNTH_TOLERANCE-DOF-LOCKED"])
        self.assertEqual(dof["mobility_actual"], 0)

    def test_dof_input_boundary_errors(self) -> None:
        bad = [
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": 0, "liaisons": []},
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": True,
             "liaisons": [_li("a", "rigid", (0, 0, 0))]},
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": 0,
             "liaisons": [_li("a", "revolute", (0, 0, 0), axis=[0, 0, 0])]},
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": 0,
             "liaisons": [_li("a", "pin_in_slot", (0, 0, 0), axis="+z", slot_dir="+z")]},
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": 0,
             "liaisons": [_li("a", "rigid", (0, float("nan"), 0))]},
            {"root": "base", "parts": {"base": {}, "plate": {}}, "expected_dof": 0,
             "liaisons": [dict(_li("a", "rigid", (0, 0, 0)), extra=1)]},
        ]
        for dof in bad:
            with self.subTest(dof=dof), self.assertRaises(SynthValidationError):
                synth.solve_tolerance_and_dof({"dof": dof})


def _spacer_base(version: str = "v02", parents: Sequence[str] = ("v01",)) -> Dict[str, object]:
    return _doc({
        "inner_h": _param(20.0, 0.2, label="Enclosure inner height"),
        "pcb_t": _param(1.6, 0.16, label="PCB thickness"),
        "standoff_h": _param(6.0, 0.05, label="Standoff height"),
    }, version=version, parents=parents)


SPACER_LOOP: Dict[str, object] = {
    "id": "spacer_gap", "mode": "solve_compensator",
    "terms": [{"param": "inner_h", "sign": 1}, {"param": "pcb_t", "sign": -1}, {"param": "standoff_h", "sign": -1}],
    "min_req": 0.2, "max_allow": 1.4, "target_param": "spacer_t", "target_sign": -1,
    "target_tolerance": {"kind": "sym", "tol": 0.15}, "label": "Spacer thickness",
}


class TestToleranceLoops(unittest.TestCase):
    def test_tc05_compensator_roundtrip_is_idempotent_on_v02(self) -> None:
        base = _spacer_base()
        report = synth.solve_tolerance_and_dof({"loops": [SPACER_LOOP]}, base_params_doc=base)
        self.assertTrue(report["gate_passed"])
        patch = report["params_patch"]
        self.assertEqual(patch["params"]["spacer_t"]["expr"], "inner_h - pcb_t - standoff_h - 0.8")
        once = synth.apply_params_patch(base, patch)
        twice = synth.apply_params_patch(once, patch)
        self.assertEqual(once, twice)
        self.assertEqual(len(twice["tolerance_stacks"]), 1)
        self.assertEqual(validate_params_doc(twice), [])
        stack = evaluate_params(twice).tolerance_stacks[0]
        self.assertTrue(stack.passed)
        self.assertAlmostEqual(stack.g_min, 0.24, places=9)
        self.assertAlmostEqual(stack.g_max, 1.36, places=9)
        severities = {f.id: f.severity for f in check_k7(twice)}
        self.assertEqual(severities, {"K7-parent": "unverified"})

    def test_tc06_same_sign_jis_asym_scale_brackets_float_boundary_and_rounding_fallback(self) -> None:
        hole = {"value": 5.0, "unit": "mm", "status": "standard", "basis": "JIS B 0401 H7", "label": "Bore",
                "tolerance": {"kind": "asym", "lower": 0.0, "upper": 0.012, "code": "H7"}}
        base = _doc({"hole_d": hole})
        expected_g = {"g6": (0.002, 0.012), "p6": (-0.0115, -0.0015)}
        for code, lower, upper, window in (("g6", -0.012, -0.004, (0.002, 0.014)),
                                           ("p6", 0.012, 0.020, (-0.012, -0.001))):
            with self.subTest(code=code):
                loop = {
                    "id": f"fit_{code}", "mode": "solve_compensator",
                    "terms": [{"param": "hole_d", "sign": 1, "scale": 0.5}],
                    "min_req": window[0], "max_allow": window[1], "target_param": "shaft_d", "target_sign": -1,
                    "target_scale": 0.5, "label": "Shaft diameter",
                    "target_tolerance": {"kind": "asym", "lower": lower, "upper": upper, "code": code},
                }
                report = synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=base)
                self.assertTrue(report["gate_passed"], report["findings"])
                expr = report["params_patch"]["params"]["shaft_d"]["expr"]
                self.assertTrue(expr.startswith("(") and expr.endswith(") / 0.5"), expr)
                merged = synth.apply_params_patch(base, report["params_patch"])
                stack = evaluate_params(merged).tolerance_stacks[0]
                self.assertTrue(stack.passed)
                self.assertAlmostEqual(stack.g_min, expected_g[code][0], places=9)
                self.assertAlmostEqual(stack.g_max, expected_g[code][1], places=9)

        boundary = _doc({"block_t": _param(1.1, 0.1)})
        loop = {"id": "edge_case", "mode": "solve_compensator", "terms": [{"param": "block_t", "sign": 1}],
                "min_req": 0.1, "max_allow": 0.5, "target_param": "shim_t", "target_sign": -1,
                "target_tolerance": {"kind": "sym", "tol": 0.1}, "label": "Shim"}
        s_max = 0.0 + 1.0 * (1.1 + 0.1)
        s_min = 0.0 + 1.0 * (1.1 - 0.1)
        x_lo, x_hi = (s_max - 0.5) / 1.0 + 0.1, (s_min - 0.1) / 1.0 - 0.1
        self.assertTrue(0.0 < x_lo - x_hi < 1e-12, (x_lo, x_hi))
        report = synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=boundary)
        self.assertTrue(report["gate_passed"], report["findings"])
        self.assertTrue(evaluate_params(synth.apply_params_patch(boundary, report["params_patch"])).tolerance_stacks[0].passed)

        narrow = _doc({"rail_l": _param(10.0, 0.1)})
        loop = {"id": "narrow", "mode": "solve_compensator", "terms": [{"param": "rail_l", "sign": 1}],
                "min_req": 0.513, "max_allow": 0.923, "target_param": "stop_l", "target_sign": -1,
                "target_tolerance": {"kind": "sym", "tol": 0.1}, "label": "End stop"}
        report = synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=narrow)
        entry = report["core_results"]["tolerance"]["loops"][0]
        self.assertTrue(report["gate_passed"])
        self.assertEqual(entry["rounding"], "6_digits")
        self.assertEqual(entry["candidates"][0], {"rounding": "step", "constant": 0.7, "ok": False})
        strict = synth.solve_tolerance_and_dof({"loops": [dict(loop, strict_round_step=True)]}, base_params_doc=narrow)
        self.assertEqual(_ids(strict), ["SYNTH_TOLERANCE-ROUNDING"])
        self.assertEqual(strict["params_patch"]["params"], {})

    def test_tc07_budget_geometry_missing_tolerance_and_provisional(self) -> None:
        acrylic = _doc({"plate_a": _param(3.0, 0.45), "plate_b": _param(3.0, 0.45)})
        loop = {"id": "slot_fit", "mode": "solve_compensator",
                "terms": [{"param": "plate_a", "sign": -1}, {"param": "plate_b", "sign": -1}],
                "min_req": 0.1, "max_allow": 0.5, "target_param": "slot_w", "target_sign": 1,
                "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "Slot width"}
        report = synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=acrylic)
        budget = _by_id(report, "SYNTH_TOLERANCE-BUDGET")
        self.assertEqual(budget["severity"], "blocker")
        self.assertAlmostEqual(budget["measured"]["total_tolerance_width_mm"], 1.9, places=9)
        self.assertEqual(report["params_patch"], {"fab": {}, "params": {}, "tolerance_stacks": []})

        tight = _doc({"inner": _param(5.0, 0.05), "part": _param(5.3, 0.05)})
        loop = {"id": "negative", "mode": "solve_compensator",
                "terms": [{"param": "inner", "sign": 1}, {"param": "part", "sign": -1}],
                "min_req": 0.1, "max_allow": 0.5, "target_param": "spacer", "target_sign": -1,
                "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "Spacer"}
        report = synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=tight)
        self.assertEqual(_ids(report), ["SYNTH_TOLERANCE-GEOMETRY"])

        with_expr = _doc({"a": _param(10.0, 0.1),
                          "b": {"expr": "a * 2", "unit": "mm", "status": "calculated", "basis": "x", "label": "B"}})
        bad_loops = [
            {"id": "l1", "mode": "evaluate", "terms": [{"param": "b", "sign": 1}], "max_allow": 30.0},
            {"id": "l2", "mode": "evaluate", "terms": [{"param": "c", "sign": 1}], "max_allow": 30.0},
        ]
        for loop in bad_loops:
            with self.subTest(loop=loop["id"]), self.assertRaises(SynthValidationError):
                synth.solve_tolerance_and_dof(
                    {"loops": [loop], "parameters": {"c": _param(1.0)}}, base_params_doc=with_expr
                )
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [{
                "id": "l3", "mode": "evaluate", "terms": [{"param": "z1", "sign": 1}, {"param": "z2", "sign": -1}],
                "min_req": 0.0}], "parameters": {"z1": _param(2.0, 0.0), "z2": _param(1.0, 0.0)}})

        report = synth.solve_tolerance_and_dof(
            {"loops": [dict(SPACER_LOOP)]},
            base_params_doc=_doc({
                "inner_h": _param(20.0, 0.2), "pcb_t": _param(1.6, 0.16, status="initial"),
                "standoff_h": _param(6.0, 0.05),
            }),
        )
        self.assertTrue(report["gate_passed"])
        provisional = _by_id(report, "SYNTH_TOLERANCE-PROVISIONAL")
        self.assertEqual((provisional["severity"], provisional["measured"]["uncertain_params"]),
                         ("advisory", ["pcb_t"]))

    def test_evaluate_loop_matches_params_dag_and_emits_new_parameters(self) -> None:
        request = {
            "parameters": {"lid_t": _param(3.0, 0.1), "gap_h": _param(12.0, 0.2)},
            "loops": [{"id": "lid_gap", "mode": "evaluate",
                       "terms": [{"param": "gap_h", "sign": 1}, {"param": "lid_t", "sign": -1, "scale": 2.0}],
                       "min_req": 5.0, "max_allow": 7.0}],
        }
        report = synth.solve_tolerance_and_dof(request)
        entry = report["core_results"]["tolerance"]["loops"][0]
        self.assertTrue(entry["passed"])
        self.assertEqual(set(report["params_patch"]["params"]), {"lid_t", "gap_h"})
        doc = _doc(copy.deepcopy(report["params_patch"]["params"]))
        doc["tolerance_stacks"] = [{"id": "lid_gap", "label": "Lid gap", "basis": "check",
                                    "terms": request["loops"][0]["terms"], "min_req": 5.0, "max_allow": 7.0}]
        stack = evaluate_params(doc).tolerance_stacks[0]
        self.assertEqual((entry["g_min"], entry["g_max"]), (round(stack.g_min, 9), round(stack.g_max, 9)))
        failing = synth.solve_tolerance_and_dof({**request, "loops": [dict(request["loops"][0], min_req=6.0)]})
        self.assertEqual(_ids(failing), ["SYNTH_TOLERANCE-STACK-FAIL"])


class TestFasteners(unittest.TestCase):
    def test_tc08_tapped_insert_shared_depends_and_nuts(self) -> None:
        _, (blind,) = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="tapped",
                                           target_material_category="aluminum"))
        self.assertEqual((blind["min_engagement_mm"], blind["selected_length_mm"], blind["recommended_hole_depth_mm"]),
                         (4.5, 8.0, 6.0))
        _, (explicit,) = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="tapped",
                                              target_material_category="aluminum", blind_hole_depth_mm=7.0))
        self.assertEqual(explicit["selected_length_mm"], 8.0)

        _, (insert,) = _fasteners(_fastener(through_parts_mm=[2.8], target_kind="insert"))
        self.assertEqual((insert["selected_length_mm"], insert["recommended_hole_depth_mm"]), (8.0, 5.7))
        for tenth in range(5, 361):
            thickness = tenth / 10.0
            report, (entry,) = _fasteners(_fastener(through_parts_mm=[thickness], target_kind="insert"))
            with self.subTest(thickness=thickness):
                self.assertEqual(report["summary"]["blocker"], 0)
                self.assertGreaterEqual(entry["engagement_mm"], 4.0 - 1e-9)
                self.assertGreaterEqual(entry["recommended_hole_depth_mm"] - entry["engagement_mm"], 0.5 - 1e-9)
                self.assertGreaterEqual(entry["recommended_hole_depth_mm"], 5.5 - 1e-9)

        base = _doc({"plate_t": _param(2.0, 0.1, label="Plate thickness")})
        report, (shared,) = _fasteners(
            _fastener(depends_params=["plate_t", "plate_t"], target_kind="insert", param_prefix="lid"), base=base
        )
        self.assertEqual(shared["t_stack_mm"], 4.0)
        item = report["params_patch"]["params"]["lid_screw_len"]
        self.assertEqual((item["value"], item["depends"], item["verified_with"]), (8.0, ["plate_t"], {"plate_t": 2.0}))
        merged = synth.apply_params_patch(base, report["params_patch"])
        self.assertEqual(validate_params_doc(merged), [])
        self.assertEqual([f for f in check_k7(merged) if f.severity == "blocker"], [])

        _, (through_nut,) = _fasteners(_fastener(through_parts_mm=[5.0], target_kind="through_nut"))
        self.assertEqual((through_nut["min_engagement_mm"], through_nut["selected_length_mm"]), (3.4, 10.0))
        _, (trap, trap_auto) = _fasteners(
            _fastener(id="trap", through_parts_mm=[4.0], target_kind="nut_trap", pocket_depth_mm=6.0),
            _fastener(id="trap_auto", through_parts_mm=[4.0], target_kind="nut_trap"),
        )
        self.assertEqual(trap["selected_length_mm"], 8.0)
        self.assertEqual((trap_auto["selected_length_mm"], trap_auto["recommended_pocket_depth_mm"]), (8.0, 4.5))

    def test_tc09_countersunk_length_recess_through_insert_short_and_acrylic(self) -> None:
        _, (csk,) = _fasteners(_fastener(head="countersunk", recess="countersink", through_parts_mm=[3.0],
                                         target_kind="tapped", target_material_category="aluminum"))
        self.assertEqual((csk["t_eff_mm"], csk["selected_length_mm"], csk["engagement_mm"]), (2.8, 8.0, 5.2))
        self.assertAlmostEqual(csk["countersink_depth_mm"], 1.9)
        for bad in ({"head": "countersunk", "recess": "none"}, {"head": "socket", "recess": "countersink"},
                    {"head": "countersunk", "recess": "countersink", "use_washer": True}):
            with self.subTest(bad=bad), self.assertRaises(SynthValidationError):
                _fasteners(_fastener(through_parts_mm=[3.0], target_kind="through_nut", **bad))

        report, (cut,) = _fasteners(_fastener(recess="counterbore", through_parts_mm=[2.5, 3.0], target_kind="insert"))
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-RECESS-THROUGH"])
        self.assertIsNone(cut["selected_length_mm"])
        self.assertNotIn("fastener_spec_input_um", cut)

        report, (plain,) = _fasteners(_fastener(recess="counterbore", through_parts_mm=[4.5, 3.0], target_kind="insert"))
        self.assertEqual(report["findings"], [])
        self.assertEqual((plain["t_eff_mm"], plain["selected_length_mm"]), (4.3, 10.0))
        report, (bridge,) = _fasteners(_fastener(recess="bridge_counterbore", through_parts_mm=[4.5, 3.0],
                                                 target_kind="insert"))
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-RECESS-THROUGH"])
        self.assertAlmostEqual(bridge["bridge_cut_depth_mm"], 3.6)
        report, (bridge_ok,) = _fasteners(_fastener(recess="bridge_counterbore", through_parts_mm=[5.0, 3.0],
                                                    target_kind="insert"))
        self.assertEqual(report["findings"], [])
        self.assertEqual(bridge_ok["t_eff_mm"], plain["t_eff_mm"] + 0.5)

        report, (short,) = _fasteners(_fastener(through_parts_mm=[2.4], target_kind="insert", blind_hole_depth_mm=4.5))
        self.assertEqual((short["selected_length_mm"], short["engagement_mm"]), (6.0, 3.6))
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM-INSERT-SHORT")["severity"], "advisory")

        report, _ = _fasteners(
            _fastener(id="tap", through_parts_mm=[3.0], target_kind="tapped", target_material_category="acrylic",
                      edge_distance_mm=3.0),
            _fastener(id="ins", through_parts_mm=[3.0], target_kind="insert", target_material_category="acrylic"),
            _fastener(id="head", through_parts_mm=[3.0], target_kind="through_nut", head_material_category="acrylic",
                      edge_distance_mm=5.0),
        )
        got = sorted((f["id"], f["severity"], f["measured"]["fastener_id"]) for f in report["findings"])
        self.assertEqual(got, [
            ("SYNTH_FASTENER_BEAM-ACRYLIC-EDGE", "blocker", "head"),
            ("SYNTH_FASTENER_BEAM-ACRYLIC-EDGE", "blocker", "tap"),
            ("SYNTH_FASTENER_BEAM-ACRYLIC-TARGET", "advisory", "ins"),
            ("SYNTH_FASTENER_BEAM-ACRYLIC-TARGET", "advisory", "tap"),
        ])

    def test_tc09_constants_match_k3(self) -> None:
        from mnx_pro import checks_function_fastener_rot as k3

        self.assertEqual(dict(synth.TAPPED_MIN_RATIO), dict(k3.TAPPED_MIN_RATIO))
        self.assertEqual(
            (synth.TIP_CLEARANCE_MIN_MM, synth.INSERT_SHORTFALL_MM, synth.ACRYLIC_EDGE_RATIO, synth.BOUNDARY_EPS),
            (k3.TIP_CLEARANCE_MIN_MM, k3.INSERT_SHORTFALL_MM, k3.ACRYLIC_EDGE_RATIO, k3.BOUNDARY_EPS),
        )

    def test_tc10_no_catalogue_length_for_shallow_hole_or_thick_stack(self) -> None:
        report, (shallow,) = _fasteners(_fastener(through_parts_mm=[3.5], target_kind="tapped",
                                                  target_material_category="aluminum", blind_hole_depth_mm=4.8))
        finding = _by_id(report, "SYNTH_FASTENER_BEAM-NO-LENGTH")
        self.assertEqual((finding["measured"]["reason"], finding["measured"]["min_hole_depth_mm"]),
                         ("hole_too_shallow", 5.0))
        self.assertIsNone(shallow["selected_length_mm"])
        report, _ = _fasteners(_fastener(through_parts_mm=[65.0], target_kind="through_nut"))
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM-NO-LENGTH")["measured"]["reason"], "stack_too_thick")

    def test_fastener_input_boundary_errors(self) -> None:
        bad = [
            {"through_parts_mm": [3.0], "target_kind": "tapped"},
            {"through_parts_mm": [True], "target_kind": "through_nut"},
            {"through_parts_mm": [3.0], "depends_params": ["x"], "target_kind": "through_nut"},
            {"through_parts_mm": [3.0], "target_kind": "insert", "blind_hole_depth_mm": 0.2},
            {"through_parts_mm": [3.0], "target_kind": "through_nut", "pocket_depth_mm": 4.0},
            {"through_parts_mm": [3.0], "target_kind": "through_nut", "bridge_layer_height_mm": 0.2},
            {"through_parts_mm": [3.0], "target_kind": "through_nut", "param_prefix": "SM"},
            {"through_parts_mm": [3.0], "target_kind": "through_nut", "thread": "M7"},
            {"through_parts_mm": [3.0], "target_kind": "insert", "insert_length_mm": 0.5},
            {"through_parts_mm": [3.0], "target_kind": "through_nut", "speed": 1},
        ]
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(SynthValidationError):
                _fasteners(_fastener(**extra))


class TestBeams(unittest.TestCase):
    def _card(self) -> theory.TheoryCard:
        check = theory.check_card_text(BEAM_CARD.read_text(encoding="utf-8"), expected_id="beam_cantilever_rect")
        self.assertTrue(check.valid, check.errors)
        assert check.card is not None
        return check.card

    def test_tc11_cantilever_matches_bundled_card_and_fdm_anisotropy(self) -> None:
        card = self._card()
        common = dict(kind="cantilever_load", process="fdm", length_mm=40.0, width_mm=10.0, tip_force_n=20.0,
                      elastic_modulus_mpa=3500.0, yield_strength_mpa=50.0)
        report, beam = _beam(**common)
        self.assertEqual(report["findings"], [])

        def card_out(h: float, modulus: float) -> Dict[str, float]:
            return dict(theory.evaluate_card(card, {"tip_force": 20.0, "beam_length": 40.0, "section_width": 10.0,
                                                    "section_height": h, "elastic_modulus": modulus}).outputs)

        at_rec = card_out(beam["h_recommended_mm"], beam["e_eff_mpa"])
        self.assertLessEqual(at_rec["max_bending_stress"], beam["sigma_allow_mpa"] * (1 + 1e-9))
        self.assertLessEqual(at_rec["tip_deflection"], beam["deflection_allow_mm"] * (1 + 1e-9))
        self.assertAlmostEqual(card_out(beam["h_sigma_mm"], 3500.0)["max_bending_stress"], 20.0, places=6)
        self.assertAlmostEqual(card_out(beam["h_delta_mm"], 3500.0)["tip_deflection"], 0.4, places=6)
        self.assertEqual(beam["h_recommended_mm"], 7.2)

        report, z_beam = _beam(**common, layer_orientation="z_interlayer")
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-FDM-Z-TENSION"])
        self.assertAlmostEqual(z_beam["sigma_allow_mpa"], 50.0 * 0.45 / 2.5)
        self.assertAlmostEqual(z_beam["e_eff_mpa"], 3500.0 * 0.80)
        self.assertGreater(z_beam["h_recommended_mm"], beam["h_recommended_mm"])

        report, _ = _beam(**common, height_mm=5.0)
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM-BEAM-INSUFFICIENT")["severity"], "blocker")
        with self.assertRaises(SynthValidationError):
            _beam(**dict(common, process="cnc_mill"), layer_orientation="z_interlayer")
        with self.assertRaises(SynthValidationError):
            _beam(**common, safety_factor=1.2)

    def test_tc12_snap_hook_rounding_clamp_jam_and_fdm_z(self) -> None:
        common = dict(kind="snap_hook", process="fdm", length_mm=9.0, width_mm=6.0, undercut_mm=1.2,
                      elastic_modulus_mpa=2300.0, allowable_strain=0.03)
        report, snap = _beam(**common)
        self.assertEqual(report["findings"], [])
        self.assertAlmostEqual(snap["h_max_strain_mm"], 1.35)
        self.assertEqual(snap["h_recommended_mm"], 1.2)
        _, lattice = _beam(**common, min_process_thickness_mm=1.22)
        self.assertEqual(lattice["h_recommended_mm"], 1.25)
        _, mid = _beam(**dict(common, undercut_mm=1.25), min_process_thickness_mm=1.26)
        self.assertAlmostEqual(mid["h_max_strain_mm"], 1.296)
        self.assertAlmostEqual(mid["h_recommended_mm"], 0.5 * (1.26 + 1.296))

        report, _ = _beam(**common, thickness_mm=1.4)
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-SNAP-OVERSTRAIN"])
        self.assertGreater(_by_id(report, "SYNTH_FASTENER_BEAM-SNAP-OVERSTRAIN")["measured"]["min_arm_length_mm"], 9.0)
        report, _ = _beam(**common, thickness_mm=1.0)
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-SNAP-THIN"])
        report, _ = _beam(**common, lead_in_angle_deg=75.0, friction_coeff=0.3)
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-SNAP-JAM"])
        report, _ = _beam(**common, layer_orientation="z_interlayer")
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM-SNAP-FDM-Z-FORBIDDEN")["severity"], "blocker")
        with self.assertRaises(SynthValidationError):
            _beam(**dict(common, allowable_strain=0.2))


class TestEnvelopeAndRegistry(unittest.TestCase):
    def test_registry_is_idempotent_and_rejects_different_definitions(self) -> None:
        specs = synth.register_core_synth_solvers()
        self.assertEqual(specs, synth.register_core_synth_solvers())
        with self.assertRaises(ValueError):
            synth.register_synth_solver("tolerance", "SYNTH_TOLERANCE", "free", lambda r, c: None)
        with self.assertRaises(ValueError):
            synth.register_synth_solver("drive", "SYNTH_DRIVE", "free", specs[0].fn)

    def test_envelope_shape_and_pro_sections_on_free_tier(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        report = synth.run_synthesis_bundle(
            {"tolerance": {"loops": [SPACER_LOOP]}, "drive": {"mode": "rotary"}}, base_params_doc=_spacer_base(),
        )
        self.assertEqual(list(report), ["schema_version", "version", "tier_evaluated", "gate_passed",
                                        "evaluated_checks", "summary", "core_results", "pro_results",
                                        "params_patch", "findings"])
        self.assertEqual((report["version"], report["tier_evaluated"]), ("v02", "free"))
        self.assertEqual(report["evaluated_checks"], ["SYNTH_TOLERANCE", "SYNTH_DRIVE"])
        self.assertEqual(report["summary"], {"blocker": 0, "advisory": 0, "unverified": 1, "pass": 1})
        self.assertEqual(report["pro_results"], {"status": "unverified_tier_free", "drive": None, "mechanism": None,
                                                 "shop_limits": None})
        unverified = _by_id(report, "SYNTH_DRIVE")
        self.assertEqual((unverified["finding_key"], unverified["resolution_mode"]),
                         ("SYNTH_DRIVE:project:001", "missing_context"))
        self.assertEqual(json.loads(json.dumps(report, allow_nan=False)), report)
        with self.assertRaises(synth.SynthTierError):
            synth.run_synthesis_bundle({"tolerance": {"loops": [SPACER_LOOP]}}, base_params_doc=_spacer_base(),
                                       tier="pro")
        plain = synth.solve_tolerance_and_dof({"loops": [SPACER_LOOP]}, base_params_doc=_spacer_base())
        self.assertEqual(plain["pro_results"]["status"], "not_requested")

    def test_bundle_passes_tolerance_output_to_fastener_depends(self) -> None:
        request = {
            "tolerance": {"loops": [SPACER_LOOP]},
            "fastener_beam": {"fasteners": [_fastener(depends_params=["spacer_t", "pcb_t"], target_kind="insert",
                                                      param_prefix="pcb")]},
        }
        report = synth.run_synthesis_bundle(request, base_params_doc=_spacer_base(), tier="free")
        self.assertTrue(report["gate_passed"], report["findings"])
        patch = report["params_patch"]
        self.assertEqual(set(patch["params"]), {"spacer_t", "pcb_screw_len"})
        self.assertEqual(patch["params"]["pcb_screw_len"]["depends"], ["spacer_t", "pcb_t"])
        merged = synth.apply_params_patch(_spacer_base(), patch)
        self.assertEqual([f.id for f in check_k7(merged) if f.severity == "blocker"], [])

    def test_apply_params_patch_rejects_cross_section_and_failing_stacks(self) -> None:
        base = _doc({"a": _param(1.0)}, fab={"sheet_t": dict(_param(3.0), status="guideline")})
        with self.assertRaises(SynthValidationError):
            synth.apply_params_patch(base, {"params": {"sheet_t": _param(2.0)}})
        with self.assertRaises(SynthValidationError):
            synth.apply_params_patch(base, {"fab": {"a": dict(_param(2.0), status="guideline")}})
        with self.assertRaises(SynthValidationError):
            synth.apply_params_patch(base, {"tolerance_stacks": [{
                "id": "s", "label": "S", "basis": "b", "terms": [{"param": "a", "sign": 1}], "max_allow": 0.5}]})
        loop = dict(SPACER_LOOP, target_param="sheet_t")
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=dict(
                _spacer_base(), fab={"sheet_t": dict(_param(3.0), status="guideline")}))

    def test_build_envelope_rejects_foreign_finding_ids(self) -> None:
        stray = CheckFinding(id="K1", severity="blocker", parts=(), measured={}, rule={"source": "s", "limit": "l"},
                             suggested_action="a")
        with self.assertRaises(ValueError):
            synth.build_synthesis_envelope("v01", "free", ["tolerance"], [stray])



def _spacer_fastener_request(loop: Dict[str, object]) -> Dict[str, object]:
    return {
        "tolerance": {"loops": [loop]},
        "fastener_beam": {"fasteners": [_fastener(depends_params=["spacer_t", "pcb_t"], target_kind="insert",
                                                  param_prefix="pcb")]},
    }


class TestReviewRepro(unittest.TestCase):
    def test_skipped_compensator_withholds_new_derived_parameters(self) -> None:
        base = _doc({"slot_w": _param(3.0, 0.1)})
        slot = dict(SPACER_LOOP, target_param="slot_w", terms=[{"param": "sheet_t", "sign": 1}])
        params = {
            "double_t": dict(expr="2 * slot_w", label="Pair", basis="test", unit="mm", status="calculated"),
            "fixed_t": dict(_param(6.0), depends=["double_t"], verified_with={"double_t": 6.0}),
            "other_t": _param(2.0),
        }
        report = synth.run_synthesis_bundle({"shop_limits": {"process": "laser"},
                                             "tolerance": {"parameters": params, "loops": [slot]}},
                                            base_params_doc=base, tier="free")
        self.assertEqual(report["params_patch"]["params"], {"other_t": params["other_t"]})
        self.assertTrue(report["core_results"]["tolerance"]["loops"][0]["skipped"])

    def test_partial_stack_keeps_head_plate_position_and_material_checks(self) -> None:
        base = _doc({"cover_t": _param(2.0)})
        for head, recess in (("socket", "counterbore"), ("socket", "bridge_counterbore"),
                             ("countersunk", "countersink")):
            for known_first in (True, False):
                names = ["cover_t", "sheet_t"] if known_first else ["sheet_t", "cover_t"]
                screw = _fastener(head=head, recess=recess, depends_params=names,
                                  target_kind="tapped", target_material_category="acrylic")
                report = synth.run_synthesis_bundle({"shop_limits": {"process": "laser"},
                                                     "fastener_beam": {"fasteners": [screw]}},
                                                    base_params_doc=base, tier="free")
                with self.subTest(recess=recess, known_first=known_first):
                    self.assertEqual("SYNTH_FASTENER_BEAM-RECESS-THROUGH" in _ids(report), known_first)
                    self.assertEqual(report["gate_passed"], not known_first)
                    self.assertIn("SYNTH_FASTENER_BEAM-ACRYLIC-TARGET", _ids(report))
                    row = report["core_results"]["fastener_beam"]["fasteners"][0]
                    self.assertTrue(row["skipped"])
                    self.assertIsNone(row["selected_length_mm"])
                    self.assertNotIn("fastener_spec_input_um", row)

    def test_repeated_parameter_must_still_reject_bool_as_number(self) -> None:
        base = _doc({"plate_t": _param(1.0, 0.1)})
        loop = {"id": "fit", "mode": "evaluate", "terms": [{"param": "plate_t", "sign": 1}], "min_req": 0.5}
        with self.assertRaisesRegex(SynthValidationError, "plate_t.value"):
            synth.solve_tolerance_and_dof({"parameters": {"plate_t": _param(True, 0.1)}, "loops": [loop]},
                                          base_params_doc=base)

    def test_explicit_parameter_is_available_even_when_shop_limits_is_skipped(self) -> None:
        sheet = _param(3.0, 0.1)
        loop = {"id": "fit", "mode": "evaluate", "terms": [{"param": "sheet_t", "sign": 1}], "min_req": 2.0}
        report = synth.run_synthesis_bundle({"shop_limits": {"process": "laser"},
                                             "tolerance": {"parameters": {"sheet_t": sheet}, "loops": [loop]}},
                                            tier="free")
        self.assertEqual(_ids(report), ["SYNTH_SHOP_LIMITS"])
        self.assertEqual(report["params_patch"]["params"], {"sheet_t": sheet})

    def test_unknown_shop_output_cannot_hide_a_typo_or_malformed_parameter(self) -> None:
        demand = {"fasteners": [_fastener(depends_params=["plat_t"], target_kind="through_nut")]}
        for section in ({}, {"process": "unknown"}, {"process": "laser", "param_prefix": 1}):
            with self.subTest(section=section), self.assertRaisesRegex(SynthValidationError, "plat_t"):
                synth.run_synthesis_bundle({"shop_limits": section, "fastener_beam": demand}, tier="free")
        item = dict(_param(1.0, 0.1), depends=["sheet_t"], verified_with={"sheet_t": True})
        loop = {"id": "fit", "mode": "evaluate", "terms": [{"param": "plate_t", "sign": 1}], "min_req": 0}
        with self.assertRaisesRegex(SynthValidationError, "verified_with"):
            synth.run_synthesis_bundle({"shop_limits": {"process": "laser"},
                                        "tolerance": {"parameters": {"plate_t": item}, "loops": [loop]}}, tier="free")

    def test_failed_compensator_never_reuses_previous_size(self) -> None:
        base = _spacer_base()
        first = synth.run_synthesis_bundle(_spacer_fastener_request(SPACER_LOOP), base_params_doc=base)
        applied = synth.apply_params_patch(base, first["params_patch"])
        applied["params"]["double_t"] = dict(expr="2 * spacer_t", label="Pair", basis="test data", unit="mm",
                                             status="calculated", tolerance={"kind": "sym", "tol": 0.1})
        for name in ("spacer_t", "double_t"):
            request = _spacer_fastener_request(dict(SPACER_LOOP, max_allow=1.0))
            request["tolerance"]["loops"].append({"id": "outer", "mode": "evaluate", "min_req": 1,
                                                   "terms": [{"param": name, "sign": 1}]})
            request["fastener_beam"]["fasteners"][0]["depends_params"] = [name]
            report = synth.run_synthesis_bundle(request, base_params_doc=applied, tier="free")
            with self.subTest(name=name):
                self.assertEqual(report["summary"], {"blocker": 1, "advisory": 0, "unverified": 2, "pass": 0})
                self.assertNotIn("pcb_screw_len", report["params_patch"]["params"])
                self.assertIsNone(report["core_results"]["fastener_beam"]["fasteners"][0]["selected_length_mm"])

    def test_invalid_stack_ids_raise_validation_error(self) -> None:
        for invalid in ([], {}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(SynthValidationError, "id"):
                synth.apply_params_patch(_spacer_base(), {"tolerance_stacks": [{"id": invalid}]})

    def test_out_of_range_calculations_raise_validation_error(self) -> None:
        beam = dict(kind="cantilever_load", process="fdm", length_mm=40.0, width_mm=10.0, tip_force_n=20.0,
                    elastic_modulus_mpa=3500.0, yield_strength_mpa=50.0)
        for invalid in ({"round_step_mm": 1e-310}, {"length_mm": 1e200}, {"height_mm": 1e-200},
                        {"tip_force_n": 1e308, "width_mm": 1e308}):
            with self.subTest(invalid=invalid), self.assertRaises(SynthValidationError):
                _beam(**dict(beam, **invalid))
        with self.assertRaises(SynthValidationError):
            _fasteners(_fastener(through_parts_mm=[1e308], target_kind="insert"))
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof(_loop(id="overflow", mode="evaluate", min_req=1.0,
                                                terms=[{"param": "inner_h", "sign": 1, "scale": 1e308}]),
                                          base_params_doc=_spacer_base())

    def test_review_bundle_rerun_refreshes_dependents_without_intermediate_k7(self) -> None:
        first = synth.run_synthesis_bundle(_spacer_fastener_request(SPACER_LOOP), base_params_doc=_spacer_base(),
                                           tier="free")
        applied = synth.apply_params_patch(_spacer_base(), first["params_patch"])
        rerun = synth.run_synthesis_bundle(_spacer_fastener_request(dict(SPACER_LOOP, max_allow=1.6)),
                                           base_params_doc=applied, tier="free")
        self.assertTrue(rerun["gate_passed"], rerun["findings"])
        self.assertEqual(rerun["params_patch"]["params"]["spacer_t"]["expr"], "inner_h - pcb_t - standoff_h - 0.9")
        final = synth.apply_params_patch(applied, rerun["params_patch"])
        self.assertEqual([f.id for f in check_k7(final) if f.severity == "blocker"], [])
        self.assertAlmostEqual(final["params"]["pcb_screw_len"]["verified_with"]["spacer_t"], 11.5)

        moved = copy.deepcopy(applied)
        moved["params"]["inner_h"]["value"] = 20.1
        again = synth.run_synthesis_bundle(_spacer_fastener_request(SPACER_LOOP), base_params_doc=moved, tier="free")
        self.assertTrue(again["gate_passed"], again["findings"])
        synth.apply_params_patch(moved, again["params_patch"])

    def test_review_upstream_blocker_skips_dependent_tool_and_loop_as_unverified(self) -> None:
        report = synth.run_synthesis_bundle(_spacer_fastener_request(dict(SPACER_LOOP, max_allow=1.0)),
                                            base_params_doc=_spacer_base(), tier="free")
        self.assertFalse(report["gate_passed"])
        self.assertEqual(sorted(_ids(report)), ["SYNTH_FASTENER_BEAM", "SYNTH_TOLERANCE-BUDGET"])
        skipped = _by_id(report, "SYNTH_FASTENER_BEAM")
        self.assertEqual((skipped["severity"], skipped["measured"]["missing_params"]), ("unverified", ["spacer_t"]))
        entry = report["core_results"]["fastener_beam"]["fasteners"][0]
        self.assertEqual((entry["id"], entry["skipped"], entry["selected_length_mm"]), ("f1", True, None))
        with self.assertRaises(SynthValidationError):
            synth.run_synthesis_bundle({"fastener_beam": _spacer_fastener_request(SPACER_LOOP)["fastener_beam"]},
                                       base_params_doc=_spacer_base(), tier="free")

        acrylic = _doc({"plate_a": _param(3.0, 0.45), "plate_b": _param(3.0, 0.45)})
        slot = {"id": "slot_fit", "mode": "solve_compensator",
                "terms": [{"param": "plate_a", "sign": -1}, {"param": "plate_b", "sign": -1}],
                "min_req": 0.1, "max_allow": 0.5, "target_param": "slot_w", "target_sign": 1,
                "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "Slot width"}
        outer = {"id": "outer", "mode": "evaluate", "terms": [{"param": "slot_w", "sign": 1}], "max_allow": 10.0}
        report = synth.solve_tolerance_and_dof({"loops": [slot, outer]}, base_params_doc=acrylic)
        self.assertEqual(sorted(_ids(report)), ["SYNTH_TOLERANCE", "SYNTH_TOLERANCE-BUDGET"])
        self.assertEqual(_by_id(report, "SYNTH_TOLERANCE")["measured"]["missing_params"], ["slot_w"])
        self.assertTrue(report["core_results"]["tolerance"]["loops"][1]["skipped"])
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [slot, dict(outer, terms=[{"param": "nowhere", "sign": 1}])]},
                                          base_params_doc=acrylic)

    def test_review2_bundle_patch_always_passes_full_k7_when_the_gate_passes(self) -> None:
        first = synth.run_synthesis_bundle(_spacer_fastener_request(SPACER_LOOP), base_params_doc=_spacer_base(),
                                           tier="free")
        applied = synth.apply_params_patch(_spacer_base(), first["params_patch"])
        with self.assertRaises(SynthValidationError) as ctx:
            synth.run_synthesis_bundle({"tolerance": {"loops": [dict(SPACER_LOOP, max_allow=1.6)]}},
                                       base_params_doc=applied, tier="free")
        self.assertIn("pcb_screw_len", str(ctx.exception))
        with self.assertRaises(SynthValidationError):
            synth.run_synthesis_bundle({"tolerance": {"loops": [SPACER_LOOP]}}, base_params_doc=_spacer_base(),
                                       parent_params_doc=_doc({"x": _param(1.0)}, version="v03"), tier="free")

    def test_review2_only_consumers_of_names_from_unevaluated_producers_are_skipped(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        fastener = {"id": "f", "thread": "M3", "depends_params": ["sheet_t"], "target_kind": "through_nut"}
        report = synth.run_synthesis_bundle(
            {"shop_limits": {"process": "laser"}, "fastener_beam": {"fasteners": [fastener, _fastener(
                id="g", through_parts_mm=[3.0], target_kind="through_nut")]}},
            base_params_doc=_spacer_base(), tier="free",
        )
        self.assertEqual(sorted(_ids(report)), ["SYNTH_FASTENER_BEAM", "SYNTH_SHOP_LIMITS"])
        self.assertEqual(report["pro_results"]["status"], "unverified_tier_free")
        entries = report["core_results"]["fastener_beam"]["fasteners"]
        self.assertEqual([(e["id"], e.get("skipped", False)) for e in entries], [("f", True), ("g", False)])
        self.assertEqual(entries[1]["selected_length_mm"], 8.0)

        slot = {"id": "slot", "mode": "evaluate", "terms": [{"param": "sheet_t", "sign": 1}], "max_allow": 3.5}
        report = synth.run_synthesis_bundle({"shop_limits": {"process": "laser"}, "tolerance": {"loops": [slot]}},
                                            base_params_doc=_spacer_base(), tier="free")
        self.assertEqual(sorted(_ids(report)), ["SYNTH_SHOP_LIMITS", "SYNTH_TOLERANCE"])
        self.assertTrue(report["core_results"]["tolerance"]["loops"][0]["skipped"])

        dof = {"root": "base", "parts": {"base": {}, "shaft": {}}, "expected_dof": 1, "liaisons": [
            {"id": "a", "parent": "base", "child": "shaft", "kind": "bearing_non_locating", "origin_mm": [0, 0, 0],
             "axis": "+x"},
            {"id": "b", "parent": "base", "child": "shaft", "kind": "bearing_non_locating", "origin_mm": [60, 0, 0],
             "axis": "+x"}]}
        with self.assertRaises(SynthValidationError):
            synth.run_synthesis_bundle(
                {"tolerance": {"dof": dof}, "fastener_beam": {"fasteners": [
                    _fastener(depends_params=["plat_t"], target_kind="insert")]}},
                base_params_doc=_doc({"plate_t": _param(2.0, 0.1)}), tier="free",
            )

    def test_review2_recommended_depth_fed_back_keeps_the_same_screw(self) -> None:
        cases = [
            {"through_parts_mm": [2.7996], "target_kind": "insert"},
            {"through_parts_mm": [3.4996], "target_kind": "tapped", "target_material_category": "aluminum",
             "min_tip_clearance_mm": 1.2},
        ]
        for extra in cases:
            _, (first,) = _fasteners(_fastener(**extra))
            depth = first["recommended_hole_depth_mm"]
            report, (again,) = _fasteners(_fastener(blind_hole_depth_mm=depth, **extra))
            with self.subTest(extra=extra):
                self.assertEqual(report["findings"], [])
                self.assertEqual(again["selected_length_mm"], first["selected_length_mm"])
        _, (trap,) = _fasteners(_fastener(through_parts_mm=[3.9996], target_kind="nut_trap"))
        report, (again,) = _fasteners(_fastener(through_parts_mm=[3.9996], target_kind="nut_trap",
                                                pocket_depth_mm=trap["recommended_pocket_depth_mm"]))
        self.assertEqual((report["findings"], again["selected_length_mm"]), ([], trap["selected_length_mm"]))

    def test_review2_target_must_not_be_upstream_of_an_earlier_known_term(self) -> None:
        base = _doc({"a": _param(20.0, 0.2), "s": _param(1.0, 0.05), "d": _param(3.0, 0.05),
                     "b": {"expr": "s + 5", "unit": "mm", "status": "calculated", "basis": "x", "label": "B",
                           "tolerance": {"kind": "sym", "tol": 0.05}}})
        first = {"id": "l1", "mode": "evaluate", "terms": [{"param": "a", "sign": 1}, {"param": "b", "sign": -1}],
                 "min_req": 13.5, "max_allow": 14.5}
        second = {"id": "l2", "mode": "solve_compensator", "terms": [{"param": "d", "sign": 1}], "min_req": 0.1,
                  "max_allow": 0.5, "target_param": "s", "target_sign": -1,
                  "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "S"}
        with self.assertRaisesRegex(SynthValidationError, "'s' is a known term of an earlier loop or feeds one"):
            synth.solve_tolerance_and_dof({"loops": [first, second]}, base_params_doc=base)
        fixed = _doc({"a": _param(20.0, 0.2), "s": _param(1.0, 0.05), "d": _param(3.0, 0.05),
                      "b": dict(_param(6.0, 0.05), depends=["s"], verified_with={"s": 1.0})})
        with self.assertRaisesRegex(SynthValidationError, "'s' is a known term of an earlier loop or feeds one"):
            synth.solve_tolerance_and_dof({"loops": [first, second]}, base_params_doc=fixed)

    def test_review3_shop_limits_gaps_follow_the_process_key_set(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        base = _doc({"plate_t": _param(2.0, 0.1)})
        typo = {"id": "f", "thread": "M3", "depends_params": ["plat_t"], "target_kind": "through_nut"}
        for process in ("fdm", "laser"):
            with self.subTest(process=process), self.assertRaisesRegex(SynthValidationError, "'plat_t' is not defined"):
                synth.run_synthesis_bundle({"shop_limits": {"process": process}, "fastener_beam": {"fasteners": [typo]}},
                                           base_params_doc=base, tier="free")
        with self.assertRaisesRegex(SynthValidationError, "'sheet_t' is not defined"):
            synth.run_synthesis_bundle({"shop_limits": {"process": "fdm"}, "fastener_beam": {"fasteners": [
                dict(typo, depends_params=["sheet_t"])]}}, base_params_doc=base, tier="free")
        report = synth.run_synthesis_bundle({"shop_limits": {"process": "fdm"}, "fastener_beam": {"fasteners": [
            dict(typo, depends_params=["min_wall_t"])]}}, base_params_doc=base, tier="free")
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM")["measured"]["upstream"], ["shop_limits"])
        prefixed = {"shop_limits": {"process": "laser", "param_prefix": "lid_"},
                    "fastener_beam": {"fasteners": [dict(typo, depends_params=["lid_sheet_t"])]}}
        report = synth.run_synthesis_bundle(prefixed, base_params_doc=base, tier="free")
        self.assertEqual(_by_id(report, "SYNTH_FASTENER_BEAM")["measured"]["missing_params"], ["lid_sheet_t"])
        with self.assertRaisesRegex(SynthValidationError, "'sheet_t' is not defined"):
            synth.run_synthesis_bundle(dict(prefixed, fastener_beam={"fasteners": [
                dict(typo, depends_params=["sheet_t"])]}), base_params_doc=base, tier="free")
        self.assertEqual(synth.shop_limit_keys("laser", "lid_"),
                         frozenset({"lid_sheet_t", "lid_kerf_w", "lid_slot_fit", "lid_min_edge_ratio"}))
        self.assertIsNone(synth.shop_limit_keys("no_such_process"))

    def test_review3_parameters_that_refer_to_unsolved_upstream_names_are_held_back(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        base = _doc({"kerf_w": _param(0.1, 0.02)})
        slot_w = {"expr": "sheet_t + 0.1", "unit": "mm", "status": "calculated", "basis": "b", "label": "Slot width",
                  "tolerance": {"kind": "sym", "tol": 0.05}}
        fit = {"id": "fit", "mode": "evaluate", "terms": [{"param": "slot_w", "sign": 1}, {"param": "kerf_w", "sign": -1}],
               "min_req": 0.0}
        other = {"id": "other", "mode": "evaluate", "terms": [{"param": "kerf_w", "sign": 1}], "max_allow": 0.5}
        fixed = dict(_param(3.1, 0.05, label="Slot width"), depends=["sheet_t"], verified_with={"sheet_t": 3.0})
        for item in (slot_w, fixed):
            report = synth.run_synthesis_bundle(
                {"shop_limits": {"process": "laser"},
                 "tolerance": {"parameters": {"slot_w": item}, "loops": [fit, other]}},
                base_params_doc=base, tier="free",
            )
            with self.subTest(item=item):
                self.assertEqual(sorted(_ids(report)), ["SYNTH_SHOP_LIMITS", "SYNTH_TOLERANCE"])
                loops = report["core_results"]["tolerance"]["loops"]
                self.assertEqual([(l["id"], l.get("skipped", False)) for l in loops], [("fit", True), ("other", False)])
                self.assertEqual(loops[0]["upstream"], ["shop_limits"])
                self.assertNotIn("slot_w", report["params_patch"]["params"])
        with self.assertRaisesRegex(SynthValidationError, "sheet_t"):
            synth.run_synthesis_bundle({"tolerance": {"parameters": {"slot_w": slot_w}, "loops": [fit]}},
                                       base_params_doc=base, tier="free")

    def test_review3_skipped_fastener_keeps_checks_that_need_no_thickness(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        edge = {"id": "f", "thread": "M3", "depends_params": ["sheet_t"], "target_kind": "through_nut",
                "head_material_category": "acrylic", "edge_distance_mm": 2.0}
        report = synth.run_synthesis_bundle({"shop_limits": {"process": "laser"}, "fastener_beam": {"fasteners": [edge]}},
                                            base_params_doc=_doc({"x": _param(1.0)}), tier="free")
        self.assertFalse(report["gate_passed"])
        self.assertIn("SYNTH_FASTENER_BEAM-ACRYLIC-EDGE", _ids(report))
        with self.assertRaisesRegex(SynthValidationError, "param_prefix"):
            synth.run_synthesis_bundle({"shop_limits": {"process": "laser"}, "fastener_beam": {"fasteners": [
                dict(edge, id="a", param_prefix="p", edge_distance_mm=9.0),
                dict(edge, id="b", param_prefix="p", edge_distance_mm=9.0)]}},
                base_params_doc=_doc({"x": _param(1.0)}), tier="free")

    def test_review3_names_withheld_without_a_blocker_reach_later_tools(self) -> None:
        if synth.list_synth_solvers("pro"):
            self.skipTest("Pro solvers are registered in this process")
        base = _doc({"kerf_w": _param(0.1, 0.02)})
        slot = {"id": "slot", "mode": "solve_compensator", "terms": [{"param": "sheet_t", "sign": -1}],
                "min_req": 0.1, "max_allow": 0.5, "target_param": "slot_w", "target_sign": 1,
                "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "Slot width"}
        consumer = {"id": "f", "thread": "M3", "depends_params": ["slot_w"], "target_kind": "through_nut"}
        report = synth.run_synthesis_bundle(
            {"shop_limits": {"process": "laser"}, "tolerance": {"loops": [slot]},
             "fastener_beam": {"fasteners": [consumer]}},
            base_params_doc=base, tier="free",
        )
        self.assertTrue(report["gate_passed"], report["findings"])
        beam = report["core_results"]["fastener_beam"]["fasteners"][0]
        self.assertEqual((beam["skipped"], beam["upstream"]), (True, ["tolerance"]))
        finding = [f for f in report["findings"] if f["id"] == "SYNTH_FASTENER_BEAM"][0]
        self.assertEqual((finding["measured"]["missing_params"], finding["measured"]["upstream"]),
                         (["slot_w"], ["tolerance"]))
        with self.assertRaisesRegex(SynthValidationError, "'slot_x' is not defined"):
            synth.run_synthesis_bundle(
                {"shop_limits": {"process": "laser"}, "tolerance": {"loops": [slot]},
                 "fastener_beam": {"fasteners": [dict(consumer, depends_params=["slot_x"])]}},
                base_params_doc=base, tier="free",
            )

    def test_review3_parent_lineage_is_checked_even_without_a_patch(self) -> None:
        dof = {"root": "base", "parts": {"base": {}}, "expected_dof": 0, "liaisons": []}
        with self.assertRaises(SynthValidationError):
            synth.run_synthesis_bundle({"tolerance": {"dof": dof}}, base_params_doc=_spacer_base(),
                                       parent_params_doc=_doc({"x": _param(1.0)}, version="v03"), tier="free")
        report = synth.run_synthesis_bundle({"tolerance": {"dof": dof}}, base_params_doc=_spacer_base(), tier="free")
        self.assertTrue(report["gate_passed"])

    def test_review3_tuples_and_mappings_are_read_like_lists_and_dicts(self) -> None:
        base = _doc({"a": _param(20.0, 0.2), "b": _param(6.0, 0.05), "d": _param(3.0, 0.05)})
        first = {"id": "l1", "mode": "evaluate", "terms": ({"param": "a", "sign": 1}, {"param": "b", "sign": -1}),
                 "min_req": 13.5, "max_allow": 14.5}
        second = {"id": "l2", "mode": "solve_compensator", "terms": [{"param": "d", "sign": 1}], "min_req": 0.1,
                  "max_allow": 0.5, "target_param": "b", "target_sign": -1,
                  "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "B"}
        with self.assertRaisesRegex(SynthValidationError, "'b' is a known term of an earlier loop"):
            synth.solve_tolerance_and_dof({"loops": [first, second]}, base_params_doc=base)
        report = synth.run_synthesis_bundle({"tolerance": MappingProxyType({"loops": (SPACER_LOOP,)})},
                                            base_params_doc=_spacer_base(), tier="free")
        self.assertTrue(report["gate_passed"], report["findings"])

    def test_review_target_must_not_rewrite_an_earlier_known_term_or_a_request_parameter(self) -> None:
        base = _doc({"a": _param(20.0, 0.2), "b": _param(6.0, 0.05), "d": _param(3.0, 0.05)})
        first = {"id": "l1", "mode": "solve_compensator", "terms": [{"param": "a", "sign": 1}, {"param": "b", "sign": -1}],
                 "min_req": 0.2, "max_allow": 1.4, "target_param": "x", "target_sign": -1,
                 "target_tolerance": {"kind": "sym", "tol": 0.1}, "label": "X"}
        second = {"id": "l2", "mode": "solve_compensator", "terms": [{"param": "d", "sign": 1}], "min_req": 0.1,
                  "max_allow": 0.5, "target_param": "b", "target_sign": -1,
                  "target_tolerance": {"kind": "sym", "tol": 0.05}, "label": "B"}
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [first, second]}, base_params_doc=base)
        chained = {"id": "l3", "mode": "evaluate", "terms": [{"param": "x", "sign": 1}], "min_req": 10.0}
        self.assertTrue(synth.solve_tolerance_and_dof({"loops": [first, chained]}, base_params_doc=base)["gate_passed"])

        same = _spacer_base()
        same["params"]["spacer_t"] = _param(0.5, 0.05)
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [SPACER_LOOP], "parameters": {"spacer_t": _param(0.5, 0.05)}},
                                          base_params_doc=same)

    def test_review_budget_is_judged_in_gap_space_for_any_target_scale(self) -> None:
        base = _doc({"p": _param(10.0, 0.1)})
        loop = {"id": "scaled", "mode": "solve_compensator", "terms": [{"param": "p", "sign": -1}], "min_req": 0.0,
                "max_allow": 0.199999998, "target_param": "q", "target_sign": 1, "target_scale": 4.0,
                "target_tolerance": {"kind": "sym", "tol": 0.0}, "label": "Q"}
        self.assertEqual(_ids(synth.solve_tolerance_and_dof({"loops": [loop]}, base_params_doc=base)),
                         ["SYNTH_TOLERANCE-BUDGET"])
        within = dict(loop, target_scale=0.25, max_allow=0.1999999995)
        report = synth.solve_tolerance_and_dof({"loops": [within]}, base_params_doc=base)
        self.assertTrue(report["gate_passed"], report["findings"])

    def test_review_tiny_round_step_and_null_bounds(self) -> None:
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [dict(SPACER_LOOP, round_step_mm=1e-310)]},
                                          base_params_doc=_spacer_base())
        report = synth.solve_tolerance_and_dof({"loops": [dict(SPACER_LOOP, max_allow=None)]},
                                               base_params_doc=_spacer_base())
        self.assertTrue(report["gate_passed"])
        self.assertNotIn("max_allow", report["params_patch"]["tolerance_stacks"][0])
        with self.assertRaises(SynthValidationError):
            synth.solve_tolerance_and_dof({"loops": [dict(SPACER_LOOP, max_allow=None, min_req=None)]},
                                          base_params_doc=_spacer_base())

    def test_review_apply_params_patch_rejects_k7_blockers_and_keeps_stack_order(self) -> None:
        stale = _doc({"plate_t": _param(2.0, 0.1),
                      "screw_len": dict(_param(8.0), depends=["plate_t"], verified_with={"plate_t": 3.0})})
        self.assertEqual(validate_params_doc(stale), [])
        with self.assertRaises(SynthValidationError):
            synth.apply_params_patch(stale, {"params": {"other_t": _param(1.0)}})

        base = _doc({"a": _param(10.0, 0.1), "b": _param(5.0, 0.1)})
        base["tolerance_stacks"] = [
            {"id": "s1", "label": "S1", "basis": "b", "terms": [{"param": "a", "sign": 1}, {"param": "b", "sign": -1}],
             "min_req": 4.0},
            {"id": "s2", "label": "S2", "basis": "b", "terms": [{"param": "a", "sign": 1}], "max_allow": 11.0},
        ]
        patched = synth.apply_params_patch(base, {"tolerance_stacks": [dict(base["tolerance_stacks"][0], min_req=4.5)]})
        self.assertEqual([(s["id"], s.get("min_req")) for s in patched["tolerance_stacks"]], [("s1", 4.5), ("s2", None)])

    def test_review_micron_rounding_never_overstates_engagement_or_tip_clearance(self) -> None:
        _, (over,) = _fasteners(_fastener(through_parts_mm=[3.5004], target_kind="tapped",
                                          target_material_category="aluminum"))
        self.assertEqual(over["selected_length_mm"], 10.0)
        self.assertAlmostEqual(over["engagement_mm"], 6.4996)
        report, _ = _fasteners(_fastener(through_parts_mm=[3.4996], target_kind="tapped",
                                         target_material_category="aluminum", blind_hole_depth_mm=4.8,
                                         min_tip_clearance_mm=0.3))
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-NO-LENGTH"])
        _, (insert,) = _fasteners(_fastener(through_parts_mm=[2.7996], target_kind="insert", min_tip_clearance_mm=0.3))
        self.assertEqual(insert["selected_length_mm"], 8.0)
        self.assertGreaterEqual(insert["recommended_hole_depth_mm"] - insert["engagement_mm"], 0.3 - 1e-9)
        _, (tiny,) = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="insert", insert_length_mm=0.5004,
                                          blind_hole_depth_mm=5.0))
        self.assertGreaterEqual(tiny["fastener_spec_input_um"]["min_engagement"], 1)

        kinds = [
            ({"target_kind": "tapped", "target_material_category": "aluminum"}, 4.5, None),
            ({"target_kind": "tapped", "target_material_category": "steel", "blind_hole_depth_mm": 9.0}, 3.0, 9.0),
            ({"target_kind": "insert"}, 4.0, None),
            ({"target_kind": "insert", "blind_hole_depth_mm": 6.0}, 3.5, 6.0),
            ({"target_kind": "nut_trap", "pocket_depth_mm": 5.0}, 3.4, 5.0),
            ({"target_kind": "through_nut"}, 3.4, None),
        ]
        for extra, e_min, hole in kinds:
            for k in range(300):
                thickness = round(0.5 + k * 0.0137, 4)
                _, (entry,) = _fasteners(_fastener(through_parts_mm=[thickness], **extra))
                if entry["selected_length_mm"] is None:
                    continue
                engagement = entry["selected_length_mm"] - thickness
                with self.subTest(extra=extra, thickness=thickness):
                    self.assertGreaterEqual(engagement, e_min - 1e-9)
                    if hole is not None:
                        self.assertGreaterEqual(hole - engagement, 0.5 - 1e-9)
                    depth = entry.get("recommended_hole_depth_mm", entry.get("recommended_pocket_depth_mm"))
                    if depth is not None:
                        self.assertGreaterEqual(depth - engagement, 0.5 - 1e-9)

    def test_review_derived_quantities_follow_spec_formulas(self) -> None:
        _, (cb_washer,) = _fasteners(_fastener(recess="counterbore", use_washer=True, through_parts_mm=[6.0, 3.0],
                                               target_kind="insert"))
        self.assertAlmostEqual(cb_washer["counterbore_depth_mm"], 3.7)
        self.assertAlmostEqual(cb_washer["t_eff_mm"], 5.8)
        self.assertEqual(cb_washer["selected_length_mm"], 10.0)
        _, (plain_washer,) = _fasteners(_fastener(use_washer=True, through_parts_mm=[3.0], target_kind="through_nut"))
        self.assertAlmostEqual(plain_washer["t_eff_mm"], 3.5)
        self.assertEqual(plain_washer["selected_length_mm"], 8.0)
        _, (pan,) = _fasteners(_fastener(head="pan", recess="counterbore", through_parts_mm=[5.0, 3.0],
                                         target_kind="insert"))
        self.assertAlmostEqual(pan["counterbore_depth_mm"], 2.6)
        self.assertAlmostEqual(pan["t_eff_mm"], 5.4)
        self.assertEqual(pan["selected_length_mm"], 10.0)
        _, (hex_head,) = _fasteners(_fastener(thread="M4", head="hex", recess="counterbore", through_parts_mm=[6.0, 2.0],
                                              target_kind="tapped", target_material_category="steel"))
        self.assertAlmostEqual(hex_head["counterbore_depth_mm"], 3.0)
        self.assertEqual((hex_head["selected_length_mm"], hex_head["engagement_mm"]), (10.0, 5.0))
        _, (clamped,) = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="insert", blind_hole_depth_mm=8.0,
                                             min_tip_clearance_mm=0.1))
        self.assertEqual(clamped["tip_clearance_min_mm"], 0.3)
        self.assertEqual(clamped["fastener_spec_input_um"], {
            "through_thickness": 3000, "hole_depth": 8000, "min_engagement": 3500, "min_tip_clearance": 300,
            "catalog_lengths": [4000, 5000, 6000, 8000, 10000, 12000, 14000, 16000, 18000, 20000, 22000, 25000,
                                30000, 35000, 40000],
        })
        self.assertEqual(clamped["selected_length_mm"], 8.0)
        for cls, hole_d in ((1, 3.2), (3, 3.6)):
            _, (entry,) = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="through_nut", clearance_class=cls))
            self.assertEqual(entry["clearance_hole_d_mm"], hole_d)
        report, _ = _fasteners(_fastener(through_parts_mm=[3.0], target_kind="through_nut",
                                         head_material_category="acrylic", edge_distance_mm=5.1))
        self.assertEqual(report["findings"], [])

    def test_review_snap_jam_boundary_and_duplicate_prefix(self) -> None:
        report, _ = _beam(kind="snap_hook", process="fdm", length_mm=9.0, width_mm=6.0, undercut_mm=1.2,
                          elastic_modulus_mpa=2300.0, allowable_strain=0.03, lead_in_angle_deg=45.0,
                          friction_coeff=0.95)
        self.assertEqual(_ids(report), ["SYNTH_FASTENER_BEAM-SNAP-JAM"])
        with self.assertRaises(SynthValidationError):
            _fasteners(_fastener(id="a", through_parts_mm=[65.0], target_kind="through_nut", param_prefix="lid"),
                       _fastener(id="b", through_parts_mm=[3.0], target_kind="through_nut", param_prefix="lid"))

    def test_review_fastener_table_is_the_catalogue(self) -> None:
        from mnx_core import catalog

        for thread, size in synth.JIS_METRIC_FASTENER_TABLE.items():
            spec = catalog.get_fastener_spec(thread)
            with self.subTest(thread=thread):
                self.assertEqual(
                    (size.d, size.pitch, size.tap_drill, size.clearance, size.socket_head_d, size.socket_head_k,
                     size.counterbore_d, size.csk_head_d, size.csk_head_k, size.pan_head_k, size.hex_head_k,
                     size.nut_s, size.nut_e, size.nut_m, size.washer_t, size.tool_keepout_d, size.lengths,
                     size.insert_pilot_d, size.insert_length, size.insert_min_wall),
                    (spec["nominal_d_mm"], spec["pitch_mm"], spec["tap_drill_mm"],
                     tuple(spec["clearance_mm"][k] for k in (1, 2, 3)), spec["socket_head"]["dk"],
                     spec["socket_head"]["k"], spec["counterbore_d_mm"], spec["csk_head"]["dk"], spec["csk_head"]["k"],
                     spec["pan_head"]["k"], spec["hex_head"]["k"], spec["nut"]["s"], spec["nut"]["e"],
                     spec["nut"]["m"], spec["washer"]["t"], spec["tool_keepout_od_mm"], spec["standard_lengths_mm"],
                     spec["insert"]["pilot_d"], spec["insert"]["len"], spec["insert"]["min_wall"]),
                )


ROTARY = dict(mode="rotary", loads=[dict(kind="explicit_inertia", inertia_kg_mm2=100)],
              target_rpm=1, accel_time_s=1, friction_torque_n_mm=1)
BELT = dict(z1=16, z2=60, target_center_mm=100)
SHEET = dict(process="sheet_metal", supplier="meviy", material="a5052_h32", thickness_mm=2)


class TestProSynthesis(unittest.TestCase):
    def setUp(self):
        previous = synth._SYNTH_REGISTRY.copy()
        self.addCleanup(synth._SYNTH_REGISTRY.update, previous)
        self.addCleanup(synth._SYNTH_REGISTRY.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_tc13_loads_and_selection(self):
        report = size_drive(dict(ROTARY, loads=[dict(kind="explicit_inertia", inertia_kg_mm2=1e6)],
                                 target_rpm=60 / math.tau))
        drive = report["pro_results"]["drive"]
        self.assertAlmostEqual(drive["load"]["accel_torque_n_mm"], 1000, delta=1e-12)
        self.assertEqual(_ids(report), ["SYNTH_DRIVE-UNDERSIZED"])
        loads = [dict(kind="solid_cylinder", mass_kg=2, radius_mm=3, offset_mm=1),
                 dict(kind="hollow_cylinder", mass_kg=2, inner_radius_mm=1, outer_radius_mm=2),
                 dict(kind="rect_plate_center", mass_kg=12, a_mm=1, b_mm=2),
                 dict(kind="point_mass", mass_kg=1, offset_mm=2)]
        request = dict(ROTARY, loads=loads, friction_torque_n_mm=20)
        drive = size_drive(request)["pro_results"]["drive"]
        self.assertEqual(drive["load"]["inertia_kg_mm2"], 25)
        self.assertEqual(drive["selected"]["id"], "stepper_nema17_40mm")
        self.assertTrue(drive["selected"]["homing_required"])
        self.assertEqual(drive["rejected"][2]["reasons"], ["torque"])
        drive = size_drive(dict(request, travel_deg=90, ratios=[3, 1.25, 0.75, 1]))["pro_results"]["drive"]
        self.assertEqual(drive["selected"]["id"], "servo_sg90_4v8")
        self.assertEqual([m["ratio"] for m in drive["accepted"][:3]], [1, 0.75, 1.25])
        self.assertFalse(drive["selected"]["homing_required"])
        self.assertIn("travel", drive["rejected"][0]["reasons"])

    def test_tc14_linear_and_holding(self):
        linear = dict(mode="linear_belt", moving_mass_kg=5, incline_deg=-90, guide_friction_coeff=0.1,
                      drag_force_n=0, external_force_n=2, linear_speed_mm_per_s=1, accel_time_s=1, stroke_mm=5)
        report = size_drive(dict(linear, pulley_teeth=20, candidates=["servo_sg90_4v8", "stepper_28byj48_5v"]))
        self.assertFalse(report["gate_passed"])
        drive = report["pro_results"]["drive"]
        self.assertAlmostEqual(drive["load"]["gravity_force_n"], 49.03325)
        for rejected in drive["rejected"]:
            self.assertIn("torque", rejected["reasons"])
            self.assertAlmostEqual(rejected["gravity_torque_n_mm"], 49.03325 * 40 / math.tau)
        drive = size_drive(dict(linear, mode="linear_leadscrew", lead_mm=math.tau, screw_efficiency=0.35,
                                ratios=[2], efficiency=0.8, screw_inertia_kg_mm2=2))["pro_results"]["drive"]
        self.assertAlmostEqual(drive["load"]["total_torque_n_mm"], (49.03325 + 2 + 0.005) / 0.35 + 0.002)
        choice = drive["selected"]
        self.assertAlmostEqual(choice["inertia_ratio"], 7 / 4 / 8.2)
        self.assertAlmostEqual(choice["gravity_torque_n_mm"], 49.03325 / 2)
        self.assertAlmostEqual(choice["required_torque_n_mm"], drive["load"]["total_torque_n_mm"] / 1.6 + 0.0164)
        self.assertTrue(drive["load"]["continuous_rotation"])

    def test_tc14_thresholds(self):
        custom = dict(id="test", kind="servo", rated_torque_n_mm=18, holding_torque_n_mm=100, max_rpm=20)
        request = dict(ROTARY, loads=[dict(kind="point_mass", mass_kg=1)], candidates=[custom],
                       eccentric_mass_kg=1, cg_radius_mm=1, tilt_deg=90, friction_torque_n_mm=10 - 9.80665)
        self.assertFalse(size_drive(request)["gate_passed"])
        with self.assertRaises(SynthValidationError):
            size_drive(dict(request, required_safety_factor=1.8))
        waived = dict(request, required_safety_factor=1.8, waiver_reason="Test rig")
        self.assertEqual(_ids(size_drive(waived)), ["SYNTH_DRIVE-WAIVED-SF"])
        custom["rated_torque_n_mm"] = 12
        self.assertEqual(_ids(size_drive(waived)), ["SYNTH_DRIVE-UNDERSIZED"])
        with self.assertRaises(SynthValidationError):
            size_drive(dict(waived, required_safety_factor=1.2))
        custom.update(rated_torque_n_mm=100, holding_torque_n_mm=3)
        self.assertFalse(size_drive(waived)["gate_passed"])

    def test_tc14_decimal_threshold_matches_k0(self):
        request = dict(ROTARY, loads=[dict(kind="point_mass", mass_kg=1)], friction_torque_n_mm=0.28,
                       candidates=[dict(id="test", kind="servo", rated_torque_n_mm=0.7,
                                        holding_torque_n_mm=1, max_rpm=60)])
        self.assertEqual(size_drive(request)["findings"], [])

    def test_tc15_geometry(self):
        for z in (20, 60):
            result = solve_mechanism({"belt": dict(BELT, z1=z, z2=z, target_center_mm=80,
                                                   available_belt_teeth=[40, 60, 100, 140])})
            belt = result["pro_results"]["mechanism"]["belt"]
            self.assertEqual(belt["selected"]["center_mm"], 80)
            self.assertTrue(all(alt["center_mm"] > 0 for alt in belt["alternatives"]))
        for teeth in (125, 130, 1000, 5000):
            report = solve_mechanism({"belt": dict(BELT, available_belt_teeth=[teeth])})
            selected = report["pro_results"]["mechanism"]["belt"]["selected"]
            c, delta = selected["center_mm"], 44 / math.pi
            length = 2 * math.sqrt(c*c - delta*delta) + 76 + 2 * delta * math.asin(delta / c)
            self.assertAlmostEqual(length, 2 * teeth, delta=1e-11)
            self.assertLessEqual(selected["iterations"], 64)

    def test_review_belt_inclusive_center(self):
        belt = dict(pitch_mm=0.13, z1=20, z2=20, target_center_mm=10.075, max_center_mm=10.075,
                    available_belt_teeth=[175])
        self.assertTrue(solve_mechanism(dict(belt=belt))["gate_passed"])
        belt["max_center_mm"] = 10.074
        self.assertFalse(solve_mechanism(dict(belt=belt))["gate_passed"])

    def test_tc15_unavailable_and_wrap(self):
        small = solve_mechanism({"belt": dict(BELT, z1=10)})
        self.assertEqual(set(_ids(small)), {"SYNTH_MECHANISM-BELT-TIM", "SYNTH_MECHANISM-PULLEY-SMALL"})
        none = solve_mechanism({"belt": dict(BELT, z1=20, z2=20, min_center_mm=99, max_center_mm=101,
                                             available_belt_teeth=[20, 110, 130, 150])})
        self.assertEqual(_ids(none), ["SYNTH_MECHANISM-NO-BELT"])
        self.assertEqual([e["center_mm"] for e in none["pro_results"]["mechanism"]["belt"]["alternatives"]],
                         [90, 110])

    def test_tc16_spans(self):
        def run(**kw):
            report = solve_mechanism(dict(bearing_spans=[dict(id="a", **kw)]))
            return report, report["pro_results"]["mechanism"]["bearing_spans"][0]

        line = dict(kind="linear_2to1", force_distance_mm=508, current_span_mm=254)
        self.assertFalse(run(**line)[0]["gate_passed"])
        self.assertEqual(run(**line, waiver_reason="Fixture")[0]["summary"]["advisory"], 1)
        self.assertEqual(run(kind="linear_2to1", force_distance_mm=0)[1]["recommended_span_mm"], 10)
        shaft = dict(kind="rotary_overhang", overhang_mm=20, shaft_d_mm=5, bearing_c0r_n=1370)
        self.assertIsNone(run(**shaft)[1]["static_safety_factor"])
        report, span = run(**shaft, radial_load_n=600, max_tip_runout_mm=0.02)
        self.assertTrue(report["gate_passed"])
        self.assertGreaterEqual(span["static_safety_factor"], 2)
        self.assertLessEqual(span["tip_runout_mm"], 0.02)
        self.assertEqual(span["recommended_span_mm"], 141.5)
        self.assertEqual(run(**shaft, max_tip_runout_mm=0.02)[1]["recommended_span_mm"], 120)
        self.assertEqual(set(_ids(run(**shaft, radial_load_n=685, max_tip_runout_mm=0.015)[0])),
                         {"SYNTH_MECHANISM-RUNOUT-IMPOSSIBLE", "SYNTH_MECHANISM-BEARING-LOAD"})
        self.assertTrue(run(**dict(shaft, overhang_mm=0), radial_load_n=685, max_tip_runout_mm=0.015)[0]["gate_passed"])
        for x, severity in ((9, "blocker"), (10, "advisory"), (25, "advisory")):
            r, _ = run(**dict(shaft, overhang_mm=40), current_span_mm=x, waiver_reason="Bench")
            self.assertEqual(_by_id(r, "SYNTH_MECHANISM-SHAFT-SPAN")["severity"], severity)

    def shop(self, **kwargs):
        return resolve_shop_limits(kwargs, mnx_home=self.home)

    def record(self, kind, name, status, **kwargs):
        src = dict(citation="Test", version_or_year=2026, accessed_or_measured_date="2026-12-01")
        record = dict(kind=kind, name=name, id=name, schema_version=1, status=status, source=src,
                      updated_at="2026-12-01T00:00:00Z", **kwargs)
        if status == "measured":
            record["measurement_meta"] = dict(measured_date="2026-12-01", instrument="Caliper",
                                              sample_count=3, conditions="Test")
        path = self.home / "library" / kind / (name + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_review_span_at_exact_half_mm_increment(self):
        span = dict(id="a", kind="rotary_overhang", overhang_mm=20, shaft_d_mm=5,
                    radial_clearance_mm=0.004, max_tip_runout_mm=0.009)
        report = solve_mechanism(dict(bearing_spans=[span]))
        self.assertEqual(report["pro_results"]["mechanism"]["bearing_spans"][0]["recommended_span_mm"], 32)

    def test_tc17_priority_and_thickness(self):
        self.record("machines", "laser_a", "measured", process="laser", envelope_mm=dict(x=200, y=150),
                    specs={"kerf_w": dict(unit="mm", value=0.18), "other": dict(unit="mm", value=42)})
        for status, kerf in (("supplier", 0.18), ("measured", 0.16)):
            self.record("materials", "clear", status, category="acrylic", processes=["laser"],
                        specs={"sheet_t": dict(unit="mm", value=3.15), "kerf_w": dict(unit="mm", value=0.16)})
            req = dict(process="laser", material="clear", machine="laser_a", param_prefix="lid_")
            fab = self.shop(**req, thickness_mm=5)["params_patch"]["fab"]
            self.assertEqual(set(fab), synth.shop_limit_keys("laser", "lid_"))
            self.assertEqual(fab["lid_sheet_t"]["value"], 5)
            self.assertEqual(fab["lid_kerf_w"]["value"], kerf)
            self.assertEqual(fab["lid_kerf_w"]["source_ref"]["instrument"], "Caliper")
            self.assertEqual(self.shop(**req, thickness_mm=3)["params_patch"]["fab"]["lid_sheet_t"]["value"], 3.15)

    def test_tc17_process_defaults(self):
        for process, material in (("sla", "resin"), ("sls", "pa12"), ("fdm", "petg"), ("cnc_mill", "pom"),
                                  ("cnc_turn", "brass"), ("cnc_2d", "mdf"), ("sheet_metal", "a5052_h32")):
            req = dict(process=process, material=material)
            if process == "sheet_metal":
                req = SHEET
            if process == "cnc_2d":
                req.update(thickness_mm=5)
            patch = self.shop(**req)["params_patch"]
            self.assertEqual(set(patch["fab"]), synth.shop_limit_keys(process))
            self.assertEqual(validate_params_doc(synth.apply_params_patch(_spacer_base(), patch)), [])
        fab = self.shop(**SHEET)["params_patch"]["fab"]
        self.assertEqual(fab["sheet_t"]["status"], "supplier")
        self.assertIn("meviy", fab["sheet_t"]["source_ref"]["url"])
        self.assertEqual(fab["flange_len_min"]["value"], 10)
        self.assertEqual(fab["bend_hole_dist_min"]["value"], 6)
        mill = dict(process="cnc_mill", material="a6061_t6", max_pocket_depth_mm=25)
        self.assertEqual(self.shop(**mill)["params_patch"]["fab"]["cnc_min_corner_r"]["value"], 3.225)
        for values in (dict(mill, corner_r_mm=1.5), dict(mill, corner_r_mm=0.1), dict(mill, max_pocket_depth_mm=121)):
            self.assertEqual(_ids(self.shop(**values)), ["SYNTH_SHOP_LIMITS-POCKET-DEPTH"])

    def test_tc17_supplier_gauges_and_grade(self):
        thin = dict(SHEET, supplier="jlccnc", thickness_mm=0.8)
        self.assertTrue(self.shop(**thin)["gate_passed"])
        self.assertIn("SYNTH_SHOP_LIMITS-GAUGE", _ids(self.shop(**dict(thin, material="brass", thickness_mm=2))))
        stock = dict(SHEET, supplier="sendcutsend", thickness_mm=2.032)
        fab = self.shop(**stock)["params_patch"]["fab"]
        self.assertEqual((fab["k_factor"]["value"], fab["k_factor"]["status"]), (0.48, "supplier"))

    def test_review_gauge_endpoints(self):
        for offset in (-0.000001, 0.000001, 0.0000011):
            report = self.shop(**dict(SHEET, thickness_mm=2 + offset))
            self.assertEqual(report["gate_passed"], abs(offset) <= 1e-6)

    def test_review_equal_ratio_distances(self):
        drive = size_drive(dict(ROTARY, ratios=[1.4, 0.6]))["pro_results"]["drive"]
        self.assertEqual(drive["selected"]["ratio"], 0.6)

    def test_review_sheet_stock_for_laser_and_router(self):
        for process, material in (("cnc_2d", "a5052_h32"), ("laser", "acrylic"), ("laser", "petg")):
            report = self.shop(process=process, material=material, thickness_mm=1.7, supplier="sendcutsend")
            self.assertIn("SYNTH_SHOP_LIMITS-GAUGE", _ids(report))
            self.assertEqual(report["params_patch"]["fab"], {})
        for process, material, thickness in (("cnc_2d", "plywood", 9), ("laser", "acrylic", 3)):
            report = self.shop(process=process, material=material, thickness_mm=thickness, supplier="sendcutsend")
            self.assertTrue(report["gate_passed"])
            self.assertIn("/materials/", report["params_patch"]["fab"]["sheet_t"]["source_ref"]["url"])

    def test_tc18_guards(self):
        self.record("materials", "unsafe", "guideline", processes=["cnc_2d"], category="other",
                    laser_safe=False, hazard_note="Do not laser")
        for name in ("pvc", "vinyl", "synthetic_leather", "ptfe", "fluoroelastomer", "unsafe"):
            report = self.shop(process="laser", material=name, thickness_mm=3, fume_extraction_verified=True)
            self.assertEqual(_ids(report), ["SYNTH_SHOP_LIMITS-HAZARD-MATERIAL"])
            self.assertEqual(report["params_patch"]["fab"], {})
        for verified in (True, False):
            report = self.shop(process="laser", material="abs", thickness_mm=3, fume_extraction_verified=verified)
            self.assertEqual(report["gate_passed"], verified)
            self.assertEqual(_ids(report), ["SYNTH_SHOP_LIMITS-LASER-VENT"])
        for req, code in ((dict(SHEET, material="a6061_t6"), "BEND-CRACK"), (dict(SHEET, thickness_mm=1.7), "GAUGE"),
                          (dict(process="fdm", material="pla", supplier="sendcutsend"), "UNSUPPORTED-PROCESS")):
            report = self.shop(**req)
            self.assertIn("SYNTH_SHOP_LIMITS-" + code, _ids(report))
            self.assertFalse(report["gate_passed"])

    def test_tc19_bundle(self):
        self.assertEqual(register_pro_synth_solvers(), register_pro_synth_solvers())
        request = _spacer_fastener_request(SPACER_LOOP)
        request.update(shop_limits=SHEET, drive=ROTARY, mechanism=dict(belt=BELT))
        base = _spacer_base()
        free = synth.run_synthesis_bundle(request, base_params_doc=base, tier="free")
        self.assertEqual(free["pro_results"]["status"], "unverified_tier_free")
        self.assertEqual(free["summary"], dict(unverified=3, **{"pass": 2}, advisory=0, blocker=0))
        request["fastener_beam"]["fasteners"][0]["depends_params"] = ["sheet_t", "spacer_t"]

        def run():
            return synth.run_synthesis_bundle(request, base_params_doc=base, mnx_home=self.home, tier="pro")

        report = run()
        self.assertTrue(report["gate_passed"])
        merged = synth.apply_params_patch(base, report["params_patch"])
        self.assertEqual(merged["params"]["pcb_screw_len"]["verified_with"], dict(sheet_t=2, spacer_t=11.6))

    def test_tc20_conflicts(self):
        register_pro_synth_solvers()
        request = _spacer_fastener_request(SPACER_LOOP)
        request.update(shop_limits=SHEET)

        def run():
            return synth.run_synthesis_bundle(request, base_params_doc=_spacer_base(), mnx_home=self.home, tier="pro")

        request["fastener_beam"]["fasteners"][0]["depends_params"] = ["sheet_t", "pcb_t"]
        request["tolerance"]["loops"] = [dict(SPACER_LOOP, target_param="pcb_screw_len")]
        with self.assertRaisesRegex(SynthValidationError, "different definitions"):
            run()
        request["tolerance"]["loops"] = [dict(SPACER_LOOP, target_param="sheet_t")]
        with self.assertRaises(SynthValidationError):
            run()
        with self.assertRaises(SynthValidationError):
            self.shop(**SHEET, param_prefix="SM_")

    def test_tc21_invalid(self):
        bad_motor = dict(id="bad", kind="stepper", rotor_inertia_kg_mm2=0, max_rpm=20,
                         holding_torque_n_mm=20, rated_torque_n_mm=15)
        for update in (dict(efficiency=0), dict(efficiency=1.2), dict(target_rpm=True), dict(ratios=[False]),
                       dict(loads=[dict(kind="point_mass", offset_mm=-1, mass_kg=1)]),
                       dict(candidates=[bad_motor]), dict(friction_torque_n_mm=math.inf),
                       dict(travel_deg=math.nan), dict(ratios=[1e-200]), dict(accel_time_s=1e-320)):
            with self.subTest(update=update), self.assertRaises(SynthValidationError):
                size_drive(dict(ROTARY, **update))
        for update in (dict(z1=10.0), dict(pitch_mm=3), dict(available_belt_teeth=[True]),
                       dict(target_center_mm=math.inf), dict(flange_height_mm=False)):
            with self.assertRaises(SynthValidationError):
                solve_mechanism(dict(belt=dict(BELT, **update)))
        for tool, req in (("mechanism", dict(belt=BELT)), ("shop_limits", SHEET), ("drive", ROTARY),
                          ("tolerance", dict(loops=[SPACER_LOOP])), ("fastener_beam", dict(fasteners=[]))):
            register_pro_synth_solvers()
            with self.assertRaisesRegex(SynthValidationError, "unknown keys"):
                synth.run_synthesis_bundle({tool: dict(req, typo=42)}, tier="pro", mnx_home=self.home)
        for update in (dict(thickness_mm=True), dict(bend_angle_deg=math.nan), dict(supplier="../a")):
            with self.assertRaises(SynthValidationError):
                self.shop(**dict(SHEET, **update))


class TestSynthesisCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "v01.json"
        self.base.write_text(json.dumps(_spacer_base("v01", ())), encoding="utf-8")
        self.target = self.root / "saved.json"
        self.out = self.root / "report.json"

    def cli(self, code, *args, stdin=None):
        script = PLUGIN_ROOT / "skills" / "monozukuri-next-design" / "scripts" / "synthesize.py"
        env = dict(os.environ, HOME=str(self.root), MNX_HOME=str(self.root / "mnx"),
                   PYTHONPATH=os.pathsep.join([str(self.root), str(PLUGIN_PYTHON_DIR)]))
        result = subprocess.run([sys.executable, str(script), *map(str, args)], env=env, cwd=self.root,
                                text=True, capture_output=True, input=stdin)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def test_tc22_success_and_protection(self):
        (self.root / "mnx_core.py").write_text("raise RuntimeError('shadowed')", encoding="utf-8")
        for tool, req in (("drive", ROTARY), ("mechanism", dict(belt=BELT)), ("shop_limits", SHEET),
                          ("tolerance", dict(loops=[SPACER_LOOP])),
                          ("fastener_beam", dict(fasteners=[_fastener(target_kind="insert", through_parts_mm=[3])]))):
            report = json.loads(self.cli(0, tool, "--request", json.dumps(req), "--params", self.base, "--json"))
            self.assertTrue(report["gate_passed"])
            self.assertEqual(len(report["evaluated_checks"]), 1)
        args = ["bundle", "--input", "-", "--params", self.base, "--apply-params", self.target, "--out", self.out]
        request = _spacer_fastener_request(SPACER_LOOP)
        report = json.loads(self.cli(0, *args, "--json", stdin=json.dumps(request)))
        self.assertEqual(report, json.loads(self.out.read_text()))
        saved = self.target.read_bytes()
        self.assertEqual(validate_params_doc(json.loads(saved)), [])
        request.update(shop_limits=dict(SHEET, thickness_mm=1.7))
        self.cli(3, *args, stdin=json.dumps(request))
        self.assertEqual(saved, self.target.read_bytes())
        self.assertFalse(json.loads(self.out.read_text())["gate_passed"])
        self.cli(1, *args[:-1], self.target, stdin=json.dumps(request))
        self.assertEqual(saved, self.target.read_bytes())

    def test_tc24_import_and_registry_without_site_packages(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from mnx_core import synth; assert 'mnx_pro' not in sys.modules; "
                "from mnx_pro import register_pro_synth_solvers; "
                "assert len(register_pro_synth_solvers()) == 3; "
                "assert set(synth.PRO_SYNTH_TOOLS) == {s.tool_id for s in synth.list_synth_solvers('pro')}")
        subprocess.run([sys.executable, "-I", "-S", "-c", code, str(PLUGIN_PYTHON_DIR)], check=True)

    def test_review_output_paths_cannot_contain_each_other(self):
        for target, out in ((self.target, self.target / "report.json"), (self.out / "params.json", self.out)):
            self.cli(1, "shop_limits", "--request", json.dumps(dict(SHEET, thickness_mm=1.7)),
                     "--params", self.base, "--apply-params", target, "--out", out)
            self.assertFalse(self.target.exists())
            self.assertFalse(self.out.exists())

    def test_review_invalid_home_path(self):
        self.cli(1, "drive", "--request", json.dumps(ROTARY), "--out", "~mnx_invalid_test_user_442/report.json")

    def test_tc22_bad_input(self):
        self.cli(2, "drive")
        self.cli(2, "drive", "--request", "{}", "--input", "-")
        self.cli(2, "drive", "--request", "{}", "--apply-params", self.target)
        self.cli(1, "drive", "--request", json.dumps(ROTARY), "--tier", "free")
        for raw in ('{"drive":{},"drive":{}}', '{"drive":{"x":NaN}}', '{"drive":{"x":Infinity}}',
                    '{"drive":{"x":1e999}}', 'null', '[]', '{'):
            self.cli(1, "bundle", "--tier", "free", "--request", raw)
        self.cli(1, "drive", "--request", json.dumps(ROTARY), "--out", "~/.monozukuri/result.json")
        self.assertFalse((self.root / ".monozukuri").exists())


if __name__ == "__main__":
    unittest.main()
