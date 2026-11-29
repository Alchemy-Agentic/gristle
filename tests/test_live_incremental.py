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
