"""Tests for Cloudflare Worker secrets declared vs. referenced (names only, never values)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from evals.precision import check_worker_secrets
from gristle.graph.client import QueryResult, _label_for_id
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.binding_uses import reconcile_worker_bindings
from gristle.parsers.typescript import TypeScriptParser
from gristle.parsers.worker_secrets import (
    collect_dev_vars_templates,
    is_dev_vars_template_path,
    is_secret_var_name,
    parse_dev_vars_template_names,
    reconcile_worker_secrets,
)
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestDevVarsTemplateParsingAndSecurityBoundary:
    def test_template_path_classification_excludes_real_dev_vars(self):
        assert is_dev_vars_template_path(".dev.vars.example") is True
        assert is_dev_vars_template_path("apps/worker/.dev.vars.sample") is True
        assert is_dev_vars_template_path("apps/worker/.dev.vars.template") is True
        assert is_dev_vars_template_path("apps/worker/.dev.vars.staging.example") is True
        assert is_dev_vars_template_path(".dev.vars") is False
        assert is_dev_vars_template_path("apps/worker/.dev.vars") is False
        assert is_dev_vars_template_path("apps/worker/.dev.vars.local") is False
        assert is_dev_vars_template_path(".env.example") is False

    def test_parse_dev_vars_template_names_discards_all_values(self):
        sentinel = "sk_live_must_never_be_stored_or_returned_9876543210"
        content = f"""
# Commented secret
# COMMENTED_SECRET=ignored
AUTH_SECRET=
export STRIPE_API_KEY={sentinel}
  WEBHOOK_SIGNING_SECRET = "quoted_value_never_stored"
INVALID LINE WITHOUT EQUALS
"""
        names = parse_dev_vars_template_names(content)
        assert names == ["AUTH_SECRET", "STRIPE_API_KEY", "WEBHOOK_SIGNING_SECRET"]
        serialized = json.dumps(names)
        assert sentinel not in serialized
        assert "quoted_value_never_stored" not in serialized

    def test_collect_dev_vars_templates_never_reads_real_dev_vars_and_respects_gitignore(self, tmp_path: Path):
        (tmp_path / ".gitignore").write_text("apps/ignored/.dev.vars.example\n", encoding="utf-8")
        worker_dir = tmp_path / "apps" / "worker"
        worker_dir.mkdir(parents=True)
        # Real .dev.vars must NEVER be opened or read.
        (worker_dir / ".dev.vars").write_text("REAL_ONLY_SECRET=super_secret_real_val_999\n", encoding="utf-8")
        (worker_dir / ".dev.vars.example").write_text(
            "CLERK_SECRET_KEY=never_store_example_val_111\nRESEND_API_KEY=\n",
            encoding="utf-8",
        )
        ignored_dir = tmp_path / "apps" / "ignored"
        ignored_dir.mkdir(parents=True)
        (ignored_dir / ".dev.vars.example").write_text("IGNORED_SECRET=\n", encoding="utf-8")

        templates = collect_dev_vars_templates(tmp_path)
        assert templates == {
            "apps/worker": {
                "apps/worker/.dev.vars.example": ["CLERK_SECRET_KEY", "RESEND_API_KEY"],
            }
        }
        dumped = json.dumps(templates)
        assert "REAL_ONLY_SECRET" not in dumped
        assert "super_secret_real_val_999" not in dumped
        assert "never_store_example_val_111" not in dumped

    def test_secret_var_name_classifier(self):
        assert is_secret_var_name("CLERK_SECRET_KEY") is True
        assert is_secret_var_name("STRIPE_API_KEY") is True
        assert is_secret_var_name("WEBHOOK_SECRET") is True
        assert is_secret_var_name("BOT_TOKEN") is True
        assert is_secret_var_name("SENTRY_DSN") is True
        assert is_secret_var_name("MISSING_KV") is False
        assert is_secret_var_name("PUBLIC_API_KEY") is False
        assert is_secret_var_name("CLERK_PUBLISHABLE_KEY") is False
        assert is_secret_var_name("API_BASE_URL") is False


class TestSecretReconciliationExtractorQueriesAndMCP:
    def test_reconciles_all_secret_surfaces_and_excludes_non_secrets(self):
        parser = TypeScriptParser()
        env_pf = parser.parse_file(
            "apps/worker/src/env.ts",
            """
export interface Env {
  DB: D1Database;
  ARCHIVE_BUCKET: R2Bucket;
  APP_ENV: string;
  PUBLIC_SITE_URL: string;
  AUTH_SECRET: string;
  OPTIONAL_JWT_SECRET?: string | undefined;
  STORE_TOKEN: SecretsStoreSecret;
}
""",
        )
        code_pf = parser.parse_file(
            "apps/worker/src/index.ts",
            """
export async function run(env: Env) {
  const a = env.DB.prepare('SELECT 1');
  const b = env.AUTH_SECRET;
  const c = (env as any).UNDECLARED_API_KEY;
  const d = (env as any).MISSING_KV;
  const e = await env.STORE_TOKEN.get();
  return [a, b, c, d, e];
}
""",
        )
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "api"
main = "src/index.ts"
[[d1_databases]]
binding = "DB"
database_name = "api-db"
[[secrets_store_secrets]]
binding = "STORE_TOKEN"
store_id = "store-1"
secret_name = "provider_token"
[vars]
APP_ENV = "staging"
LEAKED_WEBHOOK_SECRET = "whsec_fixtureval_0123456789abcdef"
""",
        )
        reconciled_bindings = reconcile_worker_bindings([cfg], [env_pf, code_pf])
        templates = {
            "apps/worker": {
                "apps/worker/.dev.vars.example": [
                    "AUTH_SECRET",
                    "TEMPLATE_ONLY_SECRET",
                    "APP_ENV",
                ]
            }
        }
        rec_secrets = reconcile_worker_secrets(reconciled_bindings, templates)[0]
        assert rec_secrets.dev_vars_template_files == ["apps/worker/.dev.vars.example"]

        by_name = {s.name: s for s in rec_secrets.secrets}
        assert set(by_name) == {
            "AUTH_SECRET",
            "LEAKED_WEBHOOK_SECRET",
            "OPTIONAL_JWT_SECRET",
            "STORE_TOKEN",
            "TEMPLATE_ONLY_SECRET",
            "UNDECLARED_API_KEY",
        }
        # Non-secrets must NEVER appear as WorkerSecret nodes.
        for non_secret in ("DB", "ARCHIVE_BUCKET", "APP_ENV", "PUBLIC_SITE_URL", "MISSING_KV"):
            assert non_secret not in by_name

        assert by_name["AUTH_SECRET"].in_env_interface is True
        assert by_name["AUTH_SECRET"].in_dev_vars_template is True
        assert by_name["AUTH_SECRET"].referenced_by_count == 1

        assert by_name["OPTIONAL_JWT_SECRET"].in_env_interface is True
        assert by_name["OPTIONAL_JWT_SECRET"].in_dev_vars_template is False
        assert by_name["OPTIONAL_JWT_SECRET"].referenced_by_count == 0

        assert by_name["TEMPLATE_ONLY_SECRET"].in_env_interface is False
        assert by_name["TEMPLATE_ONLY_SECRET"].in_dev_vars_template is True
        assert by_name["TEMPLATE_ONLY_SECRET"].referenced_by_count == 0

        assert by_name["STORE_TOKEN"].in_secrets_store is True
        assert by_name["STORE_TOKEN"].in_env_interface is True
        assert by_name["STORE_TOKEN"].referenced_by_count == 1

        assert by_name["LEAKED_WEBHOOK_SECRET"].in_wrangler_vars is True
        assert by_name["LEAKED_WEBHOOK_SECRET"].referenced_by_count == 0

        assert by_name["UNDECLARED_API_KEY"].in_env_interface is False
        assert by_name["UNDECLARED_API_KEY"].in_dev_vars_template is False
        assert by_name["UNDECLARED_API_KEY"].in_wrangler_vars is False
        assert by_name["UNDECLARED_API_KEY"].referenced_by_count == 1

    def test_extractor_writes_worker_secret_nodes_and_edges_without_values(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            'name = "sec-worker"\nmain = "src/index.ts"\n[vars]\nWEBHOOK_SECRET = "whsec_never_store_abc123456789"\n',
            encoding="utf-8",
        )
        (tmp_path / ".dev.vars.example").write_text(
            "AUTH_SECRET=never_store_template_secret_val\n",
            encoding="utf-8",
        )
        (tmp_path / ".dev.vars").write_text(
            "REAL_COMMITTED_SECRET=never_open_dev_vars_val\n",
            encoding="utf-8",
        )
        parser = TypeScriptParser()
        pf = parser.parse_file(
            "src/index.ts",
            """
export interface Env { AUTH_SECRET: string; }
export async function run(env: Env) { return env.AUTH_SECRET; }
""",
        )
        graph = MagicMock()
        graph.repo_id = "sec_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf])

        assert res.secrets_found == 2
        assert res.secret_uses_created == 1

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        serialized = json.dumps(node_calls)
        assert "whsec_never_store_abc123456789" not in serialized
        assert "never_store_template_secret_val" not in serialized
        assert "never_open_dev_vars_val" not in serialized
        assert "REAL_COMMITTED_SECRET" not in serialized

        wc = node_calls["WorkerConfig"][0]
        assert wc["has_committed_dev_vars"] is True
        assert wc["dev_vars_template_files"] == [".dev.vars.example"]

        sec_nodes = node_calls["WorkerSecret"]
        assert len({frozenset(n.keys()) for n in sec_nodes}) == 1
        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert len(rel_calls["HAS_SECRET"]) == 2
        assert rel_calls["USES_SECRET"] == [
            {"from_id": "func::src/index.ts::run", "to_id": "worker_secret::wrangler.toml::AUTH_SECRET"}
        ]
        assert _label_for_id("worker_secret::wrangler.toml::AUTH_SECRET") == "WorkerSecret"

    def test_query_engine_get_worker_secrets_audit_categories(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "id": "worker_secret::apps/worker/wrangler.toml::AUTH_SECRET",
                        "name": "AUTH_SECRET",
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "api",
                        "in_env_interface": True,
                        "env_file_path": "apps/worker/src/env.ts",
                        "in_dev_vars_template": True,
                        "dev_vars_template_path": "apps/worker/.dev.vars.example",
                        "in_secrets_store": False,
                        "in_wrangler_vars": False,
                        "referenced_by_count": 1,
                        "worker_has_env_interface": True,
                        "worker_dev_vars_templates": ["apps/worker/.dev.vars.example"],
                    },
                    {
                        "id": "worker_secret::apps/worker/wrangler.toml::STALE_KEY",
                        "name": "STALE_KEY",
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "api",
                        "in_env_interface": True,
                        "env_file_path": "apps/worker/src/env.ts",
                        "in_dev_vars_template": False,
                        "dev_vars_template_path": "",
                        "in_secrets_store": False,
                        "in_wrangler_vars": False,
                        "referenced_by_count": 0,
                        "worker_has_env_interface": True,
                        "worker_dev_vars_templates": ["apps/worker/.dev.vars.example"],
                    },
                    {
                        "id": "worker_secret::apps/worker/wrangler.toml::UNDECLARED_SECRET",
                        "name": "UNDECLARED_SECRET",
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "api",
                        "in_env_interface": False,
                        "env_file_path": "",
                        "in_dev_vars_template": False,
                        "dev_vars_template_path": "",
                        "in_secrets_store": False,
                        "in_wrangler_vars": False,
                        "referenced_by_count": 1,
                        "worker_has_env_interface": True,
                        "worker_dev_vars_templates": ["apps/worker/.dev.vars.example"],
                    },
                    {
                        "id": "worker_secret::apps/worker/wrangler.toml::WEBHOOK_SECRET",
                        "name": "WEBHOOK_SECRET",
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "api",
                        "in_env_interface": False,
                        "env_file_path": "",
                        "in_dev_vars_template": False,
                        "dev_vars_template_path": "",
                        "in_secrets_store": False,
                        "in_wrangler_vars": True,
                        "referenced_by_count": 0,
                        "worker_has_env_interface": True,
                        "worker_dev_vars_templates": ["apps/worker/.dev.vars.example"],
                    },
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "secret_id": "worker_secret::apps/worker/wrangler.toml::AUTH_SECRET",
                        "caller_labels": ["Function"],
                        "caller_name": "requireAuth",
                        "caller_qualified_name": "apps/worker/src/middleware/auth.ts::requireAuth",
                        "caller_file_path": "apps/worker/src/middleware/auth.ts",
                    },
                    {
                        "secret_id": "worker_secret::apps/worker/wrangler.toml::UNDECLARED_SECRET",
                        "caller_labels": ["Function"],
                        "caller_name": "PATCH /:id",
                        "caller_qualified_name": "apps/worker/src/routes/tasks.ts::PATCH /:id",
                        "caller_file_path": "apps/worker/src/routes/tasks.ts",
                    },
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "api",
                        "has_committed_dev_vars": True,
                    }
                ],
                summary={},
            ),
        ]

        engine = QueryEngine(graph)
        rep = engine.get_worker_secrets(scope="apps/worker")
        assert rep["total"] == 4
        assert rep["total_references"] == 2
        assert [s["name"] for s in rep["declared_unreferenced"]] == ["STALE_KEY", "WEBHOOK_SECRET"]
        assert [s["name"] for s in rep["referenced_undeclared"]] == ["UNDECLARED_SECRET"]
        assert [s["name"] for s in rep["plaintext_in_wrangler_vars"]] == ["WEBHOOK_SECRET"]
        assert [(d["name"], d["drift"]) for d in rep["declaration_drift"]] == [
            ("STALE_KEY", "missing_from_dev_vars_template")
        ]
        assert rep["committed_dev_vars_scopes"] == [
            {"scope": "apps/worker", "config_file_path": "apps/worker/wrangler.toml", "worker_name": "api"}
        ]

    @pytest.mark.asyncio
    async def test_mcp_gristle_worker_secrets_delegates(self):
        engine = MagicMock()
        engine.get_worker_secrets.return_value = {"total": 2, "total_references": 1, "secrets": []}
        orig = mcp_server._engines.copy()
        mcp_server._engines.clear()
        mcp_server._engines["r1"] = engine
        try:
            res = await mcp_server.gristle_worker_secrets(scope="apps/worker", name="AUTH_SECRET")
            assert res["total"] == 2
            engine.get_worker_secrets.assert_called_once_with(scope="apps/worker", name="AUTH_SECRET")
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(orig)

    def test_precision_harness_check_worker_secrets(self):
        graph = MagicMock()
        graph.execute.return_value = QueryResult(
            records=[
                {
                    "scope": "apps/worker",
                    "name": "AUTH_SIGNING_SECRET",
                    "in_env_interface": True,
                    "in_dev_vars_template": True,
                    "in_secrets_store": False,
                    "in_wrangler_vars": False,
                    "referenced_by_count": 1,
                }
            ],
            summary={},
        )
        res = check_worker_secrets(
            graph,
            {
                "expected": [
                    {
                        "scope": "apps/worker",
                        "name": "AUTH_SIGNING_SECRET",
                        "in_env_interface": True,
                        "in_dev_vars_template": True,
                        "in_secrets_store": False,
                        "in_wrangler_vars": False,
                        "referenced_by_count": 1,
                    }
                ]
            },
        )
        assert res[0].passed is True
