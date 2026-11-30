#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
# 理由: 初回起動時はホスト標準Pythonから直接スクリプトが呼ばれるため同梱mnx_coreを検索パスへ追加する
if str(PLUGIN_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_env.py",
        description="Read-only environment verifier for monozukuri-next.",
    )
    parser.add_argument("--json", action="store_true", help="Print structured JSON status.")
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Run full B-rep, unit, manifold3d, and rendering smoke check in a temporary directory.",
    )
    parser.add_argument(
        "--allow-swiftshader",
        action="store_true",
        help="Allow Headless Chromium SwiftShader software WebGL on loopback during --deep check.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        pinfo = env_setup.PlatformInfo.current()
        paths = env_setup.resolve_env_paths(platform_info=pinfo)
    except env_setup.EnvBoundaryError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "exit_code": env_setup.EXIT_ERROR,
                        "python_posix": "",
                        "fallback_mode": "",
                        "lines": [f"BROKEN: {exc}"],
                        "issues": [f"BROKEN: {exc}"],
                        "env_record": None,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(f"BROKEN: {exc}")
        return env_setup.EXIT_ERROR

    report = env_setup.check_environment(
        paths=paths,
        platform_info=pinfo,
        deep=bool(args.deep),
        allow_swiftshader=bool(args.allow_swiftshader),
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        for line in report.lines:
            print(line)
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
