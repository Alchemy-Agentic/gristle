"""Tests for Cloudflare Wrangler config & Binding parsing, extraction, queries, and MCP tools."""

from __future__ import annotations

import dataclasses
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from evals.precision import check_bindings, check_worker_configs
from gristle.graph.client import QueryResult, _label_for_id
from gristle.ingestion.wrangler_extractor import WranglerExtractor, collect_wrangler_configs
from gristle.mcp import server as mcp_server
from gristle.parsers.wrangler import (
    is_dev_vars_path,
    is_wrangler_config_path,
    parse_wrangler_config,
)
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


def _bindings_map(cfg: Any) -> dict[tuple[str, str, str], Any]:
    return {(b.env, b.kind, b.name): b for b in cfg.bindings}


class TestWranglerPathHelpers:
    def test_wrangler_config_paths(self):
        assert is_wrangler_config_path("wrangler.toml") is True
        assert is_wrangler_config_path("apps/worker/wrangler.json") is True
        assert is_wrangler_config_path("apps/web/wrangler.jsonc") is True
        assert is_wrangler_config_path("apps\\web\\wrangler.toml") is True
        assert is_wrangler_config_path("wrangler.yaml") is False
        assert is_wrangler_config_path("my-wrangler.toml") is False

    def test_dev_vars_paths_exclude_templates(self):
        assert is_dev_vars_path(".dev.vars") is True
        assert is_dev_vars_path("apps/worker/.dev.vars") is True
        assert is_dev_vars_path("apps/worker/.dev.vars.staging") is True
        assert is_dev_vars_path(".dev.vars.example") is False
        assert is_dev_vars_path("apps/worker/.dev.vars.sample") is False
        assert is_dev_vars_path("apps/worker/.dev.vars.template") is False
        assert is_dev_vars_path(".env") is False


class TestWranglerTomlParsing:
    def test_full_worker_config_all_bindings_routes_domains_crons_and_envs(self):
        secret_sentinel = "sk_live_synthetic_never_store_0123456789abcdef"
        plain_sentinel = "plain_staging_value_never_store_999"
        toml_text = f"""
name = "core-api"
main = "./src/index.ts"
compatibility_date = 2026-02-01
compatibility_flags = ["nodejs_compat", "streams_enable_constructors"]

route = "legacy.example.test/*"

[[routes]]
pattern = "api.example.test/*"
zone_name = "example.test"

[[routes]]
pattern = "app.example.test"
custom_domain = true

[triggers]
crons = ["*/5 * * * *", "0 2 * * *"]

[assets]
directory = "./public"
binding = "ASSETS"

[[d1_databases]]
binding = "DB"
database_name = "core-db"
database_id = "d1-id-1"

[[kv_namespaces]]
binding = "CACHE"
id = "kv-id-1"

[[r2_buckets]]
binding = "DOCS"
bucket_name = "core-docs"

[durable_objects]
bindings = [
  {{ name = "ROOMS", class_name = "RoomDO" }},
  {{ name = "EXT", class_name = "RemoteDO", script_name = "other-worker" }},
]

[[queues.producers]]
binding = "JOBS"
queue = "jobs-queue"

[[queues.consumers]]
queue = "jobs-queue"

[ai]
binding = "AI"

[[services]]
binding = "AUTH"
service = "auth-worker"
entrypoint = "AuthEntrypoint"

[[ratelimits]]
name = "API_LIMIT"
namespace_id = "1001"
simple = {{ limit = 60, period = 60 }}

[[unsafe.bindings]]
name = "LEGACY_LIMIT"
type = "ratelimit"
namespace_id = "1002"

[[unsafe.bindings]]
name = "CUSTOM_UNSAFE"
type = "custom_kind"

[[hyperdrive]]
binding = "HD"
id = "hd-1"

[[vectorize]]
binding = "VEC"
index_name = "docs-idx"

[[analytics_engine_datasets]]
binding = "METRICS"
dataset = "api_metrics"

[browser]
binding = "BROWSER"

[images]
binding = "IMAGES"

[[workflows]]
binding = "ONBOARDING"
name = "onboarding-wf"
class_name = "OnboardingWorkflow"

[[send_email]]
name = "MAILER"
destination_address = "ops@example.test"

[[mtls_certificates]]
binding = "CLIENT_CERT"
certificate_id = "cert-1"

[[dispatch_namespaces]]
binding = "DISPATCH"
namespace = "tenants"

[version_metadata]
binding = "CF_VERSION"

[[secrets_store_secrets]]
binding = "STORE_SECRET"
store_id = "store-1"
secret_name = "provider_token"

[vars]
APP_ENV = "{plain_sentinel}"
EMPTY_VAR = ""
PROVIDER_KEY = "{secret_sentinel}"
PUBLIC_API_KEY = "pub_non_secret_identifier"
PLACEHOLDER_SECRET = "changeme"

[env.production]
routes = [
  {{ pattern = "prod.example.test", custom_domain = true }},
  "prod-api.example.test/*",
]

[env.production.triggers]
crons = ["0 0 * * *"]

[env.production.vars]
APP_ENV = "production"
API_SECRET = "fixture_secret_value_abc123"
"""
        cfg = parse_wrangler_config("apps/worker/wrangler.toml", toml_text)

        assert cfg.parse_error is False
        assert cfg.file_path == "apps/worker/wrangler.toml"
        assert cfg.scope == "apps/worker"
        assert cfg.name == "core-api"
        assert cfg.main == "./src/index.ts"
        assert cfg.main_path == "apps/worker/src/index.ts"
        assert cfg.compatibility_date == "2026-02-01"
        assert cfg.compatibility_flags == ["nodejs_compat", "streams_enable_constructors"]
        assert cfg.routes == ["api.example.test/*", "legacy.example.test/*", "prod-api.example.test/*"]
        assert cfg.custom_domains == ["app.example.test", "prod.example.test"]
        assert cfg.crons == ["*/5 * * * *", "0 0 * * *", "0 2 * * *"]
        assert cfg.queue_consumers == ["jobs-queue"]
        assert cfg.assets_directory == "./public"
        assert cfg.assets_binding == "ASSETS"
        assert cfg.environments == ["production"]
        assert cfg.var_names == [
            "API_SECRET",
            "APP_ENV",
            "EMPTY_VAR",
            "PLACEHOLDER_SECRET",
            "PROVIDER_KEY",
            "PUBLIC_API_KEY",
        ]

        # Security boundary: neither secret nor plaintext [vars] values may appear anywhere.
        serialized = json.dumps(dataclasses.asdict(cfg))
        assert secret_sentinel not in serialized
        assert plain_sentinel not in serialized
        assert "fixture_secret_value_abc123" not in serialized

        bmap = _bindings_map(cfg)
        assert bmap[("", "d1", "DB")].resource == "core-db"
        assert bmap[("", "kv", "CACHE")].resource == "kv-id-1"
        assert bmap[("", "r2", "DOCS")].resource == "core-docs"
        assert bmap[("", "durable_objects", "ROOMS")].resource == "RoomDO"
        assert bmap[("", "durable_objects", "EXT")].resource == "other-worker:RemoteDO"
        assert bmap[("", "queue", "JOBS")].resource == "jobs-queue"
        assert bmap[("", "workers_ai", "AI")].resource == ""
        assert bmap[("", "service", "AUTH")].resource == "auth-worker:AuthEntrypoint"
        assert bmap[("", "assets", "ASSETS")].resource == "./public"
        assert bmap[("", "rate_limit", "API_LIMIT")].resource == "1001"
        assert bmap[("", "rate_limit", "LEGACY_LIMIT")].resource == "1002"
        assert bmap[("", "unsafe", "CUSTOM_UNSAFE")].resource == "custom_kind"
        assert bmap[("", "hyperdrive", "HD")].resource == "hd-1"
        assert bmap[("", "vectorize", "VEC")].resource == "docs-idx"
        assert bmap[("", "analytics_engine", "METRICS")].resource == "api_metrics"
        assert bmap[("", "browser", "BROWSER")].resource == ""
        assert bmap[("", "images", "IMAGES")].resource == ""
        assert bmap[("", "workflow", "ONBOARDING")].resource == "OnboardingWorkflow"
        assert bmap[("", "send_email", "MAILER")].resource == "ops@example.test"
        assert bmap[("", "mtls", "CLIENT_CERT")].resource == "cert-1"
        assert bmap[("", "dispatch_namespace", "DISPATCH")].resource == "tenants"
        assert bmap[("", "version_metadata", "CF_VERSION")].resource == ""
        assert bmap[("", "secrets_store", "STORE_SECRET")].resource == "provider_token"

        # [vars] metadata: names, has_value, and looks_secret only; resource always empty.
        assert bmap[("", "var", "APP_ENV")].resource == ""
        assert bmap[("", "var", "APP_ENV")].has_value is True
        assert bmap[("", "var", "APP_ENV")].looks_secret is False

        assert bmap[("", "var", "EMPTY_VAR")].has_value is False
        assert bmap[("", "var", "EMPTY_VAR")].looks_secret is False

        assert bmap[("", "var", "PROVIDER_KEY")].has_value is True
        assert bmap[("", "var", "PROVIDER_KEY")].looks_secret is True

        assert bmap[("", "var", "PUBLIC_API_KEY")].has_value is True
        assert bmap[("", "var", "PUBLIC_API_KEY")].looks_secret is False

        assert bmap[("", "var", "PLACEHOLDER_SECRET")].has_value is True
        assert bmap[("", "var", "PLACEHOLDER_SECRET")].looks_secret is False

        assert bmap[("production", "var", "API_SECRET")].has_value is True
        assert bmap[("production", "var", "API_SECRET")].looks_secret is True

    def test_wrangler_jsonc_and_malformed_handling(self):
        jsonc = """
        {
          // JSONC config with comments and trailing commas
          "name": "web-proxy",
          "main": "src/proxy.ts",
          "compatibility_date": "2026-01-10",
          "assets": { "directory": "dist", "binding": "ASSETS", },
          "routes": [
            { "pattern": "web.example.test", "custom_domain": true, },
            { "pattern": "web.example.test/api/*", "zone_name": "example.test", },
          ],
          "vars": {
            "ORIGIN_URL": "https://web.example.test",
          },
        }
        """
        cfg = parse_wrangler_config("apps/web/wrangler.jsonc", jsonc)
        assert cfg.parse_error is False
        assert cfg.name == "web-proxy"
        assert cfg.main_path == "apps/web/src/proxy.ts"
        assert cfg.routes == ["web.example.test/api/*"]
        assert cfg.custom_domains == ["web.example.test"]
        assert cfg.assets_directory == "dist"
        assert cfg.assets_binding == "ASSETS"
        assert cfg.var_names == ["ORIGIN_URL"]
        assert "https://web.example.test" not in json.dumps(dataclasses.asdict(cfg))

        bad = parse_wrangler_config("apps/bad/wrangler.toml", "[[broken = [")
        assert bad.parse_error is True
        assert bad.scope == "apps/bad"
        assert bad.bindings == []


class TestWranglerExtractorAndQueries:
    def test_collect_checks_committed_dev_vars_by_filename_only_and_respects_gitignore(self, tmp_path: Path):
        (tmp_path / ".gitignore").write_text("apps/safe/.dev.vars\n", encoding="utf-8")

        safe_dir = tmp_path / "apps" / "safe"
        safe_dir.mkdir(parents=True)
        (safe_dir / "wrangler.toml").write_text('name = "safe"\nmain = "src/index.ts"\n', encoding="utf-8")
        (safe_dir / ".dev.vars").write_text("TOP_SECRET=gitignored_secret_value\n", encoding="utf-8")
        (safe_dir / ".dev.vars.example").write_text("TOP_SECRET=\n", encoding="utf-8")

        exposed_dir = tmp_path / "apps" / "exposed"
        exposed_dir.mkdir(parents=True)
        (exposed_dir / "wrangler.toml").write_text('name = "exposed"\nmain = "src/index.ts"\n', encoding="utf-8")
        (exposed_dir / ".dev.vars").write_text("EXPOSED_SECRET=must_never_be_read_777\n", encoding="utf-8")

        configs = collect_wrangler_configs(tmp_path)
        by_scope = {c.scope: c for c in configs}
        assert by_scope["apps/safe"].has_committed_dev_vars is False
        assert by_scope["apps/exposed"].has_committed_dev_vars is True

        serialized = json.dumps([dataclasses.asdict(c) for c in configs])
        assert "gitignored_secret_value" not in serialized
        assert "must_never_be_read_777" not in serialized
        assert "EXPOSED_SECRET" not in serialized

    def test_extractor_writes_worker_config_binding_nodes_and_edges(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            'name = "demo"\nmain = "src/index.ts"\ncompatibility_date = "2026-01-15"\n'
            '[[d1_databases]]\nbinding = "DB"\ndatabase_name = "demo-db"\n'
            '[vars]\nMODE = "prod"\n',
            encoding="utf-8",
        )

        graph = MagicMock()
        graph.repo_id = "demo_repo"
        res = WranglerExtractor(graph, tmp_path).extract()

        assert res.worker_configs_found == 1
        assert res.bindings_found == 2
        assert res.nodes_created == 3
        assert res.relationships_created == 3

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert set(node_calls) == {"WorkerConfig", "Binding"}
        wc = node_calls["WorkerConfig"][0]
        assert wc["id"] == "worker_config::wrangler.toml"
        assert wc["compatibility_date"] == "2026-01-15"
        assert wc["var_names"] == ["MODE"]
        assert "prod" not in json.dumps(node_calls)

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert set(rel_calls) == {"HAS_WORKER_CONFIG", "DECLARES_BINDING"}
        assert rel_calls["HAS_WORKER_CONFIG"] == [
            {"from_id": "repo::demo_repo", "to_id": "worker_config::wrangler.toml"}
        ]
        assert {(r["from_id"], r["to_id"]) for r in rel_calls["DECLARES_BINDING"]} == {
            ("worker_config::wrangler.toml", "binding::wrangler.toml::d1::DB"),
            ("worker_config::wrangler.toml", "binding::wrangler.toml::var::MODE"),
        }

        # Verify graph/client.py id-prefix label mapping covers all new labels.
        assert _label_for_id("repo::demo_repo") == "Repository"
        assert _label_for_id("platform::d1::.") == "Platform"
        assert _label_for_id("worker_config::wrangler.toml") == "WorkerConfig"
        assert _label_for_id("binding::wrangler.toml::d1::DB") == "Binding"

    def test_extractor_is_noop_when_no_wrangler_files_exist(self, tmp_path: Path):
        (tmp_path / "package.json").write_text('{"name":"plain"}', encoding="utf-8")
        graph = MagicMock()
        graph.repo_id = "plain"
        res = WranglerExtractor(graph, tmp_path).extract()
        assert res.worker_configs_found == 0
        assert res.bindings_found == 0
        graph.batch_create_nodes.assert_not_called()

    def test_query_engine_get_worker_configs_and_get_bindings(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "file_path": "apps/worker/wrangler.toml",
                        "scope": "apps/worker",
                        "name": "api",
                        "main": "src/index.ts",
                        "main_path": "apps/worker/src/index.ts",
                        "compatibility_date": "2026-01-15",
                        "compatibility_flags": [],
                        "routes": ["api.example.test/*"],
                        "custom_domains": [],
                        "crons": [],
                        "queue_consumers": [],
                        "pages_build_output_dir": "",
                        "assets_directory": "",
                        "assets_binding": "",
                        "var_names": ["APP_ENV"],
                        "environments": [],
                        "has_committed_dev_vars": False,
                        "parse_error": False,
                    }
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "file_path": "apps/worker/wrangler.toml",
                        "name": "DB",
                        "kind": "d1",
                        "resource": "api-db",
                        "env": "",
                        "has_value": False,
                        "looks_secret": False,
                    }
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "name": "DB",
                        "kind": "d1",
                        "resource": "api-db",
                        "scope": "apps/worker",
                        "file_path": "apps/worker/wrangler.toml",
                        "env": "",
                        "has_value": False,
                        "looks_secret": False,
                    }
                ],
                summary={},
            ),
        ]
        engine = QueryEngine(graph)
        wcs = engine.get_worker_configs(scope="apps/worker")
        assert wcs["total"] == 1
        assert wcs["total_bindings"] == 1
        assert wcs["workers"][0]["bindings"][0]["name"] == "DB"

        bs = engine.get_bindings(kind="d1", scope="apps/worker", name="DB")
        assert bs["total"] == 1
        assert bs["by_kind"] == {"d1": 1}

    @pytest.mark.asyncio
    async def test_mcp_tools_delegate_to_engine(self):
        engine = MagicMock()
        engine.get_worker_configs.return_value = {"total": 1, "total_bindings": 2, "workers": []}
        engine.get_bindings.return_value = {"total": 2, "by_kind": {"d1": 1, "var": 1}, "bindings": []}
        orig = mcp_server._engines.copy()
        mcp_server._engines.clear()
        mcp_server._engines["r1"] = engine
        try:
            res_wc = await mcp_server.gristle_worker_configs(scope="apps/worker")
            assert res_wc["total"] == 1
            engine.get_worker_configs.assert_called_once_with(scope="apps/worker")

            res_b = await mcp_server.gristle_bindings(kind="d1", scope="apps/worker", name="DB")
            assert res_b["total"] == 2
            engine.get_bindings.assert_called_once_with(
                kind="d1", scope="apps/worker", name="DB", include_undeclared=False
            )
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(orig)

    def test_precision_harness_checks(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "file_path": "wrangler.toml",
                        "scope": ".",
                        "name": "w",
                        "main": "src/index.ts",
                        "compatibility_date": "2026-01-15",
                        "routes": ["api.example.test/*"],
                        "custom_domains": ["app.example.test"],
                        "crons": ["0 * * * *"],
                        "var_names": ["APP_ENV"],
                    }
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "file_path": "wrangler.toml",
                        "env": "",
                        "kind": "d1",
                        "name": "DB",
                        "resource": "w-db",
                        "has_value": False,
                        "looks_secret": False,
                    },
                    {
                        "file_path": "wrangler.toml",
                        "env": "",
                        "kind": "var",
                        "name": "APP_ENV",
                        "resource": "",
                        "has_value": True,
                        "looks_secret": False,
                    },
                ],
                summary={},
            ),
        ]
        wc_res = check_worker_configs(
            graph,
            {
                "expected": [
                    {
                        "file_path": "wrangler.toml",
                        "scope": ".",
                        "name": "w",
                        "main": "src/index.ts",
                        "compatibility_date": "2026-01-15",
                        "routes": ["api.example.test/*"],
                        "custom_domains": ["app.example.test"],
                        "crons": ["0 * * * *"],
                        "var_names": ["APP_ENV"],
                    }
                ]
            },
        )
        assert wc_res[0].passed is True

        b_res = check_bindings(
            graph,
            {
                "expected": [
                    {"file_path": "wrangler.toml", "kind": "d1", "name": "DB", "resource": "w-db"},
                    {
                        "file_path": "wrangler.toml",
                        "kind": "var",
                        "name": "APP_ENV",
                        "resource": "",
                        "has_value": True,
                        "looks_secret": False,
                    },
                ]
            },
        )
        assert b_res[0].passed is True
