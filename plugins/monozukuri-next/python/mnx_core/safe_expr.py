from __future__ import annotations

import ast
import bisect
import keyword
import math
import re
import unicodedata
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

# 理由: 1 式 10 行相当を超える巨大式を拒否してパーサー負荷を抑える上限（仕様書 §2-1）
MAX_EXPR_LENGTH = 1024
# 理由: CPython 標準の再帰上限 1000 の 1/30 以下に抑え、評価中の RecursionError を確実に防ぐ上限（仕様書 §2-1）
MAX_AST_DEPTH = 32
MAX_AST_NODES = 256
# 理由: 9**9**9 のような巨大べき乗を防ぎつつ、物理式・実験式の指数を網羅する上限（仕様書 §2-1）
MAX_ABS_EXPONENT = 100.0
MAX_STR_CONST_LENGTH = 64
TABLE_KEY_MATCH_TOL = 1e-9
INTERP_EDGE_TOL = 1e-12
TAN_POLE_COS_TOL = 1e-15
ROUND_NDIGITS_MIN = -6
ROUND_NDIGITS_MAX = 12

IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")

RESERVED_CONSTANTS: Mapping[str, float] = MappingProxyType({"pi": math.pi})

TABLE_FUNCTIONS: FrozenSet[str] = frozenset({"lookup", "interp"})
TABLE_KINDS: FrozenSet[str] = frozenset({"exact", "linear_1d"})


class ExprError(ValueError):
    pass


class ExprSyntaxError(ExprError):
    pass


class ExprTypeError(ExprError):
    pass


class ExprEvalError(ExprError):
    pass


def is_real_number(value: object) -> bool:
    return type(value) is int or type(value) is float


def is_finite_real(value: object) -> bool:
    if not is_real_number(value):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _finite(value: float, what: str) -> float:
    if not math.isfinite(value):
        raise ExprEvalError(f"{what} produced a non-finite value")
    return value


def _sind(deg: float) -> float:
    return math.sin(math.radians(math.fmod(deg, 360.0)))


def _cosd(deg: float) -> float:
    return math.cos(math.radians(math.fmod(deg, 360.0)))


def _tan_rad(rad: float) -> float:
    if abs(math.cos(rad)) < TAN_POLE_COS_TOL:
        raise ExprEvalError("tan is undefined at pi/2 + k*pi")
    return math.tan(rad)


def _tand(deg: float) -> float:
    return _tan_rad(math.radians(math.fmod(deg, 180.0)))


def _round(x: float, ndigits: Optional[float] = None) -> float:
    if ndigits is None:
        return float(round(x))
    if not ndigits.is_integer() or not (ROUND_NDIGITS_MIN <= ndigits <= ROUND_NDIGITS_MAX):
        raise ExprEvalError(
            f"round ndigits must be an integer in [{ROUND_NDIGITS_MIN}, {ROUND_NDIGITS_MAX}]"
        )
    return float(round(x, int(ndigits)))


_NUMERIC_FUNCTIONS: Mapping[str, Tuple[int, Optional[int], Callable[..., float]]] = MappingProxyType(
    {
        "abs": (1, 1, abs),
        "min": (2, None, min),
        "max": (2, None, max),
        "round": (1, 2, _round),
        "floor": (1, 1, lambda x: float(math.floor(x))),
        "ceil": (1, 1, lambda x: float(math.ceil(x))),
        "sqrt": (1, 1, math.sqrt),
        "hypot": (2, 2, math.hypot),
        "log": (1, 1, math.log),
        "log10": (1, 1, math.log10),
        "exp": (1, 1, math.exp),
        "sin": (1, 1, math.sin),
        "cos": (1, 1, math.cos),
        "tan": (1, 1, _tan_rad),
        "atan2": (2, 2, math.atan2),
        "radians": (1, 1, math.radians),
        "degrees": (1, 1, math.degrees),
        "sind": (1, 1, _sind),
        "cosd": (1, 1, _cosd),
        "tand": (1, 1, _tand),
    }
)

ALLOWED_FUNCTIONS: FrozenSet[str] = frozenset(_NUMERIC_FUNCTIONS) | TABLE_FUNCTIONS

RESERVED_IDENTIFIERS: FrozenSet[str] = (
    frozenset(keyword.kwlist) | frozenset(RESERVED_CONSTANTS) | ALLOWED_FUNCTIONS
)

_IGNORED_AST_NODES = (ast.expr_context, ast.operator, ast.boolop, ast.cmpop, ast.unaryop)

_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
_CMPOPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)


def is_reserved_identifier(name: str) -> bool:
    return name in RESERVED_IDENTIFIERS


def _is_valid_str_const(value: object) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= MAX_STR_CONST_LENGTH
        and not any(unicodedata.category(ch) == "Cc" for ch in value)
    )


@dataclass(frozen=True)
class CompiledExpr:
    source: str
    refs: FrozenSet[str]
    table_refs: FrozenSet[str]
    _body: ast.expr = field(repr=False, compare=False)


@dataclass(frozen=True)
class CompiledCondition:
    source: str
    refs: FrozenSet[str]
    table_refs: FrozenSet[str]
    _body: ast.expr = field(repr=False, compare=False)


def _check_size(tree: ast.Expression) -> None:
    stack: List[Tuple[ast.AST, int]] = [(tree.body, 1)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_AST_NODES:
            raise ExprSyntaxError(f"expression has more than {MAX_AST_NODES} AST nodes")
        if depth > MAX_AST_DEPTH:
            raise ExprSyntaxError(f"expression is nested deeper than {MAX_AST_DEPTH} levels")
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, _IGNORED_AST_NODES):
                stack.append((child, depth + 1))


class _Checker:
    def __init__(self, allow_tables: bool) -> None:
        self.allow_tables = allow_tables
        self.refs: Set[str] = set()
        self.table_refs: Set[str] = set()

    def num(self, node: ast.AST) -> None:
        if isinstance(node, ast.Constant):
            if is_real_number(node.value):
                return
            if type(node.value) is str:
                raise ExprSyntaxError("string constants are only allowed as lookup/interp table arguments")
            raise ExprSyntaxError(f"constant of type {type(node.value).__name__} is not allowed")
        if isinstance(node, ast.Name):
            self._name(node)
            return
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise ExprSyntaxError("'not' is a condition and cannot be used as a number")
            self.num(node.operand)
            return
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _BINOPS):
                raise ExprSyntaxError(f"operator {type(node.op).__name__} is not allowed")
            self.num(node.left)
            self.num(node.right)
            return
        if isinstance(node, ast.IfExp):
            self.cond(node.test)
            self.num(node.body)
            self.num(node.orelse)
            return
        if isinstance(node, ast.Call):
            self._call(node)
            return
        if isinstance(node, (ast.Compare, ast.BoolOp)):
            raise ExprSyntaxError("a condition cannot be used where a number is required")
        raise ExprSyntaxError(f"syntax {type(node).__name__} is not allowed")

    def cond(self, node: ast.AST) -> None:
        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, _CMPOPS):
                    raise ExprSyntaxError(f"comparison {type(op).__name__} is not allowed")
            self.num(node.left)
            for comp in node.comparators:
                self.num(comp)
            return
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                self.cond(value)
            return
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            self.cond(node.operand)
            return
        raise ExprSyntaxError(
            "a condition must be a comparison, 'and'/'or', or 'not' (write 'x > 0', not 'x')"
        )

    def _name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            raise ExprSyntaxError("only reading names is allowed")
        name = node.id
        if name.startswith("_"):
            raise ExprSyntaxError(f"name '{name}' starting with '_' is not allowed")
        if name in RESERVED_CONSTANTS:
            return
        if name in ALLOWED_FUNCTIONS:
            raise ExprSyntaxError(f"function '{name}' cannot be used as a value")
        self.refs.add(name)

    def _call(self, node: ast.Call) -> None:
        if not isinstance(node.func, ast.Name):
            raise ExprSyntaxError("only direct calls of allowed functions are allowed")
        fname = node.func.id
        if fname not in ALLOWED_FUNCTIONS:
            raise ExprSyntaxError(f"function '{fname}' is not allowed")
        if node.keywords:
            raise ExprSyntaxError(f"keyword arguments are not allowed in {fname}()")
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            raise ExprSyntaxError(f"starred arguments are not allowed in {fname}()")
        nargs = len(node.args)
        if fname in TABLE_FUNCTIONS:
            if not self.allow_tables:
                raise ExprSyntaxError(f"{fname}() is not allowed here (tables are not available)")
            if nargs != 2:
                raise ExprSyntaxError(f"{fname}() takes exactly 2 arguments")
            table_arg = node.args[0]
            if not (isinstance(table_arg, ast.Constant) and _is_valid_str_const(table_arg.value)):
                raise ExprSyntaxError(f"the first argument of {fname}() must be a table name string")
            self.table_refs.add(table_arg.value)
            key_arg = node.args[1]
            if (
                fname == "lookup"
                and isinstance(key_arg, ast.Constant)
                and type(key_arg.value) is str
            ):
                if not _is_valid_str_const(key_arg.value):
                    raise ExprSyntaxError("lookup() string key must be 1..64 characters without control characters")
                return
            self.num(key_arg)
            return
        lo, hi, _ = _NUMERIC_FUNCTIONS[fname]
        if nargs < lo or (hi is not None and nargs > hi):
            expected = f"{lo}" if hi == lo else (f"{lo}..{hi}" if hi is not None else f"{lo} or more")
            raise ExprSyntaxError(f"{fname}() takes {expected} arguments, got {nargs}")
        for arg in node.args:
            self.num(arg)


def _parse_expr_tree(expr: str) -> ast.Expression:
    if type(expr) is not str:
        raise ExprSyntaxError("expression must be a string")
    if len(expr) > MAX_EXPR_LENGTH:
        raise ExprSyntaxError(f"expression is longer than {MAX_EXPR_LENGTH} characters")
    if not expr.strip():
        raise ExprSyntaxError("expression is empty")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError) as exc:
        raise ExprSyntaxError(f"cannot parse expression: {exc}") from None
    _check_size(tree)
    return tree


def compile_expr(expr: str, *, allow_tables: bool = False) -> CompiledExpr:
    tree = _parse_expr_tree(expr)
    checker = _Checker(allow_tables)
    checker.num(tree.body)
    return CompiledExpr(
        source=expr,
        refs=frozenset(checker.refs),
        table_refs=frozenset(checker.table_refs),
        _body=tree.body,
    )


def compile_condition(expr: str, *, allow_tables: bool = False) -> CompiledCondition:
    tree = _parse_expr_tree(expr)
    checker = _Checker(allow_tables)
    checker.cond(tree.body)
    return CompiledCondition(
        source=expr,
        refs=frozenset(checker.refs),
        table_refs=frozenset(checker.table_refs),
        _body=tree.body,
    )


def extract_expr_refs(expr: str, *, allow_tables: bool = False) -> Tuple[Set[str], Set[str]]:
    compiled = compile_expr(expr, allow_tables=allow_tables)
    return set(compiled.refs), set(compiled.table_refs)


@dataclass(frozen=True)
class _ExactTable:
    str_keys: Optional[Mapping[str, float]]
    num_keys: Tuple[float, ...]
    num_values: Tuple[float, ...]


@dataclass(frozen=True)
class _LinearTable:
    xs: Tuple[float, ...]
    ys: Tuple[float, ...]


def _pair_list(raw: object, label: str, errors: List[str]) -> Optional[List[Tuple[object, object]]]:
    if not isinstance(raw, (list, tuple)):
        errors.append(f"{label}: must be a list of [key, value] pairs")
        return None
    pairs: List[Tuple[object, object]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            errors.append(f"{label}[{i}]: must be a 2-element list")
            return None
        pairs.append((item[0], item[1]))
    return pairs


def _validate_exact(name: str, table: Mapping[str, object], errors: List[str]) -> None:
    label = f"tables.{name}.entries"
    pairs = _pair_list(table.get("entries"), label, errors)
    if pairs is None:
        return
    if not pairs:
        errors.append(f"{label}: needs at least 1 entry")
        return
    for i, (_, val) in enumerate(pairs):
        if not is_finite_real(val):
            errors.append(f"{label}[{i}]: value must be a finite number")
    keys = [k for k, _ in pairs]
    if all(type(k) is str for k in keys):
        for i, k in enumerate(keys):
            if not _is_valid_str_const(k):
                errors.append(f"{label}[{i}]: string key must be 1..64 characters without control characters")
        if len(set(keys)) != len(keys):
            errors.append(f"{label}: duplicate string keys")
        return
    if all(is_finite_real(k) for k in keys):
        ordered = sorted(float(k) for k in keys)
        for a, b in zip(ordered, ordered[1:]):
            if b - a <= TABLE_KEY_MATCH_TOL:
                errors.append(
                    f"{label}: numeric keys {a!r} and {b!r} are closer than {TABLE_KEY_MATCH_TOL}"
                )
        return
    errors.append(f"{label}: keys must be all strings or all finite numbers (booleans are not numbers)")


def _validate_linear(name: str, table: Mapping[str, object], errors: List[str]) -> None:
    label = f"tables.{name}.points"
    pairs = _pair_list(table.get("points"), label, errors)
    if pairs is None:
        return
    if len(pairs) < 2:
        errors.append(f"{label}: needs at least 2 points")
        return
    ok = True
    for i, (x, y) in enumerate(pairs):
        if not (is_finite_real(x) and is_finite_real(y)):
            errors.append(f"{label}[{i}]: x and y must be finite numbers")
            ok = False
    if not ok:
        return
    for i in range(len(pairs) - 1):
        x0 = float(pairs[i][0])
        x1 = float(pairs[i + 1][0])
        if not (x1 - x0 > INTERP_EDGE_TOL):
            errors.append(f"{label}[{i + 1}]: x must increase by more than {INTERP_EDGE_TOL}")


def validate_tables(tables: object) -> List[str]:
    errors: List[str] = []
    if not isinstance(tables, Mapping):
        return ["tables: must be an object"]
    for name in sorted(tables, key=str):
        table = tables[name]
        if type(name) is not str or not IDENTIFIER_RE.match(name):
            errors.append(f"tables.{name}: table name must match {IDENTIFIER_RE.pattern}")
            continue
        if is_reserved_identifier(name):
            errors.append(f"tables.{name}: table name is reserved (Python keyword, 'pi', or a function name)")
            continue
        if not isinstance(table, Mapping):
            errors.append(f"tables.{name}: must be an object")
            continue
        kind = table.get("kind")
        if not (type(kind) is str and kind in TABLE_KINDS):
            errors.append(f"tables.{name}.kind: must be one of {sorted(TABLE_KINDS)}")
            continue
        allowed = {"kind", "entries"} if kind == "exact" else {"kind", "points"}
        unknown = sorted(set(table) - allowed, key=str)
        if unknown:
            errors.append(f"tables.{name}: unknown keys {unknown}")
        missing = sorted(allowed - set(table))
        if missing:
            errors.append(f"tables.{name}: missing keys {missing}")
            continue
        if kind == "exact":
            _validate_exact(name, table, errors)
        else:
            _validate_linear(name, table, errors)
    return errors


def _compile_tables(tables: Mapping[str, object]) -> Dict[str, Union[_ExactTable, _LinearTable]]:
    errors = validate_tables(tables)
    if errors:
        raise ExprSyntaxError("invalid tables: " + "; ".join(errors))
    compiled: Dict[str, Union[_ExactTable, _LinearTable]] = {}
    for name, table in tables.items():
        assert isinstance(table, Mapping)
        if table["kind"] == "exact":
            pairs = [(k, float(v)) for k, v in table["entries"]]
            if type(pairs[0][0]) is str:
                compiled[name] = _ExactTable(MappingProxyType(dict(pairs)), (), ())
            else:
                ordered = sorted((float(k), v) for k, v in pairs)
                compiled[name] = _ExactTable(
                    None, tuple(k for k, _ in ordered), tuple(v for _, v in ordered)
                )
        else:
            pts = [(float(x), float(y)) for x, y in table["points"]]
            compiled[name] = _LinearTable(tuple(x for x, _ in pts), tuple(y for _, y in pts))
    return compiled


def _normalize_env(env: Mapping[str, object]) -> Dict[str, float]:
    if not isinstance(env, Mapping):
        raise ExprTypeError("variable environment must be a mapping")
    out: Dict[str, float] = {}
    for name, value in env.items():
        if type(name) is not str:
            raise ExprTypeError("variable names must be strings")
        if type(value) is bool:
            raise ExprTypeError(f"variable '{name}' is a boolean; numbers are required")
        if not is_real_number(value):
            raise ExprTypeError(f"variable '{name}' must be a number, got {type(value).__name__}")
        try:
            fval = float(value)
        except OverflowError:
            raise ExprEvalError(f"variable '{name}' is too large") from None
        if not math.isfinite(fval):
            raise ExprEvalError(f"variable '{name}' is not finite")
        out[name] = fval
    return out


class _Evaluator:
    def __init__(
        self,
        env: Mapping[str, float],
        tables: Mapping[str, Union[_ExactTable, _LinearTable]],
        table_hits: Optional[Set[str]],
    ) -> None:
        self.env = env
        self.tables = tables
        self.table_hits = table_hits

    def num(self, node: ast.AST) -> float:
        if isinstance(node, ast.Constant):
            try:
                return _finite(float(node.value), "constant")
            except OverflowError:
                raise ExprEvalError("numeric constant is too large") from None
        if isinstance(node, ast.Name):
            if node.id in RESERVED_CONSTANTS:
                return RESERVED_CONSTANTS[node.id]
            return self.env[node.id]
        if isinstance(node, ast.UnaryOp):
            value = self.num(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp):
            left = self.num(node.left)
            right = self.num(node.right)
            return _finite(self._binop(node.op, left, right), type(node.op).__name__)
        if isinstance(node, ast.IfExp):
            return self.num(node.body) if self.cond(node.test) else self.num(node.orelse)
        assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        fname = node.func.id
        if fname in TABLE_FUNCTIONS:
            return self._table_call(fname, node.args)
        args = [self.num(arg) for arg in node.args]
        return _finite(float(_NUMERIC_FUNCTIONS[fname][2](*args)), f"{fname}()")

    def cond(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Compare):
            left = self.num(node.left)
            for op, comp in zip(node.ops, node.comparators):
                right = self.num(comp)
                if not self._compare(op, left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                for value in node.values:
                    if not self.cond(value):
                        return False
                return True
            for value in node.values:
                if self.cond(value):
                    return True
            return False
        assert isinstance(node, ast.UnaryOp)
        return not self.cond(node.operand)

    @staticmethod
    def _binop(op: ast.operator, a: float, b: float) -> float:
        if isinstance(op, ast.Add):
            return a + b
        if isinstance(op, ast.Sub):
            return a - b
        if isinstance(op, ast.Mult):
            return a * b
        if isinstance(op, ast.Div):
            return a / b
        if isinstance(op, ast.FloorDiv):
            return a // b
        if isinstance(op, ast.Mod):
            return a % b
        if abs(b) > MAX_ABS_EXPONENT:
            raise ExprEvalError(f"exponent {b!r} exceeds the limit {MAX_ABS_EXPONENT}")
        if a < 0.0 and not b.is_integer():
            raise ExprEvalError("a negative base needs an integer exponent (complex result)")
        return a ** b

    @staticmethod
    def _compare(op: ast.cmpop, a: float, b: float) -> bool:
        if isinstance(op, ast.Lt):
            return a < b
        if isinstance(op, ast.LtE):
            return a <= b
        if isinstance(op, ast.Gt):
            return a > b
        if isinstance(op, ast.GtE):
            return a >= b
        if isinstance(op, ast.Eq):
            return a == b
        return a != b

    def _table_call(self, fname: str, args: Sequence[ast.expr]) -> float:
        table_arg = args[0]
        assert isinstance(table_arg, ast.Constant)
        name = table_arg.value
        table = self.tables[name]
        if self.table_hits is not None:
            self.table_hits.add(name)
        if fname == "lookup":
            if not isinstance(table, _ExactTable):
                raise ExprEvalError(f"lookup() needs an 'exact' table, '{name}' is not one")
            key_arg = args[1]
            if isinstance(key_arg, ast.Constant) and type(key_arg.value) is str:
                if table.str_keys is None:
                    raise ExprEvalError(f"table '{name}' has numeric keys; a number is required")
                if key_arg.value not in table.str_keys:
                    raise ExprEvalError(f"key {key_arg.value!r} is not in table '{name}'")
                return table.str_keys[key_arg.value]
            key = self.num(key_arg)
            if table.str_keys is not None:
                raise ExprEvalError(f"table '{name}' has string keys; a string key is required")
            best: Optional[Tuple[float, float]] = None
            for k, v in zip(table.num_keys, table.num_values):
                dist = abs(k - key)
                if dist <= TABLE_KEY_MATCH_TOL and (best is None or dist < best[0]):
                    best = (dist, v)
            if best is None:
                raise ExprEvalError(f"key {key!r} is not in table '{name}'")
            return best[1]
        if not isinstance(table, _LinearTable):
            raise ExprEvalError(f"interp() needs a 'linear_1d' table, '{name}' is not one")
        x = self.num(args[1])
        xs, ys = table.xs, table.ys
        if x < xs[0] - INTERP_EDGE_TOL or x > xs[-1] + INTERP_EDGE_TOL:
            raise ExprEvalError(
                f"interp('{name}', {x!r}) is outside [{xs[0]!r}, {xs[-1]!r}]; extrapolation is not allowed"
            )
        x = min(max(x, xs[0]), xs[-1])
        i = bisect.bisect_right(xs, x) - 1
        if i >= len(xs) - 1:
            return ys[-1]
        t = (x - xs[i]) / (xs[i + 1] - xs[i])
        return _finite(ys[i] + t * (ys[i + 1] - ys[i]), "interp()")


def evaluate_expr(
    expr: Union[str, CompiledExpr],
    env: Mapping[str, object],
    *,
    tables: Optional[Mapping[str, object]] = None,
    table_hits: Optional[Set[str]] = None,
) -> float:
    compiled = expr if isinstance(expr, CompiledExpr) else compile_expr(expr, allow_tables=tables is not None)
    if compiled.table_refs and tables is None:
        raise ExprSyntaxError("lookup()/interp() need tables, but none were given")
    values = _normalize_env(env)
    compiled_tables = _compile_tables(tables) if tables is not None else {}
    missing_tables = sorted(compiled.table_refs - set(compiled_tables))
    if missing_tables:
        raise ExprSyntaxError(f"unknown tables: {missing_tables}")
    missing = sorted(compiled.refs - set(values))
    if missing:
        raise ExprEvalError(f"undefined variables: {missing}")
    evaluator = _Evaluator(values, compiled_tables, table_hits)
    try:
        result = evaluator.num(compiled._body)
    except ExprError:
        raise
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise ExprEvalError(f"cannot evaluate '{compiled.source}': {exc}") from None
    return _finite(result, "expression")
