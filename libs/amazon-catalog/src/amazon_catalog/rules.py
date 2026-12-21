"""Parser and evaluator for Amazon feedType=256 embedded OOXML conditional rules.

Amazon Seller Central `feedType=256` `.xlsm` templates embed three machine-readable
validation rule layers inside `xl/workbook.xml`, `Conditions List`, `Dropdown Lists`,
and the data worksheet's `<conditionalFormatting>` / `<dataValidations>` blocks:

1. `for_maxf*` defined names: CNF boolean formulas expressing when an attribute is
   forbidden (`maxItems: 0`, Amazon error `90248`) given sibling row values.
2. `req_tog*` defined names: boolean formulas expressing when a sibling attribute in
   a compound group becomes required (`minItems: 1`, Amazon error `99022`).
3. Dependent `<dataValidation type="list">` `INDIRECT(...)` cascades: context-specific
   allowed enum sets in `Dropdown Lists` (e.g. `size_system + gender + age + size_class`
   -> valid `apparel_size#1.size` subset, catching Amazon error `90004205`).
"""

from __future__ import annotations

import bisect
import math
import operator
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from amazon_catalog.ooxml import NS, col_ref_to_index, read_sheet_rows, read_xml

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET
    import zipfile

    from amazon_catalog.ooxml import SheetEntry

_IF_MIN_ARITY = 2
_IF_MAX_ARITY = 3
_COUNTIF_ARITY = 2
_COND_LIST_FIRST_DATA_ROW = 2
_MAX_PARSE_DEPTH = 64

_NUM_OPS = {
    "=": operator.eq,
    "<>": operator.ne,
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
}

# ---------------------------------------------------------------------------
# Minimal recursive-descent Excel boolean expression AST & evaluator
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<STRING>"(?:[^"]|"")*")
      | (?P<SHEET_CELL>(?:'(?:[^']|'')+'|[A-Za-z0-9_\u00C0-\u024F]+)!(\$?[A-Z]+\$?\d+))
      | (?P<OP><>|<=|>=|=|<|>)
      | (?P<PUNCT>[(),])
      | (?P<NUMBER>\d+(?:\.\d+)?)
      | (?P<IDENT>[A-Za-z_][A-Za-z0-9_.]*)
    )
    """,
    re.VERBOSE,
)


def _unquote_sheet_name(raw_sheet: str) -> str:
    s = raw_sheet.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":  # ruff: ignore[magic-value-comparison]
        return s[1:-1].replace("''", "'")
    return s


@dataclass(frozen=True)
class _Tok:
    kind: str
    value: str


def _tokenize_excel(formula: str, *, data_sheet_name: str) -> list[_Tok] | None:
    text = formula.lstrip()
    text = text.removeprefix("=")
    expected_sheet = data_sheet_name.strip().lower()
    tokens: list[_Tok] = []
    pos = 0
    n = len(text)
    while pos < n:
        if text[pos].isspace():
            pos += 1
            continue
        m = _TOKEN_RE.match(text, pos)
        if m is None or m.lastgroup is None:
            return None
        kind = m.lastgroup
        if kind == "SHEET_CELL":
            full = m.group("SHEET_CELL")
            sheet_part, cell_part = full.rsplit("!", 1)
            if _unquote_sheet_name(sheet_part).strip().lower() != expected_sheet:
                return None
            val = cell_part
        else:
            val = m.group(kind)
        tokens.append(_Tok(kind, val))
        pos = m.end()
    return tokens


class _Expr:
    """Base AST node for an Excel formula expression."""


@dataclass(frozen=True)
class _Lit(_Expr):
    value: str | float | bool


@dataclass(frozen=True)
class _CellRef(_Expr):
    col_index: int


@dataclass(frozen=True)
class _Ident(_Expr):
    name: str


@dataclass(frozen=True)
class _BinOp(_Expr):
    op: str
    left: _Expr
    right: _Expr


@dataclass(frozen=True)
class _Call(_Expr):
    name: str
    args: tuple[_Expr, ...]


class _ExcelParser:
    def __init__(self, tokens: list[_Tok]) -> None:
        self._toks = tokens
        self._pos = 0
        self._depth = 0

    def _peek(self) -> _Tok | None:
        return self._toks[self._pos] if self._pos < len(self._toks) else None

    def _next(self) -> _Tok:
        tok = self._toks[self._pos]
        self._pos += 1
        return tok

    def _expect_punct(self, char: str) -> None:
        tok = self._peek()
        if tok is None or tok.kind != "PUNCT" or tok.value != char:
            msg = f"Expected {char!r}"
            raise ValueError(msg)
        self._next()

    def parse(self) -> _Expr | None:
        try:
            expr = self._parse_cmp()
        except ValueError:
            return None
        return expr if self._pos == len(self._toks) else None

    def _parse_cmp(self) -> _Expr:
        self._depth += 1
        if self._depth > _MAX_PARSE_DEPTH:
            msg = "Maximum Excel formula nesting depth exceeded"
            raise ValueError(msg)
        try:
            left = self._parse_atom()
            tok = self._peek()
            if tok is not None and tok.kind == "OP":
                op = self._next().value
                return _BinOp(op, left, self._parse_atom())
            return left
        finally:
            self._depth -= 1

    def _parse_ident_or_call(self, raw_name: str) -> _Expr:
        up = raw_name.upper()
        nxt = self._peek()
        if nxt is not None and nxt.kind == "PUNCT" and nxt.value == "(":
            self._next()
            args: list[_Expr] = []
            if not ((p := self._peek()) is not None and p.kind == "PUNCT" and p.value == ")"):
                while True:
                    args.append(self._parse_cmp())
                    sep = self._peek()
                    if sep is not None and sep.kind == "PUNCT" and sep.value == ",":
                        self._next()
                        continue
                    break
            self._expect_punct(")")
            return _Call(up, tuple(args))
        if up == "TRUE":
            return _Lit(value=True)
        if up == "FALSE":
            return _Lit(value=False)
        return _Ident(raw_name)

    def _parse_atom(self) -> _Expr:
        tok = self._peek()
        if tok is None:
            msg = "Unexpected end of formula"
            raise ValueError(msg)
        if tok.kind == "PUNCT" and tok.value == "(":
            self._next()
            inner = self._parse_cmp()
            self._expect_punct(")")
            return inner
        self._next()
        if tok.kind == "STRING":
            return _Lit(value=tok.value[1:-1].replace('""', '"'))
        if tok.kind == "NUMBER":
            return _Lit(value=float(tok.value))
        if tok.kind == "SHEET_CELL":
            return _CellRef(col_ref_to_index(tok.value.lstrip("$")))
        if tok.kind == "IDENT":
            return self._parse_ident_or_call(tok.value)
        msg = f"Unexpected token {tok}"
        raise ValueError(msg)


def _parse_excel_formula(formula: str, *, data_sheet_name: str) -> _Expr | None:
    toks = _tokenize_excel(formula, data_sheet_name=data_sheet_name) if formula else None
    if toks is None or not toks:
        return None
    return _ExcelParser(toks).parse()


def _collect_cell_cols(expr: _Expr, out: set[int]) -> None:
    if isinstance(expr, _CellRef):
        out.add(expr.col_index)
    elif isinstance(expr, _BinOp):
        _collect_cell_cols(expr.left, out)
        _collect_cell_cols(expr.right, out)
    elif isinstance(expr, _Call):
        for a in expr.args:
            _collect_cell_cols(a, out)


def _to_bool(*, val: str | float | bool | None) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return None


def _coerce_numeric(*, val: str | float | bool) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    s = val.strip()
    if not s:
        return None
    try:
        fval = float(s)
    except ValueError:
        return None
    return fval if math.isfinite(fval) else None


def _eval_binop(
    op: str,
    *,
    lv: str | float | bool,
    rv: str | float | bool,
) -> bool | None:
    res: bool | None = None
    if isinstance(lv, bool) and isinstance(rv, bool):
        if op in {"=", "<>"}:
            res = (lv is rv) if op == "=" else (lv is not rv)
    elif isinstance(lv, str) and isinstance(rv, str):
        if op in {"=", "<>"}:
            eq = lv.lower() == rv.lower()
            res = eq if op == "=" else (not eq)
    elif not isinstance(lv, bool) and not isinstance(rv, bool):
        lnum = _coerce_numeric(val=lv)
        rnum = _coerce_numeric(val=rv)
        fn = _NUM_OPS.get(op)
        if lnum is not None and rnum is not None and fn is not None:
            res = bool(fn(lnum, rnum))
    return res


def _eval_and(
    args: tuple[_Expr, ...],
    cells: dict[int, str],
    cond_lists: dict[str, frozenset[str]],
) -> bool | None:
    if not args:
        return None
    saw_unknown = False
    for a in args:
        b = _to_bool(val=_eval_expr(a, cells, cond_lists))
        if b is False:
            return False
        if b is None:
            saw_unknown = True
    return None if saw_unknown else True


def _eval_or(
    args: tuple[_Expr, ...],
    cells: dict[int, str],
    cond_lists: dict[str, frozenset[str]],
) -> bool | None:
    if not args:
        return None
    saw_unknown = False
    for a in args:
        b = _to_bool(val=_eval_expr(a, cells, cond_lists))
        if b is True:
            return True
        if b is None:
            saw_unknown = True
    return None if saw_unknown else False


def _eval_countif(
    args: tuple[_Expr, ...],
    cells: dict[int, str],
    cond_lists: dict[str, frozenset[str]],
) -> float | None:
    if len(args) != _COUNTIF_ARITY or not isinstance(args[0], _Ident):
        return None
    list_name = args[0].name
    target = _eval_expr(args[1], cells, cond_lists)
    if target is None:
        return None
    allowed = cond_lists.get(list_name.upper())
    if allowed is None:
        return None
    return 1.0 if str(target).strip().lower() in allowed else 0.0


def _eval_call(
    name: str,
    args: tuple[_Expr, ...],
    cells: dict[int, str],
    cond_lists: dict[str, frozenset[str]],
) -> str | float | bool | None:
    res: str | float | bool | None = None
    if name == "AND":
        res = _eval_and(args, cells, cond_lists)
    elif name == "OR":
        res = _eval_or(args, cells, cond_lists)
    elif name == "COUNTIF":
        res = _eval_countif(args, cells, cond_lists)
    elif name == "NOT" and len(args) == 1:
        b = _to_bool(val=_eval_expr(args[0], cells, cond_lists))
        res = None if b is None else (not b)
    elif name == "ISBLANK" and len(args) == 1:
        v = _eval_expr(args[0], cells, cond_lists)
        res = None if v is None else (not v if isinstance(v, str) else False)
    elif name == "LEN" and len(args) == 1:
        v = _eval_expr(args[0], cells, cond_lists)
        res = None if v is None else float(len(str(v)))
    elif name == "IF" and _IF_MIN_ARITY <= len(args) <= _IF_MAX_ARITY:
        b = _to_bool(val=_eval_expr(args[0], cells, cond_lists))
        if b is True:
            res = _eval_expr(args[1], cells, cond_lists)
        elif b is False:
            res = _eval_expr(args[2], cells, cond_lists) if len(args) == _IF_MAX_ARITY else False
    return res


def _eval_expr(
    expr: _Expr,
    cells: dict[int, str],
    cond_lists: dict[str, frozenset[str]],
) -> str | float | bool | None:
    result: str | float | bool | None = None
    if isinstance(expr, _Lit):
        result = expr.value
    elif isinstance(expr, _CellRef):
        result = cells.get(expr.col_index, "")
    elif isinstance(expr, _BinOp):
        lv = _eval_expr(expr.left, cells, cond_lists)
        rv = _eval_expr(expr.right, cells, cond_lists)
        if lv is not None and rv is not None:
            result = _eval_binop(expr.op, lv=lv, rv=rv)
    elif isinstance(expr, _Call):
        result = _eval_call(expr.name, expr.args, cells, cond_lists)
    return result


# ---------------------------------------------------------------------------
# Dependent DataValidation (INDIRECT + VLOOKUP cascade) parser
# ---------------------------------------------------------------------------

_STRING_LIT_RE = re.compile(r'"(?:[^"]|"")*"')
_VLOOKUP_RE = re.compile(r"VLOOKUP\(\s*\$?([A-Z]+)\$?\d+\s*,[^)]+\)", re.IGNORECASE)
_PT_PREFIX_RE = re.compile(
    r'IF\(\s*ISNUMBER\(\s*VALUE\(\s*LEFT\(\s*\$?([A-Z]+)\$?\d+\s*,\s*1\s*\)\s*\)\s*\)\s*,'
    r'\s*"_"\s*,\s*""\s*\)',
    re.IGNORECASE,
)
_PT_SUBST_RE = re.compile(
    r'SUBSTITUTE\(\s*SUBSTITUTE\(\s*\$?([A-Z]+)\$?\d+\s*,\s*"-"\s*,\s*"_"\s*\)\s*,'
    r'\s*" "\s*,\s*""\s*\)',
    re.IGNORECASE,
)
_SHEET_RANGE_RE = re.compile(
    r"^\s*=?('(?:[^']|'')+'|[^!]+)!\$?([A-Z]+)\$?(\d+)(?::\$?([A-Z]+)\$?(\d+))?\s*$"
)
_SQREF_TOKEN_RE = re.compile(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$")
_RULE_NAME_RE = re.compile(r"\b((?:for_maxf|req_tog)[A-Za-z0-9_.]+)", re.IGNORECASE)
_PT_LIST_GUARD_RE = re.compile(r"\b(PTList\d+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class _ConcatPart:
    kind: str  # "lit" | "vlookup" | "pt_prefix" | "pt_subst"
    value: str = ""
    col_index: int = 0


def _extract_indirect_args(formula: str) -> list[str]:
    """Extract unique `INDIRECT(<arg>)` argument substrings in left-to-right order."""
    out: list[str] = []
    seen: set[str] = set()
    up = formula.upper()
    pos = 0
    while True:
        idx = up.find("INDIRECT(", pos)
        if idx == -1:
            break
        start = idx + len("INDIRECT(")
        depth = 1
        in_str = False
        i = start
        while i < len(formula) and depth > 0:
            ch = formula[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            i += 1
        if depth == 0:
            arg = formula[start : i - 1].strip()
            if arg and arg not in seen:
                seen.add(arg)
                out.append(arg)
        pos = i
    return out


def _split_top_level_amp(expr: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str = False
    for ch in expr:
        if ch == '"':
            in_str = not in_str
            buf.append(ch)
        elif not in_str and ch == "(":
            depth += 1
            buf.append(ch)
        elif not in_str and ch == ")":
            depth -= 1
            buf.append(ch)
        elif not in_str and depth == 0 and ch == "&":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


def _parse_indirect_candidate(expr: str) -> tuple[_ConcatPart, ...] | None:
    parts: list[_ConcatPart] = []
    for raw in _split_top_level_amp(expr):
        if _STRING_LIT_RE.fullmatch(raw) is not None:
            parts.append(_ConcatPart("lit", value=raw[1:-1].replace('""', '"')))
        elif (m := _VLOOKUP_RE.fullmatch(raw)) is not None:
            parts.append(_ConcatPart("vlookup", col_index=col_ref_to_index(m.group(1))))
        elif (m := _PT_PREFIX_RE.fullmatch(raw)) is not None:
            parts.append(_ConcatPart("pt_prefix", col_index=col_ref_to_index(m.group(1))))
        elif (m := _PT_SUBST_RE.fullmatch(raw)) is not None:
            parts.append(_ConcatPart("pt_subst", col_index=col_ref_to_index(m.group(1))))
        else:
            return None
    return tuple(parts) if parts else None


def _eval_candidate_name(
    candidate: tuple[_ConcatPart, ...],
    cells: dict[int, str],
    token_map: dict[str, str],
) -> str | None:
    pieces: list[str] = []
    for part in candidate:
        if part.kind == "lit":
            pieces.append(part.value)
        elif part.kind == "pt_prefix":
            val = cells.get(part.col_index, "")
            pieces.append("_" if val and val[0].isascii() and val[0].isdigit() else "")
        elif part.kind == "pt_subst":
            val = cells.get(part.col_index, "")
            if not val:
                return None
            pieces.append(val.replace("-", "_").replace(" ", ""))
        elif part.kind == "vlookup":
            val = cells.get(part.col_index, "").strip().lower()
            tok = token_map.get(val) if val else None
            if tok is None:
                return None
            pieces.append(tok)
    return "".join(pieces).lower()


# ---------------------------------------------------------------------------
# Public frozen rule structures attached to TemplateSchema
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConditionalFieldRule:
    """Single parsed `for_maxf*` or `req_tog*` rule bound to a template column."""

    col_index: int
    rule_name: str
    expr: _Expr
    referenced_cols: frozenset[int]

    def evaluate(
        self,
        cells: dict[int, str],
        condition_lists: dict[str, frozenset[str]],
    ) -> bool | None:
        """Evaluate this conditional rule against a row's localized cell strings."""
        res = _eval_expr(self.expr, cells, condition_lists)
        return bool(res) if isinstance(res, bool) else None


@dataclass(frozen=True)
class DependentDropdownRule:
    """Context-dependent `<dataValidation>` dropdown cascade for one template column."""

    col_index: int
    candidates: tuple[tuple[_ConcatPart, ...], ...]

    def resolve_allowed(
        self,
        cells: dict[int, str],
        token_map: dict[str, str],
        dropdown_ranges: dict[str, tuple[str, ...]],
    ) -> tuple[str, ...] | None:
        """Resolve the first matching dependent dropdown range for the given row."""
        for candidate in self.candidates:
            range_name = _eval_candidate_name(candidate, cells, token_map)
            if range_name is None:
                continue
            allowed = dropdown_ranges.get(range_name)
            if allowed is not None and len(allowed) > 0:
                return allowed
        return None


@dataclass(frozen=True)
class TemplateConditionalRules:
    """Parsed conditional rules embedded inside an Amazon `feedType=256` `.xlsm` template."""

    condition_lists: dict[str, frozenset[str]] = field(default_factory=dict)
    dropdown_token_map: dict[str, str] = field(default_factory=dict)
    dropdown_ranges: dict[str, tuple[str, ...]] = field(default_factory=dict)
    forbidden_rules: tuple[ConditionalFieldRule, ...] = ()
    required_together_rules: tuple[ConditionalFieldRule, ...] = ()
    dependent_dropdowns: dict[int, DependentDropdownRule] = field(default_factory=dict)


def _extract_sheet_range(
    ref: str,
    expected_sheet: str,
) -> tuple[int, int, int, int] | None:
    """Extract `(c_lo, c_hi, r_lo, r_hi)` if `ref` targets `expected_sheet`."""
    m = _SHEET_RANGE_RE.match(ref)
    if m is None:
        return None
    if _unquote_sheet_name(m.group(1)).strip().lower() != expected_sheet.strip().lower():
        return None
    c1 = col_ref_to_index(m.group(2))
    r1 = int(m.group(3))
    c2 = col_ref_to_index(m.group(4)) if m.group(4) else c1
    r2 = int(m.group(5)) if m.group(5) else r1
    return min(c1, c2), max(c1, c2), min(r1, r2), max(r1, r2)


def _slice_sheet_values(
    rows: dict[int, dict[int, str]],
    sorted_row_nums: list[int],
    bounds: tuple[int, int, int, int],
) -> list[str]:
    c_lo, c_hi, r_lo, r_hi = bounds
    lo_idx = bisect.bisect_left(sorted_row_nums, r_lo)
    hi_idx = bisect.bisect_right(sorted_row_nums, r_hi)
    out: list[str] = []
    for rn in sorted_row_nums[lo_idx:hi_idx]:
        rd = rows[rn]
        if c_lo == c_hi:
            val = rd.get(c_lo, "").strip()
            if val:
                out.append(val)
        else:
            for ci in sorted(rd):
                if c_lo <= ci <= c_hi:
                    val = rd[ci].strip()
                    if val:
                        out.append(val)
    return out


def _collect_header_condition_lists(
    rows: dict[int, dict[int, str]],
    existing: set[str],
) -> dict[str, frozenset[str]]:
    missing_cols = {
        col_idx: clean_name
        for col_idx, raw_name in rows.get(1, {}).items()
        if (clean_name := raw_name.strip().upper()) and clean_name not in existing
    }
    if not missing_cols:
        return {}
    buckets: dict[int, set[str]] = {col_idx: set() for col_idx in missing_cols}
    for rn, rd in rows.items():
        if rn < _COND_LIST_FIRST_DATA_ROW:
            continue
        for col_idx, raw_val in rd.items():
            if col_idx in buckets and (val := raw_val.strip().lower()):
                buckets[col_idx].add(val)
    return {clean_name: frozenset(buckets[col_idx]) for col_idx, clean_name in missing_cols.items()}


def _read_condition_lists(
    zf: zipfile.ZipFile,
    sheets: list[SheetEntry],
    sst: list[str],
    defined_names: dict[str, str],
) -> dict[str, frozenset[str]]:
    cl_sh = next((s for s in sheets if s.name.strip().lower() == "conditions list"), None)
    if cl_sh is None:
        return {}
    rows = read_sheet_rows(zf, cl_sh.zip_path, shared_strings=sst)
    sorted_row_nums = sorted(rows)

    out: dict[str, frozenset[str]] = {}
    for name_low, ref in defined_names.items():
        bounds = _extract_sheet_range(ref, cl_sh.name)
        if bounds is not None:
            vals = _slice_sheet_values(rows, sorted_row_nums, bounds)
            out[name_low.upper()] = frozenset(v.lower() for v in vals)

    out.update(_collect_header_condition_lists(rows, set(out)))
    return out


def _read_dropdown_data(
    zf: zipfile.ZipFile,
    sheets: list[SheetEntry],
    sst: list[str],
    defined_names: dict[str, str],
) -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    dd_sh = next((s for s in sheets if s.name.strip().lower() == "dropdown lists"), None)
    if dd_sh is None:
        return {}, {}
    rows = read_sheet_rows(zf, dd_sh.zip_path, shared_strings=sst)
    sorted_row_nums = sorted(rows)

    token_map: dict[str, str] = {}
    for rn in sorted_row_nums:
        rd = rows[rn]
        k = rd.get(1, "").strip().lower()
        v = rd.get(2, "").strip()
        if k and v:
            token_map.setdefault(k, v)

    ranges: dict[str, tuple[str, ...]] = {}
    for name_low, ref in defined_names.items():
        bounds = _extract_sheet_range(ref, dd_sh.name)
        if bounds is None:
            continue
        vals = tuple(_slice_sheet_values(rows, sorted_row_nums, bounds))
        if vals:
            ranges[name_low] = vals
    return token_map, ranges


def _data_sqref_columns(sqref: str, data_row: int) -> list[int]:
    cols: list[int] = []
    seen: set[int] = set()
    for token in sqref.split():
        m = _SQREF_TOKEN_RE.fullmatch(token.strip())
        if m is None:
            continue
        c1 = m.group(1)
        r1 = int(m.group(2))
        c2 = m.group(3) or c1
        r2 = int(m.group(4)) if m.group(4) else r1
        if c1 != c2 or not (min(r1, r2) <= data_row <= max(r1, r2)):
            continue
        col_idx = col_ref_to_index(c1)
        if col_idx > 0 and col_idx not in seen:
            seen.add(col_idx)
            cols.append(col_idx)
    return cols


def _walk_cf_formula(
    expr: _Expr,
    active_guard: str | None,
    out: list[tuple[str | None, str]],
) -> None:
    if isinstance(expr, _Ident):
        if _RULE_NAME_RE.fullmatch(expr.name):
            out.append((active_guard, expr.name))
        return
    if isinstance(expr, _BinOp):
        _walk_cf_formula(expr.left, active_guard, out)
        _walk_cf_formula(expr.right, active_guard, out)
        return
    if isinstance(expr, _Call):
        if (
            expr.name == "IF"
            and len(expr.args) >= _IF_MIN_ARITY
            and isinstance(expr.args[0], _Ident)
            and _PT_LIST_GUARD_RE.fullmatch(expr.args[0].name)
        ):
            _walk_cf_formula(expr.args[1], expr.args[0].name, out)
            if len(expr.args) == _IF_MAX_ARITY:
                _walk_cf_formula(expr.args[2], active_guard, out)
            return
        for arg in expr.args:
            _walk_cf_formula(arg, active_guard, out)


def _extract_cf_guarded_rules(
    cf_formula: str,
    *,
    data_sheet_name: str,
) -> list[tuple[str | None, str]]:
    """Pair each `for_maxf*`/`req_tog*` rule in a `<cfRule><formula>` with its `PTListN` guard."""
    parsed = _parse_excel_formula(cf_formula, data_sheet_name=data_sheet_name)
    if parsed is not None:
        out: list[tuple[str | None, str]] = []
        _walk_cf_formula(parsed, None, out)
        return out

    # Fallback if cf_formula contains an operator outside our subset: fail closed when multiple
    # distinct PTListN guards appear without a unique per-rule match.
    pt_guards = {m.group(1).lower(): m.group(1) for m in _PT_LIST_GUARD_RE.finditer(cf_formula)}
    if len(pt_guards) > 1:
        return []
    single_guard = next(iter(pt_guards.values()), None)
    return [(single_guard, m.group(1)) for m in _RULE_NAME_RE.finditer(cf_formula)]


def _resolve_pt_expr(
    pt_name: str | None,
    defined_names: dict[str, str],
    *,
    data_sheet_name: str,
    cache: dict[str, _Expr | None],
) -> tuple[bool, _Expr | None]:
    """Return `(ok, pt_expr)` for an optional `PTListN` guard name (fail-closed if unresolvable)."""
    if pt_name is None:
        return True, None
    pt_key = pt_name.lower()
    if pt_key not in cache:
        raw_pt = defined_names.get(pt_key, "")
        cache[pt_key] = (
            _parse_excel_formula(raw_pt, data_sheet_name=data_sheet_name) if raw_pt else None
        )
    pt_expr = cache[pt_key]
    return (pt_expr is not None), pt_expr


def _build_cf_rule_expr(
    rkey: str,
    defined_names: dict[str, str],
    pt_expr: _Expr | None,
    *,
    data_sheet_name: str,
) -> tuple[_Expr, frozenset[int]] | None:
    expr = _parse_excel_formula(defined_names.get(rkey, ""), data_sheet_name=data_sheet_name)
    if expr is None:
        return None
    guarded = _Call("AND", (pt_expr, expr)) if pt_expr is not None else expr
    ref_cols: set[int] = set()
    _collect_cell_cols(guarded, ref_cols)
    return guarded, frozenset(ref_cols)


def _parse_cf_rules(
    sh_xml: ET.Element,
    defined_names: dict[str, str],
    *,
    data_row: int,
    data_sheet_name: str,
) -> tuple[tuple[ConditionalFieldRule, ...], tuple[ConditionalFieldRule, ...]]:
    forbidden: list[ConditionalFieldRule] = []
    req_tog: list[ConditionalFieldRule] = []
    seen: set[tuple[int, str]] = set()
    pt_cache: dict[str, _Expr | None] = {}

    for cf in sh_xml.findall(".//m:conditionalFormatting", NS):
        col_indices = _data_sqref_columns(cf.attrib.get("sqref", ""), data_row)
        if not col_indices:
            continue
        for f_el in cf.findall(".//m:formula", NS):
            cf_formula = f_el.text or ""
            for pt_name, rname in _extract_cf_guarded_rules(
                cf_formula, data_sheet_name=data_sheet_name
            ):
                pt_ok, pt_expr = _resolve_pt_expr(
                    pt_name, defined_names, data_sheet_name=data_sheet_name, cache=pt_cache
                )
                if not pt_ok:
                    continue
                rkey = rname.lower()
                built = _build_cf_rule_expr(
                    rkey, defined_names, pt_expr, data_sheet_name=data_sheet_name
                )
                if built is None:
                    continue
                guarded, ref_cols = built
                target = forbidden if rkey.startswith("for_maxf") else req_tog
                for col_idx in col_indices:
                    if (col_idx, rkey) not in seen:
                        seen.add((col_idx, rkey))
                        target.append(ConditionalFieldRule(col_idx, rname, guarded, ref_cols))
    return tuple(forbidden), tuple(req_tog)


def _parse_dependent_dropdowns(
    sh_xml: ET.Element,
    data_row: int,
) -> dict[int, DependentDropdownRule]:
    dep_dropdowns: dict[int, DependentDropdownRule] = {}
    for dv in sh_xml.findall(".//m:dataValidation", NS):
        if dv.attrib.get("type") != "list" or dv.attrib.get("showErrorMessage") != "1":
            continue
        col_indices = _data_sqref_columns(dv.attrib.get("sqref", ""), data_row)
        if not col_indices:
            continue
        f1 = dv.find("m:formula1", NS)
        if f1 is None or f1.text is None or "INDIRECT(" not in f1.text.upper():
            continue
        raw_args = _extract_indirect_args(f1.text)
        if not raw_args:
            continue
        cands: list[tuple[_ConcatPart, ...]] = []
        all_parsed = True
        for arg in raw_args:
            parsed = _parse_indirect_candidate(arg)
            if parsed is None:
                all_parsed = False
                break
            cands.append(parsed)
        if all_parsed and cands:
            cand_tuple = tuple(cands)
            for col_idx in col_indices:
                dep_dropdowns[col_idx] = DependentDropdownRule(
                    col_index=col_idx,
                    candidates=cand_tuple,
                )
    return dep_dropdowns


def load_conditional_rules(
    zf: zipfile.ZipFile,
    sheets: list[SheetEntry],
    data_sheet: SheetEntry,
    sst: list[str],
    *,
    data_row: int,
    wb_xml: ET.Element | None = None,
    sh_xml: ET.Element | None = None,
) -> TemplateConditionalRules:
    """Parse conditional formatting (`for_maxf*`, `req_tog*`) and dependent dropdowns."""
    wb_root = read_xml(zf, "xl/workbook.xml") if wb_xml is None else wb_xml
    defined_names: dict[str, str] = {
        dn.attrib["name"].strip().lower(): (dn.text or "").strip()
        for dn in wb_root.findall(".//m:definedName", NS)
        if "name" in dn.attrib and dn.attrib["name"].strip()
    }
    if not defined_names:
        return TemplateConditionalRules()

    cond_lists = _read_condition_lists(zf, sheets, sst, defined_names)
    token_map, dd_ranges = _read_dropdown_data(zf, sheets, sst, defined_names)
    sh_root = read_xml(zf, data_sheet.zip_path) if sh_xml is None else sh_xml
    forbidden, req_tog = _parse_cf_rules(
        sh_root,
        defined_names,
        data_row=data_row,
        data_sheet_name=data_sheet.name,
    )
    dep_dropdowns = _parse_dependent_dropdowns(sh_root, data_row)

    return TemplateConditionalRules(
        condition_lists=cond_lists,
        dropdown_token_map=token_map,
        dropdown_ranges=dd_ranges,
        forbidden_rules=forbidden,
        required_together_rules=req_tog,
        dependent_dropdowns=dep_dropdowns,
    )
