"""Tests for Cloudflare Worker binding-use extraction, Env interface resolution, queries, and MCP tools."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from evals.precision import check_binding_audit, check_binding_uses
from gristle.graph.client import QueryResult
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.binding_uses import reconcile_worker_bindings, resolve_worker_scope
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestASTBindingUseExtraction:
    def test_typescript_captures_worker_binding_patterns_and_skips_noise(self):
        parser = TypeScriptParser()
        code = """
import { Hono } from 'hono';

export interface Env {
  DB: D1Database;
  FILES: R2Bucket;
  CACHE: KVNamespace;
  JOBS: Queue;
  API_LIMITER: RateLimit;
  APP_ENV: string;
  CLERK_SECRET_KEY: string;
}

export type AppEnv = {
  Bindings: Env;
  Variables: { userId: string };
};

const app = new Hono<AppEnv>();

app.use('/v1/*', async (c, next) => {
  await c.env.API_LIMITER.limit({ key: 'ip' });
  await next();
});

app.get('/items', async (c) => {
  const alias = c.env;
  const rows = await alias.DB.prepare('SELECT 1').all();
  const obj = await c.env?.FILES?.get('k');
  const secret = c.env['CLERK_SECRET_KEY'];
  const { CACHE: kv, JOBS = null } = c.env;
  const env = c.env.APP_ENV;
  const normalized = env.toLowerCase();
  const ignoredOnString = env.SHOULD_NOT_BE_READ;
  const nodeEnv = process.env.NODE_ENV;
  const viteEnv = import.meta.env.VITE_API_URL;
  const denoEnv = Deno.env.get('DENO_KEY');
  const bunEnv = Bun.env.PORT;
  const callOnEnv = c.env.toString();
  // c.env.IN_COMMENT
  const lit = "c.env.IN_STRING";
  return c.json({ rows, obj, secret, kv, JOBS, normalized, ignoredOnString, nodeEnv, viteEnv, denoEnv, bunEnv, callOnEnv, lit });
});

export class TaskRoom extends DurableObject<Env> {
  async alarm() {
    await this.env.DB.prepare('DELETE FROM expired').run();
  }
}

export function helperWithTypedParam(bindings: Env) {
  return bindings.CACHE.get('status');
}

export function helperWithDestructuredEnv({ DB, FILES }: Env) {
  return [DB, FILES];
}

export function helperWithPrimitiveEnv(env: string) {
  return env.trim() + env.length + env.SOMETHING;
}

export function helperWithNonEnvDestructure({ id, title }: { id: string; title: string }) {
  return id + title;
}

type DbBindingType = Env['DB'];

export default {
  fetch: app.fetch,
  async scheduled(_controller: ScheduledController, env: Env) {
    await env.CRON_KV.put('ran', '1');
  },
};
"""
        pf = parser.parse_file("apps/worker/src/index.ts", code)
        by_func = {f.name: f.binding_uses for f in pf.functions}
        assert by_func["GET /items"] == ["APP_ENV", "CACHE", "CLERK_SECRET_KEY", "DB", "FILES", "JOBS"]
        assert by_func["helperWithTypedParam"] == ["CACHE"]
        assert by_func["helperWithDestructuredEnv"] == ["DB", "FILES"]
        assert by_func["helperWithPrimitiveEnv"] == []
        assert by_func["helperWithNonEnvDestructure"] == []

        methods = {m.name: m.binding_uses for c in pf.classes for m in c.methods}
        assert methods["alarm"] == ["DB"]

        # Inline app.use middleware and default-export scheduled handler live outside ParsedFunctions.
        assert pf.binding_uses == ["API_LIMITER", "CRON_KV"]
        assert "AppEnv" in pf.env_type_refs
        assert "Env" in pf.env_type_refs

    def test_javascript_parser_captures_binding_uses(self):
        parser = JavaScriptParser()
        code = """
import { Hono } from 'hono';
const app = new Hono();

app.get('/ping', async (c) => {
  const mode = c.env.APP_ENV;
  const row = await c.env.DB.prepare('SELECT 1').first();
  const ignore = process.env.TZ;
  return c.json({ mode, row, ignore });
});

export default {
  fetch: app.fetch,
  async queue(batch, env) {
    await env.JOBS_KV.put('count', String(batch.messages.length));
  },
};
"""
        pf = parser.parse_file("apps/worker/src/index.js", code)
        by_func = {f.name: f.binding_uses for f in pf.functions}
        assert by_func["GET /ping"] == ["APP_ENV", "DB"]
        assert pf.binding_uses == ["JOBS_KV"]

    def test_test_files_produce_zero_binding_uses(self):
        parser = TypeScriptParser()
        code = """
import { describe, it, expect } from 'vitest';

function makeFake(env: any) {
  return env.TEST_BINDING;
}

describe('worker', () => {
  it('uses fake env', () => {
    const c = { env: { FAKE_KV: {}, DB: {} } };
    expect(c.env.FAKE_KV).toBeDefined();
    expect(makeFake(c.env)).toBeUndefined();
  });
});
"""
        pf = parser.parse_file("apps/worker/src/__tests__/worker.test.ts", code)
        assert pf.is_test_file is True
        assert pf.binding_uses == []
        assert all(f.binding_uses == [] for f in pf.functions)
        assert pf.env_interfaces == []
        assert pf.env_type_refs == []


class TestEnvInterfaceAndReconciliation:
    def test_scope_resolution_uses_longest_prefix_boundary(self):
        scopes = {".", "apps/worker", "apps/web"}
        assert resolve_worker_scope("apps/worker/src/index.ts", scopes) == "apps/worker"
        assert resolve_worker_scope("apps/web/functions/api.ts", scopes) == "apps/web"
        assert resolve_worker_scope("apps/worker2/src/index.ts", scopes) == "."
        assert resolve_worker_scope("packages/shared/util.ts", {"apps/worker"}) is None

    def test_reconciles_extends_intersections_ambient_cloudflare_and_hono_bindings(self):
        parser = TypeScriptParser()
        shared_base = parser.parse_file(
            "packages/shared/base-env.ts",
            "export interface SharedBaseEnv { DB: D1Database; }\n",
        )
        worker_env = parser.parse_file(
            "apps/worker/src/env.ts",
            """
declare namespace Cloudflare {
  interface Env {
    CF_ASSETS: Fetcher;
  }
}
export type WorkerBindings = SharedBaseEnv & {
  FILES: R2Bucket;
  SECRET_TOKEN: string;
};
export type AppEnv = {
  Bindings: WorkerBindings;
  Variables: { userId: string };
};
""",
        )
        worker_app = parser.parse_file(
            "apps/worker/src/index.ts",
            """
import { Hono } from 'hono';
const app = new Hono<AppEnv>();
app.get('/files', async (c) => {
  const row = await c.env.DB.prepare('SELECT 1').first();
  const obj = await c.env.FILES.get('a');
  const sec = c.env.SECRET_TOKEN;
  const nope = c.env.UNKNOWN_BINDING;
  return c.json({ row, obj, sec, nope });
});
export default { fetch: app.fetch };
""",
        )
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "api"
main = "src/index.ts"
[assets]
directory = "public"
binding = "CF_ASSETS"
[[d1_databases]]
binding = "DB"
database_name = "api-db"
[[r2_buckets]]
binding = "FILES"
bucket_name = "api-files"
[[kv_namespaces]]
binding = "UNUSED_KV"
id = "kv-1"
""",
        )

        reconciled = reconcile_worker_bindings([cfg], [shared_base, worker_env, worker_app])
        assert len(reconciled) == 1
        rec = reconciled[0]
        assert rec.has_env_interface is True
        assert "apps/worker/src/env.ts" in rec.env_interface_files

        by_name = {b.name: b for b in rec.bindings}
        # Never emit Hono's `Bindings` or `Variables` wrapper keys as bindings.
        assert "Bindings" not in by_name
        assert "Variables" not in by_name

        # Declared & used & in Env (inherited across packages/shared/base-env.ts!)
        assert by_name["DB"].in_wrangler is True
        assert by_name["DB"].in_env_interface is True
        assert by_name["DB"].env_type == "D1Database"
        assert by_name["DB"].used_by_count == 1

        # Declared & used & in Env (via intersection)
        assert by_name["FILES"].in_wrangler is True
        assert by_name["FILES"].in_env_interface is True
        assert by_name["FILES"].env_type == "R2Bucket"
        assert by_name["FILES"].used_by_count == 1

        # Declared in wrangler + ambient Cloudflare.Env, never used
        assert by_name["CF_ASSETS"].in_wrangler is True
        assert by_name["CF_ASSETS"].in_env_interface is True
        assert by_name["CF_ASSETS"].env_type == "Fetcher"
        assert by_name["CF_ASSETS"].used_by_count == 0

        # Declared in wrangler, omitted from Env, never used
        assert by_name["UNUSED_KV"].in_wrangler is True
        assert by_name["UNUSED_KV"].in_env_interface is False
        assert by_name["UNUSED_KV"].used_by_count == 0

        # Undeclared in wrangler, typed in Env as string, used in code (runtime secret)
        assert by_name["SECRET_TOKEN"].in_wrangler is False
        assert by_name["SECRET_TOKEN"].kind == "undeclared"
        assert by_name["SECRET_TOKEN"].in_env_interface is True
        assert by_name["SECRET_TOKEN"].env_type == "string"
        assert by_name["SECRET_TOKEN"].used_by_count == 1

        # Undeclared in both wrangler and Env, used in code
        assert by_name["UNKNOWN_BINDING"].in_wrangler is False
        assert by_name["UNKNOWN_BINDING"].in_env_interface is False
        assert by_name["UNKNOWN_BINDING"].env_type == ""
        assert by_name["UNKNOWN_BINDING"].used_by_count == 1

    def test_oversized_worker_configuration_dts_fallback(self, tmp_path: Path):
        worker_dir = tmp_path / "apps" / "worker"
        worker_dir.mkdir(parents=True)
        (worker_dir / "worker-configuration.d.ts").write_text(
            "declare namespace Cloudflare {\n"
            "  interface Env {\n"
            "    DB: D1Database;\n"
            "    GENERATED_SECRET: string;\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            'name = "w"\n[[d1_databases]]\nbinding = "DB"\ndatabase_name = "w-db"\n',
        )
        # parsed_files omits worker-configuration.d.ts (simulating size-cap skip in walk_repo).
        reconciled = reconcile_worker_bindings([cfg], [], repo_path=tmp_path)
        rec = reconciled[0]
        assert rec.has_env_interface is True
        assert rec.env_interface_files == ["apps/worker/worker-configuration.d.ts"]
        by_name = {b.name: b for b in rec.bindings}
        assert by_name["DB"].in_env_interface is True
        assert by_name["DB"].env_type == "D1Database"
        assert by_name["GENERATED_SECRET"].in_wrangler is False
        assert by_name["GENERATED_SECRET"].in_env_interface is True
        assert by_name["GENERATED_SECRET"].env_type == "string"

    def test_named_wrangler_env_override_and_parse_error_guard(self):
        parser = TypeScriptParser()
        pf = parser.parse_file(
            "src/index.ts",
            "export async function run(env: any) { return [env.DB.prepare('SELECT 1'), env.PROD_ONLY]; }\n",
        )
        cfg = parse_wrangler_config(
            "wrangler.toml",
            """
name = "multi"
[[d1_databases]]
binding = "DB"
database_name = "dev-db"
[env.production]
[[env.production.d1_databases]]
binding = "DB"
database_name = "prod-db"
[env.production.vars]
PROD_ONLY = "enabled"
""",
        )
        rec = reconcile_worker_bindings([cfg], [pf])[0]
        # Both default and production DB bindings plus production-only PROD_ONLY are marked used.
        assert all(b.in_wrangler for b in rec.bindings)
        assert all(b.used_by_count == 1 for b in rec.bindings)
        assert len(rec.use_edges) == 3

        # Malformed wrangler.toml must not fabricate undeclared bindings.
        bad_cfg = parse_wrangler_config("wrangler.toml", "[[broken = [")
        bad_rec = reconcile_worker_bindings([bad_cfg], [pf])[0]
        assert bad_rec.bindings == []
        assert bad_rec.use_edges == []


class TestExtractorQueriesMCPAndHarness:
    def test_wrangler_extractor_writes_uses_binding_and_references_binding(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            'name = "demo"\nmain = "src/index.ts"\n'
            '[[d1_databases]]\nbinding = "DB"\ndatabase_name = "demo-db"\n'
            '[vars]\nMODE = "secret_plain_value_never_stored"\n',
            encoding="utf-8",
        )
        parser = TypeScriptParser()
        pf = parser.parse_file(
            "src/index.ts",
            """
export interface Env {
  DB: D1Database;
  MODE: string;
  API_SECRET: string;
}
export async function handle(env: Env) {
  const a = env.DB.prepare('SELECT 1');
  const b = env.API_SECRET;
  const c = env.TYPO_KV;
  return [a, b, c];
}
""",
        )

        graph = MagicMock()
        graph.repo_id = "demo_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf])

        assert res.worker_configs_found == 1
        assert res.bindings_found == 2
        assert res.undeclared_bindings_found == 2
        assert res.binding_uses_created == 3

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert "secret_plain_value_never_stored" not in json.dumps(node_calls)
        wc = node_calls["WorkerConfig"][0]
        assert wc["has_env_interface"] is True
        assert wc["env_interface_files"] == ["src/index.ts"]

        # Every Binding node in the batch must share identical keys (FalkorDB UNWIND invariant).
        bindings = node_calls["Binding"]
        key_sets = {frozenset(b.keys()) for b in bindings}
        assert len(key_sets) == 1

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert set(rel_calls) == {
            "HAS_WORKER_CONFIG",
            "ENTRY_FILE",
            "DECLARES_BINDING",
            "REFERENCES_BINDING",
            "USES_BINDING",
            "HAS_SECRET",
            "USES_SECRET",
            "HAS_D1_QUERY",
            "EXECUTES_D1_QUERY",
            "RUNS_ON_BINDING",
        }
        assert {(r["from_id"], r["to_id"]) for r in rel_calls["REFERENCES_BINDING"]} == {
            ("worker_config::wrangler.toml", "binding::wrangler.toml::undeclared::API_SECRET"),
            ("worker_config::wrangler.toml", "binding::wrangler.toml::undeclared::TYPO_KV"),
        }
        assert {(r["from_id"], r["to_id"]) for r in rel_calls["USES_BINDING"]} == {
            ("func::src/index.ts::handle", "binding::wrangler.toml::d1::DB"),
            ("func::src/index.ts::handle", "binding::wrangler.toml::undeclared::API_SECRET"),
            ("func::src/index.ts::handle", "binding::wrangler.toml::undeclared::TYPO_KV"),
        }

    def test_query_engine_get_binding_usage_and_include_undeclared(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "id": "binding::apps/worker/wrangler.toml::d1::DB",
                        "name": "DB",
                        "kind": "d1",
                        "resource": "db-1",
                        "scope": "apps/worker",
                        "file_path": "apps/worker/wrangler.toml",
                        "env": "",
                        "in_wrangler": True,
                        "in_env_interface": True,
                        "env_type": "D1Database",
                        "env_file_path": "apps/worker/src/env.ts",
                        "used_by_count": 1,
                        "has_env_interface": True,
                    },
                    {
                        "id": "binding::apps/worker/wrangler.toml::workers_ai::AI",
                        "name": "AI",
                        "kind": "workers_ai",
                        "resource": "",
                        "scope": "apps/worker",
                        "file_path": "apps/worker/wrangler.toml",
                        "env": "",
                        "in_wrangler": True,
                        "in_env_interface": False,
                        "env_type": "",
                        "env_file_path": "",
                        "used_by_count": 0,
                        "has_env_interface": True,
                    },
                    {
                        "id": "binding::apps/worker/wrangler.toml::undeclared::MISSING_KV",
                        "name": "MISSING_KV",
                        "kind": "undeclared",
                        "resource": "",
                        "scope": "apps/worker",
                        "file_path": "apps/worker/wrangler.toml",
                        "env": "",
                        "in_wrangler": False,
                        "in_env_interface": False,
                        "env_type": "",
                        "env_file_path": "",
                        "used_by_count": 1,
                        "has_env_interface": True,
                    },
                    {
                        "id": "binding::apps/worker/wrangler.toml::undeclared::AUTH_SECRET",
                        "name": "AUTH_SECRET",
                        "kind": "undeclared",
                        "resource": "",
                        "scope": "apps/worker",
                        "file_path": "apps/worker/wrangler.toml",
                        "env": "",
                        "in_wrangler": False,
                        "in_env_interface": True,
                        "env_type": "string",
                        "env_file_path": "apps/worker/src/env.ts",
                        "used_by_count": 1,
                        "has_env_interface": True,
                    },
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "binding_id": "binding::apps/worker/wrangler.toml::d1::DB",
                        "caller_labels": ["Function"],
                        "caller_name": "GET /",
                        "caller_qualified_name": "apps/worker/src/routes/tasks.ts::GET /",
                        "caller_file_path": "apps/worker/src/routes/tasks.ts",
                    },
                    {
                        "binding_id": "binding::apps/worker/wrangler.toml::undeclared::MISSING_KV",
                        "caller_labels": ["Function"],
                        "caller_name": "PATCH /:id",
                        "caller_qualified_name": "apps/worker/src/routes/tasks.ts::PATCH /:id",
                        "caller_file_path": "apps/worker/src/routes/tasks.ts",
                    },
                    {
                        "binding_id": "binding::apps/worker/wrangler.toml::undeclared::AUTH_SECRET",
                        "caller_labels": ["Function"],
                        "caller_name": "requireAuth",
                        "caller_qualified_name": "apps/worker/src/middleware/auth.ts::requireAuth",
                        "caller_file_path": "apps/worker/src/middleware/auth.ts",
                    },
                ],
                summary={},
            ),
        ]

        engine = QueryEngine(graph)
        report = engine.get_binding_usage(scope="apps/worker")
        assert report["total_bindings"] == 4
        assert report["total_uses"] == 3
        assert [b["name"] for b in report["used_bindings"]] == ["DB", "MISSING_KV", "AUTH_SECRET"]
        assert [b["name"] for b in report["declared_unused"]] == ["AI"]
        assert [b["name"] for b in report["used_undeclared"]] == ["MISSING_KV", "AUTH_SECRET"]
        assert {(m["name"], m["mismatch"]) for m in report["env_interface_mismatches"]} == {
            ("AI", "missing_from_env_interface"),
            ("AUTH_SECRET", "missing_from_wrangler"),
        }

    @pytest.mark.asyncio
    async def test_mcp_gristle_binding_usage_delegates(self):
        engine = MagicMock()
        engine.get_binding_usage.return_value = {
            "total_bindings": 1,
            "total_uses": 1,
            "used_bindings": [],
            "declared_unused": [],
            "used_undeclared": [],
            "env_interface_mismatches": [],
        }
        orig = mcp_server._engines.copy()
        mcp_server._engines.clear()
        mcp_server._engines["r1"] = engine
        try:
            res = await mcp_server.gristle_binding_usage(scope="apps/worker", name="DB")
            assert res["total_uses"] == 1
            engine.get_binding_usage.assert_called_once_with(scope="apps/worker", name="DB")
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(orig)

    def test_precision_harness_binding_uses_and_audit_checks(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "caller": "apps/worker/src/index.ts::GET /",
                        "scope": "apps/worker",
                        "binding": "DB",
                        "in_wrangler": True,
                        "in_env_interface": True,
                    }
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "scope": "apps/worker",
                        "name": "DB",
                        "kind": "d1",
                        "in_wrangler": True,
                        "in_env_interface": True,
                        "env_type": "D1Database",
                        "used_by_count": 1,
                    }
                ],
                summary={},
            ),
        ]
        u_res = check_binding_uses(
            graph,
            {
                "expected": [
                    {
                        "caller": "apps/worker/src/index.ts::GET /",
                        "scope": "apps/worker",
                        "binding": "DB",
                        "in_wrangler": True,
                        "in_env_interface": True,
                    }
                ]
            },
        )
        assert u_res[0].passed is True

        a_res = check_binding_audit(
            graph,
            {
                "expected": [
                    {
                        "scope": "apps/worker",
                        "name": "DB",
                        "kind": "d1",
                        "in_wrangler": True,
                        "in_env_interface": True,
                        "env_type": "D1Database",
                        "used_by_count": 1,
                    }
                ]
            },
        )
        assert a_res[0].passed is True
