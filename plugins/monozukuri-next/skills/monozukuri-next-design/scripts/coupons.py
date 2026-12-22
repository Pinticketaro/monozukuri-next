#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
_PLUGIN_PYTHON_REAL = os.path.realpath(str(PLUGIN_PYTHON_DIR))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _PLUGIN_PYTHON_REAL]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup
from mnx_core.cad import CadError
from mnx_core.params_dag import VERSION_RE
from mnx_core.pipeline import COUPON_KINDS, PipelineError, SliceSpec, generate_project_coupons

CAD_MODULES = ("build123d", "manifold3d", "trimesh")
REEXEC_ENV = "MNX_COUPONS_REEXEC"
EXIT_OK = 0
EXIT_ERROR = 1

MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "manifest": "manifest",
        "csv": "coupons_csv",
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
        "manifest": "マニフェスト",
        "csv": "計測台帳",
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


def _parse_vec3_csv(text: str, label: str) -> Tuple[float, float, float]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(f"{label} must have 3 comma-separated numbers, got {text!r}")
    try:
        vals = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{label} contains non-numeric value: {exc}") from None
    if not all(math.isfinite(v) for v in vals):
        raise argparse.ArgumentTypeError(f"{label} must be finite numbers, got {text!r}")
    return (vals[0], vals[1], vals[2])


def _parse_slices(raw_slices: Sequence[str]) -> Tuple[SliceSpec, ...]:
    parsed_raw: List[Tuple[Tuple[str, ...], Tuple[float, float, float], Tuple[float, float, float], Optional[str]]] = []
    explicit_ids: Set[str] = set()
    for raw in raw_slices:
        segments = raw.split(":")
        if len(segments) not in (3, 4):
            raise argparse.ArgumentTypeError(
                f"--slice must be '<part_keys>:<xmin>,<ymin>,<zmin>:<xmax>,<ymax>,<zmax>[:<slice_id>]', got {raw!r}"
            )
        pkeys = tuple(p.strip() for p in segments[0].split(",") if p.strip())
        if not pkeys:
            raise argparse.ArgumentTypeError(f"--slice must specify at least one part_key, got {raw!r}")
        bmin = _parse_vec3_csv(segments[1], "bbox_min_mm")
        bmax = _parse_vec3_csv(segments[2], "bbox_max_mm")
        sid: Optional[str] = None
        if len(segments) == 4 and segments[3].strip():
            sid = segments[3].strip()
            explicit_ids.add(sid)
        parsed_raw.append((pkeys, bmin, bmax, sid))

    result: List[SliceSpec] = []
    auto_idx = 1
    for pkeys, bmin, bmax, sid in parsed_raw:
        if sid is None:
            while f"sub{auto_idx:02d}" in explicit_ids:
                auto_idx += 1
            sid = f"sub{auto_idx:02d}"
            explicit_ids.add(sid)
            auto_idx += 1
        result.append(SliceSpec(part_keys=pkeys, bbox_min_mm=bmin, bbox_max_mm=bmax, slice_id=sid))
    return tuple(result)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coupons.py",
        description="Generate calibration test coupons and/or specified BBox sub-slices.",
    )
    parser.add_argument("project_dir", type=Path)
    parser.add_argument("version", type=_version)
    parser.add_argument("--kinds", default=None)
    parser.add_argument("--insert-sizes", default="M3")
    parser.add_argument("--slice", dest="slices", action="append", default=[])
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
    parser = build_parser()
    args = parser.parse_args(raw)
    try:
        slice_specs = _parse_slices(args.slices)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))

    kinds: Optional[Tuple[str, ...]]
    if args.kinds is None:
        kinds = None
    elif args.kinds.strip().lower() == "none":
        kinds = ()
    else:
        kinds = tuple(k.strip() for k in args.kinds.split(",") if k.strip())
        unknown = [k for k in kinds if k not in COUPON_KINDS]
        if unknown or not kinds:
            parser.error(f"--kinds must be 'none' or a comma list of {', '.join(COUPON_KINDS)}, got {args.kinds!r}")

    insert_sizes = tuple(s.strip() for s in args.insert_sizes.split(",") if s.strip())

    text = MESSAGES[args.lang]
    if not _has_cad():
        return _reexec(raw, text)

    try:
        res = generate_project_coupons(
            args.project_dir,
            args.version,
            kinds=kinds,
            insert_sizes=insert_sizes,
            slices=slice_specs,
        )
    except (PipelineError, CadError, env_setup.EnvBoundaryError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    payload = {
        "project_dir": str(res.project_dir),
        "version": res.version,
        "coupons_dir": str(res.coupons_dir),
        "generated_files": [dict(f) for f in res.generated_files],
        "csv_path": str(res.csv_path),
        "manifest_path": str(res.manifest_path),
        "warnings": list(res.warnings),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"{text['manifest']}: {res.manifest_path}")
        print(f"{text['csv']}: {res.csv_path}")
        print(f"generated={len(res.generated_files)} warnings={len(res.warnings)}")
        for line in res.warnings:
            print(f"warning: {line}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
