"""Pure Cloudflare D1 SQLite migration parser, schema replayer, and query-to-table linker.

Reads ordered ``*.sql`` migration files from each D1 binding's ``migrations_dir`` (defaulting
to ``migrations/`` relative to the declaring wrangler config folder, with optional
``migrations_pattern`` support), replays DDL statements in Cloudflare Wrangler's exact
numeric-then-lexical migration order (``@cloudflare/workers-utils@0.63.0`` /
``wrangler@4.172.1``), and produces the final ``D1Table`` and ``D1Column`` schema linked to
the D1 ``Binding``.

Soundness principle:
- Unknown, oversized, or unparseable SQL (including ``CREATE TABLE ... AS SELECT``,
  ``CREATE VIRTUAL TABLE``, ``CREATE VIEW``, ``ROLLBACK`` / ``ROLLBACK TO``, unsupported
  ``ALTER TABLE`` clauses, syntax errors, unclosed quotes/parens, invalid ``migrations_pattern``,
  or ``ALTER``/``CREATE INDEX`` targeting a missing table or column) is NEVER guessed — it is
  recorded explicitly in ``unresolved_migrations`` (setting ``migrations_resolved = False``, and
  ``sql_resolved = False`` on any affected table).
- ``D1Query`` table references are linked to matching ``D1Table`` nodes (``READS_D1_TABLE`` /
  ``WRITES_D1_TABLE``). Interpolated table names (``"unknown"``) record ``has_unknown_table = True``.
  Concrete table names absent from the binding's migrations record ``missing_tables_read`` /
  ``missing_tables_written`` ONLY when ``migrations_resolved`` is ``True`` and the name did not
  appear in an unresolved ``CREATE`` statement; otherwise they are recorded in ``unverified_tables``
  rather than reported missing.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from gristle.config import settings
from gristle.ingestion.textio import read_text_file
from gristle.parsers.platforms import normalize_path

if TYPE_CHECKING:
    from gristle.parsers.binding_uses import ReconciledBinding, ReconciledWorkerConfig
    from gristle.parsers.d1_queries import ReconciledD1Query, ReconciledWorkerD1Queries

# ------------------------------------------------------------------
# Data models
# ------------------------------------------------------------------


@dataclass(slots=True)
class D1ColumnState:
    """Mutable column state while replaying D1 SQL migrations."""

    name: str
    col_type: str = ""
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    indexed: bool = False
    has_default: bool = False
    default_value: str = ""
    references: str = ""
    file_path: str = ""
    renamed_from: str = ""


@dataclass(slots=True)
class D1IndexState:
    """One active SQLite index on a ``D1Table``."""

    name: str
    unique: bool
    columns: list[str]
    file_path: str = ""

    def signature(self) -> str:
        cols = ", ".join(self.columns)
        return f"UNIQUE {self.name}({cols})" if self.unique else f"{self.name}({cols})"


@dataclass(slots=True)
class D1TableState:
    """Mutable table state while replaying D1 SQL migrations."""

    name: str
    created_in: str
    last_modified_in: str
    migration_files: list[str] = field(default_factory=list)
    columns: list[D1ColumnState] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    unique_constraints: list[list[str]] = field(default_factory=list)
    index_defs: list[D1IndexState] = field(default_factory=list)
    without_rowid: bool = False
    strict: bool = False
    sql_resolved: bool = True
    _col_index: dict[str, D1ColumnState] = field(default_factory=dict, repr=False)
    _migration_file_set: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        if self.columns and not self._col_index:
            for col in self.columns:
                self._col_index[col.name.lower()] = col
        if self.migration_files and not self._migration_file_set:
            self._migration_file_set.update(self.migration_files)

    def record_migration(self, file_path: str) -> None:
        self.last_modified_in = file_path
        if file_path not in self._migration_file_set:
            self._migration_file_set.add(file_path)
            self.migration_files.append(file_path)

    def find_column(self, col_name: str) -> D1ColumnState | None:
        return self._col_index.get(col_name.lower())

    def add_column(self, col: D1ColumnState) -> None:
        self.columns.append(col)
        self._col_index[col.name.lower()] = col

    def rename_column(self, col: D1ColumnState, new_name: str) -> None:
        old_lower = col.name.lower()
        self._col_index.pop(old_lower, None)
        col.name = new_name
        self._col_index[new_name.lower()] = col

    def drop_column(self, col_name: str) -> None:
        drop_lower = col_name.lower()
        self._col_index.pop(drop_lower, None)
        self.columns = [c for c in self.columns if c.name.lower() != drop_lower]

    def recompute_indexed_flags(self) -> None:
        indexed_cols: set[str] = set()
        for pk in self.primary_key:
            indexed_cols.add(pk.lower())
        for ucols in self.unique_constraints:
            for ucol in ucols:
                if "(" not in ucol:
                    indexed_cols.add(ucol.lower())
        for idx in self.index_defs:
            for idx_col in idx.columns:
                # Only mark bare column names (not functional expressions like `lower(email)`).
                if "(" not in idx_col:
                    indexed_cols.add(idx_col.lower())
        for col in self.columns:
            col.indexed = col.primary_key or col.unique or (col.name.lower() in indexed_cols)


@dataclass(slots=True)
class UnresolvedMigrationStmt:
    """One SQL migration statement that could not be parsed or safely applied."""

    file_path: str
    line: int
    statement: str
    reason: str

    def format_entry(self) -> str:
        snippet = " ".join(self.statement.split())[:120]
        return (
            f"{self.file_path}:{self.line}: {self.reason} ({snippet})"
            if snippet
            else f"{self.file_path}:{self.line}: {self.reason}"
        )


@dataclass(slots=True)
class ReconciledD1Column:
    """Final ``D1Column`` node ready for graph ingestion."""

    id: str
    name: str
    table_name: str
    scope: str
    binding_name: str
    file_path: str
    col_type: str
    nullable: bool
    primary_key: bool
    unique: bool
    indexed: bool
    has_default: bool
    default_value: str
    references: str
    ordinal: int
    renamed_from: str


@dataclass(slots=True)
class ReconciledD1Table:
    """Final ``D1Table`` node ready for graph ingestion."""

    id: str
    name: str
    scope: str
    config_file_path: str
    binding_name: str
    binding_node_id: str
    database_name: str
    migrations_dir: str
    file_path: str
    created_in: str
    last_modified_in: str
    migration_files: list[str]
    primary_key: list[str]
    indexes: list[str]
    index_names: list[str]
    without_rowid: bool
    strict: bool
    sql_resolved: bool
    columns: list[ReconciledD1Column] = field(default_factory=list)


@dataclass(slots=True)
class ReconciledBindingD1Schema:
    """Replayed D1 migration schema for one D1 ``Binding``."""

    binding_id: str
    binding_name: str
    database_name: str
    scope: str
    config_file_path: str
    migrations_dir: str
    migrations_pattern: str = ""
    migration_files: list[str] = field(default_factory=list)
    tables: list[ReconciledD1Table] = field(default_factory=list)
    dropped_tables: list[str] = field(default_factory=list)
    unresolved_migrations: list[UnresolvedMigrationStmt] = field(default_factory=list)
    unresolved_created_tables: list[str] = field(default_factory=list)
    migrations_resolved: bool = True


@dataclass(slots=True)
class D1MigrationReplayResult:
    """Complete result of replaying ordered D1 SQL migration files."""

    tables: list[D1TableState]
    dropped_tables: list[str]
    unresolved_migrations: list[UnresolvedMigrationStmt]
    unresolved_created_tables: list[str]


@dataclass(slots=True)
class ReconciledWorkerD1Tables:
    """D1 table reconciliation bundle for one ``WorkerConfig``."""

    worker_config_id: str
    bindings: list[ReconciledBindingD1Schema] = field(default_factory=list)


# ------------------------------------------------------------------
# SQLite tokenizer & statement splitter
# ------------------------------------------------------------------


@dataclass(slots=True)
class _Tok:
    kind: str  # WORD | QIDENT | STRING | NUMBER | PUNCT | ERROR
    value: str  # Raw value (for QIDENT, unquoted value; for WORD, text as written)
    upper: str  # Uppercase value for WORD ("" otherwise)
    line: int
    start: int
    end: int


def _tokenize_sql(sql: str) -> list[_Tok]:
    """Scan SQLite SQL into tokens while skipping comments and catching unterminated literals."""
    tokens: list[_Tok] = []
    i = 0
    n = len(sql)
    line = 1

    while i < n:
        ch = sql[i]
        # Whitespace
        if ch in (" ", "\t", "\r", "\n", "\f", "\v"):
            if ch == "\n":
                line += 1
            i += 1
            continue

        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            start_pos = i
            start_line = line
            i += 2
            closed = False
            while i < n:
                if sql[i] == "\n":
                    line += 1
                    i += 1
                    continue
                if sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                i += 1
            if not closed:
                tokens.append(_Tok("ERROR", "Unterminated block comment", "", start_line, start_pos, n))
            continue

        # SQLite blob literal (X'...' or x'...')
        if ch in ("x", "X") and i + 1 < n and sql[i + 1] == "'":
            start_pos = i
            start_line = line
            i += 2
            buf_blob: list[str] = [ch, "'"]
            closed = False
            while i < n:
                c = sql[i]
                if c == "\n":
                    line += 1
                if c == "'":
                    buf_blob.append("'")
                    i += 1
                    closed = True
                    break
                buf_blob.append(c)
                i += 1
            if not closed:
                tokens.append(_Tok("ERROR", "Unterminated blob literal", "", start_line, start_pos, n))
            else:
                tokens.append(_Tok("STRING", "".join(buf_blob), "", start_line, start_pos, i))
            continue

        # Single-quoted string literal ('...' with '' escape)
        if ch == "'":
            start_pos = i
            start_line = line
            i += 1
            buf: list[str] = ["'"]
            closed = False
            while i < n:
                c = sql[i]
                if c == "\n":
                    line += 1
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        buf.append("''")
                        i += 2
                        continue
                    buf.append("'")
                    i += 1
                    closed = True
                    break
                buf.append(c)
                i += 1
            if not closed:
                tokens.append(_Tok("ERROR", "Unterminated string literal", "", start_line, start_pos, n))
            else:
                tokens.append(_Tok("STRING", "".join(buf), "", start_line, start_pos, i))
            continue

        # Double-quoted or backtick-quoted identifier ("..." or `...`)
        if ch in ('"', "`"):
            quote = ch
            start_pos = i
            start_line = line
            i += 1
            ident_buf: list[str] = []
            closed = False
            while i < n:
                c = sql[i]
                if c == "\n":
                    line += 1
                if c == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        ident_buf.append(quote)
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                ident_buf.append(c)
                i += 1
            if not closed:
                tokens.append(_Tok("ERROR", f"Unterminated quoted identifier ({quote})", "", start_line, start_pos, n))
            else:
                tokens.append(_Tok("QIDENT", "".join(ident_buf), "", start_line, start_pos, i))
            continue

        # Bracket-quoted identifier ([...])
        if ch == "[":
            start_pos = i
            start_line = line
            i += 1
            ident_buf = []
            closed = False
            while i < n:
                c = sql[i]
                if c == "\n":
                    line += 1
                if c == "]":
                    i += 1
                    closed = True
                    break
                ident_buf.append(c)
                i += 1
            if not closed:
                tokens.append(_Tok("ERROR", "Unterminated bracket identifier", "", start_line, start_pos, n))
            else:
                tokens.append(_Tok("QIDENT", "".join(ident_buf), "", start_line, start_pos, i))
            continue

        # Number literal (digits or hex 0x...)
        if ch.isdigit():
            start_pos = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] == "."):
                i += 1
            tokens.append(_Tok("NUMBER", sql[start_pos:i], "", line, start_pos, i))
            continue

        # Identifier or keyword
        if ch.isalpha() or ch == "_":
            start_pos = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$")):
                i += 1
            word = sql[start_pos:i]
            tokens.append(_Tok("WORD", word, word.upper(), line, start_pos, i))
            continue

        # Punctuation / operators
        tokens.append(_Tok("PUNCT", ch, "", line, i, i + 1))
        i += 1

    return tokens


def _is_create_trigger_prefix(stmt: list[_Tok]) -> bool:
    if len(stmt) < 2 or stmt[0].upper != "CREATE":
        return False
    idx = 1
    if idx < len(stmt) and stmt[idx].upper in ("TEMP", "TEMPORARY"):
        idx += 1
    return idx < len(stmt) and stmt[idx].upper == "TRIGGER"


def _split_statements(sql: str, file_path: str) -> tuple[list[tuple[list[_Tok], str]], list[UnresolvedMigrationStmt]]:
    """Split *sql* into token lists per statement, handling triggers (``BEGIN ... END``) and errors."""
    tokens = _tokenize_sql(sql)
    stmts: list[tuple[list[_Tok], str]] = []
    errors: list[UnresolvedMigrationStmt] = []

    cur: list[_Tok] = []
    paren_depth = 0
    paren_error = False
    in_trigger_body = False
    case_depth = 0

    for tok in tokens:
        if tok.kind == "ERROR":
            snippet = sql[tok.start : min(len(sql), tok.start + 120)]
            errors.append(UnresolvedMigrationStmt(file_path, tok.line, snippet, tok.value))
            cur = []
            paren_depth = 0
            paren_error = False
            in_trigger_body = False
            case_depth = 0
            continue

        if tok.kind == "PUNCT" and tok.value == "(":
            paren_depth += 1
            cur.append(tok)
            continue
        if tok.kind == "PUNCT" and tok.value == ")":
            if paren_depth == 0:
                paren_error = True
            else:
                paren_depth -= 1
            cur.append(tok)
            continue

        if not in_trigger_body and tok.upper == "BEGIN" and _is_create_trigger_prefix(cur):
            in_trigger_body = True
            case_depth = 0
            cur.append(tok)
            continue

        if in_trigger_body:
            if tok.upper == "CASE":
                case_depth += 1
            elif tok.upper == "END":
                if case_depth > 0:
                    case_depth -= 1
                else:
                    in_trigger_body = False
            cur.append(tok)
            continue

        if tok.kind == "PUNCT" and tok.value == ";" and paren_depth == 0:
            if cur:
                raw = sql[cur[0].start : cur[-1].end]
                if paren_error:
                    errors.append(
                        UnresolvedMigrationStmt(file_path, cur[0].line, raw, "Unbalanced parentheses in SQL statement")
                    )
                else:
                    stmts.append((cur, raw))
                cur = []
                paren_error = False
            continue

        cur.append(tok)

    if cur:
        raw = sql[cur[0].start : cur[-1].end]
        if paren_depth != 0 or paren_error:
            errors.append(
                UnresolvedMigrationStmt(file_path, cur[0].line, raw, "Unbalanced parentheses in SQL statement")
            )
        elif in_trigger_body:
            errors.append(
                UnresolvedMigrationStmt(file_path, cur[0].line, raw, "Unterminated CREATE TRIGGER BEGIN...END block")
            )
        else:
            stmts.append((cur, raw))

    return stmts, errors


# ------------------------------------------------------------------
# SQLite DDL parsers (CREATE TABLE, ALTER TABLE, CREATE/DROP INDEX, DROP TABLE)
# ------------------------------------------------------------------

_COL_CONSTRAINT_STARTERS: frozenset[str] = frozenset(
    {
        "CONSTRAINT",
        "PRIMARY",
        "NOT",
        "NULL",
        "UNIQUE",
        "CHECK",
        "DEFAULT",
        "COLLATE",
        "REFERENCES",
        "GENERATED",
        "AS",
    }
)
_TABLE_CONSTRAINT_STARTERS: frozenset[str] = frozenset({"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN"})
_DISALLOWED_UNQUOTED_NAMES: frozenset[str] = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "TABLE",
        "INDEX",
        "CREATE",
        "ALTER",
        "DROP",
        "INSERT",
        "UPDATE",
        "DELETE",
        "PRIMARY",
        "FOREIGN",
        "REFERENCES",
        "CONSTRAINT",
        "CHECK",
        "UNIQUE",
        "DEFAULT",
        "NOT",
        "NULL",
        "AS",
        "ON",
        "TO",
        "INTO",
        "VALUES",
        "SET",
        "AND",
        "OR",
    }
)
_BENIGN_NON_DDL_STARTERS: frozenset[str] = frozenset(
    {
        "PRAGMA",
        "BEGIN",
        "COMMIT",
        "END",
        "SAVEPOINT",
        "RELEASE",
        "INSERT",
        "REPLACE",
        "UPDATE",
        "DELETE",
        "WITH",
        "ANALYZE",
        "VACUUM",
    }
)


def _is_ident_tok(tok: _Tok, *, allow_keyword: bool = False) -> bool:
    if tok.kind == "QIDENT":
        return bool(tok.value)
    if tok.kind == "WORD":
        return allow_keyword or tok.upper not in _DISALLOWED_UNQUOTED_NAMES
    return False


def _parse_qualified_name(tokens: list[_Tok], pos: int) -> tuple[str | None, str | None, int]:
    """Parse ``[schema.]name`` at *pos*. Returns ``(schema_or_none, name_or_none, next_pos)``."""
    if pos >= len(tokens) or not _is_ident_tok(tokens[pos]):
        return None, None, pos
    first = tokens[pos].value
    if pos + 2 < len(tokens) and tokens[pos + 1].kind == "PUNCT" and tokens[pos + 1].value == ".":
        if not _is_ident_tok(tokens[pos + 2]):
            return None, None, pos
        return first, tokens[pos + 2].value, pos + 3
    return None, first, pos + 1


def _find_matching_paren(tokens: list[_Tok], open_pos: int) -> int:
    """Given ``tokens[open_pos] == '('``, return index of matching ``')'``, or ``-1``."""
    if open_pos >= len(tokens) or tokens[open_pos].kind != "PUNCT" or tokens[open_pos].value != "(":
        return -1
    depth = 0
    for idx in range(open_pos, len(tokens)):
        if tokens[idx].kind == "PUNCT":
            if tokens[idx].value == "(":
                depth += 1
            elif tokens[idx].value == ")":
                depth -= 1
                if depth == 0:
                    return idx
    return -1


def _split_top_level_tokens(tokens: list[_Tok]) -> list[list[_Tok]]:
    """Split *tokens* on top-level commas (outside nested parentheses)."""
    groups: list[list[_Tok]] = []
    cur: list[_Tok] = []
    depth = 0
    for tok in tokens:
        if tok.kind == "PUNCT":
            if tok.value == "(":
                depth += 1
            elif tok.value == ")":
                depth -= 1
            elif tok.value == "," and depth == 0:
                groups.append(cur)
                cur = []
                continue
        cur.append(tok)
    if cur:
        groups.append(cur)
    return groups


def _format_tokens(tokens: list[_Tok]) -> str:
    """Join tokens into a clean readable SQL fragment."""
    out: list[str] = []
    for tok in tokens:
        if tok.kind == "PUNCT" and tok.value in ("(", ")", ",", "."):
            if tok.value in (")", ",", ".") and out and out[-1] == " ":
                out.pop()
            out.append(tok.value)
            if tok.value == ",":
                out.append(" ")
        else:
            if out and out[-1] not in ("(", ".", " "):
                out.append(" ")
            out.append(tok.value)
    return "".join(out).strip()


def _skip_on_conflict(tokens: list[_Tok], pos: int) -> int:
    if (
        pos + 2 < len(tokens)
        and tokens[pos].upper == "ON"
        and tokens[pos + 1].upper == "CONFLICT"
        and tokens[pos + 2].upper in ("ROLLBACK", "ABORT", "FAIL", "IGNORE", "REPLACE")
    ):
        return pos + 3
    return pos


def _parse_fk_clause(tokens: list[_Tok], pos: int) -> tuple[str | None, int]:
    """Parse ``REFERENCES <tbl> [(<cols>)] [ON DELETE/UPDATE ...] [MATCH ...] [[NOT] DEFERRABLE ...]``."""
    if pos >= len(tokens) or tokens[pos].upper != "REFERENCES":
        return None, pos
    pos += 1
    schema, ref_tbl, pos = _parse_qualified_name(tokens, pos)
    if ref_tbl is None or (schema and schema.lower() != "main"):
        return None, pos
    ref_cols: list[str] = []
    if pos < len(tokens) and tokens[pos].kind == "PUNCT" and tokens[pos].value == "(":
        close_idx = _find_matching_paren(tokens, pos)
        if close_idx < 0:
            return None, pos
        for grp in _split_top_level_tokens(tokens[pos + 1 : close_idx]):
            if grp and _is_ident_tok(grp[0], allow_keyword=True):
                ref_cols.append(grp[0].value)
        pos = close_idx + 1

    # Consume optional FK action/deferrable modifiers
    while pos < len(tokens):
        up = tokens[pos].upper
        if up == "ON" and pos + 2 < len(tokens) and tokens[pos + 1].upper in ("DELETE", "UPDATE"):
            pos += 2
            if pos + 1 < len(tokens) and (
                (tokens[pos].upper == "SET" and tokens[pos + 1].upper in ("NULL", "DEFAULT"))
                or (tokens[pos].upper == "NO" and tokens[pos + 1].upper == "ACTION")
            ):
                pos += 2
            elif tokens[pos].upper in ("CASCADE", "RESTRICT"):
                pos += 1
            else:
                break
        elif up == "MATCH" and pos + 1 < len(tokens):
            pos += 2
        elif up == "NOT" and pos + 1 < len(tokens) and tokens[pos + 1].upper == "DEFERRABLE":
            pos += 2
            if (
                pos + 1 < len(tokens)
                and tokens[pos].upper == "INITIALLY"
                and tokens[pos + 1].upper in ("DEFERRED", "IMMEDIATE")
            ):
                pos += 2
        elif up == "DEFERRABLE":
            pos += 1
            if (
                pos + 1 < len(tokens)
                and tokens[pos].upper == "INITIALLY"
                and tokens[pos + 1].upper in ("DEFERRED", "IMMEDIATE")
            ):
                pos += 2
        else:
            break

    ref_str = (
        f"{ref_tbl}.{ref_cols[0]}"
        if len(ref_cols) == 1
        else (f"{ref_tbl}({', '.join(ref_cols)})" if ref_cols else ref_tbl)
    )
    return ref_str, pos


def _parse_column_def(tokens: list[_Tok], file_path: str) -> tuple[D1ColumnState | None, str]:
    """Parse one SQLite column definition strictly. Returns ``(column_or_none, error_reason)``."""
    if not tokens:
        return None, "Empty column definition"
    if not _is_ident_tok(tokens[0], allow_keyword=True):
        return None, f"Invalid column name '{tokens[0].value}'"

    col = D1ColumnState(name=tokens[0].value, file_path=file_path)
    pos = 1

    # Optional type name (may be multi-word or parameterized, e.g. `VARCHAR(255)`, `DECIMAL(10, 2)`, `DOUBLE PRECISION`)
    type_toks: list[_Tok] = []
    while pos < len(tokens) and tokens[pos].upper not in _COL_CONSTRAINT_STARTERS:
        tok = tokens[pos]
        if tok.kind == "PUNCT" and tok.value == "(":
            close_idx = _find_matching_paren(tokens, pos)
            if close_idx < 0:
                return None, f"Unbalanced parentheses in type for column '{col.name}'"
            type_toks.extend(tokens[pos : close_idx + 1])
            pos = close_idx + 1
            break
        if tok.kind in ("WORD", "QIDENT"):
            type_toks.append(tok)
            pos += 1
        else:
            return None, f"Unexpected token '{tok.value}' in column '{col.name}' type"
    col.col_type = _format_tokens(type_toks)

    # Column constraints
    while pos < len(tokens):
        up = tokens[pos].upper
        if up == "CONSTRAINT":
            if pos + 1 >= len(tokens) or not _is_ident_tok(tokens[pos + 1], allow_keyword=True):
                return None, f"Missing constraint name on column '{col.name}'"
            pos += 2
            continue

        if up == "PRIMARY":
            if pos + 1 >= len(tokens) or tokens[pos + 1].upper != "KEY":
                return None, f"Expected KEY after PRIMARY on column '{col.name}'"
            col.primary_key = True
            col.nullable = False
            pos += 2
            if pos < len(tokens) and tokens[pos].upper in ("ASC", "DESC"):
                pos += 1
            pos = _skip_on_conflict(tokens, pos)
            if pos < len(tokens) and tokens[pos].upper == "AUTOINCREMENT":
                pos += 1
            continue

        if up == "NOT":
            if pos + 1 >= len(tokens) or tokens[pos + 1].upper != "NULL":
                return None, f"Expected NULL after NOT on column '{col.name}'"
            col.nullable = False
            pos += 2
            pos = _skip_on_conflict(tokens, pos)
            continue

        if up == "NULL":
            if not col.primary_key:
                col.nullable = True
            pos += 1
            continue

        if up == "UNIQUE":
            col.unique = True
            pos += 1
            pos = _skip_on_conflict(tokens, pos)
            continue

        if up == "CHECK":
            if pos + 1 >= len(tokens) or tokens[pos + 1].value != "(":
                return None, f"Expected '(' after CHECK on column '{col.name}'"
            close_idx = _find_matching_paren(tokens, pos + 1)
            if close_idx < 0:
                return None, f"Unbalanced parentheses in CHECK on column '{col.name}'"
            pos = close_idx + 1
            continue

        if up == "DEFAULT":
            pos += 1
            if pos >= len(tokens):
                return None, f"Missing value after DEFAULT on column '{col.name}'"
            col.has_default = True
            if tokens[pos].kind == "PUNCT" and tokens[pos].value == "(":
                close_idx = _find_matching_paren(tokens, pos)
                if close_idx < 0:
                    return None, f"Unbalanced parentheses in DEFAULT on column '{col.name}'"
                col.default_value = _format_tokens(tokens[pos : close_idx + 1])
                pos = close_idx + 1
            elif (
                tokens[pos].kind == "PUNCT"
                and tokens[pos].value in ("+", "-")
                and pos + 1 < len(tokens)
                and tokens[pos + 1].kind == "NUMBER"
            ):
                col.default_value = f"{tokens[pos].value}{tokens[pos + 1].value}"
                pos += 2
            elif tokens[pos].kind in ("STRING", "NUMBER", "WORD"):
                col.default_value = tokens[pos].value
                pos += 1
            else:
                return None, f"Unexpected DEFAULT token '{tokens[pos].value}' on column '{col.name}'"
            continue

        if up == "COLLATE":
            if pos + 1 >= len(tokens) or not _is_ident_tok(tokens[pos + 1], allow_keyword=True):
                return None, f"Missing collation name on column '{col.name}'"
            pos += 2
            continue

        if up == "REFERENCES":
            ref_str, new_pos = _parse_fk_clause(tokens, pos)
            if ref_str is None:
                return None, f"Malformed REFERENCES clause on column '{col.name}'"
            col.references = ref_str
            pos = new_pos
            continue

        if up == "GENERATED" or up == "AS":
            if up == "GENERATED":
                if pos + 2 >= len(tokens) or tokens[pos + 1].upper != "ALWAYS" or tokens[pos + 2].upper != "AS":
                    return None, f"Malformed GENERATED column clause on '{col.name}'"
                pos += 3
            else:
                pos += 1
            if pos >= len(tokens) or tokens[pos].value != "(":
                return None, f"Expected '(' in generated column expression on '{col.name}'"
            close_idx = _find_matching_paren(tokens, pos)
            if close_idx < 0:
                return None, f"Unbalanced parentheses in generated column on '{col.name}'"
            pos = close_idx + 1
            if pos < len(tokens) and tokens[pos].upper in ("STORED", "VIRTUAL"):
                pos += 1
            continue

        return None, f"Unsupported column constraint token '{tokens[pos].value}' on column '{col.name}'"

    return col, ""


def _parse_indexed_column_list(tokens: list[_Tok]) -> list[str] | None:
    """Parse ``col1 [COLLATE x] [ASC|DESC], col2 ...`` inside parentheses."""
    groups = _split_top_level_tokens(tokens)
    if not groups:
        return None
    cols: list[str] = []
    for grp in groups:
        if not grp:
            return None
        # Strip trailing ASC/DESC and COLLATE <name>
        end = len(grp)
        if end > 1 and grp[end - 1].upper in ("ASC", "DESC"):
            end -= 1
        if end > 2 and grp[end - 2].upper == "COLLATE":
            end -= 2
        trimmed = grp[:end]
        if not trimmed:
            return None
        if len(trimmed) == 1 and _is_ident_tok(trimmed[0], allow_keyword=True):
            cols.append(trimmed[0].value)
        else:
            cols.append(_format_tokens(trimmed))
    return cols


def _apply_create_table(
    tokens: list[_Tok],
    raw: str,
    file_path: str,
    tables: dict[str, D1TableState],
    dropped_names: set[str],
    unresolved: list[UnresolvedMigrationStmt],
    unresolved_created: dict[str, str] | None = None,
) -> str | None:
    line = tokens[0].line
    pos = 1
    is_temp = False
    if pos < len(tokens) and tokens[pos].upper in ("TEMP", "TEMPORARY"):
        is_temp = True
        pos += 1
    if pos >= len(tokens) or tokens[pos].upper != "TABLE":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Malformed CREATE TABLE statement"))
        return None
    pos += 1

    if_not_exists = False
    if (
        pos + 2 < len(tokens)
        and tokens[pos].upper == "IF"
        and tokens[pos + 1].upper == "NOT"
        and tokens[pos + 2].upper == "EXISTS"
    ):
        if_not_exists = True
        pos += 3

    schema, table_name, pos = _parse_qualified_name(tokens, pos)
    if table_name is None:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, "Missing or invalid table name in CREATE TABLE")
        )
        return None
    if schema and schema.lower() not in ("main", "temp"):
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Unsupported schema prefix '{schema}' in CREATE TABLE")
        )
        return None
    if is_temp or (schema and schema.lower() == "temp"):
        return None  # Session-local TEMP table does not persist in D1 schema.

    def _record_unresolved_table() -> None:
        if unresolved_created is not None and table_name is not None:
            unresolved_created.setdefault(table_name.lower(), table_name)

    if pos >= len(tokens):
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"Incomplete CREATE TABLE '{table_name}'"))
        _record_unresolved_table()
        return None
    if tokens[pos].upper == "AS":
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"CREATE TABLE '{table_name}' AS SELECT has dynamic columns")
        )
        _record_unresolved_table()
        return None
    if tokens[pos].kind != "PUNCT" or tokens[pos].value != "(":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"Expected '(' in CREATE TABLE '{table_name}'"))
        _record_unresolved_table()
        return None

    close_idx = _find_matching_paren(tokens, pos)
    if close_idx < 0:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Unbalanced parentheses in CREATE TABLE '{table_name}'")
        )
        _record_unresolved_table()
        return None

    body_tokens = tokens[pos + 1 : close_idx]
    tail_tokens = tokens[close_idx + 1 :]

    # Validate optional table options (`WITHOUT ROWID`, `STRICT`)
    without_rowid = False
    strict = False
    tpos = 0
    while tpos < len(tail_tokens):
        if tail_tokens[tpos].kind == "PUNCT" and tail_tokens[tpos].value == ",":
            tpos += 1
            continue
        if (
            tpos + 1 < len(tail_tokens)
            and tail_tokens[tpos].upper == "WITHOUT"
            and tail_tokens[tpos + 1].upper == "ROWID"
        ):
            without_rowid = True
            tpos += 2
            continue
        if tail_tokens[tpos].upper == "STRICT":
            strict = True
            tpos += 1
            continue
        unresolved.append(
            UnresolvedMigrationStmt(
                file_path,
                line,
                raw,
                f"Unsupported table option '{tail_tokens[tpos].value}' in CREATE TABLE '{table_name}'",
            )
        )
        _record_unresolved_table()
        return None

    if body_tokens and body_tokens[-1].kind == "PUNCT" and body_tokens[-1].value == ",":
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Trailing comma in CREATE TABLE '{table_name}'")
        )
        _record_unresolved_table()
        return None

    elements = _split_top_level_tokens(body_tokens)
    if not elements:
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"CREATE TABLE '{table_name}' has no columns"))
        _record_unresolved_table()
        return None

    tkey = table_name.lower()
    if tkey in tables:
        if if_not_exists:
            return None
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"CREATE TABLE '{table_name}' already exists"))
        tables[tkey].sql_resolved = False
        return tkey

    table = D1TableState(
        name=table_name,
        created_in=file_path,
        last_modified_in=file_path,
        migration_files=[file_path],
        without_rowid=without_rowid,
        strict=strict,
    )

    pending_table_pks: list[str] = []
    pending_table_uniques: list[list[str]] = []
    pending_table_fks: list[tuple[list[str], str]] = []

    for elem in elements:
        if not elem:
            unresolved.append(
                UnresolvedMigrationStmt(file_path, line, raw, f"Empty element in CREATE TABLE '{table_name}'")
            )
            table.sql_resolved = False
            continue
        first_up = elem[0].upper
        is_table_constraint = first_up in _TABLE_CONSTRAINT_STARTERS and not (
            first_up == "CONSTRAINT" and len(elem) < 3
        )
        # Note: a column could theoretically be named `check` / `unique` only if quoted (`QIDENT`),
        # which has `upper == ""`, so `first_up in _TABLE_CONSTRAINT_STARTERS` never misclassifies quoted cols!
        if is_table_constraint:
            cpos = 0
            if elem[cpos].upper == "CONSTRAINT":
                if cpos + 1 >= len(elem) or not _is_ident_tok(elem[cpos + 1], allow_keyword=True):
                    unresolved.append(
                        UnresolvedMigrationStmt(file_path, elem[0].line, raw, f"Malformed CONSTRAINT in '{table_name}'")
                    )
                    table.sql_resolved = False
                    continue
                cpos += 2
            if cpos >= len(elem):
                unresolved.append(
                    UnresolvedMigrationStmt(file_path, elem[0].line, raw, f"Empty CONSTRAINT in '{table_name}'")
                )
                table.sql_resolved = False
                continue
            kw = elem[cpos].upper
            if (
                kw == "PRIMARY"
                and cpos + 2 < len(elem)
                and elem[cpos + 1].upper == "KEY"
                and elem[cpos + 2].value == "("
            ):
                c_close = _find_matching_paren(elem, cpos + 2)
                if c_close < 0:
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed PRIMARY KEY in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
                    continue
                cols = _parse_indexed_column_list(elem[cpos + 3 : c_close])
                after = _skip_on_conflict(elem, c_close + 1)
                if not cols or after != len(elem):
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed PRIMARY KEY in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
                    continue
                pending_table_pks.extend(cols)
            elif kw == "UNIQUE" and cpos + 1 < len(elem) and elem[cpos + 1].value == "(":
                c_close = _find_matching_paren(elem, cpos + 1)
                if c_close < 0:
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed UNIQUE constraint in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
                    continue
                cols = _parse_indexed_column_list(elem[cpos + 2 : c_close])
                after = _skip_on_conflict(elem, c_close + 1)
                if not cols or after != len(elem):
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed UNIQUE constraint in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
                    continue
                pending_table_uniques.append(cols)
            elif (
                kw == "FOREIGN"
                and cpos + 2 < len(elem)
                and elem[cpos + 1].upper == "KEY"
                and elem[cpos + 2].value == "("
            ):
                c_close = _find_matching_paren(elem, cpos + 2)
                if c_close < 0:
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed FOREIGN KEY in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
                    continue
                fk_cols = _parse_indexed_column_list(elem[cpos + 3 : c_close])
                ref_str, after = _parse_fk_clause(elem, c_close + 1)
                if fk_cols and ref_str and after == len(elem):
                    pending_table_fks.append((fk_cols, ref_str))
                else:
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed FOREIGN KEY REFERENCES in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
            elif kw == "CHECK" and cpos + 1 < len(elem) and elem[cpos + 1].value == "(":
                c_close = _find_matching_paren(elem, cpos + 1)
                if c_close < 0 or c_close + 1 != len(elem):
                    unresolved.append(
                        UnresolvedMigrationStmt(
                            file_path, elem[0].line, raw, f"Malformed CHECK constraint in '{table_name}'"
                        )
                    )
                    table.sql_resolved = False
            else:
                unresolved.append(
                    UnresolvedMigrationStmt(
                        file_path, elem[0].line, raw, f"Unsupported table constraint '{kw}' in '{table_name}'"
                    )
                )
                table.sql_resolved = False
            continue

        col, err = _parse_column_def(elem, file_path)
        if col is None:
            unresolved.append(UnresolvedMigrationStmt(file_path, elem[0].line, raw, f"In table '{table_name}': {err}"))
            table.sql_resolved = False
            continue
        if table.find_column(col.name) is not None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path, elem[0].line, raw, f"Duplicate column '{col.name}' in CREATE TABLE '{table_name}'"
                )
            )
            table.sql_resolved = False
            continue
        table.add_column(col)
        if col.primary_key:
            table.primary_key.append(col.name)

    for pk_col_name in pending_table_pks:
        c = table.find_column(pk_col_name)
        if c is None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path, line, raw, f"PRIMARY KEY references unknown column '{pk_col_name}' in '{table_name}'"
                )
            )
            table.sql_resolved = False
            continue
        c.primary_key = True
        c.nullable = False
        if c.name not in table.primary_key:
            table.primary_key.append(c.name)

    for ucols in pending_table_uniques:
        resolved_ucols: list[str] = []
        valid_u = True
        for ucol_name in ucols:
            c = table.find_column(ucol_name)
            if c is None:
                unresolved.append(
                    UnresolvedMigrationStmt(
                        file_path, line, raw, f"UNIQUE references unknown column '{ucol_name}' in '{table_name}'"
                    )
                )
                table.sql_resolved = False
                valid_u = False
                continue
            resolved_ucols.append(c.name)
        if valid_u and resolved_ucols:
            if len(resolved_ucols) == 1:
                c = table.find_column(resolved_ucols[0])
                if c is not None:
                    c.unique = True
            else:
                table.unique_constraints.append(resolved_ucols)

    for fk_cols, ref_str in pending_table_fks:
        for fk_col in fk_cols:
            c = table.find_column(fk_col)
            if c is None:
                unresolved.append(
                    UnresolvedMigrationStmt(
                        file_path, line, raw, f"FOREIGN KEY references unknown column '{fk_col}' in '{table_name}'"
                    )
                )
                table.sql_resolved = False
                continue
            if not c.references:
                c.references = ref_str

    if not table.columns:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"CREATE TABLE '{table_name}' parsed 0 columns")
        )
        _record_unresolved_table()
        return None

    tables[tkey] = table
    dropped_names.discard(tkey)
    return tkey


def _apply_alter_table(
    tokens: list[_Tok],
    raw: str,
    file_path: str,
    tables: dict[str, D1TableState],
    dropped_names: set[str],
    unresolved: list[UnresolvedMigrationStmt],
) -> str | None:
    line = tokens[0].line
    if len(tokens) < 4 or tokens[1].upper != "TABLE":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Malformed ALTER TABLE statement"))
        return None

    schema, table_name, pos = _parse_qualified_name(tokens, 2)
    if table_name is None or (schema and schema.lower() != "main"):
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Invalid table name in ALTER TABLE"))
        return None

    tkey = table_name.lower()
    table = tables.get(tkey)
    if table is None:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"ALTER TABLE references unknown table '{table_name}'")
        )
        return None

    if pos >= len(tokens):
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Missing action in ALTER TABLE '{table_name}'")
        )
        table.sql_resolved = False
        return tkey

    action = tokens[pos].upper

    # 1. ALTER TABLE <t> ADD [COLUMN] <col_def>
    if action == "ADD":
        cpos = pos + 1
        if cpos < len(tokens) and tokens[cpos].upper == "COLUMN":
            cpos += 1
        col, err = _parse_column_def(tokens[cpos:], file_path)
        if col is None:
            unresolved.append(
                UnresolvedMigrationStmt(file_path, line, raw, f"ALTER TABLE '{table_name}' ADD COLUMN: {err}")
            )
            table.sql_resolved = False
            return tkey
        if table.find_column(col.name) is not None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path, line, raw, f"ALTER TABLE '{table_name}' ADD COLUMN duplicate '{col.name}'"
                )
            )
            table.sql_resolved = False
            return tkey
        table.add_column(col)
        if col.primary_key and col.name not in table.primary_key:
            table.primary_key.append(col.name)
        table.record_migration(file_path)
        return tkey

    # 2. ALTER TABLE <t> RENAME [COLUMN] <old> TO <new> | ALTER TABLE <t> RENAME TO <new_table>
    if action == "RENAME":
        if pos + 2 < len(tokens) and tokens[pos + 1].upper == "TO":
            if pos + 3 != len(tokens) or not _is_ident_tok(tokens[pos + 2]):
                unresolved.append(
                    UnresolvedMigrationStmt(file_path, line, raw, f"Malformed ALTER TABLE '{table_name}' RENAME TO")
                )
                table.sql_resolved = False
                return tkey
            new_table_name = tokens[pos + 2].value
            new_key = new_table_name.lower()
            if new_key != tkey and new_key in tables:
                unresolved.append(
                    UnresolvedMigrationStmt(
                        file_path,
                        line,
                        raw,
                        f"ALTER TABLE '{table_name}' RENAME TO existing table '{new_table_name}'",
                    )
                )
                table.sql_resolved = False
                tables[new_key].sql_resolved = False
                return tkey
            del tables[tkey]
            table.name = new_table_name
            table.record_migration(file_path)
            tables[new_key] = table
            dropped_names.discard(new_key)
            return new_key

        cpos = pos + 1
        if cpos < len(tokens) and tokens[cpos].upper == "COLUMN":
            cpos += 1
        if (
            cpos + 2 >= len(tokens)
            or cpos + 3 != len(tokens)
            or not _is_ident_tok(tokens[cpos], allow_keyword=True)
            or tokens[cpos + 1].upper != "TO"
            or not _is_ident_tok(tokens[cpos + 2], allow_keyword=True)
        ):
            unresolved.append(
                UnresolvedMigrationStmt(file_path, line, raw, f"Malformed ALTER TABLE '{table_name}' RENAME COLUMN")
            )
            table.sql_resolved = False
            return tkey
        old_col_name = tokens[cpos].value
        new_col_name = tokens[cpos + 2].value
        col_obj = table.find_column(old_col_name)
        if col_obj is None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path, line, raw, f"ALTER TABLE '{table_name}' RENAME COLUMN unknown column '{old_col_name}'"
                )
            )
            table.sql_resolved = False
            return tkey
        if new_col_name.lower() != old_col_name.lower() and table.find_column(new_col_name) is not None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path,
                    line,
                    raw,
                    f"ALTER TABLE '{table_name}' RENAME COLUMN to existing column '{new_col_name}'",
                )
            )
            table.sql_resolved = False
            return tkey
        prev_name = col_obj.name
        if not col_obj.renamed_from:
            col_obj.renamed_from = prev_name
        table.rename_column(col_obj, new_col_name)
        col_obj.file_path = file_path
        table.primary_key = [new_col_name if pk.lower() == prev_name.lower() else pk for pk in table.primary_key]
        table.unique_constraints = [
            [new_col_name if u.lower() == prev_name.lower() else u for u in uc] for uc in table.unique_constraints
        ]
        for idx in table.index_defs:
            idx.columns = [new_col_name if c.lower() == prev_name.lower() else c for c in idx.columns]
        table.record_migration(file_path)
        return tkey

    # 3. ALTER TABLE <t> DROP [COLUMN] <col>
    if action == "DROP":
        cpos = pos + 1
        if cpos < len(tokens) and tokens[cpos].upper == "COLUMN":
            cpos += 1
        if cpos >= len(tokens) or cpos + 1 != len(tokens) or not _is_ident_tok(tokens[cpos], allow_keyword=True):
            unresolved.append(
                UnresolvedMigrationStmt(file_path, line, raw, f"Malformed ALTER TABLE '{table_name}' DROP COLUMN")
            )
            table.sql_resolved = False
            return tkey
        drop_col_name = tokens[cpos].value
        col_obj = table.find_column(drop_col_name)
        if col_obj is None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path, line, raw, f"ALTER TABLE '{table_name}' DROP COLUMN unknown column '{drop_col_name}'"
                )
            )
            table.sql_resolved = False
            return tkey
        drop_lower = drop_col_name.lower()
        referenced_in_index = any(
            "(" not in idx_col and idx_col.lower() == drop_lower for idx in table.index_defs for idx_col in idx.columns
        )
        referenced_in_unique = any(u.lower() == drop_lower for uc in table.unique_constraints for u in uc)
        if col_obj.primary_key or col_obj.unique or referenced_in_index or referenced_in_unique:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path,
                    line,
                    raw,
                    f"ALTER TABLE '{table_name}' DROP COLUMN '{drop_col_name}' blocked by PK/UNIQUE/index",
                )
            )
            table.sql_resolved = False
            return tkey
        table.drop_column(drop_col_name)
        table.primary_key = [pk for pk in table.primary_key if pk.lower() != drop_lower]
        table.record_migration(file_path)
        return tkey

    unresolved.append(
        UnresolvedMigrationStmt(
            file_path, line, raw, f"Unsupported ALTER TABLE '{table_name}' clause '{tokens[pos].value}'"
        )
    )
    table.sql_resolved = False
    return tkey


def _apply_create_index(
    tokens: list[_Tok],
    raw: str,
    file_path: str,
    tables: dict[str, D1TableState],
    unresolved: list[UnresolvedMigrationStmt],
) -> None:
    line = tokens[0].line
    pos = 1
    unique = False
    if pos < len(tokens) and tokens[pos].upper == "UNIQUE":
        unique = True
        pos += 1
    if pos >= len(tokens) or tokens[pos].upper != "INDEX":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Malformed CREATE INDEX statement"))
        return
    pos += 1

    if_not_exists = False
    if (
        pos + 2 < len(tokens)
        and tokens[pos].upper == "IF"
        and tokens[pos + 1].upper == "NOT"
        and tokens[pos + 2].upper == "EXISTS"
    ):
        if_not_exists = True
        pos += 3

    schema, idx_name, pos = _parse_qualified_name(tokens, pos)
    if idx_name is None or (schema and schema.lower() != "main"):
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, "Missing or invalid index name in CREATE INDEX")
        )
        return

    if pos >= len(tokens) or tokens[pos].upper != "ON":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"Expected ON in CREATE INDEX '{idx_name}'"))
        return
    pos += 1

    if pos >= len(tokens) or not _is_ident_tok(tokens[pos]):
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Missing target table in CREATE INDEX '{idx_name}'")
        )
        return
    table_name = tokens[pos].value
    pos += 1

    if pos >= len(tokens) or tokens[pos].kind != "PUNCT" or tokens[pos].value != "(":
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, f"Expected '(' in CREATE INDEX '{idx_name}'"))
        return
    close_idx = _find_matching_paren(tokens, pos)
    if close_idx < 0:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Unbalanced parentheses in CREATE INDEX '{idx_name}'")
        )
        return

    cols = _parse_indexed_column_list(tokens[pos + 1 : close_idx])
    if not cols:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"Empty column list in CREATE INDEX '{idx_name}'")
        )
        return

    # Optional trailing partial-index `WHERE <expr>`
    tail = tokens[close_idx + 1 :]
    if tail and tail[0].upper != "WHERE":
        unresolved.append(
            UnresolvedMigrationStmt(
                file_path, line, raw, f"Unexpected trailing token '{tail[0].value}' in CREATE INDEX '{idx_name}'"
            )
        )
        return

    table = tables.get(table_name.lower())
    if table is None:
        unresolved.append(
            UnresolvedMigrationStmt(
                file_path, line, raw, f"CREATE INDEX '{idx_name}' references unknown table '{table_name}'"
            )
        )
        return

    for idx_col in cols:
        if "(" not in idx_col and table.find_column(idx_col) is None:
            unresolved.append(
                UnresolvedMigrationStmt(
                    file_path,
                    line,
                    raw,
                    f"CREATE INDEX '{idx_name}' references unknown column '{idx_col}' on '{table_name}'",
                )
            )
            table.sql_resolved = False
            return

    existing_idx = next((i for i, d in enumerate(table.index_defs) if d.name.lower() == idx_name.lower()), None)
    if existing_idx is not None:
        if if_not_exists:
            return
        table.index_defs[existing_idx] = D1IndexState(name=idx_name, unique=unique, columns=cols, file_path=file_path)
    else:
        table.index_defs.append(D1IndexState(name=idx_name, unique=unique, columns=cols, file_path=file_path))
    table.record_migration(file_path)


def _apply_drop_table(
    tokens: list[_Tok],
    raw: str,
    file_path: str,
    tables: dict[str, D1TableState],
    dropped_names: set[str],
    unresolved: list[UnresolvedMigrationStmt],
) -> None:
    line = tokens[0].line
    pos = 2
    if_exists = False
    if pos + 1 < len(tokens) and tokens[pos].upper == "IF" and tokens[pos + 1].upper == "EXISTS":
        if_exists = True
        pos += 2
    schema, table_name, pos = _parse_qualified_name(tokens, pos)
    if table_name is None or pos != len(tokens) or (schema and schema.lower() != "main"):
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Malformed DROP TABLE statement"))
        return
    tkey = table_name.lower()
    existing = tables.pop(tkey, None)
    if existing is not None:
        dropped_names.add(existing.name)
    elif not if_exists:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"DROP TABLE references unknown table '{table_name}'")
        )


def _apply_drop_index(
    tokens: list[_Tok],
    raw: str,
    file_path: str,
    tables: dict[str, D1TableState],
    unresolved: list[UnresolvedMigrationStmt],
) -> None:
    line = tokens[0].line
    pos = 2
    if_exists = False
    if pos + 1 < len(tokens) and tokens[pos].upper == "IF" and tokens[pos + 1].upper == "EXISTS":
        if_exists = True
        pos += 2
    schema, idx_name, pos = _parse_qualified_name(tokens, pos)
    if idx_name is None or pos != len(tokens) or (schema and schema.lower() != "main"):
        unresolved.append(UnresolvedMigrationStmt(file_path, line, raw, "Malformed DROP INDEX statement"))
        return
    found = False
    for table in tables.values():
        before = len(table.index_defs)
        table.index_defs = [d for d in table.index_defs if d.name.lower() != idx_name.lower()]
        if len(table.index_defs) != before:
            table.record_migration(file_path)
            found = True
    if not found and not if_exists:
        unresolved.append(
            UnresolvedMigrationStmt(file_path, line, raw, f"DROP INDEX references unknown index '{idx_name}'")
        )


# ------------------------------------------------------------------
# Replay engine
# ------------------------------------------------------------------


def _extract_unresolved_create_target(tokens: list[_Tok]) -> str | None:
    """Extract the target table/view name from an unresolved ``CREATE`` statement
    (``CREATE VIEW``, ``CREATE VIRTUAL TABLE``, etc.) so queries targeting it are
    never misreported as missing tables."""
    pos = 1
    if pos >= len(tokens):
        return None
    if tokens[pos].upper in ("TEMP", "TEMPORARY"):
        # Session-local TEMP views/tables do not persist in the D1 schema.
        return None
    if tokens[pos].upper == "VIRTUAL":
        pos += 1
        if pos >= len(tokens) or tokens[pos].upper != "TABLE":
            return None
        pos += 1
    elif tokens[pos].upper == "VIEW":
        pos += 1
    else:
        return None

    if (
        pos + 2 < len(tokens)
        and tokens[pos].upper == "IF"
        and tokens[pos + 1].upper == "NOT"
        and tokens[pos + 2].upper == "EXISTS"
    ):
        pos += 3

    schema, name, _ = _parse_qualified_name(tokens, pos)
    if name is None or (schema and schema.lower() != "main"):
        return None
    return name


def replay_d1_migrations(
    migration_files: list[tuple[str, str]],
) -> D1MigrationReplayResult:
    """Replay ordered ``(file_path, sql_content)`` D1 migrations and return the complete
    ``D1MigrationReplayResult`` (active tables, dropped tables, unresolved statements,
    and unresolved ``CREATE`` target names)."""
    tables: dict[str, D1TableState] = {}
    dropped_names: set[str] = set()
    unresolved: list[UnresolvedMigrationStmt] = []
    unresolved_created: dict[str, str] = {}

    for raw_fp, content in migration_files:
        fp = normalize_path(raw_fp)
        stmts, split_errors = _split_statements(content, fp)
        unresolved.extend(split_errors)

        in_tx = False
        tx_touched: set[str] = set()
        file_touched: set[str] = set()

        for tokens, raw in stmts:
            if not tokens:
                continue
            lead = tokens[0].upper
            second = tokens[1].upper if len(tokens) > 1 else ""
            third = tokens[2].upper if len(tokens) > 2 else ""

            if lead == "CREATE":
                if second == "TABLE" or (second in ("TEMP", "TEMPORARY") and third == "TABLE"):
                    tkey = _apply_create_table(tokens, raw, fp, tables, dropped_names, unresolved, unresolved_created)
                    if tkey:
                        file_touched.add(tkey)
                        if in_tx:
                            tx_touched.add(tkey)
                    continue
                if second == "INDEX" or (second == "UNIQUE" and third == "INDEX"):
                    _apply_create_index(tokens, raw, fp, tables, unresolved)
                    continue
                if second == "TRIGGER" or (second in ("TEMP", "TEMPORARY") and third == "TRIGGER"):
                    continue  # Valid SQLite trigger DDL; does not alter table columns.
                target_name = _extract_unresolved_create_target(tokens)
                if target_name:
                    unresolved_created.setdefault(target_name.lower(), target_name)
                unresolved.append(
                    UnresolvedMigrationStmt(
                        fp, tokens[0].line, raw, f"Unsupported CREATE statement ('CREATE {second or '?'}')"
                    )
                )
                continue

            if lead == "ALTER":
                tkey = _apply_alter_table(tokens, raw, fp, tables, dropped_names, unresolved)
                if tkey:
                    file_touched.add(tkey)
                    if in_tx:
                        tx_touched.add(tkey)
                continue

            if lead == "DROP":
                if second == "TABLE":
                    _apply_drop_table(tokens, raw, fp, tables, dropped_names, unresolved)
                    continue
                if second == "INDEX":
                    _apply_drop_index(tokens, raw, fp, tables, unresolved)
                    continue
                if second == "TRIGGER":
                    continue
                unresolved.append(
                    UnresolvedMigrationStmt(
                        fp, tokens[0].line, raw, f"Unsupported DROP statement ('DROP {second or '?'}')"
                    )
                )
                continue

            if lead == "BEGIN":
                in_tx = True
                tx_touched.clear()
                continue

            if lead in ("COMMIT", "END"):
                in_tx = False
                tx_touched.clear()
                continue

            if lead == "ROLLBACK":
                # ROLLBACK / ROLLBACK TO undoes prior DDL at runtime and cannot be safely ignored.
                is_savepoint_rollback = second == "TO" or (second == "TRANSACTION" and third == "TO")
                unresolved.append(
                    UnresolvedMigrationStmt(
                        fp,
                        tokens[0].line,
                        raw,
                        "ROLLBACK / ROLLBACK TO cannot be statically replayed",
                    )
                )
                for affected_key in tx_touched if in_tx else file_touched:
                    affected_tbl = tables.get(affected_key)
                    if affected_tbl is not None:
                        affected_tbl.sql_resolved = False
                if not is_savepoint_rollback:
                    in_tx = False
                    tx_touched.clear()
                continue

            if lead in _BENIGN_NON_DDL_STARTERS:
                continue

            unresolved.append(
                UnresolvedMigrationStmt(
                    fp, tokens[0].line, raw, f"Unknown or unsupported SQL statement ('{tokens[0].value}')"
                )
            )

    active = sorted(tables.values(), key=lambda t: t.name.lower())
    for tbl in active:
        tbl.recompute_indexed_flags()
    active_keys = {t.name.lower() for t in active}
    dropped = sorted({name for name in dropped_names if name.lower() not in active_keys}, key=str.lower)
    unres_created_list = sorted(
        (name for key, name in unresolved_created.items() if key not in active_keys),
        key=str.lower,
    )
    return D1MigrationReplayResult(
        tables=active,
        dropped_tables=dropped,
        unresolved_migrations=unresolved,
        unresolved_created_tables=unres_created_list,
    )


def parse_and_replay_d1_migrations(
    migration_files: list[tuple[str, str]],
) -> tuple[list[D1TableState], list[str], list[UnresolvedMigrationStmt]]:
    """Replay ordered ``(file_path, sql_content)`` D1 migrations and return
    ``(active_tables, dropped_table_names, unresolved_statements)``."""
    res = replay_d1_migrations(migration_files)
    return res.tables, res.dropped_tables, res.unresolved_migrations


# ------------------------------------------------------------------
# Wrangler migration ordering & glob matching
#
# Ported from Cloudflare Wrangler's ``compareMigrationPaths``, ``compareSegments``,
# ``leadingMigrationNumber``, ``stripDirPrefix``, and ``getD1MigrationFiles`` in
# ``@cloudflare/workers-utils@0.63.0`` (shipped with ``wrangler@4.172.1``),
# ``packages/workers-utils/src/d1-migrations.ts``.
# ------------------------------------------------------------------

_LEADING_INT_RE = re.compile(r"^\s*([+-]?\d+)")
_UNSUPPORTED_GLOB_RE = re.compile(r"[\{\}\[\]]|[!@+*?]\(")


def _leading_migration_number(segment: str) -> int | None:
    """Port of JS ``parseInt(segment.split("_")[0], 10)`` from Wrangler's
    ``leadingMigrationNumber`` (``@cloudflare/workers-utils@0.63.0``)."""
    prefix = segment.split("_", 1)[0]
    match = _LEADING_INT_RE.match(prefix)
    return int(match.group(1)) if match else None


def _migration_segment_key(segment: str) -> tuple[int, int, str]:
    """Total-order key for one path segment matching Wrangler's ``compareSegments``:
    numbered segments before unnumbered ones, numeric ascending, lex order on ties."""
    num = _leading_migration_number(segment)
    if num is not None:
        return (0, num, segment)
    return (1, 0, segment)


def migration_path_sort_key(relative_path: str) -> tuple[tuple[int, int, str], ...]:
    """Sort key mathematically equivalent to Wrangler's ``compareMigrationPaths``
    (``@cloudflare/workers-utils@0.63.0`` / ``wrangler@4.172.1``)."""
    return tuple(_migration_segment_key(seg) for seg in relative_path.split("/"))


@lru_cache(maxsize=256)
def _compile_segment_glob(pat: str) -> re.Pattern[str]:
    parts: list[str] = ["\\A"]
    for ch in pat:
        if ch == "*":
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
    parts.append("\\Z")
    return re.compile("".join(parts))


def _match_segment(seg: str, pat: str) -> bool:
    # Matches Wrangler's ``new Minimatch(dirRelativePattern, { dot: false })`` (case-sensitive).
    if seg.startswith(".") and not pat.startswith("."):
        return False
    return bool(_compile_segment_glob(pat).match(seg))


def _match_migration_glob(rel_path: str, dir_relative_pattern: str) -> bool:
    """Case-sensitive, ``{ dot: false }`` glob matcher supporting ``*``, ``?``, and ``**``."""
    path_segs = rel_path.split("/")
    pat_segs = dir_relative_pattern.split("/")
    memo: dict[tuple[int, int], bool] = {}

    def _match(pi: int, si: int) -> bool:
        state = (pi, si)
        cached = memo.get(state)
        if cached is not None:
            return cached
        if pi == len(pat_segs) and si == len(path_segs):
            res = True
        elif pi == len(pat_segs):
            res = False
        elif pat_segs[pi] == "**":
            # `**` matches 0 segments, or 1+ non-dot segments.
            res = _match(pi + 1, si) or (
                si < len(path_segs) and not path_segs[si].startswith(".") and _match(pi, si + 1)
            )
        elif si == len(path_segs):
            res = False
        else:
            res = _match_segment(path_segs[si], pat_segs[pi]) and _match(pi + 1, si + 1)
        memo[state] = res
        return res

    return _match(0, 0)


def _dir_prefix_could_match(dir_rel: str, dir_relative_pattern: str) -> bool:
    """Conservative partial-prefix check to avoid unnecessary directory walks (mirrors
    Wrangler's ``matcher.match(childRel, true)``)."""
    pat_segs = dir_relative_pattern.split("/")
    dir_segs = dir_rel.split("/")
    if any(s.startswith(".") for s in dir_segs):
        return False
    for i, dseg in enumerate(dir_segs):
        if i >= len(pat_segs):
            return False
        pseg = pat_segs[i]
        if pseg == "**":
            return True
        if not _match_segment(dseg, pseg):
            return False
    return len(dir_segs) < len(pat_segs)


def resolve_d1_migration_pattern(
    scope: str,
    migrations_dir: str,
    migrations_pattern: str,
) -> tuple[str | None, str | None]:
    """Validate and rewrite *migrations_pattern* into a ``migrations_dir``-relative glob
    matching Wrangler's ``getD1MigrationFiles`` / ``stripDirPrefix`` rules.

    Returns ``(dir_relative_pattern, error_reason)``. When *migrations_pattern* is empty,
    returns ``("*.sql", None)``.
    """
    raw = migrations_pattern.strip()
    if not raw:
        return "*.sql", None
    cleaned = raw.replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        return None, f"Unsupported absolute migrations_pattern '{migrations_pattern}'"
    if _UNSUPPORTED_GLOB_RE.search(cleaned):
        return None, f"Unsupported glob syntax in migrations_pattern '{migrations_pattern}'"

    joined = cleaned if scope == "." else f"{scope}/{cleaned}"
    normalized = posixpath.normpath(joined)
    if normalized == ".." or normalized.startswith("../"):
        return None, f"migrations_pattern '{migrations_pattern}' escapes repository root"
    if normalized.endswith("/"):
        normalized = normalized[:-1]

    norm_dir = normalize_path(migrations_dir) if migrations_dir else ""
    if not norm_dir:
        return None, f"migrations_pattern '{migrations_pattern}' has no valid migrations_dir"
    if norm_dir == ".":
        return normalized.lstrip("/"), None
    prefix = f"{norm_dir}/"
    if not normalized.startswith(prefix):
        return (
            None,
            f"migrations_pattern '{migrations_pattern}' must start with migrations_dir '{norm_dir}/'",
        )
    rel_pattern = normalized[len(prefix) :]
    if not rel_pattern:
        return None, f"Empty migrations_pattern '{migrations_pattern}'"
    return rel_pattern, None


# ------------------------------------------------------------------
# Filesystem collection & Wrangler reconciliation
# ------------------------------------------------------------------


def _is_link_or_junction(path: Path | os.DirEntry[str]) -> bool:
    """Return ``True`` when *path* is a symlink or a Windows directory junction.

    Checks ``is_symlink()``, Python 3.12+'s ``is_junction()``, and (for Python <3.12 on
    Windows) ``FILE_ATTRIBUTE_REPARSE_POINT`` via ``lstat``. Returns ``False`` if *path*
    does not exist.
    """
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False

    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return False
        return False

    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse_flag:
        try:
            st = path.stat(follow_symlinks=False) if isinstance(path, os.DirEntry) else os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


def _collect_d1_migration_files_with_status(
    repo_path: str | Path,
    migrations_dir: str,
    *,
    scope: str = ".",
    migrations_pattern: str = "",
    config_file_path: str = "",
    max_file_size_bytes: int | None = None,
) -> tuple[list[tuple[str, str]], list[str], list[UnresolvedMigrationStmt]]:
    """Discover and read D1 migration files in Wrangler's exact ``compareMigrationPaths``
    order, honoring case-sensitive ``.sql``, ``migrations_pattern``, repo-root containment,
    no symlink/junction traversal, and ``settings.max_file_size_bytes``.

    Returns ``(loaded_files, all_matched_file_paths, unresolved_errors)``.
    """
    if not migrations_dir:
        if migrations_pattern.strip():
            return (
                [],
                [],
                [
                    UnresolvedMigrationStmt(
                        normalize_path(config_file_path) if config_file_path else ".",
                        1,
                        migrations_pattern.strip(),
                        "migrations_pattern set on binding without a valid migrations_dir",
                    )
                ],
            )
        return [], [], []

    dir_rel_pattern, pat_err = resolve_d1_migration_pattern(scope, migrations_dir, migrations_pattern)
    if pat_err is not None or dir_rel_pattern is None:
        return (
            [],
            [],
            [
                UnresolvedMigrationStmt(
                    normalize_path(config_file_path) if config_file_path else normalize_path(migrations_dir),
                    1,
                    migrations_pattern.strip(),
                    pat_err or "Invalid migrations_pattern",
                )
            ],
        )

    root = Path(repo_path).resolve()
    norm_dir = normalize_path(migrations_dir)
    raw_target = root if norm_dir == "." else root / norm_dir

    # Reject symlinks or Windows junctions anywhere along the migrations_dir path itself.
    if norm_dir != ".":
        probe = root
        for seg in norm_dir.split("/"):
            probe = probe / seg
            if _is_link_or_junction(probe):
                rel_probe = normalize_path(str(probe.relative_to(root)))
                return (
                    [],
                    [],
                    [
                        UnresolvedMigrationStmt(
                            rel_probe,
                            1,
                            "",
                            f"Symlink or junction '{rel_probe}' in migrations_dir is not followed",
                        )
                    ],
                )
            if not probe.exists():
                return [], [], []

    target = raw_target.resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return [], [], []
    if not target.is_dir():
        return [], [], []

    matched: list[tuple[str, Path]] = []
    errors: list[UnresolvedMigrationStmt] = []
    stack: list[tuple[Path, str]] = [(target, "")]
    visited_dirs: set[tuple[int, int]] = set()
    try:
        root_st = os.lstat(target)
        if root_st.st_ino:
            visited_dirs.add((root_st.st_dev, root_st.st_ino))
    except OSError:
        pass

    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            child_rel = entry.name if not rel_prefix else f"{rel_prefix}/{entry.name}"
            entry_path = Path(entry.path)
            if _is_link_or_junction(entry):
                # Wrangler's listFilesRelative uses Dirent.isDirectory()/isFile(), which are
                # false for symlinks/junctions. Never follow links (prevents directory-link
                # cycles and duplicate DDL replays) and mark matching links unresolved.
                if (
                    _match_migration_glob(child_rel, dir_rel_pattern)
                    or _dir_prefix_could_match(child_rel, dir_rel_pattern)
                    or entry.name.endswith(".sql")
                ):
                    try:
                        rel_entry = normalize_path(str(entry_path.relative_to(root)))
                    except ValueError:
                        rel_entry = normalize_path(f"{norm_dir}/{child_rel}" if norm_dir != "." else child_rel)
                    errors.append(
                        UnresolvedMigrationStmt(
                            rel_entry,
                            1,
                            "",
                            f"Symlink or junction '{rel_entry}' inside migrations_dir is not followed",
                        )
                    )
                continue

            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                continue

            if is_dir:
                # Do NOT skip settings.excluded_dirs inside migrations_dir (Wrangler walks them).
                if _dir_prefix_could_match(child_rel, dir_rel_pattern):
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_ino:
                            dir_key = (st.st_dev, st.st_ino)
                            if dir_key in visited_dirs:
                                continue
                            visited_dirs.add(dir_key)
                    except OSError:
                        continue
                    stack.append((entry_path, child_rel))
            elif is_file and _match_migration_glob(child_rel, dir_rel_pattern):
                matched.append((child_rel, entry_path))

    matched.sort(key=lambda pair: migration_path_sort_key(pair[0]))

    size_limit = settings.max_file_size_bytes if max_file_size_bytes is None else max_file_size_bytes
    loaded: list[tuple[str, str]] = []
    all_paths: list[str] = []
    for _, entry_path in matched:
        try:
            # Belt-and-suspenders: confirm regular file stays inside repo root.
            if _is_link_or_junction(entry_path):
                continue
            resolved_entry = entry_path.resolve()
            resolved_entry.relative_to(root)
            rel = normalize_path(str(entry_path.relative_to(root)))
            file_size = os.lstat(entry_path).st_size
        except (OSError, ValueError):
            continue
        all_paths.append(rel)
        if size_limit > 0 and file_size > size_limit:
            errors.append(
                UnresolvedMigrationStmt(
                    rel,
                    1,
                    "",
                    f"Migration file exceeds max_file_size_bytes ({file_size} > {size_limit})",
                )
            )
            continue
        try:
            loaded.append((rel, read_text_file(str(entry_path))))
        except OSError as exc:
            errors.append(UnresolvedMigrationStmt(rel, 1, "", f"Failed to read migration file: {exc}"))
    errors.sort(key=lambda u: (u.file_path, u.line, u.reason))
    return loaded, all_paths, errors


def collect_d1_migration_files(
    repo_path: str | Path,
    migrations_dir: str,
    *,
    scope: str = ".",
    migrations_pattern: str = "",
    max_file_size_bytes: int | None = None,
) -> list[tuple[str, str]]:
    """Read D1 migration files inside *migrations_dir* in Cloudflare Wrangler's exact
    ``compareMigrationPaths`` order (case-sensitive ``.sql`` by default).

    Enforces repository-root containment and ``settings.max_file_size_bytes``.
    """
    loaded, _, _ = _collect_d1_migration_files_with_status(
        repo_path,
        migrations_dir,
        scope=scope,
        migrations_pattern=migrations_pattern,
        max_file_size_bytes=max_file_size_bytes,
    )
    return loaded


def _select_primary_d1_bindings(bindings: list[ReconciledBinding]) -> list[ReconciledBinding]:
    """Select one canonical D1 ``Binding`` per binding name, preferring top-level ``env == ''``
    and breaking non-empty env ties lexicographically to match ``QueryEngine.get_d1_tables``.

    Note: env-specific ``migrations_dir`` overrides on ``[env.<name>].d1_databases`` are not
    separately replayed when a top-level ``[[d1_databases]]`` binding with the same name exists.
    """
    by_name: dict[str, ReconciledBinding] = {}
    for b in bindings:
        if not b.in_wrangler or b.kind != "d1":
            continue
        existing = by_name.get(b.name)
        if (
            existing is None
            or (not b.env and existing.env)
            or (bool(b.env) == bool(existing.env) and b.env < existing.env)
        ):
            by_name[b.name] = b
    return [by_name[name] for name in sorted(by_name)]


def reconcile_d1_tables_for_binding(
    binding: ReconciledBinding,
    *,
    config_file_path: str,
    repo_path: str | Path,
) -> ReconciledBindingD1Schema:
    """Parse and replay D1 migrations for a single D1 ``Binding``."""
    migrations_dir = binding.migrations_dir
    migrations_pattern = binding.migrations_pattern
    loaded_files, all_file_paths, collect_errors = _collect_d1_migration_files_with_status(
        repo_path,
        migrations_dir,
        scope=binding.scope,
        migrations_pattern=migrations_pattern,
        config_file_path=config_file_path,
    )
    replay = replay_d1_migrations(loaded_files)
    all_unresolved = [*collect_errors, *replay.unresolved_migrations]

    reconciled_tables: list[ReconciledD1Table] = []
    for t in replay.tables:
        tid = f"d1_table::{config_file_path}::{binding.name}::{t.name}"
        cols: list[ReconciledD1Column] = []
        for ordinal, c in enumerate(t.columns):
            cid = f"d1_column::{config_file_path}::{binding.name}::{t.name}::{c.name}"
            cols.append(
                ReconciledD1Column(
                    id=cid,
                    name=c.name,
                    table_name=t.name,
                    scope=binding.scope,
                    binding_name=binding.name,
                    file_path=c.file_path or t.created_in,
                    col_type=c.col_type,
                    nullable=c.nullable,
                    primary_key=c.primary_key,
                    unique=c.unique,
                    indexed=c.indexed,
                    has_default=c.has_default,
                    default_value=c.default_value,
                    references=c.references,
                    ordinal=ordinal,
                    renamed_from=c.renamed_from,
                )
            )
        sorted_idx = sorted(t.index_defs, key=lambda d: d.name.lower())
        reconciled_tables.append(
            ReconciledD1Table(
                id=tid,
                name=t.name,
                scope=binding.scope,
                config_file_path=config_file_path,
                binding_name=binding.name,
                binding_node_id=binding.id,
                database_name=binding.resource,
                migrations_dir=migrations_dir,
                file_path=t.created_in,
                created_in=t.created_in,
                last_modified_in=t.last_modified_in,
                migration_files=list(t.migration_files),
                primary_key=list(t.primary_key),
                indexes=[d.signature() for d in sorted_idx],
                index_names=[d.name for d in sorted_idx],
                without_rowid=t.without_rowid,
                strict=t.strict,
                sql_resolved=t.sql_resolved,
                columns=cols,
            )
        )

    return ReconciledBindingD1Schema(
        binding_id=binding.id,
        binding_name=binding.name,
        database_name=binding.resource,
        scope=binding.scope,
        config_file_path=config_file_path,
        migrations_dir=migrations_dir,
        migrations_pattern=migrations_pattern,
        migration_files=all_file_paths,
        tables=reconciled_tables,
        dropped_tables=replay.dropped_tables,
        unresolved_migrations=all_unresolved,
        unresolved_created_tables=replay.unresolved_created_tables,
        migrations_resolved=not all_unresolved,
    )


def reconcile_d1_tables(
    reconciled_configs: list[ReconciledWorkerConfig],
    repo_path: str | Path,
) -> list[ReconciledWorkerD1Tables]:
    """Reconcile D1 migration schemas for every ``WorkerConfig`` in *reconciled_configs*."""
    bundles: list[ReconciledWorkerD1Tables] = []
    for item in reconciled_configs:
        cfg = item.config
        wc_id = item.worker_config_id
        if cfg.parse_error:
            bundles.append(ReconciledWorkerD1Tables(worker_config_id=wc_id))
            continue
        binding_schemas = [
            reconcile_d1_tables_for_binding(b, config_file_path=cfg.file_path, repo_path=repo_path)
            for b in _select_primary_d1_bindings(item.bindings)
        ]
        bundles.append(ReconciledWorkerD1Tables(worker_config_id=wc_id, bindings=binding_schemas))
    return bundles


# ------------------------------------------------------------------
# Query <-> Table linking (READS_D1_TABLE, WRITES_D1_TABLE, missing/unverified/unknown)
# ------------------------------------------------------------------


# Built-in SQLite and Cloudflare D1 metadata tables that exist without explicit migration DDL.
SQLITE_SYSTEM_TABLES: frozenset[str] = frozenset(
    {
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
        "sqlite_temp_schema",
        "sqlite_sequence",
        "d1_migrations",
    }
)


def link_single_d1_query_to_tables(
    query: ReconciledD1Query,
    *,
    table_id_by_lower_name: dict[str, str],
    has_migrations: bool,
    migrations_resolved: bool = True,
    unresolved_created_tables: frozenset[str] = frozenset(),
) -> None:
    """Populate ``table_read_ids``, ``table_write_ids``, ``missing_tables_read``,
    ``missing_tables_written``, ``unverified_tables``, ``unverified_tables_read``,
    ``unverified_tables_written``, and ``has_unknown_table`` on *query*.

    Missing tables are reported ONLY when *has_migrations* and *migrations_resolved* are both
    ``True`` and the table name did not appear in an unresolved ``CREATE`` statement; otherwise
    unmatched concrete table names are placed in ``unverified_tables`` rather than reported missing.
    """
    read_ids: list[str] = []
    write_ids: list[str] = []
    missing_reads: dict[str, str] = {}
    missing_writes: dict[str, str] = {}
    unverified_reads: dict[str, str] = {}
    unverified_writes: dict[str, str] = {}
    unverified_all: dict[str, str] = {}
    has_unknown = False

    def _record_ci(bucket: dict[str, str], name: str) -> None:
        key = name.lower()
        existing = bucket.get(key)
        if existing is None or (name.islower() and not existing.islower()):
            bucket[key] = name

    unres_created_lower = {n.lower() for n in unresolved_created_tables}

    for tname in query.tables_read:
        if tname == "unknown":
            has_unknown = True
            continue
        lower = tname.lower()
        tid = table_id_by_lower_name.get(lower)
        if tid is not None:
            if tid not in read_ids:
                read_ids.append(tid)
        elif lower in SQLITE_SYSTEM_TABLES:
            continue
        elif has_migrations:
            if migrations_resolved and lower not in unres_created_lower:
                _record_ci(missing_reads, tname)
            else:
                _record_ci(unverified_reads, tname)
                _record_ci(unverified_all, tname)

    for tname in query.tables_written:
        if tname == "unknown":
            has_unknown = True
            continue
        lower = tname.lower()
        tid = table_id_by_lower_name.get(lower)
        if tid is not None:
            if tid not in write_ids:
                write_ids.append(tid)
        elif lower in SQLITE_SYSTEM_TABLES:
            continue
        elif has_migrations:
            if migrations_resolved and lower not in unres_created_lower:
                _record_ci(missing_writes, tname)
            else:
                _record_ci(unverified_writes, tname)
                _record_ci(unverified_all, tname)

    query.table_read_ids = sorted(read_ids)
    query.table_write_ids = sorted(write_ids)
    query.missing_tables_read = sorted(missing_reads.values(), key=str.lower)
    query.missing_tables_written = sorted(missing_writes.values(), key=str.lower)
    query.unverified_tables_read = sorted(unverified_reads.values(), key=str.lower)
    query.unverified_tables_written = sorted(unverified_writes.values(), key=str.lower)
    query.unverified_tables = sorted(unverified_all.values(), key=str.lower)
    query.has_unknown_table = has_unknown


def link_d1_queries_to_tables(
    d1_query_bundles: list[ReconciledWorkerD1Queries],
    d1_table_bundles: list[ReconciledWorkerD1Tables],
) -> None:
    """Link every ``ReconciledD1Query`` to its target ``D1Table`` nodes on the same D1 binding,
    recording ``unknown``, ``unverified``, and ``missing`` tables explicitly rather than guessing."""
    schemas_by_binding_id: dict[str, ReconciledBindingD1Schema] = {}
    schemas_by_wc_and_name: dict[tuple[str, str], ReconciledBindingD1Schema] = {}
    for tb in d1_table_bundles:
        for bs in tb.bindings:
            schemas_by_binding_id[bs.binding_id] = bs
            schemas_by_wc_and_name[(tb.worker_config_id, bs.binding_name)] = bs

    for qb in d1_query_bundles:
        for q in qb.queries:
            binding_schema: ReconciledBindingD1Schema | None = (
                schemas_by_binding_id.get(q.binding_node_id) if q.binding_node_id else None
            )
            if binding_schema is None and q.binding_name:
                binding_schema = schemas_by_wc_and_name.get((qb.worker_config_id, q.binding_name))
            if binding_schema is None:
                # Ambiguous / unresolved binding: record unknown-table flag only, never guess tables.
                q.has_unknown_table = "unknown" in q.tables_read or "unknown" in q.tables_written
                continue
            table_map = {t.name.lower(): t.id for t in binding_schema.tables}
            has_migrations = bool(binding_schema.migration_files) or not binding_schema.migrations_resolved
            link_single_d1_query_to_tables(
                q,
                table_id_by_lower_name=table_map,
                has_migrations=has_migrations,
                migrations_resolved=binding_schema.migrations_resolved,
                unresolved_created_tables=frozenset(binding_schema.unresolved_created_tables),
            )
