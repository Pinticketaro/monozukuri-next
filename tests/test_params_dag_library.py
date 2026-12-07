#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PYTHON_DIR = REPO_ROOT / "plugins" / "monozukuri-next" / "python"

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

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


if __name__ == "__main__":
    unittest.main()
