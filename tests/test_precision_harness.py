"""Tests for the precision harness's scoring and truth-set handling (evals/precision.py).

The harness's value is that its verdicts can be trusted, so the scoring rules are
tested here without a database. One test at the end runs the offline fixture end to
end and is skipped when no FalkorDB is reachable.
"""

from __future__ import annotations

import tomllib
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from git import Repo

if TYPE_CHECKING:
    from pathlib import Path

from evals import precision
from evals.precision import CheckResult, compare


class _Graph:
    """Stands in for GraphClient: returns canned rows for whatever is asked."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def execute(self, cypher: str, params: dict[str, Any] | None = None) -> Any:
        self.queries.append((cypher, params or {}))
        result = MagicMock()
        result.records = self.rows
        return result


class TestCompare:
    def test_exact_match_passes(self):
        r = compare("callers", "f", ["a", "b"], ["b", "a"])
        assert (r.status, r.blocks, r.correct, r.missing, r.extra) == ("pass", False, 2, [], [])

    def test_missing_and_extra_are_reported_separately(self):
        r = compare("callers", "f", ["a", "b"], ["b", "c"])
        assert (r.missing, r.extra, r.correct, r.expected, r.got) == (["a"], ["c"], 1, 2, 2)
        assert (r.status, r.blocks) == ("FAIL", True)

    def test_known_gap_fails_without_blocking(self):
        r = compare("callers", "f", ["a"], [], known_gap="dynamic dispatch")
        assert (r.status, r.blocks) == ("known gap", False)

    def test_known_gap_that_now_passes_blocks(self):
        """A fixed gap must be acknowledged in the truth set, or the fix can regress unseen."""
        r = compare("callers", "f", ["a"], ["a"], known_gap="was broken")
        assert (r.status, r.blocks) == ("STALE GAP", True)

    def test_duplicates_do_not_inflate_counts(self):
        r = compare("callers", "f", ["a"], ["a", "a"])
        assert (r.got, r.correct, r.status) == (1, 1, "pass")


class TestSummarize:
    def test_precision_and_recall_per_area(self):
        results = [
            compare("callers", "f", ["a", "b"], ["a", "x"]),  # 1 of 2 reported right, 1 of 2 found
            compare("callers", "g", ["c"], ["c"]),
            compare("routes", "h", [], []),
        ]
        areas = precision.summarize(results)
        assert areas["callers"]["checks"] == 2
        assert areas["callers"]["passed"] == 1
        assert areas["callers"]["precision"] == pytest.approx(2 / 3, abs=0.001)
        assert areas["callers"]["recall"] == pytest.approx(2 / 3, abs=0.001)
        # Nothing expected and nothing reported: no ratio to state.
        assert areas["routes"]["precision"] is None
        assert areas["routes"]["recall"] is None

    def test_render_lists_only_checks_that_did_not_pass(self):
        results = [
            compare("callers", "fine", ["a"], ["a"]),
            compare("callers", "broken", ["a"], ["b"]),
            compare("callers", "gap", ["a"], [], known_gap="why"),
        ]
        text = precision.render("demo", results)
        assert "[FAIL] callers: broken" in text
        assert "missing  a" in text
        assert "extra    b" in text
        assert "[known gap] callers: gap" in text
        assert "reason: why" in text
        assert "callers: fine" not in text


class TestRunChecks:
    def test_unknown_section_is_an_error(self):
        """A misspelled section must not pass by being skipped."""
        with pytest.raises(ValueError, match="calers"):
            precision.run_checks(_Graph([]), {"repo": {}, "calers": []})  # type: ignore[arg-type]

    def test_single_table_and_array_of_tables_are_both_accepted(self):
        graph = _Graph([{"name": "User"}])
        as_table = precision.run_checks(graph, {"models": {"expected": ["User"]}})  # type: ignore[arg-type]
        as_array = precision.run_checks(graph, {"models": [{"expected": ["User"]}]})  # type: ignore[arg-type]
        assert [r.status for r in as_table] == [r.status for r in as_array] == ["pass"]


class TestCheckCallers:
    def test_callers_in_test_files_are_left_out_by_default(self):
        graph = _Graph(
            [
                {"caller": "src/a.ts::f", "in_test": False},
                {"caller": "src/a.test.ts::helper", "in_test": True},
            ]
        )
        entry = {"target": "src/util.ts::g", "expected": ["src/a.ts::f"]}
        assert precision.check_callers(graph, entry)[0].status == "pass"  # type: ignore[arg-type]
        with_tests = precision.check_callers(graph, {**entry, "include_tests": True})[0]  # type: ignore[arg-type]
        assert with_tests.extra == ["src/a.test.ts::helper"]


class TestCheckRoutes:
    ROWS = [
        {"registered": "GET /tags", "served": "GET /tags", "auth": True},
        {"registered": "POST /users", "served": "POST /users", "auth": False},
    ]

    def test_detection_url_and_auth_are_scored_separately(self):
        entry = {
            "file": "src/routes.ts",
            "expected": [
                {"registered": "GET /tags", "route": "GET /api/tags", "auth": False},
                {"registered": "POST /users", "route": "POST /api/users", "auth": False},
            ],
            "path_known_gap": "mounts not followed",
        }
        found, paths, auth = precision.check_routes(_Graph(self.ROWS), entry)  # type: ignore[arg-type]
        assert (found.area, found.status) == ("routes", "pass")
        assert (paths.area, paths.status) == ("route paths", "known gap")
        assert paths.missing == ["GET /api/tags", "POST /api/users"]
        assert (auth.area, auth.status) == ("route auth", "FAIL")
        assert auth.extra == ["GET /tags [auth]"]

    def test_without_registered_routes_match_on_the_served_url(self):
        entry = {"file": "src/routes.ts", "expected": [{"route": "GET /tags", "auth": True}]}
        results = precision.check_routes(_Graph(self.ROWS), entry)  # type: ignore[arg-type]
        assert [r.area for r in results] == ["routes", "route auth"]
        assert results[0].extra == ["POST /users"]  # a route the truth set did not list
        assert results[1].status == "pass"

    def test_auth_is_not_scored_for_routes_that_were_not_found(self):
        entry = {"file": "src/routes.ts", "expected": [{"route": "GET /missing", "auth": True}]}
        results = precision.check_routes(_Graph([]), entry)  # type: ignore[arg-type]
        assert [r.area for r in results] == ["routes"]
        assert results[0].missing == ["GET /missing"]


class TestCheckDeadExports:
    def test_scored_over_the_listed_names_only(self, monkeypatch):
        engine = MagicMock()
        engine.detect_dead_exports.return_value = {
            "dead_exports": [{"name": "unusedExport"}, {"name": "liveButReported"}, {"name": "notInTruthSet"}]
        }
        monkeypatch.setattr("gristle.query.engine.QueryEngine", lambda graph: engine)
        entry = {"dead": ["unusedExport"], "live": ["liveButReported", "fine"]}
        result = precision.check_dead_exports(_Graph([]), entry)[0]  # type: ignore[arg-type]
        assert result.extra == ["liveButReported"]  # reported dead, known to be imported
        assert result.missing == []


class TestCheckCycles:
    def _run(self, monkeypatch, cycles, expected):
        engine = MagicMock()
        engine.detect_import_cycles.return_value = {"cycles": [{"files": c} for c in cycles]}
        monkeypatch.setattr("gristle.query.engine.QueryEngine", lambda graph: engine)
        return precision.check_cycles(_Graph([]), {"expected": expected})[0]  # type: ignore[arg-type]

    def test_a_cycle_reads_the_same_from_any_start(self, monkeypatch):
        result = self._run(monkeypatch, [["b", "c", "a", "b"]], ["a -> b -> c"])
        assert (result.missing, result.extra) == ([], [])

    def test_the_same_files_in_another_order_are_another_cycle(self, monkeypatch):
        result = self._run(monkeypatch, [["a", "c", "b", "a"]], ["a -> b -> c"])
        assert (result.missing, result.extra) == (["a -> b -> c"], ["a -> c -> b"])

    def test_a_cycle_reported_twice_is_an_extra(self, monkeypatch):
        result = self._run(monkeypatch, [["a", "b", "a"], ["b", "a", "b"]], ["a -> b"])
        assert result.extra == ["a -> b (reported again)"]


class TestTruthSets:
    """Static checks on the shipped truth sets; these run in CI without a database."""

    PATHS = sorted(precision.TRUTH_DIR.glob("*.toml"))

    def test_there_are_truth_sets(self):
        assert self.PATHS

    @pytest.mark.parametrize("path", PATHS, ids=lambda p: p.stem)
    def test_parses_and_uses_only_known_sections(self, path):
        truth = tomllib.loads(path.read_text(encoding="utf-8"))
        assert set(truth) - {"repo"} <= set(precision.CHECKS)
        repo = truth["repo"]
        assert ("path" in repo) != ("url" in repo), "a truth set names a local path or a pinned URL, not both"
        if "url" in repo:
            assert len(repo["commit"]) == 40, "a remote truth set must pin a full commit SHA"
        else:
            assert (path.parent / repo["path"]).is_dir()

    @pytest.mark.parametrize("path", PATHS, ids=lambda p: p.stem)
    def test_every_known_gap_states_a_reason(self, path):
        truth = tomllib.loads(path.read_text(encoding="utf-8"))
        for section, entries in truth.items():
            if section == "repo":
                continue
            for entry in entries if isinstance(entries, list) else [entries]:
                for key in ("known_gap", "path_known_gap", "auth_known_gap"):
                    if key in entry:
                        assert len(entry[key]) > 20, f"{path.name} [{section}] {key} needs a real reason"


class TestResolveRepo:
    """Pinned clones, against a local repository standing in for the remote."""

    @pytest.fixture
    def remote(self, tmp_path: Path) -> tuple[str, str]:
        src = tmp_path / "remote"
        repo = Repo.init(src, initial_branch="main")
        with repo.config_writer() as cfg:
            cfg.set_value("user", "name", "Test")
            cfg.set_value("user", "email", "test@example.invalid")
            cfg.set_value("uploadpack", "allowReachableSHA1InWant", "true")
        (src / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        repo.index.add(["a.ts"])
        sha = repo.index.commit("one").hexsha
        repo.close()
        return src.as_uri(), sha

    def test_clones_at_the_pinned_commit(self, remote, tmp_path):
        url, sha = remote
        target = precision.resolve_repo(tmp_path / "x.toml", {"url": url, "commit": sha}, tmp_path / "cache")
        assert (target / "a.ts").is_file()

    def test_a_checkout_left_by_a_failed_fetch_is_fetched_again(self, remote, tmp_path):
        """`git init` runs before the fetch, so a failed fetch leaves a `.git` with no
        commit. That must not count as a finished clone."""
        url, sha = remote
        cache = tmp_path / "cache"
        Repo.init(cache / f"x-{sha[:12]}").close()
        target = precision.resolve_repo(tmp_path / "x.toml", {"url": url, "commit": sha}, cache)
        assert (target / "a.ts").is_file()

    def test_a_branch_name_is_refused(self, remote, tmp_path):
        url, _sha = remote
        with pytest.raises(ValueError, match="40-character"):
            precision.resolve_repo(tmp_path / "x.toml", {"url": url, "commit": "main"}, tmp_path / "cache")


def test_dependency_lookups_are_off_during_ingest(monkeypatch, tmp_path):
    """The settings object reads the environment once, at import, so the harness must
    switch lookups off on the object itself, and put the value back afterward."""
    from gristle.config import settings
    from gristle.graph import client
    from gristle.ingestion import pipeline

    seen: list[bool] = []
    monkeypatch.setattr(settings, "dependency_check_enabled", True)
    monkeypatch.setattr(client, "GraphClient", lambda **_: MagicMock())
    monkeypatch.setattr(
        pipeline.IngestionPipeline, "ingest_repo", lambda self, _path: seen.append(settings.dependency_check_enabled)
    )
    monkeypatch.setattr(precision, "run_checks", lambda graph, truth: [])
    (tmp_path / "repo").mkdir()
    truth = tmp_path / "t.toml"
    truth.write_text('[repo]\npath = "repo"\n', encoding="utf-8")

    precision.evaluate(truth)

    assert seen == [False]
    assert settings.dependency_check_enabled is True


@pytest.mark.skipif(not precision.falkordb_reachable(), reason="No live FalkorDB reachable.")
def test_offline_fixture_has_no_blocking_checks():
    results = precision.evaluate(precision.TRUTH_DIR / "hono-fixture.toml")
    blocking = [f"[{r.status}] {r.area}: {r.name}" for r in results if r.blocks]
    assert blocking == []
    assert len(results) > 20
    assert isinstance(results[0], CheckResult)
