#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_DIR = REPO_ROOT / "plugins" / "monozukuri-next"
PLUGIN_PYTHON_DIR = PLUGIN_DIR / "python"
RUN_AUDIT = PLUGIN_DIR / "skills" / "monozukuri-next-audit" / "scripts" / "run_audit.py"
SPLIT_FLAP_DIR = REPO_ROOT.parent / "testproducts" / "split-flap-audit"
# 理由: 1 回の監査は venv の起動と CAD の読み込みを含めてこの Mac で 5〜10 秒。遅いマシンでも打ち切られない上限にする
CLI_TIMEOUT_SEC = 900

# 理由: 単体テストから mnx_core を直接読み込むため（プラグインはインストールせずに使う）
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

from mnx_core import audit_run, env_setup
from mnx_core.audit_run import AuditInputError, default_out_dir, detect_target
from mnx_core.checks_report import FREE_CHECK_IDS, PRO_CHECK_IDS

from cad_delegation import clean_env, has_cad

Box = Tuple[float, float, float, float, float, float]
SINGLE: Mapping[str, Box] = {"plate": (0.0, 40.0, 0.0, 30.0, 0.0, 3.0)}
OVERLAP: Mapping[str, Box] = {"block_a": (0.0, 20.0, 0.0, 20.0, 0.0, 10.0), "block_b": (10.0, 30.0, 0.0, 20.0, 0.0, 10.0)}


def _facets(box: Box) -> Iterator[Tuple[Tuple[float, float, float], Sequence[Tuple[float, float, float]]]]:
    x0, x1, y0, y1, z0, z1 = box
    corner = {(i, j, k): ((x0, x1)[i], (y0, y1)[j], (z0, z1)[k]) for i in (0, 1) for j in (0, 1) for k in (0, 1)}
    quads = (
        ((-1, 0, 0), [(0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)]),
        ((1, 0, 0), [(1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)]),
        ((0, -1, 0), [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)]),
        ((0, 1, 0), [(0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)]),
        ((0, 0, -1), [(0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)]),
        ((0, 0, 1), [(0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]),
    )
    for normal, quad in quads:
        a, b, c, d = (corner[q] for q in quad)
        yield normal, (a, b, c)
        yield normal, (a, c, d)


def _write_boxes(folder: Path, boxes: Mapping[str, Box]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, box in boxes.items():
        lines = [f"solid {name}"]
        for normal, tri in _facets(box):
            lines.append(f"  facet normal {normal[0]} {normal[1]} {normal[2]}")
            lines.append("    outer loop")
            lines.extend(f"      vertex {v[0]} {v[1]} {v[2]}" for v in tri)
            lines.append("    endloop")
            lines.append("  endfacet")
        lines.append(f"endsolid {name}")
        (folder / f"{name}.stl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def _can_run_cad() -> bool:
    return has_cad() or env_setup.resolve_env_paths().venv_python.is_file()


def _run(args: Sequence[str], cache: Path, *, script: Path = RUN_AUDIT, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in clean_env(MNX_CACHE_DIR=str(cache)).items() if k != "MNX_AUDIT_REEXEC"}
    base.update(env)
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True,
                          timeout=CLI_TIMEOUT_SEC, env=base)


def _report(out: Path) -> Dict[str, Any]:
    return json.loads((out / "checks_report.json").read_text(encoding="utf-8"))


def _snapshot(root: Path) -> Dict[str, Tuple[int, int, str]]:
    found = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        found[str(path.relative_to(root))] = (st.st_mode, st.st_mtime_ns, digest)
    return found


def _drop_write_bits(root: Path) -> Dict[Path, int]:
    modes = {path: path.stat().st_mode for path in [root, *root.rglob("*")]}
    for path, mode in modes.items():
        path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    return modes


def _item(value: float, **extra: object) -> Dict[str, object]:
    return {"value": value, "unit": "mm", "status": "standard", "basis": "test basis", "label": "Test item", **extra}


def _native_project(root: Path) -> Path:
    v01 = {"schema_version": 1, "version": "v01", "parents": [], "fab": {},
           "params": {"body_d": _item(30.0), "screw_len": _item(16.0, depends=["body_d"], verified_with={"body_d": 30.0})}}
    v02 = json.loads(json.dumps(v01))
    v02.update(version="v02", parents=["v01"])
    v02["params"]["body_d"]["value"] = 24.0
    (root / "params").mkdir(parents=True)
    (root / "project.json").write_text(json.dumps({"title": "native test", "processes": ["fdm"]}), encoding="utf-8")
    for doc in (v01, v02):
        (root / "params" / f"{doc['version']}.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return root


def _matching(report: Mapping[str, Any], expected: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return [
        f for f in report["findings"]
        if f["id"] == expected["id"] and f["severity"] in expected["severities"]
        and sorted(f["parts"]) == sorted(expected["parts"])
    ]


def _versions(root: Path, names: Sequence[str]) -> Path:
    (root / "params").mkdir(parents=True)
    for i, name in enumerate(names):
        doc = {"schema_version": 1, "version": name, "parents": [names[i - 1]] if i else [], "fab": {},
               "params": {"body_d": _item(30.0)}}
        (root / "params" / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
    return root


class AuditTargetBoundaryTests(unittest.TestCase):
    def test_tc25_default_out_dir_and_no_output_inside_the_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = _write_boxes(Path(tmp) / "My Clock v2", SINGLE)
            cache = Path(tmp) / "cache"
            out = default_out_dir(target, cache)
            digest = hashlib.sha256(os.path.realpath(target).encode("utf-8")).hexdigest()[:8]
            self.assertEqual(out, cache / "audits" / f"my_clock_v2_{digest}")
            stl = target / "plate.stl"
            self.assertTrue(default_out_dir(stl, cache).name.startswith("plate_"))
            bad = [(target, target), (target, target / "report"), (target, target / "a" / "b"), (stl, target / "report")]
            link = Path(tmp) / "link"
            try:
                link.symlink_to(target, target_is_directory=True)
                bad += [(link, target / "report"), (target, link / "r")]
            except (OSError, NotImplementedError):
                pass
            other_case = target.parent / target.name.swapcase()
            if other_case.exists():
                bad += [(target, other_case / "report"), (other_case, target / "report")]
            parent_out = Path(tmp) / "o"
            views_target = _write_boxes(parent_out / "views", SINGLE)
            report_target = _write_boxes(parent_out / audit_run.REPORT_NAME, SINGLE)
            bad += [(views_target, parent_out), (views_target / "plate.stl", parent_out),
                    (report_target, parent_out), (report_target / "plate.stl", parent_out)]
            for bad_target, bad_out in bad:
                with self.subTest(target=str(bad_target), out=str(bad_out)):
                    with self.assertRaises(AuditInputError):
                        audit_run.check_out_dir(bad_target, bad_out)
            for good_out in (out, Path(tmp) / "report", Path(tmp) / "My Clock v2 report"):
                with self.subTest(out=str(good_out)):
                    audit_run.check_out_dir(target, good_out)
            audit_run.check_out_dir(_write_boxes(parent_out / "parts", SINGLE), parent_out)

    def test_tc24_latest_version_is_by_number_then_suffix(self) -> None:
        cases = ((("v99", "v100"), "v100"), (("v02", "v10", "v100"), "v100"), (("v01", "v01-a", "v02"), "v02"),
                 (("v01", "v01-a"), "v01-a"), (("v09", "v10"), "v10"))
        for names, latest in cases:
            with self.subTest(names=names):
                with tempfile.TemporaryDirectory() as tmp:
                    project = _versions(Path(tmp) / "project", names)
                    self.assertEqual(detect_target(project).version, latest)

    def test_tc24_detect_target_rejects_bad_inputs_before_loading_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = _write_boxes(Path(tmp) / "parts", SINGLE)
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"schema_version": 1,', encoding="utf-8")
            unknown = Path(tmp) / "unknown.json"
            unknown.write_text('{"schema_version": 1, "colour": "red"}', encoding="utf-8")
            project = _native_project(Path(tmp) / "project")
            for kwargs in ({"manifest": bad}, {"manifest": unknown}, {"manifest": Path(tmp) / "none.json"},
                           {"version": "1"}, {"process": "welding"}):
                with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                    with self.assertRaises(AuditInputError):
                        detect_target(folder, **kwargs)
            with self.assertRaises(AuditInputError):
                detect_target(Path(tmp) / "missing")
            with self.assertRaises(AuditInputError):
                detect_target(project, manifest=unknown)
            with self.assertRaises(AuditInputError):
                detect_target(project, version="v07")
            native = detect_target(project)
            self.assertEqual((native.mode, native.version, native.geometry), ("native", "v02", None))
            self.assertEqual(native.parent_doc["version"], "v01")
            self.assertEqual(native.geometry_missing_reason, "native_assembly_step_not_found")
            only_dxf = Path(tmp) / "flat"
            only_dxf.mkdir()
            (only_dxf / "panel.dxf").write_text("0\nEOF\n", encoding="utf-8")
            self.assertEqual(detect_target(only_dxf).geometry_missing_reason, "dxf_only_input")
            self.assertEqual(detect_target(folder, process="laser").context.default_process, "laser")


class RunAuditCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache = self.tmp / "cache"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _need_cad(self) -> None:
        if not _can_run_cad():
            self.skipTest("no CAD packages here and no ~/.monozukuri-next/venv to delegate to")

    def test_tc24_exit_codes_polluted_pythonpath_and_k7_in_one_report(self) -> None:
        for args in ([], ["x", "--tier", "gold"], ["x", "--version", "1"], ["x", "--process", "welding"]):
            with self.subTest(usage=args):
                self.assertEqual(_run(args, self.cache).returncode, 2)
        self._need_cad()
        single = _write_boxes(self.tmp / "single", SINGLE)
        overlap = _write_boxes(self.tmp / "overlap", OVERLAP)
        broken = self.tmp / "broken.json"
        broken.write_text('{"schema_version": 1,', encoding="utf-8")
        bad_dir = _write_boxes(self.tmp / "bad_dir", SINGLE)
        (bad_dir / "audit_manifest.json").write_text('{"schema_version": 1, "colour": "red"}', encoding="utf-8")

        res = _run([str(single), "--out", str(self.tmp / "r0"), "--no-chromium"], self.cache)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(_report(self.tmp / "r0")["summary"]["blocker"], 0)
        res = _run([str(overlap), "--out", str(self.tmp / "r3"), "--no-chromium", "--json"], self.cache)
        self.assertEqual(res.returncode, 3, res.stderr)
        printed = json.loads(res.stdout)
        self.assertEqual(printed, _report(self.tmp / "r3"))
        self.assertIn(("K1", "blocker"), [(f["id"], f["severity"]) for f in printed["findings"]])
        for args in ([str(self.tmp / "missing")], [str(single), "--manifest", str(broken)],
                     [str(single), "--manifest", str(self.tmp / "none.json")], [str(bad_dir)]):
            with self.subTest(error=args):
                res = _run([*args, "--out", str(self.tmp / "r1")], self.cache)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("error:", res.stderr)
        res = _run([str(overlap), "--out", str(broken / "sub"), "--no-chromium"], self.cache)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("error:", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

        fake = self.tmp / "fake"
        marker = self.tmp / "fake_loaded.txt"
        for name in ("mnx_core", "mnx_pro"):
            (fake / name).mkdir(parents=True)
            (fake / name / "__init__.py").write_text(
                f"import pathlib\npathlib.Path({str(marker)!r}).write_text({name!r})\nraise SystemExit(97)\n",
                encoding="utf-8")
        res = _run([str(single), "--out", str(self.tmp / "rp"), "--no-chromium"], self.cache,
                   PYTHONPATH=os.pathsep.join([str(fake), str(PLUGIN_PYTHON_DIR)]))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(marker.exists())

        no_cad = self.tmp / "no_cad"
        (no_cad / "build123d").mkdir(parents=True)
        (no_cad / "build123d" / "__init__.py").write_text("raise ImportError('hidden for the test')\n", encoding="utf-8")
        res = _run([str(single), "--out", str(self.tmp / "rv")], self.cache, PYTHONPATH=str(no_cad),
                   MNX_HOME=str(self.tmp / "empty_home"))
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("monozukuri-next-setup", res.stderr)
        self.assertIn("is missing", res.stderr)
        self.assertFalse((self.tmp / "rv").exists())
        res = _run([str(single), "--out", str(self.tmp / "rr")], self.cache, PYTHONPATH=str(no_cad), MNX_AUDIT_REEXEC="1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("cannot import", res.stderr)
        self.assertIn("monozukuri-next-setup", res.stderr)
        self.assertFalse((self.tmp / "rr").exists())
        if os.name != "nt":
            record = self.tmp / "delegated.txt"
            fake_python = self.tmp / "fake_home" / "venv" / "bin" / "python"
            fake_python.parent.mkdir(parents=True)
            fake_python.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$MNX_AUDIT_REEXEC" "$@" > {str(record)!r}\nexit 7\n',
                                   encoding="utf-8")
            fake_python.chmod(0o644)
            args = [str(single), "--tier", "free", "--lang", "ja"]
            res = _run(args, self.cache, PYTHONPATH=str(no_cad), MNX_HOME=str(self.tmp / "fake_home"))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("monozukuri-next-setup", res.stderr)
            self.assertNotIn("Traceback", res.stderr)
            fake_python.chmod(0o755)
            try:
                runnable = subprocess.run([str(fake_python)], capture_output=True).returncode == 7
            except OSError:
                runnable = False
            if runnable:
                res = _run(args, self.cache, PYTHONPATH=str(no_cad), MNX_HOME=str(self.tmp / "fake_home"))
                self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
                self.assertEqual(record.read_text(encoding="utf-8").splitlines(),
                                 ["1", "-I", str(RUN_AUDIT.resolve()), *args])

        project = _native_project(self.tmp / "project")
        res = _run([str(project), "--out", str(self.tmp / "rn"), "--no-chromium"], self.cache)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        report = _report(self.tmp / "rn")
        self.assertEqual((report["version"], report["target"]["mode"]), ("v02", "native"))
        self.assertEqual(report["evaluated_checks"][0], "K7")
        self.assertEqual(set(report["evaluated_checks"]), {"K7", *FREE_CHECK_IDS, *PRO_CHECK_IDS})
        stale = [f for f in report["findings"] if f["id"] == "K7-stale"]
        self.assertEqual([(f["severity"], f["parts"]) for f in stale], [("blocker", ["param:screw_len"])])
        geometry = {f["id"]: f["measured"].get("reason") for f in report["findings"] if f["id"] in FREE_CHECK_IDS}
        self.assertEqual(geometry, {cid: "native_assembly_step_not_found" for cid in FREE_CHECK_IDS})
        res = _run([str(project), "--version", "v01", "--out", str(self.tmp / "rn1")], self.cache)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual([f for f in _report(self.tmp / "rn1")["findings"] if f["id"].startswith("K7")], [])
        res = _run([str(project), "--manifest", str(broken)], self.cache)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)

    def test_tc25_read_only_target_free_tier_and_undeclared_checks_are_unverified(self) -> None:
        self._need_cad()
        target = _write_boxes(self.tmp / "Read Only Box", OVERLAP)
        (target / "audit_manifest.json").write_text(json.dumps({
            "schema_version": 1, "version": "v03", "default_process": "fdm",
            "envelope_mm": {"x": 256, "y": 256, "z": 256},
        }), encoding="utf-8")
        before = _snapshot(target)
        for inside in (target, target / "report"):
            with self.subTest(out=str(inside)):
                res = _run([str(target), "--out", str(inside), "--no-chromium"], self.cache)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("inside", res.stderr)
                self.assertEqual(_snapshot(target), before)
        modes = _drop_write_bits(target) if os.name != "nt" else {}
        try:
            res = _run([str(target)], self.cache)
        finally:
            for path, mode in modes.items():
                path.chmod(mode)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertEqual(_snapshot(target), before)
        out = default_out_dir(target, self.cache)
        self.assertTrue(out.name.startswith("read_only_box_"))
        report = _report(out)
        self.assertEqual(report["version"], "v03")
        sections = [f["auto_section"] for f in report["findings"] if f.get("auto_section")]
        self.assertTrue(sections)
        self.assertTrue(all((out / s).is_file() for s in sections))

        res = _run([str(target), "--tier", "free", "--out", str(self.tmp / "free"), "--no-chromium"], self.cache)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        free = _report(self.tmp / "free")
        self.assertEqual(free["tier_evaluated"], "free")
        pro_rows = {f["id"]: (f["severity"], f["measured"]) for f in free["findings"] if f["id"] in PRO_CHECK_IDS}
        self.assertEqual(pro_rows, {cid: ("unverified", {"reason": "pro_tier_required"}) for cid in PRO_CHECK_IDS})
        self.assertEqual(set(free["evaluated_checks"]), {*FREE_CHECK_IDS, *PRO_CHECK_IDS})
        self.assertLessEqual(free["summary"]["pass"], len(FREE_CHECK_IDS))

        bare = _write_boxes(self.tmp / "bare", OVERLAP)
        res = _run([str(bare), "--tier", "pro", "--out", str(self.tmp / "pro"), "--no-chromium"], self.cache)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        pro = _report(self.tmp / "pro")
        reasons = {f["id"]: f["measured"].get("reason") for f in pro["findings"] if f["severity"] == "unverified"}
        for cid, reason in (("K0", "function_not_declared"), ("K2", "keepouts_not_declared"), ("K2-io", "io_plugs_not_declared"),
                            ("K3", "fasteners_not_declared"), ("K6", "pcb_not_declared"),
                            ("K9-rot", "driven_rigid_not_declared"), ("K10-sweep", "joints_not_declared")):
            with self.subTest(check=cid):
                self.assertEqual(reasons.get(cid), reason)
        self.assertEqual(pro["tier_evaluated"], "pro")
        sequence = [f["measured"].get("check") for f in pro["findings"] if f["id"] == "K5"]
        self.assertEqual(sequence, ["sequence_missing"])
        self.assertEqual(pro["summary"]["pass"], 3)
        self.assertEqual(sorted({f["id"] for f in pro["findings"]}),
                         ["K0", "K1", "K10-sweep", "K2", "K2-io", "K3", "K5", "K6", "K8-brep", "K8-envelope", "K9-rot"])

        free_only = self.tmp / "free_only_plugin"
        script = free_only / "skills" / "monozukuri-next-audit" / "scripts" / "run_audit.py"
        script.parent.mkdir(parents=True)
        shutil.copy2(RUN_AUDIT, script)
        shutil.copytree(PLUGIN_PYTHON_DIR / "mnx_core", free_only / "python" / "mnx_core",
                        ignore=shutil.ignore_patterns("__pycache__"))
        res = _run([str(bare), "--tier", "pro", "--out", str(self.tmp / "fo_pro")], self.cache, script=script)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("mnx_pro", res.stderr)
        res = _run([str(bare), "--out", str(self.tmp / "fo_auto"), "--no-chromium"], self.cache, script=script)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertEqual(_report(self.tmp / "fo_auto")["tier_evaluated"], "free")
        marker = self.tmp / "pro_imported.txt"
        (free_only / "python" / "mnx_pro").mkdir()
        (free_only / "python" / "mnx_pro" / "__init__.py").write_text(
            f"import pathlib\npathlib.Path({str(marker)!r}).write_text('imported')\nraise SystemExit(97)\n",
            encoding="utf-8")
        res = _run([str(bare), "--tier", "free", "--out", str(self.tmp / "fo_free"), "--no-chromium"], self.cache,
                   script=script)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(_report(self.tmp / "fo_free")["tier_evaluated"], "free")

    def test_tc26_split_flap_flawed_finds_all_10_defects_and_fixed_has_none(self) -> None:
        if not (SPLIT_FLAP_DIR / "generate_fixtures.py").is_file():
            self.skipTest(f"{SPLIT_FLAP_DIR} is in the development workspace only")
        self._need_cad()
        python = sys.executable if has_cad() else str(env_setup.resolve_env_paths().venv_python)
        gen = subprocess.run([python, "-I", str(SPLIT_FLAP_DIR / "generate_fixtures.py"), "--out", str(self.tmp / "out")],
                             capture_output=True, text=True, timeout=CLI_TIMEOUT_SEC, env=clean_env())
        self.assertEqual(gen.returncode, 0, gen.stdout + gen.stderr)
        expected = json.loads((SPLIT_FLAP_DIR / "expected_findings.json").read_text(encoding="utf-8"))
        reports: Dict[str, Dict[str, Any]] = {}
        for variant in ("flawed", "fixed"):
            spec = expected[variant]
            out = self.tmp / f"report_{variant}"
            res = _run([str(self.tmp / "out" / variant), "--manifest", str(SPLIT_FLAP_DIR / spec["manifest"]),
                        "--out", str(out)], self.cache)
            self.assertEqual(res.returncode, spec["exit_code"], res.stdout + res.stderr)
            reports[variant] = _report(out)
            for f in reports[variant]["findings"]:
                if f.get("auto_section"):
                    self.assertTrue((out / f["auto_section"]).is_file(), f["auto_section"])
        self.assertEqual((expected["flawed"]["exit_code"], expected["fixed"]["exit_code"]), (3, 0))
        self.assertEqual((expected["fixed"]["max_blocker"], expected["fixed"]["max_advisory"]), (0, 0))
        defects = expected["flawed"]["defects"]
        self.assertEqual(sorted(d["no"] for d in defects), list(range(1, 11)))
        self.assertEqual(sorted(d["no"] for d in defects if d["class"] == "critical"), [1, 2, 3, 4, 5, 6])
        for defect in defects:
            for want in defect["findings"]:
                with self.subTest(defect=defect["no"], finding=want["id"], parts=want["parts"]):
                    if defect["class"] == "critical":
                        self.assertEqual(want["severities"], ["blocker"])
                    else:
                        self.assertTrue(want["severities"])
                        self.assertLessEqual(set(want["severities"]), {"blocker", "advisory"})
                    found = _matching(reports["flawed"], want)
                    self.assertTrue(found, want)
                    if want.get("auto_section"):
                        self.assertTrue(all(f.get("auto_section") for f in found), found)
        self.assertTrue(any(w.get("auto_section") for d in defects if d["no"] == 8 for w in d["findings"]))
        summary = reports["fixed"]["summary"]
        self.assertEqual((summary["blocker"], summary["advisory"]),
                         (expected["fixed"]["max_blocker"], expected["fixed"]["max_advisory"]))


if __name__ == "__main__":
    unittest.main()
