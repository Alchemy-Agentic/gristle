"""Precision harness: ingest a repository and score the graph against a hand-verified truth set.

WHY THIS EXISTS
---------------
The unit suite runs against a mock graph and the live smoke test only asserts that
queries execute. Neither asks whether an answer is *right*. An assessment on a real
application found one in six call edges false, a fifth of the routes missed, and
nearly every route flagged unauthenticated, all under a green suite. This harness
makes "is it right" a number that is measured on every change.

A truth set is a TOML file of facts a person established by reading the code: who
calls a function, which routes a file registers and whether each is behind auth,
which exports are dead. The harness ingests the repository into a throwaway graph,
asks Gristle the same questions, and reports for each check what was missing and
what was extra.

Usage::

    python -m evals.precision                      # every truth set in evals/truth/
    python -m evals.precision path/to/truth.toml   # one truth set (may live outside the repo)
    python -m evals.precision --json report.json

Needs a reachable FalkorDB (``GRISTLE_FALKORDB_HOST`` / ``GRISTLE_FALKORDB_PORT``).
Exit status: 0 when every check passed or is a recorded known gap, 1 otherwise, 2 when
FalkorDB is unreachable. See evals/README.md for the truth-set format.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tomllib
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from gristle.graph.client import GraphClient

TRUTH_DIR = Path(__file__).parent / "truth"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "gristle-evals"


@dataclass
class CheckResult:
    """One truth-set check: what was expected, what the graph said, and the difference."""

    area: str
    name: str
    expected: int
    got: int
    correct: int
    missing: list[str] = field(default_factory=list)  # expected, absent from the graph (recall)
    extra: list[str] = field(default_factory=list)  # in the graph, not expected (precision)
    known_gap: str | None = None

    @property
    def passed(self) -> bool:
        return not self.missing and not self.extra

    @property
    def status(self) -> str:
        """``pass``; ``FAIL``; ``known gap`` (fails, and the truth set says why); or
        ``STALE GAP`` (marked as a known gap but now passes: the marker must go, so
        the improvement is locked in rather than silently reversible)."""
        if self.known_gap is None:
            return "pass" if self.passed else "FAIL"
        return "STALE GAP" if self.passed else "known gap"

    @property
    def blocks(self) -> bool:
        return self.status in ("FAIL", "STALE GAP")


def compare(
    area: str, name: str, expected: Iterable[str], got: Iterable[str], known_gap: str | None = None
) -> CheckResult:
    """Score a set-valued answer against its expected set."""
    want, have = set(expected), set(got)
    return CheckResult(
        area=area,
        name=name,
        expected=len(want),
        got=len(have),
        correct=len(want & have),
        missing=sorted(want - have),
        extra=sorted(have - want),
        known_gap=known_gap,
    )


# ----------------------------------------------------------------------
# Checks. Each takes the graph and one truth-set entry and returns CheckResults.
# ----------------------------------------------------------------------


def _rows(graph: GraphClient, cypher: str, **params: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = graph.execute(cypher, params).records
    return records


def check_callers(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Direct callers of one function, by qualified name. Callers in test files are
    left out unless the entry sets ``include_tests``."""
    rows = _rows(
        graph,
        "MATCH (s:Function)-[:CALLS]->(t:Function {qualified_name: $target}) "
        "MATCH (s)-[:DEFINED_IN]->(f:File) "
        "RETURN DISTINCT s.qualified_name AS caller, coalesce(f.is_test_file, false) AS in_test",
        target=entry["target"],
    )
    got = [r["caller"] for r in rows if entry.get("include_tests") or not r["in_test"]]
    return [compare("callers", entry["target"], entry["expected"], got, entry.get("known_gap"))]


def check_routes(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Routes registered in one file. Up to three results, so that a missed route, a
    wrong URL, and a wrong auth flag are each counted on their own:

    - ``routes``: was each route found. Matched on ``registered`` (``METHOD path`` as
      written at the registration) when the truth set gives it, else on ``route``.
    - ``route paths``: for routes matched on ``registered``, is the served URL
      (``full_path``, with the prefixes of the routers it is mounted on) right.
    - ``route auth``: for routes found, does ``has_auth`` match.
    """
    rows = _rows(
        graph,
        "MATCH (r:Route {file_path: $file}) "
        "RETURN r.method + ' ' + r.path AS registered, "
        "r.method + ' ' + coalesce(r.full_path, r.path) AS served, coalesce(r.has_auth, false) AS auth",
        file=entry["file"],
    )
    items = entry["expected"]
    by_registration = any("registered" in item for item in items)
    key = "registered" if by_registration else "served"
    expected = {item.get("registered", item["route"]) if by_registration else item["route"]: item for item in items}
    found = {r[key]: r for r in rows}
    results = [compare("routes", entry["file"], expected, found, entry.get("known_gap"))]

    shared = sorted(set(expected) & set(found))
    if shared and by_registration:
        results.append(
            compare(
                "route paths",
                entry["file"],
                [expected[k]["route"] for k in shared],
                [found[k]["served"] for k in shared],
                entry.get("path_known_gap"),
            )
        )
    if shared:

        def label(route: str, auth: bool) -> str:
            return f"{route} [{'auth' if auth else 'open'}]"

        results.append(
            compare(
                "route auth",
                entry["file"],
                [label(k, bool(expected[k]["auth"])) for k in shared],
                [label(k, bool(found[k]["auth"])) for k in shared],
                entry.get("auth_known_gap"),
            )
        )
    return results


def check_unauthenticated(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set ``gristle_unauthenticated_routes`` should report for the repository."""
    from gristle.query.engine import QueryEngine

    flagged = QueryEngine(graph).detect_unauthenticated_routes()["unauthenticated_routes"]
    got = [f"{r['method']} {r.get('full_path') or r['path']}" for r in flagged]
    return [compare("unauthenticated", "repository", entry["expected"], got, entry.get("known_gap"))]


def check_dead_exports(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Named exports that must be reported dead, and named exports that must not be.

    Scored over the names listed, not the whole report. ``detect_dead_exports`` returns
    a capped list, so on a repository with more dead exports than the cap a
    ``dead`` name can be cut; keep such truth sets to small repositories."""
    from gristle.query.engine import QueryEngine

    reported = {item["name"] for item in QueryEngine(graph).detect_dead_exports().get("dead_exports", [])}
    dead, live = set(entry.get("dead", [])), set(entry.get("live", []))
    listed = dead | live
    return [compare("dead exports", "repository", dead, reported & listed, entry.get("known_gap"))]


def _cycle_key(files: list[str]) -> str:
    """A cycle in import order, starting from its smallest path so it reads the same
    from any start: ``a -> b -> c`` for a→b→c→a. Order matters: a→c→b→a is a
    different cycle over the same files."""
    ring = files[:-1] if len(files) > 1 and files[0] == files[-1] else files
    start = ring.index(min(ring))
    return " -> ".join(ring[start:] + ring[:start])


def check_cycles(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of import cycles, each written as :func:`_cycle_key` writes it.
    A cycle reported more than once also counts as an extra answer."""
    from gristle.query.engine import QueryEngine

    found = QueryEngine(graph).detect_import_cycles().get("cycles", [])
    got: list[str] = []
    for cycle in found:
        key = _cycle_key(cycle["files"])
        got.append(f"{key} (reported again)" if key in got else key)
    return [compare("cycles", "repository", entry["expected"], got, entry.get("known_gap"))]


def check_tests_for(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Test files linked to one function through TESTS_FUNCTION edges."""
    rows = _rows(
        graph,
        "MATCH (t)-[:TESTS_FUNCTION]->(f:Function {qualified_name: $target}) RETURN DISTINCT t.file_path AS file",
        target=entry["target"],
    )
    return [
        compare("tests", entry["target"], entry["expected_files"], [r["file"] for r in rows], entry.get("known_gap"))
    ]


def check_test_files(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Which of the listed files are classified as test files."""
    listed = [*entry.get("test", []), *entry.get("not_test", [])]
    rows = _rows(
        graph, "MATCH (f:File) WHERE f.path IN $paths AND f.is_test_file = true RETURN f.path AS p", paths=listed
    )
    return [
        compare("test files", "classification", entry.get("test", []), [r["p"] for r in rows], entry.get("known_gap"))
    ]


def check_imports(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Repository files one file imports (File-[:IMPORTS]->File), after alias, barrel,
    and workspace resolution."""
    rows = _rows(graph, "MATCH (:File {path: $file})-[:IMPORTS]->(t:File) RETURN t.path AS p", file=entry["file"])
    return [compare("imports", entry["file"], entry["expected"], [r["p"] for r in rows], entry.get("known_gap"))]


def check_security(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of security findings for the repository, as ``file: finding``."""
    from gristle.query.engine import QueryEngine

    found = QueryEngine(graph).detect_security_issues().get("findings", [])
    got = [f"{item['file']}: {tag}" for item in found for tag in item["findings"]]
    return [compare("security", "repository", entry["expected"], got, entry.get("known_gap"))]


def check_models(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of data models (tables) extracted from the repository."""
    rows = _rows(graph, "MATCH (m:Model) RETURN DISTINCT m.name AS name")
    return [compare("models", "repository", entry["expected"], [r["name"] for r in rows], entry.get("known_gap"))]


def check_dependencies(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """Declared and lockfile-resolved versions of the listed dependencies."""
    names = [item["name"] for item in entry["expected"]]
    rows = _rows(
        graph,
        "MATCH (d:Dependency) WHERE d.name IN $names "
        "RETURN d.name AS name, coalesce(d.version, '') AS declared, coalesce(d.resolved_version, '') AS resolved",
        names=names,
    )

    def label(name: str, declared: str, resolved: str) -> str:
        return f"{name} declared={declared or '-'} resolved={resolved or '-'}"

    expected = [label(i["name"], i.get("declared", ""), i.get("resolved", "")) for i in entry["expected"]]
    got = [label(r["name"], r["declared"], r["resolved"]) for r in rows]
    return [compare("dependencies", "versions", expected, got, entry.get("known_gap"))]


def check_platforms(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(Repository)-[:RUNS_ON]->(Platform)`` facts for the repository."""
    rows = _rows(
        graph,
        "MATCH (:Repository)-[:RUNS_ON]->(p:Platform) "
        "RETURN p.kind AS kind, p.scope AS scope, coalesce(p.config, '') AS config",
    )

    def label(kind: str, scope: str, config: str) -> str:
        return f"{kind} @ {scope} (config={config or '-'})"

    expected = [label(i["kind"], i["scope"], i.get("config", "")) for i in entry["expected"]]
    got = [label(r["kind"], r["scope"], r["config"]) for r in rows]
    return [compare("platforms", "repository", expected, got, entry.get("known_gap"))]


def check_worker_configs(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig)`` facts."""
    rows = _rows(
        graph,
        "MATCH (:Repository)-[:HAS_WORKER_CONFIG]->(w:WorkerConfig) "
        "RETURN w.file_path AS file_path, w.scope AS scope, coalesce(w.name, '') AS name, "
        "coalesce(w.main, '') AS main, coalesce(w.compatibility_date, '') AS compatibility_date, "
        "coalesce(w.routes, []) AS routes, coalesce(w.custom_domains, []) AS custom_domains, "
        "coalesce(w.crons, []) AS crons, coalesce(w.var_names, []) AS var_names",
    )

    def label(item: dict[str, Any]) -> str:
        routes = ",".join(sorted(item.get("routes") or [])) or "-"
        domains = ",".join(sorted(item.get("custom_domains") or [])) or "-"
        crons = ",".join(sorted(item.get("crons") or [])) or "-"
        var_names = ",".join(sorted(item.get("var_names") or [])) or "-"
        return (
            f"{item['file_path']} scope={item['scope']} name={item.get('name') or '-'} "
            f"main={item.get('main') or '-'} compat={item.get('compatibility_date') or '-'} "
            f"routes=[{routes}] domains=[{domains}] crons=[{crons}] vars=[{var_names}]"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("worker configs", "repository", expected, got, entry.get("known_gap"))]


def check_bindings(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:DECLARES_BINDING]->(Binding)`` facts."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:DECLARES_BINDING]->(b:Binding) "
        "RETURN b.file_path AS file_path, coalesce(b.env, '') AS env, b.kind AS kind, "
        "b.name AS name, coalesce(b.resource, '') AS resource, "
        "coalesce(b.has_value, false) AS has_value, coalesce(b.looks_secret, false) AS looks_secret",
    )

    def label(item: dict[str, Any]) -> str:
        env = item.get("env") or "default"
        base = f"{item['file_path']} [{env}] {item['kind']}:{item['name']} resource={item.get('resource') or '-'}"
        if item["kind"] == "var":
            return f"{base} has_value={bool(item.get('has_value'))} looks_secret={bool(item.get('looks_secret'))}"
        return base

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("bindings", "repository", expected, got, entry.get("known_gap"))]


def check_binding_uses(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(Function|File)-[:USES_BINDING]->(Binding)`` edges."""
    rows = _rows(
        graph,
        "MATCH (u)-[:USES_BINDING]->(b:Binding) "
        "RETURN coalesce(u.qualified_name, u.path) AS caller, b.scope AS scope, "
        "b.name AS binding, coalesce(b.in_wrangler, true) AS in_wrangler, "
        "coalesce(b.in_env_interface, false) AS in_env_interface",
    )

    def label(item: dict[str, Any]) -> str:
        return (
            f"{item['caller']} -> {item['scope']}:{item['binding']} "
            f"(wrangler={bool(item.get('in_wrangler', True))}, "
            f"env={bool(item.get('in_env_interface', False))})"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("binding uses", "repository", expected, got, entry.get("known_gap"))]


def check_binding_audit(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact reconciliation state of every Worker ``Binding`` node across wrangler, Env, and code."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[r]->(b:Binding) "
        "WHERE type(r) IN ['DECLARES_BINDING', 'REFERENCES_BINDING'] "
        "RETURN b.scope AS scope, b.name AS name, b.kind AS kind, "
        "coalesce(b.in_wrangler, true) AS in_wrangler, "
        "coalesce(b.in_env_interface, false) AS in_env_interface, "
        "coalesce(b.env_type, '') AS env_type, "
        "coalesce(b.used_by_count, 0) AS used_by_count",
    )

    def label(item: dict[str, Any]) -> str:
        return (
            f"{item['scope']}:{item['name']} kind={item['kind']} "
            f"wrangler={bool(item.get('in_wrangler', True))} "
            f"env={bool(item.get('in_env_interface', False))} "
            f"type={item.get('env_type') or '-'} "
            f"uses={int(item.get('used_by_count', 0))}"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("binding audit", "repository", expected, got, entry.get("known_gap"))]


def check_worker_entry_points(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_ENTRY_POINT]->(WorkerEntryPoint)`` facts."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_ENTRY_POINT]->(e:WorkerEntryPoint) "
        "OPTIONAL MATCH (e)-[:HANDLES]->(f:Function) "
        "RETURN e.scope AS scope, e.file_path AS file_path, e.kind AS kind, "
        "e.handler_name AS handler_name, e.handler_style AS handler_style, "
        "coalesce(f.qualified_name, '') AS function, "
        "coalesce(e.crons, []) AS crons, coalesce(e.queues, []) AS queues, "
        "coalesce(e.has_error_handling, false) AS has_error_handling, "
        "coalesce(e.swallows_errors, false) AS swallows_errors, "
        "coalesce(e.uses_wait_until, false) AS uses_wait_until",
    )

    def label(item: dict[str, Any]) -> str:
        crons = ",".join(sorted(item.get("crons") or [])) or "-"
        queues = ",".join(sorted(item.get("queues") or [])) or "-"
        return (
            f"{item['scope']} {item['kind']}:{item['handler_name']} ({item['handler_style']}) "
            f"fn={item.get('function') or '-'} crons=[{crons}] queues=[{queues}] "
            f"try={bool(item.get('has_error_handling'))} "
            f"swallows={bool(item.get('swallows_errors'))} "
            f"waitUntil={bool(item.get('uses_wait_until'))}"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("worker entries", "repository", expected, got, entry.get("known_gap"))]


def check_worker_secrets(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_SECRET]->(WorkerSecret)`` facts (names only)."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_SECRET]->(s:WorkerSecret) "
        "RETURN s.scope AS scope, s.name AS name, "
        "coalesce(s.in_env_interface, false) AS in_env_interface, "
        "coalesce(s.in_dev_vars_template, false) AS in_dev_vars_template, "
        "coalesce(s.in_secrets_store, false) AS in_secrets_store, "
        "coalesce(s.in_wrangler_vars, false) AS in_wrangler_vars, "
        "coalesce(s.referenced_by_count, 0) AS referenced_by_count",
    )

    def label(item: dict[str, Any]) -> str:
        return (
            f"{item['scope']}:{item['name']} "
            f"env={bool(item.get('in_env_interface'))} "
            f"tpl={bool(item.get('in_dev_vars_template'))} "
            f"store={bool(item.get('in_secrets_store'))} "
            f"vars={bool(item.get('in_wrangler_vars'))} "
            f"refs={int(item.get('referenced_by_count', 0))}"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("worker secrets", "repository", expected, got, entry.get("known_gap"))]


def check_durable_objects(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_DURABLE_OBJECT]->(DurableObject)`` facts."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_DURABLE_OBJECT]->(d:DurableObject) "
        "RETURN d.scope AS scope, d.class_name AS class_name, "
        "coalesce(d.is_external, false) AS is_external, "
        "coalesce(d.binding_names, []) AS bindings, "
        "coalesce(d.in_code, false) AS in_code, "
        "coalesce(d.exported_from_main, false) AS exported_from_main, "
        "coalesce(d.extends_durable_object, false) AS extends_durable_object, "
        "coalesce(d.migration_status, 'unmigrated') AS migration_status, "
        "coalesce(d.storage_backend, '') AS storage_backend, "
        "coalesce(d.renamed_from, '') AS renamed_from, "
        "coalesce(d.renamed_to, '') AS renamed_to",
    )

    def label(item: dict[str, Any]) -> str:
        bindings = ",".join(sorted(item.get("bindings") or [])) or "-"
        return (
            f"{item['scope']}:{item['class_name']} "
            f"ext={bool(item.get('is_external'))} bindings=[{bindings}] "
            f"code={bool(item.get('in_code'))} main={bool(item.get('exported_from_main'))} "
            f"do_base={bool(item.get('extends_durable_object'))} "
            f"status={item.get('migration_status') or 'unmigrated'} "
            f"storage={item.get('storage_backend') or '-'} "
            f"from={item.get('renamed_from') or '-'} to={item.get('renamed_to') or '-'}"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("durable objects", "repository", expected, got, entry.get("known_gap"))]


def check_do_migrations(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_DO_MIGRATION]->(DurableObjectMigration)`` facts."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_DO_MIGRATION]->(m:DurableObjectMigration) "
        "RETURN m.scope AS scope, coalesce(m.order, 0) AS order, coalesce(m.tag, '') AS tag, "
        "coalesce(m.new_classes, []) AS new_classes, "
        "coalesce(m.new_sqlite_classes, []) AS new_sqlite_classes, "
        "coalesce(m.renamed_classes, []) AS renamed_classes, "
        "coalesce(m.deleted_classes, []) AS deleted_classes",
    )

    def label(item: dict[str, Any]) -> str:
        nc = ",".join(sorted(item.get("new_classes") or [])) or "-"
        nsc = ",".join(sorted(item.get("new_sqlite_classes") or [])) or "-"
        rc = ",".join(sorted(item.get("renamed_classes") or [])) or "-"
        dc = ",".join(sorted(item.get("deleted_classes") or [])) or "-"
        return (
            f"{item['scope']} #{int(item.get('order', 0))}:{item.get('tag') or '-'} "
            f"new=[{nc}] sqlite=[{nsc}] renamed=[{rc}] deleted=[{dc}]"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("do migrations", "repository", expected, got, entry.get("known_gap"))]


def check_d1_queries(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_D1_QUERY]->(D1Query)`` facts with edges."""
    rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_D1_QUERY]->(q:D1Query) "
        "OPTIONAL MATCH (u)-[:EXECUTES_D1_QUERY]->(q) "
        "OPTIONAL MATCH (q)-[:RUNS_ON_BINDING]->(b:Binding) "
        "RETURN q.scope AS scope, "
        "coalesce(u.qualified_name, u.path, q.caller_qualified_name, '') AS caller, "
        "coalesce(b.name, q.binding_name, '') AS binding, "
        "coalesce(q.method, 'prepare') AS method, "
        "coalesce(q.in_batch, false) AS in_batch, "
        "coalesce(q.sql_resolved, false) AS sql_resolved, "
        "coalesce(q.operation, 'other') AS operation, "
        "coalesce(q.tables_read, []) AS tables_read, "
        "coalesce(q.tables_written, []) AS tables_written, "
        "coalesce(q.missing_tables_read, []) AS missing_tables_read, "
        "coalesce(q.missing_tables_written, []) AS missing_tables_written, "
        "coalesce(q.unverified_tables, []) AS unverified_tables, "
        "coalesce(q.has_unknown_table, false) AS has_unknown_table, "
        "coalesce(q.interpolates, false) AS interpolates, "
        "coalesce(q.interpolation_kinds, []) AS interpolation_kinds, "
        "coalesce(q.is_injectable, false) AS is_injectable, "
        "coalesce(q.has_bind, false) AS has_bind, "
        "coalesce(q.bind_count, 0) AS bind_count, "
        "coalesce(q.placeholder_count, 0) AS placeholder_count, "
        "coalesce(q.has_limit, false) AS has_limit, "
        "coalesce(q.in_loop, false) AS in_loop",
    )

    def label(item: dict[str, Any]) -> str:
        reads = ",".join(sorted(item.get("tables_read") or [])) or "-"
        writes = ",".join(sorted(item.get("tables_written") or [])) or "-"
        miss_r = ",".join(sorted(item.get("missing_tables_read") or [])) or "-"
        miss_w = ",".join(sorted(item.get("missing_tables_written") or [])) or "-"
        unv = ",".join(sorted(item.get("unverified_tables") or [])) or "-"
        unk_tbl = bool(
            item.get(
                "has_unknown_table",
                "unknown" in (item.get("tables_read") or []) or "unknown" in (item.get("tables_written") or []),
            )
        )
        ikinds = ",".join(item.get("interpolation_kinds") or []) or "-"
        return (
            f"{item['scope']} {item['caller']} -> {item.get('binding') or '-'} "
            f"{item.get('method', 'prepare')}(batch={bool(item.get('in_batch'))}) "
            f"resolved={bool(item.get('sql_resolved', True))} "
            f"{item['operation']} read=[{reads}] write=[{writes}] "
            f"miss_r=[{miss_r}] miss_w=[{miss_w}] unv=[{unv}] unk_tbl={unk_tbl} "
            f"interp={bool(item.get('interpolates'))}[{ikinds}] "
            f"injectable={bool(item.get('is_injectable'))} "
            f"bind={bool(item.get('has_bind'))}({int(item.get('bind_count', 0))}/{int(item.get('placeholder_count', 0))}) "
            f"limit={bool(item.get('has_limit'))} loop={bool(item.get('in_loop'))}"
        )

    expected = [label(i) for i in entry["expected"]]
    got = [label(r) for r in rows]
    return [compare("d1 queries", "repository", expected, got, entry.get("known_gap"))]


def check_d1_tables(graph: GraphClient, entry: dict[str, Any]) -> list[CheckResult]:
    """The exact set of ``(WorkerConfig)-[:HAS_D1_TABLE]->(D1Table)`` facts with columns, indexes,
    D1 binding links, and ``READS_D1_TABLE``/``WRITES_D1_TABLE`` counts."""
    t_rows = _rows(
        graph,
        "MATCH (w:WorkerConfig)-[:HAS_D1_TABLE]->(t:D1Table) "
        "OPTIONAL MATCH (b:Binding)-[:DEFINES_D1_TABLE]->(t) "
        "RETURN t.id AS id, t.scope AS scope, "
        "coalesce(b.name, t.binding_name, '') AS binding, "
        "coalesce(b.resource, t.database_name, '') AS database, "
        "t.name AS name, "
        "coalesce(t.primary_key, []) AS primary_key, "
        "coalesce(t.indexes, []) AS indexes, "
        "coalesce(t.sql_resolved, false) AS sql_resolved",
    )
    col_rows = _rows(
        graph,
        "MATCH (t:D1Table)-[:HAS_D1_COLUMN]->(c:D1Column) "
        "RETURN t.id AS tid, c.name AS name, coalesce(c.type, '') AS col_type, "
        "coalesce(c.ordinal, 0) AS ordinal, coalesce(c.renamed_from, '') AS renamed_from "
        "ORDER BY c.ordinal, c.name",
    )
    access_rows = _rows(
        graph,
        "MATCH (q:D1Query)-[r]->(t:D1Table) "
        "WHERE type(r) IN ['READS_D1_TABLE', 'WRITES_D1_TABLE'] "
        "RETURN t.id AS tid, type(r) AS rel_type, count(q) AS n",
    )

    cols_by_tid: dict[str, list[str]] = {}
    renamed_by_tid: dict[str, list[str]] = {}
    for cr in col_rows:
        tid = cr["tid"]
        col_sig = f"{cr['name']}:{cr['col_type']}" if cr["col_type"] else cr["name"]
        cols_by_tid.setdefault(tid, []).append(col_sig)
        if cr["renamed_from"]:
            renamed_by_tid.setdefault(tid, []).append(f"{cr['renamed_from']}->{cr['name']}")

    readers_by_tid: dict[str, int] = {}
    writers_by_tid: dict[str, int] = {}
    for ar in access_rows:
        tid = ar["tid"]
        if ar["rel_type"] == "READS_D1_TABLE":
            readers_by_tid[tid] = int(ar["n"])
        else:
            writers_by_tid[tid] = int(ar["n"])

    def label(item: dict[str, Any]) -> str:
        cols = ",".join(item.get("columns") or []) or "-"
        renamed = ",".join(sorted(item.get("renamed_columns") or [])) or "-"
        pk = ",".join(item.get("primary_key") or []) or "-"
        idxs = ",".join(sorted(item.get("indexes") or [])) or "-"
        return (
            f"{item['scope']} {item.get('binding') or '-'}({item.get('database') or '-'}) "
            f"{item['name']} cols=[{cols}] renamed=[{renamed}] pk=[{pk}] "
            f"idx=[{idxs}] resolved={bool(item.get('sql_resolved', True))} "
            f"reads={int(item.get('readers', 0))} writes={int(item.get('writers', 0))}"
        )

    got_items = [
        {
            "scope": r["scope"],
            "binding": r["binding"],
            "database": r["database"],
            "name": r["name"],
            "columns": cols_by_tid.get(r["id"], []),
            "renamed_columns": renamed_by_tid.get(r["id"], []),
            "primary_key": list(r.get("primary_key") or []),
            "indexes": list(r.get("indexes") or []),
            "sql_resolved": bool(r.get("sql_resolved", False)),
            "readers": readers_by_tid.get(r["id"], 0),
            "writers": writers_by_tid.get(r["id"], 0),
        }
        for r in t_rows
    ]
    expected = [label(i) for i in entry["expected"]]
    got = [label(i) for i in got_items]
    results = [compare("d1 tables", "repository", expected, got, entry.get("known_gap"))]

    if "missing_tables" in entry or "unverified_tables" in entry:
        from gristle.query.engine import QueryEngine

        d1_res = QueryEngine(graph).get_d1_tables()
        if "missing_tables" in entry:
            exp_miss = [f"{m['scope']} {m['binding']} {m['table']}" for m in entry["missing_tables"]]
            got_miss = [f"{m['scope']} {m['binding_name']} {m['table_name']}" for m in d1_res["missing_tables"]]
            results.append(compare("d1 tables", "missing_tables", exp_miss, got_miss, entry.get("known_gap")))
        if "unverified_tables" in entry:
            exp_unv = [f"{u['scope']} {u['binding']} {u['table']}" for u in entry["unverified_tables"]]
            got_unv = [f"{u['scope']} {u['binding_name']} {u['table_name']}" for u in d1_res["unverified_tables"]]
            results.append(compare("d1 tables", "unverified_tables", exp_unv, got_unv, entry.get("known_gap")))

    return results


CHECKS: dict[str, Callable[[GraphClient, dict[str, Any]], list[CheckResult]]] = {
    "callers": check_callers,
    "routes": check_routes,
    "unauthenticated": check_unauthenticated,
    "dead_exports": check_dead_exports,
    "cycles": check_cycles,
    "tests_for": check_tests_for,
    "test_files": check_test_files,
    "imports": check_imports,
    "models": check_models,
    "security": check_security,
    "dependencies": check_dependencies,
    "platforms": check_platforms,
    "worker_configs": check_worker_configs,
    "bindings": check_bindings,
    "binding_uses": check_binding_uses,
    "binding_audit": check_binding_audit,
    "worker_entry_points": check_worker_entry_points,
    "worker_secrets": check_worker_secrets,
    "durable_objects": check_durable_objects,
    "do_migrations": check_do_migrations,
    "d1_queries": check_d1_queries,
    "d1_tables": check_d1_tables,
}


def run_checks(graph: GraphClient, truth: dict[str, Any]) -> list[CheckResult]:
    """Run every check a truth set declares. A table name the harness does not know
    is an error: a misspelled section must not pass by being skipped."""
    unknown = sorted(set(truth) - set(CHECKS) - {"repo"})
    if unknown:
        raise ValueError(f"Unknown truth-set section(s): {', '.join(unknown)}. Known: {', '.join(sorted(CHECKS))}")
    results: list[CheckResult] = []
    for section, check in CHECKS.items():
        entries = truth.get(section, [])
        for entry in entries if isinstance(entries, list) else [entries]:
            results.extend(check(graph, entry))
    return results


# ----------------------------------------------------------------------
# Repository checkout and ingestion
# ----------------------------------------------------------------------


_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _checked_out_at(target: Path, commit: str) -> bool:
    """True when *target* is a checkout whose HEAD is exactly *commit*."""
    from git import Repo

    if not (target / ".git").is_dir():
        return False
    try:
        with Repo(target) as checkout:
            return bool(checkout.head.commit.hexsha == commit)
    except Exception:  # an empty or broken checkout: treat as absent
        return False


def resolve_repo(truth_path: Path, repo: dict[str, Any], cache_dir: Path) -> Path:
    """The directory to ingest: a path relative to the truth file, or a clone of
    ``url`` at exactly ``commit`` (cached by commit, so a truth set always meets the
    code it was verified against). Cloned code is only parsed, never executed."""
    if "path" in repo:
        path: Path = (truth_path.parent / str(repo["path"])).resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"{truth_path.name}: repo path {path} does not exist")
        return path

    from git import Repo

    url, commit = repo["url"], str(repo["commit"]).lower()
    if not _FULL_SHA_RE.fullmatch(commit):
        # A branch or tag moves, and the cache below would keep the first checkout forever.
        raise ValueError(f"{truth_path.name}: repo.commit must be a full 40-character commit SHA, not {commit!r}")
    target = cache_dir / f"{truth_path.stem}-{commit[:12]}"
    # Checked by HEAD, not by the directory existing: a fetch that failed or was
    # interrupted leaves an initialized but empty checkout behind.
    if not _checked_out_at(target, commit):
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)
        checkout = Repo.init(target)
        try:
            checkout.create_remote("origin", url)
            checkout.git.fetch("--depth", "1", "origin", commit)
            checkout.git.checkout("--detach", "FETCH_HEAD")
        finally:
            checkout.close()
    return target


def evaluate(truth_path: Path, cache_dir: Path = DEFAULT_CACHE_DIR) -> list[CheckResult]:
    """Ingest the truth set's repository into a throwaway graph and run its checks."""
    from gristle.config import settings
    from gristle.graph.client import GraphClient
    from gristle.ingestion.pipeline import IngestionPipeline
    from gristle.parsers.registry import ParserRegistry

    truth = tomllib.loads(truth_path.read_text(encoding="utf-8"))
    repo_dir = resolve_repo(truth_path, truth["repo"], cache_dir)
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        password=settings.falkordb_password,
        repo_id=f"eval_{uuid.uuid4().hex[:8]}",
    )
    # Registry and advisory lookups make results depend on the network and the date.
    # Set on the loaded settings object: it read the environment once, at import,
    # which has already happened by now (falkordb_reachable imports it).
    lookups_were = settings.dependency_check_enabled
    settings.dependency_check_enabled = False
    try:
        IngestionPipeline(graph, ParserRegistry().build_default()).ingest_repo(str(repo_dir))
        return run_checks(graph, truth)
    finally:
        settings.dependency_check_enabled = lookups_were
        graph.drop()  # never leave an eval graph in a shared instance


def falkordb_reachable() -> bool:
    from gristle.config import settings
    from gristle.graph.client import GraphClient

    try:
        return bool(
            GraphClient(
                host=settings.falkordb_host,
                port=settings.falkordb_port,
                password=settings.falkordb_password,
                repo_id="eval_ping",
            ).ping()
        )
    except Exception:
        return False


# ----------------------------------------------------------------------
# Reporting
# ----------------------------------------------------------------------


def summarize(results: list[CheckResult]) -> dict[str, dict[str, Any]]:
    """Per-area totals. Precision = correct / reported; recall = correct / expected."""
    areas: dict[str, dict[str, Any]] = {}
    for r in results:
        a = areas.setdefault(r.area, {"checks": 0, "passed": 0, "known_gaps": 0, "expected": 0, "got": 0, "correct": 0})
        a["checks"] += 1
        a["passed"] += r.status == "pass"
        a["known_gaps"] += r.status == "known gap"
        a["expected"] += r.expected
        a["got"] += r.got
        a["correct"] += r.correct
    for a in areas.values():
        a["precision"] = round(a["correct"] / a["got"], 3) if a["got"] else None
        a["recall"] = round(a["correct"] / a["expected"], 3) if a["expected"] else None
    return areas


def render(name: str, results: list[CheckResult]) -> str:
    def pct(value: float | None) -> str:
        return "   -  " if value is None else f"{value * 100:5.1f}%"

    lines = [f"== {name}", f"{'area':<16}{'checks':>7}{'passed':>8}{'gaps':>6}{'precision':>11}{'recall':>9}"]
    for area, a in summarize(results).items():
        lines.append(
            f"{area:<16}{a['checks']:>7}{a['passed']:>8}{a['known_gaps']:>6}"
            f"{pct(a['precision']):>11}{pct(a['recall']):>9}"
        )
    for r in results:
        if r.status == "pass":
            continue
        lines.append(f"\n[{r.status}] {r.area}: {r.name}")
        if r.known_gap:
            lines.append(f"    reason: {r.known_gap}")
        if r.status == "STALE GAP":
            lines.append("    This check now passes. Remove its known_gap marker to lock the fix in.")
        lines.extend(f"    missing  {item}" for item in r.missing)
        lines.extend(f"    extra    {item}" for item in r.extra)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("truth", nargs="*", type=Path, help="Truth-set TOML files (default: evals/truth/*.toml)")
    parser.add_argument("--json", type=Path, help="Also write the full report as JSON to this path")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Where pinned clones are kept")
    args = parser.parse_args(argv)

    truth_files = args.truth or sorted(TRUTH_DIR.glob("*.toml"))
    if not truth_files:
        print("No truth sets found.", file=sys.stderr)
        return 1
    if not falkordb_reachable():
        print("FalkorDB is not reachable; set GRISTLE_FALKORDB_HOST / GRISTLE_FALKORDB_PORT.", file=sys.stderr)
        return 2

    report: dict[str, Any] = {}
    blocking = 0
    for truth_path in truth_files:
        results = evaluate(truth_path, args.cache_dir)
        print(render(truth_path.stem, results), end="\n\n")
        blocking += sum(r.blocks for r in results)
        report[truth_path.stem] = {
            "areas": summarize(results),
            "checks": [{**asdict(r), "status": r.status} for r in results],
        }
    if args.json:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"{blocking} blocking check(s)." if blocking else "All checks passed or are recorded known gaps.")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
