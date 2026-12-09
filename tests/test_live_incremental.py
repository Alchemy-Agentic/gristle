"""Live-FalkorDB test of the incremental (file watcher) update path.

``update_file`` deletes a file's nodes and rebuilds them. ``DETACH DELETE`` also
removes every edge other files hold into those nodes, so an edit used to leave
everything defined in the edited file looking uncalled and untested until the next
full ingest. The repair is a pair of Cypher statements (capture before the delete,
merge back after), which a mock graph cannot exercise, so this runs against a real
instance and SKIPS when none is reachable (CI stays mock-only).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from gristle.config import settings
from gristle.graph.client import GraphClient
from gristle.ingestion.pipeline import IngestionPipeline
from gristle.parsers.registry import ParserRegistry
from tests.test_live_smoke import _falkordb_reachable

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.skipif(
    not _falkordb_reachable(),
    reason="No live FalkorDB reachable; incremental-update test skipped (CI stays mock-only).",
)

_UTIL = "export function helper(x: number): number {\n  return x + 1;\n}\n"
_API = "import { helper } from './util';\n\nexport function handler(n: number): number {\n  return helper(n);\n}\n"
_TEST = (
    "import { helper } from '../util';\n\n"
    "describe('helper', () => {\n  it('adds one', () => {\n    expect(helper(1)).toBe(2);\n  });\n});\n"
)


@pytest.fixture
def repo(tmp_path: Path) -> Any:
    """A three-file repo ingested into a throwaway graph; dropped on teardown."""
    (tmp_path / "src" / "__tests__").mkdir(parents=True)
    (tmp_path / "src" / "util.ts").write_text(_UTIL, encoding="utf-8")
    (tmp_path / "src" / "api.ts").write_text(_API, encoding="utf-8")
    (tmp_path / "src" / "__tests__" / "util.test.ts").write_text(_TEST, encoding="utf-8")
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    pipeline.ingest_repo(str(tmp_path))
    try:
        yield tmp_path, graph, pipeline
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def _incoming(graph: GraphClient) -> dict[str, Any]:
    """Everything other files hold into src/util.ts, as comparable values."""

    def rows(cypher: str) -> list[dict[str, Any]]:
        return graph.execute(cypher).records

    return {
        "callers": sorted(
            (r["caller"], r["resolution"])
            for r in rows(
                "MATCH (s:Function)-[c:CALLS]->(:Function {name: 'helper'}) "
                "RETURN s.qualified_name AS caller, c.resolution AS resolution"
            )
        ),
        "tests": rows("MATCH (t)-[:TESTS_FUNCTION]->(:Function {name: 'helper'}) RETURN count(t) AS n")[0]["n"],
        "tested_by_count": rows("MATCH (f:Function {name: 'helper'}) RETURN f.tested_by_count AS n")[0]["n"],
        "importers": sorted(
            r["p"] for r in rows("MATCH (s:File)-[:IMPORTS]->(:File {path: 'src/util.ts'}) RETURN s.path AS p")
        ),
    }


def test_editing_a_file_keeps_its_callers_tests_and_importers(repo: Any) -> None:
    root, graph, pipeline = repo
    before = _incoming(graph)
    # The scenario is only meaningful if the full ingest linked all three.
    assert before["callers"] == [("src/api.ts::handler", "import")]
    assert before["tests"] >= 1
    assert before["tested_by_count"] >= 1
    assert "src/api.ts" in before["importers"]

    (root / "src" / "util.ts").write_text(_UTIL + "// touched\n", encoding="utf-8")
    pipeline.update_file(str(root), "src/util.ts")

    assert _incoming(graph) == before


def test_repeated_updates_do_not_duplicate_edges(repo: Any) -> None:
    root, graph, pipeline = repo
    before = _incoming(graph)
    for _ in range(3):
        pipeline.update_file(str(root), "src/util.ts")
    assert _incoming(graph) == before
    edges = graph.execute("MATCH (:Function)-[c:CALLS]->(:Function {name: 'helper'}) RETURN count(c) AS n").records
    assert edges[0]["n"] == 1


def test_renamed_function_loses_the_edges_into_its_old_name(repo: Any) -> None:
    """Edges are restored by node id, so a function that no longer exists gets none."""
    root, graph, pipeline = repo
    (root / "src" / "util.ts").write_text(_UTIL.replace("helper", "renamedHelper"), encoding="utf-8")
    pipeline.update_file(str(root), "src/util.ts")

    assert graph.execute("MATCH (f:Function {name: 'helper'}) RETURN count(f) AS n").records[0]["n"] == 0
    stale = graph.execute("MATCH (s)-[:CALLS]->(f:Function {name: 'renamedHelper'}) RETURN count(s) AS n").records
    assert stale[0]["n"] == 0
    # The file itself is still imported.
    importers = graph.execute("MATCH (s:File)-[:IMPORTS]->(:File {path: 'src/util.ts'}) RETURN s.path AS p").records
    assert "src/api.ts" in [r["p"] for r in importers]


def test_deleting_a_file_restores_nothing(repo: Any) -> None:
    root, graph, pipeline = repo
    (root / "src" / "util.ts").unlink()
    pipeline.update_file(str(root), "src/util.ts")
    assert graph.execute("MATCH (f:File {path: 'src/util.ts'}) RETURN count(f) AS n").records[0]["n"] == 0
    assert graph.execute("MATCH (f:Function {name: 'helper'}) RETURN count(f) AS n").records[0]["n"] == 0


_V1_INDEX = (
    "import { Hono } from 'hono';\n"
    "import { chat } from './chat';\n"
    "import { keyAuth } from '../keyAuth';\n\n"
    "export const v1 = new Hono();\n"
    "v1.use('*', keyAuth);\n"
    "v1.route('/chat', chat);\n"
)
_V1_CHAT = "import { Hono } from 'hono';\n\nexport const chat = new Hono();\nchat.post('/stream', (c) => c.json({}));\n"
_KEY_AUTH = "export async function keyAuth(c: any, next: any) {\n  await next();\n}\n"


_CHAT_ROUTE = "MATCH (r:Route {file_path: 'src/v1/chat.ts'}) RETURN r.full_path AS p, r.has_auth AS auth"


@pytest.fixture
def mounted(tmp_path: Path) -> Any:
    """chat.ts's router mounted at /chat by index.ts, behind keyAuth; dropped on teardown."""
    (tmp_path / "src" / "v1").mkdir(parents=True)
    (tmp_path / "src" / "v1" / "index.ts").write_text(_V1_INDEX, encoding="utf-8")
    (tmp_path / "src" / "v1" / "chat.ts").write_text(_V1_CHAT, encoding="utf-8")
    (tmp_path / "src" / "keyAuth.ts").write_text(_KEY_AUTH, encoding="utf-8")
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    try:
        pipeline.ingest_repo(str(tmp_path))
        assert graph.execute(_CHAT_ROUTE).records == [{"p": "/chat/stream", "auth": True}]
        yield tmp_path, graph, pipeline
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def test_editing_a_mounted_router_keeps_its_prefix_and_inherited_auth(mounted: Any) -> None:
    """A route's full URL and the auth it inherits come from where its router is
    mounted, in another file. Editing the router's own file rebuilds its Route nodes,
    which must get both back."""
    root, graph, pipeline = mounted
    (root / "src" / "v1" / "chat.ts").write_text(_V1_CHAT + "// edited\n", encoding="utf-8")
    pipeline.update_file(str(root), "src/v1/chat.ts")
    assert graph.execute(_CHAT_ROUTE).records == [{"p": "/chat/stream", "auth": True}]


def test_removing_the_mounting_auth_unguards_routes_in_other_files(mounted: Any) -> None:
    """Mount resolution only adds auth, so the watcher must start each route from its
    own file's values; chat.ts is not rebuilt here."""
    root, graph, pipeline = mounted
    (root / "src" / "v1" / "index.ts").write_text(_V1_INDEX.replace("v1.use('*', keyAuth);\n", ""), encoding="utf-8")
    pipeline.update_file(str(root), "src/v1/index.ts")
    assert graph.execute(_CHAT_ROUTE).records == [{"p": "/chat/stream", "auth": False}]


def test_deleting_the_mounting_file_drops_its_prefix_and_auth(mounted: Any) -> None:
    """A deleted file's mounts must not keep applying, now or after later edits."""
    root, graph, pipeline = mounted
    (root / "src" / "v1" / "index.ts").unlink()
    pipeline.update_file(str(root), "src/v1/index.ts")
    assert graph.execute(_CHAT_ROUTE).records == [{"p": "/stream", "auth": False}]

    (root / "src" / "v1" / "chat.ts").write_text(_V1_CHAT + "// edited\n", encoding="utf-8")
    pipeline.update_file(str(root), "src/v1/chat.ts")
    assert graph.execute(_CHAT_ROUTE).records == [{"p": "/stream", "auth": False}]


def test_editing_a_type_only_importer_keeps_the_edge_type_only(tmp_path: Path) -> None:
    """The watcher's IMPORTS edges carry type_only, so a back edge of `import type`
    does not turn into a cycle after an edit."""
    (tmp_path / "shape-a.ts").write_text(
        "import { describeShape } from './shape-b';\n\nexport interface Shape {\n  sides: number;\n}\n"
        "export function square(): string {\n  return describeShape({ sides: 4 });\n}\n",
        encoding="utf-8",
    )
    shape_b = (
        "import type { Shape } from './shape-a';\n\n"
        "export function describeShape(shape: Shape): string {\n  return `${shape.sides}`;\n}\n"
    )
    (tmp_path / "shape-b.ts").write_text(shape_b, encoding="utf-8")
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    try:
        from gristle.query.engine import QueryEngine

        pipeline.ingest_repo(str(tmp_path))
        assert QueryEngine(graph).detect_import_cycles()["total"] == 0
        (tmp_path / "shape-b.ts").write_text(shape_b + "// edited\n", encoding="utf-8")
        pipeline.update_file(str(tmp_path), "shape-b.ts")
        assert QueryEngine(graph).detect_import_cycles()["total"] == 0
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def test_a_new_commit_after_ingest_reads_as_stale(tmp_path: Path) -> None:
    """The ingest records the checkout's HEAD on its Snapshot; gristle_repos compares it
    with the checkout's HEAD now."""
    from git import Repo

    repo = Repo.init(tmp_path, initial_branch="main")
    with repo.config_writer() as cfg:
        cfg.set_value("user", "name", "Test")
        cfg.set_value("user", "email", "test@example.invalid")
    (tmp_path / "util.ts").write_text(_UTIL, encoding="utf-8")
    repo.index.add(["util.ts"])
    repo.index.commit("one")
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    try:
        IngestionPipeline(graph, ParserRegistry().build_default()).ingest_repo(str(tmp_path))

        def entry() -> dict[str, Any]:
            return next(e for e in graph.describe_gristle_graphs() if e["graph"] == graph.graph_name)

        assert entry()["stale"] is False
        (tmp_path / "util.ts").write_text(_UTIL + "// two\n", encoding="utf-8")
        repo.index.add(["util.ts"])
        repo.index.commit("two")
        assert entry()["stale"] is True
    finally:
        repo.close()
        graph.drop()  # never leave test graphs in the shared instance


def test_editing_and_deleting_a_worker_file_refreshes_d1_queries(tmp_path: Path) -> None:
    """Incremental `update_file` must purge stale D1Query nodes and re-extract/re-link
    updated queries (including when cached worker configs are cleared, e.g. after a restart)."""
    from gristle.query.engine import QueryEngine

    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "wrangler.toml").write_text(
        'name = "incr-worker"\nmain = "src/queries.ts"\n[[d1_databases]]\nbinding = "DB"\ndatabase_name = "app-db"\n',
        encoding="utf-8",
    )
    unsafe_src = (
        "export async function findTasks(env: any, status: string) {\n"
        "  return env.DB.prepare(`SELECT id FROM tasks WHERE status = '${status}'`).all();\n"
        "}\n"
    )
    safe_src = (
        "export async function findTasks(env: any, status: string) {\n"
        "  return env.DB.prepare('SELECT id FROM tasks WHERE status = ? LIMIT 50').bind(status).all();\n"
        "}\n"
    )
    (tmp_path / "src" / "queries.ts").write_text(unsafe_src, encoding="utf-8")

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    try:
        pipeline.ingest_repo(str(tmp_path))
        engine = QueryEngine(graph)

        before = engine.get_d1_queries()
        assert before["total"] == 1
        assert len(before["injectable_queries"]) == 1
        assert before["queries"][0]["is_injectable"] is True
        assert before["queries"][0]["sql_text"] == "SELECT id FROM tasks WHERE status = '${0}'"

        # Replace the injectable query with a safe bound `?` query and run incremental update.
        (tmp_path / "src" / "queries.ts").write_text(safe_src, encoding="utf-8")
        pipeline.update_file(str(tmp_path), "src/queries.ts")

        after = engine.get_d1_queries()
        assert after["total"] == 1
        assert after["injectable_queries"] == []
        q = after["queries"][0]
        assert q["is_injectable"] is False
        assert q["sql_resolved"] is True
        assert q["sql_text"] == "SELECT id FROM tasks WHERE status = ? LIMIT 50"
        assert q["has_bind"] is True
        assert q["bind_count"] == 1
        assert q["placeholder_count"] == 1
        assert q["binding_name"] == "DB"
        assert q["database_name"] == "app-db"
        assert q["caller"] == "src/queries.ts::findTasks"

        # Repeated update with cleared in-memory worker config cache (graph fallback path) must not duplicate.
        pipeline._reconciled_worker_configs.clear()
        pipeline.update_file(str(tmp_path), "src/queries.ts")
        after_reload = engine.get_d1_queries()
        assert after_reload["total"] == 1
        assert after_reload["queries"][0]["database_name"] == "app-db"
        raw_count = graph.execute("MATCH (q:D1Query) RETURN count(q) AS n").records[0]["n"]
        assert raw_count == 1
        edge_count = graph.execute("MATCH (:WorkerConfig)-[r:HAS_D1_QUERY]->(:D1Query) RETURN count(r) AS n").records[
            0
        ]["n"]
        assert edge_count == 1

        # Deleting the file removes its D1Query nodes cleanly.
        (tmp_path / "src" / "queries.ts").unlink()
        pipeline.update_file(str(tmp_path), "src/queries.ts")
        assert engine.get_d1_queries()["total"] == 0
        assert graph.execute("MATCH (q:D1Query) RETURN count(q) AS n").records[0]["n"] == 0
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def test_update_file_keeps_object_literal_worker_fetch_handler_attribution(tmp_path: Path) -> None:
    """After `update_file` on a wrangler `main` file with `export default { async fetch() {} }`,
    synthesized handler functions are recreated so D1Query stays attributed to `src/index.ts::fetch`."""
    from gristle.query.engine import QueryEngine

    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "wrangler.toml").write_text(
        'name = "obj-worker"\nmain = "src/index.ts"\n[[d1_databases]]\nbinding = "DB"\ndatabase_name = "app-db"\n',
        encoding="utf-8",
    )
    index_v1 = (
        "export default {\n"
        "  async fetch(req: Request, env: any) {\n"
        "    const id = new URL(req.url).searchParams.get('id');\n"
        "    await env.DB.prepare(`SELECT id FROM tasks WHERE id = '${id}'`).first();\n"
        "    return new Response('ok');\n"
        "  },\n"
        "};\n"
    )
    index_v2 = (
        "export default {\n"
        "  async fetch(req: Request, env: any) {\n"
        "    const id = new URL(req.url).searchParams.get('id');\n"
        "    await env.DB.prepare('SELECT id FROM tasks WHERE id = ?').bind(id).first();\n"
        "    return new Response('ok');\n"
        "  },\n"
        "};\n"
    )
    (tmp_path / "src" / "index.ts").write_text(index_v1, encoding="utf-8")

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    try:
        pipeline.ingest_repo(str(tmp_path))
        engine = QueryEngine(graph)

        before = engine.get_d1_queries()
        assert before["total"] == 1
        assert before["queries"][0]["caller"] == "src/index.ts::fetch"
        assert before["queries"][0]["is_injectable"] is True

        (tmp_path / "src" / "index.ts").write_text(index_v2, encoding="utf-8")
        pipeline.update_file(str(tmp_path), "src/index.ts")

        after = engine.get_d1_queries()
        assert after["total"] == 1
        assert after["queries"][0]["caller"] == "src/index.ts::fetch"
        assert after["queries"][0]["is_injectable"] is False
        assert after["queries"][0]["has_bind"] is True

        # Also verify graph-fallback path when `_worker_main_files` cache is empty.
        pipeline._worker_main_files.clear()
        pipeline._reconciled_worker_configs.clear()
        pipeline.update_file(str(tmp_path), "src/index.ts")
        after_reload = engine.get_d1_queries()
        assert after_reload["total"] == 1
        assert after_reload["queries"][0]["caller"] == "src/index.ts::fetch"
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def test_editing_adding_and_deleting_d1_migrations_updates_tables_and_query_links(tmp_path: Path) -> None:
    """Incremental `update_file` on a D1 `.sql` migration file must replay the binding's
    migrations in filename order, replace stale D1Table/D1Column nodes, update unresolved
    status, and re-link existing D1Query nodes (including clearing/raising missing_tables)."""
    from gristle.query.engine import QueryEngine

    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "migrations").mkdir(parents=True)
    (tmp_path / "wrangler.toml").write_text(
        'name = "mig-worker"\nmain = "src/index.ts"\n[[d1_databases]]\nbinding = "DB"\ndatabase_name = "app-db"\n',
        encoding="utf-8",
    )
    (tmp_path / "migrations" / "0001_init.sql").write_text(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, old_title TEXT NOT NULL, old_flag INTEGER);\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "index.ts").write_text(
        "export async function run(env: any, id: string) {\n"
        "  await env.DB.prepare('SELECT id FROM tasks WHERE id = ?').bind(id).first();\n"
        "  await env.DB.prepare('SELECT id FROM tags WHERE id = ?').bind(id).first();\n"
        "}\n",
        encoding="utf-8",
    )

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
    try:
        pipeline.ingest_repo(str(tmp_path))
        engine = QueryEngine(graph)

        # Initial state: `tasks` exists, `tags` is missing.
        t0 = engine.get_d1_tables()
        assert [t["name"] for t in t0["tables"]] == ["tasks"]
        assert [c["name"] for c in t0["tables"][0]["columns"]] == ["id", "old_title", "old_flag"]
        assert len(t0["tables"][0]["readers"]) == 1
        assert [m["table_name"] for m in t0["missing_tables"]] == ["tags"]
        assert t0["unresolved_migrations"] == []

        # 1. Add 0002_alter.sql: rename old_title -> title, drop old_flag, create `tags` table!
        (tmp_path / "migrations" / "0002_alter.sql").write_text(
            "ALTER TABLE tasks RENAME COLUMN old_title TO title;\n"
            "ALTER TABLE tasks DROP COLUMN old_flag;\n"
            "CREATE TABLE tags (id TEXT PRIMARY KEY, label TEXT NOT NULL);\n",
            encoding="utf-8",
        )
        pipeline.update_file(str(tmp_path), "migrations/0002_alter.sql")

        t1 = engine.get_d1_tables()
        assert [t["name"] for t in t1["tables"]] == ["tags", "tasks"]
        tags_t, tasks_t = t1["tables"]
        assert [c["name"] for c in tasks_t["columns"]] == ["id", "title"]
        assert tasks_t["columns"][1]["renamed_from"] == "old_title"
        assert len(tags_t["readers"]) == 1  # existing D1Query auto-linked to new `tags` table!
        assert t1["missing_tables"] == []  # `tags` is no longer missing!

        # 2. Edit 0002_alter.sql to introduce an unparseable statement -> marked unresolved!
        (tmp_path / "migrations" / "0002_alter.sql").write_text(
            "ALTER TABLE tasks RENAME COLUMN old_title TO title;\nALTER TABLE tasks MODIFY COLUMN title INTEGER;\n",
            encoding="utf-8",
        )
        # Also clear in-memory cache to verify the FalkorDB fallback path.
        pipeline._reconciled_worker_configs.clear()
        pipeline.update_file(str(tmp_path), "migrations/0002_alter.sql")

        t2 = engine.get_d1_tables()
        assert [t["name"] for t in t2["tables"]] == ["tasks"]
        assert t2["tables"][0]["sql_resolved"] is False
        assert len(t2["unresolved_migrations"]) == 1
        # Because migration replay is incomplete, `tags` MUST move to unverified_tables, never missing_tables!
        assert t2["missing_tables"] == []
        assert [u["table_name"] for u in t2["unverified_tables"]] == ["tags"]

        # 3. Delete 0002_alter.sql -> reverts cleanly back to 0001_init.sql schema!
        (tmp_path / "migrations" / "0002_alter.sql").unlink()
        pipeline.update_file(str(tmp_path), "migrations/0002_alter.sql")

        t3 = engine.get_d1_tables()
        assert [t["name"] for t in t3["tables"]] == ["tasks"]
        assert [c["name"] for c in t3["tables"][0]["columns"]] == ["id", "old_title", "old_flag"]
        assert t3["tables"][0]["sql_resolved"] is True
        assert t3["unresolved_migrations"] == []
        assert [m["table_name"] for m in t3["missing_tables"]] == ["tags"]
        assert t3["unverified_tables"] == []
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def _file_node_count(graph: GraphClient, rel_path: str) -> int:
    rows = graph.execute(
        "MATCH (n) WHERE n.file_path = $fp OR n.path = $fp RETURN count(n) AS n",
        {"fp": rel_path},
    ).records
    return int(rows[0]["n"]) if rows else 0


def test_failed_parse_on_update_keeps_old_nodes_and_incoming_edges_marked_stale(repo: Any) -> None:
    """When update_file hits a parse or read failure, the file's previous nodes and
    incoming edges stay intact and the file is reported in unparsed_files as stale."""
    from unittest.mock import patch

    root, graph, pipeline = repo
    before_incoming = _incoming(graph)
    before_nodes = _file_node_count(graph, "src/util.ts")
    assert before_nodes >= 2  # File + Function `helper`
    assert before_incoming["callers"] == [("src/api.ts::handler", "import")]
    assert before_incoming["tests"] >= 1
    assert "src/api.ts" in before_incoming["importers"]

    (root / "src" / "util.ts").write_text(_UTIL + "// broken edit\n", encoding="utf-8")
    with patch.object(
        pipeline.registry,
        "parse_file",
        side_effect=RuntimeError(f"parser crash at {(root / 'src' / 'util.ts').resolve()}"),
    ):
        upd = pipeline.update_file(str(root), "src/util.ts")

    # Old nodes and incoming edges remain completely untouched.
    assert _file_node_count(graph, "src/util.ts") == before_nodes
    assert _incoming(graph) == before_incoming
    assert upd.files_unparsed == 1
    assert upd.status == "failed"
    assert len(upd.unparsed_files) == 1
    entry = upd.unparsed_files[0]
    assert entry["path"] == "src/util.ts"
    assert entry["stale"] is True
    assert str(root.resolve()) not in entry["reason"]
    assert all(str(root.resolve()) not in err for err in upd.errors)


def test_failed_build_on_update_rolls_back_to_previous_nodes_and_edges(tmp_path: Path) -> None:
    """When _build_file_graph fails partway through update_file after deleting old nodes,
    half-built nodes are cleaned up and previous nodes + incoming edges are restored."""
    from unittest.mock import patch

    (tmp_path / "src" / "__tests__").mkdir(parents=True)
    (tmp_path / "src" / "util.ts").write_text(_UTIL, encoding="utf-8")
    (tmp_path / "src" / "api.ts").write_text(_API, encoding="utf-8")
    (tmp_path / "src" / "__tests__" / "util.test.ts").write_text(_TEST, encoding="utf-8")

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    # batch_size=1 forces BatchCollector to flush the File node before _build_function runs.
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default(), batch_size=1)
    try:
        pipeline.ingest_repo(str(tmp_path))
        before_incoming = _incoming(graph)
        before_nodes = _file_node_count(graph, "src/util.ts")
        assert before_nodes >= 2

        (tmp_path / "src" / "util.ts").write_text(
            "export function halfBuiltFn(x: number): number {\n  return x * 2;\n}\n",
            encoding="utf-8",
        )
        real_build_fn = pipeline._build_function

        def fail_new_fn(file_id, class_id, func, batch) -> None:
            if func.name == "halfBuiltFn":
                raise RuntimeError("mid-build failure")
            real_build_fn(file_id, class_id, func, batch)

        with patch.object(pipeline, "_build_function", side_effect=fail_new_fn):
            upd = pipeline.update_file(str(tmp_path), "src/util.ts")

        # Half-built node must be gone; previous `helper` + incoming edges must be restored.
        assert graph.execute("MATCH (f:Function {name: 'halfBuiltFn'}) RETURN count(f) AS n").records[0]["n"] == 0
        assert graph.execute("MATCH (f:Function {name: 'helper'}) RETURN count(f) AS n").records[0]["n"] == 1
        assert _file_node_count(graph, "src/util.ts") == before_nodes
        assert _incoming(graph) == before_incoming
        assert upd.files_unparsed == 1
        assert upd.nodes_created == 0
        assert upd.unparsed_files == [
            {"path": "src/util.ts", "reason": "RuntimeError: mid-build failure", "stale": True}
        ]
    finally:
        graph.drop()


def test_failed_build_on_full_ingest_leaves_no_partial_nodes(tmp_path: Path) -> None:
    """When _build_file_graph fails partway through ingest_repo (after flushing initial nodes),
    every partial node and in-memory map entry for that file is removed."""
    from unittest.mock import patch

    (tmp_path / "ok.ts").write_text("export function okFn() { return 1; }\n", encoding="utf-8")
    (tmp_path / "bad_build.ts").write_text(
        "export const C = 1;\nexport function badFn() { return C; }\n",
        encoding="utf-8",
    )

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"incr_{uuid.uuid4().hex[:8]}",
    )
    # batch_size=1 ensures File node is already committed to FalkorDB before _build_function fails.
    pipeline = IngestionPipeline(graph, ParserRegistry().build_default(), batch_size=1)
    try:
        real_build_fn = pipeline._build_function

        def fail_bad_file(file_id, class_id, func, batch) -> None:
            if func.file_path == "bad_build.ts":
                raise RuntimeError("mid-ingest build failure")
            real_build_fn(file_id, class_id, func, batch)

        with patch.object(pipeline, "_build_function", side_effect=fail_bad_file):
            res = pipeline.ingest_repo(str(tmp_path))

        assert res.status == "partial"
        assert res.files_processed == 1
        assert res.files_unparsed == 1
        assert res.unparsed_files == [{"path": "bad_build.ts", "reason": "RuntimeError: mid-ingest build failure"}]
        # Zero nodes for bad_build.ts in FalkorDB; ok.ts nodes present.
        assert _file_node_count(graph, "bad_build.ts") == 0
        assert _file_node_count(graph, "ok.ts") >= 2
        assert "bad_build.ts" not in pipeline._path_to_id
        assert "bad_build.ts" not in pipeline._file_entities
    finally:
        graph.drop()
