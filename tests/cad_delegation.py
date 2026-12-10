from __future__ import annotations

import functools
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

CAD_MODULES = ("build123d", "manifold3d", "trimesh", "networkx", "shapely", "scipy", "numpy")
FORCE_DELEGATION_ENV = "MNX_TEST_FORCE_CAD_DELEGATION"
VENV_PYTHON_ENV = "MNX_TEST_VENV_PYTHON"
RUN_CAD_SUITE_FLAG = "--mnx-run-cad-suite"
# 理由: venv の CAD テスト一式はこの Mac で 1 ファイル 1 分ほどなので、遅いマシンでも打ち切られない上限にする
CAD_SUITE_TIMEOUT_SEC = 1800

Results = Dict[str, Dict[str, str]]


def has_cad() -> bool:
    if os.environ.get(FORCE_DELEGATION_ENV) == "1":
        return False
    return all(importlib.util.find_spec(name) is not None for name in CAD_MODULES)


def clean_env(**extra: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", FORCE_DELEGATION_ENV)}
    env.update(extra)
    return env


def venv_python() -> Optional[str]:
    home = Path(os.environ.get("MNX_HOME") or Path.home() / ".monozukuri-next")
    candidates = (
        os.environ.get(VENV_PYTHON_ENV, ""),
        str(home / "venv" / "bin" / "python"),
        str(home / "venv" / "Scripts" / "python.exe"),
    )
    probe = "import " + ", ".join(CAD_MODULES)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            res = subprocess.run([candidate, "-I", "-c", probe], capture_output=True, timeout=300, env=clean_env())
            if res.returncode == 0:
                return candidate
    return None


class CadDelegation:
    def __init__(self, test_file: str) -> None:
        self.test_file = Path(test_file).resolve()
        self.has_cad = has_cad()

    @functools.lru_cache(maxsize=None)
    def results(self) -> Optional[Results]:
        python = venv_python()
        if python is None:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cad_results.json"
            res = subprocess.run(
                [python, "-I", str(self.test_file), RUN_CAD_SUITE_FLAG, str(out)],
                capture_output=True, text=True, timeout=CAD_SUITE_TIMEOUT_SEC, env=clean_env(),
            )
            if res.returncode != 0 or not out.is_file():
                return {"__error__": {"status": "error", "detail": (res.stdout + res.stderr)[-4000:]}}
            return json.loads(out.read_text(encoding="utf-8"))

    def case(self, cls: type) -> type:
        for name in [n for n in vars(cls) if n.startswith("test_")]:
            original = getattr(cls, name)

            def wrapper(self_: unittest.TestCase, _original: Callable = original, _name: str = name) -> None:
                if self.has_cad:
                    _original(self_)
                    return
                results = self.results()
                if results is None:
                    self_.skipTest(
                        "CAD packages are missing here and no venv was found "
                        f"(set {VENV_PYTHON_ENV} or install ~/.monozukuri-next/venv)"
                    )
                entry = results.get(_name) or results.get("__error__") or {"status": "error", "detail": "not run"}
                if entry["status"] == "ok":
                    return
                if entry["status"] == "skip":
                    self_.skipTest(entry["detail"])
                self_.fail(f"delegated run in the venv: {entry['status']}: {entry['detail']}")

            setattr(cls, name, functools.wraps(original)(wrapper))
        return cls

    def assert_delegates(self, test: unittest.TestCase, classes: Sequence[type], min_tc_tests: int) -> None:
        cad_tests = sorted(n for c in classes for n in vars(c) if n.startswith("test_"))
        test.assertEqual(len(cad_tests), len(set(cad_tests)))
        test.assertGreaterEqual(len([n for n in cad_tests if n.startswith("test_tc")]), min_tc_tests)
        if not self.has_cad:
            results = self.results()
            if results is None:
                test.skipTest(f"no venv with the CAD packages (set {VENV_PYTHON_ENV} or install ~/.monozukuri-next/venv)")
            test.assertNotIn("__error__", results, results.get("__error__"))
            test.assertEqual(sorted(results), cad_tests)
            test.assertEqual({n: r["status"] for n, r in results.items()}, {n: "ok" for n in cad_tests})
            return
        venv = venv_python()
        if venv is None:
            test.skipTest("the CAD packages are importable here but no venv python was found to delegate to")
        res = subprocess.run(
            [sys.executable, "-m", "unittest", "-v", *(f"{self.test_file.stem}.{c.__name__}" for c in classes)],
            cwd=str(self.test_file.parent), capture_output=True, text=True, timeout=CAD_SUITE_TIMEOUT_SEC,
            env=clean_env(**{FORCE_DELEGATION_ENV: "1", VENV_PYTHON_ENV: venv}),
        )
        output = res.stdout + res.stderr
        test.assertEqual(res.returncode, 0, output[-4000:])
        test.assertIn(f"Ran {len(cad_tests)} tests", output)
        test.assertNotIn("(skipped=", output)
        test.assertIn("\nOK\n", output)


class _CollectingResult(unittest.TestResult):
    def __init__(self) -> None:
        super().__init__()
        self.outcome: Results = {}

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


def run_cad_suite(classes: Sequence[type], out_path: str) -> int:
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in classes)
    result = _CollectingResult()
    suite.run(result)
    Path(out_path).write_text(json.dumps(result.outcome, ensure_ascii=False), encoding="utf-8")
    return 0


def main(classes: Sequence[type]) -> None:
    if len(sys.argv) == 3 and sys.argv[1] == RUN_CAD_SUITE_FLAG:
        sys.exit(run_cad_suite(classes, sys.argv[2]))
    unittest.main()
