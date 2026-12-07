#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[3] / "python"
# 理由: 外の PYTHONPATH にある別の mnx_core を読まないよう、同梱の python/ を必ず先頭に置く（仕様書 §2-5）
_PLUGIN_PYTHON_REAL = os.path.realpath(str(PLUGIN_PYTHON_DIR))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _PLUGIN_PYTHON_REAL]
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

from mnx_core import env_setup, library_store
from mnx_core.params_dag import LIBRARY_KINDS

EXIT_OK = env_setup.EXIT_OK
EXIT_ERROR = env_setup.EXIT_ERROR
EXIT_LOCK_TIMEOUT = env_setup.EXIT_LOCK_TIMEOUT

KIND_CHOICES: Tuple[str, ...] = tuple(sorted(LIBRARY_KINDS))

Outcome = Tuple[int, Dict[str, object], List[str]]


def _lock_timeout(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number of seconds > 0, got {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite number of seconds > 0, got {raw!r}")
    return val


def _add_common(parser: argparse.ArgumentParser, *, lock: bool = False) -> None:
    if lock:
        parser.add_argument(
            "--lock-timeout",
            type=_lock_timeout,
            default=library_store.DEFAULT_LOCK_TIMEOUT_SEC,
            help="Seconds to wait for the library lock (default: 30).",
        )
    parser.add_argument("--json", action="store_true", help="Print a JSON report.")


def _cmd_list(args: argparse.Namespace, library_dir: Path) -> Outcome:
    kinds = None if args.kind == "all" else [args.kind]
    entries = library_store.list_records(library_dir, kinds)
    lines = [f"library: {library_dir}"]
    if not entries:
        lines.append("(no records)")
    for e in entries:
        mark = "" if e.valid else f"  INVALID ({len(e.errors)} errors; run validate)"
        lines.append(f"{e.kind}/{e.id}  status={e.status}  name={e.name!r}{mark}")
    payload = {"library_dir": str(library_dir), "records": [e.to_dict() for e in entries]}
    return EXIT_OK, payload, lines


def _cmd_show(args: argparse.Namespace, library_dir: Path) -> Outcome:
    record = library_store.load_record(library_dir, args.kind, args.id)
    path = library_store.record_path(library_dir, args.kind, args.id)
    payload = {"kind": args.kind, "id": args.id, "path": str(path), "record": record}
    return EXIT_OK, payload, [json.dumps(record, indent=2, ensure_ascii=False)]


def _cmd_validate(args: argparse.Namespace, library_dir: Path) -> Outcome:
    path = Path(args.path)
    if not path.is_file():
        raise library_store.LibraryNotFoundError(f"{path} is not a file")
    record = library_store.load_json_file(path)
    if args.kind != "auto":
        kind = args.kind
    elif isinstance(record, dict) and type(record.get("kind")) is str and record["kind"] in LIBRARY_KINDS:
        kind = record["kind"]
    elif path.parent.name in LIBRARY_KINDS:
        kind = path.parent.name
    else:
        raise library_store.LibraryValidationError(
            [f"{path}: cannot tell the record kind; set \"kind\" in the record or pass --kind"]
        )
    errors: List[str] = []
    stored = library_store.is_library_location(path, library_dir)
    if stored:
        errors.extend(library_store.stored_record_errors(path, library_dir, kind, record))
    elif isinstance(record, dict):
        record = library_store.stamp_record(record)
    errors.extend(library_store.validate_record(record, expected_kind=kind))
    checked_as = "stored record" if stored else "put input (updated_at is set by put)"
    payload = {"path": str(path), "kind": kind, "checked_as": checked_as, "valid": not errors, "errors": errors}
    if errors:
        return EXIT_ERROR, payload, [f"INVALID {kind} record {path} (checked as {checked_as})"] + [
            f"  - {e}" for e in errors
        ]
    return EXIT_OK, payload, [f"OK {kind} record {path} (checked as {checked_as})"]


def _cmd_put(args: argparse.Namespace, library_dir: Path) -> Outcome:
    record = library_store.load_json_file(Path(args.json_path))
    result = library_store.put_record(
        library_dir, args.kind, record, overwrite=args.overwrite, lock_timeout=args.lock_timeout
    )
    payload = {
        "kind": result.kind,
        "id": result.id,
        "path": str(result.path),
        "overwritten": result.overwritten,
        "updated_at": result.updated_at,
    }
    verb = "replaced" if result.overwritten else "added"
    return EXIT_OK, payload, [f"{verb} {result.kind}/{result.id} -> {result.path}"]


def _cmd_record(args: argparse.Namespace, library_dir: Path) -> Outcome:
    outcomes = library_store.record_coupon_measurements(
        library_dir, Path(args.coupons_csv), lock_timeout=args.lock_timeout
    )
    lines = [
        f"line {o.line}: {o.target} specs.{o.param_key} = {o.value} ({o.action}, coupon {o.coupon_id})"
        for o in outcomes
    ] or ["(no rows)"]
    return EXIT_OK, {"rows": [o.to_dict() for o in outcomes]}, lines


def _cmd_snapshot_fab(args: argparse.Namespace, library_dir: Path) -> Outcome:
    snapshot = library_store.snapshot_fab_entries(
        library_dir, machine_id=args.machine, material_id=args.material, supplier_id=args.supplier
    )
    payload = snapshot.to_dict()
    lines = [f"fab snapshot from {', '.join(snapshot.sources)}: {len(snapshot.fab)} entries"]
    for c in snapshot.conflicts:
        chosen = c["chosen"]
        assert isinstance(chosen, dict)
        lines.append(f"  {c['key']}: took {chosen['from']} ({chosen['status']}) over {len(c['dropped'])} other(s)")
    if args.out is not None:
        out = Path(args.out)
        if out.exists():
            raise library_store.LibraryConflictError(f"{out} already exists; remove it or choose another --out path")
        env_setup.atomic_write_json(out, snapshot.fab)
        payload["out"] = str(out)
        lines.append(f"wrote {out}")
    else:
        lines.append(json.dumps(snapshot.fab, indent=2, ensure_ascii=False))
    return EXIT_OK, payload, lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="library.py",
        description="Manage the personal monozukuri-next library (~/.monozukuri-next/library/).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="List library records.")
    p.add_argument("--kind", choices=("all",) + KIND_CHOICES, default="all")
    _add_common(p)
    p.set_defaults(handler=_cmd_list)

    p = sub.add_parser("show", help="Show one library record.")
    p.add_argument("kind", choices=KIND_CHOICES)
    p.add_argument("id")
    _add_common(p)
    p.set_defaults(handler=_cmd_show)

    p = sub.add_parser("validate", help="Check a record JSON file against the library schema.")
    p.add_argument("path")
    p.add_argument("--kind", choices=("auto",) + KIND_CHOICES, default="auto")
    _add_common(p)
    p.set_defaults(handler=_cmd_validate)

    p = sub.add_parser("put", help="Add or replace a record from a JSON file.")
    p.add_argument("kind", choices=KIND_CHOICES)
    p.add_argument("json_path")
    p.add_argument("--overwrite", action="store_true", help="Replace an existing record with the same id.")
    _add_common(p, lock=True)
    p.set_defaults(handler=_cmd_put)

    p = sub.add_parser("record", help="Record test-piece measurements from coupons.csv.")
    p.add_argument("--coupons-csv", required=True)
    _add_common(p, lock=True)
    p.set_defaults(handler=_cmd_record)

    p = sub.add_parser("snapshot-fab", help="Copy library specs into a params 'fab' section.")
    p.add_argument("--machine")
    p.add_argument("--material")
    p.add_argument("--supplier")
    p.add_argument("--out", help="Write the fab entries to a new JSON file.")
    _add_common(p)
    p.set_defaults(handler=_cmd_snapshot_fab)
    return parser


def _emit(as_json: bool, code: int, payload: Dict[str, object], lines: Sequence[str]) -> int:
    if as_json:
        print(json.dumps(dict(payload, ok=code == EXIT_OK), indent=2, ensure_ascii=False))
    else:
        stream = sys.stdout if code == EXIT_OK else sys.stderr
        for line in lines:
            print(line, file=stream)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "snapshot-fab" and not (args.machine or args.material or args.supplier):
        parser.error("snapshot-fab needs at least one of --machine, --material, --supplier")
    handler: Callable[[argparse.Namespace, Path], Outcome] = args.handler
    try:
        library_dir = env_setup.resolve_env_paths().library_dir
        code, payload, lines = handler(args, library_dir)
    except env_setup.LockTimeoutError as exc:
        return _emit(args.json, EXIT_LOCK_TIMEOUT, {"error": str(exc)}, [f"error: {exc}"])
    except library_store.LibraryValidationError as exc:
        errors = list(exc.errors)
        return _emit(args.json, EXIT_ERROR, {"error": "validation failed", "errors": errors},
                     ["error: validation failed"] + [f"  - {e}" for e in errors])
    except (env_setup.EnvBoundaryError, library_store.LibraryError, OSError) as exc:
        return _emit(args.json, EXIT_ERROR, {"error": str(exc)}, [f"error: {exc}"])
    return _emit(args.json, code, payload, lines)


if __name__ == "__main__":
    sys.exit(main())
