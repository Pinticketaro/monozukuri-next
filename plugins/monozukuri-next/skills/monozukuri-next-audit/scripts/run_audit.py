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
from typing import Dict, List, Optional, Sequence, Tuple

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
# 理由: 外から渡された PYTHONPATH に同名の mnx_core・mnx_pro があっても、同梱のものを先に読むため（仕様書 §3-1 (1)）
sys.path[:] = [p for p in sys.path if os.path.realpath(p or ".") != str(PLUGIN_PYTHON_DIR)]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup
from mnx_core.audit_run import (
    PROCESS_CHOICES,
    REPORT_NAME,
    AuditInputError,
    check_out_dir,
    default_out_dir,
    detect_target,
    run_audit,
)
from mnx_core.params_dag import VERSION_RE

CAD_MODULES = ("build123d", "manifold3d", "trimesh")
REEXEC_ENV = "MNX_AUDIT_REEXEC"
EXIT_OK, EXIT_ERROR, EXIT_BLOCKER = 0, 1, 3
MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "report": "report",
        "no_venv": "The CAD environment ({venv}) is missing. Run monozukuri-next-setup first.",
        "venv_without_cad": "The Python of the CAD environment ({python}) cannot import build123d, manifold3d or "
                            "trimesh. Run monozukuri-next-setup again to repair it.",
        "venv_cannot_run": "The Python of the CAD environment ({python}) cannot be started ({error}). "
                           "Run monozukuri-next-setup again to repair it.",
        "no_pro": "--tier pro needs mnx_pro, which is not installed.",
    },
    "ja": {
        "report": "レポート",
        "no_venv": "CAD の環境（{venv}）がありません。先に monozukuri-next-setup を実行してください。",
        "venv_without_cad": "CAD の環境の Python（{python}）が build123d・manifold3d・trimesh を読み込めません。"
                            "monozukuri-next-setup をもう一度実行して直してください。",
        "venv_cannot_run": "CAD の環境の Python（{python}）を起動できません（{error}）。"
                           "monozukuri-next-setup をもう一度実行して直してください。",
        "no_pro": "--tier pro には mnx_pro が要りますが、入っていません。",
    },
}


def _version(text: str) -> str:
    if not VERSION_RE.match(text):
        raise argparse.ArgumentTypeError(f"must match {VERSION_RE.pattern}, got {text!r}")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run_audit.py", description="Read-only K0-K12 audit of a project or CAD files.")
    parser.add_argument("target", type=Path)
    parser.add_argument("--version", type=_version)
    parser.add_argument("--process", choices=PROCESS_CHOICES, default="auto")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--tier", choices=("auto", "free", "pro"), default="auto")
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


def _checkers(tier: str) -> Optional[Tuple[str, tuple]]:
    from mnx_core.checks_core import register_core_checkers
    from mnx_core.checks_report import list_checkers

    register_core_checkers()
    if tier == "free":
        return "free", list_checkers("free")
    if importlib.util.find_spec("mnx_pro") is None:
        return None if tier == "pro" else ("free", list_checkers("free"))
    import mnx_pro

    mnx_pro.register_pro_checkers()
    return "pro", list_checkers("pro")


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw: List[str] = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw)
    text = MESSAGES[args.lang]
    if not _has_cad():
        return _reexec(raw, text)
    chosen = _checkers(args.tier)
    if chosen is None:
        print(text["no_pro"], file=sys.stderr)
        return EXIT_ERROR
    tier, checkers = chosen
    try:
        audit = detect_target(args.target, manifest=args.manifest, version=args.version, process=args.process)
        out_dir = args.out or default_out_dir(args.target, env_setup.resolve_env_paths().cache_dir)
        check_out_dir(args.target, out_dir)
        report = run_audit(audit, checkers, out_dir, tier=tier, use_chromium=not args.no_chromium)
        report_path = Path(out_dir) / REPORT_NAME
        env_setup.atomic_write_json(report_path, report)
    except (AuditInputError, env_setup.EnvBoundaryError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        s = report["summary"]
        print(f"{text['report']}: {report_path}")
        print(f"blocker={s['blocker']} advisory={s['advisory']} unverified={s['unverified']} pass={s['pass']}")
        for f in report["findings"]:
            if f["severity"] != "unverified":
                print(f"  {f['severity']:8} {f['finding_key']} {f.get('auto_section') or ''}".rstrip())
    return EXIT_BLOCKER if report["summary"]["blocker"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
