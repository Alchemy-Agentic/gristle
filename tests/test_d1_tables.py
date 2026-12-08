"""Tests for Cloudflare D1 migration parsing, schema replay, query-to-table linking, and MCP tool."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from gristle.graph.client import QueryResult
from gristle.ingestion.wrangler_extractor import WranglerExtractor
from gristle.mcp import server as mcp_server
from gristle.parsers.binding_uses import reconcile_worker_bindings
from gristle.parsers.d1_queries import reconcile_d1_queries
from gristle.parsers.d1_tables import (
    link_d1_queries_to_tables,
    parse_and_replay_d1_migrations,
    reconcile_d1_tables,
)
from gristle.parsers.typescript import TypeScriptParser
from gristle.parsers.wrangler import parse_wrangler_config
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from pathlib import Path


class TestD1MigrationReplay:
    def test_create_alter_index_drop_and_sqlite_rebuild_in_filename_order(self):
        m1 = """
        -- Comments with ; semicolons and /* block; comments */
        PRAGMA foreign_keys = OFF;
        BEGIN TRANSACTION;

        CREATE TABLE IF NOT EXISTS users (
          id TEXT PRIMARY KEY,
          email TEXT NOT NULL UNIQUE,
          display_name TEXT DEFAULT 'anon;user',
          legacy_col INTEGER DEFAULT 0
        ) STRICT;

        CREATE TABLE projects (
          org_id TEXT NOT NULL,
          id TEXT NOT NULL,
          owner_id TEXT NOT NULL,
          title TEXT NOT NULL,
          PRIMARY KEY (org_id, id),
          FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE,
          CHECK (length(title) > 0)
        ) WITHOUT ROWID;

        CREATE TABLE obsolete_cache (
          k TEXT PRIMARY KEY,
          v BLOB
        );

        CREATE INDEX idx_users_display ON users (display_name COLLATE NOCASE ASC);
        CREATE UNIQUE INDEX idx_projects_owner ON projects (owner_id, title) WHERE owner_id <> '';

        CREATE TRIGGER trg_users_audit AFTER INSERT ON users BEGIN
          INSERT INTO obsolete_cache (k, v) VALUES (NEW.id, 'seen');
        END;

        COMMIT;
        """
        m2 = """
        ALTER TABLE users RENAME COLUMN display_name TO full_name;
        ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member';
        ALTER TABLE users DROP COLUMN legacy_col;
        DROP INDEX idx_projects_owner;
        DROP TABLE obsolete_cache;
        DROP TABLE IF EXISTS never_existed;
        """
        m3 = """
        -- SQLite 12-step table rebuild via RENAME TO
        CREATE TABLE projects_v2 (
          org_id TEXT NOT NULL,
          id TEXT NOT NULL,
          owner_id TEXT NOT NULL REFERENCES users(id),
          title TEXT NOT NULL,
          archived INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (org_id, id)
        );
        INSERT INTO projects_v2 SELECT org_id, id, owner_id, title, 0 FROM projects;
        DROP TABLE projects;
        ALTER TABLE projects_v2 RENAME TO projects;
        CREATE INDEX idx_projects_archived ON projects (archived);
        """

        tables, dropped, unresolved = parse_and_replay_d1_migrations(
            [
                ("migrations/0001_init.sql", m1),
                ("migrations/0002_alter.sql", m2),
                ("migrations/0003_rebuild.sql", m3),
            ]
        )

        assert unresolved == [], f"Unexpected unresolved statements: {unresolved}"
        assert dropped == ["obsolete_cache"]
        assert [t.name for t in tables] == ["projects", "users"]

        projects = tables[0]
        assert [c.name for c in projects.columns] == ["org_id", "id", "owner_id", "title", "archived"]
        assert projects.primary_key == ["org_id", "id"]
        assert projects.find_column("owner_id") is not None
        assert projects.find_column("owner_id").references == "users.id"  # type: ignore[union-attr]
        assert [d.signature() for d in projects.index_defs] == ["idx_projects_archived(archived)"]
        assert projects.sql_resolved is True

        users = tables[1]
        assert [c.name for c in users.columns] == ["id", "email", "full_name", "role"]
        assert users.strict is True
        assert users.without_rowid is False
        full_name = users.find_column("full_name")
        assert full_name is not None
        assert full_name.renamed_from == "display_name"
        assert full_name.default_value == "'anon;user'"
        assert full_name.indexed is True  # index column updated after RENAME COLUMN!
        assert [d.signature() for d in users.index_defs] == ["idx_users_display(full_name)"]
        assert users.find_column("legacy_col") is None
        role = users.find_column("role")
        assert role is not None
        assert role.nullable is False
        assert role.default_value == "'member'"
        assert users.sql_resolved is True

    def test_unknown_and_unparseable_sql_are_marked_unresolved_never_guessed(self):
        # 1. CREATE TABLE AS SELECT, CREATE VIRTUAL TABLE, CREATE VIEW, unknown statement
        tables1, _, unres1 = parse_and_replay_d1_migrations(
            [
                (
                    "migrations/0001_bad.sql",
                    """
                    CREATE TABLE good_tbl (id TEXT PRIMARY KEY);
                    CREATE TABLE dynamic_tbl AS SELECT * FROM good_tbl;
                    CREATE VIRTUAL TABLE docs_fts USING fts5(title, body);
                    CREATE VIEW active_docs AS SELECT id FROM good_tbl;
                    FOOBAR UNKNOWN SYNTAX;
                    """,
                )
            ]
        )
        assert [t.name for t in tables1] == ["good_tbl"]
        assert tables1[0].sql_resolved is True
        assert len(unres1) == 4
        assert any("dynamic columns" in u.reason for u in unres1)
        assert any("CREATE VIRTUAL" in u.reason for u in unres1)
        assert any("CREATE VIEW" in u.reason for u in unres1)
        assert any("Unknown or unsupported" in u.reason for u in unres1)

        # 2. Unsupported ALTER TABLE clause and missing targets mark affected table sql_resolved=False
        tables2, _, unres2 = parse_and_replay_d1_migrations(
            [
                ("migrations/0001.sql", "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT);"),
                (
                    "migrations/0002.sql",
                    """
                    ALTER TABLE tasks MODIFY COLUMN status INTEGER;
                    ALTER TABLE tasks DROP COLUMN nonexistent_col;
                    ALTER TABLE tasks RENAME COLUMN missing_col TO other;
                    ALTER TABLE ghost_table ADD COLUMN x TEXT;
                    CREATE INDEX idx_ghost ON ghost_table (x);
                    DROP TABLE missing_no_if_exists;
                    DROP INDEX missing_idx_no_if_exists;
                    """,
                ),
            ]
        )
        assert len(tables2) == 1
        assert tables2[0].sql_resolved is False
        assert len(unres2) == 7

        # 3. Unbalanced parens (including extra closing paren without swallowing next stmt),
        #    unterminated string, unterminated block comment
        tables3, _, unres3 = parse_and_replay_d1_migrations(
            [
                ("migrations/0001.sql", "CREATE TABLE broken (id TEXT"),
                ("migrations/0002.sql", "CREATE TABLE broken2 (id TEXT DEFAULT 'unclosed);"),
                ("migrations/0003.sql", "/* unclosed comment"),
                (
                    "migrations/0004.sql",
                    "CREATE TABLE extra_close (id TEXT));\nCREATE TABLE survived (id TEXT PRIMARY KEY);\n",
                ),
            ]
        )
        assert len(unres3) == 4
        assert any("Unbalanced parentheses" in u.reason for u in unres3)
        assert any("Unterminated string literal" in u.reason for u in unres3)
        assert any("Unterminated block comment" in u.reason for u in unres3)
        assert [t.name for t in tables3] == ["survived"]

    def test_adversarial_ddl_collisions_trailing_commas_blob_defaults_and_index_guards(self):
        # Blob default literal (X'00FF') and composite UNIQUE table constraint parse cleanly.
        tables_ok, _, unres_ok = parse_and_replay_d1_migrations(
            [
                (
                    "migrations/0001.sql",
                    """
                    CREATE TABLE tokens (
                      tenant_id TEXT NOT NULL,
                      token_hash BLOB NOT NULL DEFAULT X'00FF',
                      tag TEXT,
                      UNIQUE (tenant_id, token_hash)
                    );
                    CREATE INDEX idx_tokens_tag ON tokens (tag);
                    """,
                ),
                (
                    "migrations/0002.sql",
                    """
                    DROP INDEX idx_tokens_tag;
                    ALTER TABLE tokens DROP COLUMN tag;
                    """,
                ),
            ]
        )
        assert unres_ok == []
        assert len(tables_ok) == 1
        assert [c.name for c in tables_ok[0].columns] == ["tenant_id", "token_hash"]
        assert tables_ok[0].find_column("token_hash").default_value == "X'00FF'"  # type: ignore[union-attr]
        assert tables_ok[0].find_column("tenant_id").indexed is True  # type: ignore[union-attr]
        assert tables_ok[0].find_column("token_hash").indexed is True  # type: ignore[union-attr]

        # Adversarial DDL errors must be marked unresolved, never silently overwritten or guessed.
        tables_bad, _, unres_bad = parse_and_replay_d1_migrations(
            [
                (
                    "migrations/0001.sql",
                    """
                    CREATE TABLE alpha (id TEXT PRIMARY KEY, code TEXT, note TEXT);
                    CREATE TABLE beta (id TEXT PRIMARY KEY);
                    CREATE INDEX idx_alpha_code ON alpha (code);
                    """,
                ),
                (
                    "migrations/0002_bad.sql",
                    """
                    CREATE TABLE alpha (other TEXT);
                    CREATE TABLE trailing_comma (id TEXT, );
                    ALTER TABLE alpha RENAME TO beta;
                    ALTER TABLE alpha RENAME COLUMN note TO code;
                    ALTER TABLE alpha DROP COLUMN code;
                    CREATE INDEX idx_missing_col ON alpha (does_not_exist);
                    """,
                ),
            ]
        )
        assert len(unres_bad) == 6
        assert any("already exists" in u.reason for u in unres_bad)
        assert any("Trailing comma" in u.reason for u in unres_bad)
        assert any("RENAME TO existing table" in u.reason for u in unres_bad)
        assert any("RENAME COLUMN to existing column" in u.reason for u in unres_bad)
        assert any("blocked by PK/UNIQUE/index" in u.reason for u in unres_bad)
        assert any("unknown column 'does_not_exist'" in u.reason for u in unres_bad)
        by_name = {t.name: t for t in tables_bad}
        assert set(by_name) == {"alpha", "beta"}
        # `alpha` kept its original columns (not overwritten) and was flagged sql_resolved=False.
        assert [c.name for c in by_name["alpha"].columns] == ["id", "code", "note"]
        assert by_name["alpha"].sql_resolved is False
        assert by_name["beta"].sql_resolved is False


class TestWranglerMigrationsDirAndQueryLinking:
    def test_custom_migrations_dir_path_traversal_guard_multi_binding_and_query_linking(self, tmp_path: Path):
        # Create two distinct migrations dirs for two D1 bindings in one Worker.
        (tmp_path / "apps" / "worker" / "db" / "primary").mkdir(parents=True)
        (tmp_path / "apps" / "worker" / "migrations").mkdir(parents=True)

        (tmp_path / "apps" / "worker" / "db" / "primary" / "0001_init.sql").write_text(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL);\n",
            encoding="utf-8",
        )
        (tmp_path / "apps" / "worker" / "migrations" / "0001_events.sql").write_text(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL);\n",
            encoding="utf-8",
        )

        cfg = parse_wrangler_config(
            "apps/worker/wrangler.toml",
            """
name = "multi-d1"
main = "src/index.ts"

[[d1_databases]]
binding = "PRIMARY_DB"
database_name = "primary-db"
migrations_dir = "db/primary"

[[d1_databases]]
binding = "EVENTS_DB"
database_name = "events-db"

[[d1_databases]]
binding = "EVIL_DB"
database_name = "evil-db"
migrations_dir = "../../../../outside"
""",
        )

        by_name = {b.name: b for b in cfg.bindings}
        assert by_name["PRIMARY_DB"].migrations_dir == "apps/worker/db/primary"
        assert by_name["EVENTS_DB"].migrations_dir == "apps/worker/migrations"
        assert by_name["EVIL_DB"].migrations_dir == ""  # traversal rejected!

        ts = TypeScriptParser()
        pf = ts.parse_file(
            "apps/worker/src/index.ts",
            """
function quoteIdent(name: string): string {
  if (!/^[a-z_]+$/.test(name)) throw new Error('bad');
  return `"${name}"`;
}

export async function runQueries(env: Env, id: string, tbl: string) {
  await env.PRIMARY_DB.prepare('SELECT id FROM accounts WHERE id = ?').bind(id).first();
  await env.PRIMARY_DB.prepare('SELECT id FROM nonexistent_tbl WHERE id = ?').bind(id).first();
  await env.PRIMARY_DB.prepare(`SELECT count(*) FROM ${quoteIdent(tbl)}`).first();
  await env.EVENTS_DB.prepare('INSERT INTO events (kind) VALUES (?)').bind('click').run();
}
""",
        )

        reconciled_cfgs = reconcile_worker_bindings([cfg], [pf])
        table_bundles = reconcile_d1_tables(reconciled_cfgs, tmp_path)
        query_bundles = reconcile_d1_queries(reconciled_cfgs, [pf])
        link_d1_queries_to_tables(query_bundles, table_bundles)

        assert len(table_bundles) == 1
        by_b = {bs.binding_name: bs for bs in table_bundles[0].bindings}
        assert [t.name for t in by_b["PRIMARY_DB"].tables] == ["accounts"]
        assert [t.name for t in by_b["EVENTS_DB"].tables] == ["events"]
        assert by_b["EVIL_DB"].tables == []
        assert by_b["EVIL_DB"].migration_files == []

        qs = query_bundles[0].queries
        assert len(qs) == 4
        # 1. Matched table `accounts`
        assert qs[0].table_read_ids == ["d1_table::apps/worker/wrangler.toml::PRIMARY_DB::accounts"]
        assert qs[0].missing_tables_read == []
        assert qs[0].has_unknown_table is False
        # 2. Missing table `nonexistent_tbl`
        assert qs[1].table_read_ids == []
        assert qs[1].missing_tables_read == ["nonexistent_tbl"]
        assert qs[1].has_unknown_table is False
        # 3. Unknown interpolated table -> `has_unknown_table=True`, NOT in missing_tables_read
        assert qs[2].table_read_ids == []
        assert qs[2].missing_tables_read == []
        assert qs[2].has_unknown_table is True
        # 4. Matched write to `events` on EVENTS_DB
        assert qs[3].table_write_ids == ["d1_table::apps/worker/wrangler.toml::EVENTS_DB::events"]
        assert qs[3].missing_tables_written == []

    def test_sqlite_system_tables_are_never_flagged_as_missing(self, tmp_path: Path):
        (tmp_path / "migrations").mkdir()
        (tmp_path / "migrations" / "0001_init.sql").write_text(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY);\n",
            encoding="utf-8",
        )
        cfg = parse_wrangler_config(
            "wrangler.toml",
            'name = "sys-d1"\nmain = "src/index.ts"\n[[d1_databases]]\nbinding = "DB"\ndatabase_name = "app-db"\n',
        )
        pf = TypeScriptParser().parse_file(
            "src/index.ts",
            """
export async function inspectMeta(env: Env) {
  await env.DB.prepare("SELECT name FROM sqlite_master WHERE type = 'table'").all();
  await env.DB.prepare("SELECT id FROM d1_migrations ORDER BY id DESC LIMIT 1").first();
  await env.DB.prepare("SELECT id FROM truly_missing_table").all();
}
""",
        )
        reconciled_cfgs = reconcile_worker_bindings([cfg], [pf])
        table_bundles = reconcile_d1_tables(reconciled_cfgs, tmp_path)
        query_bundles = reconcile_d1_queries(reconciled_cfgs, [pf])
        link_d1_queries_to_tables(query_bundles, table_bundles)

        qs = query_bundles[0].queries
        assert len(qs) == 3
        assert qs[0].missing_tables_read == []
        assert qs[1].missing_tables_read == []
        assert qs[2].missing_tables_read == ["truly_missing_table"]


class TestExtractorQueryEngineAndMCPForD1Tables:
    def test_wrangler_extractor_emits_d1_table_column_nodes_and_query_links(self, tmp_path: Path):
        (tmp_path / "migrations").mkdir()
        (tmp_path / "wrangler.toml").write_text(
            """
name = "d1-app"
main = "src/index.ts"
[[d1_databases]]
binding = "DB"
database_name = "app-db"
""",
            encoding="utf-8",
        )
        (tmp_path / "migrations" / "0001_init.sql").write_text(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, old_name TEXT NOT NULL);\n"
            "CREATE INDEX idx_tasks_old ON tasks (old_name);\n",
            encoding="utf-8",
        )
        (tmp_path / "migrations" / "0002_rename.sql").write_text(
            "ALTER TABLE tasks RENAME COLUMN old_name TO title;\n",
            encoding="utf-8",
        )

        ts = TypeScriptParser()
        pf = ts.parse_file(
            "src/index.ts",
            """
export async function load(env: Env, id: string) {
  await env.DB.prepare('SELECT id, title FROM tasks WHERE id = ?').bind(id).first();
  await env.DB.prepare('INSERT INTO ghost (id) VALUES (?)').bind(id).run();
}
""",
        )

        graph = MagicMock()
        graph.repo_id = "d1_tables_repo"
        res = WranglerExtractor(graph, tmp_path).extract([pf])

        assert res.d1_tables_found == 1
        assert res.d1_columns_found == 2
        assert res.d1_queries_found == 2

        node_calls = {call.args[0]: call.args[1] for call in graph.batch_create_nodes.call_args_list}
        assert len(node_calls["D1Table"]) == 1
        tbl = node_calls["D1Table"][0]
        assert tbl["name"] == "tasks"
        assert tbl["database_name"] == "app-db"
        assert tbl["indexes"] == ["idx_tasks_old(title)"]
        assert tbl["sql_resolved"] is True

        assert len(node_calls["D1Column"]) == 2
        assert [c["name"] for c in node_calls["D1Column"]] == ["id", "title"]
        assert node_calls["D1Column"][1]["renamed_from"] == "old_name"

        rel_calls = {call.args[0]: call.args[1] for call in graph.batch_create_relationships.call_args_list}
        assert {"HAS_D1_TABLE", "DEFINES_D1_TABLE", "HAS_D1_COLUMN", "READS_D1_TABLE"} <= set(rel_calls)
        assert "WRITES_D1_TABLE" not in rel_calls  # `ghost` is missing, never guessed!
        assert node_calls["D1Query"][1]["missing_tables_written"] == ["ghost"]

    def test_query_engine_get_d1_tables_and_mcp_tool(self):
        graph = MagicMock()
        graph.execute.side_effect = [
            # 1. D1Table rows
            QueryResult(
                records=[
                    {
                        "id": "d1_table::wrangler.toml::DB::tasks",
                        "scope": ".",
                        "config_file_path": "wrangler.toml",
                        "worker_name": "app",
                        "binding_name": "DB",
                        "database_name": "app-db",
                        "migrations_dir": "migrations",
                        "name": "tasks",
                        "created_in": "migrations/0001.sql",
                        "last_modified_in": "migrations/0002.sql",
                        "migration_files": ["migrations/0001.sql", "migrations/0002.sql"],
                        "primary_key": ["id"],
                        "indexes": ["idx_tasks_title(title)"],
                        "index_names": ["idx_tasks_title"],
                        "without_rowid": False,
                        "strict": False,
                        "sql_resolved": True,
                    }
                ],
                summary={},
            ),
            # 2. D1Column rows
            QueryResult(
                records=[
                    {
                        "tid": "d1_table::wrangler.toml::DB::tasks",
                        "name": "id",
                        "type": "TEXT",
                        "nullable": False,
                        "primary_key": True,
                        "unique": False,
                        "indexed": True,
                        "has_default": False,
                        "default_value": "",
                        "references": "",
                        "ordinal": 0,
                        "renamed_from": "",
                    },
                    {
                        "tid": "d1_table::wrangler.toml::DB::tasks",
                        "name": "title",
                        "type": "TEXT",
                        "nullable": False,
                        "primary_key": False,
                        "unique": False,
                        "indexed": True,
                        "has_default": False,
                        "default_value": "",
                        "references": "",
                        "ordinal": 1,
                        "renamed_from": "old_title",
                    },
                ],
                summary={},
            ),
            # 3. READS_D1_TABLE / WRITES_D1_TABLE rows
            QueryResult(
                records=[
                    {
                        "tid": "d1_table::wrangler.toml::DB::tasks",
                        "rel_type": "READS_D1_TABLE",
                        "caller": "src/index.ts::listTasks",
                        "file_path": "src/index.ts",
                        "line": 10,
                    }
                ],
                summary={},
            ),
            # 4. Binding migration metadata rows
            QueryResult(
                records=[
                    {
                        "scope": ".",
                        "binding_name": "DB",
                        "database_name": "app-db",
                        "env": "",
                        "migrations_dir": "migrations",
                        "migration_files": ["migrations/0001.sql", "migrations/0002.sql"],
                        "dropped_d1_tables": ["legacy_notes"],
                        "unresolved_migrations": ["migrations/0003.sql:1: Unknown SQL"],
                        "migrations_resolved": False,
                    }
                ],
                summary={},
            ),
            # 5. Missing/unknown table D1Query rows
            QueryResult(
                records=[
                    {
                        "scope": ".",
                        "binding_name": "DB",
                        "database_name": "app-db",
                        "caller": "src/index.ts::readGhost",
                        "file_path": "src/index.ts",
                        "line": 25,
                        "operation": "select",
                        "sql_text": "SELECT * FROM ghost",
                        "missing_tables_read": ["ghost"],
                        "missing_tables_written": [],
                        "has_unknown_table": False,
                    },
                    {
                        "scope": ".",
                        "binding_name": "DB",
                        "database_name": "app-db",
                        "caller": "src/index.ts::countDyn",
                        "file_path": "src/index.ts",
                        "line": 30,
                        "operation": "select",
                        "sql_text": "SELECT count(*) FROM ${0}",
                        "missing_tables_read": [],
                        "missing_tables_written": [],
                        "has_unknown_table": True,
                    },
                ],
                summary={},
            ),
        ]

        engine = QueryEngine(graph)
        rep = engine.get_d1_tables(scope=".")
        assert rep["total"] == 1
        assert rep["tables"][0]["name"] == "tasks"
        assert [c["name"] for c in rep["tables"][0]["columns"]] == ["id", "title"]
        assert rep["tables"][0]["columns"][1]["renamed_from"] == "old_title"
        assert len(rep["tables"][0]["readers"]) == 1
        assert rep["dropped_tables"] == [
            {"scope": ".", "binding_name": "DB", "database_name": "app-db", "table_name": "legacy_notes"}
        ]
        assert len(rep["unresolved_migrations"]) == 1
        assert rep["missing_tables"][0]["table_name"] == "ghost"
        assert len(rep["unknown_table_queries"]) == 1

        # Verify `unresolved=True` Cypher defaults missing `sql_resolved` to false.
        graph.execute.side_effect = [QueryResult(records=[], summary={})] * 3
        engine.get_d1_tables(unresolved=True)
        first_cypher, first_params = graph.execute.call_args_list[-3].args
        assert "coalesce(t.sql_resolved, false) = $sql_resolved" in first_cypher
        assert first_params == {"sql_resolved": False}

        # Verify MCP tool delegates cleanly.
        fake_engine = MagicMock()
        fake_engine.get_d1_tables.return_value = {"total": 1}
        old_engines = dict(mcp_server._engines)
        try:
            mcp_server._engines.clear()
            mcp_server._engines["demo"] = fake_engine
            out = asyncio.run(
                mcp_server.gristle_d1_tables(scope=".", binding_name="DB", table="tasks", unresolved=False)
            )
            assert out == {"total": 1}
            fake_engine.get_d1_tables.assert_called_once_with(
                scope=".", binding_name="DB", table="tasks", unresolved=False
            )
        finally:
            mcp_server._engines.clear()
            mcp_server._engines.update(old_engines)
