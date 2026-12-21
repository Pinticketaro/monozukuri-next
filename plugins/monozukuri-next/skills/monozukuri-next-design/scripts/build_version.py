#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
_PLUGIN_PYTHON_REAL = os.path.realpath(str(PLUGIN_PYTHON_DIR))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _PLUGIN_PYTHON_REAL]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup
from mnx_core.cad import KERF_MODES, CadError
from mnx_core.params_dag import VERSION_RE
from mnx_core.pipeline import PipelineError, build_project_version

CAD_MODULES = ("build123d", "manifold3d", "trimesh")
REEXEC_ENV = "MNX_BUILD_REEXEC"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKER = 3

MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "report": "report",
        "no_venv": "The CAD environment ({venv}) is missing. Run monozukuri-next-setup first.",
        "venv_without_cad": (
            "The Python of the CAD environment ({python}) cannot import build123d, manifold3d or trimesh. "
            "Run monozukuri-next-setup again to repair it."
        ),
        "venv_cannot_run": (
            "The Python of the CAD environment ({python}) cannot be started ({error}). "
            "Run monozukuri-next-setup again to repair it."
        ),
    },
    "ja": {
        "report": "レポート",
        "no_venv": "CAD の環境（{venv}）がありません。先に monozukuri-next-setup を実行してください。",
        "venv_without_cad": (
            "CAD の環境の Python（{python}）が build123d・manifold3d・trimesh を読み込めません。"
            "monozukuri-next-setup をもう一度実行して直してください。"
        ),
        "venv_cannot_run": (
            "CAD の環境の Python（{python}）を起動できません（{error}）。"
            "monozukuri-next-setup をもう一度実行して直してください。"
        ),
    },
}


def _version(text: str) -> str:
    if not VERSION_RE.match(text):
        raise argparse.ArgumentTypeError(f"must match {VERSION_RE.pattern}, got {text!r}")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_version.py",
        description="Build a project version, export fabrication deliverables, render views, and run K0-K10 audit.",
    )
    parser.add_argument("project_dir", type=Path)
    parser.add_argument("version", type=_version)
    parser.add_argument("--tier", choices=("auto", "free", "pro"), default="auto")
    parser.add_argument("--kerf-mode", choices=sorted(KERF_MODES), default="slicer_lightburn")
    parser.add_argument("--no-chromium", action="store_true")
    parser.add_argument("--lang", choices=("en", "ja"), default="en")
    parser.add_argument("--json", action="store_true")
    return parser


def _has_cad() -> bool:
    try:
        for name in CAD_MODULES:
            importlib.import_module(name)
    except ImportError:
        return False
    return True


def _reexec(argv: Sequence[str], text: Dict[str, str]) -> int:
    if os.environ.get(REEXEC_ENV) == "1":
        print(text["venv_without_cad"].format(python=sys.executable), file=sys.stderr)
        return EXIT_ERROR
    try:
        paths = env_setup.resolve_env_paths()
    except env_setup.EnvBoundaryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    venv_python = paths.venv_python
    if not venv_python.is_file():
        print(text["no_venv"].format(venv=paths.venv_dir), file=sys.stderr)
        return EXIT_ERROR
    env = {**os.environ, REEXEC_ENV: "1"}
    try:
        return subprocess.run([str(venv_python), "-I", str(Path(__file__).resolve()), *argv], env=env).returncode
    except OSError as exc:
        print(text["venv_cannot_run"].format(python=venv_python, error=exc), file=sys.stderr)
        return EXIT_ERROR


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw: List[str] = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw)
    text = MESSAGES[args.lang]
    if not _has_cad():
        return _reexec(raw, text)
    if args.tier != "free" and importlib.util.find_spec("mnx_pro") is not None:
        import mnx_pro

        mnx_pro.register_pro_pipeline_hooks()
    try:
        res = build_project_version(
            args.project_dir,
            args.version,
            tier=args.tier,
            kerf_mode=args.kerf_mode,
            use_chromium=not args.no_chromium,
        )
    except (PipelineError, CadError, env_setup.EnvBoundaryError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    payload = {
        "project_dir": str(res.project_dir),
        "version": res.version,
        "tier_evaluated": res.tier_evaluated,
        "gate_passed": res.gate_passed,
        "summary": dict(res.summary),
        "exported_files": [dict(f) for f in res.exported_files],
        "view_files": list(res.view_files),
        "report_path": str(res.report_path),
        "audit_manifest_path": str(res.audit_manifest_path),
        "unverified_critical_fits": list(res.unverified_critical_fits),
        "warnings": list(res.warnings),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        s = res.summary
        print(f"{text['report']}: {res.report_path}")
        print(f"tier={res.tier_evaluated} blocker={s['blocker']} advisory={s['advisory']} unverified={s['unverified']} pass={s['pass']}")
    return EXIT_OK if res.gate_passed else EXIT_BLOCKER


if __name__ == "__main__":
    sys.exit(main())
