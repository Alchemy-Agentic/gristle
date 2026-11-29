"""Live-FalkorDB tests for call resolution that depends on Phase 2 ordering.

Call edges are written while Phase 2 runs, so a lookup that reads a map Phase 2
fills later (the inheritance map) silently finds nothing during a real ingest, yet
passes any test that asks after resolution has finished. These ingest a small repo
end to end and read the edges that were actually written. Skipped when no FalkorDB
is reachable (CI runs them in the `precision` job).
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
    reason="No live FalkorDB reachable; resolution-order test skipped (CI stays mock-only).",
)

FILES = {
    "src/base.ts": "export class Base {\n  greet(): string { return 'hi'; }\n}\n",
    "src/child.ts": (
        "import { Base } from './base';\n"
        "export class Child extends Base {\n  hello() { return this.greet(); }\n}\n"
        "export function getChild(): Child { return new Child(); }\n"
    ),
    "src/use.ts": "import { getChild } from './child';\nexport function viaFactory() { return getChild().greet(); }\n",
    "src/schema.py": (
        "class Schema:\n    def dump(self):\n        return 1\n\n"
        "class MySchema(Schema):\n    def run(self):\n        return self.dump()\n"
    ),
}


@pytest.fixture(scope="module")
def edges(tmp_path_factory: pytest.TempPathFactory) -> Any:
    root: Path = tmp_path_factory.mktemp("resolution")
    for rel, source in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(source, encoding="utf-8")
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"resolve_{uuid.uuid4().hex[:8]}",
    )
    try:
        IngestionPipeline(graph, ParserRegistry().build_default()).ingest_repo(str(root))
        rows = graph.execute(
            "MATCH (s:Function)-[c:CALLS]->(t:Function) RETURN s.qualified_name AS s, t.qualified_name AS t, c.resolution AS r"
        ).records
        yield {(r["s"], r["t"]): r["r"] for r in rows}
    finally:
        graph.drop()  # never leave test graphs in the shared instance


def test_python_self_call_resolves_through_the_base_class(edges: dict[tuple[str, str], str]) -> None:
    assert edges.get(("src/schema.py::MySchema.run", "src/schema.py::Schema.dump")) == "dotted"


def test_typescript_this_call_resolves_through_the_base_class(edges: dict[tuple[str, str], str]) -> None:
    assert edges.get(("src/child.ts::Child.hello", "src/base.ts::Base.greet")) == "dotted"


def test_call_on_a_call_result_resolves_through_the_return_type(edges: dict[tuple[str, str], str]) -> None:
    """getChild(): Child, and Child inherits greet() from Base."""
    assert edges.get(("src/use.ts::viaFactory", "src/base.ts::Base.greet")) == "return_type"
