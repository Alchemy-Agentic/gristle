"""Tests for code quality analysis — dead exports, cycles, public API."""

from __future__ import annotations

from unittest.mock import MagicMock

from gristle.query.engine import QueryEngine

# ======================================================================
# Dead Export Detection
# ======================================================================


class TestDeadExportDetection:
    """The mock answers the two queries with raw rows; liveness is decided by the engine."""

    @staticmethod
    def _make_engine(
        exports: list[tuple[str, str]],  # (file, name), none of them entry points
        imports: list[tuple[str, str, list[str] | None, list[str]]],  # (importer, target, names, reexports)
    ) -> QueryEngine:
        export_rows = [{"qualified_name": f"{f}::{n}", "name": n, "file": f, "type": "Function"} for f, n in exports]
        import_rows = [
            {"importer": i, "target": t, "names": names, "reexports": passed} for i, t, names, passed in imports
        ]

        def execute(query: str, *args: object, **kwargs: object) -> MagicMock:
            result = MagicMock()
            result.records = import_rows if "IMPORTS" in query else export_rows
            return result

        mock_graph = MagicMock()
        mock_graph.repo_id = "test"
        mock_graph.execute.side_effect = execute
        return QueryEngine(mock_graph)

    @staticmethod
    def _dead(engine: QueryEngine) -> set[str]:
        return {e["name"] for e in engine.detect_dead_exports()["dead_exports"]}

    def test_exported_but_never_imported(self):
        engine = self._make_engine([("src/utils.ts", "unused")], [])
        assert self._dead(engine) == {"unused"}

    def test_imported_by_name(self):
        engine = self._make_engine(
            [("src/utils.ts", "used"), ("src/utils.ts", "unused")],
            [("src/app.ts", "src/utils.ts", ["used"], [])],
        )
        assert self._dead(engine) == {"unused"}

    def test_edge_without_names_keeps_every_export(self):
        """An edge the watcher wrote carries no names: never over-report."""
        engine = self._make_engine(
            [("src/utils.ts", "a"), ("src/utils.ts", "b")],
            [("src/app.ts", "src/utils.ts", None, [])],
        )
        assert self._dead(engine) == set()

    def test_namespace_import_uses_every_export(self):
        engine = self._make_engine(
            [("src/format.ts", "shout"), ("src/format.ts", "whisper")],
            [("src/app.ts", "src/format.ts", ["*"], [])],
        )
        assert self._dead(engine) == set()

    def test_star_barrel_is_followed_to_the_importers_names(self):
        """`export * from './useThings'` in hooks/index.ts; app imports useThing from the barrel."""
        engine = self._make_engine(
            [("src/hooks/useThings.ts", "useThing"), ("src/hooks/useThings.ts", "useOrphan")],
            [
                ("src/hooks/index.ts", "src/hooks/useThings.ts", ["*"], ["*"]),
                ("src/app.ts", "src/hooks/index.ts", ["useThing"], []),
            ],
        )
        assert self._dead(engine) == {"useOrphan"}

    def test_chain_of_star_barrels(self):
        engine = self._make_engine(
            [("src/hooks/useThings.ts", "useThing"), ("src/hooks/useThings.ts", "useOrphan")],
            [
                ("src/hooks/index.ts", "src/hooks/useThings.ts", ["*"], ["*"]),
                ("src/lib/index.ts", "src/hooks/index.ts", ["*"], ["*"]),
                ("src/app.ts", "src/lib/index.ts", ["useThing"], []),
            ],
        )
        assert self._dead(engine) == {"useOrphan"}

    def test_namespace_import_of_a_barrel_uses_everything_behind_it(self):
        engine = self._make_engine(
            [("src/hooks/useThings.ts", "useThing")],
            [
                ("src/hooks/index.ts", "src/hooks/useThings.ts", ["*"], ["*"]),
                ("src/app.ts", "src/hooks/index.ts", ["*"], []),
            ],
        )
        assert self._dead(engine) == set()

    def test_barrel_cycle_terminates(self):
        engine = self._make_engine(
            [("src/a/x.ts", "thing")],
            [
                ("src/a/index.ts", "src/a/x.ts", ["*"], ["*"]),
                ("src/b/index.ts", "src/a/index.ts", ["*"], ["*"]),
                ("src/a/index.ts", "src/b/index.ts", ["*"], ["*"]),
            ],
        )
        assert self._dead(engine) == {"thing"}

    def test_named_reexport_still_counts_as_a_use(self):
        """`export { used } from './utils'`: the barrel names it, so it stays live (a floor)."""
        engine = self._make_engine(
            [("src/utils.ts", "used")],
            [("src/index.ts", "src/utils.ts", ["used"], ["used"])],
        )
        assert self._dead(engine) == set()


# ======================================================================
# Import Cycle Detection
# ======================================================================


class TestImportCycleDetection:
    def _make_engine(self, import_pairs: list[tuple[str, str]]):
        """Create a QueryEngine with mock cyclic IMPORTS edges."""
        mock_graph = MagicMock()
        mock_graph.repo_id = "test"

        # Build cycle paths manually for testing
        # In real graph, Cypher does this traversal
        result_records = []

        # Simple 2-file cycle: a->b->a
        if ("a.ts", "b.ts") in import_pairs and ("b.ts", "a.ts") in import_pairs:
            result_records.append(
                {
                    "cycle_files": ["a.ts", "b.ts", "a.ts"],
                    "cycle_length": 2,
                }
            )

        # 3-file cycle: a->b->c->a
        if ("a.ts", "b.ts") in import_pairs and ("b.ts", "c.ts") in import_pairs and ("c.ts", "a.ts") in import_pairs:
            result_records.append(
                {
                    "cycle_files": ["a.ts", "b.ts", "c.ts", "a.ts"],
                    "cycle_length": 3,
                }
            )

        result = MagicMock()
        result.records = result_records
        mock_graph.execute.return_value = result
        return QueryEngine(mock_graph)

    def test_simple_two_file_cycle(self):
        """a->b->a should be detected."""
        engine = self._make_engine(
            [
                ("a.ts", "b.ts"),
                ("b.ts", "a.ts"),
            ]
        )
        result = engine.detect_import_cycles()
        assert result["total"] == 1
        assert result["cycles"][0]["length"] == 2
        assert "a.ts" in result["cycles"][0]["files"]
        assert "b.ts" in result["cycles"][0]["files"]

    def test_three_file_cycle(self):
        """a->b->c->a should be detected."""
        engine = self._make_engine(
            [
                ("a.ts", "b.ts"),
                ("b.ts", "c.ts"),
                ("c.ts", "a.ts"),
            ]
        )
        result = engine.detect_import_cycles()
        assert result["total"] >= 1
        # Find the length-3 cycle
        cycle_3 = [c for c in result["cycles"] if c["length"] == 3]
        assert len(cycle_3) >= 1

    def test_no_cycles(self):
        """Linear imports should not produce cycles."""
        engine = self._make_engine([])
        result = engine.detect_import_cycles()
        assert result["total"] == 0
        assert result["cycles"] == []

    def test_by_length_grouping(self):
        """Cycles should be grouped by length."""
        engine = self._make_engine(
            [
                ("a.ts", "b.ts"),
                ("b.ts", "a.ts"),
            ]
        )
        result = engine.detect_import_cycles()
        assert 2 in result["by_length"]
        assert result["by_length"][2] == 1


# ======================================================================
# Public API Surface Mapping
# ======================================================================


class TestPublicApiMapping:
    def _make_engine(
        self,
        exports: list[tuple[str, str, str, str, bool, bool]],
        # (file, qn, name, type, has_docs, is_test_file)
    ):
        """Create a QueryEngine with mock public API exports."""
        mock_graph = MagicMock()
        mock_graph.repo_id = "test"

        result_records = []
        for file_path, qn, name, entity_type, has_docs, is_test_file in exports:
            # Filter based on rules
            if is_test_file:
                continue
            if "__" in file_path or "/internal/" in file_path or "/_" in file_path:
                continue  # Excluded by default

            result_records.append(
                {
                    "qualified_name": qn,
                    "name": name,
                    "file": file_path,
                    "type": entity_type,
                    "docstring": "docs here" if has_docs else None,
                }
            )

        result = MagicMock()
        result.records = result_records
        mock_graph.execute.return_value = result
        return QueryEngine(mock_graph)

    def test_basic_public_api(self):
        """Public exports from regular files should be returned."""
        engine = self._make_engine(
            [
                ("src/api.ts", "src/api.ts::getUser", "getUser", "Function", True, False),
                ("src/models.ts", "src/models.ts::User", "User", "Class", True, False),
            ]
        )
        result = engine.get_public_api()
        assert result["total"] == 2
        assert result["by_type"]["Function"] == 1
        assert result["by_type"]["Class"] == 1

    def test_excludes_test_files(self):
        """Entities in test files should be excluded."""
        engine = self._make_engine(
            [
                ("src/api.ts", "src/api.ts::getUser", "getUser", "Function", True, False),
                ("src/api.test.ts", "src/api.test.ts::testHelper", "testHelper", "Function", False, True),
            ]
        )
        result = engine.get_public_api()
        assert result["total"] == 1
        assert result["entities"][0]["name"] == "getUser"

    def test_excludes_internal_paths(self):
        """Entities in internal paths should be excluded."""
        engine = self._make_engine(
            [
                ("src/api.ts", "src/api.ts::getUser", "getUser", "Function", True, False),
                (
                    "src/internal/helper.ts",
                    "src/internal/helper.ts::internalFn",
                    "internalFn",
                    "Function",
                    False,
                    False,
                ),
                ("src/__private/util.ts", "src/__private/util.ts::privateFn", "privateFn", "Function", False, False),
            ]
        )
        result = engine.get_public_api()
        # internal/helper.ts and __private/util.ts should be filtered
        assert result["total"] == 1
        assert result["entities"][0]["name"] == "getUser"

    def test_documentation_percentage(self):
        """Should calculate documentation percentage correctly."""
        engine = self._make_engine(
            [
                ("src/api.ts", "src/api.ts::documented", "documented", "Function", True, False),
                ("src/api.ts", "src/api.ts::undocumented", "undocumented", "Function", False, False),
            ]
        )
        result = engine.get_public_api()
        assert result["total"] == 2
        assert result["documented_count"] == 1
        assert result["doc_percentage"] == 50

    def test_by_file_grouping(self):
        """Should group counts by file."""
        engine = self._make_engine(
            [
                ("src/api.ts", "src/api.ts::fn1", "fn1", "Function", True, False),
                ("src/api.ts", "src/api.ts::fn2", "fn2", "Function", True, False),
                ("src/models.ts", "src/models.ts::User", "User", "Class", True, False),
            ]
        )
        result = engine.get_public_api()
        assert result["by_file"]["src/api.ts"] == 2
        assert result["by_file"]["src/models.ts"] == 1

    def test_empty_api(self):
        """Empty result should not crash."""
        engine = self._make_engine([])
        result = engine.get_public_api()
        assert result["total"] == 0
        assert result["doc_percentage"] == 0
