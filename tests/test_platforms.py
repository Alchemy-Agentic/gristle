"""Tests for platform facts: detector, extractor, query engine, MCP tool, and harness."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from evals.precision import check_platforms
from gristle.graph.client import QueryResult
from gristle.ingestion.platform_extractor import PlatformExtractor, collect_platform_files
from gristle.mcp import server as mcp_server
from gristle.models import ParsedFile, ParsedImport
from gristle.parsers.platforms import (
    detect_platforms_from_files,
    is_platform_signal_path,
    strip_jsonc_comments,
)
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


def _by_key(platforms: list[Any]) -> dict[tuple[str, str], Any]:
    return {(p.kind, p.scope): p for p in platforms}


class TestStripJsoncComments:
    def test_strips_line_block_comments_and_trailing_commas_while_keeping_urls(self):
        raw = """
        {
          // Leading comment
          "name": "demo-worker",
          "url": "https://example.test/a//b/*not-a-comment*/",
          /* Block comment */
          "pages_build_output_dir": "dist",
        }
        """
        parsed = json.loads(strip_jsonc_comments(raw))
        assert parsed == {
            "name": "demo-worker",
            "url": "https://example.test/a//b/*not-a-comment*/",
            "pages_build_output_dir": "dist",
        }


class TestWranglerPlatformDetection:
    def test_wrangler_toml_bindings_and_env_overrides_never_store_vars_values(self):
        sentinel_secret = "SUPER_SECRET_VALUE_MUST_NEVER_APPEAR_98765"
        wrangler = f"""
name = "api-worker"
main = "src/index.ts"
compatibility_date = "2026-01-15"

[[d1_databases]]
binding = "DB"
database_name = "main-db"

[[kv_namespaces]]
binding = "CACHE"
id = "kv-1"

[[r2_buckets]]
binding = "UPLOADS"
bucket_name = "uploads"

[durable_objects]
bindings = [{{ name = "ROOMS", class_name = "RoomDO" }}]

[ai]
binding = "AI"

[vars]
API_TOKEN = "{sentinel_secret}"

[env.production.queues]
producers = [{{ binding = "JOBS", queue = "jobs-prod" }}]
"""
        platforms = detect_platforms_from_files({"apps/worker/wrangler.toml": wrangler})
        got = _by_key(platforms)
        expected_kinds = {"cloudflare_workers", "d1", "kv", "r2", "durable_objects", "queues", "workers_ai"}
        assert {k for k, _ in got} == expected_kinds
        for kind in expected_kinds:
            entry = got[(kind, "apps/worker")]
            assert entry.config == "apps/worker/wrangler.toml"
            assert entry.source == "config"
            assert entry.confidence == 0.95
            assert sentinel_secret not in entry.evidence
            assert "API_TOKEN" not in entry.evidence
        assert "d1_databases: DB" in got[("d1", "apps/worker")].evidence
        assert "queues.producers: JOBS" in got[("queues", "apps/worker")].evidence

    def test_wrangler_jsonc_pages_only_does_not_emit_workers(self):
        jsonc = """
        {
          // Pages-only static frontend
          "name": "web-app",
          "pages_build_output_dir": "dist",
        }
        """
        platforms = detect_platforms_from_files({"apps/web/wrangler.jsonc": jsonc})
        got = _by_key(platforms)
        assert set(got) == {("cloudflare_pages", "apps/web")}
        assert got[("cloudflare_pages", "apps/web")].config == "apps/web/wrangler.jsonc"

    def test_wrangler_json_pages_with_d1_emits_both_pages_and_workers(self):
        cfg = json.dumps(
            {
                "name": "full-pages",
                "pages_build_output_dir": "dist",
                "d1_databases": [{"binding": "DB", "database_name": "app-db"}],
            }
        )
        platforms = detect_platforms_from_files({"wrangler.json": cfg})
        assert {(p.kind, p.scope) for p in platforms} == {
            ("cloudflare_workers", "."),
            ("cloudflare_pages", "."),
            ("d1", "."),
        }

    def test_malformed_wrangler_still_emits_cloudflare_workers(self):
        platforms = detect_platforms_from_files({"apps/broken/wrangler.toml": "not valid toml = = ["})
        got = _by_key(platforms)
        assert set(got) == {("cloudflare_workers", "apps/broken")}
        assert got[("cloudflare_workers", "apps/broken")].config == "apps/broken/wrangler.toml"
        assert "(unparsed)" in got[("cloudflare_workers", "apps/broken")].evidence


class TestTrustOrderAndMonorepoScoping:
    def test_config_takes_precedence_over_package_in_same_scope(self):
        files = {
            "apps/worker/wrangler.toml": 'name = "w"\nmain = "src/index.ts"\n',
            "apps/worker/package.json": json.dumps(
                {
                    "dependencies": {"hono": "^4.12.0"},
                    "devDependencies": {"wrangler": "^4.0.0", "@cloudflare/workers-types": "^4.0.0"},
                }
            ),
        }
        got = _by_key(detect_platforms_from_files(files))
        cf = got[("cloudflare_workers", "apps/worker")]
        assert cf.config == "apps/worker/wrangler.toml"
        assert cf.source == "config"
        assert cf.confidence == 0.95
        assert cf.evidence.startswith("apps/worker/wrangler.toml")

        hono = got[("hono", "apps/worker")]
        assert hono.config == ""
        assert hono.source == "package"
        assert hono.confidence == 0.85

    def test_prisma_drizzle_supabase_and_other_ecosystems(self):
        files = {
            "package.json": json.dumps({"dependencies": {"express": "^4.18.0"}, "engines": {"node": ">=20"}}),
            "src/prisma/schema.prisma": 'datasource db {\n  provider = "postgresql"\n}\n',
            "apps/edge/drizzle.config.ts": 'export default { dialect: "sqlite", driver: "d1-http" };\n',
            "apps/supa/supabase/config.toml": 'project_id = "demo"\n',
            "services/py/pyproject.toml": (
                '[project]\nname = "svc"\ndependencies = ["fastapi>=0.115", "psycopg[binary]>=3.2"]\n'
            ),
            "services/go/go.mod": "module example.com/svc\n",
            "services/rs/Cargo.toml": '[package]\nname = "svc"\n',
            "railway.toml": '[build]\nbuilder = "dockerfile"\n',
        }
        got = _by_key(detect_platforms_from_files(files))
        assert got[("prisma", ".")].config == "src/prisma/schema.prisma"
        assert got[("postgres", ".")].config == "src/prisma/schema.prisma"
        assert got[("express", ".")].source == "package"
        assert got[("node", ".")].source == "package"
        assert got[("railway", ".")].config == "railway.toml"
        assert got[("drizzle", "apps/edge")].config == "apps/edge/drizzle.config.ts"
        assert got[("d1", "apps/edge")].config == "apps/edge/drizzle.config.ts"
        assert got[("sqlite", "apps/edge")].config == "apps/edge/drizzle.config.ts"
        assert got[("supabase", "apps/supa")].config == "apps/supa/supabase/config.toml"
        assert got[("python", "services/py")].source == "package"
        assert got[("fastapi", "services/py")].source == "package"
        assert got[("postgres", "services/py")].source == "package"
        assert got[("go", "services/go")].source == "package"
        assert got[("rust", "services/rs")].source == "package"

    def test_supabase_import_in_non_test_file_attaches_to_nearest_scope_and_skips_tests(self):
        files = {"apps/web/package.json": json.dumps({"dependencies": {"react": "^19.0.0"}})}
        prod_pf = ParsedFile(
            path="apps/web/src/db.ts",
            language="typescript",
            imports=[ParsedImport(module_path="@supabase/supabase-js", imported_names=["createClient"], line=1)],
            is_test_file=False,
        )
        test_pf = ParsedFile(
            path="apps/other/src/db.test.ts",
            language="typescript",
            imports=[ParsedImport(module_path="@supabase/supabase-js", imported_names=["createClient"], line=1)],
            is_test_file=True,
        )
        got = _by_key(detect_platforms_from_files(files, parsed_files=[prod_pf, test_pf]))
        assert ("supabase", "apps/web") in got
        assert got[("supabase", "apps/web")].source == "import"
        assert ("supabase", ".") not in got

    def test_secret_files_are_never_signal_paths_or_collected(self, tmp_path: Path):
        (tmp_path / ".dev.vars").write_text("SECRET_KEY=do_not_read\n", encoding="utf-8")
        (tmp_path / ".env").write_text("DATABASE_URL=postgres://secret\n", encoding="utf-8")
        (tmp_path / ".env.local").write_text("TOKEN=abc\n", encoding="utf-8")
        (tmp_path / "wrangler.toml").write_text('name = "w"\nmain = "src/index.ts"\n', encoding="utf-8")

        assert is_platform_signal_path(".dev.vars") is False
        assert is_platform_signal_path(".env") is False
        assert is_platform_signal_path("apps/worker/.dev.vars.local") is False
        assert is_platform_signal_path("wrangler.toml") is True

        collected = collect_platform_files(tmp_path)
        assert set(collected) == {"wrangler.toml"}


class TestPlatformExtractorAndQueries:
    def test_extractor_writes_repository_platform_nodes_and_runs_on_edges(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            'name = "demo"\nmain = "src/index.ts"\n[[d1_databases]]\nbinding = "DB"\n',
            encoding="utf-8",
        )
        (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"hono": "^4.12.0"}}), encoding="utf-8")

        graph = MagicMock()
        graph.repo_id = "demo_repo"
        res = PlatformExtractor(graph, tmp_path).extract()

        assert res.platforms_found == 3
        assert res.nodes_created == 4  # 1 Repository + 3 Platform
        assert res.relationships_created == 3

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert set(node_calls) == {"Repository", "Platform"}
        assert node_calls["Repository"] == [{"id": "repo::demo_repo", "repo_id": "demo_repo", "name": tmp_path.name}]
        assert {(p["kind"], p["scope"], p["config"]) for p in node_calls["Platform"]} == {
            ("cloudflare_workers", ".", "wrangler.toml"),
            ("d1", ".", "wrangler.toml"),
            ("hono", ".", ""),
        }

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert set(rel_calls) == {"RUNS_ON"}
        assert {(r["from_id"], r["to_id"]) for r in rel_calls["RUNS_ON"]} == {
            ("repo::demo_repo", "platform::cloudflare_workers::."),
            ("repo::demo_repo", "platform::d1::."),
            ("repo::demo_repo", "platform::hono::."),
        }

    def test_query_engine_get_platforms_and_filters(self):
        graph = MagicMock()
        graph.execute.return_value = QueryResult(
            records=[
                {
                    "kind": "cloudflare_workers",
                    "scope": "apps/worker",
                    "config": "apps/worker/wrangler.toml",
                    "evidence": "apps/worker/wrangler.toml",
                    "source": "config",
                    "confidence": 0.95,
                },
                {
                    "kind": "d1",
                    "scope": "apps/worker",
                    "config": "apps/worker/wrangler.toml",
                    "evidence": "apps/worker/wrangler.toml (d1_databases: DB)",
                    "source": "config",
                    "confidence": 0.95,
                },
            ],
            summary={},
        )
        engine = QueryEngine(graph)
        out = engine.get_platforms(scope="apps/worker")
        assert out["total"] == 2
        assert out["kinds"] == ["cloudflare_workers", "d1"]
        assert out["by_scope"] == {"apps/worker": ["cloudflare_workers", "d1"]}
        cypher, params = graph.execute.call_args.args
        assert "MATCH (:Repository)-[:RUNS_ON]->(p:Platform)" in cypher
        assert "p.scope = $scope" in cypher
        assert params == {"scope": "apps/worker"}

    @pytest.mark.asyncio
    async def test_mcp_gristle_platforms_delegates_to_engine(self):
        engine = MagicMock()
        engine.get_platforms.return_value = {
            "total": 1,
            "kinds": ["hono"],
            "by_scope": {".": ["hono"]},
            "platforms": [],
        }
        orig = mcp_server._engines.copy()
        mcp_server._engines.clear()
        mcp_server._engines["r1"] = engine
        try:
            result = await mcp_server.gristle_platforms(kind="hono", scope=".")
            assert result["total"] == 1
            engine.get_platforms.assert_called_once_with(kind="hono", scope=".")
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(orig)

    def test_precision_harness_check_platforms(self):
        graph = MagicMock()
        graph.execute.return_value = QueryResult(
            records=[
                {"kind": "cloudflare_workers", "scope": "apps/worker", "config": "apps/worker/wrangler.toml"},
                {"kind": "hono", "scope": "apps/worker", "config": ""},
            ],
            summary={},
        )
        results = check_platforms(
            graph,
            {
                "expected": [
                    {"kind": "cloudflare_workers", "scope": "apps/worker", "config": "apps/worker/wrangler.toml"},
                    {"kind": "hono", "scope": "apps/worker", "config": ""},
                ]
            },
        )
        assert len(results) == 1
        assert results[0].passed is True
        assert results[0].correct == 2
