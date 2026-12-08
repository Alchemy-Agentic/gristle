"""Pure Cloudflare D1 SQL query extraction, interpolation classification, and reconciliation.

Extracts D1 queries from production JS/TS ASTs (``env.<BINDING>.prepare(...)``,
``.exec(...)``, and ``.batch([...])``, including ``c.env``, ``context.env``, ``this.env``,
destructured bindings, local aliases such as ``const db = env.DB``, and ``D1Database``-typed
parameters/fields). Never runs on test files.

Precision is the primary goal:
- Interpolated expressions are replaced with indexed placeholders (``${0}``, ``${1}``, ...)
  in ``sql_text`` and classified individually as ``identifier_helper``, ``fixed_column_list``,
  ``constant``, or ``raw_variable``.
- ``is_injectable`` is ``True`` ONLY when at least one interpolated part is ``raw_variable``.
- Safe identifier helpers (``quoteIdent(table)`` or local regex/allowlist/quote helpers),
  fixed column lists, ``?`` placeholder builders, safe ``WHERE``/``SET`` clause builders,
  and static constants/allowlist map lookups are NEVER marked injectable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from gristle.models import ParsedD1Query
from gristle.parsers.binding_uses import resolve_worker_scope
from gristle.parsers.platforms import normalize_path

if TYPE_CHECKING:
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

# Identifier quoting / validation helper function names.
_IDENT_HELPER_NAME_RE = re.compile(
    r"^(?:"
    r"(?:quote|escape|safe|validate|assert(?:Valid)?|sanitize|format|check)(?:Sql)?(?:Ident(?:ifier)?|Col(?:umn)?s?|Table(?:Name)?|Order(?:By)?|Sort(?:Column|Dir(?:ection)?)?|Field(?:Name)?)"
    r"|sqlIdent|ident"
    r")$",
    re.IGNORECASE,
)

# Placeholder-only helper function names (`placeholders(n)`, `makePlaceholders(ids)`).
_PLACEHOLDER_HELPER_NAME_RE = re.compile(
    r"^(?:make|build|create|sql|in|bind)?Placeholders?$",
    re.IGNORECASE,
)

# Constant names / shapes indicating a fixed SQL column/clause list.
_COL_LIST_NAME_RE = re.compile(
    r"(?:^|_)(?:COLS?|COLUMNS?|FIELDS?|SELECT(?:_COLS)?|CLAUSES?|CONDITIONS?|FILTERS?|SET(?:S|_CLAUSE)?|WHERE(?:_CLAUSE)?|ORDER(?:_BY)?|SORT|PLACEHOLDERS?)(?:$|_)",
    re.IGNORECASE,
)
_COMMA_IDENT_LIST_RE = re.compile(
    r"""^\s*(?:["`]?[A-Za-z_][\w.]*["`]?(?:\s+AS\s+["`]?[A-Za-z_]\w*["`]?)?\s*,\s*)+["`]?[A-Za-z_][\w.]*["`]?(?:\s+AS\s+["`]?[A-Za-z_]\w*["`]?)?\s*$""",
    re.IGNORECASE,
)
_PURE_PLACEHOLDERS_RE = re.compile(r"^\s*\?(?:\s*,\s*\?)*\s*$")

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


@dataclass(slots=True)
class ReconciledWorkerD1Queries:
    """D1 query reconciliation result for one ``WorkerConfig``."""

    worker_config_id: str
    queries: list[ReconciledD1Query] = field(default_factory=list)


# ------------------------------------------------------------------
# SQL analysis (operation, tables read/written, `?` count, LIMIT)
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
    placeholder_count = masked.count("?")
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


def _string_literal_value(node: Node, src: bytes) -> str | None:
    """Return unquoted string content if *node* is a static string or expression-less template literal."""
    node = _strip_wrappers(node) or node
    if node.type == "string":
        raw = _text(node, src)
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            return raw[1:-1]
        return raw
    if node.type == "template_string":
        parts: list[str] = []
        for ch in node.children:
            if ch.type == "template_substitution":
                return None
            if ch.type in ("string_fragment", "escape_sequence"):
                parts.append(_text(ch, src))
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
    n = _strip_wrappers(node)
    if n is None:
        return False
    if n.type == "identifier":
        name = _text(n, src)
        return (name == "env" and not env_shadowed) or (name in env_aliases)
    if n.type == "member_expression":
        prop = n.child_by_field_name("property")
        if prop is None or _text(prop, src) != "env":
            return False
        owner = n.child_by_field_name("object")
        if owner is None or _is_non_worker_env_owner(owner, src):
            return False
        return not _is_env_root(owner, src, env_aliases, env_shadowed)
    return False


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


@dataclass(slots=True)
class _ScopeContext:
    """Lexical bindings collected for one file + enclosing function scope."""

    module_consts: dict[str, Node]
    module_func_nodes: dict[str, Node]
    local_consts: dict[str, Node] = field(default_factory=dict)
    var_assignments: dict[str, list[Node]] = field(default_factory=dict)
    string_appends: dict[str, list[Node]] = field(default_factory=dict)
    array_pushes: dict[str, list[Node]] = field(default_factory=dict)
    allowlisted_vars: set[str] = field(default_factory=set)

    def lookup_const(self, name: str) -> Node | None:
        if name in self.local_consts:
            return self.local_consts[name]
        return self.module_consts.get(name)


def _is_literal_collection(node: Node | None, src: bytes) -> bool:
    """True when *node* is a literal array, ``new Set([...])``, or object/Map with all-literal values."""
    n = _strip_wrappers(node)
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
            return _is_literal_collection(named_args[0], src)
        if cname == "Map" and named_args and named_args[0].type == "array":
            entries = [c for c in named_args[0].named_children if c.type == "array"]
            return bool(entries) and all(
                len([x for x in e.named_children if x.type != "comment"]) >= 2
                and _is_scalar_literal([x for x in e.named_children if x.type != "comment"][1], src)
                for e in entries
            )
    if n.type == "call_expression":
        fn = n.child_by_field_name("function")
        args = n.child_by_field_name("arguments")
        if fn is not None and _text(fn, src) == "Object.freeze" and args is not None:
            named_args = [c for c in args.named_children if c.type != "comment"]
            if named_args:
                return _is_literal_collection(named_args[0], src)
    return False


def _is_safe_helper_body(func_node: Node, src: bytes, ctx: _ScopeContext) -> str | None:
    """Inspect a local helper function's AST body to check if it safely validates/quotes identifiers
    or builds ``?`` placeholders. Returns ``'identifier_helper'``, ``'fixed_column_list'``, or ``None``."""
    body_text = _text(func_node, src)
    # 1. Pure `?` placeholder generator (e.g. `arr.map(() => '?').join(', ')` or `Array(n).fill('?').join(',')`)
    if re.search(r"""(?:\.fill\s*\(\s*['"]\?['"]\s*\)|=>\s*['"]\?['"])\s*\.join\s*\(""", body_text):
        return "fixed_column_list"
    # 2. Identifier quoting/escaping (`replace(/"/g, '""')` or regex validation `test(...)` + throw)
    if re.search(r"""\.replace\s*\(\s*/["`]/g""", body_text):
        return "identifier_helper"
    if re.search(r"""\^\[A-Za-z0-9_.*+\-\\w]+\$""", body_text) and "throw" in body_text:
        return "identifier_helper"
    if re.search(r"""\.test\s*\(""", body_text) and "throw" in body_text:
        return "identifier_helper"
    # 3. Allowlist Set/Array/Record lookup inside the helper (with throw or literal fallback)
    for cname, cnode in ctx.module_consts.items():
        if (
            _is_literal_collection(cnode, src)
            and re.search(rf"\b{re.escape(cname)}\b", body_text)
            and ("throw" in body_text or re.search(rf"\b{re.escape(cname)}\s*\[", body_text))
        ):
            return "identifier_helper"
    return None


def _collect_allowlisted_vars(body: Node, src: bytes, ctx: _ScopeContext) -> set[str]:
    """Find variables guarded by ``if (!ALLOWED.has(x)) throw/return`` or ``if (!ALLOWED.includes(x)) throw/return``."""
    guarded: set[str] = set()

    def walk(node: Node) -> None:
        if node.type == "if_statement":
            cond = node.child_by_field_name("condition")
            conseq = node.child_by_field_name("consequence")
            if cond is not None and conseq is not None:
                ctext = _text(conseq, src)
                if "throw" in ctext or "return" in ctext:
                    cond_text = _text(cond, src)
                    for m in re.finditer(r"!\s*([A-Za-z_]\w*)\.(?:has|includes)\(\s*([A-Za-z_]\w*)\s*\)", cond_text):
                        coll_name, var_name = m.group(1), m.group(2)
                        cnode = ctx.lookup_const(coll_name)
                        if cnode is not None and _is_literal_collection(cnode, src):
                            guarded.add(var_name)
        for ch in node.children:
            if ch.type not in _FUNC_SCOPE_NODES:
                walk(ch)

    walk(body)
    return guarded


def _collect_function_scope_bindings(
    func_node: Node,
    src: bytes,
    module_consts: dict[str, Node],
    module_func_nodes: dict[str, Node],
) -> _ScopeContext:
    """Collect local ``const``/``let`` bindings, ``+=`` appends, array ``.push()`` calls, and allowlist guards."""
    ctx = _ScopeContext(module_consts=module_consts, module_func_nodes=module_func_nodes)
    body = func_node.child_by_field_name("body") or func_node

    def walk(node: Node) -> None:
        if node.type == "lexical_declaration":
            is_const = bool(node.children) and _text(node.children[0], src) == "const"
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
                if n_node is not None and n_node.type == "identifier" and v_node is not None:
                    vname = _text(n_node, src)
                    if is_const:
                        ctx.local_consts[vname] = v_node
                    ctx.var_assignments.setdefault(vname, []).append(v_node)
                if v_node is not None:
                    walk(v_node)
            return

        if node.type == "variable_declaration":
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
                if n_node is not None and n_node.type == "identifier" and v_node is not None:
                    ctx.var_assignments.setdefault(_text(n_node, src), []).append(v_node)
                if v_node is not None:
                    walk(v_node)
            return

        if node.type == "augmented_assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            op = _text(node.child_by_field_name("operator"), src)
            if left is not None and left.type == "identifier" and right is not None and op == "+=":
                ctx.string_appends.setdefault(_text(left, src), []).append(right)
            if right is not None:
                walk(right)
            return

        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                vname = _text(left, src)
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
                walk(right)
            return

        if node.type == "call_expression":
            fn = _strip_wrappers(node.child_by_field_name("function"))
            args = node.child_by_field_name("arguments")
            if fn is not None and fn.type == "member_expression" and args is not None:
                obj = _strip_wrappers(fn.child_by_field_name("object"))
                prop = fn.child_by_field_name("property")
                if obj is not None and obj.type == "identifier" and prop is not None and _text(prop, src) == "push":
                    arr_name = _text(obj, src)
                    for arg in args.named_children:
                        if arg.type != "comment":
                            ctx.array_pushes.setdefault(arr_name, []).append(arg)

        for ch in node.children:
            if ch.type not in _FUNC_SCOPE_NODES:
                walk(ch)

    walk(body)
    ctx.allowlisted_vars = _collect_allowlisted_vars(body, src, ctx)
    return ctx


def _classify_expr(
    expr: Node | None,
    src: bytes,
    ctx: _ScopeContext,
    *,
    var_name_hint: str = "",
    depth: int = 0,
    visiting: frozenset[str] = frozenset(),
) -> str:
    """Classify one expression interpolated into a D1 SQL string.

    Returns one of: ``'identifier_helper'``, ``'fixed_column_list'``, ``'constant'``,
    or ``'raw_variable'``.
    """
    if depth > 6:
        return "raw_variable"
    n = _strip_wrappers(expr)
    if n is None:
        return "raw_variable"

    # 1. Scalar literals
    if _is_scalar_literal(n, src):
        lit_val = _string_literal_value(n, src)
        if lit_val is not None and (
            _PURE_PLACEHOLDERS_RE.match(lit_val)
            or _COMMA_IDENT_LIST_RE.match(lit_val)
            or (var_name_hint and _COL_LIST_NAME_RE.search(var_name_hint))
        ):
            return "fixed_column_list"
        return "constant"

    # 2. Template string inside an interpolated variable (`const where = \`WHERE ${clauses.join(' AND ')}\``)
    if n.type == "template_string":
        sub_kinds: list[str] = []
        for ch in n.children:
            if ch.type == "template_substitution":
                inner = [c for c in ch.named_children if c.type != "comment"]
                if not inner:
                    return "raw_variable"
                sub_kinds.append(_classify_expr(inner[0], src, ctx, depth=depth + 1, visiting=visiting))
        if not sub_kinds:
            return "constant"
        if "raw_variable" in sub_kinds:
            return "raw_variable"
        if "fixed_column_list" in sub_kinds:
            return "fixed_column_list"
        if "identifier_helper" in sub_kinds:
            return "identifier_helper"
        return "constant"

    # 3. Binary expression (`a + b`, `a ?? b`, `a || b`)
    if n.type == "binary_expression":
        op = _text(n.child_by_field_name("operator"), src)
        left = n.child_by_field_name("left")
        right = n.child_by_field_name("right")
        if op in ("+", "??", "||"):
            lk = _classify_expr(left, src, ctx, depth=depth + 1, visiting=visiting)
            rk = _classify_expr(right, src, ctx, depth=depth + 1, visiting=visiting)
            if "raw_variable" in (lk, rk):
                return "raw_variable"
            if "fixed_column_list" in (lk, rk):
                return "fixed_column_list"
            if "identifier_helper" in (lk, rk):
                return "identifier_helper"
            return "constant"
        return "raw_variable"

    # 4. Ternary expression (`cond ? 'DESC' : 'ASC'` or `clauses.length ? \`WHERE ...\` : ''`)
    if n.type == "ternary_expression":
        conseq = n.child_by_field_name("consequence")
        alt = n.child_by_field_name("alternative")
        ck = _classify_expr(conseq, src, ctx, depth=depth + 1, visiting=visiting)
        ak = _classify_expr(alt, src, ctx, depth=depth + 1, visiting=visiting)
        if "raw_variable" in (ck, ak):
            return "raw_variable"
        if "fixed_column_list" in (ck, ak):
            return "fixed_column_list"
        if "identifier_helper" in (ck, ak):
            return "identifier_helper"
        return "constant"

    # 5. Call expressions (identifier helpers, `.join()`, `.fill('?')`, `Map.get()`)
    if n.type == "call_expression":
        fn = _strip_wrappers(n.child_by_field_name("function"))
        args = n.child_by_field_name("arguments")
        if fn is None:
            return "raw_variable"

        # 5a. Direct identifier/placeholder helper call: `quoteIdent(table)`, `placeholders(n)`
        callee_name = ""
        if fn.type == "identifier":
            callee_name = _text(fn, src)
        elif fn.type == "member_expression":
            prop = fn.child_by_field_name("property")
            if prop is not None:
                callee_name = _text(prop, src)

        if callee_name and _IDENT_HELPER_NAME_RE.match(callee_name):
            return "identifier_helper"
        if callee_name and _PLACEHOLDER_HELPER_NAME_RE.match(callee_name):
            return "fixed_column_list"

        # Local same-file helper function AST check
        if callee_name and callee_name in ctx.module_func_nodes:
            helper_kind = _is_safe_helper_body(ctx.module_func_nodes[callee_name], src, ctx)
            if helper_kind is not None:
                return helper_kind

        # 5b. Method calls: `.join(...)`, `.get(...)` on const Map
        if fn.type == "member_expression":
            obj = _strip_wrappers(fn.child_by_field_name("object"))
            prop = fn.child_by_field_name("property")
            mname = _text(prop, src) if prop is not None else ""

            if mname == "join" and obj is not None:
                # Separator must be absent or a static string literal.
                if args is not None:
                    arg_nodes = [c for c in args.named_children if c.type != "comment"]
                    if arg_nodes and _string_literal_value(arg_nodes[0], src) is None:
                        return "raw_variable"
                return _classify_joined_array(obj, src, ctx, depth=depth + 1, visiting=visiting)

            if mname == "get" and obj is not None and obj.type == "identifier":
                cnode = ctx.lookup_const(_text(obj, src))
                if cnode is not None and _is_literal_collection(cnode, src):
                    return "constant"

        return "raw_variable"

    # 6. Subscript or property lookup into a `const` literal map/object/array (`SORT_MAP[key]`, `COLS.id`)
    if n.type in ("subscript_expression", "member_expression"):
        obj = _strip_wrappers(n.child_by_field_name("object"))
        if obj is not None and obj.type == "identifier":
            cnode = ctx.lookup_const(_text(obj, src))
            if cnode is not None and _is_literal_collection(cnode, src):
                return "constant"
        return "raw_variable"

    # 7. Identifier reference (`COLS`, `whereClause`, `orderDir`, `statusFilter`)
    if n.type == "identifier":
        name = _text(n, src)
        if name in visiting:
            return "raw_variable"
        if name in ctx.allowlisted_vars:
            return "constant"

        next_visiting = visiting | {name}
        # Check local `const` or `let` assignments in the enclosing function first.
        assigns = ctx.var_assignments.get(name)
        appends = ctx.string_appends.get(name, [])
        if assigns:
            kinds = [
                _classify_expr(a, src, ctx, var_name_hint=name, depth=depth + 1, visiting=next_visiting)
                for a in assigns
            ]
            kinds.extend(
                _classify_expr(ap, src, ctx, var_name_hint=name, depth=depth + 1, visiting=next_visiting)
                for ap in appends
            )
            if "raw_variable" in kinds:
                return "raw_variable"
            if "fixed_column_list" in kinds:
                return "fixed_column_list"
            if "identifier_helper" in kinds:
                return "identifier_helper"
            return "constant"

        # Module-level `const`
        mod_init = ctx.module_consts.get(name)
        if mod_init is not None:
            return _classify_expr(mod_init, src, ctx, var_name_hint=name, depth=depth + 1, visiting=next_visiting)

        return "raw_variable"

    return "raw_variable"


def _classify_joined_array(
    arr_node: Node,
    src: bytes,
    ctx: _ScopeContext,
    *,
    depth: int,
    visiting: frozenset[str],
) -> str:
    """Classify ``<arr_node>.join(sep)`` as ``fixed_column_list`` if every element is provably safe."""
    n = _strip_wrappers(arr_node)
    if n is None:
        return "raw_variable"

    # Inline array literal: `['id', 'title'].join(', ')`
    if n.type == "array":
        elems = [c for c in n.named_children if c.type != "comment"]
        if not elems:
            return "fixed_column_list"
        kinds = [_classify_expr(e, src, ctx, depth=depth + 1, visiting=visiting) for e in elems]
        return "raw_variable" if "raw_variable" in kinds else "fixed_column_list"

    # Local or module array variable (`const clauses = []; clauses.push('status = ?'); clauses.join(' AND ')`)
    if n.type == "identifier":
        name = _text(n, src)
        if name in visiting:
            return "raw_variable"
        init = ctx.lookup_const(name)
        if init is None and name in ctx.var_assignments and len(ctx.var_assignments[name]) == 1:
            init = ctx.var_assignments[name][0]
        if init is None:
            return "raw_variable"
        init_n = _strip_wrappers(init)
        if init_n is None or init_n.type != "array":
            # Could be `const placeholders = ids.map(() => '?')` -> recurse!
            return _classify_joined_array(init, src, ctx, depth=depth + 1, visiting=visiting | {name})
        elems = [c for c in init_n.named_children if c.type != "comment"]
        pushes = ctx.array_pushes.get(name, [])
        all_items = elems + pushes
        if not all_items:
            return "fixed_column_list"
        kinds = [_classify_expr(e, src, ctx, depth=depth + 1, visiting=visiting | {name}) for e in all_items]
        return "raw_variable" if "raw_variable" in kinds else "fixed_column_list"

    # Chain methods on arrays: `.fill('?')`, `.map(cb)`, `Array.from(..., () => '?')`, `Object.keys(CONST)`
    if n.type == "call_expression":
        fn = _strip_wrappers(n.child_by_field_name("function"))
        args = n.child_by_field_name("arguments")
        if fn is not None and fn.type == "member_expression" and args is not None:
            prop = fn.child_by_field_name("property")
            mname = _text(prop, src) if prop is not None else ""
            arg_nodes = [c for c in args.named_children if c.type != "comment"]

            if mname == "fill" and arg_nodes:
                return (
                    "fixed_column_list"
                    if _classify_expr(arg_nodes[0], src, ctx, depth=depth + 1, visiting=visiting) != "raw_variable"
                    else "raw_variable"
                )

            if mname == "map" and arg_nodes:
                cb = _strip_wrappers(arg_nodes[0])
                if cb is not None and cb.type in ("arrow_function", "function_expression", "function"):
                    return _classify_map_callback(cb, src, ctx, depth=depth + 1, visiting=visiting)
                # `cols.map(quoteIdent).join(', ')`
                if cb is not None and cb.type == "identifier":
                    cb_name = _text(cb, src)
                    if _IDENT_HELPER_NAME_RE.match(cb_name):
                        return "fixed_column_list"
                    if cb_name in ctx.module_func_nodes and _is_safe_helper_body(
                        ctx.module_func_nodes[cb_name], src, ctx
                    ):
                        return "fixed_column_list"

            if mname == "from" and len(arg_nodes) >= 2:
                cb = _strip_wrappers(arg_nodes[1])
                if cb is not None and cb.type in ("arrow_function", "function_expression", "function"):
                    return _classify_map_callback(cb, src, ctx, depth=depth + 1, visiting=visiting)

            if mname == "filter":
                obj = fn.child_by_field_name("object")
                if obj is not None:
                    return _classify_joined_array(obj, src, ctx, depth=depth + 1, visiting=visiting)

    return "raw_variable"


def _classify_map_callback(
    cb: Node,
    src: bytes,
    ctx: _ScopeContext,
    *,
    depth: int,
    visiting: frozenset[str],
) -> str:
    """Return ``fixed_column_list`` if a ``.map(cb)`` callback returns only static literals or safe helpers."""
    body = cb.child_by_field_name("body")
    if body is None:
        return "raw_variable"
    if body.type != "statement_block":
        return (
            "fixed_column_list"
            if _classify_expr(body, src, ctx, depth=depth + 1, visiting=visiting) != "raw_variable"
            else "raw_variable"
        )
    returns: list[Node] = []

    def find_returns(node: Node) -> None:
        if node.type == "return_statement":
            for ch in node.named_children:
                if ch.type != "comment":
                    returns.append(ch)
                    break
            return
        for ch in node.children:
            if ch.type not in _FUNC_SCOPE_NODES:
                find_returns(ch)

    find_returns(body)
    if not returns:
        return "raw_variable"
    kinds = [_classify_expr(r, src, ctx, depth=depth + 1, visiting=visiting) for r in returns]
    return "raw_variable" if "raw_variable" in kinds else "fixed_column_list"


# ------------------------------------------------------------------
# SQL expression flattener (`sql_text` + interpolation list)
# ------------------------------------------------------------------


def _flatten_sql_expr(
    node: Node | None,
    src: bytes,
    ctx: _ScopeContext,
    *,
    resolve_var: bool = True,
    depth: int = 0,
    visiting: frozenset[str] = frozenset(),
) -> list[str | Node]:
    """Flatten a SQL argument expression into static text chunks and dynamic expression AST nodes.

    When ``resolve_var=True`` (top-level ``db.prepare(sql)``), resolves a local SQL variable
    and its ``+=`` appends into segments. Inside ``+`` concatenation (``resolve_var=False``),
    non-literal operands (including ``const`` column lists or raw variables) stay as dynamic
    expression nodes so they are recorded as explicit placeholders and classified individually.
    """
    if depth > 6:
        return []
    n = _strip_wrappers(node)
    if n is None:
        return []

    # Plain string literal
    lit = _string_literal_value(n, src)
    if lit is not None:
        return [lit]

    # Template literal with `${expr}` substitutions
    if n.type == "template_string":
        parts: list[str | Node] = []
        for ch in n.children:
            if ch.type in ("string_fragment", "escape_sequence"):
                parts.append(_text(ch, src))
            elif ch.type == "template_substitution":
                inner = [c for c in ch.named_children if c.type != "comment"]
                if inner:
                    parts.append(inner[0])
        return parts

    # String concatenation: `a + b`
    if n.type == "binary_expression" and _text(n.child_by_field_name("operator"), src) == "+":
        left = n.child_by_field_name("left")
        right = n.child_by_field_name("right")
        l_parts = _flatten_sql_expr(left, src, ctx, resolve_var=False, depth=depth + 1, visiting=visiting)
        r_parts = _flatten_sql_expr(right, src, ctx, resolve_var=False, depth=depth + 1, visiting=visiting)
        if not l_parts and left is not None:
            l_parts = [left]
        if not r_parts and right is not None:
            r_parts = [right]
        return l_parts + r_parts

    # Static array join: `['SELECT id', 'FROM tasks', 'WHERE id = ?'].join(' ')`
    if resolve_var and n.type == "call_expression":
        fn = _strip_wrappers(n.child_by_field_name("function"))
        args = n.child_by_field_name("arguments")
        if fn is not None and fn.type == "member_expression":
            obj = _strip_wrappers(fn.child_by_field_name("object"))
            prop = fn.child_by_field_name("property")
            if obj is not None and obj.type == "array" and prop is not None and _text(prop, src) == "join":
                sep = ","
                if args is not None:
                    arg_nodes = [c for c in args.named_children if c.type != "comment"]
                    if arg_nodes:
                        maybe_sep = _string_literal_value(arg_nodes[0], src)
                        if maybe_sep is None:
                            return []
                        sep = maybe_sep
                out: list[str | Node] = []
                elems = [c for c in obj.named_children if c.type != "comment"]
                for idx, elem in enumerate(elems):
                    if idx > 0:
                        out.append(sep)
                    ep = _flatten_sql_expr(elem, src, ctx, resolve_var=False, depth=depth + 1, visiting=visiting)
                    out.extend(ep if ep else [elem])
                return out

    # Local SQL variable (`const sql = ...; db.prepare(sql)` or `let sql = '...'; sql += '...'`)
    if resolve_var and n.type == "identifier":
        vname = _text(n, src)
        if vname in visiting:
            return []
        next_v = visiting | {vname}
        init = ctx.lookup_const(vname)
        if init is None and vname in ctx.var_assignments and ctx.var_assignments[vname]:
            init = ctx.var_assignments[vname][0]
        if init is None:
            return []  # Function parameter or external opaque SQL string
        parts = _flatten_sql_expr(init, src, ctx, resolve_var=True, depth=depth + 1, visiting=next_v)
        for append_rhs in ctx.string_appends.get(vname, []):
            ap = _flatten_sql_expr(append_rhs, src, ctx, resolve_var=False, depth=depth + 1, visiting=next_v)
            parts.extend(ap if ap else [append_rhs])
        return parts

    return []


def _build_sql_and_interpolations(
    sql_arg: Node | None,
    src: bytes,
    ctx: _ScopeContext,
) -> tuple[str, bool, list[str], list[str], bool]:
    """Build normalized ``sql_text`` with ``${0}`` placeholders and classify each interpolated expression."""
    raw_parts = _flatten_sql_expr(sql_arg, src, ctx)
    if not raw_parts:
        return "", False, [], [], False

    text_chunks: list[str] = []
    interp_kinds: list[str] = []
    interp_exprs: list[str] = []

    for part in raw_parts:
        if isinstance(part, str):
            text_chunks.append(part)
        else:
            idx = len(interp_kinds)
            kind = _classify_expr(part, src, ctx)
            expr_text = " ".join(_text(part, src).split())[:_MAX_EXPR_LEN]
            interp_kinds.append(kind)
            interp_exprs.append(expr_text)
            text_chunks.append(f"${{{idx}}}")

    sql_text = " ".join("".join(text_chunks).split())[:_MAX_SQL_LEN]
    interpolates = bool(interp_kinds)
    is_injectable = "raw_variable" in interp_kinds
    return sql_text, interpolates, interp_kinds, interp_exprs, is_injectable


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
            # Check whether this callback is passed to `.map`/`.forEach`/etc.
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


def _collect_module_consts_and_funcs(root: Node, src: bytes) -> tuple[dict[str, Node], dict[str, Node]]:
    consts: dict[str, Node] = {}
    funcs: dict[str, Node] = {}

    def record_decl(node: Node) -> None:
        if node.type == "lexical_declaration":
            is_const = bool(node.children) and _text(node.children[0], src) == "const"
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                n_node = ch.child_by_field_name("name")
                v_node = ch.child_by_field_name("value")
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

    for child in root.children:
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is not None:
                record_decl(decl)
        else:
            record_decl(child)

    return consts, funcs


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
                # Look for `this.db = env.DB;`
                def walk_ctor(n: Node) -> None:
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
                    for ch in n.children:
                        walk_ctor(ch)

                walk_ctor(mbody)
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


def extract_d1_queries_from_ast(
    root: Node,
    src: bytes,
    file_path: str,
    functions: list[ParsedFunction],
    classes: list[ParsedClass],
) -> list[ParsedD1Query]:
    """Extract all Cloudflare D1 queries from one production JS/TS AST."""
    module_consts, module_func_nodes = _collect_module_consts_and_funcs(root, src)
    results: list[ParsedD1Query] = []

    # Map (start_line, end_line) of each ParsedFunction so nested route handlers get
    # their own scope boundary for `in_loop` and local variable tracking.
    parsed_func_lines: dict[tuple[int, int], str] = {}
    for fn in functions:
        parsed_func_lines[(fn.start_line, fn.end_line)] = fn.qualified_name
    for cls in classes:
        for m in cls.methods:
            parsed_func_lines[(m.start_line, m.end_line)] = m.qualified_name

    def extract_in_scope(
        scope_node: Node,
        scope_qname: str,
        env_aliases: set[str],
        env_shadowed: bool,
        binding_aliases: dict[str, str],
        d1_typed_vars: set[str],
        d1_this_props: dict[str, str | None],
    ) -> None:
        ctx = _collect_function_scope_bindings(scope_node, src, module_consts, module_func_nodes)
        stmt_vars: dict[str, ParsedD1Query] = {}
        batch_array_vars: dict[str, list[ParsedD1Query]] = {}

        def walk(
            node: Node,
            cur_env: set[str],
            cur_shadow: bool,
            cur_bind: dict[str, str],
            cur_d1: set[str],
            cur_this: dict[str, str | None],
        ) -> None:
            # Enter class declarations to capture `this.db` fields
            if node.type in ("class_declaration", "abstract_class_declaration", "class"):
                cls_props = _extract_class_d1_props(node, src)
                body = node.child_by_field_name("body")
                if body is not None:
                    for ch in body.children:
                        walk(ch, cur_env, cur_shadow, cur_bind, cur_d1, cls_props)
                return

            # Nested function scope
            if node != scope_node and node.type in _FUNC_SCOPE_NODES:
                n_env, n_shadow, n_bind, n_d1 = _apply_params(node, src, cur_env, cur_shadow, cur_bind, cur_d1)
                span_key = (node.start_point[0] + 1, node.end_point[0] + 1)
                if span_key in parsed_func_lines:
                    # Independent ParsedFunction (named function, class method, inline route handler):
                    # analyze with its own ScopeContext and loop boundary.
                    extract_in_scope(node, parsed_func_lines[span_key], n_env, n_shadow, n_bind, n_d1, cur_this)
                    return
                body = node.child_by_field_name("body")
                if body is not None:
                    walk(body, n_env, n_shadow, n_bind, n_d1, cur_this)
                return

            if node.type == "statement_block" and node != scope_node:
                b_env = set(cur_env)
                b_bind = dict(cur_bind)
                b_d1 = set(cur_d1)
                for ch in node.children:
                    walk(ch, b_env, cur_shadow, b_bind, b_d1, cur_this)
                return

            # Track `const db = env.DB`, `const { DB } = c.env`, `const stmt = db.prepare(...)`,
            # `const stmts = items.map(x => db.prepare(...))`
            if node.type == "variable_declarator":
                name_node = node.child_by_field_name("name")
                val_node = node.child_by_field_name("value")
                type_node = node.child_by_field_name("type")
                before_len = len(results)
                if val_node is not None:
                    walk(val_node, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)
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

                        # Track prepared statement or statement-array variable
                        if len(added) == 1:
                            vn = _strip_wrappers(val_node)
                            if vn is not None and vn.type == "call_expression":
                                stmt_vars[vname] = added[0]
                            elif vn is not None and vn.type == "array":
                                batch_array_vars[vname] = list(added)
                            else:
                                batch_array_vars[vname] = list(added)
                        elif len(added) > 1:
                            batch_array_vars[vname] = list(added)
                        elif val_node is not None:
                            # Handle `const bound = stmt.bind(x)`
                            vn = _strip_wrappers(val_node)
                            if vn is not None and vn.type == "call_expression":
                                fn = _strip_wrappers(vn.child_by_field_name("function"))
                                if fn is not None and fn.type == "member_expression":
                                    obj = _strip_wrappers(fn.child_by_field_name("object"))
                                    bind_prop = fn.child_by_field_name("property")
                                    if (
                                        obj is not None
                                        and obj.type == "identifier"
                                        and bind_prop is not None
                                        and _text(bind_prop, src) == "bind"
                                        and _text(obj, src) in stmt_vars
                                    ):
                                        stmt_vars[vname] = stmt_vars[_text(obj, src)]
                return

            if node.type == "call_expression":
                fn = _strip_wrappers(node.child_by_field_name("function"))
                args = node.child_by_field_name("arguments")
                if fn is not None and fn.type == "member_expression" and args is not None:
                    obj = fn.child_by_field_name("object")
                    call_prop = fn.child_by_field_name("property")
                    mname = _text(call_prop, src) if call_prop is not None else ""
                    arg_nodes = [c for c in args.named_children if c.type != "comment"]

                    # 1. `db.prepare(sql)` or `db.exec(sql)`
                    if mname in ("prepare", "exec") and arg_nodes:
                        resolved_b = _extract_binding_from_expr(
                            obj, src, cur_env, cur_shadow, cur_bind, cur_d1, cur_this
                        )
                        if resolved_b is not None:
                            bname, is_d1_typed = resolved_b
                            sql_text, interps, kinds, exprs, is_inj = _build_sql_and_interpolations(
                                arg_nodes[0], src, ctx
                            )
                            op, reads, writes, ph_count, has_limit = analyze_d1_sql(sql_text)
                            if mname == "prepare":
                                has_bind, bind_count, terminal, chain_node = _inspect_prepare_chain(node, src, ctx)
                                batch_call = _enclosing_batch_call(chain_node, scope_node, src)
                                in_batch = batch_call is not None
                                if in_batch and not terminal:
                                    terminal = "batch"
                                # A `.prepare()` inside `db.batch(items.map(...))` executes in ONE batch call;
                                # only mark `in_loop=True` if the `.batch(...)` call itself sits inside a loop.
                                in_loop = (
                                    _is_inside_loop(batch_call, scope_node, src)
                                    if batch_call is not None
                                    else _is_inside_loop(chain_node, scope_node, src)
                                )
                            else:
                                has_bind, bind_count, terminal, in_batch = False, 0, "exec", False
                                in_loop = _is_inside_loop(node, scope_node, src)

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
                            return

                    # 2. `stmts.push(stmt)` / `stmts.push(db.prepare(...).bind(...))`
                    if mname == "push" and obj is not None:
                        obj_s = _strip_wrappers(obj)
                        if obj_s is not None and obj_s.type == "identifier":
                            arr_name = _text(obj_s, src)
                            before_len = len(results)
                            for a in arg_nodes:
                                walk(a, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)
                                a_s = _strip_wrappers(a)
                                if a_s is not None and a_s.type == "identifier" and _text(a_s, src) in stmt_vars:
                                    batch_array_vars.setdefault(arr_name, []).append(stmt_vars[_text(a_s, src)])
                            for q in results[before_len:]:
                                batch_array_vars.setdefault(arr_name, []).append(q)
                            return

                    # 3. `db.batch([s1, s2])` or `db.batch(stmts)` — link tracked stmt vars / arrays
                    if mname == "batch" and arg_nodes:
                        resolved_b = _extract_binding_from_expr(
                            obj, src, cur_env, cur_shadow, cur_bind, cur_d1, cur_this
                        )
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
                            # Still walk children so inline `db.prepare(...)` inside `db.batch([...])` are visited!
                            for ch in args.children:
                                walk(ch, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)
                            return

                    # 4. Separate `stmt.bind(...)` / `stmt.bind(...).all()` / `stmt.all()` / `.first()` / `.run()` / `.raw()`
                    if obj is not None:
                        obj_s = _strip_wrappers(obj)
                        if obj_s is not None and obj_s.type == "identifier" and _text(obj_s, src) in stmt_vars:
                            q = stmt_vars[_text(obj_s, src)]
                            if mname == "bind":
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

            for ch in node.children:
                walk(ch, cur_env, cur_shadow, cur_bind, cur_d1, cur_this)

        body = scope_node.child_by_field_name("body") if scope_node != root else root
        if body is not None:
            walk(body, env_aliases, env_shadowed, binding_aliases, d1_typed_vars, d1_this_props)

    extract_in_scope(root, "", set(), False, {}, set(), {})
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

        # Map binding name -> Binding node (prefer top-level env="" over named envs).
        bindings_by_name: dict[str, ReconciledBinding] = {}
        d1_bindings: dict[str, ReconciledBinding] = {}
        for b in item.bindings:
            existing = bindings_by_name.get(b.name)
            if existing is None or (b.in_wrangler and not existing.in_wrangler) or (not b.env and existing.env):
                bindings_by_name[b.name] = b
            is_d1 = b.kind == "d1" or (b.kind == "undeclared" and "D1Database" in b.env_type)
            if is_d1:
                cur_d1 = d1_bindings.get(b.name)
                if cur_d1 is None or (b.in_wrangler and not cur_d1.in_wrangler) or (not b.env and cur_d1.env):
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
                        # Skip non-D1 wrangler bindings (e.g. a KV/R2/DO/Queue binding that happens to have .exec/.batch)
                        if cand.in_wrangler and cand.kind != "d1":
                            continue
                        resolved_binding = cand
                elif q.receiver_typed_d1 and single_d1 is not None:
                    resolved_binding = single_d1
                    binding_name = single_d1.name

                # Re-check innermost enclosing function in case WorkerEntryPoint synthesized inline handlers
                # after `parse_file` ran.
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
                    )
                )

        reconciled_queries.sort(key=lambda r: (r.file_path, r.line, r.id))
        bundles.append(ReconciledWorkerD1Queries(worker_config_id=wc_id, queries=reconciled_queries))

    return bundles
