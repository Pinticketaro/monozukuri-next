#!/usr/bin/env python3
from __future__ import annotations

import copy
import csv
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"
LIBRARY_SCRIPT = REPO_ROOT / "plugins" / "monozukuri-next" / "skills" / "monozukuri-next-design" / "scripts" / "library.py"

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup, library_store
from mnx_core.params_dag import (
    CheckFinding,
    ParamsCycleError,
    ParamsEvalError,
    ParamsValidationError,
    VALID_UNITS,
    check_k7,
    diff_params_versions,
    evaluate_params,
    is_windows_reserved_stem,
    load_params_doc,
    sync_verified_with,
    validate_params_doc,
)
from mnx_core.safe_expr import (
    ExprEvalError,
    ExprSyntaxError,
    ExprTypeError,
    evaluate_expr,
    extract_expr_refs,
    validate_tables,
)

TOL = 1e-12


def _item(value: Optional[float] = None, expr: Optional[str] = None, **extra: object) -> Dict[str, object]:
    out: Dict[str, object] = {"unit": "mm", "basis": "test basis", "label": "Test item"}
    if expr is not None:
        out.update(expr=expr, status="calculated")
    else:
        out.update(value=value, status="standard")
    out.update(extra)
    return out


def _doc(
    params: Dict[str, object],
    *,
    fab: Optional[Dict[str, object]] = None,
    version: str = "v01",
    parents: Optional[List[str]] = None,
    stacks: Optional[List[object]] = None,
) -> Dict[str, object]:
    doc: Dict[str, object] = {
        "schema_version": 1,
        "version": version,
        "parents": list(parents or []),
        "fab": fab or {},
        "params": params,
    }
    if stacks is not None:
        doc["tolerance_stacks"] = stacks
    return doc


def _spec_example_doc() -> Dict[str, object]:
    return {
        "schema_version": 1,
        "version": "v01",
        "parents": [],
        "fab": {
            "clr_fit": {
                "value": 0.2,
                "unit": "mm",
                "status": "measured",
                "basis": "3-step fit coupon on Bambu P1S with PETG",
                "label": "Locating fit clearance",
                "label_ja": "位置決めはめあいクリアランス",
                "critical_fit": True,
                "tolerance": {"kind": "sym", "tol": 0.03},
                "source_ref": {
                    "library_kind": "machines",
                    "library_id": "bambu_p1s",
                    "citation": "coupons.csv#fit_m3_2026-12-01",
                    "recorded_at": "2026-12-01",
                },
            }
        },
        "params": {
            "body_d": {
                "value": 24.0,
                "unit": "mm",
                "status": "standard",
                "basis": "Enclosure outer depth reduced for compact desk footprint",
                "label": "Enclosure depth",
                "label_ja": "筐体奥行き",
                "tolerance": {"kind": "sym", "tol": 0.15},
            },
            "wall_t": {
                "value": 4.0,
                "unit": "mm",
                "status": "guideline",
                "basis": "Structural wall thickness for M3 insert boss",
                "label": "Wall thickness",
                "tolerance": {"kind": "asym", "lower": -0.05, "upper": 0.10},
            },
            "inner_d": {
                "expr": "body_d - 2 * wall_t",
                "unit": "mm",
                "status": "calculated",
                "basis": "Derived inner cavity depth",
                "label": "Inner cavity depth",
            },
            "screw_len": {
                "value": 12.0,
                "depends": ["body_d", "wall_t"],
                "verified_with": {"body_d": 24.0, "wall_t": 4.0},
                "unit": "mm",
                "status": "standard",
                "basis": "JIS B 1176 M3x12 selected so blind boss does not bottom out",
                "label": "Cover screw nominal length",
            },
        },
        "tolerance_stacks": [
            {
                "id": "cavity_fit_margin",
                "label": "PCB depth clearance inside cavity",
                "terms": [
                    {"param": "body_d", "sign": 1, "scale": 1.0},
                    {"param": "wall_t", "sign": -1, "scale": 2.0},
                ],
                "min_req": 15.5,
                "max_allow": 16.5,
                "basis": "Ensure 15.2 mm max PCB fits with >= 0.3 mm worst-case clearance",
            }
        ],
    }


def _write_json(directory: Path, name: str, doc: object) -> Path:
    path = directory / name
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class ParamsDagTests(unittest.TestCase):
    def _assert_error(self, doc: object, fragment: str, **kwargs: object) -> None:
        errors = validate_params_doc(doc, **kwargs)
        self.assertTrue(
            any(fragment in e for e in errors),
            msg=f"expected an error containing {fragment!r}, got {errors}",
        )

    def test_tc01_safe_expr_basic_degree_and_short_circuit(self) -> None:
        cases = [
            ("2 + 3 * 4 - 6 / 4", {}, 12.5),
            ("2 ** 10", {}, 1024.0),
            ("(-2) ** 3", {}, -8.0),
            ("7 // 2 + 7 % 3", {}, 4.0),
            ("round(3.14159, 2)", {}, 3.14),
            ("round(1234.5678, -2)", {}, 1200.0),
            ("sqrt(2) * sqrt(2)", {}, 2.0),
            ("pi", {}, math.pi),
            ("radians(180)", {}, math.pi),
            ("degrees(pi / 2)", {}, 90.0),
            ("sind(30)", {}, 0.5),
            ("cosd(60)", {}, 0.5),
            ("tand(45)", {}, 1.0),
            ("sind(90) + cosd(180)", {}, 0.0),
            ("hypot(3, 4)", {}, 5.0),
            ("atan2(1, 1)", {}, math.pi / 4),
            ("log(exp(2)) + log10(1000)", {}, 5.0),
            ("floor(-1.5) + ceil(1.2) + abs(-3)", {}, 3.0),
            ("min(3, 1, 2) + max(3, 1, 2)", {}, 4.0),
            ("body_d - 2 * wall_t", {"body_d": 24, "wall_t": 4.0}, 16.0),
        ]
        for expr, env, expected in cases:
            with self.subTest(expr=expr):
                result = evaluate_expr(expr, env)
                self.assertIs(type(result), float)
                self.assertLessEqual(abs(result - expected), TOL)
        guarded = [
            ("1 / x if x > 0 else 0", 0.0),
            ("1 if x > 0 and 10 / x > 1 else 2", 2.0),
            ("1 if x == 0 or 10 / x > 1 else 2", 1.0),
            ("1 if x > 0 < 1 / x else 2", 2.0),
            ("1 if not x > 0 else 2", 1.0),
        ]
        for expr, expected in guarded:
            with self.subTest(expr=expr):
                self.assertEqual(evaluate_expr(expr, {"x": 0}), expected)
        self.assertEqual(evaluate_expr("1 if 0 <= x <= 10 else 2", {"x": 5}), 1.0)

    def test_tc02_safe_expr_rejects_forbidden_syntax_and_type_spoofing(self) -> None:
        env = {"a": 1.0, "x": 2.0}
        forbidden = [
            "a.b",
            "a.real",
            "a[0]",
            "__import__('os').system('echo unsafe')",
            "_secret",
            "lambda: 1",
            "x > 1",
            "(1 < 2) + 1",
            "1.0 if x else 2.0",
            "True + 1",
            "1j",
            "'text'",
            "f'{x}'",
            "(y := 2)",
            "[1, 2]",
            "abs(x=1)",
            "max(*[1, 2])",
            "sqrt",
            "open('x')",
            "x if (1 if x > 0 else 0) else 2",
        ]
        for expr in forbidden:
            with self.subTest(expr=expr):
                with self.assertRaises((ExprSyntaxError, ExprTypeError)):
                    evaluate_expr(expr, env)
                with self.assertRaises(ExprSyntaxError):
                    extract_expr_refs(expr)
        with self.assertRaises(ExprTypeError):
            evaluate_expr("x + 1", {"x": True})
        with self.assertRaises(ExprTypeError):
            evaluate_expr("x + 1", {"x": "1.0"})
        self.assertEqual(extract_expr_refs("a + b * pi + sqrt(c)"), ({"a", "b", "c"}, set()))

    def test_tc03_safe_expr_blocks_dos_complex_overflow_and_domain_errors(self) -> None:
        eval_errors = [
            "9 ** 9 ** 9",
            "2 ** 101",
            "1" * 400,
            "exp(710)",
            "1e308 * 10",
            "1e400",
            "(-2.0) ** 2.5",
            "(-8) ** (1 / 3)",
            "1 / 0",
            "1 // 0",
            "1 % 0",
            "0.0 ** -1",
            "sqrt(-1)",
            "log(0)",
            "log10(-1)",
            "tand(90)",
            "tand(-270)",
            "tan(pi / 2)",
            "round(1.5, 13)",
            "round(1.5, 1.5)",
        ]
        for expr in eval_errors:
            with self.subTest(expr=expr[:40]):
                with self.assertRaises(ExprEvalError):
                    evaluate_expr(expr, {})
        self.assertEqual(evaluate_expr("2 ** 100", {}), 2.0 ** 100)
        syntax_errors = [
            "x" * 1025,
            "1" + " + 1" * 40,
            "-" * 40 + "1",
            "max(" + ", ".join(["1"] * 300) + ")",
        ]
        for expr in syntax_errors:
            with self.subTest(expr=expr[:40]):
                with self.assertRaises(ExprSyntaxError):
                    evaluate_expr(expr, {"x": 1.0})

    def test_tc04_tables_lookup_interp_and_params_ban(self) -> None:
        tables = {
            "m_pitch": {"kind": "exact", "entries": [[3, 0.5], [4, 0.7], [5, 0.8]]},
            "insert_hole": {"kind": "exact", "entries": [["m3", 4.0], ["m4", 5.6]]},
            "k_factor": {"kind": "linear_1d", "points": [[0.5, 0.33], [1.0, 0.38], [3.0, 0.44]]},
        }
        self.assertEqual(validate_tables(tables), [])
        self.assertEqual(evaluate_expr("lookup('m_pitch', 4)", {}, tables=tables), 0.7)
        self.assertEqual(evaluate_expr("lookup('m_pitch', 4 + 1e-10)", {}, tables=tables), 0.7)
        self.assertEqual(evaluate_expr("lookup('insert_hole', 'm4')", {}, tables=tables), 5.6)
        for expr in ("lookup('m_pitch', 6)", "lookup('insert_hole', 'm5')", "lookup('m_pitch', 'm3')"):
            with self.subTest(expr=expr):
                with self.assertRaises(ExprEvalError):
                    evaluate_expr(expr, {}, tables=tables)
        near_duplicate = {"d": {"kind": "exact", "entries": [[1.0, 1.0], [1.0 + 5e-10, 2.0]]}}
        self.assertTrue(any("closer than" in e for e in validate_tables(near_duplicate)))
        with self.assertRaises(ExprSyntaxError):
            evaluate_expr("lookup('d', 1)", {}, tables=near_duplicate)
        self.assertTrue(validate_tables({"b": {"kind": "exact", "entries": [[True, 1.0]]}}))
        self.assertTrue(validate_tables({"q": {"kind": "linear_1d", "points": [[0, 0], [0, 1]]}}))

        interp_cases = [(0.75, 0.355), (2.0, 0.41), (0.5, 0.33), (3.0, 0.44), (3.0 + 5e-13, 0.44)]
        for x, expected in interp_cases:
            with self.subTest(x=x):
                result = evaluate_expr("interp('k_factor', x)", {"x": x}, tables=tables)
                self.assertLessEqual(abs(result - expected), TOL)
        for x in (0.49, 3.01):
            with self.subTest(x=x):
                with self.assertRaises(ExprEvalError):
                    evaluate_expr("interp('k_factor', x)", {"x": x}, tables=tables)

        hits: set = set()
        evaluate_expr(
            "lookup('m_pitch', 3) if x > 0 else interp('k_factor', 1.0)", {"x": 1.0}, tables=tables, table_hits=hits
        )
        self.assertEqual(hits, {"m_pitch"})
        self.assertEqual(
            extract_expr_refs("lookup('m_pitch', d) + interp('k_factor', t)", allow_tables=True),
            ({"d", "t"}, {"m_pitch", "k_factor"}),
        )

        with self.assertRaises(ExprSyntaxError):
            evaluate_expr("lookup('m_pitch', 4)", {})
        with self.assertRaises(ExprSyntaxError):
            extract_expr_refs("interp('k_factor', 1.0)")
        doc = _doc({"d": _item(3.0), "p": _item(expr="lookup('m_pitch', d)")})
        self._assert_error(doc, "lookup() is not allowed")

    def test_tc05_valid_document_and_read_only_namespace(self) -> None:
        doc = _spec_example_doc()
        self.assertEqual(validate_params_doc(doc), [])
        prm = evaluate_params(doc)
        self.assertEqual(prm.version, "v01")
        self.assertEqual(prm.P.body_d, 24.0)
        self.assertEqual(prm.P.inner_d, 16.0)
        self.assertEqual(prm.P.clr_fit, 0.2)
        self.assertEqual(prm.P.screw_len, 12.0)
        self.assertEqual(prm.P["wall_t"], 4.0)
        self.assertEqual(set(prm.P), {"clr_fit", "body_d", "wall_t", "inner_d", "screw_len"})
        with self.assertRaises(TypeError):
            prm.P.x = 1
        with self.assertRaises(TypeError):
            prm.P.body_d = 1.0
        with self.assertRaises(TypeError):
            del prm.P.body_d
        with self.assertRaises(AttributeError):
            _ = prm.P.not_defined
        with self.assertRaises(TypeError):
            prm.values["body_d"] = 1.0
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "v01.json", doc)
            self.assertEqual(load_params_doc(path), doc)

    def test_tc06_rejects_bad_keys_references_exclusivity_status_and_bools(self) -> None:
        base = _spec_example_doc()

        def variant(mutate) -> Dict[str, object]:
            doc = copy.deepcopy(base)
            mutate(doc)
            return doc

        checks = [
            (lambda d: d.update(extra=1), "unknown keys ['extra']"),
            (lambda d: d["params"]["body_d"].update(color="red"), "params.body_d: unknown key 'color'"),
            (lambda d: d["params"].update(clr_fit=_item(0.1)), "keys defined in both sections ['clr_fit']"),
            (lambda d: d["params"].update(Body_d=_item(1.0)), "params.Body_d: key must match"),
            (lambda d: d["params"].update({"class": _item(1.0)}), "params.class: key is reserved"),
            (lambda d: d["params"].update(pi=_item(1.0)), "params.pi: key is reserved"),
            (lambda d: d["params"].update(sqrt=_item(1.0)), "params.sqrt: key is reserved"),
            (lambda d: d["params"].update(lookup=_item(1.0)), "params.lookup: key is reserved"),
            (lambda d: d["params"]["body_d"].update(expr="wall_t * 6"), "'value' and 'expr' are mutually exclusive"),
            (lambda d: d["params"]["body_d"].pop("value"), "needs either 'value' or 'expr'"),
            (lambda d: d["params"]["inner_d"].update(expr="body_d - 2 * wal_t"), "undefined names ['wal_t']"),
            (lambda d: d["params"]["inner_d"].update(expr="body_d -"), "params.inner_d.expr: cannot parse"),
            (lambda d: d["params"]["inner_d"].update(depends=["body_d"]), "'depends' is not allowed on an expr item"),
            (lambda d: d["params"]["body_d"].update(status="rule_of_thumb"), "use 'initial' or 'guideline'"),
            (lambda d: d["params"]["inner_d"].update(status="standard"), "params.inner_d.status"),
            (lambda d: d["fab"]["clr_fit"].update(status="calculated"), "fab.clr_fit.status"),
            (lambda d: d["fab"]["clr_fit"].pop("source_ref"), "'source_ref' is required"),
            (lambda d: d["fab"]["clr_fit"].update(expr="1 + 1"), "'expr' is not allowed on a fab item"),
            (lambda d: d["params"]["body_d"].update(value=True), "params.body_d.value: must be a finite number"),
            (lambda d: d["params"]["body_d"].update(critical_fit=1), "critical_fit: must be true or false"),
            (lambda d: d.update(schema_version=True), "schema_version"),
            (lambda d: d["params"]["body_d"].update(unit="inch"), "params.body_d.unit"),
            (lambda d: d["params"]["body_d"].pop("basis"), "params.body_d: 'basis' is required"),
            (lambda d: d["params"]["screw_len"].pop("verified_with"), "verified_with: required"),
            (lambda d: d["params"]["screw_len"]["verified_with"].pop("wall_t"), "keys must equal 'depends'"),
            (lambda d: d["params"]["screw_len"]["verified_with"].update(wall_t=False), "must be finite numbers"),
            (lambda d: d["params"]["body_d"].update(verified_with={}), "only allowed together with"),
            (lambda d: d["params"]["screw_len"].update(depends=["body_d", "nope"],
                                                        verified_with={"body_d": 24.0, "nope": 1.0}),
             "depends: undefined names ['nope']"),
            (lambda d: d["params"]["inner_d"].update(tolerance={"kind": "bounds", "min": 0, "max": 1}),
             "'bounds' is only allowed on fixed values"),
            (lambda d: d.update(params={}), "params: needs at least 1 item"),
        ]
        for mutate, fragment in checks:
            with self.subTest(fragment=fragment):
                self._assert_error(variant(mutate), fragment)
        self.assertIn("rule_of_thumb", "|".join(validate_params_doc(variant(
            lambda d: d["params"]["body_d"].update(status="rule_of_thumb")))))

    def test_tc07_version_slugs_windows_reserved_and_parents(self) -> None:
        for version, parents in (("v01", []), ("v02a", ["v01"]), ("v02-thin", ["v01"]), ("v123_x", ["v02a"])):
            with self.subTest(version=version):
                self.assertEqual(validate_params_doc(_doc({"a": _item(1.0)}, version=version, parents=parents)), [])
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "v02-thin.json", _doc({"a": _item(1.0)}, version="v02-thin", parents=["v01"]))
            self.assertEqual(load_params_doc(path)["version"], "v02-thin")
            mismatch = _write_json(Path(tmp), "v02.json", _doc({"a": _item(1.0)}, version="v03"))
            with self.assertRaises(ParamsValidationError) as ctx:
                load_params_doc(mismatch)
            self.assertTrue(any("file name stem" in e for e in ctx.exception.errors))
            dup = Path(tmp) / "v04.json"
            dup.write_text('{"version": "v04", "version": "v04"}', encoding="utf-8")
            with self.assertRaises(ParamsValidationError):
                load_params_doc(dup)
            nan_doc = Path(tmp) / "v05.json"
            nan_doc.write_text(json.dumps(_doc({"a": _item(1.0)}, version="v05")).replace("1.0", "NaN"),
                               encoding="utf-8")
            with self.assertRaises(ParamsValidationError):
                load_params_doc(nan_doc)
        bad_versions = ["V01", "v1", "v01テスト", "v01 thin", "v01.json", "x01", "v" + "0" * 4 + "a" * 30]
        for version in bad_versions:
            with self.subTest(version=version):
                self._assert_error(_doc({"a": _item(1.0)}, version=version), "version:")
        self._assert_error(_doc({"a": _item(1.0)}, version="v01", parents=["v01"]), "its own parent")
        self._assert_error(_doc({"a": _item(1.0)}, version="v02", parents=["v01a", "v01b"]), "at most 1 parent")
        self._assert_error(_doc({"a": _item(1.0)}, version="v02", parents=["V01"]), "parents:")
        self._assert_error(_doc({"a": _item(1.0)}, version="v02"), "file name stem", expected_version="v03")
        for stem in ("con", "AUX", "Nul", "com1", "lpt9"):
            self.assertTrue(is_windows_reserved_stem(stem))
        for stem in ("v01", "com10", "console"):
            self.assertFalse(is_windows_reserved_stem(stem))

    def test_tc08_diamond_order_and_uncertainty_propagation(self) -> None:
        params = {
            "d": _item(expr="b + c", critical_fit=True),
            "c": _item(expr="a + 1"),
            "b": _item(expr="a * 2"),
            "a": _item(5.0, status="initial"),
            "e": _item(9.0, depends=["b"], verified_with={"b": 10.0}),
            "z": _item(1.0, critical_fit=True),
        }
        prm = evaluate_params(_doc(params))
        reordered = evaluate_params(_doc(dict(reversed(list(params.items())))))
        self.assertEqual(prm.P.d, 16.0)
        self.assertEqual(prm.order, reordered.order)
        self.assertEqual(prm.order, ("a", "b", "c", "d", "e", "z"))
        self.assertEqual(prm.uncertain_ancestors["d"], ("a",))
        self.assertEqual(prm.uncertain_ancestors["e"], ("a",))
        self.assertEqual(prm.uncertain_ancestors["a"], ("a",))
        self.assertEqual(prm.uncertain_ancestors["z"], ())
        self.assertEqual(prm.unverified_critical_fits, ("d",))
        settled = copy.deepcopy(params)
        settled["a"]["status"] = "measured"
        self.assertEqual(evaluate_params(_doc(settled)).unverified_critical_fits, ())
        with self.assertRaises(ParamsEvalError):
            evaluate_params(_doc({"a": _item(0.0), "b": _item(expr="1 / a")}))

    def test_tc09_worst_case_tolerance_stacks(self) -> None:
        params = {
            "body_d": _item(24.0, tolerance={"kind": "sym", "tol": 0.15}),
            "wall_t": _item(4.0, tolerance={"kind": "asym", "lower": -0.05, "upper": 0.10}),
            "shaft_d": _item(8.0, tolerance={"kind": "asym", "lower": -0.014, "upper": -0.005, "code": "g6"}),
            "bore_d": _item(8.0, tolerance={"kind": "bounds", "min": 8.0, "max": 8.015}),
            "spacer_t": _item(expr="body_d - 2 * wall_t - 1", tolerance={"kind": "sym", "tol": 0.05}),
            "nominal": _item(3.0),
        }
        stacks = [
            {"id": "cavity", "label": "Cavity", "basis": "b", "min_req": 15.5, "max_allow": 16.5,
             "terms": [{"param": "body_d", "sign": 1, "scale": 1.0}, {"param": "wall_t", "sign": -1, "scale": 2.0}]},
            {"id": "shaft_fit", "label": "Fit", "basis": "b", "min_req": 0.004, "max_allow": None,
             "terms": [{"param": "bore_d", "sign": 1}, {"param": "shaft_d", "sign": -1}]},
            {"id": "shaft_fit_tight", "label": "Fit", "basis": "b", "min_req": 0.006,
             "terms": [{"param": "bore_d", "sign": 1}, {"param": "shaft_d", "sign": -1}]},
            {"id": "spacer", "label": "Spacer", "basis": "b", "max_allow": 15.1,
             "terms": [{"param": "spacer_t", "sign": 1}, {"param": "nominal", "sign": 1, "scale": 0.0001}]},
        ]
        doc = _doc(params, stacks=stacks)
        self.assertEqual(validate_params_doc(doc), [])
        results = {r.id: r for r in evaluate_params(doc).tolerance_stacks}
        expected = {
            "cavity": (15.65, 16.25, True),
            "shaft_fit": (0.005, 0.029, True),
            "shaft_fit_tight": (0.005, 0.029, False),
            "spacer": (14.95 + 0.0003, 15.05 + 0.0003, True),
        }
        for sid, (g_min, g_max, passed) in expected.items():
            with self.subTest(stack=sid):
                self.assertLessEqual(abs(results[sid].g_min - g_min), TOL)
                self.assertLessEqual(abs(results[sid].g_max - g_max), TOL)
                self.assertIs(results[sid].passed, passed)

        def with_stack(stack: Dict[str, object]) -> Dict[str, object]:
            return _doc(copy.deepcopy(params), stacks=[stack])

        base_stack = {"id": "s", "label": "S", "basis": "b", "min_req": 0.0}
        self._assert_error(with_stack(dict(base_stack, terms=[{"param": "body_d", "sign": 1},
                                                               {"param": "body_d", "sign": -1}])),
                           "appears twice")
        doc_untoleranced_expr = _doc(dict(copy.deepcopy(params), inner=_item(expr="body_d - 1")),
                                     stacks=[dict(base_stack, terms=[{"param": "inner", "sign": 1}])])
        self._assert_error(doc_untoleranced_expr, "has no own tolerance")
        self._assert_error(with_stack(dict(base_stack, terms=[{"param": "nominal", "sign": 1}])),
                           "no term has a tolerance")
        self._assert_error(with_stack(dict(base_stack, terms=[{"param": "body_d", "sign": True}])), "sign")
        self._assert_error(with_stack(dict(base_stack, terms=[{"param": "body_d", "sign": 1, "scale": 0}])),
                           "scale")
        self._assert_error(with_stack(dict(base_stack, max_allow=-1.0, terms=[{"param": "body_d", "sign": 1}])),
                           "min_req must be <= max_allow")
        no_bounds = {"id": "s", "label": "S", "basis": "b", "terms": [{"param": "body_d", "sign": 1}]}
        self._assert_error(with_stack(no_bounds), "at least one of min_req / max_allow")

    def test_tc10_k7_cycle_is_reported_without_raising(self) -> None:
        self_loop = _doc({"a": _item(expr="a + 1")})
        findings = check_k7(self_loop)
        self.assertEqual([f.id for f in findings], ["K7-cycle"])
        self.assertEqual(findings[0].measured["cycle_path"], ["a", "a"])
        with self.assertRaises(ParamsCycleError) as ctx:
            evaluate_params(self_loop)
        self.assertEqual(ctx.exception.cycle_path, ("a", "a"))

        params = {
            "c": _item(expr="b + 1"),
            "a": _item(expr="c + 1"),
            "b": _item(expr="a + 1"),
            "r": _item(10.0),
            "s": _item(5.0, depends=["r"], verified_with={"r": 9.0}),
        }
        for ordering in (params, dict(reversed(list(params.items())))):
            findings = check_k7(_doc(ordering))
            by_id = {f.id: f for f in findings}
            self.assertEqual(sorted(by_id), ["K7-cycle", "K7-stale"])
            cycle = by_id["K7-cycle"]
            self.assertEqual(cycle.measured["cycle_path"], ["a", "b", "c", "a"])
            self.assertEqual(cycle.severity, "blocker")
            self.assertIsNone(cycle.location_mm)
            self.assertEqual(by_id["K7-stale"].parts, ("param:s",))
            self.assertEqual(by_id["K7-stale"].severity, "blocker")
            payload = json.loads(json.dumps([f.to_dict() for f in findings]))
            self.assertIsNone(payload[0]["location_mm"])

        two_cycles = _doc({
            "a": _item(expr="b + c"),
            "b": _item(expr="a + 1"),
            "c": _item(expr="b * 2"),
        })
        self.assertEqual(check_k7(two_cycles)[0].measured["cycle_path"], ["a", "b", "a"])

        downstream = _doc({
            "a": _item(expr="b + 1"),
            "b": _item(expr="a + 1"),
            "k": _item(3.0, depends=["a"], verified_with={"a": 1.0}),
        })
        stale = [f for f in check_k7(downstream) if f.id == "K7-stale"]
        self.assertEqual([(f.parts, f.severity) for f in stale], [(("param:k",), "unverified")])

    def test_tc11_k7_stale_prior_defect_14_rounding_and_sync(self) -> None:
        v01 = _doc({
            "body_d": _item(30.0),
            "screw_len": _item(16.0, depends=["body_d"], verified_with={"body_d": 30.0}),
        })
        v02 = copy.deepcopy(v01)
        v02["version"] = "v02"
        v02["parents"] = ["v01"]
        v02["params"]["body_d"]["value"] = 24.0
        with tempfile.TemporaryDirectory() as tmp:
            v01_loaded = load_params_doc(_write_json(Path(tmp), "v01.json", v01))
            v02_loaded = load_params_doc(_write_json(Path(tmp), "v02.json", v02))
        self.assertEqual(check_k7(v01_loaded), [])
        for parent in (None, v01_loaded):
            with self.subTest(parent=parent is not None):
                stale = [f for f in check_k7(v02_loaded, parent) if f.id == "K7-stale"]
                self.assertEqual(len(stale), 1)
                self.assertEqual(stale[0].severity, "blocker")
                self.assertEqual(stale[0].parts, ("param:screw_len",))
                self.assertEqual(
                    stale[0].measured["verified_with_mismatches"],
                    [{"upstream": "body_d", "verified_with": 30.0, "current": 24.0}],
                )

        synced = sync_verified_with(v02_loaded)
        self.assertEqual(v02_loaded["params"]["screw_len"]["verified_with"], {"body_d": 30.0})
        self.assertEqual(synced["params"]["screw_len"]["verified_with"], {"body_d": 24.0})
        self.assertEqual(check_k7(synced, v01_loaded), [])

        def belt_doc(recorded: float, radius: float = 5.0) -> Dict[str, object]:
            return _doc({
                "r": _item(radius),
                "circ": _item(expr="2 * pi * r"),
                "belt": _item(32.0, depends=["circ"], verified_with={"circ": recorded}),
            })

        for recorded in (31.41593, 31.415927, 31.4159):
            with self.subTest(recorded=recorded):
                self.assertEqual(check_k7(belt_doc(recorded)), [])
        self.assertEqual([f.id for f in check_k7(belt_doc(31.4169))], ["K7-stale"])
        self.assertEqual([f.id for f in check_k7(belt_doc(31.41593, radius=5.001))], ["K7-stale"])
        synced_belt = sync_verified_with(belt_doc(30.0))
        self.assertEqual(synced_belt["params"]["belt"]["verified_with"], {"circ": round(10 * math.pi, 9)})
        self.assertEqual(check_k7(synced_belt), [])

    def test_tc12_k7_stale_parent_comparison_and_decoupling(self) -> None:
        v01 = _doc({
            "body_d": _item(30.0),
            "m": _item(expr="body_d - 8"),
            "k": _item(expr="m * 2", basis="Derived from m"),
        })
        self.assertEqual(evaluate_params(v01).P.k, 44.0)

        def v02_with(k_item: Dict[str, object]) -> Dict[str, object]:
            return _doc({"body_d": _item(24.0), "k": k_item}, version="v02", parents=["v01"])

        frozen = v02_with(_item(44.0, basis="Derived from m"))
        findings = check_k7(frozen, v01)
        self.assertEqual([(f.id, f.severity) for f in findings], [("K7-stale", "blocker")])
        dropped = findings[0].measured["dropped_ancestors"]
        self.assertEqual([d["upstream"] for d in dropped], ["body_d"])

        decoupled = v02_with(_item(44.0, decoupled_from=["body_d"],
                                   basis="Fixed at 44 mm: the mating bracket is now a purchased part"))
        self.assertEqual(check_k7(decoupled, v01), [])

        claim_only = v02_with(_item(44.0, decoupled_from=["body_d"], basis="Derived from m"))
        self.assertEqual([f.id for f in check_k7(claim_only, v01)], ["K7-stale"])

        changed_value = v02_with(_item(32.0, basis="Derived from m"))
        self.assertEqual(check_k7(changed_value, v01), [])

    def test_tc13_k7_parent_declaration_consistency(self) -> None:
        v02 = _doc({"a": _item(1.0)}, version="v02", parents=["v01"])
        first = check_k7(v02)
        self.assertEqual([(f.id, f.severity) for f in first], [("K7-parent", "unverified")])
        second = check_k7(v02, None, require_parent_when_declared=True)
        self.assertEqual([(f.id, f.severity) for f in second], [("K7-parent", "blocker")])
        wrong = check_k7(v02, _doc({"a": _item(1.0)}, version="v99"))
        self.assertEqual([(f.id, f.severity) for f in wrong], [("K7-parent", "blocker")])
        broken = check_k7(v02, {"version": "v01", "params": "broken"})
        self.assertEqual([(f.id, f.severity) for f in broken], [("K7-parent", "blocker")])
        self.assertTrue(broken[0].measured["parent_errors"])
        undeclared = check_k7(_doc({"a": _item(1.0)}, version="v02"), _doc({"a": _item(1.0)}))
        self.assertEqual([(f.id, f.severity) for f in undeclared], [("K7-parent", "blocker")])
        self.assertEqual(check_k7(v02, _doc({"a": _item(1.0)}, version="v01")), [])

    def test_tc14_version_diff_and_downstream_impact(self) -> None:
        params_v01 = {
            "body_d": _item(30.0),
            "wall_t": _item(4.0),
            "inner_d": _item(expr="body_d - 2 * wall_t"),
            "pcb_gap": _item(expr="inner_d - 15"),
            "post_h": _item(expr="pcb_gap + 1"),
            "lid_t": _item(2.0, depends=["inner_d"], verified_with={"inner_d": 22.0}),
            "unrelated": _item(10.0),
            "unrelated2": _item(expr="unrelated * 2"),
            "old_param": _item(1.0),
        }
        v01 = _doc(params_v01)
        params_v02 = copy.deepcopy(params_v01)
        params_v02["body_d"]["value"] = 24.0
        params_v02["unrelated"]["status"] = "measured"
        del params_v02["old_param"]
        params_v02["new_param"] = _item(5.0)
        v02 = _doc(params_v02, version="v02", parents=["v01"])
        diff = diff_params_versions(v01, v02)
        self.assertEqual((diff.old_version, diff.new_version), ("v01", "v02"))
        self.assertEqual(diff.added, ("new_param",))
        self.assertEqual(diff.removed, ("old_param",))
        self.assertEqual(
            {k: dict(v) for k, v in diff.changed.items()},
            {"body_d": {"value": (30.0, 24.0)}, "unrelated": {"status": ("standard", "measured")}},
        )
        self.assertEqual(
            dict(diff.impacted_downstream),
            {
                "inner_d": ("body_d", "inner_d"),
                "lid_t": ("body_d", "inner_d", "lid_t"),
                "pcb_gap": ("body_d", "inner_d", "pcb_gap"),
                "post_h": ("body_d", "inner_d", "pcb_gap", "post_h"),
                "unrelated2": ("unrelated", "unrelated2"),
            },
        )
        with self.assertRaises(ParamsValidationError):
            diff_params_versions(v01, {"version": "v02"})

    def test_units_and_finding_contract(self) -> None:
        self.assertEqual(len(VALID_UNITS), 30)
        self.assertIn("N_mm", VALID_UNITS)
        self.assertIn("N_per_mm", VALID_UNITS)
        finding = CheckFinding(id="K7-cycle", severity="blocker", parts=(), measured={}, rule={},
                               suggested_action="x")
        self.assertIsNone(finding.to_dict()["location_mm"])

    def test_review_repro_unhashable_json_values_return_errors(self) -> None:
        base = _spec_example_doc()
        mutations = [
            (lambda d: d["params"]["body_d"].update(unit=["mm"]), "params.body_d.unit"),
            (lambda d: d["params"]["body_d"].update(status=["standard"]), "params.body_d.status"),
            (lambda d: d["fab"]["clr_fit"].update(status={"x": 1}), "fab.clr_fit.status"),
            (lambda d: d["fab"]["clr_fit"]["source_ref"].update(library_kind=["machines"]),
             "source_ref.library_kind"),
            (lambda d: d["params"]["wall_t"]["tolerance"].update(kind=["sym"]), "params.wall_t.tolerance.kind"),
        ]
        for mutate, fragment in mutations:
            doc = copy.deepcopy(base)
            mutate(doc)
            with self.subTest(fragment=fragment):
                self._assert_error(doc, fragment)
        self.assertTrue(validate_tables({"t": {"kind": []}}))
        self.assertTrue(validate_tables({"t": {"kind": {"a": 1}}}))

    def test_review_repro_fab_move_does_not_hide_dropped_dependency(self) -> None:
        v01 = _doc({
            "body_d": _item(30.0),
            "m": _item(expr="body_d - 8"),
            "k": _item(expr="m * 2"),
        })
        moved = _doc({"body_d": _item(24.0)}, fab={"k": _item(44.0, status="initial")},
                     version="v02", parents=["v01"])
        findings = check_k7(moved, v01)
        self.assertEqual([(f.id, f.severity, f.parts) for f in findings],
                         [("K7-stale", "blocker", ("param:k",))])
        remeasured = _doc({"body_d": _item(24.0)}, fab={"k": _item(32.0, status="initial")},
                          version="v02", parents=["v01"])
        self.assertEqual(check_k7(remeasured, v01), [])

    def test_review_repro_deeply_nested_json_is_a_validation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v01.json"
            path.write_text("[" * 100000, encoding="utf-8")
            with self.assertRaises(ParamsValidationError):
                load_params_doc(path)

    def test_review_repro_table_names_reject_reserved_identifiers(self) -> None:
        for name in ("pi", "lookup", "sqrt", "class"):
            with self.subTest(name=name):
                errors = validate_tables({name: {"kind": "exact", "entries": [["a", 1.0]]}})
                self.assertTrue(any("reserved" in e for e in errors), errors)

    def test_review_repro_size_limit_boundaries(self) -> None:
        self.assertEqual(evaluate_expr("x" * 1024, {"x" * 1024: 2.0}), 2.0)
        with self.assertRaises(ExprSyntaxError):
            evaluate_expr("x" * 1025, {"x" * 1025: 2.0})
        self.assertEqual(evaluate_expr("-" * 31 + "1", {}), -1.0)
        with self.assertRaises(ExprSyntaxError):
            evaluate_expr("-" * 32 + "1", {})
        self.assertEqual(evaluate_expr("max(" + ", ".join(["1"] * 254) + ")", {}), 1.0)
        with self.assertRaises(ExprSyntaxError):
            evaluate_expr("max(" + ", ".join(["1"] * 255) + ")", {})

    def test_review_repro_source_ref_value_types(self) -> None:
        base = _spec_example_doc()
        cases = [
            ({"library_kind": "tools"}, "source_ref.library_kind"),
            ({"library_id": "Bad ID"}, "source_ref.library_id"),
            ({"library_id": "aux"}, "source_ref.library_id"),
            ({"recorded_at": "2026-02-30"}, "source_ref.recorded_at"),
            ({"recorded_at": "2026/12/01"}, "source_ref.recorded_at"),
            ({"sample_count": 0}, "source_ref.sample_count"),
            ({"sample_count": True}, "source_ref.sample_count"),
            ({"citation": ""}, "source_ref.citation"),
            ({"version_or_year": False}, "source_ref.version_or_year"),
            ({"unknown": "x"}, "unknown keys ['unknown']"),
        ]
        for patch, fragment in cases:
            doc = copy.deepcopy(base)
            doc["fab"]["clr_fit"]["source_ref"].update(patch)
            with self.subTest(patch=patch):
                self._assert_error(doc, fragment)
        ok = copy.deepcopy(base)
        ok["fab"]["clr_fit"]["source_ref"].update(version_or_year=2024, sample_count=3)
        self.assertEqual(validate_params_doc(ok), [])

    def test_review_repro_eval_error_downstream_is_unverified(self) -> None:
        doc = _doc({
            "a": _item(0.0),
            "b": _item(expr="1 / a"),
            "k": _item(3.0, depends=["b"], verified_with={"b": 1.0}),
        })
        findings = check_k7(doc)
        self.assertEqual([(f.id, f.severity, f.parts) for f in findings],
                         [("K7-stale", "unverified", ("param:k",))])
        self.assertIn("b", findings[0].measured["unavailable_upstream"])

    def test_review_repro_stack_scale_default_and_required_text(self) -> None:
        params = {
            "body_d": _item(24.0, tolerance={"kind": "sym", "tol": 0.15}),
            "wall_t": _item(4.0),
        }
        stack = {"id": "s", "label": "S", "basis": "b", "min_req": 0.0,
                 "terms": [{"param": "body_d", "sign": 1}, {"param": "wall_t", "sign": -1}]}
        result = evaluate_params(_doc(params, stacks=[stack])).tolerance_stacks[0]
        self.assertEqual([t[2] for t in result.terms], [1.0, 1.0])
        self.assertLessEqual(abs(result.g_min - 19.85), TOL)
        for key in ("label", "basis", "id", "terms"):
            broken = dict(stack)
            del broken[key]
            with self.subTest(missing=key):
                self._assert_error(_doc(copy.deepcopy(params), stacks=[broken]), f"missing keys ['{key}']")


NOW = "2026-12-08T09:00:00Z"
COUPON_HEADER = ",".join(library_store.COUPON_CSV_HEADERS)


def _src(**extra: object) -> Dict[str, object]:
    out: Dict[str, object] = {"citation": "Vendor datasheet, Table 2", "accessed_or_measured_date": "2026-12-01"}
    out.update(extra)
    return out


def _meta(**extra: object) -> Dict[str, object]:
    out: Dict[str, object] = {
        "measured_date": "2026-12-01",
        "instrument": "Digital caliper 0.01 mm",
        "sample_count": 3,
        "conditions": "PETG, 0.2 mm layer, 23 C",
        "samples": [0.19, 0.2, 0.21],
        "coupon_id": "fit_m3_2026-12-01",
    }
    out.update(extra)
    return out


def _record(kind: str, rid: str, status: str, **extra: object) -> Dict[str, object]:
    out: Dict[str, object] = {
        "schema_version": 1,
        "id": rid,
        "kind": kind,
        "name": f"Test {rid}",
        "status": status,
        "source": _src(version_or_year="2024") if status == "supplier" else _src(),
        "updated_at": NOW,
    }
    if status == "measured":
        out["measurement_meta"] = _meta()
    out.update(extra)
    return out


def _fdm_machine() -> Dict[str, object]:
    return _record(
        "machines", "bambu_p1s", "supplier",
        process="fdm",
        envelope_mm={"x": 256.0, "y": 256.0, "z": 256.0},
        specs={
            "nozzle_d": {"value": 0.4, "unit": "mm", "label": "Nozzle diameter"},
            "clr_fit": {
                "value": 0.2, "unit": "mm", "status": "measured", "label": "Locating fit clearance",
                "label_ja": "位置決めはめあいクリアランス", "tolerance": {"kind": "sym", "tol": 0.03},
                "source": _src(citation="coupons.csv#fit_m3_2026-12-01"), "measurement_meta": _meta(),
            },
        },
        settings={"slicer": "Bambu Studio 1.10"},
    )


def _laser_machine() -> Dict[str, object]:
    return _record(
        "machines", "xtool_s1", "measured",
        process="laser",
        envelope_mm={"x": 498.0, "y": 319.0, "z": None},
        specs={"kerf": {"value": 0.15, "unit": "mm", "label": "Kerf width"}},
        settings={"kerf_mode": "precompensated"},
    )


def _material() -> Dict[str, object]:
    return _record(
        "materials", "petg_generic", "supplier",
        category="thermoplastic",
        processes=["fdm"],
        laser_safe=None,
        hazard_note=None,
        specs={
            "density": {"value": 1.27, "unit": "g_per_cm3"},
            "clr_fit": {"value": 0.25, "unit": "mm", "status": "guideline", "label": "Generic PETG clearance"},
            "min_wall": {"value": 1.2, "unit": "mm", "status": "standard"},
        },
    )


def _part() -> Dict[str, object]:
    return _record(
        "parts", "usb_c_receptacle", "supplier",
        category="connector",
        part_number="GCT USB4105-GF-A",
        max_dims_mm={"x": 8.94, "y": 7.35, "z": 3.31},
        specs={"spring_rate": {"value": 1.5, "unit": "N_per_mm", "label": "Latch spring rate"}},
        joints=[{"id": "mount", "kind": "rigid", "origin_mm": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0],
                 "limits": None, "drive_lock": None}],
        keepouts=[
            {"id": "body", "kind": "cots_max", "shape": "box", "origin_mm": [0.0, 0.0, 0.0],
             "size_mm": [8.94, 7.35, 3.31]},
            {"id": "plug", "kind": "io_plug", "shape": "box", "origin_mm": [0.0, -15.0, 0.0],
             "size_mm": [12.4, 15.0, 6.5], "direction": [0.0, -1.0, 0.0]},
            {"id": "cable", "kind": "wire_bend", "shape": "cylinder", "origin_mm": [0.0, -30.0, 0.0],
             "diameter_mm": 4.0, "length_mm": 20.0, "axis": [0.0, -0.6, 0.8]},
        ],
    )


def _supplier() -> Dict[str, object]:
    return _record(
        "suppliers", "jlccnc", "standard",
        processes=["cnc_mill", "sheet_metal"],
        envelope_max_mm={"cnc_mill": {"x": 400.0, "y": 300.0, "z": 150.0},
                         "sheet_metal": {"x": 600.0, "y": 600.0, "z": None}},
        specs={
            "k_factor": {"value": 0.44, "unit": "ratio", "label": "Bend K factor"},
            "clr_fit": {"value": 0.1, "unit": "mm", "status": "guideline"},
            "min_wall": {"value": 0.8, "unit": "mm"},
        },
        rules={"min_hole_d": {"value": 1.0, "unit": "mm", "comparator": ">=", "severity": "blocker",
                              "description": "Smallest drill", "process": "cnc_mill", "material_category": "aluminum"}},
    )


def _coupon_line(coupon_id: str, target_kind: str, target_id: str, param_key: str, samples: List[str],
                 adopted: str, measured_date: str, unit: str = "mm") -> str:
    cells = [coupon_id, target_kind, target_id, param_key, unit] + samples + [
        adopted, "Digital caliper 0.01 mm", "Plywood 3 mm, air assist on", measured_date]
    buf = io.StringIO()
    csv.writer(buf, lineterminator="").writerow(cells)
    return buf.getvalue()


class LibraryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.mnx_home = self.home / ".monozukuri-next"
        self.library = self.mnx_home / "library"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cli(self, *args: str, extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MNX_HOME", "MNX_CACHE_DIR", "MNX_UV_BIN")}
        env.update(HOME=str(self.home), MNX_HOME=str(self.mnx_home))
        env.update(extra_env or {})
        return subprocess.run([sys.executable, str(LIBRARY_SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=60)

    def _put(self, kind: str, record: Dict[str, object]) -> None:
        library_store.put_record(self.library, kind, record, now=NOW)

    def _assert_record_error(self, record: object, fragment: str) -> None:
        errors = library_store.validate_record(record)
        self.assertTrue(any(fragment in e for e in errors), msg=f"expected {fragment!r} in {errors}")

    def test_tc15_library_records_units_and_reserved_ids(self) -> None:
        for record in (_fdm_machine(), _laser_machine(), _material(), _part(), _supplier()):
            with self.subTest(record=record["id"]):
                self.assertEqual(library_store.validate_record(record), [])

        aux = _fdm_machine()
        aux["id"] = "aux"
        self._assert_record_error(aux, "id: 'aux'")
        self._assert_record_error(dict(_fdm_machine(), id="AUX"), "id: 'AUX'")

        no_meta = _laser_machine()
        del no_meta["measurement_meta"]
        self._assert_record_error(no_meta, "measurement_meta: is required")
        spec_no_meta = _fdm_machine()
        del spec_no_meta["specs"]["clr_fit"]["measurement_meta"]
        self._assert_record_error(spec_no_meta, "specs.clr_fit: 'measurement_meta' is required")

        no_version = _material()
        no_version["source"] = _src()
        self._assert_record_error(no_version, "status 'supplier' needs 'version_or_year' or 'url'")
        self.assertEqual(library_store.validate_record(dict(_material(), source=_src(url="https://example.com"))), [])
        spec_supplier = _supplier()
        spec_supplier["specs"]["k_factor"]["status"] = "supplier"
        self._assert_record_error(spec_supplier, "specs.k_factor (inherited source)")

        for z in ("missing", None):
            no_z = _fdm_machine()
            if z == "missing":
                del no_z["envelope_mm"]["z"]
            else:
                no_z["envelope_mm"]["z"] = None
            with self.subTest(z=z):
                self._assert_record_error(no_z, "envelope_mm.z: is required for 3D process 'fdm'")
        laser_zero_z = _laser_machine()
        laser_zero_z["envelope_mm"]["z"] = 0
        self._assert_record_error(laser_zero_z, "envelope_mm.z: must be a finite number > 0")
        unsafe = dict(_material(), processes=["laser"], laser_safe=False, hazard_note=None)
        self._assert_record_error(unsafe, "hazard_note: is required when laser_safe is false")
        self._assert_record_error(unsafe, "processes: 'laser' is listed but laser_safe is false")
        pvc = dict(_material(), processes=["fdm"], laser_safe=False, hazard_note="Releases HCl when heated")
        self.assertEqual(library_store.validate_record(pvc), [])

        other = [
            (dict(_material(), category="unobtainium"), "category: must be one of"),
            (dict(_fdm_machine(), extra=1), "unknown keys ['extra']"),
            (dict(_fdm_machine(), schema_version=True), "schema_version"),
            (dict(_fdm_machine(), updated_at="2026-12-08 09:00:00"), "updated_at"),
            (dict(_fdm_machine(), settings={"kerf_mode": "auto"}), "settings.kerf_mode"),
            (dict(_material(), specs={"Density": {"value": 1.0, "unit": "g_per_cm3"}}), "specs.Density"),
            (dict(_material(), specs={"pi": {"value": 1.0, "unit": "ratio"}}), "specs.pi"),
            (dict(_material(), specs={"d": {"value": True, "unit": "mm"}}), "specs.d.value"),
            (dict(_material(), specs={"d": {"value": 1.0, "unit": "N_mm_per"}}), "specs.d.unit"),
            (dict(_material(), status="rule_of_thumb"), "status: must be one of"),
            (dict(_supplier(), rules={"r": {"value": 1.0, "unit": "mm", "comparator": ">", "severity": "blocker",
                                            "description": "x"}}), "rules.r.comparator"),
            (dict(_supplier(), rules={"r": {"value": 1.0, "unit": "mm", "comparator": ">=", "severity": "blocker",
                                            "description": "x", "process": "fdm"}}), "rules.r.process"),
            (dict(_supplier(), envelope_max_mm={"fdm": {"x": 1.0}}), "envelope_max_mm.fdm"),
        ]
        for record, fragment in other:
            with self.subTest(fragment=fragment):
                self._assert_record_error(record, fragment)

    def test_tc16_parts_dims_joints_and_keepouts(self) -> None:
        self.assertEqual(library_store.validate_record(_part()), [])

        def mutated(mutate) -> Dict[str, object]:
            record = _part()
            mutate(record)
            return record

        cases = [
            (mutated(lambda r: r.pop("max_dims_mm")), "missing keys ['max_dims_mm']"),
            (mutated(lambda r: r["max_dims_mm"].pop("z")), "max_dims_mm: missing keys ['z']"),
            (mutated(lambda r: r["max_dims_mm"].update(x=0.0)), "max_dims_mm.x"),
            (mutated(lambda r: r["joints"][0].update(axis=[0.0, 0.0, 0.0])), "joints[0].axis: must be a unit vector"),
            (mutated(lambda r: r["joints"][0].update(axis=[0.0, 0.0, 2.0])), "joints[0].axis: must be a unit vector"),
            (mutated(lambda r: r["joints"][0].update(kind="ball")), "joints[0].kind"),
            (mutated(lambda r: r["joints"][0].update(limits=[10.0, -10.0])), "joints[0].limits"),
            (mutated(lambda r: r["joints"].append(dict(r["joints"][0]))), "joints[1].id: 'mount' is already used"),
            (mutated(lambda r: r["keepouts"][1].pop("direction")), "keepouts[1]: missing keys ['direction']"),
            (mutated(lambda r: r["keepouts"][1].update(direction=[0.0, 0.0, 0.0])), "keepouts[1].direction"),
            (mutated(lambda r: r["keepouts"][0].update(kind="heat_zone")), "keepouts[0].kind"),
            (mutated(lambda r: r["keepouts"][0].update(direction=[1.0, 0.0, 0.0])),
             "keepouts[0]: unknown keys ['direction']"),
            (mutated(lambda r: r["keepouts"][0].update(size_mm=[1.0, 0.0, 1.0])), "keepouts[0].size_mm"),
            (mutated(lambda r: r["keepouts"][2].pop("diameter_mm")), "keepouts[2]: missing keys ['diameter_mm']"),
            (mutated(lambda r: r["keepouts"][2].update(size_mm=[1.0, 1.0, 1.0])),
             "keepouts[2]: unknown keys ['size_mm']"),
            (mutated(lambda r: r.update(part_number="")), "part_number"),
        ]
        for record, fragment in cases:
            with self.subTest(fragment=fragment):
                self._assert_record_error(record, fragment)

    def test_tc17_coupons_csv_bom_idempotent_history_and_unknown_target(self) -> None:
        self._put("machines", _laser_machine())
        path = library_store.record_path(self.library, "machines", "xtool_s1")
        csv_path = self.base / "coupons.csv"
        row_a = _coupon_line("kerf_2026-12-02", "machines", "xtool_s1", "kerf", ["0.18", "0.19", "0.20"], "",
                             "2026-12-02")
        csv_path.write_bytes(("﻿" + COUPON_HEADER + "\r\n" + row_a + "\r\n").encode("utf-8"))

        first = library_store.record_coupon_measurements(self.library, csv_path, now=NOW)
        self.assertEqual([o.action for o in first], ["updated"])
        stored = json.loads(path.read_text(encoding="utf-8"))
        kerf = stored["specs"]["kerf"]
        self.assertEqual(kerf["value"], 0.19)
        self.assertEqual(kerf["status"], "measured")
        self.assertEqual(kerf["label"], "Kerf width")
        self.assertEqual(kerf["measurement_meta"]["samples"], [0.18, 0.19, 0.2])
        self.assertEqual(kerf["source"]["citation"], "coupons.csv#kerf_2026-12-02")
        self.assertEqual(len(stored["measurement_history"]), 1)
        self.assertEqual(stored["measurement_history"][0]["spec"]["value"], 0.15)
        snapshot_bytes = path.read_bytes()

        second = library_store.record_coupon_measurements(self.library, csv_path, now="2026-12-09T00:00:00Z")
        self.assertEqual([o.action for o in second], ["unchanged"])
        self.assertEqual(path.read_bytes(), snapshot_bytes)

        row_b = _coupon_line("kerf_2026-12-05", "machines", "xtool_s1", "kerf", ["0.21", "0.22", "0.22"], "0.22",
                             "2026-12-05")
        row_c = _coupon_line("comb_2026-12-05", "machines", "xtool_s1", "slot_fit", ["0.05", "0.06", "0.05"], "",
                             "2026-12-05")
        with open(csv_path, "a", encoding="utf-8", newline="") as fh:
            fh.write(row_b + "\r\n" + row_c + "\r\n")
        third = library_store.record_coupon_measurements(self.library, csv_path, now="2026-12-10T00:00:00Z")
        self.assertEqual([o.action for o in third], ["unchanged", "updated", "added"])
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["specs"]["kerf"]["value"], 0.22)
        self.assertEqual(stored["specs"]["slot_fit"]["value"], 0.0533)
        self.assertEqual([e["spec"]["value"] for e in stored["measurement_history"]], [0.15, 0.19])
        self.assertEqual(stored["updated_at"], "2026-12-10T00:00:00Z")

        fourth = library_store.record_coupon_measurements(self.library, csv_path, now="2026-12-11T00:00:00Z")
        self.assertEqual([o.action for o in fourth], ["already_in_history", "unchanged", "unchanged"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), stored)

        before = path.read_bytes()
        bad_csv = self.base / "bad.csv"
        bad_row = _coupon_line("kerf_x", "machines", "no_such_laser", "kerf", ["0.2", "0.2", "0.2"], "", "2026-12-06")
        bad_csv.write_text(COUPON_HEADER + "\n" + row_b + "\n" + bad_row + "\n", encoding="utf-8")
        res = self._cli("record", "--coupons-csv", str(bad_csv), "--json")
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertIn("no_such_laser", json.loads(res.stdout)["error"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.library / "machines" / "no_such_laser.json").exists())

    def test_tc18_fab_snapshot_is_self_contained(self) -> None:
        self._put("machines", _fdm_machine())
        self._put("materials", _material())
        self._put("suppliers", _supplier())
        snap = library_store.snapshot_fab_entries(
            self.library, machine_id="bambu_p1s", material_id="petg_generic", supplier_id="jlccnc")
        fab = snap.fab
        self.assertEqual(sorted(fab), ["clr_fit", "density", "k_factor", "min_wall", "nozzle_d"])

        clr = fab["clr_fit"]
        self.assertEqual(clr["status"], "measured")
        self.assertEqual(clr["label"], "Locating fit clearance")
        self.assertEqual(clr["label_ja"], "位置決めはめあいクリアランス")
        self.assertEqual(clr["tolerance"], {"kind": "sym", "tol": 0.03})
        self.assertEqual(clr["basis"], "machines/bambu_p1s: coupons.csv#fit_m3_2026-12-01")
        self.assertEqual(clr["source_ref"], {
            "library_kind": "machines", "library_id": "bambu_p1s", "citation": "coupons.csv#fit_m3_2026-12-01",
            "recorded_at": "2026-12-01", "instrument": "Digital caliper 0.01 mm", "sample_count": 3,
            "conditions": "PETG, 0.2 mm layer, 23 C"})
        self.assertEqual(fab["nozzle_d"]["status"], "supplier")
        self.assertEqual(fab["nozzle_d"]["source_ref"]["version_or_year"], "2024")
        self.assertEqual(fab["density"]["label"], "Density")
        self.assertEqual(fab["density"]["unit"], "g_per_cm3")
        self.assertEqual(fab["density"]["basis"], "materials/petg_generic: Vendor datasheet, Table 2")
        self.assertEqual(fab["k_factor"]["status"], "standard")
        self.assertEqual(fab["min_wall"]["value"], 1.2)
        self.assertEqual(fab["min_wall"]["source_ref"]["library_kind"], "materials")
        conflicts = {c["key"]: c for c in snap.conflicts}
        self.assertEqual(conflicts["clr_fit"]["chosen"]["from"], "machines/bambu_p1s")
        self.assertEqual([d["from"] for d in conflicts["clr_fit"]["dropped"]],
                         ["materials/petg_generic", "suppliers/jlccnc"])
        self.assertEqual(conflicts["min_wall"]["chosen"]["from"], "materials/petg_generic")

        doc = _doc(
            {
                "pin_d": _item(3.0, tolerance={"kind": "sym", "tol": 0.02}),
                "hole_d": _item(expr="pin_d + 2 * clr_fit + nozzle_d * 0"),
            },
            fab=fab,
            stacks=[{"id": "fit", "label": "Pin fit", "basis": "b", "min_req": 0.0,
                     "terms": [{"param": "clr_fit", "sign": 1, "scale": 2.0}]}],
        )
        self.assertEqual(validate_params_doc(doc), [])
        project = self.base / "project" / "params"
        project.mkdir(parents=True)
        _write_json(project, "v01.json", doc)
        out = self.base / "project" / "fab_snapshot.json"
        res = self._cli("snapshot-fab", "--machine", "bambu_p1s", "--material", "petg_generic",
                        "--supplier", "jlccnc", "--out", str(out), "--json")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), fab)
        again = self._cli("snapshot-fab", "--machine", "bambu_p1s", "--out", str(out))
        self.assertEqual(again.returncode, 1)

        with_library = evaluate_params(load_params_doc(project / "v01.json"))
        for key in ("clr_fit", "nozzle_d", "density", "k_factor", "min_wall"):
            origin = fab[key]["source_ref"]
            spec = library_store.load_record(self.library, origin["library_kind"], origin["library_id"])["specs"][key]
            with self.subTest(key=key):
                self.assertEqual(fab[key]["value"], spec["value"])
                self.assertEqual(fab[key].get("tolerance"), spec.get("tolerance"))
        shutil.rmtree(self.mnx_home)
        empty_home = self.base / "empty_mnx"
        empty_home.mkdir()
        old = os.environ.get("MNX_HOME")
        os.environ["MNX_HOME"] = str(empty_home)
        try:
            evaluated = evaluate_params(load_params_doc(project / "v01.json"))
        finally:
            if old is None:
                os.environ.pop("MNX_HOME", None)
            else:
                os.environ["MNX_HOME"] = old
        self.assertEqual(dict(evaluated.values), dict(with_library.values))
        self.assertEqual(evaluated.tolerance_stacks, with_library.tolerance_stacks)
        self.assertEqual(evaluated.P.clr_fit, 0.2)
        self.assertEqual(evaluated.P.density, 1.27)
        self.assertLessEqual(abs(evaluated.P.hole_d - 3.4), TOL)
        stack = evaluated.tolerance_stacks[0]
        self.assertLessEqual(abs(stack.g_min - 0.34), TOL)
        self.assertLessEqual(abs(stack.g_max - 0.46), TOL)
        self.assertEqual(check_k7(load_params_doc(project / "v01.json")), [])

    def test_tc19_path_boundary_and_lock_timeout(self) -> None:
        res = self._cli("list", "--json", extra_env={"MNX_HOME": "~/.monozukuri"})
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertIn("monozukuri", json.loads(res.stdout)["error"])
        self.assertFalse((self.home / ".monozukuri").exists())

        record_file = self.base / "p1s.json"
        record_file.write_text(json.dumps(_fdm_machine()), encoding="utf-8")
        lock = env_setup.SetupFileLock(self.library / ".library.lock", self.library / ".library.lock.info.json",
                                       timeout_sec=5.0)
        with lock:
            started = time.monotonic()
            res = self._cli("put", "machines", str(record_file), "--lock-timeout", "0.2", "--json")
            elapsed = time.monotonic() - started
        self.assertEqual(res.returncode, 11, res.stderr + res.stdout)
        self.assertLess(elapsed, 10.0)
        self.assertFalse((self.library / "machines" / "bambu_p1s.json").exists())
        self.assertEqual(self._cli("put", "machines", str(record_file)).returncode, 0)

    def test_cli_library_side_exit_codes_and_rogue_pythonpath(self) -> None:
        good = self.base / "petg.json"
        good.write_text(json.dumps(_material()), encoding="utf-8")
        bad = self.base / "bad.json"
        bad.write_text(json.dumps(dict(_material(), id="aux")), encoding="utf-8")
        rogue = self.base / "rogue" / "mnx_core"
        rogue.mkdir(parents=True)
        (rogue / "__init__.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
        poisoned = {"PYTHONPATH": f"{rogue.parent}{os.pathsep}{PLUGIN_PYTHON_DIR}"}
        cases = [
            (("put", "materials", str(good), "--json"), 0),
            (("put", "materials", str(good), "--json"), 1),
            (("put", "materials", str(good), "--overwrite", "--json"), 0),
            (("list", "--json"), 0),
            (("list", "--kind", "materials", "--json"), 0),
            (("show", "materials", "petg_generic", "--json"), 0),
            (("show", "materials", "missing", "--json"), 1),
            (("validate", str(good), "--json"), 0),
            (("validate", str(bad), "--json"), 1),
            (("validate", str(good), "--kind", "machines", "--json"), 1),
            (("snapshot-fab", "--material", "petg_generic", "--json"), 0),
            (("snapshot-fab", "--json"), 2),
            (("put", "tools", str(good)), 2),
            (("put", "materials", str(good), "--lock-timeout", "0"), 2),
            (("put", "materials", str(good), "--lock-timeout", "nan"), 2),
            (("record", "--json"), 2),
            (("frobnicate",), 2),
        ]
        for args, code in cases:
            with self.subTest(args=args):
                res = self._cli(*args, extra_env=poisoned)
                self.assertEqual(res.returncode, code, res.stderr + res.stdout)
                if "--json" in args and code != 2:
                    self.assertEqual(json.loads(res.stdout)["ok"], code == 0)
        listed = json.loads(self._cli("list", "--json").stdout)["records"]
        self.assertEqual([(r["kind"], r["id"], r["valid"]) for r in listed], [("materials", "petg_generic", True)])
        broken = self.library / "materials" / "broken.json"
        broken.write_text('{"id": 1, "id": 2}', encoding="utf-8")
        listed = json.loads(self._cli("list", "--json").stdout)["records"]
        self.assertEqual([(r["id"], r["valid"]) for r in listed], [("broken", False), ("petg_generic", True)])
        self.assertEqual(self._cli("validate", str(broken)).returncode, 1)

    def test_library_validation_never_raises_on_odd_json_values(self) -> None:
        odd_values: List[object] = [[], {}, True, None, "", "x", 10 ** 400, -1, 0, [1.0, 2.0, 3.0]]
        for factory in (_fdm_machine, _laser_machine, _material, _part, _supplier):
            base = factory()
            paths: List[List[object]] = [[k] for k in base]
            for key in ("specs", "envelope_mm", "max_dims_mm", "envelope_max_mm", "rules", "source"):
                if isinstance(base.get(key), dict):
                    for sub in base[key]:
                        paths.append([key, sub])
            for list_key in ("joints", "keepouts"):
                for i, entry in enumerate(base.get(list_key, [])):
                    for sub in entry:
                        paths.append([list_key, i, sub])
            for path in paths:
                for odd in odd_values:
                    record = copy.deepcopy(base)
                    target = record
                    for step in path[:-1]:
                        target = target[step]
                    target[path[-1]] = odd
                    with self.subTest(record=base["id"], path=path, odd=odd):
                        self.assertIsInstance(library_store.validate_record(record), list)

    def test_fab_snapshot_rejects_same_key_with_different_units(self) -> None:
        material = _material()
        material["specs"]["k_factor"] = {"value": 44.0, "unit": "pct"}
        with self.assertRaises(library_store.LibraryValidationError) as ctx:
            library_store.build_fab_entries([("materials", material), ("suppliers", _supplier())])
        self.assertTrue(any("k_factor" in e and "pct" in e and "ratio" in e for e in ctx.exception.errors),
                        ctx.exception.errors)

    def test_review_repro_os_errors_become_json_errors(self) -> None:
        self.library.mkdir(parents=True)
        (self.library / "machines").write_text("not a directory", encoding="utf-8")
        record_file = self.base / "p1s.json"
        record_file.write_text(json.dumps(_fdm_machine()), encoding="utf-8")
        res = self._cli("put", "machines", str(record_file), "--json")
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertFalse(json.loads(res.stdout)["ok"])
        self._put("materials", _material())
        blocker = self.base / "blocker"
        blocker.write_text("x", encoding="utf-8")
        res = self._cli("snapshot-fab", "--material", "petg_generic", "--out", str(blocker / "fab.json"), "--json")
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertFalse(json.loads(res.stdout)["ok"])

    def test_review_repro_validate_draft_matches_put(self) -> None:
        for updated_at in ("missing", "yesterday"):
            draft = _material()
            if updated_at == "missing":
                del draft["updated_at"]
            else:
                draft["updated_at"] = updated_at
            path = self.base / f"draft_{updated_at}.json"
            path.write_text(json.dumps(draft), encoding="utf-8")
            with self.subTest(updated_at=updated_at):
                self.assertEqual(self._cli("validate", str(path)).returncode, 0)
                self.assertEqual(self._cli("put", "materials", str(path), "--overwrite").returncode, 0)
        stored = library_store.record_path(self.library, "materials", "petg_generic")
        record = json.loads(stored.read_text(encoding="utf-8"))
        del record["updated_at"]
        stored.write_text(json.dumps(record), encoding="utf-8")
        res = self._cli("validate", str(stored), "--json")
        self.assertEqual(res.returncode, 1)
        self.assertTrue(any("updated_at" in e for e in json.loads(res.stdout)["errors"]))

    def test_review_repro_csv_blank_rows_and_empty_header_columns(self) -> None:
        self._put("machines", _laser_machine())
        row = _coupon_line("kerf_2026-12-02", "machines", "xtool_s1", "kerf", ["0.18", "0.19", "0.20"], "",
                           "2026-12-02")
        width = len(library_store.COUPON_CSV_HEADERS) + 2
        text = COUPON_HEADER + ",,\r\n" + row + ",,\r\n" + "," * (width - 1) + "\r\n" + " , ,\r\n"
        csv_path = self.base / "coupons.csv"
        csv_path.write_bytes(("﻿" + text).encode("utf-8"))
        outcomes = library_store.record_coupon_measurements(self.library, csv_path, now=NOW)
        self.assertEqual([o.action for o in outcomes], ["updated"])

    def test_review_repro_csv_numbers_are_ascii_decimal_only(self) -> None:
        self._put("machines", _laser_machine())
        for raw in ("1_0", "０.２", "0x10", "1,5", "infinity"):
            bad = self.base / "bad.csv"
            bad.write_text(COUPON_HEADER + "\n" + _coupon_line(
                "k", "machines", "xtool_s1", "kerf", [raw, "0.2", "0.2"], "", "2026-12-20") + "\n", encoding="utf-8")
            with self.subTest(raw=raw):
                with self.assertRaises(library_store.LibraryValidationError) as ctx:
                    library_store.record_coupon_measurements(self.library, bad, now=NOW)
                self.assertTrue(any(".m1" in e for e in ctx.exception.errors), ctx.exception.errors)
        ok = self.base / "ok.csv"
        ok.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "k", "machines", "xtool_s1", "kerf", [" 2e-1 ", "+0.20", ".2"], "", "2026-12-20") + "\n", encoding="utf-8")
        self.assertEqual([o.value for o in library_store.record_coupon_measurements(self.library, ok, now=NOW)], [0.2])

    def test_review_repro_bounds_tolerance_violation_names_the_csv_line(self) -> None:
        machine = _laser_machine()
        machine["specs"]["kerf"]["tolerance"] = {"kind": "bounds", "min": 0.1, "max": 0.2}
        self._put("machines", machine)
        csv_path = self.base / "coupons.csv"
        csv_path.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "kerf_x", "machines", "xtool_s1", "kerf", ["0.25"] * 3, "", "2026-12-20") + "\n", encoding="utf-8")
        with self.assertRaises(library_store.LibraryValidationError) as ctx:
            library_store.record_coupon_measurements(self.library, csv_path, now=NOW)
        self.assertTrue(any("line 2" in e and "tolerance" in e for e in ctx.exception.errors), ctx.exception.errors)

    def test_review_repro_validate_checks_placement_inside_library(self) -> None:
        self._put("materials", _material())
        stored = library_store.record_path(self.library, "materials", "petg_generic")
        wrong_dir = self.library / "machines" / "petg_generic.json"
        wrong_dir.parent.mkdir(parents=True)
        shutil.copy(stored, wrong_dir)
        wrong_name = self.library / "materials" / "petg_copy.json"
        shutil.copy(stored, wrong_name)
        for path, fragment in ((wrong_dir, "must be stored under"), (wrong_name, "does not match the file name")):
            with self.subTest(path=path.name, fragment=fragment):
                res = self._cli("validate", str(path), "--json")
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertTrue(any(fragment in e for e in json.loads(res.stdout)["errors"]), res.stdout)
        listed = {(r["kind"], r["id"]): r["valid"] for r in json.loads(self._cli("list", "--json").stdout)["records"]}
        self.assertEqual(listed, {("machines", "petg_generic"): False, ("materials", "petg_copy"): False,
                                  ("materials", "petg_generic"): True})

    def test_review_repro_symlink_escape_is_refused(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        self.library.mkdir(parents=True)
        (self.library / "machines").symlink_to(outside, target_is_directory=True)
        record_file = self.base / "p1s.json"
        record_file.write_text(json.dumps(_fdm_machine()), encoding="utf-8")
        self.assertEqual(self._cli("put", "machines", str(record_file)).returncode, 1)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self._cli("list").returncode, 1)
        (self.library / "machines").unlink()

        self._put("materials", _material())
        evil = dict(_material(), id="evil")
        target = outside / "evil.json"
        target.write_text(json.dumps(evil), encoding="utf-8")
        (self.library / "materials" / "evil.json").symlink_to(target)
        listed = {r["id"]: r for r in json.loads(self._cli("list", "--json").stdout)["records"]}
        self.assertFalse(listed["evil"]["valid"])
        self.assertTrue(any("outside the library" in e for e in listed["evil"]["errors"]))
        self.assertEqual(self._cli("show", "materials", "evil").returncode, 1)
        draft = self.base / "evil.json"
        draft.write_text(json.dumps(dict(evil, name="Changed")), encoding="utf-8")
        before = target.read_bytes()
        self.assertEqual(self._cli("put", "materials", str(draft), "--overwrite").returncode, 1)
        self.assertEqual(target.read_bytes(), before)

    def test_review_repro_record_cli_success_and_lock_timeout(self) -> None:
        self._put("machines", _laser_machine())
        path = library_store.record_path(self.library, "machines", "xtool_s1")
        csv_path = self.base / "coupons.csv"
        csv_path.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "kerf_2026-12-02", "machines", "xtool_s1", "kerf", ["0.18", "0.19", "0.20"], "", "2026-12-02") + "\n",
            encoding="utf-8")
        newer = self.base / "newer.csv"
        newer.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "kerf_2026-12-03", "machines", "xtool_s1", "kerf", ["0.2", "0.2", "0.2"], "", "2026-12-03") + "\n",
            encoding="utf-8")
        res = self._cli("record", "--coupons-csv", str(csv_path), "--json")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual([r["action"] for r in json.loads(res.stdout)["rows"]], ["updated"])
        before = path.read_bytes()
        with env_setup.SetupFileLock(self.library / ".library.lock", self.library / ".library.lock.info.json",
                                     timeout_sec=5.0):
            res = self._cli("record", "--coupons-csv", str(newer), "--lock-timeout", "0.2", "--json")
        self.assertEqual(res.returncode, 11, res.stderr + res.stdout)
        self.assertEqual(path.read_bytes(), before)

    def test_review_repro_meta_samples_and_history_entries(self) -> None:
        bad_samples = _fdm_machine()
        bad_samples["specs"]["clr_fit"]["measurement_meta"]["samples"] = [0.2, 0.2]
        self._assert_record_error(bad_samples, "samples: has 2 values but sample_count is 3")
        entry = {"param_key": "kerf", "archived_at": NOW,
                 "spec": {"value": 0.14, "unit": "mm", "status": "measured", "source": _src(),
                          "measurement_meta": _meta()}}
        self.assertEqual(library_store.validate_record(dict(_laser_machine(), measurement_history=[entry])), [])
        broken = [
            (dict(entry, archived_at="2026-12-08"), "archived_at"),
            (dict(entry, extra=1), "unknown keys ['extra']"),
            (dict(entry, param_key="Kerf"), "param_key"),
            (dict(entry, spec={k: v for k, v in entry["spec"].items() if k != "status"}),
             "status: is required here"),
            (dict(entry, spec={k: v for k, v in entry["spec"].items() if k != "measurement_meta"}),
             "'measurement_meta' is required"),
            (dict(entry, spec={k: v for k, v in entry["spec"].items() if k != "source"}),
             "source: is required here"),
        ]
        for bad_entry, fragment in broken:
            with self.subTest(fragment=fragment):
                self._assert_record_error(dict(_laser_machine(), measurement_history=[bad_entry]), fragment)
        too_many = [copy.deepcopy(entry) for _ in range(library_store.MAX_HISTORY_PER_KEY + 1)]
        self._assert_record_error(dict(_laser_machine(), measurement_history=too_many), "at most 20")
        self.assertEqual(library_store.validate_record(
            dict(_laser_machine(), measurement_history=too_many[:library_store.MAX_HISTORY_PER_KEY])), [])

    def test_review_repro_nested_odd_values_never_raise(self) -> None:
        odd_values: List[object] = [[], {}, True, None, "", 10 ** 400, -1, [1.0, 2.0, 3.0], {"kind": []}]
        base = _fdm_machine()
        base["measurement_history"] = [{"param_key": "clr_fit", "archived_at": NOW,
                                        "spec": copy.deepcopy(base["specs"]["clr_fit"])}]
        containers: List[List[object]] = [
            ["specs", "clr_fit"], ["specs", "clr_fit", "tolerance"], ["specs", "clr_fit", "measurement_meta"],
            ["specs", "clr_fit", "source"], ["measurement_history", 0], ["measurement_history", 0, "spec"],
            ["measurement_history", 0, "spec", "measurement_meta"],
        ]
        for container in containers:
            target = base
            for step in container:
                target = target[step]
            for key in list(target) + ["unexpected"]:
                for odd in odd_values:
                    record = copy.deepcopy(base)
                    node = record
                    for step in container:
                        node = node[step]
                    node[key] = odd
                    with self.subTest(path=container + [key], odd=odd):
                        self.assertIsInstance(library_store.validate_record(record), list)
        for odd in odd_values:
            with self.subTest(history=odd):
                self.assertIsInstance(library_store.validate_record(dict(base, measurement_history=[odd])), list)

    def test_review_repro_snapshot_from_record_level_measurement(self) -> None:
        snap = library_store.build_fab_entries([("machines", _laser_machine())])
        kerf = snap.fab["kerf"]
        self.assertEqual(kerf["status"], "measured")
        self.assertEqual(kerf["source_ref"]["instrument"], "Digital caliper 0.01 mm")
        self.assertEqual(kerf["source_ref"]["recorded_at"], "2026-12-01")
        self.assertEqual(validate_params_doc(_doc({"slot_w": _item(expr="3.0 - kerf")}, fab=snap.fab)), [])

    def test_review2_repro_symlinked_record_in_library_is_checked_as_stored(self) -> None:
        self._put("materials", _material())
        outside = self.base / "outside"
        outside.mkdir()
        target = outside / "evil.json"
        target.write_text(json.dumps(dict(_material(), id="evil")), encoding="utf-8")
        link = self.library / "materials" / "evil.json"
        link.symlink_to(target)
        self.assertTrue(library_store.is_library_location(link, self.library))
        res = self._cli("validate", str(link), "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(any("outside the library" in e for e in json.loads(res.stdout)["errors"]), res.stdout)
        linked_dir = self.library / "machines"
        linked_dir.symlink_to(outside, target_is_directory=True)
        (outside / "p1s.json").write_text(json.dumps(_fdm_machine()), encoding="utf-8")
        self.assertTrue(library_store.is_library_location(linked_dir / "p1s.json", self.library))
        self.assertEqual(self._cli("validate", str(linked_dir / "p1s.json")).returncode, 1)
        self.assertFalse(library_store.is_library_location(target, self.library))
        draft = self.base / "draft.json"
        draft.write_text(json.dumps(_material()), encoding="utf-8")
        res = self._cli("validate", str(draft))
        self.assertEqual(res.returncode, 0)
        self.assertIn("put input", res.stdout)

    def test_review2_repro_csv_average_overflow_and_number_edges(self) -> None:
        self._put("machines", _laser_machine())
        cases = [
            (["1e308", "1e308", "1e308"], "adopted_value"),
            (["1e999", "0.2", "0.2"], ".m1"),
        ]
        for samples, fragment in cases:
            bad = self.base / "bad.csv"
            bad.write_text(COUPON_HEADER + "\n" + _coupon_line(
                "k", "machines", "xtool_s1", "kerf", samples, "", "2026-12-20") + "\n", encoding="utf-8")
            with self.subTest(samples=samples):
                with self.assertRaises(library_store.LibraryValidationError) as ctx:
                    library_store.record_coupon_measurements(self.library, bad, now=NOW)
                self.assertTrue(any("line 2" in e and fragment in e for e in ctx.exception.errors),
                                ctx.exception.errors)
        ok = self.base / "ok.csv"
        ok.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "k", "machines", "xtool_s1", "kerf", ["2.", "-0.0", "1e-3"], "", "2026-12-21") + "\n", encoding="utf-8")
        self.assertEqual([o.value for o in library_store.record_coupon_measurements(self.library, ok, now=NOW)],
                         [0.667])
        trailing = self.base / "trailing.csv"
        trailing.write_text(COUPON_HEADER + "\n" + "," * len(library_store.COUPON_CSV_HEADERS) + "x\n",
                            encoding="utf-8")
        with self.assertRaises(library_store.LibraryValidationError) as ctx:
            library_store.record_coupon_measurements(self.library, trailing, now=NOW)
        self.assertTrue(any("more cells than headers" in e for e in ctx.exception.errors), ctx.exception.errors)

    def test_review3_repro_sum_overflow_message_and_path_spellings(self) -> None:
        self._put("machines", _laser_machine())
        bad = self.base / "bad.csv"
        bad.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "k", "machines", "xtool_s1", "kerf", ["1e308", "1e308", "-1e308"], "", "2026-12-20") + "\n",
            encoding="utf-8")
        with self.assertRaises(library_store.LibraryValidationError) as ctx:
            library_store.record_coupon_measurements(self.library, bad, now=NOW)
        self.assertTrue(any("line 2" in e and "m1 + m2 + m3" in e for e in ctx.exception.errors),
                        ctx.exception.errors)

        self._put("materials", _material())
        link = self.base / "link"
        link.symlink_to(self.library / "materials", target_is_directory=True)
        res = self._cli("validate", str(link / "petg_generic.json"), "--json")
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertEqual(json.loads(res.stdout)["checked_as"], "stored record")

        if not (self.mnx_home / "LIBRARY").exists():
            self.skipTest("file system is case-sensitive")
        stored = library_store.record_path(self.library, "materials", "petg_generic")
        record = json.loads(stored.read_text(encoding="utf-8"))
        del record["updated_at"]
        stored.write_text(json.dumps(record), encoding="utf-8")
        variant = self.mnx_home / "LIBRARY" / "Materials" / "petg_generic.json"
        res = self._cli("validate", str(variant), "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        report = json.loads(res.stdout)
        self.assertEqual(report["checked_as"], "stored record")
        self.assertEqual([e for e in report["errors"] if "updated_at" not in e], [])

    def test_review4_repro_alias_file_names_are_not_stored_records(self) -> None:
        self._put("materials", _material())
        real = library_store.record_path(self.library, "materials", "petg_generic")
        sym_alias = self.library / "materials" / "copy.json"
        sym_alias.symlink_to(real)
        hard_alias = self.library / "materials" / "hard.json"
        os.link(real, hard_alias)
        for alias in (sym_alias, hard_alias):
            with self.subTest(alias=alias.name):
                res = self._cli("validate", str(alias), "--json")
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertTrue(any("does not match the file name" in e for e in json.loads(res.stdout)["errors"]))
        listed = {r["id"]: r["valid"] for r in json.loads(self._cli("list", "--json").stdout)["records"]}
        self.assertEqual(listed, {"copy": False, "hard": False, "petg_generic": True})

    def test_review5_repro_file_name_must_be_spelled_exactly(self) -> None:
        self._put("materials", _material())
        real = library_store.record_path(self.library, "materials", "petg_generic")
        if (self.library / "MATERIALS").exists():
            variant = self.library / "materials" / "PETG_GENERIC.json"
        else:
            variant = self.library / "materials" / "Petg_Generic.json"
            os.link(real, variant)
        res = self._cli("validate", str(variant), "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(any("does not match the file name" in e for e in json.loads(res.stdout)["errors"]))
        listed = {r["id"]: r["valid"] for r in json.loads(self._cli("list", "--json").stdout)["records"]}
        self.assertTrue(listed.pop("petg_generic"))
        self.assertFalse(any(listed.values()))

        stray = self.library / "materials" / "stray.JSON"
        stray.write_text(json.dumps(dict(_material(), id="stray")), encoding="utf-8")
        listed = {r["id"]: r for r in json.loads(self._cli("list", "--json").stdout)["records"]}
        self.assertIn("stray", listed)
        self.assertFalse(listed["stray"]["valid"])
        self.assertTrue(any("does not match the file name" in e for e in listed["stray"]["errors"]))
        self.assertEqual(self._cli("validate", str(stray)).returncode, 1)

    def test_review6_unreadable_kind_folder_is_a_reported_error(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root ignores folder permissions")
        self._put("materials", _material())
        folder = self.library / "materials"
        folder.chmod(0)
        try:
            res = self._cli("list", "--json")
        finally:
            folder.chmod(0o755)
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertFalse(json.loads(res.stdout)["ok"])
        self.assertNotIn("Traceback", res.stderr)

    def test_coupon_history_cap_older_rows_and_unit_mismatch(self) -> None:
        self._put("machines", _laser_machine())
        path = library_store.record_path(self.library, "machines", "xtool_s1")
        lines = [COUPON_HEADER]
        for day in range(1, 26):
            value = f"{0.1 + day / 1000:.3f}"
            lines.append(_coupon_line(f"kerf_{day:02d}", "machines", "xtool_s1", "kerf", [value] * 3, value,
                                      f"2026-12-{day + 1:02d}"))
        csv_path = self.base / "coupons.csv"
        csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        library_store.record_coupon_measurements(self.library, csv_path, now=NOW)
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["specs"]["kerf"]["value"], 0.125)
        history = stored["measurement_history"]
        self.assertEqual(len(history), library_store.MAX_HISTORY_PER_KEY)
        self.assertEqual(history[-1]["spec"]["value"], 0.124)
        rerun = library_store.record_coupon_measurements(self.library, csv_path, now="2026-12-09T00:00:00Z")
        self.assertEqual(rerun[0].action, "older_than_current")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), stored)

        wrong_unit = self.base / "unit.csv"
        wrong_unit.write_text(COUPON_HEADER + "\n" + _coupon_line(
            "kerf_99", "machines", "xtool_s1", "kerf", ["0.2"] * 3, "", "2026-12-20", unit="deg") + "\n",
            encoding="utf-8")
        with self.assertRaises(library_store.LibraryValidationError):
            library_store.record_coupon_measurements(self.library, wrong_unit, now=NOW)

        broken_rows = [
            (_coupon_line("k", "machines", "xtool_s1", "kerf", ["0.2", "abc", "0.2"], "", "2026-12-20"), ".m2"),
            (_coupon_line("k", "machines", "xtool_s1", "kerf", ["0.2", "nan", "0.2"], "", "2026-12-20"), ".m2"),
            (_coupon_line("k", "machines", "xtool_s1", "kerf", ["0.2", "", "0.2"], "", "2026-12-20"), "'m2' is empty"),
            (_coupon_line("k", "machines", "xtool_s1", "Kerf", ["0.2"] * 3, "", "2026-12-20"), ".param_key"),
            (_coupon_line("k", "machines", "xtool_s1", "kerf", ["0.2"] * 3, "", "2026-02-30"), ".measured_date"),
            (_coupon_line("k", "tools", "xtool_s1", "kerf", ["0.2"] * 3, "", "2026-12-20"), ".target_kind"),
            (_coupon_line("k", "machines", "xtool_s1", "kerf", ["0.2"] * 3, "", "2026-12-20") + ",extra",
             "more cells than headers"),
        ]
        for row, fragment in broken_rows:
            bad = self.base / "bad.csv"
            bad.write_text(COUPON_HEADER + "\n" + row + "\n", encoding="utf-8")
            with self.subTest(fragment=fragment):
                with self.assertRaises(library_store.LibraryValidationError) as ctx:
                    library_store.record_coupon_measurements(self.library, bad, now=NOW)
                self.assertTrue(any(fragment in e for e in ctx.exception.errors), ctx.exception.errors)
        missing_header = self.base / "header.csv"
        missing_header.write_text("coupon_id,target_kind\nk,machines\n", encoding="utf-8")
        with self.assertRaises(library_store.LibraryValidationError):
            library_store.record_coupon_measurements(self.library, missing_header, now=NOW)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), stored)


if __name__ == "__main__":
    unittest.main()
