#!/usr/bin/env python3
from __future__ import annotations

import ast
import copy
import csv
import importlib.util
import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"
LIBRARY_SCRIPT = REPO_ROOT / "plugins" / "monozukuri-next" / "skills" / "monozukuri-next-design" / "scripts" / "library.py"

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
# 理由: TC28 で test_manifests.py のコメント規約と AI ワードの検査を使い回すため（tests.test_params_dag_library と指定して動かす場合も読めるようにする）
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))

from mnx_core import env_setup, library_store, theory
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

import test_manifests as gate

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
        self.assertEqual(
            VALID_UNITS,
            {
                "mm", "mm2", "mm3", "mm4",
                "deg", "rad", "s", "Hz", "rpm", "rad_per_s",
                "mm_per_s", "mm_per_s2",
                "g", "kg", "g_per_cm3", "kg_per_m3", "kg_mm2",
                "N", "N_mm", "N_m", "N_per_mm", "Pa", "kPa", "MPa",
                "L_per_min", "mm3_per_s", "m3_per_h",
                "C", "K", "1_per_K", "W", "K_per_W", "W_per_m_K", "W_per_m2_K",
                "V", "A", "pct", "ratio", "count",
            },
        )
        self.assertEqual(len(VALID_UNITS), 39)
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


PLUGIN_ROOT = REPO_ROOT / "plugins" / "monozukuri-next"
BUNDLED_THEORY_DIR = PLUGIN_ROOT / "assets" / "theory_bundled"
BUNDLED_CARD_IDS = ("beam_cantilever_rect", "jis_b0401_h7_hole_basis_fits", "sheet_metal_bend_allowance")
MNX_CORE_DIR = PLUGIN_PYTHON_DIR / "mnx_core"
NEW_CORE_MODULES = ("safe_expr.py", "params_dag.py", "library_store.py", "theory.py")
LEVER_INPUTS = '{"force": 10, "arm": 20}'
ENCRYPT_PDF_SCRIPT = (
    "import sys, pypdf\n"
    "w = pypdf.PdfWriter(clone_from=sys.argv[1])\n"
    "w.encrypt(user_password='', owner_password='owner', algorithm='RC4-128')\n"
    "w.write(sys.argv[2])\n"
)


def _theory_spec(**overrides: object) -> Dict[str, object]:
    spec: Dict[str, object] = {
        "variables": {
            "force": {"desc": "Force at the end of the lever", "unit": "N", "min": 0.0, "max": 1000.0},
            "arm": {"desc": "Lever arm length", "unit": "mm", "min": 1.0, "max": 1000.0, "default": 20.0},
        },
        "formulas": {"moment": "force * arm"},
        "outputs": {"moment": "N_mm"},
        "test_cases": [
            {
                "name": "worked_example",
                "source_ref": "p. 3, Example 1",
                "inputs": {"force": 10.0, "arm": 20.0},
                "expected": {"moment": 200.0},
                "rel_tol": 0.001,
            }
        ],
    }
    spec.update(overrides)
    return spec


def _cylinder_spec(**overrides: object) -> Dict[str, object]:
    spec: Dict[str, object] = {
        "variables": {
            "bore_diameter": {"desc": "Cylinder bore", "unit": "mm", "min": 6.0, "max": 300.0},
            "rod_diameter": {"desc": "Piston rod diameter", "unit": "mm", "min": 3.0, "max": 100.0},
            "pressure": {"desc": "Supply pressure", "unit": "MPa", "min": 0.05, "max": 1.0},
        },
        "constraints": ["rod_diameter < bore_diameter", "rod_ratio <= 0.8"],
        "formulas": {
            "annulus_area": "pi / 4 * (bore_diameter ** 2 - rod_diameter ** 2)",
            "rod_ratio": "rod_diameter / bore_diameter",
            "pull_force": "pressure * annulus_area",
        },
        "outputs": {"pull_force": "N"},
        "test_cases": [
            {
                "name": "bore_40_rod_16",
                "source_ref": "p. 2, theoretical output table",
                "inputs": {"bore_diameter": 40.0, "rod_diameter": 16.0, "pressure": 0.5},
                "expected": {"pull_force": 527.79},
                "rel_tol": 0.001,
            }
        ],
    }
    spec.update(overrides)
    return spec


def _fastener_spec(**overrides: object) -> Dict[str, object]:
    spec: Dict[str, object] = {
        "variables": {
            "preload": {"desc": "Preload of one fastener", "unit": "N", "min": 0.0, "max": 50000.0},
            "n_fasteners": {"desc": "Number of fasteners", "unit": "count", "min": 1, "max": 10, "integer": True},
            "separation_critical": {"desc": "1 if the joint must not separate", "unit": "count", "min": 0,
                                    "max": 1, "default": 0, "binary": True},
        },
        "formulas": {"total_preload": "preload * n_fasteners * (1 - 0.1 * separation_critical)"},
        "outputs": {"total_preload": "N"},
        "test_cases": [
            {
                "name": "four_bolts_critical",
                "source_ref": "Sec. 4.3, Eq. 26",
                "inputs": {"preload": 1000.0, "n_fasteners": 4, "separation_critical": 1},
                "expected": {"total_preload": 3600.0},
                "rel_tol": 0.001,
            }
        ],
    }
    spec.update(overrides)
    return spec


def _card_text(
    card_id: str,
    spec: Optional[Dict[str, object]] = None,
    *,
    domain: str = "strength_materials",
    topics: Sequence[str] = ("lever", "moment"),
    processes: Sequence[str] = ("all",),
    title: str = "Lever moment",
    source: str = "Test handbook, p. 3, Eq. 1",
    body_before: str = "",
) -> str:
    front = [
        "---",
        f"id: {card_id}",
        f"domain: {domain}",
        f"title: {title}",
        f"topics: {json.dumps(list(topics))}",
        f"processes: {json.dumps(list(processes))}",
        f"source: {source}",
        "provenance: physics",
        "units: SI-mm",
        "---",
    ]
    block = json.dumps(_theory_spec() if spec is None else spec, indent=2)
    return "\n".join(front) + f"\n\n# {title}\n\n{body_before}```json mnx-theory\n{block}\n```\n"


def _write_text(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def _pdf_bytes(
    pages: Sequence[Sequence[str]], *, outline: Sequence[Tuple[str, int]] = (), image_only: bool = False,
    outline_fit: bytes = b"/Fit",
) -> bytes:
    objs: List[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    def esc(text: str) -> bytes:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")

    catalog = add(b"")
    pages_obj = add(b"")
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    image = add(
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\xff\nendstream"
    )
    page_ids: List[int] = []
    for lines in pages:
        if image_only:
            content = b"q 200 0 0 200 72 500 cm /Im1 Do Q"
        else:
            content = b"BT /F1 10 Tf 14 TL 50 750 Td\n" + b"".join(b"(" + esc(ln) + b") Tj T*\n" for ln in lines) + b"ET"
        stream = add(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        page_ids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R >> "
            b"/XObject << /Im1 %d 0 R >> >> /Contents %d 0 R >>" % (pages_obj, font, image, stream)
        ))
    kids = b" ".join(b"%d 0 R" % p for p in page_ids)
    objs[pages_obj - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    cat = b"<< /Type /Catalog /Pages %d 0 R" % pages_obj
    if outline:
        root = add(b"")
        items = [add(b"") for _ in outline]
        for i, ((title, page_no), oid) in enumerate(zip(outline, items)):
            body = b"<< /Title (%s) /Parent %d 0 R /Dest [%d 0 R %s]" % (
                esc(title), root, page_ids[page_no - 1], outline_fit
            )
            if i > 0:
                body += b" /Prev %d 0 R" % items[i - 1]
            if i + 1 < len(items):
                body += b" /Next %d 0 R" % items[i + 1]
            objs[oid - 1] = body + b" >>"
        objs[root - 1] = b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count %d >>" % (
            items[0], items[-1], len(items)
        )
        cat += b" /Outlines %d 0 R" % root
    objs[catalog - 1] = cat + b" >>"
    out = bytearray(b"%PDF-1.4\n")
    offsets: List[int] = []
    for number, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, catalog, xref)
    return bytes(out)


def _png_bytes(width: int, height: int) -> bytes:
    ihdr = b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + ihdr + struct.pack(">I", zlib.crc32(ihdr))


def _jpeg_bytes(width: int, height: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _pypdf_python() -> Optional[str]:
    if importlib.util.find_spec("pypdf") is not None:
        return sys.executable
    venv = Path.home() / ".monozukuri-next" / "venv"
    for candidate in (os.environ.get("MNX_TEST_PYPDF_PYTHON", ""), str(venv / "bin" / "python"),
                      str(venv / "Scripts" / "python.exe")):
        if candidate and Path(candidate).is_file():
            probe = subprocess.run([candidate, "-I", "-c", "import pypdf"], capture_output=True, timeout=60)
            if probe.returncode == 0:
                return candidate
    return None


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


def _imports(tree: ast.AST) -> List[Tuple[ast.stmt, bool]]:
    found: List[Tuple[ast.stmt, bool]] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append((child, in_function))
            visit(child, in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))

    visit(tree, False)
    return found


def _imported_roots(node: ast.stmt) -> List[str]:
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    assert isinstance(node, ast.ImportFrom)
    if node.level:
        return []
    return [str(node.module).split(".")[0]]


class TheoryCardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.mnx_home = self.home / ".monozukuri-next"
        self.library = self.mnx_home / "library"
        self.user_dir = self.library / "theory"
        self.dev_dir = self.base / "dev_theory"
        self.cards = self.base / "cards"

    def _pypdf_python_or_skip(self) -> str:
        py = _pypdf_python()
        if py is not None:
            return py
        message = "pypdf is not available; the PDF cases need ~/.monozukuri-next/venv or MNX_TEST_PYPDF_PYTHON"
        # 理由: CI は pypdf を入れてこの変数を立てる。入れ忘れで PDF の場合が黙って飛ばされないよう、失敗にする
        if os.environ.get("MNX_TEST_REQUIRE_PYPDF") == "1":
            self.fail(message + " (MNX_TEST_REQUIRE_PYPDF=1)")
        self.skipTest(message)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cli(self, *args: str, extra_env: Optional[Dict[str, str]] = None,
             python: Optional[str] = None) -> subprocess.CompletedProcess:
        drop = ("PYTHONPATH", "MNX_HOME", "MNX_CACHE_DIR", "MNX_UV_BIN", theory.DEV_THEORY_ENV)
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env.update({"HOME": str(self.home), "MNX_HOME": str(self.mnx_home), theory.DEV_THEORY_ENV: ""})
        env.update(extra_env or {})
        return subprocess.run([python or sys.executable, str(LIBRARY_SCRIPT), *args], capture_output=True,
                              text=True, env=env, timeout=120)

    def _json(self, *args: str, code: int = 0, **kwargs: object) -> Dict[str, object]:
        res = self._cli(*args, "--json", **kwargs)
        self.assertEqual(res.returncode, code, res.stderr + res.stdout)
        out = json.loads(res.stdout)
        self.assertEqual(out["ok"], code == 0)
        return out

    def _card(self, card_id: str, spec: Optional[Dict[str, object]] = None, **kwargs: object) -> Path:
        return _write_text(self.cards, f"{card_id}.md", _card_text(card_id, spec, **kwargs))

    def _layers(self, dev: Optional[str] = None) -> List[theory.TheoryLayer]:
        return theory.resolve_theory_layers(self.library, PLUGIN_ROOT, dev_theory_dir=dev, environ={},
                                            home_dir=self.home)

    def test_tc20_bundled_cards_and_deterministic_index(self) -> None:
        for card_id in BUNDLED_CARD_IDS:
            path = BUNDLED_THEORY_DIR / f"{card_id}.md"
            check = theory.validate_theory_card(path)
            self.assertEqual(check.errors, (), card_id)
            self.assertTrue(check.valid)
            self.assertGreaterEqual(len(check.cases), 2)
            self.assertTrue(all(case["passed"] for case in check.cases), check.cases)
            self.assertTrue(path.read_text(encoding="utf-8").isascii(), f"{card_id} must be Canonical English")
        index, invalid = theory.build_theory_index(BUNDLED_THEORY_DIR)
        self.assertEqual(invalid, [])
        on_disk = (BUNDLED_THEORY_DIR / "index.json").read_bytes()
        self.assertEqual(theory.render_index(index).encode("utf-8"), on_disk)
        self.assertNotIn(b"\r", on_disk)
        self.assertEqual(sorted(index), ["cards", "schema_version"])
        cards = index["cards"]
        assert isinstance(cards, list)
        self.assertEqual([c["id"] for c in cards], list(BUNDLED_CARD_IDS))
        for entry in cards:
            self.assertFalse({"generated_at", "updated_at", "mtime"} & set(entry))
        crlf = self.base / "crlf"
        crlf.mkdir()
        for card_id in BUNDLED_CARD_IDS:
            text = (BUNDLED_THEORY_DIR / f"{card_id}.md").read_text(encoding="utf-8")
            (crlf / f"{card_id}.md").write_bytes(("﻿" + text.replace("\n", "\r\n")).encode("utf-8"))
        self.assertEqual(theory.build_theory_index(crlf)[0], index)

        bend = theory.resolve_card(self._layers(), "sheet_metal_bend_allowance").card
        out = theory.evaluate_card(bend, {"thickness": 4, "inner_radius": 8, "k_factor": 0.5, "bend_angle": 90,
                                          "flange_a_outer": 40, "flange_b_outer": 40})
        self.assertAlmostEqual(out.outputs["bend_allowance"], 5 * math.pi, places=9)
        self.assertAlmostEqual(out.outputs["outside_setback"], 12.0, places=9)
        self.assertAlmostEqual(out.outputs["flat_length"], 80 - (24 - 5 * math.pi), places=9)

        fits = theory.resolve_card(self._layers(), "jis_b0401_h7_hole_basis_fits").card
        hole_upper = []
        for size in (2.0, 5.0, 8.0, 15.0, 25.0, 40.0, 65.0, 100.0):
            rows = {code: theory.evaluate_card(fits, {"basic_size": size, "shaft_class": code}).outputs
                    for code in range(1, 8)}
            it6 = rows[2]["shaft_upper_deviation"] - rows[2]["shaft_lower_deviation"]
            for code, row in rows.items():
                width = row["shaft_upper_deviation"] - row["shaft_lower_deviation"]
                self.assertAlmostEqual(width, it6, places=9, msg=f"IT6 width, class {code} at {size} mm")
                self.assertAlmostEqual(row["max_clearance"] - row["min_clearance"],
                                       row["hole_upper_deviation"] + it6, places=9)
            self.assertAlmostEqual(rows[3]["shaft_upper_deviation"], -rows[3]["shaft_lower_deviation"], places=9)
            self.assertLess(rows[1]["shaft_upper_deviation"], 0.0)
            lowers = [rows[code]["shaft_lower_deviation"] for code in (4, 5, 6, 7)]
            self.assertEqual(lowers, sorted(set(lowers)), f"k6 < m6 < n6 < p6 at {size} mm")
            hole_upper.append(rows[1]["hole_upper_deviation"])
        self.assertEqual(hole_upper, sorted(set(hole_upper)))
        with self.assertRaises(theory.TheoryInputError):
            theory.evaluate_card(fits, {"basic_size": 20.0, "shaft_class": 2.5})

    def test_review_repro_jis_fits_full_table_and_size_limits(self) -> None:
        fits = theory.resolve_card(self._layers(), "jis_b0401_h7_hole_basis_fits").card
        # 理由: ISO 286-2 の H7 と g6〜p6（120 mm まで、単位 um）。カードの数表とは別に起こした値で、全 8 区分 x 7 種を固定する
        h7 = (10, 12, 15, 18, 21, 25, 30, 35)
        shafts = {
            1: ((-2, -8), (-4, -12), (-5, -14), (-6, -17), (-7, -20), (-9, -25), (-10, -29), (-12, -34)),
            2: ((0, -6), (0, -8), (0, -9), (0, -11), (0, -13), (0, -16), (0, -19), (0, -22)),
            3: ((3, -3), (4, -4), (4.5, -4.5), (5.5, -5.5), (6.5, -6.5), (8, -8), (9.5, -9.5), (11, -11)),
            4: ((6, 0), (9, 1), (10, 1), (12, 1), (15, 2), (18, 2), (21, 2), (25, 3)),
            5: ((8, 2), (12, 4), (15, 6), (18, 7), (21, 8), (25, 9), (30, 11), (35, 13)),
            6: ((10, 4), (16, 8), (19, 10), (23, 12), (28, 15), (33, 17), (39, 20), (45, 23)),
            7: ((12, 6), (20, 12), (24, 15), (29, 18), (35, 22), (42, 26), (51, 32), (59, 37)),
        }
        sizes = (2.0, 5.0, 8.0, 15.0, 25.0, 40.0, 65.0, 100.0)
        for band, size in enumerate(sizes):
            for code, rows in shafts.items():
                out = theory.evaluate_card(fits, {"basic_size": size, "shaft_class": code}).outputs
                upper, lower = rows[band]
                self.assertAlmostEqual(out["hole_upper_deviation"], h7[band] / 1000.0, places=9)
                self.assertAlmostEqual(out["shaft_upper_deviation"], upper / 1000.0, places=9, msg=f"{code} {size}")
                self.assertAlmostEqual(out["shaft_lower_deviation"], lower / 1000.0, places=9, msg=f"{code} {size}")
        small = theory.evaluate_card(fits, {"basic_size": 0.3, "shaft_class": 1}).outputs
        self.assertAlmostEqual(small["shaft_lower_deviation"], -0.008, places=9)
        with self.assertRaises(theory.TheoryConstraintError):
            theory.evaluate_card(fits, {"basic_size": 150.0, "shaft_class": 1}, allow_out_of_bounds=True)
        with self.assertRaises(theory.TheoryConstraintError):
            theory.evaluate_card(fits, {"basic_size": 0.0, "shaft_class": 1}, allow_out_of_bounds=True)

    def test_tc21_validate_blocks_loose_tolerance_unrun_tables_and_dead_formulas(self) -> None:
        case = _theory_spec()["test_cases"][0]
        assert isinstance(case, dict)
        strain_spec = _theory_spec(
            formulas={"strain": "force / arm / 1000"},
            outputs={"strain": "ratio"},
            test_cases=[dict(case, inputs={"force": 1.0, "arm": 1.0}, expected={"strain": 0.001}, rel_tol=0.0,
                             abs_tol=0.05)],
        )
        deflection_spec = _theory_spec(
            formulas={"deflection": "force / arm"},
            outputs={"deflection": "mm"},
            test_cases=[dict(case, inputs={"force": 4.0, "arm": 100.0}, expected={"deflection": 0.04},
                             rel_tol=0.05)],
        )
        bad_cards = {
            "no_locator": (_card_text("no_locator", source="Test handbook, lever chapter"), "frontmatter.source"),
            "no_cases": (_card_text("no_cases", _theory_spec(test_cases=[])), "at least 1 worked example"),
            "loose_abs": (_card_text("loose_abs", strain_spec), "abs_tol: 0.05 is above the limit 2e-05"),
            "loose_rel": (_card_text("loose_rel", deflection_spec), "rel_tol: 0.05 is above the limit 0.02"),
            "wrong_factor": (_card_text("wrong_factor", _theory_spec(formulas={"moment": "2 * force * arm"})),
                             "does not match the source value 200.0"),
            "hidden_table": (_card_text("hidden_table", _theory_spec(
                tables={"factor": {"kind": "linear_1d", "points": [[0, 1], [1000, 2]]}},
                formulas={"moment": "force * arm * (interp('factor', force) if force > 500 else 1.0)"},
            )), "tables.factor: no test case evaluates this table"),
            "dead_formula": (_card_text("dead_formula", _theory_spec(
                formulas={"moment": "force * arm", "spare": "force * 2"}
            )), "formulas.spare: is not used by any output"),
            "hidden_formula": (_card_text("hidden_formula", _theory_spec(
                formulas={"moment": "force * arm * (boost if force > 500 else 1.0)", "boost": "1 + force / 1e4"}
            )), "formulas.boost: no test case evaluates this formula"),
        }
        for card_id, (text, fragment) in bad_cards.items():
            path = _write_text(self.cards, f"{card_id}.md", text)
            with self.subTest(card=card_id):
                check = theory.validate_theory_card(path)
                self.assertFalse(check.valid)
                self.assertTrue(any(fragment in e for e in check.errors), check.errors)
                out = self._json("theory", "validate", str(path), code=1)
                self.assertTrue(any(fragment in e for e in out["errors"]), out)
                out = self._json("theory", "register", str(path), code=1)
                self.assertTrue(any(fragment in e for e in out["errors"]), out)
                self.assertFalse((self.user_dir / f"{card_id}.md").exists())
        limit_ok = _theory_spec(
            formulas={"strain": "force / arm / 1000"},
            outputs={"strain": "ratio"},
            test_cases=[dict(case, inputs={"force": 1.0, "arm": 1.0}, expected={"strain": 0.001}, rel_tol=0.0,
                             abs_tol=2e-5)],
        )
        self.assertTrue(theory.check_card_text(_card_text("limit_ok", limit_ok), expected_id="limit_ok").valid)
        zero_ok = _theory_spec(test_cases=[case, dict(case, name="zero", inputs={"force": 0.0},
                                                      expected={"moment": 0.0}, rel_tol=0.0, abs_tol=1e-6)])
        self.assertTrue(theory.check_card_text(_card_text("zero_ok", zero_ok), expected_id="zero_ok").valid)
        zero_loose = _theory_spec(test_cases=[case, dict(case, name="zero", inputs={"force": 0.0},
                                                         expected={"moment": 0.0}, rel_tol=0.0, abs_tol=2e-6)])
        self.assertFalse(theory.check_card_text(_card_text("zero_loose", zero_loose), expected_id="zero_loose").valid)
        taken = _theory_spec(
            tables={"factor": {"kind": "linear_1d", "points": [[0, 1], [1000, 2]]}},
            formulas={"moment": "force * arm * (interp('factor', force) if force > 500 else 1.0)"},
            test_cases=[case, dict(case, name="high_force", inputs={"force": 600.0, "arm": 10.0},
                                   expected={"moment": 9600.0})],
        )
        self.assertTrue(theory.check_card_text(_card_text("taken", taken), expected_id="taken").valid)

    def test_tc22_register_overwrite_and_signature_conflicts(self) -> None:
        fenced = (
            "How a card block looks:\n\n"
            "````markdown\n```json mnx-theory\n{\"variables\": {}}\n```\n````\n\n"
            "```python\nprint('not the spec block')\n```\n\n"
        )
        lever = self._card("lever_moment", body_before=fenced)
        self.dev_dir.mkdir()
        out = self._json("theory", "register", str(lever))
        self.assertEqual((out["layer"], out["id"], out["overwritten"]), ("user", "lever_moment", False))
        out = self._json("theory", "register", str(lever), "--dest", "dev", "--dev-theory-dir", str(self.dev_dir))
        self.assertEqual(out["layer"], "dev")
        for directory in (self.user_dir, self.dev_dir):
            self.assertEqual((directory / "lever_moment.md").read_bytes(), lever.read_bytes())
            index, _ = theory.build_theory_index(directory)
            self.assertEqual((directory / "index.json").read_text(encoding="utf-8"), theory.render_index(index))
            self.assertEqual([c["id"] for c in index["cards"]], ["lever_moment"])

        out = self._json("theory", "register", str(lever), code=1)
        self.assertIn("--overwrite", out["error"])
        out = self._json("theory", "register", str(lever), "--overwrite")
        self.assertTrue(out["overwritten"])

        twin = self._card("lever_moment_fdm", processes=("fdm",), title="Lever moment for FDM parts")
        out = self._json("theory", "register", str(twin), code=1)
        self.assertIn("lever_moment", out["error"])
        self.assertFalse((self.user_dir / "lever_moment_fdm.md").exists())
        out = self._json("theory", "register", str(twin), "--allow-parallel-topic")
        self.assertEqual(out["parallel_topics"], ["lever_moment"])
        other_topic = self._card("lever_moment_beam", topics=("lever", "beam"))
        self.assertEqual(self._cli("theory", "register", str(other_topic)).returncode, 0)

        self.assertTrue(theory.processes_overlap(["all"], ["fdm"]))
        self.assertTrue(theory.processes_overlap(["laser"], ["all"]))
        self.assertTrue(theory.processes_overlap(["fdm", "laser"], ["laser"]))
        self.assertFalse(theory.processes_overlap(["fdm"], ["laser"]))
        laser_dir = self.base / "laser_only"
        laser_dir.mkdir()
        laser_layer = theory.TheoryLayer("dev", laser_dir)
        theory.register_card(self._card("lever_moment_laser", processes=("laser",)), laser_layer)
        theory.register_card(twin, laser_layer)
        index, _ = theory.build_theory_index(laser_dir)
        self.assertEqual([c["id"] for c in index["cards"]], ["lever_moment_fdm", "lever_moment_laser"])
        with self.assertRaises(theory.TheoryError):
            theory.register_card(lever, theory.TheoryLayer("bundled", laser_dir))

    def test_tc23_three_layer_resolution_and_disabling_layer_3(self) -> None:
        bundled_text = (BUNDLED_THEORY_DIR / "beam_cantilever_rect.md").read_text(encoding="utf-8")
        title = "title: Cantilever beam with a rectangular section and an end load (linear theory)"
        self.assertIn(title, bundled_text)
        _write_text(self.user_dir, "beam_cantilever_rect.md", bundled_text.replace(title, title + " - user copy"))
        _write_text(self.dev_dir, "beam_cantilever_rect.md", bundled_text.replace(title, title + " - dev copy"))
        _write_text(self.dev_dir, "dev_only_lever.md", _card_text("dev_only_lever"))
        inputs = json.dumps({"tip_force": 10, "beam_length": 100, "section_width": 10, "section_height": 5,
                             "elastic_modulus": 200000})
        dev_env = {theory.DEV_THEORY_ENV: str(self.dev_dir)}
        out = self._json("theory", "eval", "beam_cantilever_rect", "--inputs", inputs, extra_env=dev_env)
        self.assertEqual((out["layer"], out["overrides_layers"], out["status"]), ("user", ["bundled", "dev"],
                                                                                   "calculated"))
        out = self._json("theory", "search", "--query", "cantilever", extra_env=dev_env)
        self.assertEqual([(r["id"], r["layer"], r["overrides_layers"]) for r in out["results"]],
                         [("beam_cantilever_rect", "user", ["bundled", "dev"])])
        self.assertTrue(out["results"][0]["title"].endswith("user copy"))
        out = self._json("show", "theory", "beam_cantilever_rect", extra_env=dev_env)
        self.assertEqual(out["card"]["layer"], "user")
        listed = self._json("list", "--kind", "theory", extra_env=dev_env)["theory"]
        self.assertEqual(
            [(c["id"], c["layer"], c["effective"]) for c in listed if c["id"] == "beam_cantilever_rect"],
            [("beam_cantilever_rect", "user", True), ("beam_cantilever_rect", "bundled", False),
             ("beam_cantilever_rect", "dev", False)],
        )

        self.assertEqual([r["id"] for r in self._json("theory", "search", "--topic", "lever",
                                                      extra_env=dev_env)["results"]], ["dev_only_lever"])
        for env, args in (({theory.DEV_THEORY_ENV: ""}, ()), (dev_env, ("--dev-theory-dir", ""))):
            with self.subTest(env=env, args=args):
                out = self._json("theory", "search", "--topic", "lever", *args, extra_env=env)
                self.assertEqual(out["results"], [])
                self.assertEqual([layer["layer"] for layer in out["layers"]], ["user", "bundled"])
                self._json("theory", "eval", "dev_only_lever", "--inputs", LEVER_INPUTS, *args, extra_env=env,
                           code=1)
        out = self._json("theory", "eval", "dev_only_lever", "--inputs", LEVER_INPUTS, "--dev-theory-dir",
                         str(self.dev_dir))
        self.assertEqual((out["layer"], out["outputs"]["moment"]["value"]), ("dev", 200.0))

        self.assertEqual([layer.name for layer in self._layers("")], ["user", "bundled"])
        with self.assertRaises(theory.TheoryNotFoundError):
            self._layers(str(self.base / "missing"))
        with self.assertRaises(theory.TheoryError):
            self._layers(str(BUNDLED_THEORY_DIR))
        with self.assertRaises(theory.TheoryError):
            self._layers("~/.monozukuri/theory")
        auto = theory.resolve_dev_theory_dir(PLUGIN_ROOT, environ={}, home_dir=self.home)
        workspace_dev = REPO_ROOT.parent / "research" / "mech_theory"
        expected = workspace_dev.resolve() if REPO_ROOT.name == "repo" and workspace_dev.is_dir() else None
        self.assertEqual(auto, expected)

    def test_tc24_search_order_process_all_and_limit(self) -> None:
        layer = theory.TheoryLayer("user", self.user_dir)
        specs = {
            "lever_all": dict(processes=("all",), title="Lever moment for any process"),
            "lever_fdm": dict(processes=("fdm",), title="Lever moment"),
            "lever_fdm_laser": dict(processes=("fdm", "laser"), topics=("lever", "cut_arm"), title="Lever"),
            "lever_laser": dict(processes=("laser",), topics=("lever", "laser_arm"), title="Lever moment"),
            "plate_fdm": dict(processes=("fdm",), topics=("plate",), title="Plate moment"),
        }
        for card_id, kwargs in specs.items():
            theory.register_card(self._card(card_id, **kwargs), layer, allow_parallel_topic=True)
        args = ("theory", "search", "--process", "fdm", "--topic", "lever", "--query", "lever moment")
        full = self._json(*args, "--limit", "50")["results"]
        self.assertEqual([r["id"] for r in full], ["lever_all", "lever_fdm", "lever_fdm_laser"])
        scores = [r["score"] for r in full]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(scores[0], scores[1])
        self.assertGreater(scores[1], scores[2])
        first = self._json(*args, "--limit", "2")
        self.assertEqual([r["id"] for r in first["results"]], ["lever_all", "lever_fdm"])
        self.assertEqual(self._json(*args, "--limit", "2"), first)
        self.assertEqual([r["id"] for r in self._json("theory", "search", "--process", "laser", "--topic",
                                                      "lever")["results"]],
                         ["lever_all", "lever_fdm_laser", "lever_laser"])
        everything = self._json("theory", "search", "--process", "fdm")["results"]
        self.assertIn("beam_cantilever_rect", [r["id"] for r in everything])
        self.assertNotIn("sheet_metal_bend_allowance", [r["id"] for r in everything])
        self.assertEqual([r["id"] for r in self._json("theory", "search", "--domain", "manufacturing_dfm")["results"]],
                         ["sheet_metal_bend_allowance"])
        self.assertEqual(self._json("theory", "search", "--query", "zzzz")["results"], [])
        _write_text(self.user_dir, "broken_card.md", "no front matter\n")
        out = self._json("theory", "search", "--query", "lever")
        self.assertEqual([c["id"] for c in out["invalid_cards"]], ["broken_card"])
        hits, _ = theory.search_cards(self._layers(), query="lever moment", limit=50)
        tied = [h for h in hits if h.score == hits[0].score]
        self.assertEqual([h.card.id for h in tied], sorted(h.card.id for h in tied))

    def test_tc25_eval_blocks_unchecked_cards_unknown_inputs_and_out_of_range(self) -> None:
        bend_inputs = json.dumps({"thickness": 2, "inner_radius": 2, "k_factor": 0.44, "bend_angle": 60,
                                  "flange_a_outer": 40, "flange_b_outer": 40})
        out = self._json("theory", "eval", "sheet_metal_bend_allowance", "--inputs", bend_inputs)
        self.assertEqual((out["status"], out["warnings"], out["layer"]), ("calculated", [], "bundled"))
        self.assertAlmostEqual(out["outputs"]["bend_allowance"]["value"], 3.01593, places=4)
        self.assertEqual(out["outputs"]["bend_allowance"]["unit"], "mm")
        self.assertEqual(out["outputs"]["flat_length"]["value"],
                         out["inputs"]["flange_a_outer"]["value"] + out["inputs"]["flange_b_outer"]["value"]
                         - out["outputs"]["bend_deduction"]["value"])

        _write_text(self.user_dir, "lever_moment.md", _card_text("lever_moment"))
        self.assertEqual(self._json("theory", "eval", "lever_moment", "--inputs", '{"force": 3}')["outputs"],
                         {"moment": {"value": 60.0, "unit": "N_mm"}})
        _write_text(self.user_dir, "lever_moment.md",
                    _card_text("lever_moment", _theory_spec(formulas={"moment": "2 * force * arm"})))
        out = self._json("theory", "eval", "lever_moment", "--inputs", LEVER_INPUTS, code=1)
        self.assertTrue(any("does not match the source value" in e for e in out["errors"]), out)
        _write_text(self.user_dir, "sheet_metal_bend_allowance.md",
                    (BUNDLED_THEORY_DIR / "sheet_metal_bend_allowance.md").read_text(encoding="utf-8")
                    .replace("\"rel_tol\": 0.0001", "\"rel_tol\": 0.5"))
        self._json("theory", "eval", "sheet_metal_bend_allowance", "--inputs", bend_inputs, code=1)
        (self.user_dir / "sheet_metal_bend_allowance.md").unlink()
        _write_text(self.user_dir, "lever_moment.md", _card_text("lever_moment"))

        rejected = [
            ('{"force": 10, "arms": 20}', "inputs.arms: unknown input"),
            ('{"arm": 20}', "inputs.force: is required"),
            ('{"force": true}', "inputs.force: must be a finite number"),
            ('{"force": 1e400}', "inputs.force: must be a finite number"),
            ('{"force": 1001}', "outside the card's range"),
            ('{"force": -0.5, "arm": 0.5}', "--allow-out-of-bounds"),
        ]
        for raw, fragment in rejected:
            with self.subTest(inputs=raw):
                res = self._cli("theory", "eval", "lever_moment", "--inputs", raw, "--json")
                self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
                self.assertTrue(any(fragment in e for e in json.loads(res.stdout)["errors"]), res.stdout)
        out = self._json("theory", "eval", "lever_moment", "--inputs", '{"force": 1001, "arm": 0.5}',
                         "--allow-out-of-bounds")
        self.assertEqual((out["status"], out["outputs"]["moment"]["value"]), ("provisional", 500.5))
        self.assertEqual(len(out["warnings"]), 2)
        self.assertTrue(all("outside the card's range" in w for w in out["warnings"]))
        self._json("theory", "eval", "lever_moment", "--inputs", '{"force": 1, "arms": 1}', "--allow-out-of-bounds",
                   code=1)
        card = theory.resolve_card(self._layers(), "lever_moment").card
        with self.assertRaises(theory.TheoryBoundsError):
            theory.evaluate_card(card, {"force": 1001})
        with self.assertRaises(theory.TheoryInputError):
            theory.evaluate_card(card, [("force", 1)])

    def _inspect_pdfs(self) -> Tuple[Path, Path]:
        filler = "Workshop notes on general practice, safety briefings and the history of the trade."
        pages = [
            ["Contents", "1 Introduction", "2 Forming", "3 Charts", filler],
            [filler, filler],
            ["Bend allowance for a 90 degree bend", "Eq. 4: BA = A (R + K T)", "Table 2 K-factor by material",
             "Example 1: T = 2 mm, R = 3 mm gives a bend allowance of 6.4 mm"],
            ["Bend allowance worked example", "Example 2: T = 1.5 mm, R = 2 mm", "Table 3 bend allowance values"],
            [filler, filler],
            ["Chart: setback and bend allowance, Table 4", "T = 2 mm, 4 mm, 6 mm"],
            [filler],
            [filler, "End of notes"],
        ]
        pdf = self.base / "notes.pdf"
        pdf.write_bytes(_pdf_bytes(pages, outline=[("1 Introduction", 1), ("2 Forming", 3), ("3 Charts", 6)]))
        scan = self.base / "scan.pdf"
        scan.write_bytes(_pdf_bytes([[], [], []], image_only=True))
        return pdf, scan

    def test_tc26_inspect_images_unsupported_files_and_missing_pypdf(self) -> None:
        pdf, _ = self._inspect_pdfs()
        png = self.base / "fig.png"
        png.write_bytes(_png_bytes(640, 480))
        jpg = self.base / "photo.jpg"
        jpg.write_bytes(_jpeg_bytes(320, 200))
        fake_png = self.base / "fake.png"
        fake_png.write_bytes(b"not an image")

        for path, size in ((png, (640, 480)), (jpg, (320, 200))):
            out = self._json("theory", "inspect", str(path))
            self.assertEqual((out["kind"], out["text_layer"], out["width"], out["height"]), ("image", False) + size)
            self.assertIn("multimodal", out["guidance"])
        self._json("theory", "inspect", str(fake_png), code=1)
        self._json("theory", "inspect", str(self.base / "missing.pdf"), code=1)
        _write_text(self.base, "notes.txt", "text")
        self._json("theory", "inspect", str(self.base / "notes.txt"), code=1)

        blocked = {"pypdf": None}
        saved = {name: sys.modules.get(name) for name in blocked}
        sys.modules.update(blocked)
        try:
            with self.assertRaises(theory.TheoryInspectError) as ctx:
                theory.inspect_source(pdf, venv_python_hint="/opt/mnx/venv/bin/python")
            self.assertIn("/opt/mnx/venv/bin/python", str(ctx.exception))
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        runner = (
            "import runpy, sys\n"
            "sys.modules['pypdf'] = None\n"
            "sys.argv = [sys.argv[1]] + sys.argv[2:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MNX_HOME")}
        env.update(HOME=str(self.home), MNX_HOME=str(self.mnx_home))
        res = subprocess.run([sys.executable, "-c", runner, str(LIBRARY_SCRIPT), "theory", "inspect", str(pdf),
                              "--json"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertIn("pypdf is not installed", json.loads(res.stdout)["error"])
        self.assertIn("venv", json.loads(res.stdout)["error"])

    def test_tc26_inspect_pdf_excerpt_scan_range_and_encryption(self) -> None:
        pdf, scan = self._inspect_pdfs()
        py = self._pypdf_python_or_skip()
        out = self._json("theory", "inspect", str(pdf), "--query", "bend allowance", python=py)
        self.assertEqual((out["kind"], out["page_count"], out["text_layer"], out["selected_by"]),
                         ("pdf", 8, True, "query"))
        chosen = [p["page"] for p in out["pages"]]
        self.assertEqual(chosen, [3, 4, 6])
        self.assertTrue(2 <= len(chosen) <= 5)
        self.assertIn("Eq. 4", out["pages"][0]["text"])
        self.assertEqual([(o["title"], o["page"]) for o in out["outline"]],
                         [("1 Introduction", 1), ("2 Forming", 3), ("3 Charts", 6)])
        out = self._json("theory", "inspect", str(pdf), "--max-pages", "2", python=py)
        self.assertEqual((out["selected_by"], [p["page"] for p in out["pages"]]), ("engineering_signals", [3, 4]))
        out = self._json("theory", "inspect", str(pdf), "--pages", "6-7", python=py)
        self.assertEqual((out["selected_by"], [p["page"] for p in out["pages"]]), ("pages", [6, 7]))

        out = self._json("theory", "inspect", str(scan), python=py)
        self.assertEqual((out["text_layer"], out["image_count"]), (False, 3))
        self.assertIn("scanned", out["guidance"])

        out = self._json("theory", "inspect", str(pdf), "--pages", "999", python=py, code=1)
        self.assertIn("beyond the last page 8", out["error"])
        encrypted = self.base / "locked.pdf"
        made = subprocess.run([py, "-I", "-c", ENCRYPT_PDF_SCRIPT, str(pdf), str(encrypted)], capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(made.returncode, 0, made.stderr)
        out = self._json("theory", "inspect", str(encrypted), python=py, code=1)
        self.assertIn("encrypted", out["error"])
        counter = (
            "import runpy, sys, pypdf\n"
            "calls = []\n"
            "original = pypdf.PageObject.extract_text\n"
            "def counting(self, *args, **kwargs):\n"
            "    calls.append(1)\n"
            "    return original(self, *args, **kwargs)\n"
            "pypdf.PageObject.extract_text = counting\n"
            "sys.argv = sys.argv[1:]\n"
            "try:\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "finally:\n"
            "    sys.stderr.write('extract_calls=%d\\n' % len(calls))\n"
        )
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MNX_HOME")}
        env.update(HOME=str(self.home), MNX_HOME=str(self.mnx_home))
        for args, calls in ((("--pages", "6-7"), 2), (("--query", "bend allowance"), 8)):
            res = subprocess.run([py, "-c", counter, str(LIBRARY_SCRIPT), "theory", "inspect", str(pdf), *args,
                                  "--json"], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn(f"extract_calls={calls}", res.stderr)
        out = self._json("theory", "inspect", str(scan), "--pages", "2", python=py)
        self.assertEqual((out["text_layer"], out["image_count"]), (False, 1))
        broken = self.base / "broken.pdf"
        broken.write_bytes(b"%PDF-1.4\nthis is not a pdf body\n")
        self._json("theory", "inspect", str(broken), python=py, code=1)

    def test_tc27_cli_all_subcommands_exit_codes_and_rogue_pythonpath(self) -> None:
        good = self._card("lever_moment")
        bad = self._card("lever_bad", _theory_spec(formulas={"moment": "3 * force * arm"}))
        png = self.base / "fig.png"
        png.write_bytes(_png_bytes(8, 8))
        material = self.base / "petg.json"
        material.write_text(json.dumps(_material()), encoding="utf-8")
        rogue = self.base / "rogue" / "mnx_core"
        rogue.mkdir(parents=True)
        (rogue / "__init__.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
        poisoned = {"PYTHONPATH": f"{rogue.parent}{os.pathsep}{PLUGIN_PYTHON_DIR}"}
        cases = [
            (("put", "materials", str(material), "--json"), 0),
            (("list", "--json"), 0),
            (("list", "--kind", "theory", "--json"), 0),
            (("list", "--kind", "spells"), 2),
            (("show", "theory", "beam_cantilever_rect", "--json"), 0),
            (("show", "theory", "no_such_card", "--json"), 1),
            (("show", "theory", "Bad-Id", "--json"), 1),
            (("show", "materials", "petg_generic", "--json"), 0),
            (("validate", str(good), "--json"), 0),
            (("validate", str(bad), "--json"), 1),
            (("validate", str(material), "--json"), 0),
            (("validate", str(good), "--kind", "materials", "--json"), 1),
            (("snapshot-fab", "--material", "petg_generic", "--json"), 0),
            (("theory", "validate", str(good), "--json"), 0),
            (("theory", "validate", str(bad), "--json"), 1),
            (("theory", "validate", str(self.base / "missing.md"), "--json"), 1),
            (("theory", "register", str(good), "--json"), 0),
            (("theory", "register", str(good), "--json"), 1),
            (("theory", "register", str(good), "--overwrite", "--json"), 0),
            (("theory", "register", str(good), "--dest", "dev", "--json"), 1),
            (("theory", "register", str(good), "--dest", "bundled"), 2),
            (("theory", "register", str(good), "--lock-timeout", "0"), 2),
            (("theory", "search", "--json"), 0),
            (("theory", "search", "--query", "zzzz", "--json"), 0),
            (("theory", "search", "--process", "fdm", "--domain", "strength_materials", "--json"), 0),
            (("theory", "search", "--limit", "0"), 2),
            (("theory", "search", "--limit", "51"), 2),
            (("theory", "search", "--domain", "astrology"), 2),
            (("theory", "search", "--process", "all"), 2),
            (("theory", "eval", "lever_moment", "--inputs", LEVER_INPUTS, "--json"), 0),
            (("theory", "eval", "lever_moment", "--inputs", '{"force": 5000}', "--json"), 1),
            (("theory", "eval", "lever_moment", "--inputs", '{"force": 5000}', "--allow-out-of-bounds", "--json"), 0),
            (("theory", "eval", "no_such_card", "--inputs", LEVER_INPUTS, "--json"), 1),
            (("theory", "eval", "lever_moment"), 2),
            (("theory", "eval", "lever_moment", "--inputs", "[1, 2]"), 2),
            (("theory", "eval", "lever_moment", "--inputs", '{"force": 1, "force": 2}'), 2),
            (("theory", "eval", "lever_moment", "--inputs", '{"force": NaN}'), 2),
            (("theory", "inspect", str(png), "--json"), 0),
            (("theory", "inspect", str(self.base / "missing.pdf"), "--json"), 1),
            (("theory", "inspect", str(png), "--pages", "0"), 2),
            (("theory", "inspect", str(png), "--pages", "1-11"), 2),
            (("theory", "inspect", str(png), "--pages", "3-1"), 2),
            (("theory", "inspect", str(png), "--max-pages", "11"), 2),
            (("theory", "list"), 2),
            (("theory",), 2),
            (("list", "--dev-theory-dir", str(self.base / "nope"), "--json"), 1),
            (("list", "--dev-theory-dir", "~/.monozukuri/theory", "--json"), 1),
        ]
        for args, code in cases:
            with self.subTest(args=args):
                res = self._cli(*args, extra_env=poisoned)
                self.assertEqual(res.returncode, code, res.stderr + res.stdout)
                if "--json" in args and code != 2:
                    self.assertEqual(json.loads(res.stdout)["ok"], code == 0)
        self.assertFalse((self.home / ".monozukuri").exists())
        listed = self._json("list")
        self.assertEqual([(r["kind"], r["id"]) for r in listed["records"]], [("materials", "petg_generic")])
        self.assertEqual([c["id"] for c in listed["theory"]], ["lever_moment"] + list(BUNDLED_CARD_IDS))

        lock = env_setup.SetupFileLock(self.user_dir / theory.LOCK_FILENAME, self.user_dir / theory.LOCK_INFO_FILENAME,
                                       timeout_sec=5.0)
        with lock:
            started = time.monotonic()
            res = self._cli("theory", "register", str(good), "--overwrite", "--lock-timeout", "0.2", "--json")
            elapsed = time.monotonic() - started
        self.assertEqual(res.returncode, 11, res.stderr + res.stdout)
        self.assertLess(elapsed, 10.0)

    def test_tc29_constraints_between_variables_and_new_units(self) -> None:
        check = theory.check_card_text(_card_text("cylinder_pull", _cylinder_spec(), topics=("cylinder",)))
        self.assertEqual(check.errors, ())
        assert check.card is not None
        self.assertEqual(check.card.to_dict()["constraints"], ["rod_diameter < bore_diameter", "rod_ratio <= 0.8"])
        thermal = _theory_spec(
            variables={
                "power": {"desc": "Heat loss", "unit": "W", "min": 0.0, "max": 500.0},
                "resistance": {"desc": "Thermal resistance", "unit": "K_per_W", "min": 0.01, "max": 10.0},
                "flow": {"desc": "Fan air flow", "unit": "m3_per_h", "min": 1.0, "max": 1000.0},
            },
            formulas={"rise": "power * resistance", "air_flow": "flow * 1000 / 60"},
            outputs={"rise": "K", "air_flow": "L_per_min"},
            test_cases=[{"name": "fan", "source_ref": "p. 4, Example 2",
                         "inputs": {"power": 50.0, "resistance": 0.4, "flow": 60.0},
                         "expected": {"rise": 20.0, "air_flow": 1000.0}, "rel_tol": 0.001}],
        )
        self.assertEqual(theory.check_card_text(_card_text("enclosure_heat", thermal)).errors, ())

        case = _cylinder_spec()["test_cases"][0]
        assert isinstance(case, dict)
        bad = {
            "empty": (_cylinder_spec(constraints=[]), "constraints: must be a non-empty array"),
            "not_text": (_cylinder_spec(constraints=[1]), "constraints[0]: must be a non-empty condition string"),
            "duplicate": (_cylinder_spec(constraints=["rod_diameter < bore_diameter"] * 2),
                          "constraints[1]: duplicate condition"),
            "number": (_cylinder_spec(constraints=["bore_diameter - rod_diameter"]), "constraints[0]: a condition"),
            "if_else": (_cylinder_spec(constraints=["rod_diameter < (bore_diameter if pressure > 0.5 else 10)"]),
                        "'a if c else b' is not allowed in a constraint"),
            "no_names": (_cylinder_spec(constraints=["1 < 2"]), "must use at least one variable or formula"),
            "unknown": (_cylinder_spec(constraints=["stroke < 100"]), "constraints[0]: unknown names ['stroke']"),
            "unknown_table": (_cylinder_spec(constraints=["rod_diameter < lookup('max_rod', bore_diameter)"]),
                              "constraints[0]: unknown tables ['max_rod']"),
            "case_breaks": (_cylinder_spec(test_cases=[dict(case, inputs={"bore_diameter": 10.0, "rod_diameter": 20.0,
                                                                           "pressure": 0.5})]),
                            "inputs break constraint 'rod_diameter < bore_diameter'"),
            "skipped_formula": (_cylinder_spec(constraints=["bore_diameter > 0 or rod_ratio <= 0.8"]),
                                "formulas.rod_ratio: no test case evaluates this formula"),
            "gate_only_variable": (_cylinder_spec(
                variables=dict(_cylinder_spec()["variables"],
                               stroke={"desc": "Stroke", "unit": "mm", "min": 1.0, "max": 500.0, "default": 50.0}),
                constraints=["stroke <= 20 * bore_diameter"],
            ), "variables.stroke: is not used by any output formula"),
            "dead": (_cylinder_spec(formulas=dict(_cylinder_spec()["formulas"], spare="bore_diameter * 2")),
                     "formulas.spare: is not used by any output or constraint"),
        }
        for name, (spec, needle) in bad.items():
            with self.subTest(name=name):
                errors = theory.check_card_text(_card_text("bad_card", spec)).errors
                self.assertTrue(any(needle in e for e in errors), errors)

        _write_text(self.user_dir, "cylinder_pull.md", _card_text("cylinder_pull", _cylinder_spec()))
        ok = self._json("theory", "eval", "cylinder_pull", "--inputs",
                        '{"bore_diameter": 40, "rod_diameter": 16, "pressure": 0.5}')
        self.assertAlmostEqual(ok["outputs"]["pull_force"]["value"], 527.788, places=2)
        for inputs in ('{"bore_diameter": 10, "rod_diameter": 20, "pressure": 0.5}',
                       '{"bore_diameter": 400, "rod_diameter": 380, "pressure": 0.5}'):
            with self.subTest(inputs=inputs):
                out = self._json("theory", "eval", "cylinder_pull", "--inputs", inputs, "--allow-out-of-bounds",
                                 code=1)
                self.assertTrue(any("inputs break constraint" in e for e in out["errors"]), out)
        card = theory.resolve_card(self._layers(), "cylinder_pull").card
        with self.assertRaises(theory.TheoryConstraintError) as ctx:
            theory.evaluate_card(card, {"bore_diameter": 20.0, "rod_diameter": 18.0, "pressure": 0.5})
        self.assertEqual(ctx.exception.errors, ("inputs break constraint 'rod_ratio <= 0.8'",))
        zero_bore = {"bore_diameter": 0.0, "rod_diameter": 10.0, "pressure": 0.5}
        for order in (["rod_diameter < bore_diameter", "rod_ratio <= 0.8"],
                      ["rod_ratio <= 0.8", "rod_diameter < bore_diameter"]):
            with self.subTest(order=order):
                check = theory.check_card_text(_card_text("cylinder_pull", _cylinder_spec(constraints=order)))
                assert check.card is not None
                with self.assertRaises(theory.TheoryConstraintError) as ctx:
                    theory.evaluate_card(check.card, zero_bore, allow_out_of_bounds=True)
                self.assertEqual(ctx.exception.errors, ("inputs break constraint 'rod_diameter < bore_diameter'",))
        with self.assertRaises(theory.TheoryEvalError):
            theory.evaluate_card(
                theory.check_card_text(_card_text("cylinder_pull", _cylinder_spec(
                    constraints=["rod_ratio <= 0.8"]))).card,
                zero_bore, allow_out_of_bounds=True,
            )

    def test_tc30_integer_and_binary_variables(self) -> None:
        check = theory.check_card_text(_card_text("bolt_group", _fastener_spec(), topics=("preload",)))
        self.assertEqual(check.errors, ())
        variables = _fastener_spec()["variables"]
        assert isinstance(variables, dict)
        case = _fastener_spec()["test_cases"][0]
        assert isinstance(case, dict)

        def with_var(name: str, **changes: object) -> Dict[str, object]:
            spec = dict(variables[name])
            spec.update(changes)
            return _fastener_spec(variables=dict(variables, **{name: spec}))

        bad = {
            "flag_type": (with_var("n_fasteners", integer="yes"), "variables.n_fasteners.integer: must be true or false"),
            "binary_range": (with_var("separation_critical", max=2), "a binary variable takes 0 or 1"),
            "binary_min": (with_var("separation_critical", min=1, default=1), "a binary variable takes 0 or 1"),
            "binary_not_integer": (with_var("separation_critical", integer=False),
                                   "a binary variable is a whole number"),
            "fraction_min": (with_var("n_fasteners", min=0.5), "variables.n_fasteners.min: 0.5 is not a whole number"),
            "fraction_default": (with_var("n_fasteners", default=2.5),
                                 "variables.n_fasteners.default: 2.5 is not a whole number"),
            "case_fraction": (_fastener_spec(test_cases=[dict(case, inputs={"preload": 1000.0, "n_fasteners": 1.5})]),
                              "inputs.n_fasteners: 1.5 must be a whole number"),
            "case_flag": (_fastener_spec(test_cases=[dict(case, inputs={"preload": 1000.0, "n_fasteners": 2,
                                                                         "separation_critical": 0.3})]),
                          "inputs.separation_critical: 0.3 must be 0 or 1"),
        }
        for name, (spec, needle) in bad.items():
            with self.subTest(name=name):
                errors = theory.check_card_text(_card_text("bad_card", spec)).errors
                self.assertTrue(any(needle in e for e in errors), errors)

        _write_text(self.user_dir, "bolt_group.md", _card_text("bolt_group", _fastener_spec()))
        out = self._json("theory", "eval", "bolt_group", "--inputs", '{"preload": 1000, "n_fasteners": 3}')
        self.assertEqual((out["status"], out["outputs"]["total_preload"]["value"]), ("calculated", 3000.0))
        out = self._json("theory", "eval", "bolt_group", "--inputs", '{"preload": 1000, "n_fasteners": 12}', code=1)
        self.assertTrue(any("outside the card's range" in e for e in out["errors"]), out)
        out = self._json("theory", "eval", "bolt_group", "--inputs", '{"preload": 1000, "n_fasteners": 12}',
                         "--allow-out-of-bounds")
        self.assertEqual(out["status"], "provisional")
        for inputs, needle in (('{"preload": 1000, "n_fasteners": 1.5}', "must be a whole number"),
                               ('{"preload": 1000, "n_fasteners": 2, "separation_critical": 0.3}', "must be 0 or 1"),
                               ('{"preload": 1000, "n_fasteners": 2, "separation_critical": 2}', "must be 0 or 1")):
            with self.subTest(inputs=inputs):
                out = self._json("theory", "eval", "bolt_group", "--inputs", inputs, "--allow-out-of-bounds", code=1)
                self.assertTrue(any(needle in e for e in out["errors"]), out)

    def test_tc31_inspect_warns_on_garbled_text_and_keeps_stderr_quiet(self) -> None:
        dense = "Tolerance +0.012 -0.004 +0.018 -0.007 +0.021 -0.009"
        long_text = "Shaft fits for general machine parts and their usual allowances. " * 40
        texts = {0: dense.replace("+", "\u02b4").replace("-", "\u02b5"), 1: "Fit H7 with one sign \u02b4 only",
                 2: long_text + "\u02b4" * 12, 3: long_text + "\u02b4" * 5, 4: "Private \ue000\ue001\ue002 glyphs"}
        excerpts = [{"page": i + 1} for i in range(5)]
        warning = theory._text_quality_warning(excerpts, texts)
        assert warning is not None
        self.assertIn("Pages [1, 3, 5]", warning)
        self.assertIn("U+02B4", warning)
        self.assertIn("U+E000", warning)
        self.assertIsNone(theory._text_quality_warning([{"page": 2}], texts))
        self.assertIsNone(theory._text_quality_warning([{"page": 1}], {0: "Tolerance \u03c3 = 120 MPa, \u03c4 = 80 MPa"}))

        py = self._pypdf_python_or_skip()
        pdf = self.base / "fits.pdf"
        pdf.write_bytes(_pdf_bytes([[dense, dense], ["Plain page without signs"]], outline=[("Fits", 1)],
                                   outline_fit=b"/NoSuchFit 0"))
        garble = (
            "import runpy, sys, pypdf\n"
            "original = pypdf.PageObject.extract_text\n"
            "def garbled(self, *args, **kwargs):\n"
            "    return original(self, *args, **kwargs).replace('+', '\\u02b4').replace('-', '\\u02b5')\n"
            "pypdf.PageObject.extract_text = garbled\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MNX_HOME")}
        env.update(HOME=str(self.home), MNX_HOME=str(self.mnx_home))
        control = subprocess.run([py, "-I", "-c", "import sys, pypdf; pypdf.PdfReader(sys.argv[1]).outline", str(pdf)],
                                 capture_output=True, text=True, env=env, timeout=120)
        self.assertIn("Unknown destination", control.stderr)
        res = subprocess.run([py, "-c", garble, str(LIBRARY_SCRIPT), "theory", "inspect", str(pdf), "--pages", "1-2",
                              "--json"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        out = json.loads(res.stdout)
        self.assertIn("Pages [1]", out["text_quality_warning"])
        self.assertEqual(out["outline"], [{"depth": 0, "title": "Fits", "page": 1}])
        self.assertEqual(res.stderr, "")
        res = subprocess.run([py, "-c", garble, str(LIBRARY_SCRIPT), "theory", "inspect", str(pdf), "--pages", "1"],
                             capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("warning: Pages [1]", res.stdout)
        clean = self._json("theory", "inspect", str(pdf), "--pages", "1-2", python=py)
        self.assertNotIn("text_quality_warning", clean)

    def test_tc32_registered_cards_and_index_are_world_readable(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX file modes")
        card = self._card("lever_moment")
        old = os.umask(0o077)
        try:
            result = theory.register_card(card, theory.TheoryLayer(theory.LAYER_USER, self.user_dir))
            theory.register_card(card, theory.TheoryLayer(theory.LAYER_USER, self.user_dir), overwrite=True)
        finally:
            os.umask(old)
        for path in (result.path, result.index_path):
            with self.subTest(path=path.name):
                self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(result.index_path.read_text(encoding="utf-8"),
                         theory.render_index(theory.build_theory_index(self.user_dir)[0]))

    def test_tc28_layer_boundary_stdlib_imports_comments_and_ai_words(self) -> None:
        py_files = [MNX_CORE_DIR / name for name in NEW_CORE_MODULES] + [LIBRARY_SCRIPT]
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node, in_function in _imports(tree):
                roots = _imported_roots(node)
                names = [alias.name for alias in node.names]
                with self.subTest(file=path.name, line=node.lineno):
                    self.assertFalse(any(r.startswith("mnx_pro") for r in roots + names))
                    if isinstance(node, ast.ImportFrom) and node.level:
                        continue
                    for root in roots:
                        if in_function and path.name == "theory.py" and root == "pypdf":
                            continue
                        self.assertTrue(_is_stdlib(root) or root == "mnx_core", f"{path.name}: import {root}")
        theory_tree = ast.parse((MNX_CORE_DIR / "theory.py").read_text(encoding="utf-8"))
        lazy = [(node, f) for node, f in _imports(theory_tree) if "pypdf" in _imported_roots(node)]
        self.assertTrue(lazy)
        self.assertTrue(all(in_function for _, in_function in lazy))
        for path in sorted(MNX_CORE_DIR.glob("*.py")):
            for node, _ in _imports(ast.parse(path.read_text(encoding="utf-8"))):
                mod = getattr(node, "module", None) or ""
                self.assertFalse(mod.startswith("mnx_pro") or any(a.name.startswith("mnx_pro") for a in node.names),
                                 f"{path.name}:{node.lineno}")

        self.assertEqual(gate.check_python_comments(py_files), [])
        card_files = sorted(BUNDLED_THEORY_DIR.glob("*.md")) + [BUNDLED_THEORY_DIR / "index.json"]
        self.assertEqual(gate.check_ai_words(card_files), [])
        banned = gate.load_banned_ai_words()
        found = [
            f"{path.name}:{lineno}: {word}"
            for path in py_files
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            for word, _ in banned
            if word in line
        ]
        self.assertEqual(found, [])
        for path in card_files:
            self.assertTrue(path.read_text(encoding="utf-8").isascii(), path.name)


    def test_xreview_repro_card_files_must_stay_inside_their_layer(self) -> None:
        outside = _write_text(self.base / "outside", "evil.md", _card_text("evil"))
        self.user_dir.mkdir(parents=True)
        (self.user_dir / "evil.md").symlink_to(outside)
        self._json("theory", "eval", "evil", "--inputs", LEVER_INPUTS, code=1)
        self._json("show", "theory", "evil", code=1)
        listed = {c["id"]: c for c in self._json("list", "--kind", "theory")["theory"]}
        self.assertFalse(listed["evil"]["valid"])
        self.assertTrue(any("outside" in e for e in listed["evil"]["errors"]), listed["evil"])
        out = self._json("theory", "search", "--topic", "lever")
        self.assertEqual(out["results"], [])
        self.assertEqual([c["id"] for c in out["invalid_cards"]], ["evil"])
        out = self._json("theory", "register", str(self._card("lever_moment")))
        self.assertEqual(out["index_cards"], 1)
        index = json.loads((self.user_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in index["cards"]], ["lever_moment"])
        self.assertEqual([Path(p).name for p in out["skipped_invalid"]], ["evil.md"])
        self._json("theory", "register", str(self._card("evil", title="Lever moment, local copy")), code=1)
        out = self._json("theory", "register", str(self.cards / "evil.md"), "--overwrite", "--allow-parallel-topic")
        self.assertFalse((self.user_dir / "evil.md").is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), _card_text("evil"))

        _write_text(self.user_dir, "Plate_Moment.md", _card_text("plate_moment"))
        listed = {c["id"]: c for c in self._json("list", "--kind", "theory")["theory"]}
        self.assertFalse(listed["Plate_Moment"]["valid"])
        self._json("theory", "eval", "plate_moment", "--inputs", LEVER_INPUTS, code=1)

    def test_xreview_repro_list_all_reports_a_bad_dev_theory_dir(self) -> None:
        bad = {theory.DEV_THEORY_ENV: str(self.base / "nonexistent")}
        out = self._json("list", extra_env=bad)
        self.assertIn("not an existing directory", out["theory_error"])
        self.assertEqual(out["records"], [])
        res = self._cli("list", extra_env=bad)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("theory: error:", res.stdout)
        self._json("list", "--kind", "theory", extra_env=bad, code=1)
        self._json("list", "--kind", "machines", extra_env=bad)
        self._json("list", "--dev-theory-dir", str(self.base / "nonexistent"), code=1)


    def test_review_repro_lone_surrogates_are_rejected_at_the_boundary(self) -> None:
        bad = "\ud800"
        case = _theory_spec()["test_cases"][0]
        assert isinstance(case, dict)
        spec_desc = _theory_spec(variables={
            "force": {"desc": bad, "unit": "N", "min": 0.0, "max": 1000.0},
            "arm": {"desc": "Lever arm length", "unit": "mm", "min": 1.0, "max": 1000.0, "default": 20.0},
        })
        texts = {
            "title": _card_text("s_title", title='"\\ud800"'),
            "source": _card_text("s_source", source='"p. 3 \\ud800"'),
            "desc": _card_text("s_desc", spec_desc),
            "name": _card_text("s_name", _theory_spec(test_cases=[dict(case, name=bad)])),
            "source_ref": _card_text("s_ref", _theory_spec(test_cases=[dict(case, source_ref="p. 3 " + bad)])),
        }
        for label, text in texts.items():
            card_id = text.split("\n")[1].split(": ")[1]
            path = _write_text(self.cards, f"{card_id}.md", text)
            with self.subTest(field=label):
                check = theory.validate_theory_card(path)
                self.assertFalse(check.valid)
                self.assertTrue(any("UTF-8" in e for e in check.errors), check.errors)
                for e in check.errors:
                    e.encode("utf-8")
                self._json("theory", "validate", str(path), code=1)
                self._json("theory", "register", str(path), code=1)
                self.assertFalse((self.user_dir / f"{card_id}.md").exists())
        self._json("theory", "register", str(self._card("lever_moment")))
        res = self._cli("theory", "eval", "lever_moment", "--inputs", '{"\\ud800": 1}', "--json")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        out = self._json("theory", "inspect", str(self.base / "\udcff.pdf"), code=1)
        self.assertIn("is not a file", out["error"])

    def test_review_repro_validate_gate_needs_nonzero_used_inputs_and_both_branches(self) -> None:
        case = _theory_spec()["test_cases"][0]
        assert isinstance(case, dict)
        holes = {
            "zero_only": (_theory_spec(formulas={"moment": "force * arm * 1000"},
                                       test_cases=[dict(case, inputs={"force": 0.0}, expected={"moment": 0.0},
                                                        rel_tol=0.0, abs_tol=1e-6)]),
                          "outputs.moment: every test case expects 0"),
            "unused_arm": (_theory_spec(formulas={"moment": "force * 20"}),
                           "variables.arm: is not used by any output"),
            "untaken_else": (_theory_spec(formulas={"moment": "force * arm * (1.0 if force <= 500 else 3.0)"}),
                             "formulas.moment: the 'else' branch of"),
            "untaken_nested": (_theory_spec(formulas={
                "moment": "force * arm * ((1.0 if arm < 50 else 0.5) if force <= 500 else 3.0)"},
                test_cases=[case, dict(case, name="high", inputs={"force": 600.0, "arm": 10.0},
                                       expected={"moment": 18000.0})]),
                "formulas.moment: the 'else' branch of"),
            "untaken_if": (_theory_spec(formulas={"moment": "force * arm * (3.0 if force > 500 else 1.0)"}),
                           "formulas.moment: the 'if' branch of"),
            "tiny_expected": (_theory_spec(formulas={"moment": "2 * force * arm"},
                                           test_cases=[dict(case, inputs={"force": 0.0, "arm": 5.0},
                                                            expected={"moment": 1e-300}, rel_tol=0.0,
                                                            abs_tol=1e-6)]),
                              "outputs.moment: every test case expects 0"),
        }
        for card_id, (spec, fragment) in holes.items():
            path = _write_text(self.cards, f"{card_id}.md", _card_text(card_id, spec))
            with self.subTest(card=card_id):
                check = theory.validate_theory_card(path)
                self.assertFalse(check.valid)
                self.assertTrue(any(fragment in e for e in check.errors), check.errors)
                self._json("theory", "validate", str(path), code=1)
        both = _theory_spec(
            formulas={"moment": "force * arm * (1.0 if force <= 500 else 3.0)"},
            test_cases=[case, dict(case, name="high", inputs={"force": 600.0, "arm": 10.0},
                                   expected={"moment": 18000.0}),
                        dict(case, name="zero", inputs={"force": 0.0}, expected={"moment": 0.0}, rel_tol=0.0,
                             abs_tol=1e-6)],
        )
        self.assertTrue(theory.check_card_text(_card_text("both", both), expected_id="both").valid)

    def test_review_repro_query_without_searchable_words_is_an_argument_error(self) -> None:
        png = self.base / "fig.png"
        png.write_bytes(_png_bytes(8, 8))
        for raw in ("x", "?", "a b", " "):
            with self.subTest(query=raw):
                self.assertEqual(self._cli("theory", "search", "--query", raw).returncode, 2)
                self.assertEqual(self._cli("theory", "inspect", str(png), "--query", raw).returncode, 2)
                with self.assertRaises(theory.TheoryError):
                    theory.search_cards(self._layers(), query=raw)
        self.assertEqual([r["id"] for r in self._json("theory", "search", "--query", "梁")["results"]], [])
        self.assertEqual(theory.query_tokens("A x 梁 Beam beam"), ["梁", "beam"])

    def test_review_repro_search_ties_follow_layer_order_before_id(self) -> None:
        theory.register_card(self._card("lever_user", title="Lever moment"), theory.TheoryLayer("user", self.user_dir))
        self.dev_dir.mkdir()
        _write_text(self.dev_dir, "lever_dev.md", _card_text("lever_dev", title="Lever moment"))
        _write_text(self.dev_dir, "lever_aaa.md", _card_text("lever_aaa", title="Lever moment"))
        hits, _ = theory.search_cards(self._layers(str(self.dev_dir)), topic="lever", query="lever moment")
        self.assertEqual([(h.layer, h.card.id) for h in hits],
                         [("user", "lever_user"), ("dev", "lever_aaa"), ("dev", "lever_dev")])
        self.assertEqual(len({h.score for h in hits}), 1)

    def test_review2_repro_overwrite_keeps_the_cards_a_link_points_to(self) -> None:
        for kind, link in (("sym", os.symlink), ("hard", os.link)):
            with self.subTest(link=kind):
                topics = ("lever", kind)
                self._json("theory", "register", str(self._card(f"real_{kind}", topics=topics)))
                link(f"real_{kind}.md" if kind == "sym" else str(self.user_dir / f"real_{kind}.md"),
                     str(self.user_dir / f"foo_{kind}.md"))
                new = self._card(f"foo_{kind}", topics=topics, title="Lever moment, new")
                out = self._json("theory", "register", str(new), "--overwrite", code=1)
                self.assertIn(f"real_{kind}", out["error"])
                out = self._json("theory", "register", str(new), "--overwrite", "--allow-parallel-topic")
                self.assertEqual(out["parallel_topics"], [f"real_{kind}"])
                index = json.loads((self.user_dir / "index.json").read_text(encoding="utf-8"))
                self.assertIn(f"real_{kind}", [c["id"] for c in index["cards"]])
                self.assertEqual((self.user_dir / f"real_{kind}.md").read_text(encoding="utf-8"),
                                 _card_text(f"real_{kind}", topics=topics))
                self.assertFalse((self.user_dir / f"foo_{kind}.md").is_symlink())

        old = _card_text("case_moment", topics=("lever", "case"))
        alias = _write_text(self.user_dir, "Case_Moment.md", old)
        new = self._card("case_moment", topics=("lever", "case"), title="Lever moment, case")
        for flags in ((), ("--overwrite",)):
            with self.subTest(flags=flags):
                out = self._json("theory", "register", str(new), *flags, code=1)
                self.assertIn("letter case", out["error"])
                self.assertIn("Case_Moment.md", out["error"])
                self.assertEqual(alias.read_text(encoding="utf-8"), old)
                self.assertEqual(sorted(p.name for p in self.user_dir.iterdir() if p.name.lower() == "case_moment.md"),
                                 ["Case_Moment.md"])
        alias.unlink()
        self._json("theory", "register", str(new))
        self.assertEqual(self._json("show", "theory", "case_moment")["card"]["title"], "Lever moment, case")

    def test_review2_repro_json_output_stays_valid_on_a_narrow_console(self) -> None:
        title = "Lever moment \U0001f600 é 梁"
        card = self._card("emoji_moment", title=title)
        self._json("theory", "register", str(card))
        for encoding in ("ascii", "cp932"):
            env = {"PYTHONIOENCODING": encoding}
            with self.subTest(encoding=encoding):
                self.assertEqual(self._json("show", "theory", "emoji_moment", extra_env=env)["card"]["title"], title)
                out = self._json("theory", "search", "--query", "lever \U0001f600", extra_env=env)
                self.assertEqual(out["results"][0]["title"], title)
                self.assertEqual(self._json("theory", "validate", str(card), extra_env=env)["id"], "emoji_moment")
        res = self._cli("show", "theory", "emoji_moment", extra_env={"PYTHONIOENCODING": "ascii"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("\\U0001f600", res.stdout)
        self.assertIn("梁", self._cli("show", "theory", "emoji_moment", "--json").stdout)

    def test_review2_repro_deep_nesting_is_rejected_without_a_traceback(self) -> None:
        nested = "[" * 1500 + "]" * 1500
        inputs = '{"force": %s}' % nested
        try:
            json.loads(inputs)
            code = 1
        except RecursionError:
            code = 2
        self._json("theory", "register", str(self._card("lever_moment")))
        res = self._cli("theory", "eval", "lever_moment", "--inputs", inputs, "--json")
        self.assertEqual(res.returncode, code, res.stderr[-2000:])
        self.assertNotIn("Traceback", res.stderr)
        if code == 1:
            self.assertIn("inputs.force", json.loads(res.stdout)["errors"][0])
        text = _card_text("deep_moment").replace('"Force at the end of the lever"', nested)
        self.assertFalse(theory.check_card_text(text, expected_id="deep_moment").valid)
        path = _write_text(self.cards, "deep_moment.md", text)
        res = self._cli("theory", "validate", str(path), "--json")
        self.assertEqual(res.returncode, 1, res.stderr[-2000:])
        self.assertFalse(json.loads(res.stdout)["ok"])
        self.assertEqual(theory.unencodable_text(json.loads('{"a": %s}' % ("[" * 600 + '"\\ud800"' + "]" * 600)),
                                                 "x")[0][:5], "x.a[0")

    def test_review2_repro_core_inspect_checks_pages_and_query(self) -> None:
        png = self.base / "fig.png"
        png.write_bytes(_png_bytes(8, 8))
        with self.assertRaises(theory.TheoryError):
            theory.inspect_source(png, query="x")
        pdf, _ = self._inspect_pdfs()
        bad_pages: Tuple[object, ...] = ([0], [-1], ["3"], [1.5], [True], list(range(1, 12)), [2, 2], [], 3)
        for path in (png, pdf):
            for pages in bad_pages:
                with self.subTest(path=path.name, pages=pages):
                    with self.assertRaises(theory.TheoryInspectError) as ctx:
                        theory.inspect_source(path, pages=pages)
                    self.assertIn("pages", str(ctx.exception))
                    self.assertNotIn("pypdf", str(ctx.exception))

    def test_review2_repro_selected_pages_without_text_are_not_called_a_scanned_pdf(self) -> None:
        py = self._pypdf_python_or_skip()
        body = ["Bend allowance for a 90 degree bend, Eq. 4: BA = A (R + K T), Table 2 K-factor by material"]
        pdf = self.base / "figure_page.pdf"
        pdf.write_bytes(_pdf_bytes([body, ["12"], body]))
        out = self._json("theory", "inspect", str(pdf), python=py)
        self.assertTrue(out["text_layer"])
        out = self._json("theory", "inspect", str(pdf), "--pages", "2", python=py)
        self.assertFalse(out["text_layer"])
        self.assertIn("selected pages", out["guidance"])
        self.assertNotIn("scanned PDF", out["guidance"])


if __name__ == "__main__":
    unittest.main()
