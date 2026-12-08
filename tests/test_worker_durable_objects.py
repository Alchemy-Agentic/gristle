"""Tests for Cloudflare Durable Object class and ``[[migrations]]`` reconciliation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from gristle.graph.client import QueryResult
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.models import ParsedDOMigration
from gristle.parsers.binding_uses import reconcile_worker_bindings
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser
from gristle.parsers.worker_durable_objects import (
    reconcile_worker_durable_objects,
    replay_do_migrations,
    validate_do_migration_rows,
)
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestWranglerMigrationsParsing:
    def test_parses_toml_migrations_all_operations(self):
        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "my-worker"
main = "src/index.ts"

[durable_objects]
bindings = [
  { name = "ROOMS", class_name = "TaskRoom" },
  { name = "SHARED", class_name = "SharedHub", script_name = "hub-worker" },
]

[[migrations]]
tag = "v1"
new_classes = ["LegacyCounter"]
new_sqlite_classes = ["OldRoom", "TempRoom"]

[[migrations]]
tag = "v2"
renamed_classes = [{ from = "OldRoom", to = "TaskRoom" }]
deleted_classes = ["TempRoom"]
transferred_classes = [{ from = "Imported", from_script = "legacy-worker", to = "LocalImported" }]
""",
        )

        assert cfg.parse_error is False
        assert len(cfg.migrations) == 2
        m1, m2 = cfg.migrations
        assert m1.order == 1
        assert m1.tag == "v1"
        assert m1.env == ""
        assert m1.new_classes == ["LegacyCounter"]
        assert m1.new_sqlite_classes == ["OldRoom", "TempRoom"]
        assert m2.order == 2
        assert m2.tag == "v2"
        assert m2.renamed_classes == [("OldRoom", "TaskRoom")]
        assert m2.deleted_classes == ["TempRoom"]
        assert m2.transferred_classes == [("legacy-worker", "Imported", "LocalImported")]

    def test_parses_jsonc_migrations(self):
        cfg = parse_wrangler_config(
            "wrangler.jsonc",
            """
            {
              // Durable Objects with JSONC comments and trailing commas
              "name": "jsonc-worker",
              "main": "src/index.ts",
              "durable_objects": {
                "bindings": [
                  { "name": "CHAT", "class_name": "ChatRoom", },
                ],
              },
              "migrations": [
                {
                  "tag": "v1",
                  "new_sqlite_classes": ["ChatRoom"],
                },
              ],
            }
            """,
        )

        assert cfg.parse_error is False
        assert len(cfg.migrations) == 1
        assert cfg.migrations[0].tag == "v1"
        assert cfg.migrations[0].new_sqlite_classes == ["ChatRoom"]


class TestMigrationReplayAndValidation:
    def test_chained_rename_and_delete_recreate(self):
        migs = [
            ParsedDOMigration(tag="v1", order=1, new_sqlite_classes=["RoomV1", "Ephemeral"]),
            ParsedDOMigration(tag="v2", order=2, renamed_classes=[("RoomV1", "RoomV2")], deleted_classes=["Ephemeral"]),
            ParsedDOMigration(
                tag="v3",
                order=3,
                renamed_classes=[("RoomV2", "RoomV3")],
                new_classes=["Ephemeral"],
            ),
        ]

        states, issues = replay_do_migrations(migs)
        assert issues == []

        assert states["RoomV1"].status == "renamed"
        assert states["RoomV1"].renamed_to == "RoomV2"
        assert states["RoomV1"].storage_backend == "sqlite"

        assert states["RoomV2"].status == "renamed"
        assert states["RoomV2"].renamed_from == "RoomV1"
        assert states["RoomV2"].renamed_to == "RoomV3"
        assert states["RoomV2"].storage_backend == "sqlite"

        assert states["RoomV3"].status == "migrated"
        assert states["RoomV3"].renamed_from == "RoomV2"
        assert states["RoomV3"].storage_backend == "sqlite"
        assert states["RoomV3"].introduced_tag == "v3"

        # Deleted in v2 and re-created as KV-backed in v3.
        assert states["Ephemeral"].status == "migrated"
        assert states["Ephemeral"].storage_backend == "kv"
        assert states["Ephemeral"].introduced_tag == "v3"

    def test_detects_migration_sequence_issues(self):
        rows = [
            {
                "scope": "apps/worker",
                "config_file_path": "apps/worker/wrangler.toml",
                "env": "",
                "order": 1,
                "tag": "",
                "new_classes": ["Alpha"],
                "new_sqlite_classes": [],
                "renamed_classes": [],
                "deleted_classes": [],
                "transferred_classes": [],
            },
            {
                "scope": "apps/worker",
                "config_file_path": "apps/worker/wrangler.toml",
                "env": "",
                "order": 2,
                "tag": "v2",
                "new_classes": ["Alpha"],
                "new_sqlite_classes": [],
                "renamed_classes": ["NeverExisted->Beta"],
                "deleted_classes": ["Ghost"],
                "transferred_classes": [],
            },
            {
                "scope": "apps/worker",
                "config_file_path": "apps/worker/wrangler.toml",
                "env": "",
                "order": 3,
                "tag": "v2",
                "new_classes": [],
                "new_sqlite_classes": [],
                "renamed_classes": ["Beta->Alpha"],
                "deleted_classes": [],
                "transferred_classes": [],
            },
        ]

        issues = validate_do_migration_rows(rows)
        issue_kinds = {i["issue"] for i in issues}
        assert issue_kinds == {
            "missing_tag",
            "duplicate_tag",
            "duplicate_new_class",
            "rename_unknown_source",
            "delete_unknown_class",
            "rename_target_exists",
        }


class TestDurableObjectReconciliation:
    def test_reconciles_code_exports_aliases_abstract_classic_external_and_tests(self):
        ts = TypeScriptParser()
        js = JavaScriptParser()

        base_do = ts.parse_file(
            "apps/worker/src/do/base.ts",
            """
import { DurableObject as CFDO } from 'cloudflare:workers';

export abstract class BaseRoom extends CFDO {
  protected ping() { return 'pong'; }
}
""",
        )
        rooms_do = ts.parse_file(
            "apps/worker/src/do/rooms.ts",
            """
import { BaseRoom } from './base.js';

export class SubRoom extends BaseRoom {
  async fetch() { return new Response('sub'); }
}

export class AliasedImpl extends BaseRoom {
  async fetch() { return new Response('aliased'); }
}

export class ClassicCounter {
  constructor(private state: DurableObjectState, private env: Env) {}
  async fetch() { return new Response('0'); }
}

export class UnexportedRoom extends BaseRoom {
  async fetch() { return new Response('unexported'); }
}
""",
        )
        barrel = ts.parse_file(
            "apps/worker/src/do/index.ts",
            """
export { SubRoom } from './rooms.js';
export { AliasedImpl as RenamedExportRoom } from './rooms.js';
export type { UnexportedRoom } from './rooms.js';
""",
        )
        default_do = js.parse_file(
            "apps/worker/src/do/default-room.js",
            """
import { DurableObject } from 'cloudflare:workers';
export default class DefaultRoom extends DurableObject {}
""",
        )
        main_file = ts.parse_file(
            "apps/worker/src/index.ts",
            """
import { ClassicCounter } from './do/rooms.js';
export * from './do/index.js';
export { default as DefaultExportedRoom } from './do/default-room.js';
export { ClassicCounter };

export default {
  async fetch() { return new Response('ok'); }
};
""",
        )
        test_file = ts.parse_file(
            "apps/worker/src/__tests__/do.test.ts",
            """
import { DurableObject } from 'cloudflare:workers';
export class MockTestRoom extends DurableObject {}
""",
        )

        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "demo-worker"
main = "src/index.ts"

[durable_objects]
bindings = [
  { name = "SUB", class_name = "SubRoom" },
  { name = "ALIASED", class_name = "RenamedExportRoom", script_name = "demo-worker" },
  { name = "EXT_HUB", class_name = "SharedHub", script_name = "other-worker" },
  { name = "STALE_DEL", class_name = "DeletedRoom" },
]

[[migrations]]
tag = "v1"
new_sqlite_classes = ["SubRoom", "RenamedExportRoom", "DeletedRoom", "MissingCodeRoom"]

[[migrations]]
tag = "v2"
deleted_classes = ["DeletedRoom"]
""",
        )

        files = [base_do, rooms_do, barrel, default_do, main_file, test_file]
        reconciled_cfgs = reconcile_worker_bindings([cfg], files)
        bundles = reconcile_worker_durable_objects(reconciled_cfgs, files)
        assert len(bundles) == 1
        bundle = bundles[0]
        assert bundle.migration_tags == ["v1", "v2"]

        by_key = {(d.is_external, d.class_name): d for d in bundle.durable_objects}

        # Abstract base class and test-file mock DO must NOT be emitted as deployable DO classes.
        assert (False, "BaseRoom") not in by_key
        assert (False, "MockTestRoom") not in by_key
        # AliasedImpl was re-exported from main as RenamedExportRoom -> must not duplicate as AliasedImpl.
        assert (False, "AliasedImpl") not in by_key

        # Transitive subclass through barrel `export *`
        sub = by_key[(False, "SubRoom")]
        assert sub.in_code is True
        assert sub.exported_from_main is True
        assert sub.extends_durable_object is True
        assert sub.binding_names == ["SUB"]
        assert sub.migration_status == "migrated"
        assert sub.storage_backend == "sqlite"

        # Same-worker `script_name == cfg.name` is treated as LOCAL, and aliased re-export resolves cleanly.
        aliased = by_key[(False, "RenamedExportRoom")]
        assert aliased.is_external is False
        assert aliased.in_code is True
        assert aliased.exported_from_main is True
        assert aliased.class_qualified_name == "apps/worker/src/do/rooms.ts::AliasedImpl"
        assert aliased.binding_names == ["ALIASED"]
        assert aliased.migration_status == "migrated"

        # Classic DurableObjectState constructor exported via local `export { ClassicCounter }`
        classic = by_key[(False, "ClassicCounter")]
        assert classic.in_code is True
        assert classic.exported_from_main is True
        assert classic.extends_durable_object is True
        assert classic.migration_status == "unmigrated"

        # JS default class re-exported via `export { default as DefaultExportedRoom }`
        default_exported = by_key[(False, "DefaultExportedRoom")]
        assert default_exported.in_code is True
        assert default_exported.exported_from_main is True
        assert default_exported.extends_durable_object is True
        assert default_exported.migration_status == "unmigrated"

        # Type-only re-export (`export type { UnexportedRoom }`) must NOT count as exported from main!
        unexp = by_key[(False, "UnexportedRoom")]
        assert unexp.in_code is True
        assert unexp.exported_from_main is False
        assert unexp.extends_durable_object is True
        assert unexp.migration_status == "unmigrated"

        # Active migrated class missing from code
        missing = by_key[(False, "MissingCodeRoom")]
        assert missing.in_code is False
        assert missing.exported_from_main is False
        assert missing.migration_status == "migrated"

        # Deleted class still bound in `[durable_objects]`
        deleted = by_key[(False, "DeletedRoom")]
        assert deleted.in_code is False
        assert deleted.binding_names == ["STALE_DEL"]
        assert deleted.migration_status == "deleted"

        # External DO binding (`script_name = "other-worker"`)
        ext = by_key[(True, "SharedHub")]
        assert ext.is_external is True
        assert ext.script_name == "other-worker"
        assert ext.binding_names == ["EXT_HUB"]
        assert ext.migration_status == "external"


class TestExtractorQueryAndMCP:
    def test_wrangler_extractor_emits_durable_object_nodes_and_edges(self, tmp_path: Path):
        (tmp_path / "wrangler.toml").write_text(
            """
name = "do-worker"
main = "src/index.ts"

[durable_objects]
bindings = [{ name = "ROOMS", class_name = "TaskRoom" }]

[[migrations]]
tag = "v1"
new_sqlite_classes = ["TaskRoom"]
""",
            encoding="utf-8",
        )
        ts = TypeScriptParser()
        pf = ts.parse_file(
            "src/index.ts",
            """
import { DurableObject } from 'cloudflare:workers';
export class TaskRoom extends DurableObject {}
export default { async fetch() { return new Response('ok'); } };
""",
        )

        graph = MagicMock()
        graph.repo_id = "do_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf])

        assert res.durable_objects_found == 1
        assert res.do_migrations_found == 1

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert node_calls["WorkerConfig"][0]["migration_tags"] == ["v1"]
        assert len(node_calls["DurableObject"]) == 1
        assert node_calls["DurableObject"][0]["class_name"] == "TaskRoom"
        assert len(node_calls["DurableObjectMigration"]) == 1
        assert node_calls["DurableObjectMigration"][0]["tag"] == "v1"

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert {"HAS_DURABLE_OBJECT", "HAS_DO_MIGRATION", "IMPLEMENTED_BY", "BINDS_DURABLE_OBJECT"} <= set(rel_calls)
        assert rel_calls["IMPLEMENTED_BY"] == [
            {
                "from_id": "durable_object::wrangler.toml::TaskRoom",
                "to_id": "class::src/index.ts::TaskRoom",
            }
        ]
        assert rel_calls["BINDS_DURABLE_OBJECT"] == [
            {
                "from_id": "binding::wrangler.toml::durable_objects::ROOMS",
                "to_id": "durable_object::wrangler.toml::TaskRoom",
            }
        ]

    def test_query_engine_get_durable_objects_and_mcp_tool(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "HealthyRoom",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": ["ROOMS"],
                        "in_code": True,
                        "class_file_path": "apps/worker/src/index.ts",
                        "class_qualified_name": "apps/worker/src/index.ts::HealthyRoom",
                        "exported_from_main": True,
                        "extends_durable_object": True,
                        "migration_status": "migrated",
                        "storage_backend": "sqlite",
                        "introduced_tag": "v1",
                        "latest_migration_tag": "v1",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "UnmigratedRoom",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": [],
                        "in_code": True,
                        "class_file_path": "apps/worker/src/do/u.ts",
                        "class_qualified_name": "apps/worker/src/do/u.ts::UnmigratedRoom",
                        "exported_from_main": False,
                        "extends_durable_object": True,
                        "migration_status": "unmigrated",
                        "storage_backend": "",
                        "introduced_tag": "",
                        "latest_migration_tag": "",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "MissingRoom",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": [],
                        "in_code": False,
                        "class_file_path": "",
                        "class_qualified_name": "",
                        "exported_from_main": False,
                        "extends_durable_object": False,
                        "migration_status": "migrated",
                        "storage_backend": "kv",
                        "introduced_tag": "v1",
                        "latest_migration_tag": "v1",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "DeletedBound",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": ["OLD"],
                        "in_code": False,
                        "class_file_path": "",
                        "class_qualified_name": "",
                        "exported_from_main": False,
                        "extends_durable_object": False,
                        "migration_status": "deleted",
                        "storage_backend": "sqlite",
                        "introduced_tag": "v1",
                        "latest_migration_tag": "v2",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "RenamedStillInCode",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": [],
                        "in_code": True,
                        "class_file_path": "apps/worker/src/old.ts",
                        "class_qualified_name": "apps/worker/src/old.ts::RenamedStillInCode",
                        "exported_from_main": True,
                        "extends_durable_object": True,
                        "migration_status": "renamed",
                        "storage_backend": "sqlite",
                        "introduced_tag": "v1",
                        "latest_migration_tag": "v2",
                        "renamed_from": "",
                        "renamed_to": "HealthyRoom",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "UnboundRoom",
                        "is_external": False,
                        "script_name": "",
                        "binding_names": [],
                        "in_code": True,
                        "class_file_path": "apps/worker/src/index.ts",
                        "class_qualified_name": "apps/worker/src/index.ts::UnboundRoom",
                        "exported_from_main": True,
                        "extends_durable_object": True,
                        "migration_status": "migrated",
                        "storage_backend": "sqlite",
                        "introduced_tag": "v1",
                        "latest_migration_tag": "v1",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "class_name": "ExternalHub",
                        "is_external": True,
                        "script_name": "hub-worker",
                        "binding_names": ["HUB"],
                        "in_code": False,
                        "class_file_path": "",
                        "class_qualified_name": "",
                        "exported_from_main": False,
                        "extends_durable_object": False,
                        "migration_status": "external",
                        "storage_backend": "",
                        "introduced_tag": "",
                        "latest_migration_tag": "",
                        "renamed_from": "",
                        "renamed_to": "",
                    },
                ],
                summary={},
            ),
            QueryResult(
                records=[
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "env": "",
                        "order": 1,
                        "tag": "v1",
                        "new_classes": ["MissingRoom"],
                        "new_sqlite_classes": ["RenamedStillInCode", "DeletedBound", "UnboundRoom"],
                        "renamed_classes": [],
                        "deleted_classes": [],
                        "transferred_classes": [],
                    },
                    {
                        "scope": "apps/worker",
                        "config_file_path": "apps/worker/wrangler.toml",
                        "worker_name": "w",
                        "env": "",
                        "order": 2,
                        "tag": "v2",
                        "new_classes": [],
                        "new_sqlite_classes": [],
                        "renamed_classes": ["RenamedStillInCode->HealthyRoom"],
                        "deleted_classes": ["DeletedBound"],
                        "transferred_classes": [],
                    },
                ],
                summary={},
            ),
        ]

        engine = QueryEngine(graph)
        report = engine.get_durable_objects(scope="apps/worker")

        assert report["total"] == 7
        assert report["total_migrations"] == 2
        assert [r["class_name"] for r in report["unmigrated_classes"]] == ["UnmigratedRoom"]
        assert [r["class_name"] for r in report["missing_classes"]] == ["MissingRoom"]
        assert [r["class_name"] for r in report["not_exported_from_main"]] == ["UnmigratedRoom"]
        assert [r["class_name"] for r in report["deleted_still_referenced"]] == ["DeletedBound"]
        assert [r["class_name"] for r in report["renamed_still_referenced"]] == ["RenamedStillInCode"]
        assert [r["class_name"] for r in report["unbound_classes"]] == ["UnboundRoom"]
        assert report["migration_issues"] == []

        # Verify MCP tool delegates cleanly.
        fake_engine = MagicMock()
        fake_engine.get_durable_objects.return_value = {"total": 1}
        old_engines = dict(mcp_server._engines)
        try:
            mcp_server._engines.clear()
            mcp_server._engines["demo"] = fake_engine
            result = asyncio.run(mcp_server.gristle_durable_objects(scope="apps/worker", class_name="TaskRoom"))
            assert result == {"total": 1}
            fake_engine.get_durable_objects.assert_called_once_with(
                scope="apps/worker", class_name="TaskRoom", env=None
            )
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(old_engines)


class TestReviewEdgeCases:
    def test_cross_worker_script_name_binding_marks_host_bound(self):
        ts = TypeScriptParser()
        host_index = ts.parse_file(
            "apps/do-host/src/index.ts",
            """
import { DurableObject } from 'cloudflare:workers';
export class ChatRoom extends DurableObject {}
export class TrulyUnboundRoom extends DurableObject {}
export default { async fetch() { return new Response('host'); } };
""",
        )
        api_index = ts.parse_file(
            "apps/api/src/index.ts",
            "export default { async fetch() { return new Response('api'); } };\n",
        )

        host_cfg = parse_wrangler_config(
            "apps/do-host/wrangler.toml",
            """
name = "do-host"
main = "src/index.ts"

[[migrations]]
tag = "v1"
new_sqlite_classes = ["ChatRoom", "TrulyUnboundRoom"]
""",
        )
        api_cfg = parse_wrangler_config(
            "apps/api/wrangler.toml",
            """
name = "api-worker"
main = "src/index.ts"

[durable_objects]
bindings = [{ name = "CHAT", class_name = "ChatRoom", script_name = "do-host" }]
""",
        )

        files = [host_index, api_index]
        reconciled_cfgs = reconcile_worker_bindings([host_cfg, api_cfg], files)
        bundles = reconcile_worker_durable_objects(reconciled_cfgs, files)
        by_wc = {b.worker_config_id: b for b in bundles}

        host_dos = {d.class_name: d for d in by_wc["worker_config::apps/do-host/wrangler.toml"].durable_objects}
        assert host_dos["ChatRoom"].binding_names == []
        assert host_dos["ChatRoom"].bound_by_scripts == ["api-worker"]
        assert host_dos["TrulyUnboundRoom"].bound_by_scripts == []

        api_dos = {d.class_name: d for d in by_wc["worker_config::apps/api/wrangler.toml"].durable_objects}
        assert api_dos["ChatRoom"].is_external is True
        assert api_dos["ChatRoom"].script_name == "do-host"

        # QueryEngine.get_durable_objects must NOT flag ChatRoom as unbound, while still flagging TrulyUnboundRoom.
        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "scope": d.scope,
                        "config_file_path": d.config_file_path,
                        "worker_name": "do-host",
                        "env": d.env,
                        "class_name": d.class_name,
                        "is_external": d.is_external,
                        "script_name": d.script_name,
                        "binding_names": d.binding_names,
                        "bound_by_scripts": d.bound_by_scripts,
                        "in_code": d.in_code,
                        "class_file_path": d.class_file_path,
                        "class_qualified_name": d.class_qualified_name,
                        "exported_from_main": d.exported_from_main,
                        "export_unresolved": d.export_unresolved,
                        "extends_durable_object": d.extends_durable_object,
                        "migration_status": d.migration_status,
                        "storage_backend": d.storage_backend,
                        "introduced_tag": d.introduced_tag,
                        "latest_migration_tag": d.latest_migration_tag,
                        "renamed_from": d.renamed_from,
                        "renamed_to": d.renamed_to,
                    }
                    for d in by_wc["worker_config::apps/do-host/wrangler.toml"].durable_objects
                ],
                summary={},
            ),
            QueryResult(records=[], summary={}),
        ]
        report = QueryEngine(graph).get_durable_objects(scope="apps/do-host")
        assert [r["class_name"] for r in report["unbound_classes"]] == ["TrulyUnboundRoom"]

    def test_workspace_package_reexport_resolves_and_external_package_marks_export_unresolved(self, tmp_path: Path):
        # Create a workspace package `@acme/chat` on disk with package.json exports.
        pkg_dir = tmp_path / "packages" / "chat"
        (pkg_dir / "src").mkdir(parents=True)
        (pkg_dir / "package.json").write_text(
            '{"name": "@acme/chat", "exports": {".": {"import": "./dist/index.js"}}}',
            encoding="utf-8",
        )
        (pkg_dir / "src" / "index.ts").write_text(
            "import { DurableObject } from 'cloudflare:workers';\nexport class Chat extends DurableObject {}\n",
            encoding="utf-8",
        )

        ts = TypeScriptParser()
        pkg_chat = ts.parse_file(
            "packages/chat/src/index.ts",
            "import { DurableObject } from 'cloudflare:workers';\nexport class Chat extends DurableObject {}\n",
        )
        alias_do = ts.parse_file(
            "packages/alias-do/src/room.ts",
            "import { DurableObject } from 'cloudflare:workers';\nexport class AliasRoom extends DurableObject {}\n",
        )
        worker_main = ts.parse_file(
            "apps/worker/src/index.ts",
            """
export { Chat } from '@acme/chat';
export { AliasRoom } from '@alias/room';
export { ExternalPkgRoom } from '@vendor/external-do';
export default { async fetch() { return new Response('ok'); } };
""",
        )

        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "ws-worker"
main = "src/index.ts"

[durable_objects]
bindings = [
  { name = "CHAT", class_name = "Chat" },
  { name = "ALIAS", class_name = "AliasRoom" },
  { name = "VENDOR", class_name = "ExternalPkgRoom" },
]

[[migrations]]
tag = "v1"
new_sqlite_classes = ["Chat", "AliasRoom", "ExternalPkgRoom", "TrulyMissing"]
""",
        )

        def custom_resolver(imp, _pf):
            if imp.module_path == "@alias/room":
                return "file::packages/alias-do/src/room.ts"
            return None

        files = [pkg_chat, alias_do, worker_main]
        reconciled_cfgs = reconcile_worker_bindings([cfg], files)
        bundles = reconcile_worker_durable_objects(
            reconciled_cfgs,
            files,
            repo_path=tmp_path,
            import_resolver=custom_resolver,
        )
        dos = {d.class_name: d for d in bundles[0].durable_objects}

        # Workspace package `@acme/chat` resolved via package.json (`dist/index.js` -> `src/index.ts`)
        assert dos["Chat"].in_code is True
        assert dos["Chat"].exported_from_main is True
        assert dos["Chat"].export_unresolved is False
        assert dos["Chat"].class_qualified_name == "packages/chat/src/index.ts::Chat"
        assert dos["Chat"].extends_durable_object is True

        # Pipeline import_resolver callback resolved `@alias/room`
        assert dos["AliasRoom"].in_code is True
        assert dos["AliasRoom"].exported_from_main is True
        assert dos["AliasRoom"].export_unresolved is False
        assert dos["AliasRoom"].class_qualified_name == "packages/alias-do/src/room.ts::AliasRoom"

        # External npm package `@vendor/external-do` cannot be resolved -> marked export_unresolved
        assert dos["ExternalPkgRoom"].in_code is False
        assert dos["ExternalPkgRoom"].exported_from_main is False
        assert dos["ExternalPkgRoom"].export_unresolved is True

        # TrulyMissing is not exported anywhere -> not export_unresolved -> lands in missing_classes
        assert dos["TrulyMissing"].in_code is False
        assert dos["TrulyMissing"].export_unresolved is False

        graph = MagicMock()
        graph.execute.side_effect = [
            QueryResult(
                records=[
                    {
                        "scope": d.scope,
                        "config_file_path": d.config_file_path,
                        "worker_name": "ws-worker",
                        "env": d.env,
                        "class_name": d.class_name,
                        "is_external": d.is_external,
                        "script_name": d.script_name,
                        "binding_names": d.binding_names,
                        "bound_by_scripts": d.bound_by_scripts,
                        "in_code": d.in_code,
                        "class_file_path": d.class_file_path,
                        "class_qualified_name": d.class_qualified_name,
                        "exported_from_main": d.exported_from_main,
                        "export_unresolved": d.export_unresolved,
                        "extends_durable_object": d.extends_durable_object,
                        "migration_status": d.migration_status,
                        "storage_backend": d.storage_backend,
                        "introduced_tag": d.introduced_tag,
                        "latest_migration_tag": d.latest_migration_tag,
                        "renamed_from": d.renamed_from,
                        "renamed_to": d.renamed_to,
                    }
                    for d in bundles[0].durable_objects
                ],
                summary={},
            ),
            QueryResult(records=[], summary={}),
        ]
        report = QueryEngine(graph).get_durable_objects(scope="apps/worker")
        assert [r["class_name"] for r in report["missing_classes"]] == ["TrulyMissing"]
        assert report["not_exported_from_main"] == []

    def test_per_env_migrations_never_leak_across_envs_and_self_env_script_name_is_local(self):
        ts = TypeScriptParser()
        main_file = ts.parse_file(
            "apps/worker/src/index.ts",
            """
import { DurableObject } from 'cloudflare:workers';
export class Foo extends DurableObject {}
export default { async fetch() { return new Response('ok'); } };
""",
        )

        # Case A: No top-level migrations; staging has a rename Foo -> Bar while production still has Foo.
        cfg_split = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "env-worker"
main = "src/index.ts"

[env.production.durable_objects]
bindings = [{ name = "FOO", class_name = "Foo", script_name = "env-worker-production" }]

[[env.production.migrations]]
tag = "v1"
new_sqlite_classes = ["Foo"]

[env.staging.durable_objects]
bindings = [{ name = "FOO", class_name = "Bar", script_name = "env-worker-staging" }]

[[env.staging.migrations]]
tag = "v1"
new_sqlite_classes = ["Foo"]

[[env.staging.migrations]]
tag = "v2"
renamed_classes = [{ from = "Foo", to = "Bar" }]
""",
        )

        reconciled = reconcile_worker_bindings([cfg_split], [main_file])
        bundles = reconcile_worker_durable_objects(reconciled, [main_file])
        by_env_cls = {(d.env, d.class_name): d for d in bundles[0].durable_objects}

        # Production Foo must stay healthy (`migrated`), never polluted by staging's rename!
        prod_foo = by_env_cls[("production", "Foo")]
        assert prod_foo.id == "durable_object::apps/worker/wrangler.toml::production::Foo"
        assert prod_foo.is_external is False
        assert prod_foo.binding_names == ["FOO"]
        assert prod_foo.migration_status == "migrated"
        assert prod_foo.in_code is True
        assert prod_foo.exported_from_main is True
        assert ("production", "Bar") not in by_env_cls

        # Staging replays its own migrations independently (`Foo` renamed -> `Bar` missing from code)
        stg_foo = by_env_cls[("staging", "Foo")]
        assert stg_foo.id == "durable_object::apps/worker/wrangler.toml::staging::Foo"
        assert stg_foo.migration_status == "renamed"
        assert stg_foo.renamed_to == "Bar"
        assert stg_foo.in_code is True

        stg_bar = by_env_cls[("staging", "Bar")]
        assert stg_bar.id == "durable_object::apps/worker/wrangler.toml::staging::Bar"
        assert stg_bar.is_external is False
        assert stg_bar.binding_names == ["FOO"]
        assert stg_bar.migration_status == "migrated"
        assert stg_bar.in_code is False

        # Case B: Top-level migrations inherited by [env.staging] when staging omits [[migrations]],
        # and script_name = "<name>-<env>" treated as local (not external).
        cfg_inherit = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "app-worker"
main = "src/index.ts"

[durable_objects]
bindings = [{ name = "FOO", class_name = "Foo" }]

[[migrations]]
tag = "v1"
new_sqlite_classes = ["Foo"]

[env.staging.durable_objects]
bindings = [{ name = "FOO", class_name = "Foo", script_name = "app-worker-staging" }]
""",
        )
        reconciled_b = reconcile_worker_bindings([cfg_inherit], [main_file])
        bundles_b = reconcile_worker_durable_objects(reconciled_b, [main_file])
        by_env_b = {(d.env, d.class_name): d for d in bundles_b[0].durable_objects}

        assert by_env_b[("", "Foo")].migration_status == "migrated"
        assert by_env_b[("", "Foo")].is_external is False
        assert by_env_b[("staging", "Foo")].migration_status == "migrated"
        assert by_env_b[("staging", "Foo")].is_external is False
        assert by_env_b[("staging", "Foo")].binding_names == ["FOO"]

    def test_is_default_export_no_guessing_and_scoped_transitive_do_inheritance(self):
        ts = TypeScriptParser()
        js = JavaScriptParser()

        # Verify explicit is_default_export flags in both TS and JS.
        pf_defs = ts.parse_file(
            "src/defs.ts",
            """
export default class DirectDefault {}
class DeferredDefault {}
export default DeferredDefault;
class ClauseDefault {}
export { ClauseDefault as default };
export class NamedOnly {}
""",
        )
        by_name = {c.name: c for c in pf_defs.classes}
        assert by_name["DirectDefault"].is_default_export is True
        assert by_name["DeferredDefault"].is_default_export is True
        assert by_name["ClauseDefault"].is_default_export is True
        assert by_name["NamedOnly"].is_default_export is False

        pf_js_named = js.parse_file(
            "apps/worker/src/named-only.js",
            "import { DurableObject } from 'cloudflare:workers';\nexport class NamedOnly extends DurableObject {}\n",
        )
        assert pf_js_named.classes[0].is_default_export is False

        # Re-exporting `default` from a file that ONLY has a named export must NOT guess `NamedOnly`.
        worker_main = ts.parse_file(
            "apps/worker/src/index.ts",
            """
export { default as WrongDefault } from './named-only.js';
export default { async fetch() { return new Response('ok'); } };
""",
        )
        # Unrelated worker defines a plain `class BaseHandler {}` (NOT a DO) with the same short name
        # as apps/worker's `abstract class BaseHandler extends DurableObject {}`.
        do_base = ts.parse_file(
            "apps/worker/src/do-base.ts",
            "import { DurableObject } from 'cloudflare:workers';\nexport abstract class BaseHandler extends DurableObject {}\n",
        )
        do_child = ts.parse_file(
            "apps/worker/src/do-child.ts",
            "import { BaseHandler } from './do-base.js';\nexport class RealChild extends BaseHandler {}\n",
        )
        plain_base = ts.parse_file(
            "apps/other/src/plain-base.ts",
            "export class BaseHandler {}\n",
        )
        plain_child = ts.parse_file(
            "apps/other/src/plain-child.ts",
            "import { BaseHandler } from './plain-base.js';\nexport class UnrelatedChild extends BaseHandler {}\n",
        )

        worker_cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "w1"
main = "src/index.ts"
[[migrations]]
tag = "v1"
new_sqlite_classes = ["WrongDefault", "RealChild"]
""",
        )
        other_cfg = parse_wrangler_config(
            "apps/other/wrangler.toml",
            'name = "w2"\nmain = "src/plain-child.ts"\n',
        )

        files = [pf_js_named, worker_main, do_base, do_child, plain_base, plain_child]
        reconciled = reconcile_worker_bindings([worker_cfg, other_cfg], files)
        bundles = reconcile_worker_durable_objects(reconciled, files)
        by_wc = {b.worker_config_id: b for b in bundles}

        w1_dos = {d.class_name: d for d in by_wc["worker_config::apps/worker/wrangler.toml"].durable_objects}
        # WrongDefault did NOT falsely resolve to NamedOnly!
        assert w1_dos["WrongDefault"].in_code is False
        assert w1_dos["WrongDefault"].exported_from_main is False
        # RealChild resolved through its imported BaseHandler -> detected as DO!
        assert w1_dos["RealChild"].in_code is True
        assert w1_dos["RealChild"].extends_durable_object is True

        # UnrelatedChild in apps/other extends a plain BaseHandler (NOT DO) -> 0 DOs in apps/other!
        w2_dos = by_wc["worker_config::apps/other/wrangler.toml"].durable_objects
        assert w2_dos == []
