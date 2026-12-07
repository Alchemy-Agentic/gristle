"""Tests for Cloudflare Worker entry points resolved from wrangler `main`."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from evals.precision import check_worker_entry_points
from gristle.graph.client import QueryResult, _label_for_id
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser
from gristle.parsers.worker_entry_points import (
    extract_worker_main_handlers,
    reconcile_worker_entry_points,
    resolve_main_file,
)
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestMainFileResolution:
    def test_resolves_exact_extensionless_index_and_js_to_ts(self):
        files = {
            "apps/worker/src/index.ts",
            "apps/js-worker/src/main.js",
            "apps/dir-worker/src/entry/index.mts",
        }
        assert resolve_main_file("apps/worker/src/index.ts", files) == "apps/worker/src/index.ts"
        assert resolve_main_file("apps/worker/src/index.js", files) == "apps/worker/src/index.ts"
        assert resolve_main_file("apps/worker/src/index", files) == "apps/worker/src/index.ts"
        assert resolve_main_file("apps/js-worker/src/main.js", files) == "apps/js-worker/src/main.js"
        assert resolve_main_file("apps/dir-worker/src/entry", files) == "apps/dir-worker/src/entry/index.mts"
        assert resolve_main_file("apps/worker/src/missing.ts", files) is None
        assert resolve_main_file("", files) is None


class TestWorkerMainHandlerExtraction:
    def test_inline_named_delegated_and_reliability_signals(self):
        parser = TypeScriptParser()
        code = """
import { Hono } from 'hono';
import { onQueue } from './handlers/queue.js';
import * as mail from './handlers/email.js';

const app = new Hono();
app.get('/health', (c) => c.json({ ok: true }));

async function handleTail(events: TraceItem[], env: Env) {
  await env.METRICS_KV.put('tail', String(events.length));
}

export default {
  fetch: app.fetch,
  async scheduled(_controller: ScheduledController, env: Env, ctx: ExecutionContext) {
    try {
      ctx.waitUntil(env.CACHE.delete('stale'));
    } catch (err) {
      console.error(err);
    }
  },
  queue: onQueue,
  email: mail.handleEmail,
  tail: handleTail,
};
"""
        pf = parser.parse_file("apps/worker/src/index.ts", code)
        handlers = extract_worker_main_handlers("apps/worker/src/index.ts", code, pf)
        by_kind = {h.kind: h for h in handlers}
        assert set(by_kind) == {"fetch", "scheduled", "queue", "email", "tail"}

        assert by_kind["fetch"].handler_style == "router_delegate"
        assert by_kind["fetch"].handler_name == "app.fetch"
        assert by_kind["fetch"].target_qualified_name == ""

        # Inline scheduled synthesized into real Function with binding_uses and reliability facts.
        assert by_kind["scheduled"].handler_style == "inline"
        assert by_kind["scheduled"].target_qualified_name == "apps/worker/src/index.ts::scheduled"
        assert by_kind["scheduled"].has_error_handling is True
        assert by_kind["scheduled"].swallows_errors is True
        assert by_kind["scheduled"].uses_wait_until is True
        sched_fn = next(f for f in pf.functions if f.name == "scheduled")
        assert sched_fn.is_entry_point is True
        assert sched_fn.entry_point_reason == "worker_scheduled"
        assert sched_fn.binding_uses == ["CACHE"]
        # Synthesized function owns CACHE, so orphan file-level binding_uses drops it.
        assert pf.binding_uses == []

        # Local named ref `tail: handleTail` promoted to entry point.
        assert by_kind["tail"].handler_style == "named_ref"
        assert by_kind["tail"].target_qualified_name == "apps/worker/src/index.ts::handleTail"
        tail_fn = next(f for f in pf.functions if f.name == "handleTail")
        assert tail_fn.is_entry_point is True
        assert tail_fn.entry_point_reason == "worker_tail"

        # Imported refs defer target_qualified_name to cross-file reconciliation.
        assert by_kind["queue"].target_ref_name == "onQueue"
        assert by_kind["email"].target_ref_name == "mail.handleEmail"

    def test_wrapper_call_local_const_satisfies_and_export_as_default(self):
        parser = TypeScriptParser()
        code = """
const worker = {
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    try {
      ctx.waitUntil(env.LOGS.put('hit', request.url));
      return new Response('ok');
    } catch (err) {
      return new Response('error', { status: 500 });
    }
  },
  async scheduled(_ctrl: ScheduledController, env: Env) {
    try {
      await env.DB.prepare('SELECT 1').run();
    } catch (err) {
      console.error(err);
      throw err;
    }
  },
} satisfies ExportedHandler<Env>;

export default withSentry({ dsn: 'https://example.test' }, worker);
"""
        pf = parser.parse_file("src/worker.ts", code)
        handlers = extract_worker_main_handlers("src/worker.ts", code, pf)
        by_kind = {h.kind: h for h in handlers}
        assert set(by_kind) == {"fetch", "scheduled"}

        # fetch catches and returns 500 -> does NOT swallow errors.
        assert by_kind["fetch"].swallows_errors is False
        assert by_kind["fetch"].uses_wait_until is True
        # scheduled catches and rethrows -> does NOT swallow errors.
        assert by_kind["scheduled"].swallows_errors is False
        assert by_kind["scheduled"].has_error_handling is True

        # Also test `export { handler as default }`.
        code2 = """
const handler = {
  async queue(batch: MessageBatch, env: Env) {
    for (const msg of batch.messages) {
      try {
        await env.DB.prepare('INSERT INTO jobs VALUES (?)').bind(msg.id).run();
      } catch (_err) {
        msg.retry();
      }
    }
  },
};
export { handler as default };
"""
        pf2 = parser.parse_file("src/q.ts", code2)
        h2 = extract_worker_main_handlers("src/q.ts", code2, pf2)
        assert len(h2) == 1
        assert h2[0].kind == "queue"
        assert h2[0].swallows_errors is False

    def test_worker_entrypoint_named_and_anonymous_classes_and_bare_router(self):
        parser = TypeScriptParser()
        named_cls_code = """
import { WorkerEntrypoint } from 'cloudflare:workers';

export default class ApiWorker extends WorkerEntrypoint<Env> {
  async fetch(request: Request) {
    return new Response(request.url);
  }
  async scheduled(_controller: ScheduledController) {
    await this.env.DB.prepare('DELETE FROM expired').run();
  }
}
"""
        pf_named = parser.parse_file("src/index.ts", named_cls_code)
        h_named = extract_worker_main_handlers("src/index.ts", named_cls_code, pf_named)
        by_kind = {h.kind: h for h in h_named}
        assert set(by_kind) == {"fetch", "scheduled"}
        assert by_kind["fetch"].handler_style == "class_method"
        assert by_kind["fetch"].target_qualified_name == "src/index.ts::ApiWorker.fetch"
        assert by_kind["scheduled"].target_qualified_name == "src/index.ts::ApiWorker.scheduled"
        cls_methods = {m.name: m for m in pf_named.classes[0].methods}
        assert cls_methods["scheduled"].is_entry_point is True
        assert cls_methods["scheduled"].entry_point_reason == "worker_scheduled"

        anon_cls_code = """
import { WorkerEntrypoint } from 'cloudflare:workers';
export default class extends WorkerEntrypoint<Env> {
  async queue(batch: MessageBatch) {
    await this.env.CACHE.put('n', String(batch.messages.length));
  }
}
"""
        pf_anon = parser.parse_file("src/anon.ts", anon_cls_code)
        h_anon = extract_worker_main_handlers("src/anon.ts", anon_cls_code, pf_anon)
        assert len(h_anon) == 1
        assert h_anon[0].kind == "queue"
        assert h_anon[0].handler_style == "class_method"
        assert h_anon[0].target_qualified_name == "src/anon.ts::default.queue"

        bare_router_code = """
import { Hono } from 'hono';
const app = new Hono();
app.get('/', (c) => c.text('hi'));
export default app;
"""
        pf_bare = parser.parse_file("src/bare.ts", bare_router_code)
        h_bare = extract_worker_main_handlers("src/bare.ts", bare_router_code, pf_bare)
        assert len(h_bare) == 1
        assert h_bare[0].kind == "fetch"
        assert h_bare[0].handler_style == "router_delegate"
        assert h_bare[0].handler_name == "app"

    def test_javascript_worker_and_existing_serverless_fetch_reuse(self):
        js_parser = JavaScriptParser()
        js_code = """
export default {
  async fetch(request, env) {
    return new Response(env.APP_ENV || 'ok');
  },
  async scheduled(controller, env) {
    await env.CACHE.delete('stale');
  },
};
"""
        # Path matches _WORKER_ENTRY_RE so _extract_serverless_routes already creates `ALL /billing`.
        pf = js_parser.parse_file("workers/billing/src/index.js", js_code)
        initial_count = len(pf.functions)
        handlers = extract_worker_main_handlers("workers/billing/src/index.js", js_code, pf)
        by_kind = {h.kind: h for h in handlers}
        assert set(by_kind) == {"fetch", "scheduled"}
        # fetch reuses the existing synthesized `ALL /billing` function (no duplicate Function node).
        assert by_kind["fetch"].target_qualified_name == "workers/billing/src/index.js::ALL /billing"
        # scheduled adds exactly 1 new synthesized Function.
        assert len(pf.functions) == initial_count + 1
        assert by_kind["scheduled"].target_qualified_name == "workers/billing/src/index.js::scheduled"


class TestCrossFileReconciliationExtractorQueriesAndMCP:
    def test_cross_file_barrel_and_namespace_resolution_and_extractor(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            'name = "jobs-worker"\nmain = "src/index.ts"\n'
            '[triggers]\ncrons = ["0 * * * *"]\n'
            '[[queues.consumers]]\nqueue = "jobs-q"\n',
            encoding="utf-8",
        )
        parser = TypeScriptParser()
        index_src = """
import { handleCron } from './handlers/index.js';
import * as q from './handlers/queue.js';
export default {
  scheduled: handleCron,
  queue: q.processBatch,
};
"""
        barrel_src = "export { runScheduled as handleCron } from './cron.js';\n"
        cron_src = """
export async function runScheduled(_ctrl: ScheduledController, env: Env) {
  try {
    await env.DB.prepare('SELECT 1').run();
  } catch (err) {
    console.error(err);
  }
}
"""
        queue_src = """
export async function processBatch(batch: MessageBatch, _env: Env, ctx: ExecutionContext) {
  ctx.waitUntil(Promise.resolve(batch.messages.length));
}
"""
        pf_index = parser.parse_file("src/index.ts", index_src)
        extract_worker_main_handlers("src/index.ts", index_src, pf_index)
        pf_barrel = parser.parse_file("src/handlers/index.ts", barrel_src)
        pf_cron = parser.parse_file("src/handlers/cron.ts", cron_src)
        pf_queue = parser.parse_file("src/handlers/queue.ts", queue_src)

        cfg = parse_wrangler_config(
            "wrangler.toml",
            (tmp_path / "wrangler.toml").read_text(encoding="utf-8"),
        )
        rec = reconcile_worker_entry_points([cfg], [pf_index, pf_barrel, pf_cron, pf_queue])[0]
        assert rec.main_file_path == "src/index.ts"
        by_kind = {ep.kind: ep for ep in rec.entry_points}
        assert by_kind["scheduled"].target_function_id == "func::src/handlers/cron.ts::runScheduled"
        assert by_kind["scheduled"].crons == ["0 * * * *"]
        assert by_kind["scheduled"].swallows_errors is True
        assert by_kind["queue"].target_function_id == "func::src/handlers/queue.ts::processBatch"
        assert by_kind["queue"].queues == ["jobs-q"]
        assert by_kind["queue"].uses_wait_until is True
        assert set(rec.promoted_functions) == {
            ("func::src/handlers/cron.ts::runScheduled", "worker_scheduled"),
            ("func::src/handlers/queue.ts::processBatch", "worker_queue"),
        }

        graph = MagicMock()
        graph.repo_id = "jobs_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf_index, pf_barrel, pf_cron, pf_queue])
        assert res.entry_points_found == 2

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert "WorkerEntryPoint" in node_calls
        ep_keys = {frozenset(n.keys()) for n in node_calls["WorkerEntryPoint"]}
        assert len(ep_keys) == 1

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert rel_calls["ENTRY_FILE"] == [{"from_id": "worker_config::wrangler.toml", "to_id": "file::src/index.ts"}]
        assert len(rel_calls["HAS_ENTRY_POINT"]) == 2
        assert len(rel_calls["HANDLES"]) == 2
        # Batched UNWIND promotion executed for cross-file functions.
        assert graph.execute.call_count == 1
        assert _label_for_id("worker_entry::wrangler.toml::scheduled") == "WorkerEntryPoint"

    def test_query_engine_get_worker_entry_points_missing_and_unconfigured(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "config_file_path": "apps/a/wrangler.toml",
                        "scope": "apps/a",
                        "worker_name": "worker-a",
                        "main": "src/index.ts",
                        "main_path": "apps/a/src/index.ts",
                        "crons": ["0 * * * *"],
                        "queue_consumers": ["jobs"],
                        "parse_error": False,
                        "resolved_main_file": "apps/a/src/index.ts",
                    },
                    {
                        "config_file_path": "apps/b/wrangler.toml",
                        "scope": "apps/b",
                        "worker_name": "worker-b",
                        "main": "src/missing.ts",
                        "main_path": "apps/b/src/missing.ts",
                        "crons": [],
                        "queue_consumers": [],
                        "parse_error": False,
                        "resolved_main_file": "",
                    },
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "scope": "apps/a",
                        "config_file_path": "apps/a/wrangler.toml",
                        "worker_name": "worker-a",
                        "file_path": "apps/a/src/index.ts",
                        "kind": "fetch",
                        "handler_name": "app.fetch",
                        "handler_style": "router_delegate",
                        "line": 10,
                        "function_qualified_name": "",
                        "crons": [],
                        "queues": [],
                        "has_error_handling": False,
                        "swallows_errors": False,
                        "uses_wait_until": False,
                    },
                    {
                        "scope": "apps/a",
                        "config_file_path": "apps/a/wrangler.toml",
                        "worker_name": "worker-a",
                        "file_path": "apps/a/src/index.ts",
                        "kind": "scheduled",
                        "handler_name": "scheduled",
                        "handler_style": "inline",
                        "line": 11,
                        "function_qualified_name": "apps/a/src/index.ts::scheduled",
                        "crons": [],  # Simulate scheduled handler without configured crons
                        "queues": [],
                        "has_error_handling": True,
                        "swallows_errors": True,
                        "uses_wait_until": False,
                    },
                ],
                summary={},
            ),
        ]
        engine = QueryEngine(graph)
        report = engine.get_worker_entry_points()
        assert report["total"] == 2
        assert report["by_kind"] == {"fetch": 1, "scheduled": 1}
        assert {(m["scope"], m["missing"]) for m in report["missing_handlers"]} == {
            ("apps/a", "queue"),
            ("apps/b", "main_file"),
        }
        assert [(u["scope"], u["kind"]) for u in report["unconfigured_handlers"]] == [("apps/a", "scheduled")]

    @pytest.mark.asyncio
    async def test_mcp_gristle_worker_entry_points_delegates(self):
        engine = MagicMock()
        engine.get_worker_entry_points.return_value = {
            "total": 1,
            "by_kind": {"scheduled": 1},
            "entry_points": [],
            "missing_handlers": [],
            "unconfigured_handlers": [],
        }
        orig = mcp_server._engines.copy()
        mcp_server._engines.clear()
        mcp_server._engines["r1"] = engine
        try:
            res = await mcp_server.gristle_worker_entry_points(scope="apps/worker", kind="scheduled")
            assert res["total"] == 1
            engine.get_worker_entry_points.assert_called_once_with(scope="apps/worker", kind="scheduled")
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(orig)

    def test_precision_harness_check_worker_entry_points(self):
        graph = MagicMock()
        graph.execute.return_value = QueryResult(
            records=[
                {
                    "scope": "apps/worker",
                    "file_path": "apps/worker/src/index.ts",
                    "kind": "scheduled",
                    "handler_name": "scheduled",
                    "handler_style": "inline",
                    "function": "apps/worker/src/index.ts::scheduled",
                    "crons": ["0 * * * *"],
                    "queues": [],
                    "has_error_handling": True,
                    "swallows_errors": True,
                    "uses_wait_until": False,
                }
            ],
            summary={},
        )
        res = check_worker_entry_points(
            graph,
            {
                "expected": [
                    {
                        "scope": "apps/worker",
                        "kind": "scheduled",
                        "handler_name": "scheduled",
                        "handler_style": "inline",
                        "function": "apps/worker/src/index.ts::scheduled",
                        "crons": ["0 * * * *"],
                        "queues": [],
                        "has_error_handling": True,
                        "swallows_errors": True,
                        "uses_wait_until": False,
                    }
                ]
            },
        )
        assert res[0].passed is True
