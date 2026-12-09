"""Pure Cloudflare D1 SQL query extraction, interpolation classification, and reconciliation.

Extracts D1 queries from production JS/TS ASTs (``env.<BINDING>.prepare(...)``,
``.exec(...)``, and ``.batch([...])``, including ``c.env``, ``context.env``, ``this.env``,
destructured bindings, local aliases such as ``const db = env.DB``, and ``D1Database``-typed
parameters/fields). Never runs on test files.

Soundness and precision principles:
- Anything the extractor cannot prove safe is ``unverified_helper`` or ``sql_resolved = False``
  and is NEVER counted as safe.
- Interpolated expressions are replaced with indexed placeholders (``${0}``, ``${1}``, ...)
  in ``sql_text`` and classified individually as ``identifier_helper``, ``fixed_column_list``,
  ``constant``, ``unverified_helper``, or ``raw_variable``.
- Local helpers are classified ONLY from their AST body (never by function name). Imported or
  member helpers receive ``unverified_helper`` and set ``is_injectable = True``.
- ``is_injectable`` is ``True`` when any interpolated part is ``raw_variable`` or
  ``unverified_helper``.
- ``sql_resolved`` is ``False`` when the SQL text cannot be statically resolved (e.g., a
  function parameter ``sql`` or an opaque imported builder call). Unresolved queries are never
  counted as safe and are surfaced via the ``unresolved`` filter and ``unresolved_queries``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gristle.models import ParsedD1Query
from gristle.parsers.binding_uses import resolve_worker_scope
from gristle.parsers.platforms import normalize_path

if TYPE_CHECKING:
    from collections.abc import Callable

    from tree_sitter import Node

    from gristle.models import ParsedClass, ParsedFile, ParsedFunction
    from gristle.parsers.binding_uses import ReconciledBinding, ReconciledWorkerConfig

_TYPE_WRAPPER_NODES: frozenset[str] = frozenset(
    {
        "parenthesized_expression",
        "non_null_expression",
        "as_expression",
        "satisfies_expression",
        "type_assertion",
    }
)
_FUNC_SCOPE_NODES: frozenset[str] = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "function",
        "arrow_function",
        "method_definition",
    }
)
_LOOP_STATEMENT_NODES: frozenset[str] = frozenset(
    {
        "for_statement",
        "for_in_statement",
        "while_statement",
        "do_statement",
    }
)
_ARRAY_LOOP_METHODS: frozenset[str] = frozenset(
    {
        "map",
        "forEach",
        "flatMap",
        "reduce",
        "reduceRight",
        "filter",
        "some",
        "every",
    }
)
_NON_WORKER_ENV_OWNERS: frozenset[str] = frozenset({"process", "Deno", "Bun"})
_D1_TERMINAL_METHODS: frozenset[str] = frozenset({"all", "first", "run", "raw"})

# Interpolation kinds that mark a resolved query injectable (never safe).
_UNSAFE_INTERP_KINDS: frozenset[str] = frozenset({"raw_variable", "unverified_helper"})

# Read-only collection methods that do NOT mutate an array/Set/Map.
# Note: `.concat()` is intentionally excluded — any `.concat()` on a tracked array makes it raw.
_SAFE_READONLY_COLLECTION_METHODS: frozenset[str] = frozenset(
    {
        "join",
        "map",
        "filter",
        "includes",
        "has",
        "get",
        "indexOf",
        "lastIndexOf",
        "some",
        "every",
        "find",
        "findIndex",
        "slice",
        "flatMap",
        "reduce",
        "reduceRight",
        "forEach",
        "entries",
        "keys",
        "values",
        "at",
    }
)

# Built-in functions that inspect a collection without mutating it.
_SAFE_READONLY_CALLEES: frozenset[str] = frozenset(
    {
        "Array.isArray",
        "Array.from",
        "Object.keys",
        "Object.values",
        "Object.entries",
        "Object.freeze",
        "Object.hasOwn",
        "console.log",
        "console.debug",
        "console.info",
        "console.warn",
        "console.error",
    }
)

# Constant names / shapes indicating a fixed SQL column/clause list (only applied to
# ALREADY-PROVEN scalar string literals — never used to mark dynamic expressions safe).
_COL_LIST_NAME_RE = re.compile(
    r"(?:^|_)(?:COLS?|COLUMNS?|FIELDS?|SELECT(?:_COLS)?|CLAUSES?|CONDITIONS?|FILTERS?|SET(?:S|_CLAUSE)?|WHERE(?:_CLAUSE)?|ORDER(?:_BY)?|SORT|PLACEHOLDERS?)(?:$|_)",
    re.IGNORECASE,
)
_COMMA_IDENT_LIST_RE = re.compile(
    r"""^\s*(?:["`]?[A-Za-z_][\w.]*["`]?(?:\s+AS\s+["`]?[A-Za-z_]\w*["`]?)?\s*,\s*)+["`]?[A-Za-z_][\w.]*["`]?(?:\s+AS\s+["`]?[A-Za-z_]\w*["`]?)?\s*$""",
    re.IGNORECASE,
)
_PURE_PLACEHOLDERS_RE = re.compile(r"^\s*\?(?:\s*,\s*\?)*\s*$")

# SQLite aggregate functions (for excluding aggregate-only SELECTs from `unbounded_selects`).
_SQLITE_AGG_NAMES: frozenset[str] = frozenset(
    {
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "total",
        "group_concat",
        "json_group_array",
        "json_group_object",
    }
)
_AGG_WRAPPER_NAMES: frozenset[str] = frozenset({"coalesce", "ifnull", "cast"})

# SQL keywords that can never be physical table names.
_SQL_KEYWORDS: frozenset[str] = frozenset(
    {
        "select",
        "from",
        "where",
        "join",
        "inner",
        "left",
        "right",
        "outer",
        "cross",
        "natural",
        "on",
        "using",
        "set",
        "values",
        "into",
        "as",
        "and",
        "or",
        "not",
        "in",
        "is",
        "null",
        "group",
        "order",
        "by",
        "limit",
        "offset",
        "having",
        "union",
        "except",
        "intersect",
        "returning",
        "conflict",
        "do",
        "nothing",
        "update",
        "delete",
        "insert",
        "replace",
        "abort",
        "fail",
        "ignore",
        "rollback",
        "only",
        "lateral",
        "unnest",
        "dual",
    }
)

_MAX_SQL_LEN = 1000
_MAX_EXPR_LEN = 120
_MAX_INDIRECTION_DEPTH = 6


@dataclass(slots=True)
class ReconciledD1Query:
    """A Cloudflare D1 query reconciled with its ``WorkerConfig``, caller node, and D1 ``Binding``."""

    id: str
    scope: str
    config_file_path: str
    file_path: str
    line: int
    caller_qualified_name: str
    caller_node_id: str  # "func::..." or "file::..."
    binding_name: str
    binding_node_id: str  # "binding::..." or ""
    method: str  # prepare | exec
    terminal_method: str  # all | first | run | raw | batch | exec | ""
    in_batch: bool
    sql_text: str
    sql_resolved: bool
    operation: str  # select | insert | update | delete | other
    tables_read: list[str]
    tables_written: list[str]
    interpolates: bool
    interpolation_kinds: list[str]
    interpolation_exprs: list[str]
    is_injectable: bool
    has_bind: bool
    bind_count: int
    placeholder_count: int
    has_limit: bool
    in_loop: bool
    table_read_ids: list[str] = field(default_factory=list)
    table_write_ids: list[str] = field(default_factory=list)
    missing_tables_read: list[str] = field(default_factory=list)
    missing_tables_written: list[str] = field(default_factory=list)
    unverified_tables: list[str] = field(default_factory=list)
    unverified_tables_read: list[str] = field(default_factory=list)
    unverified_tables_written: list[str] = field(default_factory=list)
    has_unknown_table: bool = False


@dataclass(slots=True)
class ReconciledWorkerD1Queries:
    """D1 query reconciliation result for one ``WorkerConfig``."""

    worker_config_id: str
    queries: list[ReconciledD1Query] = field(default_factory=list)


# ------------------------------------------------------------------
# SQL analysis (operation, tables read/written, `?`/`?NNN` count, LIMIT, aggregates)
# ------------------------------------------------------------------


def _mask_sql_strings_and_comments(sql: str) -> str:
    """Replace SQL comments with spaces and single-quoted string contents with spaces.

    Preserves length/structure and keeps ``${0}`` interpolation placeholders outside
    single-quoted strings intact (while blanking ``'?'`` or ``'-- FROM fake'``).
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            out.append(" ")
            out.append(" ")
            i += 2
            while i < n:
                if sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    out.append(" ")
                    out.append(" ")
                    i += 2
                    break
                out.append(" ")
                i += 1
            continue
        # Single-quoted SQL string literal ('...' with '' escape)
        if ch == "'":
            out.append("'")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append(" ")
                        out.append(" ")
                        i += 2
                        continue
                    out.append("'")
                    i += 1
                    break
                out.append(" ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_ctes_and_extract_names(masked: str) -> tuple[str, set[str]]:
    """Strip leading ``WITH [RECURSIVE] ...`` CTE definitions and return ``(main_sql, cte_names)``."""
    cte_names: set[str] = set()
    m = re.match(r"^\s*WITH\b(?:\s+RECURSIVE\b)?", masked, re.IGNORECASE)
    if not m:
        return masked, cte_names

    i = m.end()
    n = len(masked)
    while i < n:
        while i < n and masked[i].isspace():
            i += 1
        name_m = re.match(r"""["`\[]?([A-Za-z_]\w*)["`\]]?""", masked[i:])
        if not name_m:
            break
        cte_names.add(name_m.group(1).lower())
        i += name_m.end()

        # Optional CTE column list: cte(a, b)
        while i < n and masked[i].isspace():
            i += 1
        if i < n and masked[i] == "(":
            depth = 1
            i += 1
            while i < n and depth > 0:
                if masked[i] == "(":
                    depth += 1
                elif masked[i] == ")":
                    depth -= 1
                i += 1

        as_m = re.match(r"\s*AS\s*(?:(?:NOT\s+)?MATERIALIZED\s*)?\(", masked[i:], re.IGNORECASE)
        if not as_m:
            break
        i += as_m.end()
        depth = 1
        while i < n and depth > 0:
            if masked[i] == "(":
                depth += 1
            elif masked[i] == ")":
                depth -= 1
            i += 1

        while i < n and masked[i].isspace():
            i += 1
        if i < n and masked[i] == ",":
            i += 1
            continue
        return masked[i:], cte_names

    return masked, cte_names


def _clean_table_token(raw: str) -> str | None:
    """Normalize a captured table token, returning ``'unknown'`` if interpolated or ``None`` if invalid."""
    tok = raw.strip()
    if not tok:
        return None
    if tok.startswith("${") or "${" in tok:
        return "unknown"
    # Strip optional schema prefix (e.g. `main.tasks` -> `tasks`)
    if "." in tok:
        tok = tok.rsplit(".", 1)[-1]
    tok = tok.strip('"`[]')
    if not tok or not re.match(r"^[A-Za-z_]\w*$", tok):
        return None
    if tok.lower() in _SQL_KEYWORDS:
        return None
    return tok


_NUMBERED_PH_RE = re.compile(r"\?(\d+)")
_BARE_PH_RE = re.compile(r"\?(?!\d)")


def _count_sql_placeholders(masked: str) -> int:
    """Count distinct SQLite numbered ``?NNN`` placeholders plus bare ``?`` placeholders."""
    numbered = {int(m.group(1)) for m in _NUMBERED_PH_RE.finditer(masked)}
    bare = len(_BARE_PH_RE.findall(masked))
    return len(numbered) + bare


_TABLE_TOKEN_PAT = r"""(?:\$\{\d+\}|["`\[]?[A-Za-z_][\w.]*["`\]]?)"""
_INSERT_RE = re.compile(
    rf"\b(?:INSERT(?:\s+OR\s+(?:ABORT|FAIL|IGNORE|REPLACE|ROLLBACK))?|REPLACE)\s+INTO\s+({_TABLE_TOKEN_PAT})",
    re.IGNORECASE,
)
_UPDATE_RE = re.compile(
    rf"\bUPDATE(?:\s+OR\s+(?:ABORT|FAIL|IGNORE|REPLACE|ROLLBACK))?\s+({_TABLE_TOKEN_PAT})",
    re.IGNORECASE,
)
_DELETE_RE = re.compile(
    rf"\bDELETE\s+FROM\s+({_TABLE_TOKEN_PAT})",
    re.IGNORECASE,
)
_FROM_RE = re.compile(
    rf"\bFROM\s+({_TABLE_TOKEN_PAT})",
    re.IGNORECASE,
)
_JOIN_RE = re.compile(
    rf"\bJOIN\s+({_TABLE_TOKEN_PAT})",
    re.IGNORECASE,
)
_LIMIT_RE = re.compile(r"\bLIMIT\b", re.IGNORECASE)
_LEADING_VERB_RE = re.compile(r"^\s*([A-Za-z]+)\b")


def analyze_d1_sql(sql_text: str) -> tuple[str, list[str], list[str], int, bool]:
    """Analyze SQL text (with ``${N}`` placeholders) and return
    ``(operation, tables_read, tables_written, placeholder_count, has_limit)``."""
    if not sql_text.strip():
        return "other", [], [], 0, False

    masked = _mask_sql_strings_and_comments(sql_text)
    placeholder_count = _count_sql_placeholders(masked)
    has_limit = bool(_LIMIT_RE.search(masked))

    main_sql, cte_names = _strip_ctes_and_extract_names(masked)
    verb_m = _LEADING_VERB_RE.match(main_sql)
    verb = verb_m.group(1).lower() if verb_m else ""
    if verb == "select":
        operation = "select"
    elif verb in ("insert", "replace"):
        operation = "insert"
    elif verb == "update":
        operation = "update"
    elif verb == "delete":
        operation = "delete"
    else:
        operation = "other"

    reads: set[str] = set()
    writes: set[str] = set()

    def record(target: set[str], raw: str) -> None:
        cleaned = _clean_table_token(raw)
        if cleaned is None:
            return
        if cleaned != "unknown" and cleaned.lower() in cte_names:
            return
        target.add(cleaned)

    # Track byte spans of `DELETE FROM <tbl>` so `_FROM_RE` does not also add the deleted
    # target table into `reads`.
    delete_from_spans: list[tuple[int, int]] = []
    for m in _DELETE_RE.finditer(masked):
        record(writes, m.group(1))
        delete_from_spans.append((m.start(), m.end()))

    for m in _INSERT_RE.finditer(masked):
        record(writes, m.group(1))

    for m in _UPDATE_RE.finditer(masked):
        # Ignore `ON CONFLICT (...) DO UPDATE SET ...` (not a table name after UPDATE).
        prefix = masked[max(0, m.start() - 12) : m.start()]
        if re.search(r"\bDO\s+$", prefix, re.IGNORECASE):
            continue
        record(writes, m.group(1))

    for m in _FROM_RE.finditer(masked):
        if any(s <= m.start() < e for s, e in delete_from_spans):
            continue
        # Ignore `EXTRACT(x FROM col)` / `TRIM(x FROM col)` / `SUBSTRING(x FROM 1)` inside parens.
        before = masked[max(0, m.start() - 24) : m.start()]
        if re.search(r"\b(?:EXTRACT|TRIM|SUBSTRING)\s*\([^)]*$", before, re.IGNORECASE):
            continue
        record(reads, m.group(1))

    for m in _JOIN_RE.finditer(masked):
        record(reads, m.group(1))

    return operation, sorted(reads), sorted(writes), placeholder_count, has_limit


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split *text* on single-character *sep* outside parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _find_top_level_keyword(sql: str, keyword: str) -> int:
    """Return start index of top-level (paren depth 0) word *keyword* in *sql*, or ``-1``."""
    kw_len = len(keyword)
    lower = sql.lower()
    target = keyword.lower()
    depth = 0
    n = len(sql)
    for i, ch in enumerate(sql):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and lower.startswith(target, i):
            before_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
            after_idx = i + kw_len
            after_ok = after_idx >= n or not (sql[after_idx].isalnum() or sql[after_idx] == "_")
            if before_ok and after_ok:
                return i
    return -1


def _strip_select_item_alias(expr: str) -> str:
    """Remove a trailing ``AS alias`` or bare identifier alias after a closing ``)``."""
    s = expr.strip()
    # Strip trailing `AS <ident>` at top-level paren depth 0
    depth = 0
    last_close = -1
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            if depth == 0:
                last_close = i
    if last_close >= 0:
        tail = s[last_close + 1 :].strip()
        if tail and re.match(r"""^(?:AS\s+)?["`\[]?[A-Za-z_]\w*["`\]]?$""", tail, re.IGNORECASE):
            return s[: last_close + 1].strip()
    return s


_AGG_SCALAR_ARG_RE = re.compile(r"""^(?:-?\d+(?:\.\d+)?|'[^']*'|NULL|\?|\?\d+)$""", re.IGNORECASE)


def _is_aggregate_expr(expr: str) -> bool:
    """True when *expr* (already masked) is a non-window SQLite aggregate call (optionally wrapped
    in ``COALESCE`` / ``IFNULL`` / ``CAST``)."""
    # Iterative frame stack for wrapper calls like COALESCE(CAST(COUNT(*) AS INTEGER), 0).
    # Each frame is (args, next_idx, has_agg).
    frames: list[tuple[list[str], int, bool]] = []
    cur: str | None = expr
    result: bool | None = None

    while True:
        if cur is not None:
            s = _strip_select_item_alias(cur)
            if not s or re.search(r"\bOVER\s*\(", s, re.IGNORECASE):
                result = False
            else:
                m = re.match(r"^([A-Za-z_]\w*)\s*\((.*)\)$", s, re.DOTALL)
                if not m:
                    result = False
                else:
                    fname = m.group(1).lower()
                    inner = m.group(2).strip()
                    if fname in _SQLITE_AGG_NAMES:
                        result = True
                    elif fname == "cast":
                        as_idx = _find_top_level_keyword(inner, "as")
                        if as_idx > 0:
                            cur = inner[:as_idx]
                            continue
                        result = False
                    elif fname in _AGG_WRAPPER_NAMES:
                        args = _split_top_level(inner, ",")
                        if not args:
                            result = False
                        else:
                            frames.append((args, 0, False))
                            cur = None
                            result = None
                    else:
                        result = False
            if cur is not None:
                cur = None

        if result is not None:
            if not frames:
                return result
            args, idx, has_agg = frames[-1]
            if result:
                frames[-1] = (args, idx + 1, True)
            else:
                at = args[idx].strip()
                if _AGG_SCALAR_ARG_RE.match(at):
                    frames[-1] = (args, idx + 1, has_agg)
                else:
                    frames.pop()
                    result = False
                    continue
            result = None

        # Advance the active wrapper frame to the next argument.
        while frames:
            args, idx, has_agg = frames[-1]
            if idx < len(args):
                at = args[idx].strip()
                if _AGG_SCALAR_ARG_RE.match(at):
                    frames[-1] = (args, idx + 1, has_agg)
                    continue
                cur = at
                break
            frames.pop()
            result = has_agg
            break


def _is_single_aggregate_select(masked_branch: str) -> bool:
    main_sql, _ = _strip_ctes_and_extract_names(masked_branch)
    sel_m = re.match(r"^\s*SELECT\b(?:\s+(?:DISTINCT|ALL)\b)?", main_sql, re.IGNORECASE)
    if not sel_m:
        return False
    rest = main_sql[sel_m.end() :]

    # Set operations or GROUP BY can produce multiple rows.
    for kw in ("union", "intersect", "except"):
        if _find_top_level_keyword(rest, kw) >= 0:
            return False
    group_idx = _find_top_level_keyword(rest, "group")
    if group_idx >= 0 and re.match(r"^group\s+by\b", rest[group_idx:], re.IGNORECASE):
        return False

    from_idx = _find_top_level_keyword(rest, "from")
    select_list = rest[:from_idx] if from_idx >= 0 else rest
    items = [it.strip() for it in _split_top_level(select_list, ",") if it.strip()]
    if not items:
        return False
    return all(_is_aggregate_expr(item) for item in items)


def is_aggregate_only_select(sql_text: str) -> bool:
    """True when *sql_text* is a single-row aggregate-only ``SELECT`` (e.g. ``SELECT count(*) FROM tasks``)
    without ``GROUP BY``, set operations (``UNION``/``INTERSECT``/``EXCEPT``), or window functions."""
    if not sql_text.strip():
        return False
    masked = _mask_sql_strings_and_comments(sql_text)
    # Multi-branch merged SQL separated by `;` -> aggregate-only only if EVERY branch is!
    if ";" in masked:
        branches = [b.strip() for b in masked.split(";") if b.strip()]
        return bool(branches) and all(_is_single_aggregate_select(b) for b in branches)
    return _is_single_aggregate_select(masked)


# ------------------------------------------------------------------
# AST helpers for JS/TS D1 query extraction
# ------------------------------------------------------------------


def _text(node: Node | None, src: bytes) -> str:
    if node is None:
        return ""
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _strip_wrappers(node: Node | None) -> Node | None:
    cur = node
    while cur is not None and cur.type in _TYPE_WRAPPER_NODES:
        inner = cur.child_by_field_name("expression")
        if inner is None:
            named = [c for c in cur.named_children if c.type != "comment"]
            inner = named[0] if named else None
        if inner is None:
            break
        cur = inner
    return cur


def _unescape_js_string(raw: str) -> str:
    """Decode common JS backslash escapes inside string/template fragments."""
    if "\\" not in raw:
        return raw
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "t":
                out.append("\t")
            else:
                out.append(nxt)
            i += 2
            continue
        out.append(raw[i])
        i += 1
    return "".join(out)


def _string_literal_value(node: Node, src: bytes) -> str | None:
    """Return unquoted string content if *node* is a static string or expression-less template literal."""
    node = _strip_wrappers(node) or node
    if node.type == "string":
        raw = _text(node, src)
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            return _unescape_js_string(raw[1:-1])
        return _unescape_js_string(raw)
    if node.type == "template_string":
        parts: list[str] = []
        for ch in node.children:
            if ch.type == "template_substitution":
                return None
            if ch.type == "string_fragment":
                parts.append(_text(ch, src))
            elif ch.type == "escape_sequence":
                parts.append(_unescape_js_string(_text(ch, src)))
        return "".join(parts)
    return None


def _is_scalar_literal(node: Node | None, src: bytes) -> bool:
    n = _strip_wrappers(node)
    if n is None:
        return False
    if n.type in ("string", "number", "true", "false", "null"):
        return True
    if n.type == "template_string":
        return _string_literal_value(n, src) is not None
    if n.type == "unary_expression":
        arg = n.child_by_field_name("argument")
        return arg is not None and arg.type == "number"
    return False


def _type_annotation_is_d1(type_node: Node | None, src: bytes) -> bool:
    if type_node is None:
        return False
    t = _text(type_node, src)
    return bool(re.search(r"\bD1Database\b", t))


def _is_non_worker_env_owner(owner: Node | None, src: bytes) -> bool:
    owner = _strip_wrappers(owner)
    if owner is None:
        return False
    if owner.type == "meta_property":
        return True
    if owner.type == "identifier":
        return _text(owner, src) in _NON_WORKER_ENV_OWNERS
    if owner.type == "member_expression":
        prop = owner.child_by_field_name("property")
        if prop is not None and _text(prop, src) in _NON_WORKER_ENV_OWNERS:
            return True
    return _text(owner, src) == "import.meta"


def _is_env_root(node: Node | None, src: bytes, env_aliases: set[str], env_shadowed: bool) -> bool:
    cur = node
    hops = 0
    base = False
    while cur is not None:
        cur = _strip_wrappers(cur)
        if cur is None:
            base = False
            break
        if cur.type == "identifier":
            name = _text(cur, src)
            base = (name == "env" and not env_shadowed) or (name in env_aliases)
            break
        if cur.type == "member_expression":
            prop = cur.child_by_field_name("property")
            if prop is None or _text(prop, src) != "env":
                base = False
                break
            owner = cur.child_by_field_name("object")
            if owner is None or _is_non_worker_env_owner(owner, src):
                base = False
                break
            hops += 1
            cur = owner
            continue
        base = False
        break
    return (not base) if (hops % 2 == 1) else base


def _extract_binding_from_expr(
    node: Node | None,
    src: bytes,
    env_aliases: set[str],
    env_shadowed: bool,
    binding_aliases: dict[str, str],
    d1_typed_vars: set[str],
    d1_this_props: dict[str, str | None],
) -> tuple[str, bool] | None:
    """Resolve *node* to ``(binding_name, receiver_typed_d1)`` if it refers to a D1 binding/database."""
    n = _strip_wrappers(node)
    if n is None:
        return None

    # Direct `env.DB`, `c.env.DB`, `this.env.DB`, `context.env.DB`
    if n.type == "member_expression":
        obj = n.child_by_field_name("object")
        prop = n.child_by_field_name("property")
        if obj is not None and prop is not None:
            prop_name = _text(prop, src)
            if _is_env_root(obj, src, env_aliases, env_shadowed):
                return prop_name, False
            # `this.db` in a class where `this.db` was typed `D1Database` or assigned from `env.DB`
            obj_s = _strip_wrappers(obj)
            if obj_s is not None and obj_s.type == "this" and prop_name in d1_this_props:
                bname = d1_this_props[prop_name]
                return (bname, False) if bname else ("", True)

    # Subscript `env['DB']` / `c.env['DB']`
    if n.type == "subscript_expression":
        obj = n.child_by_field_name("object")
        idx = n.child_by_field_name("index")
        if obj is not None and idx is not None and _is_env_root(obj, src, env_aliases, env_shadowed):
            key = _string_literal_value(idx, src)
            if key:
                return key, False

    # Local alias (`const db = env.DB`, `const { DB } = c.env`, `db: D1Database`)
    if n.type == "identifier":
        name = _text(n, src)
        if name in binding_aliases:
            return binding_aliases[name], False
        if name in d1_typed_vars:
            return "", True

    return None


def _collect_plus_operands(node: Node, src: bytes) -> list[Node]:
    """Iteratively collect all operands of a nested ``+`` binary expression tree left-to-right.

    Handles arbitrarily long ``'a' + 'b' + ...`` chains without recursion or hitting a depth cap.
    """
    operands: list[Node] = []
    stack: list[Node] = [node]
    while stack:
        cur = _strip_wrappers(stack.pop())
        if cur is None:
            continue
        if cur.type == "binary_expression" and _text(cur.child_by_field_name("operator"), src) == "+":
            right = cur.child_by_field_name("right")
            left = cur.child_by_field_name("left")
            if right is not None:
                stack.append(right)
            if left is not None:
                stack.append(left)
        else:
            operands.append(cur)
    return operands


def _collect_concat_chain(node: Node, src: bytes) -> tuple[Node, list[Node]] | None:
    """Iteratively unwind ``base.concat(a, b).concat(c)`` into ``(base, [a, b, c])``."""
    cur = _strip_wrappers(node)
    if cur is None or cur.type != "call_expression":
        return None
    arg_groups: list[list[Node]] = []
    base: Node | None = None
    while cur is not None and cur.type == "call_expression":
        fn = _strip_wrappers(cur.child_by_field_name("function"))
        args = cur.child_by_field_name("arguments")
        if fn is None or fn.type != "member_expression" or args is None:
            break
        prop = fn.child_by_field_name("property")
        if prop is None or _text(prop, src) != "concat":
            break
        arg_nodes = [c for c in args.named_children if c.type != "comment"]
        arg_groups.append(arg_nodes)
        base = _strip_wrappers(fn.child_by_field_name("object"))
        cur = base
    if not arg_groups or base is None:
        return None
    all_args: list[Node] = []
    for grp in reversed(arg_groups):
        all_args.extend(grp)
    return base, all_args


def _extract_param_names(func_node: Node, src: bytes) -> list[str]:
    """Return simple identifier parameter names of a JS/TS function/method/arrow node."""
    names: list[str] = []
    params = func_node.child_by_field_name("parameters")
    if params is not None:
        param_nodes = list(params.named_children)
    else:
        single = func_node.child_by_field_name("parameter")
        param_nodes = [single] if single is not None else []
    for p in param_nodes:
        if p.type in ("required_parameter", "optional_parameter"):
            pat = p.child_by_field_name("pattern") or p.child_by_field_name("name")
            if pat is not None and pat.type == "identifier":
                names.append(_text(pat, src))
        elif p.type == "identifier":
            names.append(_text(p, src))
    return names


@dataclass(slots=True)
class _ScopeContext:
    """Lexical bindings, mutations, and position-aware guards for one enclosing function scope."""

    module_consts: dict[str, Node]
    module_func_nodes: dict[str, Node]
    module_tainted_collections: frozenset[str] = frozenset()
    param_names: set[str] = field(default_factory=set)
    local_consts: dict[str, Node] = field(default_factory=dict)
    local_func_nodes: dict[str, Node] = field(default_factory=dict)
    var_assignments: dict[str, list[Node]] = field(default_factory=dict)
    var_reassign_bytes: dict[str, list[int]] = field(default_factory=dict)
    string_appends: dict[str, list[Node]] = field(default_factory=dict)
    array_pushes: dict[str, list[Node]] = field(default_factory=dict)
    tainted_collections: set[str] = field(default_factory=set)
    allowlist_guards: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    param_subst: dict[str, tuple[Node, _ScopeContext, int]] = field(default_factory=dict)

    def lookup_const(self, name: str) -> Node | None:
        if name in self.param_names:
            return None
        if name in self.local_consts:
            return self.local_consts[name]
        if name in self.var_assignments:
            return None
        return self.module_consts.get(name)

    def lookup_func(self, name: str) -> Node | None:
        if name in self.param_names:
            return None
        if name in self.local_func_nodes:
            # Never trust a local function variable if it was reassigned.
            if len(self.var_assignments.get(name, [])) > 1:
                return None
            return self.local_func_nodes[name]
        if name in self.local_consts or name in self.var_assignments:
            return None
        return self.module_func_nodes.get(name)

    def is_collection_tainted(self, name: str) -> bool:
        return name in self.tainted_collections or name in self.module_tainted_collections

    def is_allowlisted_at(self, name: str, use_byte: int) -> bool:
        """True iff *name* is covered by a dominating allowlist/regex guard strictly before *use_byte*
        with no intervening reassignment."""
        ranges = self.allowlist_guards.get(name)
        if not ranges:
            return False
        reassigns = self.var_reassign_bytes.get(name, ())
        for g_start, g_end in ranges:
            if g_start <= use_byte <= g_end and not any(g_start <= rb < use_byte for rb in reassigns):
                return True
        return False


def _merge_kinds(kinds: list[str]) -> str:
    """Combine multiple interpolation kinds using strictest-severity precedence."""
    if "raw_variable" in kinds:
        return "raw_variable"
    if "unverified_helper" in kinds:
        return "unverified_helper"
    if "fixed_column_list" in kinds:
        return "fixed_column_list"
    if "identifier_helper" in kinds:
        return "identifier_helper"
    return "constant"


def _is_literal_collection(node: Node | None, src: bytes) -> bool:
    """True when *node* is a literal array, ``new Set([...])``, or object/Map with all-literal values."""
    cur = node
    while True:
        n = _strip_wrappers(cur)
        if n is None:
            return False
        if n.type == "array":
            elems = [c for c in n.named_children if c.type != "comment"]
            return bool(elems) and all(_is_scalar_literal(e, src) for e in elems)
        if n.type == "object":
            pairs = [c for c in n.named_children if c.type == "pair"]
            if not pairs:
                return False
            return all(_is_scalar_literal(p.child_by_field_name("value"), src) for p in pairs)
        if n.type == "new_expression":
            ctor = n.child_by_field_name("constructor")
            args = n.child_by_field_name("arguments")
            if ctor is None or args is None:
                return False
            cname = _text(ctor, src)
            named_args = [c for c in args.named_children if c.type != "comment"]
            if cname == "Set" and named_args:
                cur = named_args[0]
                continue
            if cname == "Map" and named_args and named_args[0].type == "array":
                entries = [c for c in named_args[0].named_children if c.type == "array"]
                return bool(entries) and all(
                    len([x for x in e.named_children if x.type != "comment"]) >= 2
                    and _is_scalar_literal([x for x in e.named_children if x.type != "comment"][1], src)
                    for e in entries
                )
            return False
        if n.type == "call_expression":
            fn = n.child_by_field_name("function")
            args = n.child_by_field_name("arguments")
            if fn is not None and _text(fn, src) == "Object.freeze" and args is not None:
                named_args = [c for c in args.named_children if c.type != "comment"]
                if named_args:
                    cur = named_args[0]
                    continue
        return False


# ------------------------------------------------------------------
# AST-based guard and helper-safety verification (Items 1, 2, 10)
# ------------------------------------------------------------------


def _extract_regex_parts(regex_node: Node, src: bytes) -> tuple[str, str] | None:
    """Return ``(pattern, flags)`` for a tree-sitter ``regex`` node."""
    if regex_node.type != "regex":
        return None
    pat = ""
    flags = ""
    for ch in regex_node.children:
        if ch.type == "regex_pattern":
            pat = _text(ch, src)
        elif ch.type == "regex_flags":
            flags = _text(ch, src)
    return pat, flags


def _is_safe_anchored_regex(node: Node | None, src: bytes, ctx: _ScopeContext) -> bool:
    """True when *node* is a static regex literal (or const binding to one) that is strictly
    anchored at both ends (``^...$``), has no ``m`` flag, has no ungrouped top-level ``|``,
    and permits only safe SQL identifier characters (no wildcards, negated classes, quotes,
    semicolons, or whitespace)."""
    n = _strip_wrappers(node)
    if n is None:
        return False
    if n.type == "identifier":
        n = _strip_wrappers(ctx.lookup_const(_text(n, src)))
        if n is None:
            return False
    parts = _extract_regex_parts(n, src)
    if parts is None:
        return False
    pat, flags = parts
    if "m" in flags:
        return False
    if len(pat) < 3 or not pat.startswith("^") or not pat.endswith("$"):
        return False
    # Trailing `$` must not be escaped (even number of preceding backslashes).
    bs_count = 0
    j = len(pat) - 2
    while j >= 0 and pat[j] == "\\":
        bs_count += 1
        j -= 1
    if bs_count % 2 == 1:
        return False

    body = pat[1:-1]
    if not body:
        return False

    in_class = False
    paren_depth = 0
    i = 0
    n_len = len(body)
    while i < n_len:
        ch = body[i]
        if ch == "\\":
            if i + 1 >= n_len:
                return False
            esc = body[i + 1]
            # `\s`, `\S`, `\W`, `\D` allow spaces or SQL metacharacters.
            if esc in ("s", "S", "W", "D"):
                return False
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            elif ch in ("'", '"', "`", ";", " ", "\t", "\n", "\r"):
                return False
            i += 1
            continue
        if ch == "[":
            in_class = True
            # Negated class `[^...]` allows arbitrary metacharacters.
            if i + 1 < n_len and body[i + 1] == "^":
                return False
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return False
        elif ch == "|" and paren_depth == 0:
            # Top-level ungrouped `^a|b$` is not anchored on both branches.
            return False
        elif ch == ".":
            # Unescaped `.` matches quotes, spaces, and semicolons.
            return False
        elif ch in ("'", '"', "`", ";", " ", "\t", "\n", "\r"):
            return False
        i += 1

    return not in_class and paren_depth == 0


def _extract_valid_ident_var(expr: Node | None, src: bytes, ctx: _ScopeContext) -> str | None:
    """If *expr* is a sound allowlist or anchored-regex check on a single identifier ``v``,
    return ``v``; otherwise ``None``."""
    n = _strip_wrappers(expr)
    if n is None or n.type != "call_expression":
        return None
    fn = _strip_wrappers(n.child_by_field_name("function"))
    args = n.child_by_field_name("arguments")
    if fn is None or fn.type != "member_expression" or args is None:
        return None
    obj = _strip_wrappers(fn.child_by_field_name("object"))
    prop = fn.child_by_field_name("property")
    if obj is None or prop is None:
        return None
    mname = _text(prop, src)
    arg_nodes = [c for c in args.named_children if c.type != "comment"]

    # 1. `ALLOWED.has(x)` / `ALLOWED.includes(x)`
    if mname in ("has", "includes") and len(arg_nodes) == 1 and obj.type == "identifier":
        coll_name = _text(obj, src)
        if not ctx.is_collection_tainted(coll_name):
            cnode = ctx.lookup_const(coll_name)
            if cnode is not None and _is_literal_collection(cnode, src):
                a0 = _strip_wrappers(arg_nodes[0])
                if a0 is not None and a0.type == "identifier":
                    return _text(a0, src)

    # 2. `Object.hasOwn(ALLOWED, x)`
    if mname == "hasOwn" and len(arg_nodes) == 2 and obj.type == "identifier" and _text(obj, src) == "Object":
        a0 = _strip_wrappers(arg_nodes[0])
        a1 = _strip_wrappers(arg_nodes[1])
        if a0 is not None and a0.type == "identifier" and a1 is not None and a1.type == "identifier":
            coll_name = _text(a0, src)
            if not ctx.is_collection_tainted(coll_name):
                cnode = ctx.lookup_const(coll_name)
                if cnode is not None and _is_literal_collection(cnode, src):
                    return _text(a1, src)

    # 3. `/^[a-z_]+$/.test(x)` or `IDENT_RE.test(x)`
    if mname == "test" and len(arg_nodes) == 1 and _is_safe_anchored_regex(obj, src, ctx):
        a0 = _strip_wrappers(arg_nodes[0])
        if a0 is not None and a0.type == "identifier":
            return _text(a0, src)

    return None


def _extract_positive_guarded_vars(cond: Node | None, src: bytes, ctx: _ScopeContext) -> set[str]:
    """Variables guaranteed valid when *cond* evaluates truthy."""
    out: set[str] = set()
    if cond is None:
        return out
    stack: list[Node | None] = [cond]
    while stack:
        n = _strip_wrappers(stack.pop())
        if n is None:
            continue
        if n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) == "&&":
            stack.append(n.child_by_field_name("right"))
            stack.append(n.child_by_field_name("left"))
            continue
        v = _extract_valid_ident_var(n, src, ctx)
        if v is not None:
            out.add(v)
    return out


def _extract_negative_guarded_vars(cond: Node | None, src: bytes, ctx: _ScopeContext) -> set[str]:
    """Variables guaranteed valid AFTER ``if (cond) { throw/return }`` does NOT branch."""
    out: set[str] = set()
    if cond is None:
        return out
    stack: list[Node | None] = [cond]
    while stack:
        n = _strip_wrappers(stack.pop())
        if n is None:
            continue
        if n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) == "||":
            stack.append(n.child_by_field_name("right"))
            stack.append(n.child_by_field_name("left"))
            continue
        if n.type == "unary_expression" and _text(n.child_by_field_name("operator"), src) == "!":
            out.update(_extract_positive_guarded_vars(n.child_by_field_name("argument"), src, ctx))
    return out


def _block_always_exits(node: Node | None) -> bool:
    """True when control flow cannot fall through *node* (unconditional ``throw`` or ``return``)."""
    if node is None:
        return False
    # Short-circuiting iterative evaluator for mixed ANY (statement_block) / ALL (if-else) trees.
    frames: list[tuple[str, list[Node | None], int]] = []
    cur: Node | None = node
    result: bool | None = None
    while True:
        if result is None:
            if cur is None:
                result = False
            elif cur.type in ("throw_statement", "return_statement"):
                result = True
            elif cur.type == "statement_block":
                stmts: list[Node | None] = [ch for ch in cur.named_children if ch.type != "comment"]
                if not stmts:
                    result = False
                else:
                    frames.append(("ANY", stmts, 1))
                    cur = stmts[0]
                    continue
            elif cur.type == "if_statement":
                conseq = cur.child_by_field_name("consequence")
                alt = cur.child_by_field_name("alternative")
                if alt is None:
                    result = False
                else:
                    alt_body: Node | None = alt
                    if alt.type == "else_clause":
                        named = [c for c in alt.named_children if c.type != "comment"]
                        alt_body = named[0] if named else None
                    frames.append(("ALL", [conseq, alt_body], 1))
                    cur = conseq
                    continue
            else:
                result = False

        if not frames:
            return result
        mode, items, idx = frames[-1]
        if mode == "ANY":
            if result:
                frames.pop()
                continue
            if idx < len(items):
                frames[-1] = (mode, items, idx + 1)
                cur = items[idx]
                result = None
            else:
                frames.pop()
                result = False
        else:
            if not result:
                frames.pop()
                continue
            if idx < len(items):
                frames[-1] = (mode, items, idx + 1)
                cur = items[idx]
                result = None
            else:
                frames.pop()
                result = True


def _collect_allowlist_guards(body: Node, src: bytes, ctx: _ScopeContext) -> dict[str, list[tuple[int, int]]]:
    """Collect position-aware ``(start_byte, end_byte)`` byte ranges where a variable is guarded
    by an allowlist ``.has``/``.includes`` or anchored-regex ``.test`` check."""
    guards: dict[str, list[tuple[int, int]]] = {}
    stack: list[tuple[str, Node, int]] = [("BLOCK" if body.type == "statement_block" else "CHILDREN", body, 0)]
    while stack:
        tag, cur, block_end = stack.pop()
        if tag == "BLOCK":
            for ch in reversed(cur.named_children):
                if ch.type in _FUNC_SCOPE_NODES or ch.type == "comment":
                    continue
                stack.append(("BLOCK_CHILD", ch, cur.end_byte))
        elif tag == "BLOCK_CHILD":
            if cur.type == "if_statement":
                cond = cur.child_by_field_name("condition")
                conseq = cur.child_by_field_name("consequence")
                if cond is not None and conseq is not None:
                    for v in _extract_positive_guarded_vars(cond, src, ctx):
                        guards.setdefault(v, []).append((conseq.start_byte, conseq.end_byte))
                    if _block_always_exits(conseq):
                        for v in _extract_negative_guarded_vars(cond, src, ctx):
                            guards.setdefault(v, []).append((cur.end_byte, block_end))
            stack.append(("CHILDREN", cur, 0))
        else:
            for ch in reversed(cur.named_children):
                if ch.type in _FUNC_SCOPE_NODES or ch.type == "comment":
                    continue
                if ch.type == "statement_block":
                    stack.append(("BLOCK", ch, 0))
                else:
                    stack.append(("CHILDREN", ch, 0))
    return guards


def _is_double_quote_doubled_expr(
    expr: Node | None,
    safe_params: set[str],
    src: bytes,
    escaped_vars: set[str],
) -> bool:
    """True when *expr* doubles every internal double quote in a safe parameter:
    ``p.replace(/"/g, '""')`` or ``p.replaceAll('"', '""')`` (or a single-const alias of one)."""
    n = _strip_wrappers(expr)
    if n is None:
        return False
    if n.type == "identifier":
        return _text(n, src) in escaped_vars
    if n.type != "call_expression":
        return False
    fn = _strip_wrappers(n.child_by_field_name("function"))
    args = n.child_by_field_name("arguments")
    if fn is None or fn.type != "member_expression" or args is None:
        return False
    obj = _strip_wrappers(fn.child_by_field_name("object"))
    prop = fn.child_by_field_name("property")
    if obj is None or prop is None:
        return False
    mname = _text(prop, src)
    arg_nodes = [c for c in args.named_children if c.type != "comment"]
    if len(arg_nodes) != 2:
        return False

    # Receiver must be an un-reassigned parameter `p` (or `String(p)`).
    param_ok = False
    if obj.type == "identifier" and _text(obj, src) in safe_params:
        param_ok = True
    elif obj.type == "call_expression":
        s_fn = _strip_wrappers(obj.child_by_field_name("function"))
        s_args = obj.child_by_field_name("arguments")
        if s_fn is not None and _text(s_fn, src) == "String" and s_args is not None:
            s_named = [c for c in s_args.named_children if c.type != "comment"]
            if len(s_named) == 1:
                a = _strip_wrappers(s_named[0])
                if a is not None and a.type == "identifier" and _text(a, src) in safe_params:
                    param_ok = True
    if not param_ok:
        return False

    # Replacement argument MUST be exact `'""'` (two double-quote characters) — NOT `''` (stripping!).
    repl = _string_literal_value(arg_nodes[1], src)
    if repl != '""':
        return False

    needle = _strip_wrappers(arg_nodes[0])
    if needle is None:
        return False
    if mname == "replace":
        parts = _extract_regex_parts(needle, src)
        if parts is None:
            return False
        pat, flags = parts
        return pat in ('"', r"\"") and "g" in flags
    if mname == "replaceAll":
        if _string_literal_value(needle, src) == '"':
            return True
        parts = _extract_regex_parts(needle, src)
        if parts is not None:
            pat, flags = parts
            return pat in ('"', r"\"") and "g" in flags
    return False


def _is_wrapped_in_double_quotes(expr: Node | None, inner_check: Callable[[Node], bool], src: bytes) -> bool:
    """True when *expr* wraps an expression satisfying *inner_check* in literal double quotes:
    `` `"${x}"` `` or `` '"' + x + '"' ``."""
    n = _strip_wrappers(expr)
    if n is None:
        return False
    if n.type == "template_string":
        prefix_parts: list[str] = []
        suffix_parts: list[str] = []
        subs: list[Node] = []
        for ch in n.children:
            if ch.type == "template_substitution":
                inner = [c for c in ch.named_children if c.type != "comment"]
                if len(inner) != 1:
                    return False
                subs.append(inner[0])
            elif ch.type == "string_fragment":
                (suffix_parts if subs else prefix_parts).append(_text(ch, src))
            elif ch.type == "escape_sequence":
                (suffix_parts if subs else prefix_parts).append(_unescape_js_string(_text(ch, src)))
        return len(subs) == 1 and "".join(prefix_parts) == '"' and "".join(suffix_parts) == '"' and inner_check(subs[0])

    if n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) == "+":
        ops = _collect_plus_operands(n, src)
        if len(ops) == 3:
            return (
                _string_literal_value(ops[0], src) == '"'
                and _string_literal_value(ops[2], src) == '"'
                and inner_check(ops[1])
            )
    return False


def _is_pure_placeholder_expr(expr: Node | None, src: bytes) -> bool:
    """AST check for a pure ``?`` placeholder builder such as ``Array(n).fill('?').join(', ')``,
    ``items.map(() => '?').join(', ')``, or ``Array.from(..., () => '?').join(', ')``."""
    n = _strip_wrappers(expr)
    if n is None or n.type != "call_expression":
        return False
    fn = _strip_wrappers(n.child_by_field_name("function"))
    args = n.child_by_field_name("arguments")
    if fn is None or fn.type != "member_expression":
        return False
    prop = fn.child_by_field_name("property")
    if prop is None or _text(prop, src) != "join":
        return False
    if args is not None:
        arg_nodes = [c for c in args.named_children if c.type != "comment"]
        if arg_nodes and _string_literal_value(arg_nodes[0], src) is None:
            return False
    arr_expr = _strip_wrappers(fn.child_by_field_name("object"))
    if arr_expr is None or arr_expr.type != "call_expression":
        return False
    a_fn = _strip_wrappers(arr_expr.child_by_field_name("function"))
    a_args = arr_expr.child_by_field_name("arguments")
    if a_fn is None or a_fn.type != "member_expression" or a_args is None:
        return False
    a_prop = a_fn.child_by_field_name("property")
    mname = _text(a_prop, src) if a_prop is not None else ""
    a_named = [c for c in a_args.named_children if c.type != "comment"]

    if mname == "fill" and a_named:
        val = _string_literal_value(a_named[0], src)
        return val is not None and bool(_PURE_PLACEHOLDERS_RE.match(val))
    if mname == "map" and a_named:
        return _callback_returns_pure_placeholder(a_named[0], src)
    if mname == "from" and len(a_named) >= 2:
        return _callback_returns_pure_placeholder(a_named[1], src)
    return False


def _callback_returns_pure_placeholder(cb_node: Node | None, src: bytes) -> bool:
    cb = _strip_wrappers(cb_node)
    if cb is None or cb.type not in ("arrow_function", "function_expression", "function"):
        return False
    body = cb.child_by_field_name("body")
    if body is None:
        return False
    if body.type != "statement_block":
        val = _string_literal_value(body, src)
        return val is not None and bool(_PURE_PLACEHOLDERS_RE.match(val))
    rets = _collect_return_statements(body)
    if not rets:
        return False
    for r_expr, _ in rets:
        if r_expr is None:
            return False
        val = _string_literal_value(r_expr, src)
        if val is None or not _PURE_PLACEHOLDERS_RE.match(val):
            return False
    return True


def _collect_return_statements(body: Node) -> list[tuple[Node | None, int]]:
    """Collect every ``return_statement`` in *body* (not descending into nested functions)
    as ``(returned_expr_or_none, return_stmt_start_byte)``."""
    returns: list[tuple[Node | None, int]] = []
    stack: list[Node] = [body]
    while stack:
        cur = stack.pop()
        if cur.type == "return_statement":
            expr: Node | None = None
            for ch in cur.named_children:
                if ch.type != "comment":
                    expr = ch
                    break
            returns.append((expr, cur.start_byte))
            continue
        for ch in reversed(cur.children):
            if ch.type not in _FUNC_SCOPE_NODES:
                stack.append(ch)
    return returns


def _is_safe_helper_body(func_node: Node, src: bytes, ctx: _ScopeContext) -> str | None:
    """Prove from the AST whether a local helper function safely validates/quotes identifiers
    or builds pure ``?`` placeholders.

    A helper is safe ONLY if EVERY return statement returns one of:
    1. A pure ``?`` placeholder generator (``Array(n).fill('?').join(', ')``, ``.map(() => '?').join(', ')``);
    2. A parameter wrapped in double quotes with internal ``"`` doubled (`` `"${p.replace(/"/g, '""')}"` ``);
    3. A parameter (bare or double-quoted) dominated by an earlier guard on THAT SAME parameter
       that unconditionally throws or returns early (allowlist ``.has``/``.includes`` or anchored regex ``.test``);
    4. A static string literal (e.g., an early-return fallback).

    Returns ``'identifier_helper'``, ``'fixed_column_list'``, ``'constant'``, or ``None`` if not proven safe.
    """
    body = func_node.child_by_field_name("body")
    if body is None:
        return None

    helper_ctx = _collect_function_scope_bindings(
        func_node, src, ctx.module_consts, ctx.module_func_nodes, ctx.module_tainted_collections
    )
    un_reassigned_params = {p for p in helper_ctx.param_names if not helper_ctx.var_reassign_bytes.get(p)}

    # Collect single-const double-quote-doubled aliases (`const escaped = p.replace(/"/g, '""')`).
    escaped_vars: set[str] = set()
    for cname, cnode in helper_ctx.local_consts.items():
        if not helper_ctx.var_reassign_bytes.get(cname) and _is_double_quote_doubled_expr(
            cnode, un_reassigned_params, src, set()
        ):
            escaped_vars.add(cname)

    if body.type != "statement_block":
        returns: list[tuple[Node | None, int]] = [(body, body.start_byte)]
    else:
        returns = _collect_return_statements(body)
        if not returns:
            return None

    ret_kinds: list[str] = []
    for ret_expr, ret_byte in returns:
        if ret_expr is None:
            return None
        r = _strip_wrappers(ret_expr)
        if r is None:
            return None

        # 1. Pure `?` placeholder builder
        if _is_pure_placeholder_expr(r, src):
            ret_kinds.append("fixed_column_list")
            continue

        # 2. Parameter wrapped in double quotes with internal `"` doubled
        if _is_wrapped_in_double_quotes(
            r,
            lambda inner: _is_double_quote_doubled_expr(inner, un_reassigned_params, src, escaped_vars),
            src,
        ):
            ret_kinds.append("identifier_helper")
            continue

        # 3. Guarded parameter (bare `p` or double-quoted `"${p}"` / `'"' + p + '"'`)
        def _is_guarded_param(node: Node, _rb: int = ret_byte) -> bool:
            n_inner = _strip_wrappers(node)
            if n_inner is None or n_inner.type != "identifier":
                return False
            pname = _text(n_inner, src)
            return pname in un_reassigned_params and helper_ctx.is_allowlisted_at(pname, _rb)

        if _is_guarded_param(r) or _is_wrapped_in_double_quotes(r, _is_guarded_param, src):
            ret_kinds.append("identifier_helper")
            continue

        # 4. Static string literal (e.g. fallback return `'created_at'` or `'id, title'`)
        lit = _string_literal_value(r, src)
        if lit is not None:
            if _PURE_PLACEHOLDERS_RE.match(lit) or _COMMA_IDENT_LIST_RE.match(lit):
                ret_kinds.append("fixed_column_list")
            else:
                ret_kinds.append("constant")
            continue

        # Anything else cannot be proven safe.
        return None

    if "identifier_helper" in ret_kinds:
        return "identifier_helper"
    if "fixed_column_list" in ret_kinds:
        return "fixed_column_list"
    return "constant"


# ------------------------------------------------------------------
# Scope binding & mutation collector (Items 4, 5, 10)
# ------------------------------------------------------------------


def _collect_direct_value_identifiers(expr: Node | None, src: bytes) -> set[str]:
    """Extract identifiers directly aliased or escaped by *expr* (bare identifier,
    or branches of ternary / ``??`` / ``||`` / ``&&`` expressions)."""
    out: set[str] = set()
    if expr is None:
        return out
    stack: list[Node | None] = [expr]
    while stack:
        n = _strip_wrappers(stack.pop())
        if n is None:
            continue
        if n.type == "identifier":
            out.add(_text(n, src))
        elif n.type == "ternary_expression":
            stack.append(n.child_by_field_name("alternative"))
            stack.append(n.child_by_field_name("consequence"))
        elif n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) in ("??", "||", "&&"):
            stack.append(n.child_by_field_name("right"))
            stack.append(n.child_by_field_name("left"))
    return out


def _record_collection_mutations(
    node: Node,
    src: bytes,
    tainted_collections: set[str],
    array_pushes: dict[str, list[Node]] | None = None,
) -> None:
    """Inspect a single AST node for mutations, aliasing, or escaping of collection identifiers.

    Any mutation other than ``.push(<expr>)`` (no spread) in the local scope taints the
    identifier: ``unshift``, ``splice``, ``concat``, ``fill``, ``set``, ``add``, index/property
    assignment, ``delete``, update expression, passing the collection to a non-readonly call,
    aliasing it as the RHS of a declarator or assignment (``const a = cols``, ``obj.x = cols``),
    placing it in an object or array literal (``{ cols }``, ``{ a: cols }``, ``[cols]``), or
    returning it.
    """
    if node.type == "variable_declarator":
        val = node.child_by_field_name("value")
        if val is not None:
            tainted_collections.update(_collect_direct_value_identifiers(val, src))
        return

    if node.type == "assignment_expression":
        left = _strip_wrappers(node.child_by_field_name("left"))
        if left is not None and left.type in ("subscript_expression", "member_expression"):
            obj = _strip_wrappers(left.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                tainted_collections.add(_text(obj, src))
        right = node.child_by_field_name("right")
        if right is not None:
            tainted_collections.update(_collect_direct_value_identifiers(right, src))
        return

    if node.type == "augmented_assignment_expression":
        left = _strip_wrappers(node.child_by_field_name("left"))
        if left is not None and left.type in ("subscript_expression", "member_expression"):
            obj = _strip_wrappers(left.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                tainted_collections.add(_text(obj, src))
        return

    if node.type == "array":
        for elem in node.named_children:
            if elem.type in ("comment", "spread_element"):
                continue
            tainted_collections.update(_collect_direct_value_identifiers(elem, src))
        return

    if node.type == "object":
        for ch in node.named_children:
            if ch.type == "pair":
                tainted_collections.update(_collect_direct_value_identifiers(ch.child_by_field_name("value"), src))
            elif ch.type == "shorthand_property_identifier":
                tainted_collections.add(_text(ch, src))
        return

    if node.type == "return_statement":
        for ch in node.named_children:
            if ch.type != "comment":
                tainted_collections.update(_collect_direct_value_identifiers(ch, src))
                break
        return

    if node.type == "arrow_function":
        body = node.child_by_field_name("body")
        if body is not None and body.type != "statement_block":
            tainted_collections.update(_collect_direct_value_identifiers(body, src))
        return

    if node.type == "update_expression":
        arg = _strip_wrappers(node.child_by_field_name("argument"))
        if arg is not None and arg.type in ("subscript_expression", "member_expression"):
            obj = _strip_wrappers(arg.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                tainted_collections.add(_text(obj, src))
        return

    if node.type == "unary_expression" and _text(node.child_by_field_name("operator"), src) == "delete":
        arg = _strip_wrappers(node.child_by_field_name("argument"))
        if arg is not None and arg.type in ("subscript_expression", "member_expression"):
            obj = _strip_wrappers(arg.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                tainted_collections.add(_text(obj, src))
        return

    if node.type == "call_expression":
        fn = _strip_wrappers(node.child_by_field_name("function"))
        args = node.child_by_field_name("arguments")
        callee_text = _text(fn, src) if fn is not None else ""

        # Receiver method call: `arr.push(...)`, `arr.unshift(...)`, `arr.splice(...)`, `arr.concat(...)`, etc.
        if fn is not None and fn.type == "member_expression":
            obj = _strip_wrappers(fn.child_by_field_name("object"))
            prop = fn.child_by_field_name("property")
            if obj is not None and obj.type == "identifier" and prop is not None:
                arr_name = _text(obj, src)
                mname = _text(prop, src)
                if mname == "push":
                    if array_pushes is None:
                        # Module-level or nested-closure `.push(...)` cannot be safely folded into a local scope.
                        tainted_collections.add(arr_name)
                    elif args is not None:
                        for arg in args.named_children:
                            if arg.type == "comment":
                                continue
                            if arg.type == "spread_element":
                                tainted_collections.add(arr_name)
                            else:
                                array_pushes.setdefault(arr_name, []).append(arg)
                elif mname not in _SAFE_READONLY_COLLECTION_METHODS:
                    tainted_collections.add(arr_name)

        # Passing an identifier as an argument to any non-readonly function taints it as a collection.
        if args is not None and callee_text not in _SAFE_READONLY_CALLEES:
            for arg in args.named_children:
                if arg.type == "comment":
                    continue
                tainted_collections.update(_collect_direct_value_identifiers(arg, src))
        return

    if node.type == "new_expression":
        args = node.child_by_field_name("arguments")
        if args is not None:
            for arg in args.named_children:
                if arg.type == "comment":
                    continue
                tainted_collections.update(_collect_direct_value_identifiers(arg, src))


def _scan_nested_func_taints(nested_fn: Node, src: bytes, outer_tainted: set[str]) -> None:
    """Propagate mutations/escapes of outer collections occurring inside a nested closure,
    ignoring identifiers locally shadowed by the nested function's own parameters or declarations."""
    work: list[tuple[str, Any]] = [("ENTER", (nested_fn, outer_tainted))]
    while work:
        tag, payload = work.pop()
        if tag == "ENTER":
            fn_node, parent_tainted = payload
            shadowed: set[str] = set(_extract_param_names(fn_node, src))
            local_tainted: set[str] = set()
            _record_collection_mutations(fn_node, src, local_tainted, array_pushes=None)
            work.append(("EXIT", (local_tainted, shadowed, parent_tainted)))
            body = fn_node.child_by_field_name("body")
            if body is not None:
                work.append(("SCAN", (body, fn_node, shadowed, local_tainted)))
        elif tag == "EXIT":
            local_tainted, shadowed, parent_tainted = payload
            parent_tainted.update(local_tainted - shadowed)
        else:
            node, cur_fn, shadowed, local_tainted = payload
            if node.type == "variable_declarator":
                n_node = node.child_by_field_name("name")
                if n_node is not None and n_node.type == "identifier":
                    shadowed.add(_text(n_node, src))
            _record_collection_mutations(node, src, local_tainted, array_pushes=None)
            for ch in reversed(node.children):
                if ch != cur_fn and ch.type in _FUNC_SCOPE_NODES:
                    work.append(("ENTER", (ch, local_tainted)))
                else:
                    work.append(("SCAN", (ch, cur_fn, shadowed, local_tainted)))


def _collect_function_scope_bindings(
    func_node: Node,
    src: bytes,
    module_consts: dict[str, Node],
    module_func_nodes: dict[str, Node],
    module_tainted_collections: frozenset[str] = frozenset(),
) -> _ScopeContext:
    """Collect local bindings, reassignments, ``+=`` appends, array ``.push()`` calls,
    collection mutations, and position-aware allowlist guards."""
    param_names = set(_extract_param_names(func_node, src)) if func_node.type in _FUNC_SCOPE_NODES else set()
    ctx = _ScopeContext(
        module_consts=module_consts,
        module_func_nodes=module_func_nodes,
        module_tainted_collections=module_tainted_collections,
        param_names=param_names,
        tainted_collections=set(module_tainted_collections),
    )
    body = func_node.child_by_field_name("body") or func_node

    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node != func_node and node.type in _FUNC_SCOPE_NODES:
            if node.type in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    ctx.local_func_nodes[_text(name_node, src)] = node
            _scan_nested_func_taints(node, src, ctx.tainted_collections)
            continue

        if node.type == "lexical_declaration":
            is_const = bool(node.children) and _text(node.children[0], src) == "const"
            val_nodes: list[Node] = []
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                _record_collection_mutations(ch, src, ctx.tainted_collections, ctx.array_pushes)
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
                if n_node is not None and n_node.type == "identifier" and v_node is not None:
                    vname = _text(n_node, src)
                    if is_const:
                        ctx.local_consts[vname] = v_node
                    ctx.var_assignments.setdefault(vname, []).append(v_node)
                    vn = _strip_wrappers(v_node)
                    if vn is not None and vn.type in ("arrow_function", "function_expression", "function"):
                        ctx.local_func_nodes[vname] = vn
                if v_node is not None:
                    val_nodes.append(v_node)
            stack.extend(reversed(val_nodes))
            continue

        if node.type == "variable_declaration":
            val_nodes = []
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                _record_collection_mutations(ch, src, ctx.tainted_collections, ctx.array_pushes)
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
                if n_node is not None and n_node.type == "identifier" and v_node is not None:
                    vname = _text(n_node, src)
                    ctx.var_assignments.setdefault(vname, []).append(v_node)
                    vn = _strip_wrappers(v_node)
                    if vn is not None and vn.type in ("arrow_function", "function_expression", "function"):
                        ctx.local_func_nodes[vname] = vn
                if v_node is not None:
                    val_nodes.append(v_node)
            stack.extend(reversed(val_nodes))
            continue

        if node.type == "augmented_assignment_expression":
            _record_collection_mutations(node, src, ctx.tainted_collections, ctx.array_pushes)
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            op = _text(node.child_by_field_name("operator"), src)
            if left is not None and left.type == "identifier" and right is not None:
                vname = _text(left, src)
                ctx.var_reassign_bytes.setdefault(vname, []).append(node.start_byte)
                if op == "+=":
                    ctx.string_appends.setdefault(vname, []).append(right)
            if right is not None:
                stack.append(right)
            continue

        if node.type == "assignment_expression":
            _record_collection_mutations(node, src, ctx.tainted_collections, ctx.array_pushes)
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                vname = _text(left, src)
                ctx.var_reassign_bytes.setdefault(vname, []).append(node.start_byte)
                # Handle `sql = sql + ...`
                rhs = _strip_wrappers(right)
                if rhs is not None and rhs.type == "binary_expression":
                    b_left = _strip_wrappers(rhs.child_by_field_name("left"))
                    b_op = _text(rhs.child_by_field_name("operator"), src)
                    b_right = rhs.child_by_field_name("right")
                    if (
                        b_op == "+"
                        and b_left is not None
                        and b_left.type == "identifier"
                        and _text(b_left, src) == vname
                        and b_right is not None
                    ):
                        ctx.string_appends.setdefault(vname, []).append(b_right)
                    else:
                        ctx.var_assignments.setdefault(vname, []).append(right)
                else:
                    ctx.var_assignments.setdefault(vname, []).append(right)
            if right is not None:
                stack.append(right)
            continue

        if node.type in (
            "call_expression",
            "new_expression",
            "update_expression",
            "unary_expression",
            "array",
            "object",
            "return_statement",
        ):
            _record_collection_mutations(node, src, ctx.tainted_collections, ctx.array_pushes)

        for ch in reversed(node.children):
            if ch.type in _FUNC_SCOPE_NODES:
                _scan_nested_func_taints(ch, src, ctx.tainted_collections)
            else:
                stack.append(ch)

    ctx.allowlist_guards = _collect_allowlist_guards(body, src, ctx)
    return ctx


# ------------------------------------------------------------------
# Interpolation expression classifier (Items 1, 2, 5, 6, 10)
# ------------------------------------------------------------------


def _classify_expr(
    expr: Node | None,
    src: bytes,
    ctx: _ScopeContext,
    *,
    use_byte: int | None = None,
    var_name_hint: str = "",
    depth: int = 0,
    visiting: frozenset[str] = frozenset(),
) -> str:
    """Classify one expression interpolated into a D1 SQL string iteratively.

    Returns one of: ``'identifier_helper'``, ``'fixed_column_list'``, ``'constant'``,
    ``'unverified_helper'``, or ``'raw_variable'``.
    """
    collected: list[str] = []

    def emit(kind: str, promote: bool) -> bool:
        effective = (kind if kind in _UNSAFE_INTERP_KINDS else "fixed_column_list") if promote else kind
        collected.append(effective)
        return effective == "raw_variable"

    # Worklist items:
    #   ("expr", node, cur_ctx, cur_use_byte_opt, hint, cur_depth, cur_visiting, promote_to_col_list)
    #   ("joined", arr_node, cur_ctx, cur_use_byte, cur_depth, cur_visiting)
    work: list[tuple[Any, ...]] = [("expr", expr, ctx, use_byte, var_name_hint, depth, visiting, False)]

    while work:
        item = work.pop()
        if item[0] == "joined":
            _, arr_node, cur_ctx, cur_use_byte, cur_depth, cur_visiting = item
            if cur_depth > _MAX_INDIRECTION_DEPTH:
                return "raw_variable"
            n = _strip_wrappers(arr_node)
            if n is None:
                return "raw_variable"

            # Inline array literal: `['id', 'title'].join(', ')`
            if n.type == "array":
                elems = [c for c in n.named_children if c.type != "comment"]
                if any(e.type == "spread_element" for e in elems):
                    return "raw_variable"
                if not elems:
                    collected.append("fixed_column_list")
                    continue
                for e in reversed(elems):
                    work.append(("expr", e, cur_ctx, e.start_byte, "", cur_depth, cur_visiting, True))
                continue

            # Local or module array variable
            if n.type == "identifier":
                name = _text(n, src)
                if name in cur_visiting or name in cur_ctx.param_names or cur_ctx.is_collection_tainted(name):
                    return "raw_variable"
                init = cur_ctx.lookup_const(name)
                if init is None and name in cur_ctx.var_assignments and len(cur_ctx.var_assignments[name]) == 1:
                    init = cur_ctx.var_assignments[name][0]
                if init is None:
                    return "raw_variable"
                init_n = _strip_wrappers(init)
                if init_n is None or init_n.type != "array":
                    work.append(("joined", init, cur_ctx, init.start_byte, cur_depth + 1, cur_visiting | {name}))
                    continue
                elems = [c for c in init_n.named_children if c.type != "comment"]
                if any(e.type == "spread_element" for e in elems):
                    return "raw_variable"
                pushes = cur_ctx.array_pushes.get(name, [])
                all_items = elems + pushes
                if not all_items:
                    collected.append("fixed_column_list")
                    continue
                next_v = cur_visiting | {name}
                for e in reversed(all_items):
                    work.append(("expr", e, cur_ctx, e.start_byte, "", cur_depth + 1, next_v, True))
                continue

            # Chain methods on arrays: `.fill('?')`, `.map(cb)`, `Array.from(..., () => '?')`, `.filter(...)`
            if n.type == "call_expression":
                fn = _strip_wrappers(n.child_by_field_name("function"))
                args = n.child_by_field_name("arguments")
                if fn is not None and fn.type == "member_expression" and args is not None:
                    prop = fn.child_by_field_name("property")
                    mname = _text(prop, src) if prop is not None else ""
                    arg_nodes = [c for c in args.named_children if c.type != "comment"]

                    if mname == "fill" and arg_nodes:
                        a0 = arg_nodes[0]
                        work.append(("expr", a0, cur_ctx, a0.start_byte, "", cur_depth, cur_visiting, True))
                        continue

                    if mname == "map" and arg_nodes:
                        cb = _strip_wrappers(arg_nodes[0])
                        if cb is not None and cb.type in ("arrow_function", "function_expression", "function"):
                            cb_body = cb.child_by_field_name("body")
                            if cb_body is None:
                                return "raw_variable"
                            cb_ctx = _make_map_callback_ctx(cb, src, cur_ctx)
                            if cb_body.type != "statement_block":
                                work.append(
                                    ("expr", cb_body, cb_ctx, cb_body.start_byte, "", cur_depth, cur_visiting, True)
                                )
                                continue
                            cb_rets = _collect_return_statements(cb_body)
                            if not cb_rets or any(re_expr is None for re_expr, _ in cb_rets):
                                return "raw_variable"
                            for re_expr, r_byte in reversed(cb_rets):
                                work.append(("expr", re_expr, cb_ctx, r_byte, "", cur_depth, cur_visiting, True))
                            continue
                        if cb is not None and cb.type == "identifier":
                            cb_name = _text(cb, src)
                            local_fn = cur_ctx.lookup_func(cb_name)
                            if local_fn is not None:
                                if _is_safe_helper_body(local_fn, src, cur_ctx):
                                    collected.append("fixed_column_list")
                                    continue
                                return "raw_variable"
                            collected.append("unverified_helper")
                            continue
                        if cb is not None and cb.type == "member_expression":
                            collected.append("unverified_helper")
                            continue

                    if mname == "from" and len(arg_nodes) >= 2:
                        cb = _strip_wrappers(arg_nodes[1])
                        if cb is not None and cb.type in ("arrow_function", "function_expression", "function"):
                            cb_body = cb.child_by_field_name("body")
                            if cb_body is None:
                                return "raw_variable"
                            cb_ctx = _make_map_callback_ctx(cb, src, cur_ctx)
                            if cb_body.type != "statement_block":
                                work.append(
                                    ("expr", cb_body, cb_ctx, cb_body.start_byte, "", cur_depth, cur_visiting, True)
                                )
                                continue
                            cb_rets = _collect_return_statements(cb_body)
                            if not cb_rets or any(re_expr is None for re_expr, _ in cb_rets):
                                return "raw_variable"
                            for re_expr, r_byte in reversed(cb_rets):
                                work.append(("expr", re_expr, cb_ctx, r_byte, "", cur_depth, cur_visiting, True))
                            continue

                    if mname == "filter":
                        obj = fn.child_by_field_name("object")
                        if obj is not None:
                            work.append(("joined", obj, cur_ctx, cur_use_byte, cur_depth, cur_visiting))
                            continue

            return "raw_variable"

        # ("expr", ...)
        _, cur_expr, cur_ctx, cur_use_byte_opt, cur_hint, cur_depth, cur_visiting, promote = item
        if cur_depth > _MAX_INDIRECTION_DEPTH:
            return "raw_variable"
        n = _strip_wrappers(cur_expr)
        if n is None:
            return "raw_variable"
        cur_use_byte = n.start_byte if cur_use_byte_opt is None else cur_use_byte_opt

        # 1. Scalar literals
        if _is_scalar_literal(n, src):
            lit_val = _string_literal_value(n, src)
            if lit_val is not None and (
                _PURE_PLACEHOLDERS_RE.match(lit_val)
                or _COMMA_IDENT_LIST_RE.match(lit_val)
                or (cur_hint and _COL_LIST_NAME_RE.search(cur_hint))
            ):
                emit("fixed_column_list", promote)
            else:
                emit("constant", promote)
            continue

        # 2. Template string inside an interpolated variable (`const where = \`WHERE ${clauses.join(' AND ')}\``)
        if n.type == "template_string":
            sub_nodes: list[Node] = []
            for ch in n.children:
                if ch.type == "template_substitution":
                    inner = [c for c in ch.named_children if c.type != "comment"]
                    if not inner:
                        return "raw_variable"
                    sub_nodes.append(inner[0])
            if not sub_nodes:
                emit("constant", promote)
            else:
                for sn in reversed(sub_nodes):
                    work.append(("expr", sn, cur_ctx, sn.start_byte, "", cur_depth, cur_visiting, promote))
            continue

        # 3. Binary expression (`a + b + ...`, `a ?? b`, `a || b`)
        if n.type == "binary_expression":
            op = _text(n.child_by_field_name("operator"), src)
            if op == "+":
                operands = _collect_plus_operands(n, src)
                if not operands:
                    emit("constant", promote)
                else:
                    for o in reversed(operands):
                        work.append(("expr", o, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
                continue
            if op in ("??", "||"):
                left = n.child_by_field_name("left")
                right = n.child_by_field_name("right")
                work.append(("expr", right, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
                work.append(("expr", left, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
                continue
            return "raw_variable"

        # 4. Ternary expression (`cond ? 'DESC' : 'ASC'` or `clauses.length ? \`WHERE ...\` : ''`)
        if n.type == "ternary_expression":
            conseq = n.child_by_field_name("consequence")
            alt = n.child_by_field_name("alternative")
            work.append(("expr", alt, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
            work.append(("expr", conseq, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
            continue

        # 5. Call expressions (local helpers proved from AST body, `.join()`, `CONST_MAP.get()`, unverified helpers)
        if n.type == "call_expression":
            fn = _strip_wrappers(n.child_by_field_name("function"))
            args = n.child_by_field_name("arguments")
            if fn is None:
                return "raw_variable"

            # 5a. Proven built-in member operations: `.join(...)`, `CONST_MAP.get(...)`, pure string `.concat(...)`
            if fn.type == "member_expression":
                obj = _strip_wrappers(fn.child_by_field_name("object"))
                prop = fn.child_by_field_name("property")
                mname = _text(prop, src) if prop is not None else ""

                if mname == "join" and obj is not None:
                    if args is not None:
                        arg_nodes = [c for c in args.named_children if c.type != "comment"]
                        if arg_nodes and _string_literal_value(arg_nodes[0], src) is None:
                            return "raw_variable"
                    work.append(("joined", obj, cur_ctx, cur_use_byte, cur_depth, cur_visiting))
                    continue

                if mname == "get" and obj is not None and obj.type == "identifier":
                    coll_name = _text(obj, src)
                    if not cur_ctx.is_collection_tainted(coll_name):
                        cnode = cur_ctx.lookup_const(coll_name)
                        if cnode is not None and _is_literal_collection(cnode, src):
                            emit("constant", promote)
                            continue

                if mname == "concat":
                    chain = _collect_concat_chain(n, src)
                    if chain is not None:
                        base_node, concat_args = chain
                        if _string_literal_value(base_node, src) is not None or base_node.type == "template_string":
                            for p in reversed([base_node, *concat_args]):
                                work.append(("expr", p, cur_ctx, cur_use_byte, "", cur_depth, cur_visiting, promote))
                            continue
                    return "raw_variable"

                # Any other member call (e.g. `u.formatField(c)`) cannot be verified -> `unverified_helper`.
                emit("unverified_helper", promote)
                continue

            # 5b. Direct identifier call: local helpers are decided ONLY from their AST body.
            if fn.type == "identifier":
                callee_name = _text(fn, src)
                local_fn = cur_ctx.lookup_func(callee_name)
                if local_fn is not None:
                    helper_kind = _is_safe_helper_body(local_fn, src, cur_ctx)
                    if helper_kind is not None:
                        emit(helper_kind, promote)
                        continue
                    return "raw_variable"
                emit("unverified_helper", promote)
                continue

            return "raw_variable"

        # 6. Subscript or property lookup into a non-tainted `const` literal map/object/array (`SORT_MAP[key]`)
        if n.type in ("subscript_expression", "member_expression"):
            obj = _strip_wrappers(n.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                coll_name = _text(obj, src)
                if not cur_ctx.is_collection_tainted(coll_name):
                    cnode = cur_ctx.lookup_const(coll_name)
                    if cnode is not None and _is_literal_collection(cnode, src):
                        emit("constant", promote)
                        continue
            return "raw_variable"

        # 7. Identifier reference (`COLS`, `whereClause`, `orderDir`, `table`)
        if n.type == "identifier":
            name = _text(n, src)
            if name in cur_visiting:
                return "raw_variable"

            # Position-aware allowlist/regex guard check (Item 10)
            if cur_ctx.is_allowlisted_at(name, cur_use_byte):
                emit("constant", promote)
                continue

            # When classifying inside an inlined same-file builder function, substitute formal param -> call arg.
            if name in cur_ctx.param_subst:
                arg_node, caller_ctx, caller_use_byte = cur_ctx.param_subst[name]
                work.append(
                    ("expr", arg_node, caller_ctx, caller_use_byte, "", cur_depth + 1, cur_visiting | {name}, promote)
                )
                continue

            # Un-guarded function parameter is ALWAYS raw even if conditionally reassigned later.
            if name in cur_ctx.param_names:
                return "raw_variable"

            next_visiting = cur_visiting | {name}
            assigns = cur_ctx.var_assignments.get(name)
            appends = cur_ctx.string_appends.get(name, [])
            if assigns:
                for ap in reversed(appends):
                    work.append(("expr", ap, cur_ctx, ap.start_byte, name, cur_depth + 1, next_visiting, promote))
                for a in reversed(assigns):
                    work.append(("expr", a, cur_ctx, a.start_byte, name, cur_depth + 1, next_visiting, promote))
                continue

            mod_init = cur_ctx.module_consts.get(name)
            if mod_init is not None:
                work.append(
                    ("expr", mod_init, cur_ctx, mod_init.start_byte, name, cur_depth + 1, next_visiting, promote)
                )
                continue

            return "raw_variable"

        return "raw_variable"

    return _merge_kinds(collected) if collected else "constant"


def _make_map_callback_ctx(cb: Node, src: bytes, ctx: _ScopeContext) -> _ScopeContext:
    """Build a child ``_ScopeContext`` for a ``.map(cb)`` / ``Array.from(..., cb)`` callback."""
    cb_params = set(_extract_param_names(cb, src))
    return _ScopeContext(
        module_consts=ctx.module_consts,
        module_func_nodes=ctx.module_func_nodes,
        module_tainted_collections=ctx.module_tainted_collections,
        param_names=ctx.param_names | cb_params,
        local_consts=dict(ctx.local_consts),
        local_func_nodes=dict(ctx.local_func_nodes),
        var_assignments=dict(ctx.var_assignments),
        var_reassign_bytes=dict(ctx.var_reassign_bytes),
        string_appends=dict(ctx.string_appends),
        array_pushes=dict(ctx.array_pushes),
        tainted_collections=set(ctx.tainted_collections),
        allowlist_guards=dict(ctx.allowlist_guards),
    )


# ------------------------------------------------------------------
# SQL expression flattener (Items 3, 4, 6)
# ------------------------------------------------------------------

_SqlPart = str | tuple["Node", _ScopeContext, int]


def _flatten_sql_branches(
    node: Node | None,
    src: bytes,
    ctx: _ScopeContext,
    *,
    use_byte: int,
    resolve_var: bool = True,
    in_loop: bool = False,
    depth: int = 0,
    visiting: frozenset[str] = frozenset(),
) -> tuple[list[list[_SqlPart]], bool]:
    """Flatten a SQL argument expression iteratively into ``(resolved_branches, any_unresolved)``.

    - Every branch is a list of static text strings and ``(expr_node, expr_ctx, use_byte)`` tuples.
    - ``any_unresolved`` is ``True`` if the expression (or any assignment/return branch feeding it)
      cannot be statically resolved (e.g., a function parameter or opaque imported builder call).
    - ``+``, ``.concat(...)``, ternary, and ``[...].join(...)`` chains are flattened iteratively
      without consuming ``depth`` (Item 6).
    - Multiple assignments to a SQL variable are ALL flattened as separate branches (Item 4).
    - Same-file function calls follow their return expressions with parameter substitution (Item 3).
    """
    work: list[tuple[str, Any]] = [("EVAL", (node, ctx, use_byte, resolve_var, in_loop, depth, visiting))]
    val_stack: list[tuple[list[list[_SqlPart]], bool]] = []

    while work:
        tag, payload = work.pop()

        if tag == "COMBINE_PLUS":
            operands, cur_ctx = payload
            count = len(operands)
            sub_results = [val_stack.pop() for _ in range(count)]
            sub_results.reverse()
            parts: list[_SqlPart] = []
            for op_node, (sub_branches, sub_unres) in zip(operands, sub_results, strict=True):
                if not sub_unres and len(sub_branches) == 1:
                    parts.extend(sub_branches[0])
                else:
                    parts.append((op_node, cur_ctx, op_node.start_byte))
            val_stack.append(([parts], False))
            continue

        if tag == "AFTER_CONCAT_BASE":
            concat_args, cur_ctx, cur_in_loop, cur_depth, cur_visiting = payload
            base_branches, base_unres = val_stack.pop()
            if base_unres or not base_branches:
                val_stack.append(([], True))
                continue
            work.append(("COMBINE_CONCAT_ARGS", (base_branches, concat_args, cur_ctx)))
            for a_node in reversed(concat_args):
                work.append(("EVAL", (a_node, cur_ctx, a_node.start_byte, False, cur_in_loop, cur_depth, cur_visiting)))
            continue

        if tag == "COMBINE_CONCAT_ARGS":
            base_branches, concat_args, cur_ctx = payload
            arg_results = [val_stack.pop() for _ in range(len(concat_args))]
            arg_results.reverse()
            arg_parts: list[_SqlPart] = []
            for a_node, (a_branches, a_unres) in zip(concat_args, arg_results, strict=True):
                if not a_unres and len(a_branches) == 1:
                    arg_parts.extend(a_branches[0])
                else:
                    arg_parts.append((a_node, cur_ctx, a_node.start_byte))
            val_stack.append(([b + arg_parts for b in base_branches], False))
            continue

        if tag == "COMBINE_JOIN":
            elems, sep, cur_ctx = payload
            elem_results = [val_stack.pop() for _ in range(len(elems))]
            elem_results.reverse()
            out: list[_SqlPart] = []
            for idx, (elem, (eb, e_unres)) in enumerate(zip(elems, elem_results, strict=True)):
                if idx > 0:
                    out.append(sep)
                if not e_unres and len(eb) == 1:
                    out.extend(eb[0])
                else:
                    out.append((elem, cur_ctx, elem.start_byte))
            val_stack.append(([out], False))
            continue

        if tag == "COMBINE_TERNARY":
            a_branches, a_unres = val_stack.pop()
            c_branches, c_unres = val_stack.pop()
            val_stack.append((c_branches + a_branches, c_unres or a_unres))
            continue

        if tag == "COMBINE_VAR":
            n_assigns, appends, cur_ctx = payload
            assign_results = [val_stack.pop() for _ in range(n_assigns)]
            assign_results.reverse()
            append_results = [val_stack.pop() for _ in range(len(appends))]
            append_results.reverse()

            append_parts: list[_SqlPart] = []
            for ap, (ab, a_unres) in zip(appends, append_results, strict=True):
                if not a_unres and len(ab) == 1:
                    append_parts.extend(ab[0])
                else:
                    append_parts.append((ap, cur_ctx, ap.start_byte))

            branches: list[list[_SqlPart]] = []
            any_unres = False
            for ab, a_unres in assign_results:
                if a_unres or not ab:
                    any_unres = True
                for br in ab:
                    branches.append(br + append_parts if append_parts else br)
            val_stack.append((branches, any_unres))
            continue

        if tag == "COMBINE_CALL_RETURNS":
            n_rets, init_unres = payload
            ret_results = [val_stack.pop() for _ in range(n_rets)]
            ret_results.reverse()
            all_branches: list[list[_SqlPart]] = []
            any_unres = init_unres
            for rb, r_unres in ret_results:
                if r_unres or not rb:
                    any_unres = True
                all_branches.extend(rb)
            val_stack.append((all_branches, any_unres))
            continue

        # ("EVAL", ...)
        cur_node, cur_ctx, cur_use_byte, cur_resolve_var, cur_in_loop, cur_depth, cur_visiting = payload
        if cur_depth > _MAX_INDIRECTION_DEPTH:
            val_stack.append(([], True))
            continue
        n = _strip_wrappers(cur_node)
        if n is None:
            val_stack.append(([], True))
            continue

        # 1. Plain string literal (or substitution-free template string)
        lit = _string_literal_value(n, src)
        if lit is not None:
            val_stack.append(([[lit]], False))
            continue

        # 2. Template literal with `${expr}` substitutions
        if n.type == "template_string":
            t_parts: list[_SqlPart] = []
            for ch in n.children:
                if ch.type == "string_fragment":
                    t_parts.append(_text(ch, src))
                elif ch.type == "escape_sequence":
                    t_parts.append(_unescape_js_string(_text(ch, src)))
                elif ch.type == "template_substitution":
                    inner = [c for c in ch.named_children if c.type != "comment"]
                    if inner:
                        t_parts.append((inner[0], cur_ctx, inner[0].start_byte))
            val_stack.append(([t_parts], False))
            continue

        # 3. String concatenation (`a + b + c + ...`) — iterative spine walk (Item 6)
        if n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) == "+":
            operands = _collect_plus_operands(n, src)
            work.append(("COMBINE_PLUS", (operands, cur_ctx)))
            for op_node in reversed(operands):
                work.append(
                    ("EVAL", (op_node, cur_ctx, op_node.start_byte, False, cur_in_loop, cur_depth, cur_visiting))
                )
            continue

        # 4. Call expressions: `.concat(...)`, static `[...].join(sep)`, same-file builder calls
        if n.type == "call_expression":
            chain = _collect_concat_chain(n, src)
            if chain is not None:
                base_node, concat_args = chain
                work.append(("AFTER_CONCAT_BASE", (concat_args, cur_ctx, cur_in_loop, cur_depth, cur_visiting)))
                work.append(
                    (
                        "EVAL",
                        (
                            base_node,
                            cur_ctx,
                            base_node.start_byte,
                            cur_resolve_var,
                            cur_in_loop,
                            cur_depth,
                            cur_visiting,
                        ),
                    )
                )
                continue

            if cur_resolve_var:
                fn = _strip_wrappers(n.child_by_field_name("function"))
                args = n.child_by_field_name("arguments")

                # 4b. Static array join: `['SELECT id', 'FROM tasks', 'WHERE id = ?'].join(' ')`
                if fn is not None and fn.type == "member_expression":
                    obj = _strip_wrappers(fn.child_by_field_name("object"))
                    prop = fn.child_by_field_name("property")
                    if obj is not None and obj.type == "array" and prop is not None and _text(prop, src) == "join":
                        sep = ","
                        bad_sep = False
                        if args is not None:
                            arg_nodes = [c for c in args.named_children if c.type != "comment"]
                            if arg_nodes:
                                maybe_sep = _string_literal_value(arg_nodes[0], src)
                                if maybe_sep is None:
                                    bad_sep = True
                                else:
                                    sep = maybe_sep
                        elems = [c for c in obj.named_children if c.type != "comment"]
                        if bad_sep or any(e.type == "spread_element" for e in elems):
                            val_stack.append(([], True))
                            continue
                        work.append(("COMBINE_JOIN", (elems, sep, cur_ctx)))
                        for elem in reversed(elems):
                            work.append(
                                ("EVAL", (elem, cur_ctx, elem.start_byte, False, cur_in_loop, cur_depth, cur_visiting))
                            )
                        continue

                # 4c. Same-file SQL builder function return following (Item 3)
                if fn is not None and fn.type == "identifier":
                    callee_name = _text(fn, src)
                    vkey = f"fn::{callee_name}"
                    local_fn = cur_ctx.lookup_func(callee_name)
                    if local_fn is not None and vkey not in cur_visiting:
                        callee_body = local_fn.child_by_field_name("body")
                        if callee_body is None:
                            val_stack.append(([], True))
                            continue
                        callee_ctx = _collect_function_scope_bindings(
                            local_fn,
                            src,
                            cur_ctx.module_consts,
                            cur_ctx.module_func_nodes,
                            cur_ctx.module_tainted_collections,
                        )
                        formal_params = _extract_param_names(local_fn, src)
                        call_arg_nodes = (
                            [c for c in args.named_children if c.type != "comment"] if args is not None else []
                        )
                        for idx, pname in enumerate(formal_params):
                            if idx < len(call_arg_nodes) and not callee_ctx.var_reassign_bytes.get(pname):
                                callee_ctx.param_subst[pname] = (call_arg_nodes[idx], cur_ctx, cur_use_byte)
                        next_vis = cur_visiting | {vkey}
                        if callee_body.type != "statement_block":
                            work.append(
                                (
                                    "EVAL",
                                    (
                                        callee_body,
                                        callee_ctx,
                                        callee_body.start_byte,
                                        True,
                                        False,
                                        cur_depth + 1,
                                        next_vis,
                                    ),
                                )
                            )
                            continue
                        rets = _collect_return_statements(callee_body)
                        if not rets:
                            val_stack.append(([], True))
                            continue
                        non_none_rets = [(re_expr, r_byte) for re_expr, r_byte in rets if re_expr is not None]
                        init_unres = len(non_none_rets) < len(rets)
                        work.append(("COMBINE_CALL_RETURNS", (len(non_none_rets), init_unres)))
                        for re_expr, r_byte in reversed(non_none_rets):
                            work.append(("EVAL", (re_expr, callee_ctx, r_byte, True, False, cur_depth + 1, next_vis)))
                        continue

            val_stack.append(([], True))
            continue

        # 5. Ternary SQL expression (`cond ? 'SELECT ...' : 'SELECT ...'`)
        if cur_resolve_var and n.type == "ternary_expression":
            work.append(("COMBINE_TERNARY", None))
            work.append(
                (
                    "EVAL",
                    (
                        n.child_by_field_name("alternative"),
                        cur_ctx,
                        cur_use_byte,
                        True,
                        cur_in_loop,
                        cur_depth,
                        cur_visiting,
                    ),
                )
            )
            work.append(
                (
                    "EVAL",
                    (
                        n.child_by_field_name("consequence"),
                        cur_ctx,
                        cur_use_byte,
                        True,
                        cur_in_loop,
                        cur_depth,
                        cur_visiting,
                    ),
                )
            )
            continue

        # 6. Local or module SQL variable (`const sql = ...`, `let sql = ...; if (q) sql = ...;`, `sql += ...`)
        if cur_resolve_var and n.type == "identifier":
            vname = _text(n, src)
            if vname in cur_visiting:
                val_stack.append(([], True))
                continue

            if vname in cur_ctx.param_subst:
                arg_node, caller_ctx, caller_use_byte = cur_ctx.param_subst[vname]
                work.append(
                    (
                        "EVAL",
                        (
                            arg_node,
                            caller_ctx,
                            caller_use_byte,
                            True,
                            cur_in_loop,
                            cur_depth + 1,
                            cur_visiting | {vname},
                        ),
                    )
                )
                continue
            if vname in cur_ctx.param_names:
                val_stack.append(([], True))
                continue

            next_v = cur_visiting | {vname}
            all_assigns = cur_ctx.var_assignments.get(vname, [])
            if all_assigns:
                assigns = all_assigns if cur_in_loop else [a for a in all_assigns if a.start_byte < cur_use_byte]
                if not assigns:
                    val_stack.append(([], True))
                    continue
            else:
                mod_init = cur_ctx.module_consts.get(vname)
                if mod_init is None:
                    val_stack.append(([], True))
                    continue
                assigns = [mod_init]

            all_appends = cur_ctx.string_appends.get(vname, [])
            appends = all_appends if cur_in_loop else [ap for ap in all_appends if ap.start_byte < cur_use_byte]

            work.append(("COMBINE_VAR", (len(assigns), appends, cur_ctx)))
            for a in reversed(assigns):
                work.append(("EVAL", (a, cur_ctx, a.start_byte, True, cur_in_loop, cur_depth + 1, next_v)))
            for ap in reversed(appends):
                work.append(("EVAL", (ap, cur_ctx, ap.start_byte, False, cur_in_loop, cur_depth + 1, next_v)))
            continue

        val_stack.append(([], True))

    return val_stack[-1] if val_stack else ([], True)


def _build_sql_and_analysis(
    sql_arg: Node | None,
    src: bytes,
    ctx: _ScopeContext,
    *,
    use_byte: int,
    in_loop: bool,
) -> tuple[str, bool, bool, list[str], list[str], bool, str, list[str], list[str], int, bool]:
    """Resolve *sql_arg*, classify all interpolations, and run SQL analysis across all branches.

    Returns ``(sql_text, sql_resolved, interpolates, interp_kinds, interp_exprs, is_injectable,
    operation, tables_read, tables_written, placeholder_count, has_limit)``.
    """
    branches, any_unres = _flatten_sql_branches(sql_arg, src, ctx, use_byte=use_byte, in_loop=in_loop)
    if not branches:
        return "", False, False, [], [], False, "other", [], [], 0, False

    interp_kinds: list[str] = []
    interp_exprs: list[str] = []
    branch_sqls: list[str] = []

    for br in branches:
        chunks: list[str] = []
        for part in br:
            if isinstance(part, str):
                chunks.append(part)
            else:
                expr_node, expr_ctx, expr_use_byte = part
                idx = len(interp_kinds)
                kind = _classify_expr(expr_node, src, expr_ctx, use_byte=expr_use_byte)
                expr_text = " ".join(_text(expr_node, src).split())[:_MAX_EXPR_LEN]
                interp_kinds.append(kind)
                interp_exprs.append(expr_text)
                chunks.append(f"${{{idx}}}")
        branch_sql = " ".join("".join(chunks).split())
        if branch_sql:
            branch_sqls.append(branch_sql)

    sql_resolved = not any_unres and bool(branch_sqls)
    interpolates = bool(interp_kinds)
    is_injectable = any(k in _UNSAFE_INTERP_KINDS for k in interp_kinds)

    if not branch_sqls:
        return "", False, interpolates, interp_kinds, interp_exprs, is_injectable, "other", [], [], 0, False

    # Analyze each branch individually so multi-assignment branches merge accurately (Item 4).
    ops: list[str] = []
    reads: set[str] = set()
    writes: set[str] = set()
    ph_counts: list[int] = []
    limits: list[bool] = []
    for b_sql in branch_sqls:
        b_op, b_reads, b_writes, b_ph, b_lim = analyze_d1_sql(b_sql)
        ops.append(b_op)
        reads.update(b_reads)
        writes.update(b_writes)
        ph_counts.append(b_ph)
        limits.append(b_lim)

    unique_ops = set(ops)
    if len(unique_ops) == 1:
        operation = ops[0]
    else:
        non_other = unique_ops - {"other"}
        operation = next(iter(non_other)) if len(non_other) == 1 else "other"

    placeholder_count = ph_counts[0] if len(set(ph_counts)) == 1 else -1
    has_limit = all(limits) if sql_resolved else False
    sql_text = ("; ".join(branch_sqls))[:_MAX_SQL_LEN] if sql_resolved else ""

    return (
        sql_text,
        sql_resolved,
        interpolates,
        interp_kinds,
        interp_exprs,
        is_injectable,
        operation if sql_resolved else "other",
        sorted(reads) if sql_resolved else [],
        sorted(writes) if sql_resolved else [],
        placeholder_count if sql_resolved else 0,
        has_limit,
    )


# ------------------------------------------------------------------
# Chain & loop inspection helpers
# ------------------------------------------------------------------


def _count_bind_args(bind_call: Node, src: bytes, ctx: _ScopeContext) -> int:
    """Count arguments passed to ``.bind(...)``. Returns ``-1`` if a dynamic spread ``...args`` is used."""
    args = bind_call.child_by_field_name("arguments")
    if args is None:
        return 0
    count = 0
    for ch in args.named_children:
        if ch.type == "comment":
            continue
        if ch.type == "spread_element":
            inner = [c for c in ch.named_children if c.type != "comment"]
            if inner:
                sp = _strip_wrappers(inner[0])
                if sp is not None and sp.type == "array":
                    count += sum(1 for e in sp.named_children if e.type != "comment" and e.type != "spread_element")
                    if any(e.type == "spread_element" for e in sp.named_children):
                        return -1
                    continue
                if sp is not None and sp.type == "identifier":
                    arr_name = _text(sp, src)
                    init = ctx.lookup_const(arr_name)
                    if (
                        init is not None
                        and not ctx.is_collection_tainted(arr_name)
                        and (_strip_wrappers(init) or init).type == "array"
                        and not ctx.array_pushes.get(arr_name)
                    ):
                        arr_init = _strip_wrappers(init)
                        if arr_init is not None and not any(
                            e.type == "spread_element" for e in arr_init.named_children
                        ):
                            count += sum(1 for e in arr_init.named_children if e.type != "comment")
                            continue
            return -1
        count += 1
    return count


def _inspect_prepare_chain(
    prepare_call: Node,
    src: bytes,
    ctx: _ScopeContext,
) -> tuple[bool, int, str, Node]:
    """Walk chained ``.bind(...)`` and terminal ``.all()/.first()/.run()/.raw()`` calls on ``prepare_call``.

    Returns ``(has_bind, bind_count, terminal_method, outermost_chain_node)``.
    """
    has_bind = False
    bind_count = 0
    terminal = ""
    cur = prepare_call

    while True:
        parent = cur.parent
        while parent is not None and parent.type in _TYPE_WRAPPER_NODES:
            cur = parent
            parent = cur.parent
        if parent is None or parent.type != "member_expression":
            break
        if _strip_wrappers(parent.child_by_field_name("object")) != _strip_wrappers(cur):
            break
        prop = parent.child_by_field_name("property")
        mname = _text(prop, src) if prop is not None else ""
        call_parent = parent.parent
        if call_parent is None or call_parent.type != "call_expression":
            break
        if call_parent.child_by_field_name("function") != parent:
            break

        if mname == "bind":
            has_bind = True
            bind_count = _count_bind_args(call_parent, src, ctx)
            cur = call_parent
        elif mname in _D1_TERMINAL_METHODS:
            terminal = mname
            cur = call_parent
            break
        else:
            break

    return has_bind, bind_count, terminal, cur


def _is_inside_loop(node: Node, stop_node: Node | None, src: bytes) -> bool:
    """True when *node* sits inside a syntactic loop or array-iteration callback within *stop_node*."""
    cur = node.parent
    while cur is not None:
        if cur == stop_node:
            break
        if cur.type in _LOOP_STATEMENT_NODES:
            return True
        if cur.type in ("arrow_function", "function_expression", "function"):
            arg_parent = cur.parent
            while arg_parent is not None and arg_parent.type in _TYPE_WRAPPER_NODES:
                arg_parent = arg_parent.parent
            if arg_parent is not None and arg_parent.type == "arguments":
                call_node = arg_parent.parent
                if call_node is not None and call_node.type == "call_expression":
                    fn = _strip_wrappers(call_node.child_by_field_name("function"))
                    if fn is not None and fn.type == "member_expression":
                        prop = fn.child_by_field_name("property")
                        if prop is not None and _text(prop, src) in _ARRAY_LOOP_METHODS:
                            return True
        cur = cur.parent
    return False


def _enclosing_batch_call(
    chain_node: Node,
    stop_node: Node | None,
    src: bytes,
) -> Node | None:
    """If *chain_node* is passed directly inside a ``.batch([...])`` or ``.batch(arr.map(...))`` call,
    return that ``.batch(...)`` ``call_expression``."""
    cur = chain_node.parent
    depth = 0
    while cur is not None and cur != stop_node and depth < 8:
        if cur.type == "call_expression":
            fn = _strip_wrappers(cur.child_by_field_name("function"))
            if fn is not None and fn.type == "member_expression":
                prop = fn.child_by_field_name("property")
                if prop is not None and _text(prop, src) == "batch":
                    return cur
        cur = cur.parent
        depth += 1
    return None


# ------------------------------------------------------------------
# Main AST extractor (called from TypeScriptParser / JavaScriptParser)
# ------------------------------------------------------------------


def _collect_module_consts_and_funcs(root: Node, src: bytes) -> tuple[dict[str, Node], dict[str, Node], frozenset[str]]:
    consts: dict[str, Node] = {}
    funcs: dict[str, Node] = {}
    tainted: set[str] = set()

    def scan_mutations(root_node: Node) -> None:
        stack: list[Node] = [root_node]
        while stack:
            cur = stack.pop()
            if cur.type in _FUNC_SCOPE_NODES:
                _scan_nested_func_taints(cur, src, tainted)
                continue
            _record_collection_mutations(cur, src, tainted)
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def record_decl(node: Node) -> None:
        if node.type in ("lexical_declaration", "variable_declaration"):
            is_const = (
                node.type == "lexical_declaration" and bool(node.children) and _text(node.children[0], src) == "const"
            )
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                _record_collection_mutations(ch, src, tainted)
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
                if v_node is not None:
                    scan_mutations(v_node)
                if n_node is None or n_node.type != "identifier" or v_node is None:
                    continue
                vname = _text(n_node, src)
                if is_const:
                    consts[vname] = v_node
                vn = _strip_wrappers(v_node)
                if vn is not None and vn.type in ("arrow_function", "function_expression", "function"):
                    funcs[vname] = vn
        elif node.type in ("function_declaration", "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                funcs[_text(name_node, src)] = node
            _scan_nested_func_taints(node, src, tainted)
        else:
            scan_mutations(node)

    for child in root.children:
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is not None:
                record_decl(decl)
        else:
            record_decl(child)

    return consts, funcs, frozenset(tainted)


def _extract_class_d1_props(cls_node: Node, src: bytes) -> dict[str, str | None]:
    """Detect ``this.db`` fields typed ``D1Database`` or assigned from ``env.<NAME>`` in constructor."""
    props: dict[str, str | None] = {}
    body = cls_node.child_by_field_name("body")
    if body is None:
        return props
    for member in body.named_children:
        if member.type == "public_field_definition":
            name_node = member.child_by_field_name("name")
            type_node = member.child_by_field_name("type")
            if name_node is not None and _type_annotation_is_d1(type_node, src):
                props[_text(name_node, src)] = None
        elif member.type == "method_definition":
            mname = _text(member.child_by_field_name("name"), src)
            if mname != "constructor":
                continue
            params = member.child_by_field_name("parameters")
            if params is not None:
                for p in params.named_children:
                    if p.type in ("required_parameter", "optional_parameter"):
                        pat = p.child_by_field_name("pattern") or p.child_by_field_name("name")
                        tnode = p.child_by_field_name("type")
                        if pat is not None and pat.type == "identifier" and _type_annotation_is_d1(tnode, src):
                            props[_text(pat, src)] = None
            mbody = member.child_by_field_name("body")
            if mbody is not None:
                ctor_stack: list[Node] = [mbody]
                while ctor_stack:
                    n = ctor_stack.pop()
                    if n.type == "assignment_expression":
                        left = _strip_wrappers(n.child_by_field_name("left"))
                        right = _strip_wrappers(n.child_by_field_name("right"))
                        if left is not None and left.type == "member_expression" and right is not None:
                            l_obj = _strip_wrappers(left.child_by_field_name("object"))
                            l_prop = left.child_by_field_name("property")
                            if (
                                l_obj is not None
                                and l_obj.type == "this"
                                and l_prop is not None
                                and right.type == "member_expression"
                            ):
                                r_obj = right.child_by_field_name("object")
                                r_prop = right.child_by_field_name("property")
                                if r_prop is not None and _is_env_root(r_obj, src, set(), False):
                                    props[_text(l_prop, src)] = _text(r_prop, src)
                    children = n.children
                    if children:
                        ctor_stack.extend(reversed(children))
    return props


def _apply_params(
    func_node: Node,
    src: bytes,
    env_aliases: set[str],
    env_shadowed: bool,
    binding_aliases: dict[str, str],
    d1_typed_vars: set[str],
) -> tuple[set[str], bool, dict[str, str], set[str]]:
    new_env = set(env_aliases)
    new_shadowed = env_shadowed
    new_bindings = dict(binding_aliases)
    new_d1 = set(d1_typed_vars)

    param_nodes: list[Node] = []
    params = func_node.child_by_field_name("parameters")
    if params is not None:
        param_nodes.extend(params.named_children)
    else:
        single = func_node.child_by_field_name("parameter")
        if single is not None:
            param_nodes.append(single)

    for p in param_nodes:
        if p.type in ("required_parameter", "optional_parameter"):
            pat = p.child_by_field_name("pattern") or p.child_by_field_name("name")
            tnode = p.child_by_field_name("type")
        elif p.type == "identifier":
            pat = p
            tnode = None
        else:
            continue
        if pat is None:
            continue

        if pat.type == "identifier":
            pname = _text(pat, src)
            ttext = _text(tnode, src) if tnode is not None else ""
            if _type_annotation_is_d1(tnode, src):
                new_d1.add(pname)
                new_bindings.pop(pname, None)
            elif pname == "env":
                new_shadowed = bool(re.search(r"\b(?:string|number|boolean)\b", ttext))
            elif re.search(r"\b(?:Env|Bindings|WorkerEnv|CloudflareEnv|CloudflareBindings)\b", ttext):
                new_env.add(pname)
            else:
                new_d1.discard(pname)
                new_bindings.pop(pname, None)
        elif pat.type == "object_pattern":
            ttext = _text(tnode, src) if tnode is not None else ""
            if re.search(r"\b(?:Env|Bindings|WorkerEnv|CloudflareEnv|CloudflareBindings)\b", ttext):
                for prop in pat.named_children:
                    if prop.type == "shorthand_property_identifier_pattern":
                        bname = _text(prop, src)
                        new_bindings[bname] = bname
                    elif prop.type == "pair_pattern":
                        k = prop.child_by_field_name("key")
                        v = prop.child_by_field_name("value")
                        if k is not None and v is not None and v.type == "identifier":
                            new_bindings[_text(v, src)] = _text(k, src)
                    elif prop.type == "object_assignment_pattern":
                        left = prop.child_by_field_name("left")
                        if left is not None and left.type == "shorthand_property_identifier_pattern":
                            bname = _text(left, src)
                            new_bindings[bname] = bname

    return new_env, new_shadowed, new_bindings, new_d1


def _find_enclosing_function_qname(
    line: int,
    functions: list[ParsedFunction],
    classes: list[ParsedClass],
) -> str:
    """Return the innermost ``ParsedFunction.qualified_name`` covering 1-based *line*, or ``''``."""
    best_qname = ""
    best_span = 10**9
    all_fns: list[ParsedFunction] = list(functions)
    for cls in classes:
        all_fns.extend(cls.methods)
    for fn in all_fns:
        if fn.start_line <= line <= fn.end_line:
            span = fn.end_line - fn.start_line
            if span < best_span:
                best_span = span
                best_qname = fn.qualified_name
    return best_qname


_D1_CALL_HINT_RE = re.compile(rb"\.\s*(?:prepare|exec|batch)\b")


def extract_d1_queries_from_ast(
    root: Node,
    src: bytes,
    file_path: str,
    functions: list[ParsedFunction],
    classes: list[ParsedClass],
) -> list[ParsedD1Query]:
    """Extract all Cloudflare D1 queries from one production JS/TS AST."""
    if not _D1_CALL_HINT_RE.search(src):
        return []

    module_consts, module_func_nodes, module_tainted = _collect_module_consts_and_funcs(root, src)
    results: list[ParsedD1Query] = []

    parsed_func_lines: dict[tuple[int, int], str] = {}
    for fn in functions:
        parsed_func_lines[(fn.start_line, fn.end_line)] = fn.qualified_name
    for cls in classes:
        for m in cls.methods:
            parsed_func_lines[(m.start_line, m.end_line)] = m.qualified_name

    def get_scope_ctx(scope_node: Node, ctx_box: list[_ScopeContext | None]) -> _ScopeContext:
        cached = ctx_box[0]
        if cached is None:
            cached = _collect_function_scope_bindings(scope_node, src, module_consts, module_func_nodes, module_tainted)
            ctx_box[0] = cached
        return cached

    # Explicit stack for both function-scope entry and AST traversal (zero recursion).
    work: list[tuple[str, Any]] = [("ENTER_SCOPE", (root, "", set(), False, {}, set(), {}))]

    while work:
        tag, payload = work.pop()

        if tag == "ENTER_SCOPE":
            scope_node, scope_qname, env_aliases, env_shadowed, binding_aliases, d1_typed_vars, d1_this_props = payload
            ctx_box: list[_ScopeContext | None] = [None]
            stmt_vars: dict[str, ParsedD1Query] = {}
            batch_array_vars: dict[str, list[ParsedD1Query]] = {}
            body = scope_node.child_by_field_name("body") if scope_node != root else root
            if body is not None:
                scope_info = (scope_node, scope_qname, ctx_box, stmt_vars, batch_array_vars)
                work.append(
                    (
                        "VISIT",
                        (body, scope_info, env_aliases, env_shadowed, binding_aliases, d1_typed_vars, d1_this_props),
                    )
                )
            continue

        if tag == "POST_VAR_DECL":
            (
                name_node,
                val_node,
                type_node,
                before_len,
                cur_env,
                cur_shadow,
                cur_bind,
                cur_d1,
                cur_this,
                stmt_vars,
                batch_array_vars,
            ) = payload
            added = results[before_len:]
            if name_node is not None and val_node is not None:
                if name_node.type == "object_pattern" and _is_env_root(val_node, src, cur_env, cur_shadow):
                    for prop in name_node.named_children:
                        if prop.type == "shorthand_property_identifier_pattern":
                            bname = _text(prop, src)
                            cur_bind[bname] = bname
                        elif prop.type == "pair_pattern":
                            k = prop.child_by_field_name("key")
                            v = prop.child_by_field_name("value")
                            if k is not None and v is not None and v.type == "identifier":
                                cur_bind[_text(v, src)] = _text(k, src)
                elif name_node.type == "identifier":
                    vname = _text(name_node, src)
                    if _is_env_root(val_node, src, cur_env, cur_shadow):
                        cur_env.add(vname)
                    else:
                        resolved_b = _extract_binding_from_expr(
                            val_node, src, cur_env, cur_shadow, cur_bind, cur_d1, cur_this
                        )
                        if resolved_b is not None:
                            bname, is_d1_typed = resolved_b
                            if bname:
                                cur_bind[vname] = bname
                            elif is_d1_typed:
                                cur_d1.add(vname)
                        elif _type_annotation_is_d1(type_node, src):
                            cur_d1.add(vname)

                    if len(added) == 1:
                        vn = _strip_wrappers(val_node)
                        if vn is not None and vn.type == "call_expression":
                            stmt_vars[vname] = added[0]
                        else:
                            batch_array_vars[vname] = list(added)
                    elif len(added) > 1:
                        batch_array_vars[vname] = list(added)
                    else:
                        vn = _strip_wrappers(val_node)
                        if vn is not None and vn.type == "call_expression":
                            val_fn = _strip_wrappers(vn.child_by_field_name("function"))
                            if val_fn is not None and val_fn.type == "member_expression":
                                obj = _strip_wrappers(val_fn.child_by_field_name("object"))
                                bind_prop = val_fn.child_by_field_name("property")
                                if (
                                    obj is not None
                                    and obj.type == "identifier"
                                    and bind_prop is not None
                                    and _text(bind_prop, src) == "bind"
                                    and _text(obj, src) in stmt_vars
                                ):
                                    stmt_vars[vname] = stmt_vars[_text(obj, src)]
            continue

        if tag == "POST_PUSH":
            arr_name, before_len, arg_nodes, stmt_vars, batch_array_vars = payload
            for a in arg_nodes:
                a_s = _strip_wrappers(a)
                if a_s is not None and a_s.type == "identifier" and _text(a_s, src) in stmt_vars:
                    batch_array_vars.setdefault(arr_name, []).append(stmt_vars[_text(a_s, src)])
            for q in results[before_len:]:
                batch_array_vars.setdefault(arr_name, []).append(q)
            continue

        # ("VISIT", ...)
        node, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cur_this = payload
        scope_node, scope_qname, ctx_box, stmt_vars, batch_array_vars = scope_info

        if node.type in ("class_declaration", "abstract_class_declaration", "class"):
            cls_props = _extract_class_d1_props(node, src)
            body = node.child_by_field_name("body")
            if body is not None:
                for ch in reversed(body.children):
                    work.append(("VISIT", (ch, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cls_props)))
            continue

        if node != scope_node and node.type in _FUNC_SCOPE_NODES:
            n_env, n_shadow, n_bind, n_d1 = _apply_params(node, src, cur_env, cur_shadow, cur_bind, cur_d1)
            span_key = (node.start_point[0] + 1, node.end_point[0] + 1)
            if span_key in parsed_func_lines:
                work.append(
                    ("ENTER_SCOPE", (node, parsed_func_lines[span_key], n_env, n_shadow, n_bind, n_d1, cur_this))
                )
                continue
            body = node.child_by_field_name("body")
            if body is not None:
                work.append(("VISIT", (body, scope_info, n_env, n_shadow, n_bind, n_d1, cur_this)))
            continue

        if node.type == "statement_block" and node != scope_node:
            b_env = set(cur_env)
            b_bind = dict(cur_bind)
            b_d1 = set(cur_d1)
            for ch in reversed(node.children):
                work.append(("VISIT", (ch, scope_info, b_env, cur_shadow, b_bind, b_d1, cur_this)))
            continue

        if node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            type_node = node.child_by_field_name("type")
            before_len = len(results)
            work.append(
                (
                    "POST_VAR_DECL",
                    (
                        name_node,
                        val_node,
                        type_node,
                        before_len,
                        cur_env,
                        cur_shadow,
                        cur_bind,
                        cur_d1,
                        cur_this,
                        stmt_vars,
                        batch_array_vars,
                    ),
                )
            )
            if val_node is not None:
                work.append(("VISIT", (val_node, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)))
            continue

        if node.type == "call_expression":
            call_fn = _strip_wrappers(node.child_by_field_name("function"))
            args = node.child_by_field_name("arguments")
            if call_fn is not None and call_fn.type == "member_expression" and args is not None:
                obj = call_fn.child_by_field_name("object")
                call_prop = call_fn.child_by_field_name("property")
                mname = _text(call_prop, src) if call_prop is not None else ""
                arg_nodes = [c for c in args.named_children if c.type != "comment"]

                # 1. `db.prepare(sql)` or `db.exec(sql)`
                if mname in ("prepare", "exec") and arg_nodes:
                    resolved_b = _extract_binding_from_expr(obj, src, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)
                    if resolved_b is not None:
                        ctx = get_scope_ctx(scope_node, ctx_box)
                        bname, is_d1_typed = resolved_b
                        if mname == "prepare":
                            has_bind, bind_count, terminal, chain_node = _inspect_prepare_chain(node, src, ctx)
                            batch_call = _enclosing_batch_call(chain_node, scope_node, src)
                            in_batch = batch_call is not None
                            if in_batch and not terminal:
                                terminal = "batch"
                            in_loop = (
                                _is_inside_loop(batch_call, scope_node, src)
                                if batch_call is not None
                                else _is_inside_loop(chain_node, scope_node, src)
                            )
                        else:
                            has_bind, bind_count, terminal, in_batch = False, 0, "exec", False
                            in_loop = _is_inside_loop(node, scope_node, src)

                        (
                            sql_text,
                            sql_resolved,
                            interps,
                            kinds,
                            exprs,
                            is_inj,
                            op,
                            reads,
                            writes,
                            ph_count,
                            has_limit,
                        ) = _build_sql_and_analysis(
                            arg_nodes[0],
                            src,
                            ctx,
                            use_byte=node.start_byte,
                            in_loop=in_loop,
                        )

                        line_num = node.start_point[0] + 1
                        caller = scope_qname or _find_enclosing_function_qname(line_num, functions, classes)
                        results.append(
                            ParsedD1Query(
                                file_path=file_path,
                                line=line_num,
                                column=node.start_point[1],
                                caller_qualified_name=caller,
                                binding_name=bname,
                                receiver_typed_d1=is_d1_typed,
                                method=mname,
                                terminal_method=terminal,
                                in_batch=in_batch,
                                sql_text=sql_text,
                                sql_resolved=sql_resolved,
                                operation=op,
                                tables_read=reads,
                                tables_written=writes,
                                interpolates=interps,
                                interpolation_kinds=kinds,
                                interpolation_exprs=exprs,
                                is_injectable=is_inj,
                                has_bind=has_bind,
                                bind_count=bind_count,
                                placeholder_count=ph_count,
                                has_limit=has_limit,
                                in_loop=in_loop,
                            )
                        )
                        continue

                # 2. `stmts.push(stmt)` / `stmts.push(db.prepare(...).bind(...))`
                if mname == "push" and obj is not None:
                    obj_s = _strip_wrappers(obj)
                    if obj_s is not None and obj_s.type == "identifier":
                        arr_name = _text(obj_s, src)
                        before_len = len(results)
                        work.append(("POST_PUSH", (arr_name, before_len, arg_nodes, stmt_vars, batch_array_vars)))
                        for a in reversed(arg_nodes):
                            work.append(("VISIT", (a, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)))
                        continue

                # 3. `db.batch([s1, s2])` or `db.batch(stmts)`
                if mname == "batch" and arg_nodes:
                    resolved_b = _extract_binding_from_expr(obj, src, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)
                    if resolved_b is not None:
                        batch_in_loop = _is_inside_loop(node, scope_node, src)
                        first_arg = _strip_wrappers(arg_nodes[0])
                        if first_arg is not None and first_arg.type == "identifier":
                            for q in batch_array_vars.get(_text(first_arg, src), []):
                                q.in_batch = True
                                if not q.terminal_method:
                                    q.terminal_method = "batch"
                                q.in_loop = batch_in_loop
                        elif first_arg is not None and first_arg.type == "array":
                            for elem in first_arg.named_children:
                                elem_s = _strip_wrappers(elem)
                                if (
                                    elem_s is not None
                                    and elem_s.type == "identifier"
                                    and _text(elem_s, src) in stmt_vars
                                ):
                                    q = stmt_vars[_text(elem_s, src)]
                                    q.in_batch = True
                                    if not q.terminal_method:
                                        q.terminal_method = "batch"
                                    q.in_loop = batch_in_loop
                        for ch in reversed(args.children):
                            work.append(("VISIT", (ch, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)))
                        continue

                # 4. Separate `stmt.bind(...)` / `stmt.all()` / `.first()` / `.run()` / `.raw()`
                if obj is not None:
                    obj_s = _strip_wrappers(obj)
                    if obj_s is not None and obj_s.type == "identifier" and _text(obj_s, src) in stmt_vars:
                        q = stmt_vars[_text(obj_s, src)]
                        if mname == "bind":
                            ctx = get_scope_ctx(scope_node, ctx_box)
                            q.has_bind = True
                            q.bind_count = _count_bind_args(node, src, ctx)
                            _, _, chained_term, chain_node = _inspect_prepare_chain(node, src, ctx)
                            if chained_term:
                                q.terminal_method = chained_term
                            batch_call = _enclosing_batch_call(chain_node, scope_node, src)
                            if batch_call is not None:
                                q.in_batch = True
                                if not q.terminal_method:
                                    q.terminal_method = "batch"
                                q.in_loop = _is_inside_loop(batch_call, scope_node, src)
                            elif _is_inside_loop(chain_node, scope_node, src):
                                q.in_loop = True
                        elif mname in _D1_TERMINAL_METHODS:
                            q.terminal_method = mname
                            if _is_inside_loop(node, scope_node, src):
                                q.in_loop = True

        for ch in reversed(node.children):
            work.append(("VISIT", (ch, scope_info, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)))
    results.sort(key=lambda q: (q.line, q.column))
    return results


# ------------------------------------------------------------------
# Wrangler reconciliation (WorkerConfig + D1 Binding + Function/File)
# ------------------------------------------------------------------


def reconcile_d1_queries(
    reconciled_configs: list[ReconciledWorkerConfig],
    parsed_files: list[ParsedFile],
) -> list[ReconciledWorkerD1Queries]:
    """Reconcile extracted ``ParsedD1Query`` records per ``WorkerConfig`` scope."""
    if not reconciled_configs:
        return []

    non_test_files = [pf for pf in parsed_files if not pf.is_test_file]
    scopes = [item.config.scope for item in reconciled_configs]

    files_by_scope: dict[str, list[ParsedFile]] = {}
    for pf in non_test_files:
        owner = resolve_worker_scope(pf.path, scopes)
        if owner is not None:
            files_by_scope.setdefault(owner, []).append(pf)

    bundles: list[ReconciledWorkerD1Queries] = []
    for item in reconciled_configs:
        cfg = item.config
        wc_id = item.worker_config_id
        if cfg.parse_error:
            bundles.append(ReconciledWorkerD1Queries(worker_config_id=wc_id))
            continue

        bindings_by_name: dict[str, ReconciledBinding] = {}
        d1_bindings: dict[str, ReconciledBinding] = {}
        for b in item.bindings:
            existing = bindings_by_name.get(b.name)
            if (
                existing is None
                or (b.in_wrangler and not existing.in_wrangler)
                or (b.in_wrangler == existing.in_wrangler and not b.env and existing.env)
                or (
                    b.in_wrangler == existing.in_wrangler and bool(b.env) == bool(existing.env) and b.env < existing.env
                )
            ):
                bindings_by_name[b.name] = b
            is_d1 = b.kind == "d1" or (b.kind == "undeclared" and "D1Database" in b.env_type)
            if is_d1:
                cur_d1 = d1_bindings.get(b.name)
                if (
                    cur_d1 is None
                    or (b.in_wrangler and not cur_d1.in_wrangler)
                    or (b.in_wrangler == cur_d1.in_wrangler and not b.env and cur_d1.env)
                    or (b.in_wrangler == cur_d1.in_wrangler and bool(b.env) == bool(cur_d1.env) and b.env < cur_d1.env)
                ):
                    d1_bindings[b.name] = b

        single_d1: ReconciledBinding | None = next(iter(d1_bindings.values())) if len(d1_bindings) == 1 else None

        reconciled_queries: list[ReconciledD1Query] = []
        seen_ids: set[str] = set()

        for pf in files_by_scope.get(cfg.scope, []):
            norm_fp = normalize_path(pf.path)
            for q in pf.d1_queries:
                resolved_binding: ReconciledBinding | None = None
                binding_name = q.binding_name

                if binding_name:
                    cand = bindings_by_name.get(binding_name)
                    if cand is not None:
                        if cand.in_wrangler and cand.kind != "d1":
                            continue
                        resolved_binding = cand
                elif q.receiver_typed_d1 and single_d1 is not None:
                    resolved_binding = single_d1
                    binding_name = single_d1.name

                caller_qname = q.caller_qualified_name
                if not caller_qname:
                    caller_qname = _find_enclosing_function_qname(q.line, pf.functions, pf.classes)
                caller_node_id = f"func::{caller_qname}" if caller_qname else f"file::{norm_fp}"

                qid = f"d1_query::{norm_fp}::{q.line}:{q.column}"
                if qid in seen_ids:
                    suffix = 2
                    while f"{qid}:{suffix}" in seen_ids:
                        suffix += 1
                    qid = f"{qid}:{suffix}"
                seen_ids.add(qid)

                reconciled_queries.append(
                    ReconciledD1Query(
                        id=qid,
                        scope=cfg.scope,
                        config_file_path=cfg.file_path,
                        file_path=norm_fp,
                        line=q.line,
                        caller_qualified_name=caller_qname or norm_fp,
                        caller_node_id=caller_node_id,
                        binding_name=binding_name,
                        binding_node_id=resolved_binding.id if resolved_binding is not None else "",
                        method=q.method,
                        terminal_method=q.terminal_method,
                        in_batch=q.in_batch,
                        sql_text=q.sql_text,
                        sql_resolved=q.sql_resolved,
                        operation=q.operation,
                        tables_read=list(q.tables_read),
                        tables_written=list(q.tables_written),
                        interpolates=q.interpolates,
                        interpolation_kinds=list(q.interpolation_kinds),
                        interpolation_exprs=list(q.interpolation_exprs),
                        is_injectable=q.is_injectable,
                        has_bind=q.has_bind,
                        bind_count=q.bind_count,
                        placeholder_count=q.placeholder_count,
                        has_limit=q.has_limit,
                        in_loop=q.in_loop,
                        has_unknown_table=("unknown" in q.tables_read or "unknown" in q.tables_written),
                    )
                )

        reconciled_queries.sort(key=lambda r: (r.file_path, r.line, r.id))
        bundles.append(ReconciledWorkerD1Queries(worker_config_id=wc_id, queries=reconciled_queries))

    return bundles
