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

from mnx_core import env_setup, library_store, theory
from mnx_core.params_dag import LIBRARY_KINDS, VALID_PROCESSES, _no_duplicate_keys, _reject_constant

EXIT_OK = env_setup.EXIT_OK
EXIT_ERROR = env_setup.EXIT_ERROR
EXIT_LOCK_TIMEOUT = env_setup.EXIT_LOCK_TIMEOUT

KIND_CHOICES: Tuple[str, ...] = tuple(sorted(LIBRARY_KINDS))
THEORY_KIND = "theory"

Outcome = Tuple[int, Dict[str, object], List[str]]


def _lock_timeout(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number of seconds > 0, got {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite number of seconds > 0, got {raw!r}")
    return val


def _bounded_int(lo: int, hi: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            val = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{lo}, {hi}], got {raw!r}") from exc
        if not lo <= val <= hi:
            raise argparse.ArgumentTypeError(f"must be an integer in [{lo}, {hi}], got {raw!r}")
        return val

    return parse


def _page_spec(raw: str) -> Tuple[int, ...]:
    try:
        return theory.parse_page_spec(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _json_object(raw: str) -> Dict[str, object]:
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise argparse.ArgumentTypeError(f"must be a JSON object, e.g. '{{\"x\": 1.0}}': {exc}") from exc
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("must be a JSON object, e.g. '{\"x\": 1.0}'")
    bad_text = theory.unencodable_text(value, "inputs")
    if bad_text:
        raise argparse.ArgumentTypeError("; ".join(bad_text))
    return value


def _query(raw: str) -> str:
    if not theory.query_tokens(raw):
        raise argparse.ArgumentTypeError(
            f"{theory.printable(raw)!r} has no word to search for "
            "(words need 2 or more ASCII letters or digits, or 1 or more other characters)"
        )
    return raw


def _add_common(parser: argparse.ArgumentParser, *, lock: bool = False) -> None:
    if lock:
        parser.add_argument(
            "--lock-timeout",
            type=_lock_timeout,
            default=library_store.DEFAULT_LOCK_TIMEOUT_SEC,
            help="Seconds to wait for the library lock (default: 30).",
        )
    parser.add_argument("--json", action="store_true", help="Print a JSON report.")


def _layers(args: argparse.Namespace, paths: env_setup.EnvPaths) -> List[theory.TheoryLayer]:
    return theory.resolve_theory_layers(
        paths.library_dir, paths.plugin_root, dev_theory_dir=getattr(args, "dev_theory_dir", None)
    )


def _cmd_list(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    library_dir = paths.library_dir
    entries = [] if args.kind == THEORY_KIND else library_store.list_records(
        library_dir, None if args.kind == "all" else [args.kind]
    )
    lines = [f"library: {library_dir}"]
    for e in entries:
        mark = "" if e.valid else f"  INVALID ({len(e.errors)} errors; run validate)"
        lines.append(f"{e.kind}/{e.id}  status={e.status}  name={e.name!r}{mark}")
    payload: Dict[str, object] = {"library_dir": str(library_dir), "records": [e.to_dict() for e in entries]}
    if args.kind in ("all", THEORY_KIND):
        try:
            layers = _layers(args, paths)
        except theory.TheoryError as exc:
            # 理由: 環境変数 MNX_DEV_THEORY_DIR の誤りで、理論カードと関係のないレコードの一覧まで止めないため。--kind theory と、引数で明示した --dev-theory-dir の誤りは終了コード 1 にする
            if args.kind == THEORY_KIND or args.dev_theory_dir is not None:
                raise
            payload["theory_error"] = str(exc)
            lines.append(f"theory: error: {exc}")
            layers = []
        cards = theory.list_theory_cards(layers)
        if layers:
            payload["theory_layers"] = [layer.to_dict() for layer in layers]
            payload["theory"] = [c.to_dict() for c in cards]
        for c in cards:
            mark = "" if c.check.valid else f"  INVALID ({len(c.check.errors)} errors; run theory validate)"
            shadow = f"  (overridden by {c.shadowed_by})" if c.shadowed_by else ""
            lines.append(f"theory/{c.stem}  layer={c.layer}{shadow}{mark}")
    if len(lines) == 1:
        lines.append("(no records)")
    return EXIT_OK, payload, lines


def _cmd_show(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    if args.kind == THEORY_KIND:
        resolved = theory.resolve_card(_layers(args, paths), args.id)
        report = theory.card_to_report(resolved)
        return EXIT_OK, {"kind": THEORY_KIND, "id": args.id, "card": report}, [
            json.dumps(report, indent=2, ensure_ascii=False)
        ]
    library_dir = paths.library_dir
    record = library_store.load_record(library_dir, args.kind, args.id)
    path = library_store.record_path(library_dir, args.kind, args.id)
    payload = {"kind": args.kind, "id": args.id, "path": str(path), "record": record}
    return EXIT_OK, payload, [json.dumps(record, indent=2, ensure_ascii=False)]


def _theory_validate(path: Path) -> Outcome:
    if not path.is_file():
        raise theory.TheoryNotFoundError(f"{path} is not a file")
    check = theory.validate_theory_card(path)
    payload = dict(check.to_dict(), kind=THEORY_KIND)
    if not check.valid:
        return EXIT_ERROR, payload, [f"INVALID theory card {path}"] + [f"  - {e}" for e in check.errors]
    lines = [f"OK theory card {path} ({len(check.cases)} test cases match the source)"]
    return EXIT_OK, payload, lines


def _cmd_validate(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    library_dir = paths.library_dir
    path = Path(args.path)
    if args.kind == THEORY_KIND or (args.kind == "auto" and path.suffix.lower() == ".md"):
        return _theory_validate(path)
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


def _cmd_put(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    record = library_store.load_json_file(Path(args.json_path))
    result = library_store.put_record(
        paths.library_dir, args.kind, record, overwrite=args.overwrite, lock_timeout=args.lock_timeout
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


def _cmd_record(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    outcomes = library_store.record_coupon_measurements(
        paths.library_dir, Path(args.coupons_csv), lock_timeout=args.lock_timeout
    )
    lines = [
        f"line {o.line}: {o.target} specs.{o.param_key} = {o.value} ({o.action}, coupon {o.coupon_id})"
        for o in outcomes
    ] or ["(no rows)"]
    return EXIT_OK, {"rows": [o.to_dict() for o in outcomes]}, lines


def _cmd_snapshot_fab(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    snapshot = library_store.snapshot_fab_entries(
        paths.library_dir, machine_id=args.machine, material_id=args.material, supplier_id=args.supplier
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


def _cmd_theory_inspect(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    report = theory.inspect_source(
        Path(args.path), query=args.query, pages=args.pages, max_pages=args.max_pages,
        venv_python_hint=paths.venv_python_posix,
    )
    if report["kind"] == "image":
        return EXIT_OK, report, [
            f"{report['path']}: {str(report['format']).upper()} image {report['width']}x{report['height']}",
            str(report["guidance"]),
        ]
    lines = [
        f"{report['path']}: {report['page_count']} pages, text layer: {report['text_layer']}, "
        f"selected by {report['selected_by']}"
    ]
    outline = report["outline"]
    assert isinstance(outline, list)
    for entry in outline:
        lines.append(f"{'  ' * int(entry['depth'])}- {entry['title']} (p. {entry['page']})")
    if "guidance" in report:
        lines.append(str(report["guidance"]))
    if "text_quality_warning" in report:
        lines.append(f"warning: {report['text_quality_warning']}")
    excerpts = report["pages"]
    assert isinstance(excerpts, list)
    for page in excerpts:
        cut = " [truncated]" if page["truncated"] else ""
        lines.append(f"===== page {page['page']} (query {page['query_score']}, signals {page['signal_score']}){cut}")
        lines.append(str(page["text"]))
    return EXIT_OK, report, lines


def _cmd_theory_validate(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    return _theory_validate(Path(args.card_md_path))


def _cmd_theory_register(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    layers = {layer.name: layer for layer in _layers(args, paths)}
    if args.dest not in layers:
        raise theory.TheoryNotFoundError(
            "no dev theory folder: pass --dev-theory-dir, set MNX_DEV_THEORY_DIR, "
            "or create research/mech_theory in the development workspace"
        )
    result = theory.register_card(
        Path(args.card_md_path), layers[args.dest], overwrite=args.overwrite,
        allow_parallel_topic=args.allow_parallel_topic, lock_timeout=args.lock_timeout,
    )
    verb = "replaced" if result.overwritten else "registered"
    lines = [f"{verb} {result.layer}/{result.id} -> {result.path}",
             f"rebuilt {result.index_path} ({result.index_cards} cards)"]
    if result.parallel_topics:
        lines.append(f"  same topic signature as {list(result.parallel_topics)} (allowed by --allow-parallel-topic)")
    for skipped in result.skipped_invalid:
        lines.append(f"  skipped invalid card {skipped} (run theory validate)")
    return EXIT_OK, result.to_dict(), lines


def _cmd_theory_search(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    layers = _layers(args, paths)
    hits, invalid = theory.search_cards(
        layers, domain=args.domain, process=args.process, topic=args.topic, query=args.query, limit=args.limit
    )
    payload = {
        "layers": [layer.to_dict() for layer in layers],
        "results": [h.to_dict() for h in hits],
        "invalid_cards": [c.to_dict() for c in invalid],
    }
    lines = [f"{h.layer}/{h.card.id}  score={h.score}  {h.card.title}" for h in hits] or ["(no matching cards)"]
    for c in invalid:
        lines.append(f"  skipped invalid card {c.layer}/{c.stem} (run theory validate)")
    return EXIT_OK, payload, lines


def _cmd_theory_eval(args: argparse.Namespace, paths: env_setup.EnvPaths) -> Outcome:
    resolved = theory.resolve_card(_layers(args, paths), args.card_id)
    card = resolved.card
    result = theory.evaluate_card(card, args.inputs, allow_out_of_bounds=args.allow_out_of_bounds)
    payload = {
        "card_id": card.id,
        "layer": resolved.layer,
        "path": str(resolved.path),
        "overrides_layers": list(resolved.overrides_layers),
        "status": result.status,
        "outputs": {k: {"value": v, "unit": card.outputs[k]} for k, v in result.outputs.items()},
        "inputs": {k: {"value": v, "unit": card.variables[k]["unit"]} for k, v in sorted(result.inputs.items())},
        "warnings": list(result.warnings),
        "source": card.source,
        "provenance": card.provenance,
    }
    lines = [f"{resolved.layer}/{card.id}  status={result.status}"]
    lines += [f"  {k} = {v!r} {card.outputs[k]}" for k, v in result.outputs.items()]
    lines += [f"  warning: {w}" for w in result.warnings]
    return EXIT_OK, payload, lines


def _add_dev_dir(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dev-theory-dir",
        help="Development theory card folder (layer 3). An empty value turns layer 3 off.",
    )


def _add_theory_parser(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    p = sub.add_parser("theory", help="Executable theory cards: inspect, validate, register, search, eval.")
    tsub = p.add_subparsers(dest="theory_command", required=True)

    t = tsub.add_parser("inspect", help="Pick the 2-5 relevant pages of a PDF, or check an image.")
    t.add_argument("path")
    t.add_argument("--query", type=_query, help="Words to look for (formula names, quantities, units).")
    t.add_argument("--pages", type=_page_spec, help=f"Pages to extract, e.g. 12-15 (1-based, max {theory.MAX_INSPECT_PAGES}).")
    t.add_argument("--max-pages", type=_bounded_int(1, theory.MAX_INSPECT_PAGES), default=theory.DEFAULT_INSPECT_PAGES)
    _add_common(t)
    t.set_defaults(handler=_cmd_theory_inspect)

    t = tsub.add_parser("validate", help="Check a card and run its worked examples.")
    t.add_argument("card_md_path")
    _add_common(t)
    t.set_defaults(handler=_cmd_theory_validate)

    t = tsub.add_parser("register", help="Validate a card and add it to the user or dev layer.")
    t.add_argument("card_md_path")
    t.add_argument("--dest", choices=(theory.LAYER_USER, theory.LAYER_DEV), default=theory.LAYER_USER)
    _add_dev_dir(t)
    t.add_argument("--overwrite", action="store_true", help="Replace a card with the same id in that layer.")
    t.add_argument("--allow-parallel-topic", action="store_true",
                   help="Allow a second card with the same domain, topics, inputs and outputs.")
    _add_common(t, lock=True)
    t.set_defaults(handler=_cmd_theory_register)

    t = tsub.add_parser("search", help="Find cards by domain, process, topic or words.")
    t.add_argument("--domain", choices=sorted(theory.THEORY_DOMAINS))
    t.add_argument("--process", choices=sorted(VALID_PROCESSES))
    t.add_argument("--topic")
    t.add_argument("--query", type=_query)
    t.add_argument("--limit", type=_bounded_int(1, theory.MAX_SEARCH_LIMIT), default=theory.DEFAULT_SEARCH_LIMIT)
    _add_dev_dir(t)
    _add_common(t)
    t.set_defaults(handler=_cmd_theory_search)

    t = tsub.add_parser("eval", help="Run a card with your inputs (the card is validated first).")
    t.add_argument("card_id")
    t.add_argument("--inputs", type=_json_object, required=True, help="JSON object of input values.")
    t.add_argument("--allow-out-of-bounds", action="store_true",
                   help="Compute outside the card's range; the result is marked provisional.")
    _add_dev_dir(t)
    _add_common(t)
    t.set_defaults(handler=_cmd_theory_eval)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="library.py",
        description="Manage the personal monozukuri-next library (~/.monozukuri-next/library/) and theory cards.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="List library records and theory cards.")
    p.add_argument("--kind", choices=("all",) + KIND_CHOICES + (THEORY_KIND,), default="all")
    _add_dev_dir(p)
    _add_common(p)
    p.set_defaults(handler=_cmd_list)

    p = sub.add_parser("show", help="Show one library record or theory card.")
    p.add_argument("kind", choices=KIND_CHOICES + (THEORY_KIND,))
    p.add_argument("id")
    _add_dev_dir(p)
    _add_common(p)
    p.set_defaults(handler=_cmd_show)

    p = sub.add_parser("validate", help="Check a record JSON file or a theory card (.md).")
    p.add_argument("path")
    p.add_argument("--kind", choices=("auto",) + KIND_CHOICES + (THEORY_KIND,), default="auto")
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

    _add_theory_parser(sub)
    return parser


def _emit(as_json: bool, code: int, payload: Dict[str, object], lines: Sequence[str]) -> int:
    if as_json:
        body = dict(payload, ok=code == EXIT_OK)
        text = json.dumps(body, indent=2, ensure_ascii=False)
        # 理由: 日本語は読める形で出し、コンソールの文字コードで表せない文字を含むときだけ \u エスケープにして、出力を常に正しい JSON に保つ
        try:
            text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
        except (UnicodeEncodeError, LookupError):
            text = json.dumps(body, indent=2, ensure_ascii=True)
        print(text)
    else:
        stream = sys.stdout if code == EXIT_OK else sys.stderr
        for line in lines:
            print(line, file=stream)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    # 理由: 引数のファイル名（UTF-8 でないバイト列）やコンソールの文字コードで表せない文字を出力するときも、traceback ではなく終了コード契約（0/1/2/11）どおりに終わるため
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "snapshot-fab" and not (args.machine or args.material or args.supplier):
        parser.error("snapshot-fab needs at least one of --machine, --material, --supplier")
    handler: Callable[[argparse.Namespace, env_setup.EnvPaths], Outcome] = args.handler
    try:
        code, payload, lines = handler(args, env_setup.resolve_env_paths())
    except env_setup.LockTimeoutError as exc:
        return _emit(args.json, EXIT_LOCK_TIMEOUT, {"error": str(exc)}, [f"error: {exc}"])
    except (library_store.LibraryValidationError, theory.TheoryValidationError) as exc:
        errors = list(exc.errors)
        return _emit(args.json, EXIT_ERROR, {"error": "validation failed", "errors": errors},
                     ["error: validation failed"] + [f"  - {e}" for e in errors])
    except (env_setup.EnvBoundaryError, library_store.LibraryError, theory.TheoryError, OSError) as exc:
        return _emit(args.json, EXIT_ERROR, {"error": str(exc)}, [f"error: {exc}"])
    return _emit(args.json, code, payload, lines)


if __name__ == "__main__":
    sys.exit(main())
