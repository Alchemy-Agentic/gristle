"""Tests for Cloudflare D1 SQL query extraction, interpolation classification, and reconciliation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from gristle.graph.client import QueryResult
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.binding_uses import reconcile_worker_bindings
from gristle.parsers.d1_queries import analyze_d1_sql, is_aggregate_only_select, reconcile_d1_queries
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestAnalyzeD1Sql:
    def test_select_join_cte_limit_and_masked_quotes_comments(self):
        sql = """
        -- FROM commented_table
        /* JOIN ignored_table */
        WITH active_tasks AS (
          SELECT id, owner_id FROM tasks WHERE title <> 'what?'
        )
        SELECT a.id, u.email
        FROM active_tasks a
        LEFT JOIN users u ON u.id = a.owner_id
        WHERE u.org_id = ? AND a.id = ?
        LIMIT ?
        """
        op, reads, writes, ph, has_limit = analyze_d1_sql(sql)
        assert op == "select"
        assert reads == ["tasks", "users"]
        assert writes == []
        assert ph == 3
        assert has_limit is True

    def test_insert_update_delete_upsert_and_interpolated_tables(self):
        op, reads, writes, ph, has_limit = analyze_d1_sql(
            "INSERT INTO tasks (title) SELECT name FROM templates WHERE org_id = ? "
            "ON CONFLICT (id) DO UPDATE SET title = excluded.title"
        )
        assert op == "insert"
        assert reads == ["templates"]
        assert writes == ["tasks"]
        assert ph == 1
        assert has_limit is False

        op2, reads2, writes2, ph2, _ = analyze_d1_sql(
            "SELECT * FROM ${0} JOIN users ON ${0}.user_id = users.id WHERE id = ?"
        )
        assert op2 == "select"
        assert reads2 == ["unknown", "users"]
        assert writes2 == []
        assert ph2 == 1

        op3, reads3, writes3, ph3, _ = analyze_d1_sql("DELETE FROM ${0} WHERE id = ?")
        assert op3 == "delete"
        assert reads3 == []
        assert writes3 == ["unknown"]
        assert ph3 == 1

        op4, reads4, writes4, _, _ = analyze_d1_sql("UPDATE ${0} SET status = ? WHERE id = ?")
        assert op4 == "update"
        assert reads4 == []
        assert writes4 == ["unknown"]

    def test_numbered_placeholder_reuse_and_aggregate_only_select(self):
        # ?1 reused twice counts as 1 bind parameter; mixed ?1 and bare ? counts distinct ?NNN + bare ?.
        _, _, _, ph1, _ = analyze_d1_sql("SELECT id FROM tasks WHERE title = ?1 OR status = ?1")
        assert ph1 == 1
        _, _, _, ph2, _ = analyze_d1_sql("SELECT id FROM tasks WHERE a = ?1 AND b = ?2 AND c = ?1")
        assert ph2 == 2
        _, _, _, ph3, _ = analyze_d1_sql("SELECT id FROM tasks WHERE a = ?1 AND b = ?")
        assert ph3 == 2

        assert is_aggregate_only_select("SELECT count(*) FROM tasks") is True
        assert is_aggregate_only_select("SELECT COUNT(*) AS total, MAX(updated_at) FROM tasks WHERE status = ?") is True
        assert is_aggregate_only_select("SELECT COALESCE(SUM(amount), 0) AS total FROM invoices") is True
        assert is_aggregate_only_select("SELECT status, count(*) FROM tasks GROUP BY status") is False
        assert is_aggregate_only_select("SELECT id, count(*) OVER () FROM tasks") is False
        assert is_aggregate_only_select("SELECT id, title FROM tasks") is False
        assert is_aggregate_only_select("SELECT count(*) FROM a UNION ALL SELECT count(*) FROM b") is False


class TestInterpolationPrecision:
    def test_safe_interpolations_are_never_marked_injectable(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/queries.ts",
            """
const TASK_COLS = ['id', 'title', 'status'].join(', ');
const SORT_MAP = { newest: 'created_at DESC', title: 'title ASC' };
const ALLOWED_TABLES = new Set(['tasks', 'projects']);

function quoteIdent(name: string): string {
  return `"${name.replace(/"/g, '""')}"`;
}

function customIdentCheck(raw: string): string {
  if (!/^[a-z_]+$/.test(raw)) throw new Error('bad');
  return `"${raw}"`;
}

export async function safePatterns(
  env: Env,
  table: string,
  sortKey: string,
  desc: boolean,
  ids: string[],
  status?: string,
  updates?: Record<string, unknown>,
) {
  const db = env.DB;

  // 1. Named identifier helper + interpolated table -> unknown table, NOT injectable
  await db.prepare(`SELECT id FROM ${quoteIdent(table)} WHERE id = ?`).bind(ids[0]).first();

  // 2. Custom local helper validated by regex+throw -> identifier_helper, NOT injectable
  await db.prepare(`DELETE FROM ${customIdentCheck(table)} WHERE id = ?`).bind(ids[0]).run();

  // 3. Fixed column list constant + literal map lookup + ternary direction -> NOT injectable
  const orderBy = SORT_MAP[sortKey] ?? 'created_at DESC';
  const dir = desc ? 'DESC' : 'ASC';
  await db.prepare(`SELECT ${TASK_COLS} FROM tasks ORDER BY ${orderBy} ${dir} LIMIT 25`).all();

  // 4. Safe dynamic WHERE builder with array.push of literals + spread .bind(...params)
  const clauses: string[] = [];
  const params: unknown[] = [];
  if (status) {
    clauses.push('status = ?');
    params.push(status);
  }
  const whereSql = clauses.length ? `WHERE ${clauses.join(' AND ')}` : '';
  await db.prepare(`SELECT id FROM tasks ${whereSql} LIMIT 50`).bind(...params).all();

  // 5. Safe `?` placeholders via .map(() => '?').join(', ') and safe SET via quoteIdent
  const ph = ids.map(() => '?').join(', ');
  await db.prepare(`SELECT id FROM tasks WHERE id IN (${ph})`).bind(...ids).all();

  const keys = Object.keys(updates ?? {});
  const setClause = keys.map((k) => `${quoteIdent(k)} = ?`).join(', ');
  await db.prepare(`UPDATE tasks SET ${setClause} WHERE id = ?`).bind(...keys, ids[0]).run();

  // 6. Guarded allowlist variable (`if (!ALLOWED_TABLES.has(table)) throw`)
  if (!ALLOWED_TABLES.has(table)) throw new Error('forbidden');
  await db.prepare(`SELECT count(*) FROM ${table}`).first();
}
""",
        )

        assert len(pf.d1_queries) == 7
        for q in pf.d1_queries:
            assert q.is_injectable is False, f"False positive injectable on: {q.sql_text} ({q.interpolation_kinds})"

        assert pf.d1_queries[0].interpolation_kinds == ["identifier_helper"]
        assert pf.d1_queries[0].tables_read == ["unknown"]
        assert pf.d1_queries[0].sql_text == "SELECT id FROM ${0} WHERE id = ?"

        assert pf.d1_queries[1].interpolation_kinds == ["identifier_helper"]
        assert pf.d1_queries[1].tables_written == ["unknown"]

        assert pf.d1_queries[2].interpolation_kinds == ["fixed_column_list", "constant", "constant"]
        assert pf.d1_queries[2].tables_read == ["tasks"]
        assert pf.d1_queries[2].has_limit is True

        assert pf.d1_queries[3].interpolation_kinds == ["fixed_column_list"]
        assert pf.d1_queries[3].has_bind is True
        assert pf.d1_queries[3].bind_count == -1  # spread `...params`

        assert pf.d1_queries[4].interpolation_kinds == ["fixed_column_list"]
        assert pf.d1_queries[5].interpolation_kinds == ["fixed_column_list"]
        assert pf.d1_queries[6].interpolation_kinds == ["constant"]

    def test_raw_variable_and_concatenation_injections_are_flagged(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/unsafe.ts",
            """
const COLS = ['id', 'title'].join(', ');

export async function unsafePatterns(env: Env, userInput: string, extraFilter: string) {
  // 1. Direct template literal raw variable
  await env.DB.prepare(`SELECT * FROM tasks WHERE title = '${userInput}'`).all();

  // 2. String concatenation with raw variable
  await env.DB.prepare('SELECT * FROM tasks WHERE status = ' + extraFilter).all();

  // 3. Mixed safe column list + raw variable -> MUST be injectable
  await env.DB.prepare(`SELECT ${COLS} FROM tasks WHERE owner = '${userInput}'`).all();

  // 4. Local `let sql` with `+=` appending raw variable
  let sql = 'SELECT id FROM tasks WHERE 1=1';
  sql += ` AND title = '${userInput}'`;
  await env.DB.prepare(sql).all();

  // 5. Dynamic WHERE builder where one `.push()` interpolates a raw variable
  const parts: string[] = ['active = 1'];
  parts.push(`status = '${extraFilter}'`);
  await env.DB.prepare(`SELECT id FROM tasks WHERE ${parts.join(' AND ')}`).all();

  // 6. `.exec()` with raw variable
  await env.DB.exec(`DELETE FROM tasks WHERE owner = '${userInput}'`);
}
""",
        )

        assert len(pf.d1_queries) == 6
        for q in pf.d1_queries:
            assert q.interpolates is True
            assert q.is_injectable is True
            assert "raw_variable" in q.interpolation_kinds

        assert pf.d1_queries[1].sql_text == "SELECT * FROM tasks WHERE status = ${0}"
        assert pf.d1_queries[2].interpolation_kinds == ["fixed_column_list", "raw_variable"]
        assert pf.d1_queries[5].method == "exec"
        assert pf.d1_queries[5].operation == "delete"
        assert pf.d1_queries[5].tables_written == ["tasks"]


class TestReceiversLoopsBatchAndStatements:
    def test_loops_batch_statement_vars_d1_typed_params_js_and_test_exclusion(self):
        ts = TypeScriptParser()
        js = JavaScriptParser()

        pf_ts = ts.parse_file(
            "apps/worker/src/service.ts",
            """
export async function runInLoopsAndBatch(db: D1Database, items: string[]) {
  // 1. for..of loop -> in_loop=True
  for (const id of items) {
    await db.prepare('DELETE FROM tasks WHERE id = ?').bind(id).run();
  }

  // 2. while loop -> in_loop=True
  let i = 0;
  while (i < items.length) {
    await db.prepare('SELECT id FROM tasks WHERE id = ?').bind(items[i]).first();
    i++;
  }

  // 3. Fixed tuple Promise.all (NOT an array loop) -> in_loop=False
  await Promise.all([
    db.prepare('SELECT count(*) FROM tasks').first(),
    db.prepare('SELECT count(*) FROM users').first(),
  ]);

  // 4. db.batch(items.map(...)) -> single batched round-trip (in_batch=True, in_loop=False)
  await db.batch(items.map((id) => db.prepare('UPDATE tasks SET done = 1 WHERE id = ?').bind(id)));

  // 5. Separate statement variable bound and executed later
  const stmt = db.prepare('INSERT INTO audit_log (msg, actor) VALUES (?, ?)');
  await stmt.bind('hello', 'system').run();

  // 6. Generic pass-through helper parameter `sql` (not interpolated here -> NOT injectable)
  return runRaw(db, 'SELECT 1');
}

function runRaw(db: D1Database, sql: string) {
  return db.prepare(sql).all();
}
""",
        )

        # Ensure JavaScript files extract identically.
        pf_js = js.parse_file(
            "apps/worker/src/legacy.js",
            """
export async function listLegacy(env, id) {
  const database = env.DB;
  return database.prepare('SELECT id FROM legacy_items WHERE id = ? LIMIT 1').bind(id).first();
}
""",
        )

        # Test files MUST produce zero D1 queries.
        pf_test = ts.parse_file(
            "apps/worker/src/__tests__/service.test.ts",
            """
export async function fakeTest(env: Env) {
  await env.DB.prepare('SELECT * FROM should_never_appear').all();
}
""",
        )
        assert pf_test.d1_queries == []

        assert len(pf_ts.d1_queries) == 7
        assert pf_ts.d1_queries[0].in_loop is True
        assert pf_ts.d1_queries[1].in_loop is True
        assert pf_ts.d1_queries[2].in_loop is False  # fixed Promise.all tuple
        assert pf_ts.d1_queries[3].in_loop is False
        assert pf_ts.d1_queries[4].in_batch is True
        assert pf_ts.d1_queries[4].in_loop is False
        assert pf_ts.d1_queries[4].terminal_method == "batch"
        assert pf_ts.d1_queries[5].has_bind is True
        assert pf_ts.d1_queries[5].bind_count == 2
        assert pf_ts.d1_queries[5].terminal_method == "run"
        assert pf_ts.d1_queries[6].is_injectable is False
        assert pf_ts.d1_queries[6].sql_resolved is False
        assert pf_ts.d1_queries[6].sql_text == ""

        assert len(pf_js.d1_queries) == 1
        assert pf_js.d1_queries[0].binding_name == "DB"
        assert pf_js.d1_queries[0].has_limit is True
        assert pf_js.d1_queries[0].tables_read == ["legacy_items"]

        # Reconcile against single-D1 WorkerConfig: D1Database-typed params auto-link to DB.
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "w"
main = "src/service.ts"
[[d1_databases]]
binding = "DB"
database_name = "app-db"
[[kv_namespaces]]
binding = "CACHE"
id = "kv-1"
""",
        )
        reconciled_cfgs = reconcile_worker_bindings([cfg], [pf_ts, pf_js, pf_test])
        bundles = reconcile_d1_queries(reconciled_cfgs, [pf_ts, pf_js, pf_test])
        assert len(bundles) == 1
        assert len(bundles[0].queries) == 8
        assert all(q.binding_name == "DB" for q in bundles[0].queries)
        assert all(q.binding_node_id == "binding::apps/worker/wrangler.toml::d1::DB" for q in bundles[0].queries)

    def test_multi_d1_does_not_guess_binding_for_unscoped_param_and_skips_non_d1_bindings(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/multi.ts",
            """
export async function queryAny(db: D1Database, env: Env) {
  await db.prepare('SELECT id FROM tasks').all();
  await env.PRIMARY_DB.prepare('SELECT id FROM users').all();
  // Non-D1 binding with .exec() must be skipped during reconciliation.
  await (env.CACHE as any).exec('SELECT 1');
}
""",
        )
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "multi"
[[d1_databases]]
binding = "PRIMARY_DB"
database_name = "primary"
[[d1_databases]]
binding = "ANALYTICS_DB"
database_name = "analytics"
[[kv_namespaces]]
binding = "CACHE"
id = "kv-1"
""",
        )
        reconciled_cfgs = reconcile_worker_bindings([cfg], [pf])
        bundles = reconcile_d1_queries(reconciled_cfgs, [pf])
        qs = bundles[0].queries
        assert len(qs) == 2
        assert qs[0].binding_name == ""  # ambiguous with 2 D1 bindings -> never guesses
        assert qs[0].binding_node_id == ""
        assert qs[1].binding_name == "PRIMARY_DB"
        assert qs[1].binding_node_id == "binding::apps/worker/wrangler.toml::d1::PRIMARY_DB"


class TestAdversarialSoundnessAndPrecision:
    def test_helpers_never_trusted_by_name_and_ast_body_verification(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/adversarial-helpers.ts",
            """
import { sanitizeColumn } from './ext-helpers';

const formatTable = (t: string) => t;
function placeholders(x: string) { return x; }
function cleanWrongParam(x: string, y: string) {
  if (!/^a+$/.test(y)) throw new Error('bad');
  return x;
}
function stripQuotes(c: string) {
  return c.replace(/"/g, '');
}
function bareDoubleQuotesNoWrapper(c: string) {
  return c.replace(/"/g, '""');
}
function missingGlobalFlag(c: string) {
  return `"${c.replace(/"/, '""')}"`;
}
function wildcardRegex(c: string) {
  if (!/^.+$/.test(c)) throw new Error('bad');
  return c;
}
function multilineRegex(c: string) {
  if (!/^[a-z]+$/m.test(c)) throw new Error('bad');
  return c;
}
function ungroupedAltRegex(c: string) {
  if (!/^id|title$/.test(c)) throw new Error('bad');
  return c;
}
function earlyReturnBypass(c: string, fast: boolean) {
  if (fast) return c;
  if (!/^[a-z]+$/.test(c)) throw new Error('bad');
  return c;
}
function goodDoubleQuote(c: string) {
  return '"' + c.replaceAll('"', '""') + '"';
}
function goodPlaceholders(n: number) {
  return Array(n).fill('?').join(', ');
}

export async function runAll(db: D1Database, u: { formatField: (c: string) => string }, t: string, c: string, y: string, n: number) {
  await db.prepare(`SELECT id FROM ${formatTable(t)} LIMIT 1`).all();
  await db.prepare(`SELECT ${sanitizeColumn(c)} FROM tasks LIMIT 1`).all();
  await db.prepare(`SELECT ${u.formatField(c)} FROM tasks LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks WHERE id IN (${placeholders(c)}) LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${cleanWrongParam(c, y)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${stripQuotes(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${bareDoubleQuotesNoWrapper(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${missingGlobalFlag(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${wildcardRegex(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${multilineRegex(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${ungroupedAltRegex(c)} LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks ORDER BY ${earlyReturnBypass(c, true)} LIMIT 1`).all();
  await db.prepare(`SELECT ${goodDoubleQuote(c)} FROM tasks LIMIT 1`).all();
  await db.prepare(`SELECT id FROM tasks WHERE id IN (${goodPlaceholders(n)}) LIMIT 1`).all();
}
""",
        )

        qs = pf.d1_queries
        assert len(qs) == 14
        # First 12 are all unsafe / injectable
        for idx in range(12):
            assert qs[idx].sql_resolved is True
            assert qs[idx].is_injectable is True, f"Expected injectable at index {idx}: {qs[idx].sql_text}"

        # Imported & member helpers get `unverified_helper`
        assert qs[1].interpolation_kinds == ["unverified_helper"]
        assert qs[2].interpolation_kinds == ["unverified_helper"]
        # Local helpers failing AST proof get `raw_variable`
        for idx in (0, 3, 4, 5, 6, 7, 8, 9, 10, 11):
            assert qs[idx].interpolation_kinds == ["raw_variable"], (
                f"Wrong kind at {idx}: {qs[idx].interpolation_kinds}"
            )

        # Last 2 are provably safe from AST body
        assert qs[12].is_injectable is False
        assert qs[12].interpolation_kinds == ["identifier_helper"]
        assert qs[13].is_injectable is False
        assert qs[13].interpolation_kinds == ["fixed_column_list"]

    def test_unresolved_reassignment_array_mutations_long_concat_and_post_use_guard(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/adversarial-flow.ts",
            """
import { externalBuild } from './ext-builder';

const ALLOWED_TABLES = new Set(['tasks', 'users']);

function localBuild(u: string): string {
  return `SELECT id FROM tasks WHERE title = '${u}'`;
}

function mutateCols(arr: string[]) {
  arr.push('secret');
}

export async function flowCases(env: Env, db: D1Database, u: string, sqlParam: string, flag: boolean) {
  // 1. Direct external builder -> unresolved
  await env.DB.prepare(externalBuild(u)).all();

  // 2. Variable holding external builder -> unresolved
  const extSql = externalBuild(u);
  await env.DB.prepare(extSql).all();

  // 3. Direct same-file builder -> resolved & injectable
  await env.DB.prepare(localBuild(u)).all();

  // 4. Variable holding same-file builder -> resolved & injectable
  const localSql = localBuild(u);
  await env.DB.prepare(localSql).all();

  // 5. String .concat(u) -> resolved & injectable
  await env.DB.prepare('SELECT id FROM tasks WHERE title = '.concat(u)).all();

  // 6. Function parameter SQL -> unresolved
  await db.prepare(sqlParam).all();

  // 7. Reassignment after safe initializer -> resolved & injectable
  let sql = 'SELECT 1';
  if (flag) {
    sql = `SELECT id FROM tasks WHERE title = '${u}'`;
  }
  await env.DB.prepare(sql).all();

  // 8. Array unshift -> raw_variable & injectable
  const cols1 = ['id', 'title'];
  cols1.unshift(u);
  await env.DB.prepare(`SELECT ${cols1.join(', ')} FROM tasks LIMIT 10`).all();

  // 9. Array index assignment -> raw_variable & injectable
  const cols2 = ['id', 'title'];
  cols2[0] = u;
  await env.DB.prepare(`SELECT ${cols2.join(', ')} FROM tasks LIMIT 10`).all();

  // 10. Array splice -> raw_variable & injectable
  const cols3 = ['id', 'title'];
  cols3.splice(0, 1, u);
  await env.DB.prepare(`SELECT ${cols3.join(', ')} FROM tasks LIMIT 10`).all();

  // 11. Array concat -> raw_variable & injectable
  const cols4 = ['id', 'title'];
  const merged = cols4.concat(u);
  await env.DB.prepare(`SELECT ${merged.join(', ')} FROM tasks LIMIT 10`).all();

  // 12. Array passed to function -> raw_variable & injectable
  const cols5 = ['id', 'title'];
  mutateCols(cols5);
  await env.DB.prepare(`SELECT ${cols5.join(', ')} FROM tasks LIMIT 10`).all();

  // 13. 15-literal static `+` concat -> safe, NOT injectable
  const longSql =
    'SELECT ' + 'c0, ' + 'c1, ' + 'c2, ' + 'c3, ' + 'c4, ' + 'c5, ' +
    'c6, ' + 'c7, ' + 'c8, ' + 'c9, ' + 'c10, ' + 'c11, ' + 'c12 ' +
    'FROM tasks ' + 'LIMIT 10';
  await env.DB.prepare(longSql).all();

  // 14. Allowlist guard placed AFTER use -> raw_variable & injectable
  await env.DB.prepare(`SELECT id FROM ${u} LIMIT 1`).all();
  if (!ALLOWED_TABLES.has(u)) throw new Error('forbidden');

  // 15. Array aliased via declarator (`const alias = cols; alias.push(u)`) -> raw_variable & injectable
  const cols6 = ['id'];
  const alias6 = cols6;
  alias6.push(u);
  await env.DB.prepare(`SELECT ${cols6.join(', ')} FROM tasks LIMIT 10`).all();

  // 16. Array aliased via property assignment (`box.x = cols`) -> raw_variable & injectable
  const cols7 = ['id'];
  const box: { x?: string[] } = {};
  box.x = cols7;
  box.x.push(u);
  await env.DB.prepare(`SELECT ${cols7.join(', ')} FROM tasks LIMIT 10`).all();

  // 17. Array escaped into object literal (`{ cols }`) -> raw_variable & injectable
  const cols8 = ['id'];
  const holder = { cols8 };
  holder.cols8.push(u);
  await env.DB.prepare(`SELECT ${cols8.join(', ')} FROM tasks LIMIT 10`).all();

  // 18. Array escaped into array literal (`[cols]`) -> raw_variable & injectable
  const cols9 = ['id'];
  const nested = [cols9];
  nested[0].push(u);
  await env.DB.prepare(`SELECT ${cols9.join(', ')} FROM tasks LIMIT 10`).all();

  // 19. Array escaped via return (`function leak() { return cols; }`) -> raw_variable & injectable
  const cols10 = ['id'];
  function leakCols() {
    return cols10;
  }
  leakCols().push(u);
  await env.DB.prepare(`SELECT ${cols10.join(', ')} FROM tasks LIMIT 10`).all();

  // 20. Array escaped via arrow expression body (`const expose = () => cols`) -> raw_variable & injectable
  const cols11 = ['id'];
  const exposeCols = () => cols11;
  exposeCols().push(u);
  await env.DB.prepare(`SELECT ${cols11.join(', ')} FROM tasks LIMIT 10`).all();
}
""",
        )

        qs = pf.d1_queries
        assert len(qs) == 20

        # 1, 2, 6: unresolved (never safe)
        for idx in (0, 1, 5):
            assert qs[idx].sql_resolved is False, f"Expected unresolved at {idx}"
            assert qs[idx].sql_text == ""
            assert qs[idx].is_injectable is False

        # 3, 4, 5, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20: resolved & injectable
        for idx in (2, 3, 4, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19):
            assert qs[idx].sql_resolved is True, f"Expected resolved at {idx}"
            assert qs[idx].is_injectable is True, f"Expected injectable at {idx}: {qs[idx].sql_text}"
            assert qs[idx].interpolation_kinds == ["raw_variable"]

        # 13: 15-literal static concat -> resolved, safe, NOT injectable
        assert qs[12].sql_resolved is True
        assert qs[12].interpolates is False
        assert qs[12].is_injectable is False
        assert qs[12].tables_read == ["tasks"]
        assert qs[12].has_limit is True


class TestExtractorQueryEngineAndMCP:
    def test_wrangler_extractor_emits_d1_query_nodes_and_edges(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            """
name = "d1-worker"
main = "src/index.ts"
[[d1_databases]]
binding = "DB"
database_name = "tasks-db"
""",
            encoding="utf-8",
        )
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "src/index.ts",
            """
export async function getTask(env: Env, id: string) {
  const db = env.DB;
  return db.prepare('SELECT id, title FROM tasks WHERE id = ? LIMIT 1').bind(id).first();
}
""",
        )

        graph = MagicMock()
        graph.repo_id = "d1_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf])

        assert res.d1_queries_found == 1
        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert len(node_calls["D1Query"]) == 1
        dq = node_calls["D1Query"][0]
        assert dq["operation"] == "select"
        assert dq["tables_read"] == ["tasks"]
        assert dq["has_bind"] is True
        assert dq["bind_count"] == 1
        assert dq["placeholder_count"] == 1
        assert dq["has_limit"] is True
        assert dq["is_injectable"] is False
        assert dq["sql_resolved"] is True

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert {"HAS_D1_QUERY", "EXECUTES_D1_QUERY", "RUNS_ON_BINDING"} <= set(rel_calls)
        assert rel_calls["EXECUTES_D1_QUERY"] == [{"from_id": "func::src/index.ts::getTask", "to_id": dq["id"]}]
        assert rel_calls["RUNS_ON_BINDING"] == [{"from_id": dq["id"], "to_id": "binding::wrangler.toml::d1::DB"}]

    def test_query_engine_get_d1_queries_and_mcp_tool(self):
        graph = MagicMock()
        graph.execute.return_value = QueryResult(
            records=[
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::10:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 10,
                    "caller": "apps/worker/src/tasks.ts::unsafeSearch",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "all",
                    "in_batch": False,
                    "sql_text": "SELECT id FROM tasks WHERE status = '${0}'",
                    "sql_resolved": True,
                    "operation": "select",
                    "tables_read": ["tasks"],
                    "tables_written": [],
                    "interpolates": True,
                    "interpolation_kinds": ["raw_variable"],
                    "interpolation_exprs": ["status"],
                    "is_injectable": True,
                    "has_bind": False,
                    "bind_count": 0,
                    "placeholder_count": 0,
                    "has_limit": False,
                    "in_loop": False,
                },
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::20:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 20,
                    "caller": "apps/worker/src/tasks.ts::bulkUpdate",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "run",
                    "in_batch": False,
                    "sql_text": "UPDATE tasks SET done = ? WHERE id = ?",
                    "sql_resolved": True,
                    "operation": "update",
                    "tables_read": [],
                    "tables_written": ["tasks"],
                    "interpolates": False,
                    "interpolation_kinds": [],
                    "interpolation_exprs": [],
                    "is_injectable": False,
                    "has_bind": True,
                    "bind_count": 1,
                    "placeholder_count": 2,
                    "has_limit": False,
                    "in_loop": True,
                },
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::30:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 30,
                    "caller": "apps/worker/src/tasks.ts::getOneTask",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "first",
                    "in_batch": False,
                    "sql_text": "SELECT id FROM tasks WHERE id = ?",
                    "sql_resolved": True,
                    "operation": "select",
                    "tables_read": ["tasks"],
                    "tables_written": [],
                    "interpolates": False,
                    "interpolation_kinds": [],
                    "interpolation_exprs": [],
                    "is_injectable": False,
                    "has_bind": True,
                    "bind_count": 1,
                    "placeholder_count": 1,
                    "has_limit": False,
                    "in_loop": False,
                },
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::40:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 40,
                    "caller": "apps/worker/src/tasks.ts::countTasks",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "all",
                    "in_batch": False,
                    "sql_text": "SELECT count(*) FROM tasks",
                    "sql_resolved": True,
                    "operation": "select",
                    "tables_read": ["tasks"],
                    "tables_written": [],
                    "interpolates": False,
                    "interpolation_kinds": [],
                    "interpolation_exprs": [],
                    "is_injectable": False,
                    "has_bind": False,
                    "bind_count": 0,
                    "placeholder_count": 0,
                    "has_limit": False,
                    "in_loop": False,
                },
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::50:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 50,
                    "caller": "apps/worker/src/tasks.ts::runDynamic",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "all",
                    "in_batch": False,
                    "sql_text": "",
                    "sql_resolved": False,
                    "operation": "other",
                    "tables_read": [],
                    "tables_written": [],
                    "interpolates": False,
                    "interpolation_kinds": [],
                    "interpolation_exprs": [],
                    "is_injectable": False,
                    "has_bind": True,
                    "bind_count": 2,
                    "placeholder_count": 0,
                    "has_limit": False,
                    "in_loop": False,
                },
                {
                    "id": "d1_query::apps/worker/src/tasks.ts::60:4",
                    "scope": "apps/worker",
                    "config_file_path": "apps/worker/wrangler.toml",
                    "worker_name": "w",
                    "file_path": "apps/worker/src/tasks.ts",
                    "line": 60,
                    "caller": "apps/worker/src/tasks.ts::missingFlagLegacy",
                    "binding_name": "DB",
                    "database_name": "tasks-db",
                    "method": "prepare",
                    "terminal_method": "all",
                    "in_batch": False,
                    "sql_text": "SELECT 1",
                    # Omit `sql_resolved` to confirm missing flag defaults to False (never safe).
                    "operation": "select",
                    "tables_read": [],
                    "tables_written": [],
                    "interpolates": False,
                    "interpolation_kinds": [],
                    "interpolation_exprs": [],
                    "is_injectable": False,
                    "has_bind": False,
                    "bind_count": 0,
                    "placeholder_count": 0,
                    "has_limit": False,
                    "in_loop": False,
                },
            ],
            summary={},
        )

        engine = QueryEngine(graph)
        rep = engine.get_d1_queries(scope="apps/worker")
        assert rep["total"] == 6
        assert rep["by_operation"] == {"select": 4, "update": 1, "other": 1}
        assert len(rep["injectable_queries"]) == 1
        assert rep["injectable_queries"][0]["interpolations"] == [
            {"placeholder": "${0}", "kind": "raw_variable", "expr": "status"}
        ]
        assert [q["caller"] for q in rep["unresolved_queries"]] == [
            "apps/worker/src/tasks.ts::runDynamic",
            "apps/worker/src/tasks.ts::missingFlagLegacy",
        ]
        assert rep["unresolved_queries"][0]["bind_mismatch"] is False  # skipped when unresolved
        assert rep["unresolved_queries"][1]["sql_resolved"] is False
        assert len(rep["loop_queries"]) == 1
        # `.first()`, `SELECT count(*)`, and unresolved queries are excluded from `unbounded_selects`.
        assert [q["caller"] for q in rep["unbounded_selects"]] == ["apps/worker/src/tasks.ts::unsafeSearch"]
        assert len(rep["bind_mismatches"]) == 1

        # Verify `injectable=False` Cypher clause defaults missing `sql_resolved` to false (never counts unresolved/missing as safe)
        engine.get_d1_queries(injectable=False)
        last_cypher = graph.execute.call_args_list[-1].args[0]
        assert "coalesce(q.sql_resolved, false) = true" in last_cypher

        # Verify `unresolved=True` Cypher clause filters on `coalesce(q.sql_resolved, false) = $sql_resolved`
        engine.get_d1_queries(unresolved=True)
        last_cypher, last_params = graph.execute.call_args_list[-1].args
        assert "coalesce(q.sql_resolved, false) = $sql_resolved" in last_cypher
        assert last_params == {"sql_resolved": False}

        # Verify table filter excludes non-matching tables
        rep_other = engine.get_d1_queries(table="nonexistent")
        assert rep_other["total"] == 0

        # Verify MCP tool delegates cleanly (including `unresolved`).
        fake_engine = MagicMock()
        fake_engine.get_d1_queries.return_value = {"total": 1}
        old_engines = dict(mcp_server._engines)
        try:
            mcp_server._engines.clear()
            mcp_server._engines["demo"] = fake_engine
            out = asyncio.run(
                mcp_server.gristle_d1_queries(
                    scope="apps/worker",
                    table="tasks",
                    injectable=True,
                    unresolved=False,
                    in_loop=False,
                )
            )
            assert out == {"total": 1}
            fake_engine.get_d1_queries.assert_called_once_with(
                scope="apps/worker",
                binding_name=None,
                operation=None,
                table="tasks",
                injectable=True,
                unresolved=False,
                in_loop=False,
                has_limit=None,
            )
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(old_engines)
