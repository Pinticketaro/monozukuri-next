#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
_PLUGIN_PYTHON_REAL = os.path.realpath(str(PLUGIN_PYTHON_DIR))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _PLUGIN_PYTHON_REAL]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup, params_dag, synth


def _path(raw, label):
    if raw is None:
        return None
    if not raw.strip() or raw != raw.strip():
        raise ValueError(f"{label}: expected a nonempty path without surrounding whitespace")
    try:
        path = Path(raw).expanduser().absolute()
    except RuntimeError as exc:
        raise ValueError(f"{label}: {exc}") from None
    return env_setup._validate_isolated_dir(str(path), label, Path.home())


def _overlap(left, right):
    a, b = Path(str(left).casefold()), Path(str(right).casefold())
    return a == b or a in b.parents or b in a.parents or (left.exists() and right.exists() and left.samefile(right))


def _float(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON number: {raw}")
    return value


def _read(text):
    value = json.loads(text, object_pairs_hook=params_dag._no_duplicate_keys,
                       parse_constant=params_dag._reject_constant, parse_float=_float)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("tool", choices=(*synth.SYNTH_TOOL_ORDER, "bundle"))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--request")
    source.add_argument("--input")
    parser.add_argument("--params")
    parser.add_argument("--apply-params")
    parser.add_argument("--out")
    parser.add_argument("--tier", choices=synth.TIER_CHOICES, default="auto")
    parser.add_argument("--lang", choices=("en", "ja"), default="en")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.apply_params is not None and args.params is None:
        parser.error("--apply-params requires --params")
    try:
        params = _path(args.params, "--params")
        output = _path(args.out, "--out")
        target = _path(args.apply_params, "--apply-params")
        source_path = None if args.input == "-" else _path(args.input, "--input")
        for dest, inputs in ((output, (params, target, source_path)), (target, (source_path,))):
            if dest and any(p and _overlap(p, dest) for p in inputs):
                raise ValueError("Report, request and parameter files must be distinct")
        if args.tier != "free" and (PLUGIN_PYTHON_DIR / "mnx_pro" / "synth.py").is_file():
            from mnx_pro import register_pro_synth_solvers

            register_pro_synth_solvers()
        if args.tool in synth.PRO_SYNTH_TOOLS and (args.tier == "free" or not synth.get_synth_solver(args.tool)):
            raise synth.SynthTierError(f"{args.tool} requires mnx_pro and --tier pro or auto")
        if args.input == "-":
            request = _read(sys.stdin.buffer.read().decode("utf-8-sig"))
        elif source_path:
            request = _read(source_path.read_text(encoding="utf-8-sig"))
        else:
            request = _read(args.request)
        base = _read(params.read_text(encoding="utf-8-sig")) if params else None
        bundle = request if args.tool == "bundle" else {args.tool: request}
        report = synth.run_synthesis_bundle(bundle, base_params_doc=base, tier=args.tier)
        serialized = json.dumps(report, allow_nan=False, ensure_ascii=False, indent=2)
        serialized.encode("utf-8")
        updated = None
        if target and report["gate_passed"]:
            updated = synth.apply_params_patch(base, report["params_patch"])
            json.dumps(updated, allow_nan=False, ensure_ascii=False).encode("utf-8")
        if output:
            env_setup.atomic_write_json(output, report)
        if updated is not None:
            env_setup.atomic_write_json(target, updated)
        if args.json:
            print(serialized)
        else:
            labels = ("合格", "要修正", "注意", "未検証") if args.lang == "ja" else ("Pass", "Blocker", "Advisory", "Unverified")
            print("  ".join(f"{label} {report['summary'][key]}" for label, key in
                            zip(labels, ("pass", "blocker", "advisory", "unverified"))))
            for finding in report["findings"]:
                print(f"{finding['id']}  {finding['suggested_action']}")
        return 0 if report["gate_passed"] else 3
    except (OSError, ValueError, RecursionError, ArithmeticError, ImportError) as exc:
        print(f"synthesize: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
