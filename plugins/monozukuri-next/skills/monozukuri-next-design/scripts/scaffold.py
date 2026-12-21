#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
_PLUGIN_PYTHON_REAL = os.path.realpath(str(PLUGIN_PYTHON_DIR))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _PLUGIN_PYTHON_REAL]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core.pipeline import PipelineError, scaffold_project

EXIT_OK = 0
EXIT_ERROR = 1


def _split_csv(raw: str) -> List[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scaffold.py",
        description="Initialize a new monozukuri-next project skeleton.",
    )
    parser.add_argument("--dest", required=True, type=Path)
    parser.add_argument("--title", required=True)
    parser.add_argument("--tier", required=True, type=int, choices=(1, 2, 3))
    parser.add_argument("--processes", required=True)
    parser.add_argument("--lang", choices=("en", "ja"), default="en")
    parser.add_argument("--expertise", choices=("standard", "expert"), default="standard")
    parser.add_argument("--suppliers", default="")
    parser.add_argument("--slug", default=None)
    parser.add_argument("--git", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    processes = _split_csv(args.processes)
    suppliers = _split_csv(args.suppliers) if args.suppliers else []
    try:
        result = scaffold_project(
            args.dest,
            title=args.title,
            tier=args.tier,
            processes=processes,
            lang=args.lang,
            expertise=args.expertise,
            target_suppliers=suppliers,
            slug=args.slug,
            init_git=args.git,
            overwrite=args.overwrite,
        )
    except (PipelineError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    payload = {
        "project_dir": str(result.project_dir),
        "version": result.version,
        "created_files": list(result.created_files),
        "git_initialized": result.git_initialized,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if args.lang == "ja":
            print(f"プロジェクトを作成しました: {result.project_dir} ({len(result.created_files)} ファイル)")
        else:
            print(f"Created project: {result.project_dir} ({len(result.created_files)} files)")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
