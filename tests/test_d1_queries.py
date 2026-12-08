"""Tests for Cloudflare D1 SQL query extraction, interpolation classification, and reconciliation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from gristle.graph.client import QueryResult
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.binding_uses import reconcile_worker_bindings
from gristle.parsers.d1_queries import analyze_d1_sql, reconcile_d1_queries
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


class TestInterpolationPrecision:
    def test_safe_interpolations_are_never_marked_injectable(self):
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/queries.ts",
            """
const TASK_COLS = ['id', 'title', 'status'].join(', ');
const SORT_MAP = { newest: 'created_at DESC', title: 'title ASC' };
const ALLOWED_TABLES = new Set(['tasks', 'projects']);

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
            ],
            summary={},
        )

        engine = QueryEngine(graph)
        rep = engine.get_d1_queries(scope="apps/worker", table="tasks")
        assert rep["total"] == 2
        assert rep["by_operation"] == {"select": 1, "update": 1}
        assert len(rep["injectable_queries"]) == 1
        assert rep["injectable_queries"][0]["interpolations"] == [
            {"placeholder": "${0}", "kind": "raw_variable", "expr": "status"}
        ]
        assert len(rep["loop_queries"]) == 1
        assert len(rep["unbounded_selects"]) == 1
        assert len(rep["bind_mismatches"]) == 1

        # Verify table filter excludes non-matching tables
        rep_other = engine.get_d1_queries(table="nonexistent")
        assert rep_other["total"] == 0

        # Verify MCP tool delegates cleanly.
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
                in_loop=False,
                has_limit=None,
            )
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(old_engines)
