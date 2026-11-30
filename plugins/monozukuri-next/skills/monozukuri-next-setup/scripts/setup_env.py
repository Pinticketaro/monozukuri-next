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


def _positive_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a positive number, got {raw!r}") from exc
    if val <= 0 or val != val:
        raise argparse.ArgumentTypeError(f"must be > 0, got {raw!r}")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="setup_env.py",
        description="Provision and smoke-verify the isolated monozukuri-next Python 3.13 environment.",
    )
    parser.add_argument(
        "--install-uv",
        action="store_true",
        help="Install uv into user space if uv is not found.",
    )
    parser.add_argument(
        "--python313",
        type=str,
        default=None,
        help="Bootstrap venv from an existing local Python 3.13 interpreter instead of uv.",
    )
    parser.add_argument(
        "--lock-timeout",
        type=_positive_float,
        default=env_setup.DEFAULT_LOCK_TIMEOUT_SEC,
        help="Maximum seconds to wait for ~/.monozukuri-next/.setup.lock (default: 300).",
    )
    parser.add_argument(
        "--skip-chromium",
        action="store_true",
        help="Skip Playwright Chromium installation and configure M2 2D fallback mode.",
    )
    parser.add_argument(
        "--allow-swiftshader",
        action="store_true",
        help="Allow Headless Chromium --enable-unsafe-swiftshader for loopback smoke rendering.",
    )
    parser.add_argument(
        "--skip-font-download",
        action="store_true",
        help="Do not download fallback Noto Sans CJK JP font if system CJK font is missing.",
    )
    parser.add_argument(
        "--skip-disk-check",
        action="store_true",
        help="Skip pre-flight free disk space check.",
    )
    parser.add_argument("--json", action="store_true", help="Print structured JSON report.")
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
                        "lines": [f"ERROR: {exc}"],
                        "error": str(exc),
                        "env_record": None,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(f"ERROR: {exc}")
        return env_setup.EXIT_ERROR

    py313_path = Path(args.python313).expanduser() if args.python313 else None
    report = env_setup.provision_environment(
        paths=paths,
        platform_info=pinfo,
        install_uv=bool(args.install_uv),
        python313_path=py313_path,
        lock_timeout_sec=float(args.lock_timeout),
        skip_chromium=bool(args.skip_chromium),
        allow_swiftshader=bool(args.allow_swiftshader),
        skip_font_download=bool(args.skip_font_download),
        skip_disk_check=bool(args.skip_disk_check),
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        for line in report.lines:
            print(line)
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
