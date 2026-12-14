from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import struct
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from . import env_setup
from .library_store import is_within
from .params_dag import (
    VALID_PROCESSES,
    VALID_UNITS,
    _no_duplicate_keys,
    _reject_constant,
    is_windows_reserved_stem,
)
from .safe_expr import (
    IDENTIFIER_RE,
    CompiledCondition,
    CompiledExpr,
    ExprError,
    ExprEvalError,
    _compile_tables,
    _Evaluator,
    _finite,
    compile_condition,
    compile_expr,
    is_finite_real,
    is_reserved_identifier,
    validate_tables,
)

SCHEMA_VERSION = 1
CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}\Z")
THEORY_DOMAINS: FrozenSet[str] = frozenset(
    {
        "design_theory", "strength_materials", "fastening_sealing", "bearings_linear",
        "transmission_actuators", "tolerances_dfa", "manufacturing_dfm", "enclosure_safety_packaging",
    }
)
PROVENANCES: FrozenSet[str] = frozenset({"physics", "standard", "guideline", "supplier", "measured"})
UNITS_SYSTEM = "SI-mm"
PROCESS_ALL = "all"
CARD_PROCESSES: FrozenSet[str] = VALID_PROCESSES | {PROCESS_ALL}

FRONTMATTER_REQUIRED: Tuple[str, ...] = (
    "id", "domain", "title", "topics", "processes", "source", "provenance", "units",
)
FRONTMATTER_KEYS: FrozenSet[str] = frozenset(FRONTMATTER_REQUIRED) | {"schema_version"}
SPEC_KEYS: FrozenSet[str] = frozenset({"variables", "tables", "constraints", "formulas", "outputs", "test_cases"})
SPEC_REQUIRED: Tuple[str, ...] = ("variables", "formulas", "outputs", "test_cases")
VARIABLE_KEYS: FrozenSet[str] = frozenset({"desc", "unit", "min", "max", "default", "integer", "binary"})
VARIABLE_REQUIRED: Tuple[str, ...] = ("desc", "unit", "min", "max")
TEST_CASE_KEYS: FrozenSet[str] = frozenset({"name", "source_ref", "inputs", "expected", "abs_tol", "rel_tol"})
TEST_CASE_REQUIRED: Tuple[str, ...] = ("name", "source_ref", "inputs", "expected")
SPEC_INFO_WORDS: Tuple[str, ...] = ("json", "mnx-theory")

# 理由: 原典計算例の有効数字 3 桁の途中丸めは吸収し、係数 2 倍・π 抜け・単位の誤りは止める上限（仕様書 §2-4）
MAX_REL_TOL = 0.02
MAX_ABS_TOL_REL = 0.02
# 理由: 期待値 0 の対称点の検算でだけ使う絶対の下限（仕様書 §2-4）
MAX_ABS_TOL_FLOOR = 1e-6
# 理由: カードは数 KB の手書きの文書で、JIS の数表を載せても 1 MiB に届かない。巨大なファイルで検算を重くさせない上限
MAX_CARD_BYTES = 1_048_576

LAYER_USER = "user"
LAYER_BUNDLED = "bundled"
LAYER_DEV = "dev"
LAYER_ORDER: Tuple[str, ...] = (LAYER_USER, LAYER_BUNDLED, LAYER_DEV)
DEV_THEORY_ENV = "MNX_DEV_THEORY_DIR"
INDEX_FILENAME = "index.json"
LOCK_FILENAME = ".theory.lock"
LOCK_INFO_FILENAME = ".theory.lock.info.json"
DEFAULT_LOCK_TIMEOUT_SEC = 30.0

DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50

DEFAULT_INSPECT_PAGES = 5
MAX_INSPECT_PAGES = 10
# 理由: 空白を除いた文字が 1 ページ平均 20 文字未満なら、ページ番号やヘッダーだけが文字で本文は画像のスキャン PDF とみなす（仕様書 §2-4）
SCAN_MIN_CHARS_PER_PAGE = 20
# 理由: 独自の ToUnicode CMap の PDF では、符号や和文が IPA 拡張・修飾文字・キリル文字・私用領域に化ける（JIS B 0401 の抜粋で + - ± が ʴ ʵ ʶ）。正しい抜粋にもまれに混じる 1〜2 文字（˚ など）では警告せず、表のように符号が密なページ（空白を除いて 2% 以上）か、長いページで 10 文字以上化けたときに警告する
TEXT_QUALITY_MIN_SUSPECT_CHARS = 3
TEXT_QUALITY_SUSPECT_RATIO = 0.02
TEXT_QUALITY_ABS_SUSPECT_CHARS = 10
TEXT_QUALITY_SUSPECT_RANGES: Tuple[Tuple[int, int], ...] = ((0x0250, 0x02FF), (0x0400, 0x04FF))
TEXT_QUALITY_MAX_SAMPLES = 8
# 理由: 一時ファイルは 0600 で作られる。同梱や共有のフォルダのカードと index.json を、ほかの利用者やコンテナからも読めるようにする
REGISTERED_FILE_MODE = 0o644
# 理由: 抜粋 1 ページの文字数の上限。教科書の 1 ページは 3〜5 千字で、表の多いページでも 8 千字に収まる。会話の文脈を食いつぶさない
MAX_PAGE_TEXT_CHARS = 8000
MAX_OUTLINE_ENTRIES = 100
IMAGE_SUFFIXES: Mapping[str, str] = MappingProxyType(
    {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}
)
# 理由: JPEG の SOF は EXIF などの前置きの後ろにある。前置きを読み飛ばす上限で、ふつうの写真の数十倍
MAX_IMAGE_HEADER_SCAN_BYTES = 33_554_432

SOURCE_LOCATOR_RE = re.compile(
    r"\bpp?\.\s*[0-9]"
    r"|(?i:\bpages?)\s+[0-9]"
    r"|(?i:\b(?:table|tab\.|figure|fig\.|eqs?\.|equations?|sec\.|sections?|clauses?|chapter|ch\.|appendix|annex))"
    r"\s*\(?\s*(?:[0-9]|[A-Z](?:[0-9]|[.\-][0-9]))"
    r"|[頁表式図節章]\s*[\(（]?\s*[0-9０-９]"
    r"|[0-9０-９]\s*頁"
    r"|§\s*[0-9]"
    r"|第\s*[0-9０-９]+\s*[章節条項頁]"
)

_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)\Z")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*\Z")
_QUERY_TOKEN_RE = re.compile(r"\w+")
_ASCII_RE = re.compile(r"^[\x00-\x7f]*\Z")
_UNIT_SIGNAL_RE = re.compile(
    r"[0-9]\s*(?:mm|cm|MPa|GPa|kPa|Pa|kN|N\s*[·.]?\s*m|N|kg|g|Hz|rpm|°C|℃|psi|lbf|lb|in|%)(?![A-Za-z])"
)
_TABLE_SIGNAL_RE = re.compile(r"(?i:\btable\b)|表\s*[0-9０-９]")
_EQUATION_SIGNAL_RE = re.compile(r"(?i:\beq(?:uation)?s?\b)|式\s*[\(（]?\s*[0-9０-９]")
_EXAMPLE_SIGNAL_RE = re.compile(r"(?i:\bexamples?\b)|例題|計算例")
# 理由: 単位だらけの数表ページが問い合わせ語のあるページより上に来ないよう、信号ごとの数を頭打ちにして問い合わせ語に重みを置く
_QUERY_WEIGHT, _QUERY_CAP = 5, 10
_SIGNALS: Tuple[Tuple["re.Pattern[str]", int, int], ...] = (
    (_UNIT_SIGNAL_RE, 1, 20),
    (_TABLE_SIGNAL_RE, 3, 5),
    (_EQUATION_SIGNAL_RE, 3, 5),
    (_EXAMPLE_SIGNAL_RE, 4, 5),
)


class TheoryError(Exception):
    pass


class TheoryValidationError(TheoryError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: Tuple[str, ...] = tuple(errors)
        super().__init__("; ".join(self.errors))


class TheoryInputError(TheoryValidationError):
    pass


class TheoryBoundsError(TheoryInputError):
    pass


class TheoryConstraintError(TheoryInputError):
    pass


class TheoryEvalError(TheoryError):
    pass


class TheoryNotFoundError(TheoryError):
    pass


class TheoryConflictError(TheoryError):
    pass


class TheoryInspectError(TheoryError):
    pass


def _is_nonempty_str(value: object) -> bool:
    return type(value) is str and value.strip() != ""


def printable(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def unencodable_text(value: object, label: str) -> List[str]:
    errors: List[str] = []
    # 理由: Python 3.12 以降の json.loads は再帰の上限より深い入れ子も読めるので、再帰を使わずにたどる
    todo: List[Tuple[object, str]] = [(value, label)]
    while todo:
        item, where = todo.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                errors.append(f"{where}: is not valid UTF-8 text (a lone surrogate escape such as \\ud800)")
        elif isinstance(item, dict):
            for key, sub in reversed(list(item.items())):
                name = printable(key) if isinstance(key, str) else repr(key)
                todo.append((sub, f"{where}.{name}"))
                todo.append((key, f"{where}: key {name!r}"))
        elif isinstance(item, list):
            todo.extend((item[i], f"{where}[{i}]") for i in reversed(range(len(item))))
    return errors


def is_valid_card_id(value: object) -> bool:
    return type(value) is str and bool(CARD_ID_RE.match(value)) and not is_windows_reserved_stem(value)


def has_source_locator(source: str) -> bool:
    return bool(SOURCE_LOCATOR_RE.search(source))


def normalize_card_text(raw: str) -> str:
    text = raw[1:] if raw.startswith("\ufeff") else raw
    return text.replace("\r\n", "\n").replace("\r", "\n")


def card_sha256(text: str) -> str:
    return hashlib.sha256(normalize_card_text(text).encode("utf-8")).hexdigest()


def read_card_text(path: Path) -> str:
    path = Path(path)
    try:
        size = path.stat().st_size
        if size > MAX_CARD_BYTES:
            raise TheoryValidationError([f"{path}: card is larger than {MAX_CARD_BYTES} bytes"])
        raw = path.read_bytes()
    except OSError as exc:
        raise TheoryError(f"{path}: cannot read: {exc}") from None
    try:
        return normalize_card_text(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise TheoryValidationError([f"{path}: card is not UTF-8: {exc}"]) from None


@dataclass(frozen=True)
class TheoryCard:
    id: str
    domain: str
    title: str
    topics: Tuple[str, ...]
    processes: Tuple[str, ...]
    source: str
    provenance: str
    units: str
    variables: Mapping[str, Mapping[str, object]]
    tables: Mapping[str, object]
    formulas: Mapping[str, str]
    outputs: Mapping[str, str]
    test_cases: Tuple[Mapping[str, object], ...]
    sha256: str
    _compiled: Mapping[str, CompiledExpr] = field(repr=False, compare=False)
    _compiled_tables: Mapping[str, object] = field(repr=False, compare=False)
    constraints: Tuple[str, ...] = ()
    _compiled_constraints: Tuple[CompiledCondition, ...] = field(default=(), repr=False, compare=False)

    def signature(self) -> Tuple[str, FrozenSet[str], FrozenSet[str], FrozenSet[str]]:
        return (self.domain, frozenset(self.topics), frozenset(self.variables), frozenset(self.outputs))

    def index_entry(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "domain": self.domain,
            "title": self.title,
            "topics": list(self.topics),
            "processes": list(self.processes),
            "source": self.source,
            "provenance": self.provenance,
            "units": self.units,
            "inputs": sorted(self.variables),
            "outputs": sorted(self.outputs),
            "sha256": self.sha256,
        }

    def to_dict(self) -> Dict[str, object]:
        out = self.index_entry()
        out.update(
            variables={k: dict(v) for k, v in self.variables.items()},
            constraints=list(self.constraints),
            outputs={k: v for k, v in self.outputs.items()},
            formulas=dict(self.formulas),
            tables=sorted(self.tables),
            test_cases=[str(c["name"]) for c in self.test_cases],
        )
        return out


@dataclass(frozen=True)
class CardCheck:
    path: Optional[Path]
    card: Optional[TheoryCard]
    errors: Tuple[str, ...]
    cases: Tuple[Mapping[str, object], ...] = ()

    @property
    def valid(self) -> bool:
        return self.card is not None and not self.errors

    def to_dict(self) -> Dict[str, object]:
        return {
            "path": str(self.path) if self.path is not None else None,
            "id": self.card.id if self.card is not None else None,
            "valid": self.valid,
            "errors": list(self.errors),
            "test_cases": [dict(c) for c in self.cases],
        }


def _parse_frontmatter(text: str, errors: List[str]) -> Tuple[Optional[Dict[str, object]], str]:
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        errors.append("frontmatter: the card must start with a '---' line")
        return None, ""
    end = None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            end = i
            break
    if end is None:
        errors.append("frontmatter: the closing '---' line is missing")
        return None, ""
    meta: Dict[str, object] = {}
    for lineno in range(1, end):
        line = lines[lineno]
        if not line.strip():
            continue
        key, sep, raw_value = line.partition(":")
        key = key.strip()
        if not sep:
            errors.append(f"frontmatter line {lineno + 1}: expected 'key: value'")
            continue
        if key not in FRONTMATTER_KEYS:
            errors.append(f"frontmatter line {lineno + 1}: unknown key {key!r}")
            continue
        if key in meta:
            errors.append(f"frontmatter line {lineno + 1}: duplicate key {key!r}")
            continue
        value = raw_value.strip()
        if value.startswith("[") or (len(value) >= 2 and value.startswith('"') and value.endswith('"')):
            try:
                meta[key] = json.loads(value, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
            except (ValueError, RecursionError) as exc:
                errors.append(f"frontmatter.{key}: invalid JSON value: {exc}")
                continue
        else:
            meta[key] = value
    return meta, "\n".join(lines[end + 1:])


def _check_str_list(key: str, value: object, allowed: Optional[FrozenSet[str]], errors: List[str]) -> Tuple[str, ...]:
    if not isinstance(value, list) or not value:
        errors.append(f"frontmatter.{key}: must be a non-empty JSON array of strings")
        return ()
    items: List[str] = []
    for i, item in enumerate(value):
        if type(item) is not str:
            errors.append(f"frontmatter.{key}[{i}]: must be a string")
        elif allowed is not None and item not in allowed:
            errors.append(f"frontmatter.{key}[{i}]: {item!r} is not one of {sorted(allowed)}")
        elif allowed is None and not IDENTIFIER_RE.match(item):
            errors.append(f"frontmatter.{key}[{i}]: {item!r} must match {IDENTIFIER_RE.pattern}")
        else:
            items.append(item)
    if len(set(items)) != len(items):
        errors.append(f"frontmatter.{key}: duplicate entries")
    return tuple(items)


def _check_frontmatter(
    meta: Mapping[str, object], expected_id: Optional[str], errors: List[str]
) -> Optional[Dict[str, object]]:
    before = len(errors)
    for key in FRONTMATTER_REQUIRED:
        if key not in meta:
            errors.append(f"frontmatter.{key}: is required")
    card_id = meta.get("id")
    if "id" in meta:
        if not is_valid_card_id(card_id):
            errors.append(f"frontmatter.id: {card_id!r} must match {CARD_ID_RE.pattern} and not be a Windows reserved name")
        elif expected_id is not None and card_id != expected_id:
            errors.append(f"frontmatter.id: {card_id!r} does not match the file name {expected_id + '.md'!r}")
    if "domain" in meta and not (type(meta["domain"]) is str and meta["domain"] in THEORY_DOMAINS):
        errors.append(f"frontmatter.domain: must be one of {sorted(THEORY_DOMAINS)}")
    if "title" in meta and not _is_nonempty_str(meta["title"]):
        errors.append("frontmatter.title: must be a non-empty string")
    topics: Tuple[str, ...] = ()
    if "topics" in meta:
        topics = _check_str_list("topics", meta["topics"], None, errors)
    processes: Tuple[str, ...] = ()
    if "processes" in meta:
        processes = _check_str_list("processes", meta["processes"], CARD_PROCESSES, errors)
        if PROCESS_ALL in processes and len(processes) != 1:
            errors.append('frontmatter.processes: "all" must be the only entry')
    source = meta.get("source")
    if "source" in meta:
        if not _is_nonempty_str(source):
            errors.append("frontmatter.source: must be a non-empty string")
        elif not has_source_locator(str(source)):
            errors.append(
                "frontmatter.source: must name where in the source the formula or value is "
                "(page, table, equation or section, e.g. 'p. 12', 'Table 3', 'Eq. (4)', 'Sec. 2.1', '表2', '式(3)')"
            )
    if "provenance" in meta and not (type(meta["provenance"]) is str and meta["provenance"] in PROVENANCES):
        errors.append(f"frontmatter.provenance: must be one of {sorted(PROVENANCES)}")
    if "units" in meta and meta["units"] != UNITS_SYSTEM:
        errors.append(f"frontmatter.units: must be {UNITS_SYSTEM!r}")
    if "schema_version" in meta and meta["schema_version"] != str(SCHEMA_VERSION):
        errors.append(f"frontmatter.schema_version: must be {SCHEMA_VERSION}")
    if len(errors) != before:
        return None
    return {
        "id": card_id, "domain": meta["domain"], "title": str(meta["title"]).strip(), "topics": topics,
        "processes": processes, "source": str(source).strip(), "provenance": meta["provenance"],
        "units": meta["units"],
    }


def _find_spec_blocks(body: str) -> Tuple[List[str], List[str]]:
    blocks: List[str] = []
    errors: List[str] = []
    fence: Optional[Tuple[str, int, bool]] = None
    content: List[str] = []
    for line in body.split("\n"):
        if fence is None:
            m = _FENCE_OPEN_RE.match(line)
            if not m:
                continue
            marker, info = m.group(2), m.group(3)
            if marker[0] == "`" and "`" in info:
                continue
            fence = (marker[0], len(marker), tuple(info.split()) == SPEC_INFO_WORDS)
            content = []
            continue
        close = _FENCE_CLOSE_RE.match(line)
        if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= fence[1]:
            if fence[2]:
                blocks.append("\n".join(content))
            fence = None
            continue
        content.append(line)
    if fence is not None and fence[2]:
        errors.append("body: the ```json mnx-theory block is not closed")
    return blocks, errors


def _check_name(section: str, name: object, errors: List[str]) -> bool:
    if type(name) is not str or not IDENTIFIER_RE.match(name):
        errors.append(f"{section}.{name}: name must match {IDENTIFIER_RE.pattern}")
        return False
    if is_reserved_identifier(name):
        errors.append(f"{section}.{name}: name is reserved (Python keyword, 'pi', or a function name)")
        return False
    return True


def _check_keys(label: str, obj: Mapping[str, object], allowed: FrozenSet[str], required: Sequence[str],
                errors: List[str]) -> None:
    unknown = sorted((k for k in obj if k not in allowed), key=str)
    if unknown:
        errors.append(f"{label}: unknown keys {unknown}")
    missing = [k for k in required if k not in obj]
    if missing:
        errors.append(f"{label}: missing keys {missing}")


def _check_variables(raw: object, errors: List[str]) -> Dict[str, Dict[str, object]]:
    if not isinstance(raw, dict) or not raw:
        errors.append("variables: must be an object with at least 1 variable")
        return {}
    out: Dict[str, Dict[str, object]] = {}
    for name in sorted(raw, key=str):
        spec = raw[name]
        if not _check_name("variables", name, errors):
            continue
        label = f"variables.{name}"
        if not isinstance(spec, dict):
            errors.append(f"{label}: must be an object")
            continue
        before = len(errors)
        _check_keys(label, spec, VARIABLE_KEYS, VARIABLE_REQUIRED, errors)
        if "desc" in spec and not _is_nonempty_str(spec["desc"]):
            errors.append(f"{label}.desc: must be a non-empty string")
        if "unit" in spec and not (type(spec["unit"]) is str and spec["unit"] in VALID_UNITS):
            errors.append(f"{label}.unit: must be one of the {len(VALID_UNITS)} canonical units")
        bounds_ok = True
        for key in ("min", "max", "default"):
            if key in spec and not is_finite_real(spec[key]):
                errors.append(f"{label}.{key}: must be a finite number")
                bounds_ok = False
        if bounds_ok and "min" in spec and "max" in spec:
            lo, hi = float(spec["min"]), float(spec["max"])
            if lo > hi:
                errors.append(f"{label}: min {lo!r} is greater than max {hi!r}")
            elif "default" in spec and not (lo <= float(spec["default"]) <= hi):
                errors.append(f"{label}.default: {spec['default']!r} is outside [{lo!r}, {hi!r}]")
        flags_ok = True
        for key in ("integer", "binary"):
            if key in spec and type(spec[key]) is not bool:
                errors.append(f"{label}.{key}: must be true or false")
                flags_ok = False
        if flags_ok and spec.get("binary") is True and spec.get("integer") is False:
            errors.append(f"{label}: a binary variable is a whole number; drop 'integer': false")
        elif flags_ok and bounds_ok:
            errors.extend(_whole_number_spec_errors(label, spec))
        if len(errors) == before:
            out[name] = spec
    return out


def _whole_number_kind(spec: Mapping[str, object]) -> Optional[str]:
    if spec.get("binary") is True:
        return "binary"
    if spec.get("integer") is True:
        return "integer"
    return None


def _whole_number_spec_errors(label: str, spec: Mapping[str, object]) -> List[str]:
    kind = _whole_number_kind(spec)
    if kind is None:
        return []
    if kind == "binary" and not ("min" in spec and "max" in spec and float(spec["min"]) == 0.0
                                 and float(spec["max"]) == 1.0):
        return [f"{label}: a binary variable takes 0 or 1; set min 0 and max 1"]
    return [
        f"{label}.{key}: {spec[key]!r} is not a whole number ('{kind}': true)"
        for key in ("min", "max", "default")
        if key in spec and not float(spec[key]).is_integer()
    ]


def _cycle_path(start: str, graph: Mapping[str, Set[str]]) -> Optional[Tuple[str, ...]]:
    stack: List[Tuple[str, Iterator[str]]] = [(start, iter(sorted(graph.get(start, ()))))]
    on_path = [start]
    seen: Set[str] = {start}
    while stack:
        node, children = stack[-1]
        nxt = next(children, None)
        if nxt is None:
            stack.pop()
            on_path.pop()
            continue
        if nxt == start:
            return tuple(on_path) + (start,)
        if nxt in seen:
            continue
        seen.add(nxt)
        on_path.append(nxt)
        stack.append((nxt, iter(sorted(graph.get(nxt, ())))))
    return None


def _check_formulas(
    raw: object, variables: Mapping[str, object], raw_variables: object, tables: Optional[Mapping[str, object]],
    errors: List[str],
) -> Dict[str, CompiledExpr]:
    if not isinstance(raw, dict) or not raw:
        errors.append("formulas: must be an object with at least 1 formula")
        return {}
    var_names = set(raw_variables) if isinstance(raw_variables, dict) else set(variables)
    compiled: Dict[str, CompiledExpr] = {}
    for name in sorted(raw, key=str):
        expr = raw[name]
        if not _check_name("formulas", name, errors):
            continue
        if name in var_names:
            errors.append(f"formulas.{name}: name is already used by a variable")
            continue
        if not _is_nonempty_str(expr):
            errors.append(f"formulas.{name}: must be a non-empty expression string")
            continue
        try:
            compiled[name] = compile_expr(str(expr), allow_tables=True)
        except ExprError as exc:
            errors.append(f"formulas.{name}: {exc}")
    known = var_names | set(raw)
    for name, comp in sorted(compiled.items()):
        unknown = sorted(comp.refs - known)
        if unknown:
            errors.append(f"formulas.{name}: unknown names {unknown}")
        if tables is not None:
            missing_tables = sorted(comp.table_refs - set(tables))
            if missing_tables:
                errors.append(f"formulas.{name}: unknown tables {missing_tables}")
    graph = {name: {r for r in comp.refs if r in raw} for name, comp in compiled.items()}
    reported: Set[Tuple[str, ...]] = set()
    for name in sorted(graph):
        path = _cycle_path(name, graph)
        if path is None:
            continue
        ring = path[:-1]
        k = ring.index(min(ring))
        canon = ring[k:] + ring[:k] + (ring[k],)
        if canon not in reported:
            reported.add(canon)
            errors.append(f"formulas: dependency cycle {' -> '.join(canon)}")
    return compiled


def _check_outputs(raw: object, formulas: Mapping[str, object], errors: List[str]) -> Dict[str, str]:
    if not isinstance(raw, dict) or not raw:
        errors.append("outputs: must be an object with at least 1 output")
        return {}
    out: Dict[str, str] = {}
    for name in sorted(raw, key=str):
        unit = raw[name]
        if type(name) is not str or name not in formulas:
            errors.append(f"outputs.{name}: is not a formula")
            continue
        if not (type(unit) is str and unit in VALID_UNITS):
            errors.append(f"outputs.{name}: unit must be one of the {len(VALID_UNITS)} canonical units")
            continue
        out[name] = unit
    return out


def _check_constraints(
    raw: object, known: Set[str], tables: Optional[Mapping[str, object]], errors: List[str]
) -> List[CompiledCondition]:
    if not isinstance(raw, list) or not raw:
        errors.append("constraints: must be a non-empty array of condition strings (leave the key out when there are none)")
        return []
    compiled: List[CompiledCondition] = []
    seen: Set[str] = set()
    for i, expr in enumerate(raw):
        label = f"constraints[{i}]"
        if not _is_nonempty_str(expr):
            errors.append(f"{label}: must be a non-empty condition string")
            continue
        if expr in seen:
            errors.append(f"{label}: duplicate condition {expr!r}")
            continue
        seen.add(expr)
        try:
            comp = compile_condition(expr, allow_tables=True)
        except ExprError as exc:
            errors.append(f"{label}: {exc}")
            continue
        # 理由: 条件式の分岐は検算の計算例で両側の到達を確かめられない。条件は and / or / not で書ける
        if any(isinstance(node, ast.IfExp) for node in ast.walk(comp._body)):
            errors.append(f"{label}: 'a if c else b' is not allowed in a constraint; combine conditions with and / or")
            continue
        if not comp.refs:
            errors.append(f"{label}: must use at least one variable or formula")
            continue
        unknown = sorted(comp.refs - known)
        if unknown:
            errors.append(f"{label}: unknown names {unknown}")
            continue
        missing_tables = sorted(comp.table_refs - set(tables)) if tables is not None else []
        if missing_tables:
            errors.append(f"{label}: unknown tables {missing_tables}")
            continue
        compiled.append(comp)
    return compiled


def _reached_formulas(compiled: Mapping[str, CompiledExpr], roots: Iterable[str]) -> Set[str]:
    reached: Set[str] = set()
    todo = [k for k in roots if k in compiled]
    while todo:
        name = todo.pop()
        if name in reached:
            continue
        reached.add(name)
        todo.extend(r for r in compiled[name].refs if r in compiled and r not in reached)
    return reached


def _tolerance_errors(label: str, case: Mapping[str, object], expected: Mapping[str, float]) -> List[str]:
    errors: List[str] = []
    if "abs_tol" not in case and "rel_tol" not in case:
        return [f"{label}: give abs_tol, rel_tol or both"]
    for key in ("abs_tol", "rel_tol"):
        if key in case and not (is_finite_real(case[key]) and float(case[key]) >= 0.0):
            errors.append(f"{label}.{key}: must be a finite number >= 0")
    if errors:
        return errors
    rel_tol = float(case.get("rel_tol", 0.0))
    abs_tol = float(case.get("abs_tol", 0.0))
    if rel_tol > MAX_REL_TOL:
        errors.append(f"{label}.rel_tol: {rel_tol!r} is above the limit {MAX_REL_TOL}")
    for key, exp in sorted(expected.items()):
        limit = max(MAX_ABS_TOL_FLOOR, MAX_ABS_TOL_REL * abs(exp))
        if abs_tol > limit:
            errors.append(
                f"{label}.abs_tol: {abs_tol!r} is above the limit {limit!r} for expected.{key} = {exp!r} "
                f"(max(1e-6, 0.02 * |expected|))"
            )
    return errors


def _check_test_cases(
    raw: object, variables: Mapping[str, Mapping[str, object]], outputs: Mapping[str, str], errors: List[str]
) -> List[Mapping[str, object]]:
    if not isinstance(raw, list) or not raw:
        errors.append("test_cases: at least 1 worked example from the source is required")
        return []
    cases: List[Mapping[str, object]] = []
    names: Set[str] = set()
    for i, case in enumerate(raw):
        label = f"test_cases[{i}]"
        if not isinstance(case, dict):
            errors.append(f"{label}: must be an object")
            continue
        before = len(errors)
        _check_keys(label, case, TEST_CASE_KEYS, TEST_CASE_REQUIRED, errors)
        name = case.get("name")
        if "name" in case:
            if not _is_nonempty_str(name):
                errors.append(f"{label}.name: must be a non-empty string")
            elif name in names:
                errors.append(f"{label}.name: duplicate name {name!r}")
            else:
                names.add(str(name))
        if "source_ref" in case and not _is_nonempty_str(case["source_ref"]):
            errors.append(f"{label}.source_ref: must be a non-empty string")
        inputs = case.get("inputs")
        if "inputs" in case:
            if not isinstance(inputs, dict):
                errors.append(f"{label}.inputs: must be an object")
            else:
                errors.extend(f"{label}.{e}" for e in _input_errors(inputs, variables, require_bounds=True))
        expected = case.get("expected")
        exp_values: Dict[str, float] = {}
        if "expected" in case:
            if not isinstance(expected, dict) or not expected:
                errors.append(f"{label}.expected: must be an object with at least 1 output")
            else:
                for key in sorted(expected, key=str):
                    if key not in outputs:
                        errors.append(f"{label}.expected.{key}: is not an output")
                    elif not is_finite_real(expected[key]):
                        errors.append(f"{label}.expected.{key}: must be a finite number")
                    else:
                        exp_values[key] = float(expected[key])
        errors.extend(_tolerance_errors(label, case, exp_values))
        if len(errors) == before:
            cases.append(case)
    return cases


def _input_errors(
    inputs: Mapping[str, object], variables: Mapping[str, Mapping[str, object]], *, require_bounds: bool
) -> List[str]:
    errors: List[str] = []
    for key in sorted(inputs, key=str):
        if key not in variables:
            name = printable(key) if isinstance(key, str) else repr(key)
            errors.append(f"inputs.{name}: unknown input (variables are {sorted(variables)})")
            continue
        value = inputs[key]
        if type(value) is bool or not is_finite_real(value):
            errors.append(f"inputs.{key}: must be a finite number")
            continue
        spec = variables[key]
        kind = _whole_number_kind(spec)
        if kind == "binary" and float(value) not in (0.0, 1.0):
            errors.append(f"inputs.{key}: {value!r} must be 0 or 1 (a binary variable)")
            continue
        if kind == "integer" and not float(value).is_integer():
            errors.append(f"inputs.{key}: {value!r} must be a whole number (an integer variable)")
            continue
        lo, hi = float(spec["min"]), float(spec["max"])
        if require_bounds and not (lo <= float(value) <= hi):
            errors.append(f"inputs.{key}: {value!r} is outside [{lo!r}, {hi!r}]")
    for key, spec in sorted(variables.items()):
        if "default" not in spec and key not in inputs:
            errors.append(f"inputs.{key}: is required (no default)")
    return errors


Branch = Tuple[str, int, bool]


class _BranchEvaluator(_Evaluator):
    def __init__(
        self,
        env: Mapping[str, float],
        tables: Mapping[str, object],
        table_hits: Optional[Set[str]],
        formula: str,
        branch_hits: Optional[Set[Branch]],
    ) -> None:
        super().__init__(env, tables, table_hits)
        self._formula = formula
        self._branch_hits = branch_hits

    def num(self, node: ast.AST) -> float:
        if isinstance(node, ast.IfExp):
            taken = self.cond(node.test)
            if self._branch_hits is not None:
                self._branch_hits.add((self._formula, id(node), taken))
            return self.num(node.body if taken else node.orelse)
        return super().num(node)


class _Run(Mapping[str, float]):
    def __init__(
        self,
        card: TheoryCard,
        values: Mapping[str, float],
        table_hits: Optional[Set[str]] = None,
        formula_hits: Optional[Set[str]] = None,
        branch_hits: Optional[Set[Branch]] = None,
    ) -> None:
        self._card = card
        self._values = dict(values)
        self._done: Dict[str, float] = {}
        self._table_hits = table_hits
        self._formula_hits = formula_hits
        self._branch_hits = branch_hits

    def __getitem__(self, name: str) -> float:
        if name in self._values:
            return self._values[name]
        if name in self._done:
            return self._done[name]
        compiled = self._card._compiled[name]
        if self._formula_hits is not None:
            self._formula_hits.add(name)
        # 理由: 参照される式だけをその場で評価し、IfExp で選ばれなかった分岐の式と数表を評価しない（数表の動的カバレッジ、仕様書 §2-4）
        evaluator = _BranchEvaluator(self, self._card._compiled_tables, self._table_hits, name, self._branch_hits)
        try:
            value = _finite(evaluator.num(compiled._body), f"formula '{name}'")
        except ExprError as exc:
            raise ExprEvalError(f"formula '{name}': {exc}") from None
        except (ArithmeticError, ValueError, TypeError) as exc:
            raise ExprEvalError(f"formula '{name}': {exc}") from None
        self._done[name] = value
        return value

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


def _input_values(card: TheoryCard, inputs: Mapping[str, object]) -> Dict[str, float]:
    values = {k: float(v["default"]) for k, v in card.variables.items() if "default" in v}
    values.update({k: float(v) for k, v in inputs.items()})
    return values


def _broken_constraints(card: TheoryCard, run: _Run, table_hits: Optional[Set[str]]) -> List[str]:
    broken: List[str] = []
    failures: List[str] = []
    for compiled in card._compiled_constraints:
        evaluator = _Evaluator(run, card._compiled_tables, table_hits)
        try:
            holds = evaluator.cond(compiled._body)
        except ExprError as exc:
            failures.append(f"constraint '{compiled.source}': {exc}")
            continue
        except (ArithmeticError, ValueError, TypeError) as exc:
            failures.append(f"constraint '{compiled.source}': {exc}")
            continue
        if not holds:
            broken.append(f"inputs break constraint '{compiled.source}'")
    # 理由: 制約を破る入力では、別の制約の式がゼロ除算などで評価できないことがある。並べ方によらず、破った制約を先に伝える
    if failures and not broken:
        raise ExprEvalError(failures[0])
    return broken


def _run_outputs(
    card: TheoryCard,
    values: Mapping[str, float],
    names: Sequence[str],
    table_hits: Optional[Set[str]] = None,
    formula_hits: Optional[Set[str]] = None,
    branch_hits: Optional[Set[Branch]] = None,
) -> Dict[str, float]:
    run = _Run(card, values, table_hits, formula_hits, branch_hits)
    try:
        broken = _broken_constraints(card, run, table_hits)
        if broken:
            raise TheoryConstraintError(broken)
        return {name: run[name] for name in names}
    except RecursionError:
        raise ExprEvalError("formula chain is too deep to evaluate") from None


def _run_test_cases(card: TheoryCard, errors: List[str]) -> List[Dict[str, object]]:
    results: List[Dict[str, object]] = []
    checked_outputs: Set[str] = set()
    table_hits: Set[str] = set()
    formula_hits: Set[str] = set()
    branch_hits: Set[Branch] = set()
    nonzero_outputs: Set[str] = set()
    for i, case in enumerate(card.test_cases):
        name = str(case["name"])
        label = f"test_cases[{i}] ({name})"
        expected = {str(k): float(v) for k, v in case["expected"].items()}
        values = _input_values(card, case["inputs"])
        abs_tol = float(case.get("abs_tol", 0.0))
        rel_tol = float(case.get("rel_tol", 0.0))
        try:
            actual = _run_outputs(card, values, sorted(expected), table_hits, formula_hits, branch_hits)
        except ExprError as exc:
            errors.append(f"{label}: cannot evaluate: {exc}")
            results.append({"name": name, "passed": False, "error": str(exc)})
            continue
        except TheoryConstraintError as exc:
            errors.extend(f"{label}: {e}" for e in exc.errors)
            results.append({"name": name, "passed": False, "error": str(exc)})
            continue
        checks = []
        passed = True
        for key in sorted(expected):
            exp = expected[key]
            got = actual[key]
            allowed = max(abs_tol, rel_tol * abs(exp))
            diff = abs(got - exp)
            ok = diff <= allowed
            passed = passed and ok
            checks.append({"output": key, "expected": exp, "actual": got, "diff": diff, "allowed": allowed, "ok": ok})
            if not ok:
                errors.append(
                    f"{label}: {key} = {got!r} does not match the source value {exp!r} "
                    f"(|diff| {diff:.6g} > allowed {allowed:.6g})"
                )
            checked_outputs.add(key)
            if abs(exp) > allowed:
                nonzero_outputs.add(key)
        results.append({"name": name, "passed": passed, "checks": checks})
    for key in sorted(set(card.outputs) - checked_outputs):
        errors.append(f"outputs.{key}: no test case checks this output against the source")
    for key in sorted(checked_outputs - nonzero_outputs):
        errors.append(
            f"outputs.{key}: every test case expects 0 (or a value within its tolerance) for this output; add a "
            "worked example whose value is larger than its tolerance so that a wrong factor cannot pass"
        )
    for key in sorted(set(card.tables) - table_hits):
        errors.append(
            f"tables.{key}: no test case evaluates this table on a branch that is taken; "
            "add a worked example that reaches it"
        )
    for key in sorted(set(card._compiled) - formula_hits):
        errors.append(
            f"formulas.{key}: no test case evaluates this formula on a branch that is taken; "
            "add a worked example that reaches it"
        )
    for key in sorted(formula_hits):
        conditionals = [n for n in ast.walk(card._compiled[key]._body) if isinstance(n, ast.IfExp)]
        for number, node in enumerate(conditionals, start=1):
            for taken, word in ((True, "if"), (False, "else")):
                if (key, id(node), taken) not in branch_hits:
                    errors.append(
                        f"formulas.{key}: the '{word}' branch of conditional {number} ({ast.unparse(node)}) "
                        "is never taken by any test case; add a worked example that reaches it"
                    )
    return results


def check_card_text(text: str, *, expected_id: Optional[str] = None, path: Optional[Path] = None) -> CardCheck:
    text = normalize_card_text(text)
    errors: List[str] = []
    meta, body = _parse_frontmatter(text, errors)
    if meta is not None:
        bad_text = unencodable_text(meta, "frontmatter")
        if bad_text:
            return CardCheck(path, None, tuple(errors + bad_text))
    front = _check_frontmatter(meta, expected_id, errors) if meta is not None else None
    blocks, block_errors = _find_spec_blocks(body) if meta is not None else ([], [])
    errors.extend(block_errors)
    if meta is not None and len(blocks) != 1:
        errors.append(f"body: exactly 1 ```json mnx-theory block is required, found {len(blocks)}")
    spec: object = None
    if len(blocks) == 1:
        try:
            spec = json.loads(blocks[0], object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:
            errors.append(f"mnx-theory: invalid JSON: {exc}")
    if spec is not None and not isinstance(spec, dict):
        errors.append("mnx-theory: must be a JSON object")
        spec = None
    if not isinstance(spec, dict):
        return CardCheck(path, None, tuple(errors))
    bad_text = unencodable_text(spec, "mnx-theory")
    if bad_text:
        return CardCheck(path, None, tuple(errors + bad_text))
    _check_keys("mnx-theory", spec, SPEC_KEYS, SPEC_REQUIRED, errors)
    variables = _check_variables(spec.get("variables"), errors)
    raw_tables = spec.get("tables", {})
    table_errors = validate_tables(raw_tables)
    errors.extend(table_errors)
    tables = raw_tables if not table_errors and isinstance(raw_tables, dict) else None
    compiled = _check_formulas(spec.get("formulas"), variables, spec.get("variables"), tables, errors)
    raw_formulas = spec.get("formulas")
    outputs = _check_outputs(spec.get("outputs"), raw_formulas if isinstance(raw_formulas, dict) else {}, errors)
    constraints: List[CompiledCondition] = []
    if "constraints" in spec:
        raw_variables = spec.get("variables")
        known = set(raw_variables) if isinstance(raw_variables, dict) else set()
        known |= set(raw_formulas) if isinstance(raw_formulas, dict) else set()
        constraints = _check_constraints(spec["constraints"], known, tables, errors)
    if compiled and outputs:
        reached = _reached_formulas(compiled, outputs)
        # 理由: 制約だけが使う中間式（受圧面積など）は死んだ式ではない。ただし変数は出力に効くものだけを認め、式から抜けた変数を制約で隠させない
        kept = reached | _reached_formulas(compiled, (ref for c in constraints for ref in c.refs))
        for name in sorted(set(compiled) - kept):
            errors.append(f"formulas.{name}: is not used by any output or constraint (dead formula)")
        used = {ref for name in reached for ref in compiled[name].refs}
        for name in sorted(set(variables) - used):
            errors.append(f"variables.{name}: is not used by any output formula (a fixed number may be hiding it)")
    cases = _check_test_cases(spec.get("test_cases"), variables, outputs, errors)
    if errors or front is None or tables is None:
        return CardCheck(path, None, tuple(errors))
    card = TheoryCard(
        id=str(front["id"]),
        domain=str(front["domain"]),
        title=str(front["title"]),
        topics=tuple(front["topics"]),
        processes=tuple(front["processes"]),
        source=str(front["source"]),
        provenance=str(front["provenance"]),
        units=str(front["units"]),
        variables=MappingProxyType({k: MappingProxyType(dict(v)) for k, v in variables.items()}),
        tables=MappingProxyType(dict(tables)),
        formulas=MappingProxyType({k: str(v) for k, v in spec["formulas"].items()}),
        outputs=MappingProxyType({k: spec["outputs"][k] for k in spec["outputs"]}),
        test_cases=tuple(cases),
        sha256=card_sha256(text),
        _compiled=MappingProxyType(compiled),
        _compiled_tables=MappingProxyType(_compile_tables(tables)),
        constraints=tuple(c.source for c in constraints),
        _compiled_constraints=tuple(constraints),
    )
    results = _run_test_cases(card, errors)
    if errors:
        return CardCheck(path, None, tuple(errors), tuple(results))
    return CardCheck(path, card, (), tuple(results))


def validate_theory_card(path: Path) -> CardCheck:
    path = Path(path)
    try:
        text = read_card_text(path)
    except TheoryValidationError as exc:
        return CardCheck(path, None, exc.errors)
    except TheoryError as exc:
        return CardCheck(path, None, (str(exc),))
    check = check_card_text(text, expected_id=path.stem, path=path)
    if path.suffix != ".md":
        return CardCheck(path, None, (f"{path}: a theory card file name must be '<id>.md'",) + check.errors, check.cases)
    return check


@dataclass(frozen=True)
class CardEvaluation:
    outputs: Mapping[str, float]
    inputs: Mapping[str, float]
    status: str
    warnings: Tuple[str, ...]


def evaluate_card(card: TheoryCard, inputs: object, *, allow_out_of_bounds: bool = False) -> CardEvaluation:
    if not isinstance(inputs, dict):
        raise TheoryInputError(["inputs: must be a JSON object"])
    errors = _input_errors(inputs, card.variables, require_bounds=False)
    if errors:
        raise TheoryInputError(errors)
    warnings: List[str] = []
    for key in sorted(inputs):
        spec = card.variables[key]
        lo, hi = float(spec["min"]), float(spec["max"])
        value = float(inputs[key])
        if not (lo <= value <= hi):
            warnings.append(f"inputs.{key}: {value!r} is outside the card's range [{lo!r}, {hi!r}]")
    if warnings and not allow_out_of_bounds:
        raise TheoryBoundsError(
            warnings + ["the card is not valid outside its range; pass --allow-out-of-bounds to get a provisional value"]
        )
    values = _input_values(card, inputs)
    try:
        outputs = _run_outputs(card, values, list(card.outputs))
    except ExprError as exc:
        raise TheoryEvalError(f"{card.id}: {exc}") from None
    status = "provisional" if warnings else "calculated"
    return CardEvaluation(MappingProxyType(outputs), MappingProxyType(values), status, tuple(warnings))


@dataclass(frozen=True)
class TheoryLayer:
    name: str
    directory: Path

    def to_dict(self) -> Dict[str, object]:
        return {"layer": self.name, "directory": str(self.directory)}


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except (OSError, ValueError):
        return False


def _explicit_dev_dir(raw: str, label: str, home_dir: Path) -> Path:
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise TheoryError(f"{label} must be a single-line path, got {raw!r}")
    expanded = env_setup._expand_with_home(raw.strip(), home_dir)
    try:
        resolved = env_setup._validate_isolated_dir(os.path.abspath(str(expanded)), label, home_dir)
    except env_setup.EnvBoundaryError as exc:
        raise TheoryError(str(exc)) from None
    if not resolved.is_dir():
        raise TheoryNotFoundError(f"{label} {raw!r} is not an existing directory")
    return resolved


def resolve_dev_theory_dir(
    plugin_root: Path,
    *,
    cli_value: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
) -> Optional[Path]:
    env = os.environ if environ is None else environ
    home = Path.home() if home_dir is None else Path(home_dir)
    if cli_value is not None:
        if cli_value.strip() == "":
            return None
        return _explicit_dev_dir(cli_value, "--dev-theory-dir", home)
    if DEV_THEORY_ENV in env:
        raw = env[DEV_THEORY_ENV]
        if raw.strip() == "":
            return None
        return _explicit_dev_dir(raw, DEV_THEORY_ENV, home)
    root = Path(plugin_root)
    if root.name == "monozukuri-next" and root.parent.name == "plugins" and root.parent.parent.name == "repo":
        candidate = root.parent.parent.parent / "research" / "mech_theory"
        if candidate.is_dir():
            return Path(os.path.realpath(str(candidate)))
    return None


def bundled_theory_dir(plugin_root: Path) -> Path:
    return Path(plugin_root) / "assets" / "theory_bundled"


def resolve_theory_layers(
    library_dir: Path,
    plugin_root: Path,
    *,
    dev_theory_dir: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
) -> List[TheoryLayer]:
    user_dir = Path(library_dir) / "theory"
    if user_dir.exists() and not is_within(user_dir, Path(library_dir)):
        raise TheoryError(f"{user_dir} resolves outside the library {library_dir}")
    layers = [TheoryLayer(LAYER_USER, user_dir), TheoryLayer(LAYER_BUNDLED, bundled_theory_dir(plugin_root))]
    dev = resolve_dev_theory_dir(plugin_root, cli_value=dev_theory_dir, environ=environ, home_dir=home_dir)
    if dev is not None:
        for layer in layers:
            if _same_path(dev, layer.directory):
                raise TheoryError(f"the dev theory folder {dev} is the same as the {layer.name} layer folder")
        layers.append(TheoryLayer(LAYER_DEV, dev))
    return layers


def _card_files(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    files = []
    for path in sorted(directory.iterdir()):
        name = path.name
        if name.startswith(".") or not name.lower().endswith(".md") or name.lower() == "readme.md":
            continue
        if path.is_file():
            files.append(path)
    return files


def _checked_card(directory: Path, path: Path) -> CardCheck:
    if not is_within(path, directory):
        return CardCheck(path, None, (
            f"{path}: resolves to {os.path.realpath(str(path))}, outside the layer folder {directory}; "
            "a theory card must be a real file inside its layer folder",
        ))
    return validate_theory_card(path)


@dataclass(frozen=True)
class LayerCard:
    layer: str
    check: CardCheck
    overrides_layers: Tuple[str, ...]
    shadowed_by: Optional[str]

    @property
    def stem(self) -> str:
        assert self.check.path is not None
        return self.check.path.stem

    def to_dict(self) -> Dict[str, object]:
        out = self.check.to_dict()
        out.pop("test_cases", None)
        out.update(
            id=self.stem,
            layer=self.layer,
            effective=self.shadowed_by is None,
            shadowed_by=self.shadowed_by,
            overrides_layers=list(self.overrides_layers),
        )
        if self.check.card is not None:
            out.update(title=self.check.card.title, domain=self.check.card.domain)
        return out


def list_theory_cards(layers: Sequence[TheoryLayer]) -> List[LayerCard]:
    found: List[Tuple[TheoryLayer, Path]] = []
    for layer in layers:
        found.extend((layer, path) for path in _card_files(layer.directory))
    out: List[LayerCard] = []
    for layer, path in found:
        same = [lyr.name for lyr, p in found if p.stem == path.stem]
        first = same[0]
        overrides = tuple(same[1:]) if layer.name == first else ()
        check = _checked_card(layer.directory, path)
        out.append(LayerCard(layer.name, check, overrides, None if layer.name == first else first))
    return out


@dataclass(frozen=True)
class ResolvedCard:
    layer: str
    card: TheoryCard
    path: Path
    overrides_layers: Tuple[str, ...]


def resolve_card(layers: Sequence[TheoryLayer], card_id: str) -> ResolvedCard:
    if not is_valid_card_id(card_id):
        raise TheoryNotFoundError(f"invalid card id {card_id!r}; it must match {CARD_ID_RE.pattern}")
    name = f"{card_id}.md"
    hits = [(layer, path) for layer in layers for path in _card_files(layer.directory) if path.name == name]
    if not hits:
        searched = ", ".join(f"{layer.name}={layer.directory}" for layer in layers)
        raise TheoryNotFoundError(f"theory card {card_id!r} is not in any layer ({searched})")
    layer, path = hits[0]
    check = _checked_card(layer.directory, path)
    if not check.valid:
        raise TheoryValidationError([f"{layer.name}/{card_id}: {e}" for e in check.errors])
    assert check.card is not None
    return ResolvedCard(layer.name, check.card, path, tuple(lyr.name for lyr, _ in hits[1:]))


def query_tokens(query: Optional[str]) -> List[str]:
    if not query:
        return []
    tokens = []
    for tok in _QUERY_TOKEN_RE.findall(query.lower()):
        if len(tok) < 2 and _ASCII_RE.match(tok):
            continue
        if tok not in tokens:
            tokens.append(tok)
    return tokens


def _strict_query_tokens(query: Optional[str]) -> List[str]:
    tokens = query_tokens(query)
    if query is not None and not tokens:
        raise TheoryError(
            f"query {printable(query)!r} has no word to search for (words need 2 or more ASCII letters or digits, "
            "or 1 or more other characters)"
        )
    return tokens


def _card_score(card: TheoryCard, tokens: Sequence[str]) -> int:
    id_words = set(card.id.split("_")) | {card.id}
    topic_words = set(card.topics) | {w for t in card.topics for w in t.split("_")}
    title = card.title.lower()
    other = " ".join(
        [card.domain, card.source]
        + list(card.variables)
        + [str(v.get("desc", "")) for v in card.variables.values()]
        + list(card.outputs)
    ).lower()
    score = 0
    for tok in tokens:
        if tok in id_words or tok in topic_words:
            score += 3
        if tok in title:
            score += 2
        if tok in other:
            score += 1
    return score


@dataclass(frozen=True)
class SearchHit:
    layer: str
    card: TheoryCard
    score: int
    overrides_layers: Tuple[str, ...]

    def to_dict(self) -> Dict[str, object]:
        out = self.card.index_entry()
        out.update(layer=self.layer, score=self.score, overrides_layers=list(self.overrides_layers))
        return out


def search_cards(
    layers: Sequence[TheoryLayer],
    *,
    domain: Optional[str] = None,
    process: Optional[str] = None,
    topic: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> Tuple[List[SearchHit], List[LayerCard]]:
    if type(limit) is not int or not (1 <= limit <= MAX_SEARCH_LIMIT):
        raise TheoryError(f"limit must be an integer in [1, {MAX_SEARCH_LIMIT}]")
    order = {name: i for i, name in enumerate(LAYER_ORDER)}
    tokens = _strict_query_tokens(query)
    hits: List[SearchHit] = []
    invalid: List[LayerCard] = []
    for entry in list_theory_cards(layers):
        if entry.shadowed_by is not None:
            continue
        card = entry.check.card
        if card is None:
            invalid.append(entry)
            continue
        if domain is not None and card.domain != domain:
            continue
        if process is not None and process not in card.processes and PROCESS_ALL not in card.processes:
            continue
        if topic is not None and topic not in card.topics:
            continue
        score = _card_score(card, tokens)
        if tokens and score == 0:
            continue
        hits.append(SearchHit(entry.layer, card, score, entry.overrides_layers))
    hits.sort(key=lambda h: (-h.score, order.get(h.layer, len(order)), h.card.id))
    return hits[:limit], invalid


def build_theory_index(directory: Path) -> Tuple[Dict[str, object], List[CardCheck]]:
    return _index_from_checks([_checked_card(Path(directory), path) for path in _card_files(Path(directory))])


def _index_from_checks(checks: Sequence[CardCheck]) -> Tuple[Dict[str, object], List[CardCheck]]:
    cards: List[Dict[str, object]] = []
    invalid: List[CardCheck] = []
    for check in checks:
        if check.card is None or not check.valid:
            invalid.append(check)
            continue
        cards.append(check.card.index_entry())
    cards.sort(key=lambda c: str(c["id"]))
    return {"schema_version": SCHEMA_VERSION, "cards": cards}, invalid


def render_index(index: Mapping[str, object]) -> str:
    return json.dumps(index, indent=2, ensure_ascii=False) + "\n"


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(str(tmp), REGISTERED_FILE_MODE)
        os.replace(str(tmp), str(target))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def processes_overlap(a: Sequence[str], b: Sequence[str]) -> bool:
    return PROCESS_ALL in a or PROCESS_ALL in b or bool(set(a) & set(b))


@dataclass(frozen=True)
class RegisterResult:
    id: str
    layer: str
    path: Path
    overwritten: bool
    index_path: Path
    index_cards: int
    parallel_topics: Tuple[str, ...]
    skipped_invalid: Tuple[str, ...]

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "layer": self.layer,
            "path": str(self.path),
            "overwritten": self.overwritten,
            "index_path": str(self.index_path),
            "index_cards": self.index_cards,
            "parallel_topics": list(self.parallel_topics),
            "skipped_invalid": list(self.skipped_invalid),
        }


def register_card(
    card_path: Path,
    layer: TheoryLayer,
    *,
    overwrite: bool = False,
    allow_parallel_topic: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SEC,
) -> RegisterResult:
    if layer.name not in (LAYER_USER, LAYER_DEV):
        raise TheoryError(f"cards can be registered only in the user or dev layer, not {layer.name!r}")
    card_path = Path(card_path)
    if not card_path.is_file():
        raise TheoryNotFoundError(f"{card_path} is not a file")
    text = read_card_text(card_path)
    check = check_card_text(text, expected_id=card_path.stem, path=card_path)
    if not check.valid:
        raise TheoryValidationError(list(check.errors))
    card = check.card
    assert card is not None
    directory = layer.directory
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{card.id}.md"
    with env_setup.SetupFileLock(
        directory / LOCK_FILENAME, directory / LOCK_INFO_FILENAME, timeout_sec=lock_timeout
    ):
        # 理由: 大文字と小文字を区別しないファイルシステムでは置きかえた後も古い綴りの名前が残って id で引けなくなり、区別するファイルシステムでも別の OS へ写すと名前がぶつかるので、どの OS でも拒否する
        alias = sorted(
            entry.name for entry in directory.iterdir()
            if entry.name != target.name and entry.name.lower() == target.name.lower()
        )
        if alias:
            raise TheoryConflictError(
                f"{alias} in the {layer.name} layer has the same name as {target.name} apart from letter case; "
                "rename or remove it before registering"
            )
        existed = os.path.lexists(str(target))
        if existed and not overwrite:
            raise TheoryConflictError(
                f"{layer.name}/{card.id} already exists ({target}); pass --overwrite to replace it"
            )
        # 理由: 置きかえで消えるのは target の名前のエントリーだけで、リンク先や同じ inode の別名のカードは残る
        others = [_checked_card(directory, path) for path in _card_files(directory) if path.name != target.name]
        parallel: List[str] = []
        for other_check in others:
            other = other_check.card
            if other is None:
                continue
            if other.signature() == card.signature() and processes_overlap(other.processes, card.processes):
                parallel.append(other.id)
        if parallel and not allow_parallel_topic:
            raise TheoryConflictError(
                f"{card.id} has the same domain, topics, inputs and outputs as {parallel} in the {layer.name} layer "
                "with overlapping processes; merge them, or pass --allow-parallel-topic if both are needed"
            )
        index, invalid = _index_from_checks(others + [CardCheck(target, card, ())])
        _atomic_write_text(target, text)
        index_path = directory / INDEX_FILENAME
        _atomic_write_text(index_path, render_index(index))
    return RegisterResult(
        card.id, layer.name, target, existed, index_path, len(index["cards"]),
        tuple(parallel), tuple(str(c.path) for c in invalid),
    )


def parse_page_spec(spec: str) -> Tuple[int, ...]:
    pages: List[int] = []
    for part in spec.split(","):
        part = part.strip()
        m = re.match(r"^([0-9]{1,6})(?:-([0-9]{1,6}))?\Z", part)
        if not m:
            raise ValueError(f"page spec {spec!r}: use pages like '12', '12-15' or '3,7-9' (1-based)")
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if lo < 1 or hi < lo:
            raise ValueError(f"page spec {spec!r}: pages start at 1 and ranges must not go backwards")
        if hi - lo + 1 > MAX_INSPECT_PAGES:
            raise ValueError(f"page spec {spec!r}: at most {MAX_INSPECT_PAGES} pages")
        for p in range(lo, hi + 1):
            if p not in pages:
                pages.append(p)
    if len(pages) > MAX_INSPECT_PAGES:
        raise ValueError(f"page spec {spec!r}: at most {MAX_INSPECT_PAGES} pages")
    return tuple(sorted(pages))


def _jpeg_size(fh: BinaryIO) -> Optional[Tuple[int, int]]:
    if fh.read(2) != b"\xff\xd8":
        return None
    while fh.tell() < MAX_IMAGE_HEADER_SCAN_BYTES:
        byte = fh.read(1)
        if not byte:
            return None
        if byte != b"\xff":
            continue
        marker = fh.read(1)
        while marker == b"\xff":
            marker = fh.read(1)
        if not marker:
            return None
        code = marker[0]
        if code in (0x01, 0xD8) or 0xD0 <= code <= 0xD7:
            continue
        if code == 0xD9:
            return None
        raw_len = fh.read(2)
        if len(raw_len) != 2:
            return None
        seg_len = struct.unpack(">H", raw_len)[0]
        if seg_len < 2:
            return None
        if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            data = fh.read(5)
            if len(data) != 5:
                return None
            height, width = struct.unpack(">HH", data[1:5])
            return width, height
        fh.seek(seg_len - 2, os.SEEK_CUR)
    return None


def image_size(path: Path, fmt: str) -> Optional[Tuple[int, int]]:
    with open(path, "rb") as fh:
        if fmt == "jpeg":
            return _jpeg_size(fh)
        head = fh.read(64)
    if fmt == "png":
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            return struct.unpack(">II", head[16:24])
        return None
    if len(head) < 30 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return None
    chunk = head[12:16]
    if chunk == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
        return (head[26] | head[27] << 8) & 0x3FFF, (head[28] | head[29] << 8) & 0x3FFF
    if chunk == b"VP8L" and head[20] == 0x2F:
        b0, b1, b2, b3 = head[21], head[22], head[23], head[24]
        return 1 + (b0 | (b1 & 0x3F) << 8), 1 + ((b1 >> 6) | b2 << 2 | (b3 & 0x0F) << 10)
    if chunk == b"VP8X":
        return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
    return None


def _signal_score(text: str, tokens: Sequence[str]) -> Tuple[int, int]:
    lowered = text.lower()
    query_score = sum(min(lowered.count(tok), _QUERY_CAP) * _QUERY_WEIGHT for tok in tokens)
    signal = sum(min(len(rx.findall(text)), cap) * weight for rx, weight, cap in _SIGNALS)
    return query_score, signal


def _is_suspect_char(ch: str) -> bool:
    if ch in "\t\n\r\f\v":
        return False
    code = ord(ch)
    if any(lo <= code <= hi for lo, hi in TEXT_QUALITY_SUSPECT_RANGES):
        return True
    return ch == "\ufffd" or unicodedata.category(ch) in ("Co", "Cn", "Cc")


def _text_quality_warning(excerpts: Sequence[Mapping[str, object]], texts: Mapping[int, str]) -> Optional[str]:
    flagged: List[int] = []
    samples: List[str] = []
    for excerpt in excerpts:
        page = int(excerpt["page"])
        text = texts[page - 1]
        suspect = [ch for ch in text if _is_suspect_char(ch)]
        nonspace = len("".join(text.split()))
        count = len(suspect)
        if count < TEXT_QUALITY_MIN_SUSPECT_CHARS:
            continue
        if count / max(nonspace, 1) < TEXT_QUALITY_SUSPECT_RATIO and count < TEXT_QUALITY_ABS_SUSPECT_CHARS:
            continue
        flagged.append(page)
        for ch in suspect:
            sample = f"U+{ord(ch):04X}"
            if sample not in samples and len(samples) < TEXT_QUALITY_MAX_SAMPLES:
                samples.append(sample)
    if not flagged:
        return None
    return (
        f"Pages {flagged} contain characters that usually come from a broken font mapping (custom ToUnicode CMap) "
        f"or a broken OCR layer ({', '.join(samples)}). Signs such as + - ±, fractions and table values in the "
        "text may be wrong: read those pages as images and check every number before writing a card."
    )


@contextmanager
def _quiet_pypdf_log() -> Iterator[None]:
    logger = logging.getLogger("pypdf")
    level = logger.level
    # 理由: 壊れたしおりや非準拠の PDF では pypdf が "Unknown destination" などを標準エラーに出す。目次の頁が空になることで分かるので、抜粋の出力を汚さない
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(level)


def _flatten_outline(reader: object, items: object, depth: int, out: List[Dict[str, object]]) -> None:
    if not isinstance(items, list):
        return
    for item in items:
        if len(out) >= MAX_OUTLINE_ENTRIES:
            return
        if isinstance(item, list):
            _flatten_outline(reader, item, depth + 1, out)
            continue
        title = getattr(item, "title", None)
        try:
            page = reader.get_destination_page_number(item) + 1
        # 理由: 壊れたしおりは pypdf の実装しだいで様々な例外になる。目次は補助の情報なので、その項目の頁を空にして続ける
        except Exception:
            page = None
        out.append({"depth": depth, "title": str(title) if title is not None else "", "page": page})


def _count_images(page: object) -> int:
    try:
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else None
        xobjects = resources.get("/XObject") if resources is not None else None
        xobjects = xobjects.get_object() if xobjects is not None else None
        if not xobjects:
            return 0
        return sum(1 for ref in xobjects.values() if ref.get_object().get("/Subtype") == "/Image")
    # 理由: 画像の数はスキャン PDF の案内に添える目安なので、壊れた資源辞書は数えずに続ける
    except Exception:
        return 0


def inspect_source(
    path: Path,
    *,
    query: Optional[str] = None,
    pages: Optional[Sequence[int]] = None,
    max_pages: int = DEFAULT_INSPECT_PAGES,
    venv_python_hint: Optional[str] = None,
) -> Dict[str, object]:
    path = Path(path)
    tokens = _strict_query_tokens(query)
    if not path.is_file():
        raise TheoryNotFoundError(f"{path} is not a file")
    if type(max_pages) is not int or not (1 <= max_pages <= MAX_INSPECT_PAGES):
        raise TheoryInspectError(f"max_pages must be an integer in [1, {MAX_INSPECT_PAGES}]")
    if pages is not None and (
        not isinstance(pages, (list, tuple)) or not 1 <= len(pages) <= MAX_INSPECT_PAGES
        or any(type(p) is not int or p < 1 for p in pages) or len(set(pages)) != len(pages)
    ):
        raise TheoryInspectError(f"pages must be 1 to {MAX_INSPECT_PAGES} different page numbers, each >= 1")
    suffix = path.suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        fmt = IMAGE_SUFFIXES[suffix]
        try:
            size = image_size(path, fmt)
        except OSError as exc:
            raise TheoryInspectError(f"{path}: cannot read: {exc}") from None
        if size is None:
            raise TheoryInspectError(f"{path}: not a readable {fmt.upper()} image")
        return {
            "kind": "image",
            "path": str(path),
            "format": fmt,
            "width": size[0],
            "height": size[1],
            "text_layer": False,
            "guidance": (
                "An image has no text layer. Open it directly with a multimodal file reader, transcribe the "
                "formulas, tables and worked examples, then write a card and run 'library.py theory validate'."
            ),
        }
    if suffix != ".pdf":
        raise TheoryInspectError(f"{path}: unsupported file type {suffix!r}; use a PDF or a PNG/JPEG/WebP image")
    try:
        import pypdf
    except ImportError:
        hint = venv_python_hint or "~/.monozukuri-next/venv/bin/python"
        raise TheoryInspectError(
            f"pypdf is not installed for this Python; run library.py with {hint} (set up by monozukuri-next-setup)"
        ) from None
    with _quiet_pypdf_log():
        return _inspect_pdf(pypdf, path, query, tokens, pages, max_pages)


def _inspect_pdf(
    pypdf: object, path: Path, query: Optional[str], tokens: Sequence[str], pages: Optional[Sequence[int]],
    max_pages: int,
) -> Dict[str, object]:
    # 理由: 壊れた PDF や未対応の暗号で pypdf が出す例外は種類が決まっていない。どれも「この PDF は読めない」として終了コード 1 にする
    try:
        reader = pypdf.PdfReader(str(path), strict=False)
        encrypted = bool(reader.is_encrypted)
    except Exception as exc:
        raise TheoryInspectError(f"{path}: cannot open the PDF (broken or unsupported encryption): {exc}") from None
    if encrypted:
        raise TheoryInspectError(
            f"{path}: the PDF is encrypted; text is not extracted from encrypted PDFs. "
            "Use the pages you are licensed to read in a viewer and transcribe them, or use an unencrypted copy"
        )
    try:
        total = len(reader.pages)
    except Exception as exc:
        raise TheoryInspectError(f"{path}: cannot read the page tree: {exc}") from None
    if total == 0:
        raise TheoryInspectError(f"{path}: the PDF has no pages")
    if pages:
        beyond = [p for p in pages if p > total]
        if beyond:
            raise TheoryInspectError(f"{path}: pages {beyond} are beyond the last page {total}")
    # 理由: --pages のときは指定ページだけを読み、1000 ページを超える本でも抜粋に要るページ数だけの処理にする。文字のレイヤーの有無もそのページで判定する
    scanned = [p - 1 for p in pages] if pages else list(range(total))
    texts: Dict[int, str] = {}
    extract_failures: List[int] = []
    for i in scanned:
        try:
            texts[i] = reader.pages[i].extract_text() or ""
        except Exception:
            texts[i] = ""
            extract_failures.append(i + 1)
    nonspace = sum(len("".join(t.split())) for t in texts.values())
    text_layer = nonspace / len(scanned) >= SCAN_MIN_CHARS_PER_PAGE
    outline: List[Dict[str, object]] = []
    try:
        _flatten_outline(reader, reader.outline, 0, outline)
    except Exception:
        outline = []
    scores = {i: _signal_score(texts[i], tokens) for i in scanned}
    if pages:
        chosen = list(pages)
        selected_by = "pages"
    elif tokens:
        ranked = sorted((i for i in scanned if scores[i][0] > 0), key=lambda i: (-sum(scores[i]), i))
        chosen = sorted(i + 1 for i in ranked[:max_pages])
        selected_by = "query"
    else:
        ranked = sorted((i for i in scanned if scores[i][1] > 0), key=lambda i: (-scores[i][1], i))
        chosen = sorted(i + 1 for i in ranked[:max_pages]) or list(range(1, min(total, max_pages) + 1))
        selected_by = "engineering_signals"
    excerpts = []
    for p in chosen:
        text = texts[p - 1]
        excerpts.append(
            {
                "page": p,
                "query_score": scores[p - 1][0],
                "signal_score": scores[p - 1][1],
                "chars": len(text),
                "truncated": len(text) > MAX_PAGE_TEXT_CHARS,
                "text": text[:MAX_PAGE_TEXT_CHARS],
            }
        )
    report: Dict[str, object] = {
        "kind": "pdf",
        "path": str(path),
        "page_count": total,
        "text_layer": text_layer,
        "query": query,
        "selected_by": selected_by,
        "outline": outline,
        "pages": excerpts,
        "extract_failures": extract_failures,
    }
    quality = _text_quality_warning(excerpts, texts) if text_layer else None
    if quality is not None:
        report["text_quality_warning"] = quality
    if not text_layer:
        report["image_count"] = sum(_count_images(reader.pages[i]) for i in scanned)
        found = "The selected pages have" if pages else "This looks like a scanned PDF:"
        report["guidance"] = (
            f"{found} almost no text layer. Render the listed pages to images and read them "
            "with a multimodal file reader."
        )
    elif tokens and not chosen:
        report["guidance"] = "No page matched the query; check the outline, or pass --pages."
    return report


def card_to_report(resolved: ResolvedCard) -> Dict[str, object]:
    out = resolved.card.to_dict()
    out.update(layer=resolved.layer, path=str(resolved.path), overrides_layers=list(resolved.overrides_layers))
    return out
