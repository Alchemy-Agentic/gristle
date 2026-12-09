"""Gristle MCP server: exposes code graph intelligence to AI agents."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from mcp.server.fastmcp import FastMCP
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.responses import JSONResponse

from gristle.config import settings
from gristle.graph.client import GraphClient
from gristle.ingestion.pipeline import IngestionPipeline
from gristle.logging import Timer
from gristle.parsers.registry import ParserRegistry
from gristle.query.engine import QueryEngine

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Auth setup — only enabled when GRISTLE_API_KEY is set
# ------------------------------------------------------------------

_token_verifier = None
_auth_settings = None

if settings.api_key:
    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    from gristle.mcp.auth import ApiKeyVerifier

    _token_verifier = ApiKeyVerifier(settings.api_key)
    _auth_settings = AuthSettings(
        issuer_url=AnyHttpUrl("https://gristle.local"),
        resource_server_url=AnyHttpUrl("https://gristle.local"),
    )

# ------------------------------------------------------------------
# Server instance
# ------------------------------------------------------------------

mcp = FastMCP(
    "gristle",
    instructions="Graph-based code intelligence. Call gristle_ingest first, then query.",
    host=settings.http_host,
    port=settings.effective_port,
    json_response=True,
    stateless_http=True,
    token_verifier=_token_verifier,
    auth=_auth_settings,
)

# These are initialised lazily per-repo via gristle_ingest.
_engines: dict[str, QueryEngine] = {}
_pipelines: dict[str, IngestionPipeline] = {}
_semantic_indexes: dict[str, Any] = {}  # repo_id -> SemanticIndex (if available)
_registry = ParserRegistry().build_default()


def _get_engine(repo_id: str) -> QueryEngine | None:
    return _engines.get(repo_id)


# ------------------------------------------------------------------
# Uniform tool error boundary
# ------------------------------------------------------------------
# Every @mcp.tool() is wrapped so a raw exception becomes a structured
# {"error": ...} the calling agent can act on, instead of a protocol error.
# functools.wraps preserves the signature/annotations FastMCP reads to build
# each tool's JSON schema, so wrapping is transparent to the client.


def _tool_error_boundary(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except RedisConnectionError:
            return {
                "error": (
                    f"Cannot reach FalkorDB at {settings.falkordb_host}:{settings.falkordb_port}. "
                    "Is it running? Start it with: docker compose up -d falkordb"
                ),
                "tool": fn.__name__,
            }
        except Exception as e:  # noqa: BLE001 - boundary: every tool returns a clean error dict
            logger.exception("Tool %s failed", fn.__name__)
            return {"error": str(e), "tool": fn.__name__}

    return wrapper


_raw_tool = mcp.tool


def _tool(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Awaitable[Any]]], Any]:
    decorator = _raw_tool(*args, **kwargs)

    def apply(fn: Callable[..., Awaitable[Any]]) -> Any:
        return decorator(_tool_error_boundary(fn))

    return apply


mcp.tool = _tool  # type: ignore[method-assign]


# ======================================================================
# Health check (bypasses auth)
# ======================================================================


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Liveness: the process is up and serving. Does not touch FalkorDB."""
    from gristle import __version__
    from gristle.graph.schema import GRAPH_SCHEMA_VERSION

    return JSONResponse(
        {
            "status": "ok",
            "server": "gristle",
            "version": __version__,
            "schema_version": GRAPH_SCHEMA_VERSION,
            "transport": settings.transport,
            "repos_loaded": len(_engines),
            "repos": list(_engines.keys()),
        }
    )


@mcp.custom_route("/ready", methods=["GET"])
async def readiness_check(request: Request) -> JSONResponse:
    """Readiness: returns 503 unless FalkorDB is reachable (orchestrator gate)."""
    from gristle import __version__
    from gristle.graph.schema import GRAPH_SCHEMA_VERSION

    reachable = await asyncio.to_thread(
        lambda: GraphClient(
            host=settings.falkordb_host,
            port=settings.falkordb_port,
            password=settings.falkordb_password,
        ).ping()
    )
    if reachable:
        return JSONResponse(
            {
                "status": "ready",
                "version": __version__,
                "schema_version": GRAPH_SCHEMA_VERSION,
                "falkordb": "reachable",
            }
        )
    return JSONResponse(
        {
            "status": "unavailable",
            "version": __version__,
            "schema_version": GRAPH_SCHEMA_VERSION,
            "falkordb": f"unreachable at {settings.falkordb_host}:{settings.falkordb_port}",
        },
        status_code=503,
    )


# ======================================================================
# Tools
# ======================================================================


@mcp.tool()
async def gristle_ingest(repo_path: str, repo_id: str | None = None) -> dict:
    """Index a local repository into the Gristle code graph.

    Point this at a directory containing source code. Gristle will parse
    all supported files, extract functions, classes, imports, and call
    relationships, and store them in a queryable graph database.

    The returned ``status`` is:
    - ``"success"`` when every attempted file parsed and built cleanly;
    - ``"partial"`` when one or more files failed to read, parse, or build
      (listed in ``unparsed_files`` with ``files_unparsed``) while other source
      files succeeded (or only doc files failed); ``"error"`` is not set;
    - ``"failed"`` when source files were attempted and ``files_processed == 0``;
      also sets ``"error"`` with a cleaned summary message.

    Args:
        repo_path: Absolute path to the repository root directory.
        repo_id: Optional short identifier for this repo. Defaults to a
                 hash of the path.
    """
    repo_path_resolved = str(Path(repo_path).resolve())
    if not Path(repo_path_resolved).is_dir():
        return {"error": f"Directory not found: {repo_path}"}

    # Identity comes from the canonical repo root: a git worktree shares its main
    # repo's graph (re-ingest refreshes it) instead of spawning one graph per
    # worktree. The graph *content* is still this path's tree.
    rid = repo_id or GraphClient.repo_id_from_path(GraphClient.canonical_repo_path(repo_path_resolved))
    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        repo_id=rid,
        password=settings.falkordb_password,
    )
    pipeline = IngestionPipeline(graph, _registry)

    def _ingest():
        with Timer() as t:
            res = pipeline.ingest_repo(repo_path_resolved)
        return res, t.ms

    result, duration_ms = await asyncio.to_thread(_ingest)

    engine = QueryEngine(graph, repo_path=repo_path_resolved)
    _engines[rid] = engine
    _pipelines[rid] = pipeline

    logger.info(
        "gristle_ingest completed for %s",
        rid,
        extra={
            "event": "tool_ingest",
            "repo_id": rid,
            "duration_ms": duration_ms,
            "files": result.files_processed,
            "nodes": result.nodes_created,
            "rels": result.relationships_created,
        },
    )

    from gristle.ingestion.pipeline import compute_ingest_status

    status = compute_ingest_status(result)
    payload: dict[str, Any] = {
        "status": status,
        "repo_id": rid,
        "files_processed": result.files_processed,
        "files_skipped": result.files_skipped,
        **_unparsed_report(result.files_unparsed, result.unparsed_files),
        **_too_large_report(result.files_too_large),
        "docs_processed": result.docs_processed,
        "nodes_created": result.nodes_created,
        "relationships_created": result.relationships_created,
        "doc_references_total": result.doc_references_total,
        "doc_references_resolved": result.doc_references_resolved,
        "routes_found": result.routes_found,
        "components_found": result.components_found,
        "test_files_found": result.test_files_found,
        "test_cases_found": result.test_cases_found,
        "todos_found": result.todos_found,
        "dependencies_found": result.dependencies_found,
        "test_coverage_edges": result.test_coverage_edges,
        "models_found": result.models_found,
        "model_fields_found": result.model_fields_found,
        "model_relations_found": result.model_relations_found,
        "duration_ms": duration_ms,
        "errors": result.errors[:10] if result.errors else [],
    }
    if status == "failed":
        payload["error"] = f"no files could be parsed ({result.files_unparsed} unparsed)"
    return payload


def _ambiguity(engine: QueryEngine, name: str, shown: str | None = None, cap: int = 10) -> dict[str, Any]:
    """Flag a bare name that several functions or classes share, so the answer is not
    taken as being about the one the caller meant. *shown* is the qualified name the
    answer describes, when the tool picked one. Empty when the name is unique."""
    matches = engine.name_matches(name)
    if len(matches) < 2:
        return {}
    which = f"This answer is for {shown}." if shown else "This answer may combine them."
    report: dict[str, Any] = {
        "ambiguous_matches": matches[:cap],
        "ambiguity_note": (
            f"{len(matches)} functions or classes are named '{name}'. {which} "
            "Pass a qualified name (path::Name) to pick one."
        ),
    }
    if len(matches) > cap:
        report["ambiguous_matches_omitted"] = len(matches) - cap
    return report


def _unparsed_report(count: int, entries: list[dict[str, Any]], cap: int = 20) -> dict[str, Any]:
    """Report files that failed to read, parse, or build during ingest (count, path, and reason)."""
    report: dict[str, Any] = {"files_unparsed": count}
    if entries:
        report["unparsed_files"] = entries[:cap]
        if len(entries) > cap:
            report["unparsed_files_omitted"] = len(entries) - cap
    return report


def _too_large_report(paths: list[str], cap: int = 20) -> dict[str, Any]:
    """Name the source files an ingest left out for their size, so a caller knows the
    graph is missing them (a 600 KB generated client, a bundled vendor file). Empty
    when nothing was skipped."""
    if not paths:
        return {}
    report: dict[str, Any] = {
        "files_too_large": paths[:cap],
        "files_too_large_count": len(paths),
        "max_file_size_bytes": settings.max_file_size_bytes,
    }
    if len(paths) > cap:
        report["files_too_large_omitted"] = len(paths) - cap
    return report


_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}([0-9a-fA-F]{24})?")


def _repo_storage_dir(repo_id: str) -> Path | None:
    """The stored-clone directory for *repo_id*, or None if the id would escape
    the storage root.

    ``repo_id`` is caller-supplied and names a directory that is later deleted
    recursively, so it must stay a direct child of the storage root: ``../x``,
    an absolute path, or an empty id are refused.
    """
    root = settings.repo_storage_path.resolve()
    candidate = (root / repo_id).resolve()
    return candidate if candidate.parent == root else None


def _clone_repo(clone_url: str, stored_url: str, clone_dir: str, ref: str | None) -> None:
    """Shallow-clone *clone_url* into *clone_dir* at *ref* (branch, tag, or full commit SHA).

    ``git clone --branch`` accepts only branch and tag names, so a commit SHA is
    fetched explicitly instead. Afterwards the remote is reset to *stored_url* (the
    URL without credentials) so an access token never stays in ``.git/config`` of
    the clone kept on disk.
    """
    from git import Repo

    if ref and _FULL_SHA_RE.fullmatch(ref):
        # The remote is recorded with the credential-free URL from the start, and
        # the token-bearing URL is passed to this one fetch only, so a failed fetch
        # cannot leave the token in .git/config.
        repo = Repo.init(clone_dir)
        try:
            repo.create_remote("origin", stored_url)
            repo.git.fetch("--depth", "1", clone_url, ref)
            repo.git.checkout("--detach", "FETCH_HEAD")
        finally:
            repo.close()
        return
    if ref:
        repo = Repo.clone_from(clone_url, clone_dir, depth=1, branch=ref)
    else:
        repo = Repo.clone_from(clone_url, clone_dir, depth=1)
    try:
        if clone_url != stored_url:
            repo.remote("origin").set_url(stored_url)
    finally:
        repo.close()


@mcp.tool()
async def gristle_ingest_github(
    repo_url: str,
    token: str | None = None,
    ref: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """Clone and index a GitHub repository into the Gristle code graph.

    Clones the repository into local storage (GRISTLE_REPO_STORAGE_PATH), runs
    full ingestion, and keeps the clone so source-loading tools (explore,
    impact) work afterward. The code graph persists in FalkorDB; call
    gristle_drop to remove both the graph and the stored clone.

    The returned ``status`` is:
    - ``"success"`` when every attempted file parsed and built cleanly;
    - ``"partial"`` when one or more files failed to read, parse, or build
      (listed in ``unparsed_files`` with ``files_unparsed``) while other source
      files succeeded (or only doc files failed); ``"error"`` is not set;
    - ``"failed"`` when source files were attempted and ``files_processed == 0``;
      also sets ``"error"`` with a cleaned summary message.

    Args:
        repo_url: GitHub repository — either "owner/repo" or a full URL
                  like "https://github.com/owner/repo".
        token: Optional GitHub personal access token for private repos.
        ref: Optional branch, tag, or full (40-character) commit SHA to check out.
        repo_id: Optional short identifier for this repo. Defaults to a
                 hash derived from the repo URL.
    """
    import shutil

    from gristle.graph.schema import GRAPH_SCHEMA_VERSION

    # Normalize repo_url to a clone-able HTTPS URL
    if repo_url.startswith(("http://", "https://")):
        public_url = repo_url
    else:
        # "owner/repo" shorthand
        public_url = f"https://github.com/{repo_url}.git"

    # The token goes into the URL used for the clone only; public_url is what stays on disk.
    clone_url = public_url
    if token and public_url.startswith("https://"):
        clone_url = public_url.replace("https://", f"https://x-access-token:{token}@", 1)

    # Derive a stable repo_id from the URL
    rid = repo_id or GraphClient.repo_id_from_path(repo_url)

    # Clone into persistent storage (not a temp dir) so source loading and
    # engine rehydration keep working after ingestion / a server restart.
    storage_dir = _repo_storage_dir(rid)
    if storage_dir is None:
        return {"error": f"Invalid repo_id {rid!r}: it must be a single path segment."}
    clone_path = storage_dir
    clone_dir = str(clone_path)
    try:
        if clone_path.exists():
            shutil.rmtree(clone_path, ignore_errors=True)
        clone_path.parent.mkdir(parents=True, exist_ok=True)

        # Clone (shallow for speed) — run in thread to avoid blocking event loop
        def _clone() -> float:
            with Timer() as t:
                logger.info("Cloning %s to %s", repo_url, clone_dir)
                _clone_repo(clone_url, public_url, clone_dir, ref)
            return t.ms

        clone_ms = await asyncio.to_thread(_clone)

        logger.info(
            "Clone completed",
            extra={"event": "clone_done", "repo_id": rid, "duration_ms": clone_ms},
        )

        # Ingest using existing pipeline — run in thread to avoid blocking event loop
        graph = GraphClient(
            host=settings.falkordb_host,
            port=settings.falkordb_port,
            repo_id=rid,
            password=settings.falkordb_password,
        )
        pipeline = IngestionPipeline(graph, _registry)

        def _ingest():
            with Timer() as t:
                res = pipeline.ingest_repo(clone_dir)
            return res, t.ms

        result, ingest_ms = await asyncio.to_thread(_ingest)

        engine = QueryEngine(graph, repo_path=clone_dir)
        _engines[rid] = engine
        _pipelines[rid] = pipeline

        logger.info(
            "gristle_ingest_github completed for %s",
            rid,
            extra={
                "event": "tool_ingest_github",
                "repo_id": rid,
                "duration_ms": clone_ms + ingest_ms,
                "files": result.files_processed,
                "nodes": result.nodes_created,
                "rels": result.relationships_created,
            },
        )

        from gristle.ingestion.pipeline import compute_ingest_status

        status = compute_ingest_status(result)
        payload: dict[str, Any] = {
            "status": status,
            "repo_id": rid,
            "graph_name": graph.graph_name,
            "schema_version": GRAPH_SCHEMA_VERSION,
            "files_processed": result.files_processed,
            "files_skipped": result.files_skipped,
            **_unparsed_report(result.files_unparsed, result.unparsed_files),
            **_too_large_report(result.files_too_large),
            "docs_processed": result.docs_processed,
            "nodes_created": result.nodes_created,
            "relationships_created": result.relationships_created,
            "routes_found": result.routes_found,
            "components_found": result.components_found,
            "test_files_found": result.test_files_found,
            "test_cases_found": result.test_cases_found,
            "dependencies_found": result.dependencies_found,
            "test_coverage_edges": result.test_coverage_edges,
            "models_found": result.models_found,
            "model_fields_found": result.model_fields_found,
            "model_relations_found": result.model_relations_found,
            "duration_ms": clone_ms + ingest_ms,
            "errors": result.errors[:10] if result.errors else [],
        }
        if status == "failed":
            payload["error"] = f"no files could be parsed ({result.files_unparsed} unparsed)"
        return payload
    except Exception as e:
        # A git error can quote the clone URL; never let the token reach a log line
        # or the caller. The traceback is logged only when there is no token to leak.
        message = str(e).replace(token, "***") if token else str(e)
        logger.error("Failed to ingest %s: %s", repo_url, message, exc_info=not token)
        # Clean up a partial/failed clone; a successful clone is kept on disk
        # so source loading keeps working (removed by gristle_drop).
        shutil.rmtree(clone_path, ignore_errors=True)
        return {"error": message}


@mcp.tool()
async def gristle_watch(
    action: str = "status",
    repo_id: str | None = None,
) -> dict:
    """Start, stop, or check the file watcher for incremental re-indexing.

    When watching is active, code changes are automatically detected and
    the graph is updated within a few seconds.

    Args:
        action: One of 'start', 'stop', or 'status' (default).
        repo_id: Repository identifier. Defaults to last ingested repo.
    """
    from gristle.ingestion.watcher import is_watching, start_watching, stop_watching

    # Resolve repo_id
    rid = repo_id
    if not rid and _engines:
        rid = list(_engines.keys())[-1]
    if not rid:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    if action == "status":
        return {
            "repo_id": rid,
            "watching": is_watching(rid),
        }

    if action == "start":
        pipeline = _pipelines.get(rid)
        engine = _engines.get(rid)
        if not pipeline or not engine:
            return {"error": f"Repo '{rid}' not found. Call gristle_ingest first."}
        if not engine.repo_path:
            return {"error": f"Repo '{rid}' has no source path on record. Re-ingest first."}
        started = start_watching(rid, engine.repo_path, pipeline)
        return {
            "repo_id": rid,
            "watching": True,
            "started": started,
            "note": "Already watching" if not started else "Watcher started",
        }

    if action == "stop":
        stopped = stop_watching(rid)
        return {
            "repo_id": rid,
            "watching": False,
            "stopped": stopped,
            "note": "Watcher stopped" if stopped else "Was not watching",
        }

    return {"error": f"Unknown action: {action}. Use 'start', 'stop', or 'status'."}


@mcp.tool()
async def gristle_explore(
    entity: str,
    repo_id: str | None = None,
) -> dict:
    """Explore a code entity — function, class, or file.

    Use this to understand what something is, what it contains, and how
    it fits into the codebase. Automatically detects the entity type.

    For a function, `callers` / `callees` are plain name lists, and
    `callers_detail` / `callees_detail` add how reliably each call edge was
    resolved (`confidence`: high / medium / low) — call resolution is name-based,
    not type-resolved, so verify `low`-confidence edges before relying on them.

    Args:
        entity: A function name, class name, qualified name, or file path.
        repo_id: Repository identifier. If omitted, uses the most recently
                 ingested repo.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    # Try function first
    ctx = engine.get_function_context(entity)
    if ctx:
        docs = engine.get_docs_for_entity(entity)
        if docs:
            ctx["referenced_in_docs"] = docs
        return {"type": "function", **ctx, **_ambiguity(engine, entity, shown=ctx.get("qualified_name"))}

    # Try class
    cls = engine.get_class_structure(entity)
    if cls:
        docs = engine.get_docs_for_entity(entity)
        if docs:
            cls["referenced_in_docs"] = docs
        return {"type": "class", **cls, **_ambiguity(engine, entity, shown=cls.get("qualified_name"))}

    # Try file path
    overview = engine.get_file_overview(entity)
    if overview:
        return {"type": "file", **overview}

    # Fallback: search
    results = engine.search(entity, limit=10)
    if results:
        return {
            "type": "search_results",
            "note": f"No exact match for '{entity}'. Showing search results.",
            "results": results,
        }

    return {"error": f"Nothing found for '{entity}'."}


@mcp.tool()
async def gristle_impact(
    entity_name: str,
    repo_id: str | None = None,
) -> dict:
    """Analyze what would be affected if you change a function or class.

    ALWAYS use this before modifying code to understand the blast radius.
    Returns direct callers, affected files, and transitive impact.

    Call edges are name/heuristic-resolved, not type-resolved, so each direct
    caller comes with how reliably it was resolved:
    - direct_callers_detail: [{caller, resolution, confidence}] where confidence is
      high / medium / low (see gristle://schema for the resolution strategies)
    - low_confidence_callers: the subset worth verifying by hand before you rely on it

    List fields are capped (a hub function can have hundreds of callers); a
    `<field>_omitted: N` sibling appears when items were cut, and the `*_count`
    fields always reflect the full data.

    Args:
        entity_name: Name of the function or class to analyze.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    result = engine.impact_analysis(entity_name)
    if result is None:
        return {"error": f"Entity '{entity_name}' not found."}

    return {**result, **_ambiguity(engine, entity_name)}


@mcp.tool()
async def gristle_impact_score(
    entity_name: str,
    include_source: bool = False,
    repo_id: str | None = None,
) -> dict:
    """Analyze change impact with blast radius scoring (0-100).

    Returns enhanced impact analysis with:
    - blast_radius_score (0-100): Combined impact metric
    - risk_level: low/medium/high/critical classification
    - direct_impact_score: Based on callers, callbacks, routes
    - transitive_impact_score: Based on affected files, test coverage

    Higher scores = more risky to modify. Critical (85+) requires extra care.

    Args:
        entity_name: Name of the function or class to analyze.
        include_source: Include source code in response (default False).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    result = engine.get_impact_analysis(entity_name, include_source=include_source)
    if result is None:
        return {"error": f"Entity '{entity_name}' not found."}

    return {**result, **_ambiguity(engine, entity_name)}


@mcp.tool()
async def gristle_change_impact(
    entity_name: str,
    repo_id: str | None = None,
) -> dict:
    """Pre-edit safety check: what breaks if you change this, and what to run.

    Call this BEFORE modifying a function or class. It bundles, in one response:
    - blast_radius_score (0-100) + risk_level (low/medium/high/critical)
    - direct_callers and affected_files
    - direct_callers_detail: each caller with the confidence of its call edge
      (high/medium/low), plus low_confidence_callers — edges to verify by hand,
      since call resolution is name-based, not type-resolved
    - tests_to_run: the exact covering tests to run before and after the change
    - recommendation: a one-line summary

    Saves chaining gristle_impact_score + gristle_tests — the whole "is this safe
    to edit, and how do I verify it" question in a single call. The recommendation
    comes first; list fields are capped with `<field>_omitted: N` siblings, and
    `*_count` fields always reflect the full data.

    Args:
        entity_name: Name of the function or class you're about to change.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    result = engine.get_change_impact(entity_name)
    if result is None:
        return {"error": f"Entity '{entity_name}' not found."}

    return result


@mcp.tool()
async def gristle_changeset_impact(
    entity_names: list[str],
    repo_id: str | None = None,
) -> dict:
    """Pre-edit safety check for a SET of entities you're changing together.

    Like gristle_change_impact, but for a whole diff. Pass every function/class
    your change touches and get one aggregated view:
    - external_callers: callers OUTSIDE the changeset (co-edited symbols aren't
      blast radius) — the real surface this edit might break
    - tests_to_run: the de-duplicated union of every entity's covering tests
    - affected_files: files touched by external callers (excludes files you're editing)
    - overall_risk_level + max_blast_radius_score: worst case across the set
    - low_confidence_callers: external callers whose call edge was weakly resolved —
      verify these by hand before trusting the blast radius
    - entities: per-entity risk summary; not_found: names that didn't resolve

    Use this when an edit spans multiple functions/files to vet the combined
    blast radius and the full test set in a single call. Aggregation happens on
    the FULL data (counts are exact); only the returned lists are capped, with
    `<field>_omitted: N` siblings when items were cut.

    Args:
        entity_names: Names of the functions/classes your change touches.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_changeset_impact(entity_names)


@mcp.tool()
async def gristle_trace(
    from_entity: str,
    to_entity: str,
    max_hops: int = 5,
    repo_id: str | None = None,
) -> dict:
    """Find how two code entities are connected through call relationships.

    Use this for understanding data flow, tracing execution paths, or
    discovering architectural connections.

    Args:
        from_entity: Starting function name.
        to_entity: Target function name.
        max_hops: Maximum path length (default 5).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    paths = engine.find_path(from_entity, to_entity, max_hops)
    if not paths:
        return {
            "note": f"No call path found from '{from_entity}' to '{to_entity}' within {max_hops} hops.",
        }

    return {"from": from_entity, "to": to_entity, "paths": paths}


@mcp.tool()
async def gristle_search(
    query: str,
    search_type: str = "all",
    limit: int = 20,
    repo_id: str | None = None,
) -> dict:
    """Search the codebase for functions, classes, or files.

    Use this when you don't know where something is defined or to discover
    related functionality.

    Args:
        query: Search term (name, partial name, or docstring text).
        search_type: One of 'name', 'docstring', or 'all' (default).
        limit: Maximum results (default 20).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    results = engine.search(query, search_type=search_type, limit=limit)
    return {"query": query, "count": len(results), "results": results}


@mcp.tool()
async def gristle_docs(
    entity: str | None = None,
    mode: str = "find",
    repo_id: str | None = None,
) -> dict:
    """Query documentation and its relationship to code.

    Use this to find docs that reference a code entity, check if docs are
    stale, or get an overview of all indexed documentation.

    Args:
        entity: Code entity name or file path to find docs for.
                Required when mode is 'find'.
        mode: One of:
              - 'find': Find documentation that references the given entity.
              - 'staleness': List documents with potentially stale code refs.
              - 'overview': Get summary statistics of all indexed docs.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    if mode == "overview":
        return engine.get_doc_overview()

    if mode == "staleness":
        results = engine.get_doc_staleness()
        return {"count": len(results), "documents": results}

    # Default: find docs for entity
    if not entity:
        return {"error": "Entity name required for 'find' mode."}

    results = engine.get_docs_for_entity(entity)
    if not results:
        return {"note": f"No documentation references found for '{entity}'."}

    return {"entity": entity, "count": len(results), "documents": results}


@mcp.tool()
async def gristle_routes(
    method: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """List all HTTP routes/API endpoints in the codebase.

    Use this to understand the API surface area, find endpoints to modify,
    or discover what routes exist before adding a new one.

    Args:
        method: Optional HTTP method filter (GET, POST, PUT, DELETE, etc.).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    routes = engine.get_routes(method)
    return {"count": len(routes), "routes": routes}


@mcp.tool()
async def gristle_components(
    limit: int = 50,
    include_docs: bool = False,
    repo_id: str | None = None,
) -> dict:
    """List React/UI components with usage counts.

    Use this to understand the component hierarchy, find reusable
    components, or identify unused ones.

    Args:
        limit: Maximum results (default 50).
        include_docs: Include components in documentation/mockup directories (default False).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    components = engine.get_components(limit, exclude_docs=not include_docs)
    return {"count": len(components), "components": components}


@mcp.tool()
async def gristle_deps(
    name: str | None = None,
    limit: int = 50,
    repo_id: str | None = None,
) -> dict:
    """Query external dependencies (npm packages, Python packages).

    Use this to understand which third-party libraries are used, find all
    code that depends on a specific package, or assess dependency impact.

    Args:
        name: Specific dependency name to drill into (e.g. 'redis', '@hono/zod-validator').
              If omitted, lists all dependencies ranked by usage.
        limit: Maximum results when listing all dependencies (default 50).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    if name:
        result = engine.get_dependency_users(name)
        if not result["files"] and not result["functions"]:
            return {"note": f"No usage found for dependency '{name}'."}
        return result

    deps = engine.get_dependencies(limit)
    return {"count": len(deps), "dependencies": deps}


@mcp.tool()
async def gristle_tests(
    entity: str | None = None,
    mode: str = "coverage",
    repo_id: str | None = None,
) -> dict:
    """Query test coverage and find tests for code entities.

    Args:
        entity: Code entity name to find tests for (required for 'find' and
                'coverage_detail' modes).
        mode: One of:
              - 'find': Find tests that exercise a specific entity.
              - 'coverage': Find exported functions with no test coverage.
              - 'coverage_detail': Detailed coverage for a specific function
                (tested_by_count, which tests at what depth).
              - 'untested_critical': Exported functions with callers but no tests.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    if mode == "find":
        if not entity:
            return {"error": "Entity name required for 'find' mode."}
        results = engine.get_tests_for_entity(entity)
        if not results:
            # "No tests" and "no such function" must not look the same.
            if not engine.name_matches(entity):
                return {"error": f"No function or class named '{entity}'. Check the name with gristle_search."}
            return {"note": f"No tests found that exercise '{entity}'.", **_ambiguity(engine, entity)}
        return {"entity": entity, "count": len(results), "tests": results, **_ambiguity(engine, entity)}

    if mode == "coverage_detail":
        if not entity:
            return {"error": "Entity name required for 'coverage_detail' mode."}
        return engine.get_function_coverage(entity)

    if mode == "untested_critical":
        results = engine.get_untested_critical()
        return {"count": len(results), "untested_critical": results}

    # Default: untested functions
    results = engine.get_untested_functions()
    return {"count": len(results), "untested_functions": results}


@mcp.tool()
async def gristle_conventions(
    repo_id: str | None = None,
) -> dict:
    """Infer project conventions, patterns, and structure from the code graph.

    Use this FIRST when starting work on an unfamiliar codebase. Returns
    detected patterns for file organization, component locations, test
    structure, routes, entry points, commonly imported modules, and
    architectural layer violations (e.g. presentation importing directly
    from data layer, bypassing business logic).

    Args:
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    conventions = engine.infer_conventions()
    overview = engine.get_repo_overview()

    # Add TODO summary
    todos = engine.get_todos(limit=10)

    return {
        "project_overview": overview,
        "conventions": conventions,
        "top_todo_files": todos,
    }


@mcp.tool()
async def gristle_flag_analysis(
    key: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """Analyze feature flags: what to retire, what each gates, how they interact.

    With no `key`, returns a health report: dead_candidates (declared but nothing
    checks them — retire candidates), orphan_checks (checked in code but defined
    nowhere), config_gap (default-off + DB-controlled + no seed row, so they can't
    be flipped from the admin panel), superseded_families (version pairs), retired,
    an interactions map (flag -> flags it depends on, from registry docs), and
    client_only_gated (UI-gated with no server-side check found = possible bypass) —
    with the ones the repo's own data explains split out into client_only_downgraded
    (presentation-only gates, own-accessor, or a declared server-side counterpart).

    With a `key`, returns that flag's facts, the functions it gates, and its
    reach/blast radius: the user-facing routes, data models, and co-gating flags.
    Two model sets: models_directly_gated (what the gated functions themselves touch —
    rank retire-risk by this) and models_in_reach (the wider depth-N call-closure upper
    bound, which scales with component size — a review boundary, not fact).

    Requires an app whose flag convention matches the configured profile
    (GRISTLE_FLAG_* settings; defaults to the Supabase/`useFeatureFlag` shape).
    "dead_candidates" is code-derived — verify before removing. counts.in_seed is
    the count seeded in migration *source*, not the live table; the
    "fully rolled out -> safe to retire" signal needs the live flag table.

    Args:
        key: A specific flag key to inspect (omit for the full report).
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}
    if key:
        detail = engine.flag_gates(key)
        if "error" in detail:
            return detail
        detail["reach"] = engine.flag_reach(key)
        return detail
    return engine.analyze_flags()


@mcp.tool()
async def gristle_embed(
    repo_id: str | None = None,
) -> dict:
    """Build semantic search index for a repository.

    Generates vector embeddings for all functions and classes so you can
    use gristle_semantic_search to find code by description. Requires
    the sentence-transformers package (pip install gristle[search]).

    Run this after gristle_ingest to enable semantic search.

    Args:
        repo_id: Repository identifier.
    """
    rid = repo_id or (list(_engines.keys())[-1] if _engines else None)
    if not rid or rid not in _engines:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    try:
        from gristle.search.embeddings import CodeEmbedder, SemanticIndex
    except ImportError:
        return {"error": "sentence-transformers not installed. Run: pip install gristle[search]"}

    engine = _engines[rid]
    graph = engine.graph  # Access the graph client from engine

    embedder = CodeEmbedder()
    index = SemanticIndex(graph, embedder)
    index.create_indexes()
    counts = index.index_all()

    _semantic_indexes[rid] = index

    return {
        "status": "success",
        "repo_id": rid,
        "model": "all-MiniLM-L6-v2",
        "dimension": embedder.dimension,
        "functions_indexed": counts.get("Function", 0),
        "classes_indexed": counts.get("Class", 0),
    }


@mcp.tool()
async def gristle_semantic_search(
    query: str,
    limit: int = 10,
    repo_id: str | None = None,
) -> dict:
    """Find code by description using semantic similarity.

    Use this when you want to find code that DOES something, rather than
    searching by name. For example: "validates email addresses",
    "handles authentication", "connects to the database".

    Requires gristle_embed to have been run first.

    Args:
        query: Natural language description of what the code does.
        limit: Maximum results (default 10).
        repo_id: Repository identifier.
    """
    rid = repo_id or (list(_engines.keys())[-1] if _engines else None)
    if not rid:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    index = _semantic_indexes.get(rid)
    if index is None:
        # Try to reconstruct from existing graph (embeddings may already exist)
        try:
            from gristle.search.embeddings import CodeEmbedder, SemanticIndex

            engine = _engines[rid]
            embedder = CodeEmbedder()
            index = SemanticIndex(engine.graph, embedder)
            _semantic_indexes[rid] = index
        except ImportError:
            return {"error": "sentence-transformers not installed. Run: pip install gristle[search]"}
        except Exception as e:
            return {"error": f"Failed to initialize semantic search: {e}"}

    results = index.search(query, limit=limit)
    if not results:
        return {"note": f"No semantic matches for '{query}'. Run gristle_embed first if you haven't already."}

    # Format results
    formatted = []
    for r in results:
        formatted.append(
            {
                "name": r["name"],
                "type": r["label"],
                "signature": r["signature"],
                "docstring": r.get("docstring") or None,
                "file": r["file_path"],
                "similarity": round(1 - r["score"], 3),  # Convert distance to similarity
            }
        )

    return {
        "query": query,
        "count": len(formatted),
        "results": formatted,
    }


@mcp.tool()
async def gristle_drop(
    repo_id: str,
) -> dict:
    """Drop a repository's code graph from FalkorDB.

    Use this to clean up ephemeral graphs after analysis is complete.
    Removes all graph data and frees memory. Accepts either the repo_id used at
    ingest time or the (sanitized) repo_id shown by gristle_repos — both resolve
    to the same graph.

    Args:
        repo_id: Repository identifier to drop.
    """
    import shutil

    graph = GraphClient(
        host=settings.falkordb_host,
        port=settings.falkordb_port,
        repo_id=repo_id,
        password=settings.falkordb_password,
    )

    # Evict by GRAPH name, not by dict key: engines are keyed by the ORIGINAL
    # repo_id ("my-app") while gristle_repos reports the sanitized graph suffix
    # ("my_app"). Matching on the graph name catches both spellings — otherwise
    # a loaded engine survives the drop and resurrects the graph on next query.
    evicted = [rid for rid, eng in _engines.items() if eng.graph.graph_name == graph.graph_name]
    for rid in evicted:
        _engines.pop(rid, None)
        _pipelines.pop(rid, None)
        _semantic_indexes.pop(rid, None)
    # Remove stored clones: those of evicted engines, and one stored under the
    # passed id (e.g. after a restart). An id that would escape the storage root
    # is skipped; the graph is still dropped below.
    for rid in {*evicted, repo_id}:
        storage_dir = _repo_storage_dir(rid)
        if storage_dir is not None:
            shutil.rmtree(storage_dir, ignore_errors=True)

    graph.drop()
    return {"status": "dropped", "repo_id": repo_id, "was_loaded": bool(evicted)}


@mcp.tool()
async def gristle_repos() -> dict:
    """List every Gristle graph on the FalkorDB server, with identity and freshness.

    Each entry shows which repository a graph belongs to (its source path), when
    it was last ingested, and how big it is — so stale or orphaned graphs (e.g.
    from deleted checkouts or old worktrees) can be identified and removed with
    gristle_drop(repo_id).

    Returns, per graph: repo_id, graph name, repo_path + last_ingested_at (from
    the graph's own ingest snapshot; null if it predates snapshots), node count,
    and whether it's loaded in this server process. Also ingested_commit (the git
    HEAD the graph was built from), current_commit (the checkout's HEAD now), and
    stale: true when they differ, so re-ingest before trusting impact answers;
    null when either is unknown. Uncommitted edits do not count as stale.
    watching: whether this server's file watcher is updating the graph. The
    commits come from the last full ingest, so a watched graph reads stale after
    a commit even though the watcher applied each edit; the watcher does not
    rebuild everything (see gristle_watch), so re-ingest when you need all of it.
    """
    from gristle.ingestion.watcher import is_watching

    try:
        probe = GraphClient(
            host=settings.falkordb_host,
            port=settings.falkordb_port,
            password=settings.falkordb_password,
        )
    except RedisConnectionError:
        return {"error": "Cannot reach FalkorDB. Start it and try again."}

    loaded_graphs = {engine.graph.graph_name for engine in _engines.values()}
    repos = [
        {**entry, "loaded": entry["graph"] in loaded_graphs, "watching": is_watching(entry["repo_id"])}
        for entry in probe.describe_gristle_graphs()
    ]
    return {"repos": repos, "count": len(repos)}


@mcp.tool()
async def gristle_config(
    mode: str = "env_vars",
    repo_id: str | None = None,
) -> dict:
    """Query config files and environment variables in the codebase.

    Modes:
    - **env_vars**: List all environment variables with where they're defined and used.
    - **config_files**: List config files (Dockerfile, docker-compose, CI, etc.) with types.
    - **setup_requirements**: Full setup checklist — required env vars, config files, dependencies.

    Args:
        mode: Query mode — "env_vars", "config_files", or "setup_requirements".
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    if mode == "env_vars":
        return engine.get_env_vars()
    elif mode == "config_files":
        return engine.get_config_files()
    elif mode == "setup_requirements":
        return engine.get_setup_requirements()
    else:
        return {"error": f"Unknown mode: {mode}. Use 'env_vars', 'config_files', or 'setup_requirements'."}


@mcp.tool()
async def gristle_data_contract(
    entity_name: str,
    repo_id: str | None = None,
) -> dict:
    """Get the input/output data contract for a function.

    Shows what types a function accepts as parameters and returns,
    including the fields of those types. Useful for understanding
    API boundaries and data flow between modules.

    Args:
        entity_name: Function name or qualified name.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    result = engine.get_data_contract(entity_name)
    if result is None:
        return {"error": f"Entity '{entity_name}' not found."}

    return result


@mcp.tool()
async def gristle_type_usage(
    type_name: str,
    repo_id: str | None = None,
) -> dict:
    """Find all usage of a type across the codebase.

    Shows functions that accept or return this type, and other types
    that reference it in their fields. Useful for understanding type
    dependencies and impact of type changes.

    Args:
        type_name: Type, interface, or class name.
        repo_id: Repository identifier.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    result = engine.get_type_usage(type_name)
    if result is None:
        return {"error": f"Type '{type_name}' not found."}

    return result


@mcp.tool()
async def gristle_dead_exports(
    repo_id: str | None = None,
) -> dict:
    """Find exported functions/classes that are never imported by other files.

    Identifies unused public API surface — entities that are exported but
    never imported. Excludes entry points (they're meant to be external).
    Useful for finding dead code in barrel files and library APIs.

    Returns counts and a list of dead exports with their location.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.detect_dead_exports()


@mcp.tool()
async def gristle_graph_health(
    repo_id: str | None = None,
) -> dict:
    """Assess the structural health of the ingested code graph itself: is it *fully
    utilized* (are the schema's node/edge types populated?) and is it *too flat* (weak
    connectivity, dead islands, shallow call chains)?

    A meta-analysis over the graph gristle built from the repo. Useful for reading a
    codebase's architecture (well-connected vs. a flat pancake with dead islands) AND as
    a self-diagnostic for extraction gaps: a low coverage ratio means either the app
    lacks that pattern or gristle didn't detect it (a low routes-handled % is how a
    Next.js page-route gap first surfaced).

    Returns: totals (node/edge counts, edge/node ratio), schema_utilization (present vs.
    absent core node/edge types + coverage ratios for routes->HANDLES, models->USES_MODEL,
    functions->tested, functions->caller), topology (connectivity %, call-graph roles
    isolated/root/leaf/intermediate as a flatness proxy, dark-orphan count, top hubs), an
    assessment (connectivity level + call-graph shape), and factual flags.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.graph_health()


@mcp.tool()
async def gristle_cycles(
    max_length: int = 10,
    repo_id: str | None = None,
) -> dict:
    """Detect circular import dependencies in the codebase.

    Finds all import cycles up to max_length. Returns cycle paths as lists
    of file paths, grouped by cycle length. Cycles are deduplicated.

    Args:
        max_length: Maximum cycle length to detect (default: 10). Lower values are faster.
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.detect_import_cycles(max_length=max_length)


@mcp.tool()
async def gristle_public_api(
    include_internal: bool = False,
    repo_id: str | None = None,
) -> dict:
    """List all public API entities (exported functions and classes).

    Returns the public API surface — all exported, non-test entities.
    Excludes files in paths containing 'internal', '__', or '_private'
    unless include_internal=True.

    Useful for documenting library APIs or understanding what's exposed.

    Args:
        include_internal: Include entities from internal paths (default: False).
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.get_public_api(include_internal=include_internal)


@mcp.tool()
async def gristle_security(
    repo_id: str | None = None,
) -> dict:
    """Combined security overview: code findings + unauthenticated routes + vulnerable deps.

    Detects hardcoded secrets, SQL injection risks, unsafe calls (eval, exec,
    pickle), LLM insecure output handling (OWASP LLM05), routes lacking
    authentication decorators or middleware, and dependencies with known CVEs.

    Returns total issue count, code findings grouped by category, unauthenticated
    routes, and vulnerable dependencies.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.get_security_overview()


@mcp.tool()
async def gristle_unauthenticated_routes(
    repo_id: str | None = None,
) -> dict:
    """Find HTTP routes whose handlers lack authentication decorators or middleware.

    Checks route handlers for common auth patterns (login_required, jwt,
    protect, verify, etc.) and middleware presence. Routes without any auth
    indicator are flagged for review.

    Useful for focused auth audits — call gristle_security for the full picture.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.detect_unauthenticated_routes()


@mcp.tool()
async def gristle_dependency_health(
    severity: str = "all",
    repo_id: str | None = None,
) -> dict:
    """Check dependency staleness and known vulnerabilities.

    Finds outdated dependencies by comparing declared versions against latest
    releases from npm/PyPI registries. Also reports known CVEs from OSV.dev.

    Args:
        severity: Filter level — "all" (all outdated), "vulnerable" (CVEs only),
                  "safe" (outdated but no CVEs). Default "all".
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.get_outdated_dependencies(severity=severity)


@mcp.tool()
async def gristle_services(
    repo_id: str | None = None,
) -> dict:
    """Map external services and integrations used by the codebase.

    Classifies dependencies into categories: database, auth, payments, email,
    AI, storage, analytics, UI, forms, and state management. Returns matched
    packages per category plus an uncategorized list.

    Useful for understanding a project's service architecture at a glance.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.get_external_services()


@mcp.tool()
async def gristle_changelog(
    repo_id: str | None = None,
) -> dict:
    """Show what changed since last ingestion.

    Compares the current graph state against the previous ingestion snapshot.
    Returns counts and deltas for files, functions, classes, routes, tests,
    components, dependencies, and edges.

    Useful for understanding the impact of recent code changes.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository loaded. Run gristle_ingest first."}

    return engine.get_changelog()


@mcp.tool()
async def gristle_models(repo_id: str | None = None) -> dict:
    """List all database models with their fields and relationships.

    Returns models detected from Prisma schemas, Drizzle table definitions,
    ORM class patterns (TypeORM, SQLAlchemy, Django, etc.), and Supabase
    generated types (every table and view, orm "supabase").

    This is the landscape view, sized for agent context: at most 50 models
    (models_omitted gives the cut; count stays exact) with at most 10 inline
    fields/relations each, null/false attributes dropped. fieldCount always
    carries the full field count — use gristle_model_detail for everything
    about one model.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_models()


@mcp.tool()
async def gristle_model_detail(model_name: str, repo_id: str | None = None) -> dict:
    """Get detailed information about a specific database model.

    Returns the model definition including all fields with full constraint
    details, all relationships (incoming and outgoing), and which functions
    read/write this model's data.

    Args:
        model_name: Name of the model to look up (e.g. "User", "Post").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_model_detail(model_name)


@mcp.tool()
async def gristle_db_functions(repo_id: str | None = None) -> dict:
    """List database stored functions (Supabase/Postgres RPCs) and who calls them.

    These are the `supabase.rpc('name', ...)` targets — Postgres functions that
    often hold the business-critical writes (credit deduction, entitlement checks)
    the table-access edges can't see, because their bodies live in SQL. Each entry
    has the declared signature (args, return type) and the code functions that
    invoke it, so you can answer "who calls deduct_credits?" or "what does this
    edit put at risk?". They also appear in a `request_trace` subgraph via
    CALLS_RPC edges, extending the route -> DB path to stored procedures.

    Ordered by caller count (most-used first). The list is capped for context:
    at most 50 functions (`db_functions_omitted` gives the cut, `count` is exact),
    each with up to 15 inline callers (`callers_omitted`, `caller_count` exact).

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_db_functions()


@mcp.tool()
async def gristle_tokens(category: str | None = None, repo_id: str | None = None) -> dict:
    """Design-token inventory — the CSS custom properties (`:root` / Tailwind v4 `@theme`)
    an app defines as its design system.

    Returns the total, a per-category breakdown (color / spacing / typography / radius /
    shadow / z_index / animation / other), a split by source (`css_theme` = the Tailwind v4
    theme layer vs. `css_root` = semantic `:root` values), the defining `.css` files, and
    the token list itself — each token with its value, category, source, and the tokens it
    references via `var(--x)` (so a v4 `--color-primary: hsl(var(--primary))` shows its link
    to `--primary`), and a `used_by` count = the components/functions that use it (via a
    Tailwind class or `var()`). Also `total_uses` and `unused_count` — tokens nothing uses
    and no other token aliases (the dead-token / retire-candidate signal). Pass `category`
    to filter the list (the breakdown stays global). Capped at 50 (`tokens_omitted` gives the
    cut, `count` stays exact).

    Answers "do we have tokens, what kind, and which are used vs. dead?". Drift (hardcoded
    styling that bypasses the tokens) is a separate concern.

    Args:
        category: Optional category filter (e.g. "color").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_tokens(category)


@mcp.tool()
async def gristle_drift(repo_id: str | None = None) -> dict:
    """Design-system drift — styling that BYPASSES the design tokens. Answers *"what in
    the app doesn't match the design system?"*.

    Scans styling context (className arbitrary values + inline `style`) for: hardcoded
    colors (`bg-[#3b82f6]`, `style={{ color: '#fff' }}`), off-scale arbitrary utilities
    (`text-[10px]`, `h-[300px]` that bypass the spacing/type scale), and inline `style`
    attributes. Deliberately NOT bare hex anywhere (that would flag chart palettes / SVG).

    Returns a `summary` (totals + affected functions), `recurring_colors` (a hardcoded
    color and how many functions repeat it — the recurring ones are the best candidates to
    PROMOTE to a token), and `worst_files` (ranked by total drift — where to start). Pair
    with `gristle_tokens` (which tokens exist / are unused) for the full design-system
    picture; deciding what *should* become a token is a judgment call for the caller.

    Args:
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_drift()


@mcp.tool()
async def gristle_platforms(
    kind: str | None = None,
    scope: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """List detected platform facts: what the repository runs on, per folder.

    Returns ``(Repository)-[:RUNS_ON]->(Platform)`` facts decided from configuration files
    first (wrangler.toml/json/jsonc, supabase/config.toml, schema.prisma, drizzle.config.*,
    framework/hosting configs), then project structure, package manifests, and non-test
    imports. Each platform entry carries ``kind``, ``scope`` (``"."`` or relative folder),
    ``config`` (authoritative config path or empty string), ``evidence``, ``source``, and
    ``confidence``.

    Args:
        kind: Optional platform kind filter (e.g. "cloudflare_workers", "d1", "hono").
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_platforms(kind=kind, scope=scope)


@mcp.tool()
async def gristle_worker_configs(
    scope: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """List parsed Cloudflare Wrangler configurations (``wrangler.toml`` / ``json`` / ``jsonc``).

    Returns one entry per wrangler file with ``name``, ``main``, ``main_path``,
    ``compatibility_date``, ``compatibility_flags``, ``routes``, ``custom_domains``,
    ``crons``, ``queue_consumers``, ``assets_directory``, ``assets_binding``,
    ``pages_build_output_dir``, ``var_names``, ``environments``,
    ``has_committed_dev_vars``, ``parse_error``, and declared ``bindings``.
    Never returns ``[vars]`` values — only names, ``has_value``, and ``looks_secret``.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_worker_configs(scope=scope)


@mcp.tool()
async def gristle_bindings(
    kind: str | None = None,
    scope: str | None = None,
    name: str | None = None,
    include_undeclared: bool = False,
    repo_id: str | None = None,
) -> dict:
    """List Cloudflare Worker ``Binding`` nodes declared across wrangler configs.

    Covers D1, KV, R2, Durable Objects, Queue producers, Workers AI, Services, Assets,
    Rate Limiters, Hyperdrive, Vectorize, Analytics Engine, Browser, Images, Workflows,
    Send Email, mTLS, Dispatch Namespaces, Version Metadata, Secrets Store, and ``[vars]``
    (names, ``has_value``, and ``looks_secret`` only — never values). Each binding also
    reports ``in_wrangler``, ``in_env_interface``, ``env_type``, and ``used_by_count``.

    Args:
        kind: Optional binding kind filter (e.g. "d1", "r2", "kv", "var", "rate_limit", "undeclared").
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        name: Optional binding name filter (e.g. "DB", "FILES").
        include_undeclared: When true, also return bindings referenced in Env interfaces or code
            that are not declared in wrangler (``in_wrangler=False``).
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_bindings(
        kind=kind,
        scope=scope,
        name=name,
        include_undeclared=include_undeclared,
    )


@mcp.tool()
async def gristle_binding_usage(
    scope: str | None = None,
    name: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """Audit Cloudflare Worker binding usage against wrangler configs and TypeScript ``Env`` interfaces.

    Reports ``used_bindings`` (with calling functions/files via ``USES_BINDING``),
    ``declared_unused`` (wrangler bindings with zero production uses), ``used_undeclared``
    (code reads absent from wrangler, annotated with ``in_env_interface`` and ``env_type``
    so runtime secrets typed as ``string`` are distinguishable from missing resource bindings),
    and ``env_interface_mismatches`` for scopes that define an ``Env`` interface.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        name: Optional binding name filter (e.g. "DB", "FILES").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_binding_usage(scope=scope, name=name)


@mcp.tool()
async def gristle_worker_entry_points(
    scope: str | None = None,
    kind: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """List Cloudflare Worker entry-point handlers resolved from wrangler ``main`` files.

    Covers ``fetch``, ``scheduled``, ``queue``, ``email``, and ``tail`` handlers
    (inline, named/imported references, router delegates, and ``WorkerEntrypoint`` class
    methods), paired with configured ``crons`` and ``queue_consumers``, reliability facts
    (``has_error_handling``, ``swallows_errors``, ``uses_wait_until``), plus
    ``missing_handlers`` (e.g. configured crons without a ``scheduled`` handler) and
    ``unconfigured_handlers``.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        kind: Optional handler kind filter ("fetch", "scheduled", "queue", "email", "tail").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_worker_entry_points(scope=scope, kind=kind)


@mcp.tool()
async def gristle_worker_secrets(
    scope: str | None = None,
    name: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """Audit Cloudflare Worker secret names declared against those referenced in code.

    Names and boolean provenance flags ONLY — never reads ``.dev.vars`` or stores/returns
    secret values. Reconciles TypeScript ``Env`` interfaces, ``.dev.vars.example`` templates,
    ``[[secrets_store_secrets]]``, secret-like entries placed in plaintext ``[vars]``, and
    production ``env.X`` / ``c.env.X`` reads, returning ``secrets``, ``declared_unreferenced``,
    ``referenced_undeclared``, ``plaintext_in_wrangler_vars``, ``declaration_drift``, and
    ``committed_dev_vars_scopes``.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        name: Optional secret name filter (e.g. "AUTH_SIGNING_SECRET").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_worker_secrets(scope=scope, name=name)


@mcp.tool()
async def gristle_durable_objects(
    scope: str | None = None,
    class_name: str | None = None,
    env: str | None = None,
    repo_id: str | None = None,
) -> dict:
    """Audit Cloudflare Durable Object classes against wrangler ``[[migrations]]`` and ``main`` exports.

    Reconciles concrete Durable Object classes in production code, named exports from each
    Worker's ``main`` entrypoint (including workspace packages and tsconfig path aliases),
    ``[durable_objects]`` bindings (distinguishing local, ``<name>-<env>``, and cross-Worker
    ``script_name`` bindings), and per-environment ordered ``[[migrations]]`` entries
    (``new_classes``, ``new_sqlite_classes``, ``renamed_classes``, ``deleted_classes``,
    ``transferred_classes``). Reports ``unmigrated_classes``, ``missing_classes``,
    ``not_exported_from_main``, ``deleted_still_referenced``, ``renamed_still_referenced``,
    ``unbound_classes``, and ``migration_issues``.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        class_name: Optional Durable Object class name filter (e.g. "TaskRoom").
        env: Optional Wrangler environment filter (e.g. "" for top-level, "staging").
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_durable_objects(scope=scope, class_name=class_name, env=env)


@mcp.tool()
async def gristle_d1_queries(
    scope: str | None = None,
    binding_name: str | None = None,
    operation: str | None = None,
    table: str | None = None,
    injectable: bool | None = None,
    unresolved: bool | None = None,
    in_loop: bool | None = None,
    has_limit: bool | None = None,
    repo_id: str | None = None,
) -> dict:
    """Inspect Cloudflare D1 SQL queries extracted from production Worker code.

    Reports each D1 ``.prepare()`` / ``.exec()`` / ``.batch()`` query (including through
    destructured bindings, local aliases like ``const db = env.DB``, and ``D1Database``-typed
    parameters) with its normalized ``sql_text`` (interpolations marked ``${0}``, ``${1}``, ...),
    ``sql_resolved`` (``false`` when SQL cannot be statically resolved — never counted as safe),
    per-interpolation classification (``identifier_helper``, ``fixed_column_list``, ``constant``,
    ``unverified_helper``, ``raw_variable``), ``is_injectable`` (true when a raw variable or
    unverified helper reaches the SQL text), ``.bind()`` count against ``?``/``?NNN``
    placeholders, ``operation``, ``tables_read`` / ``tables_written`` (``unknown`` when
    interpolated), ``has_limit``, and ``in_loop``.

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        binding_name: Optional D1 binding name filter (e.g. "DB").
        operation: Optional SQL operation filter ("select", "insert", "update", "delete", "other").
        table: Optional table name filter (matches either ``tables_read`` or ``tables_written``).
        injectable: Optional boolean filter for queries with raw-variable or unverified-helper
            interpolation (``False`` returns only resolved safe queries).
        unresolved: Optional boolean filter for queries whose SQL text could not be resolved
            (``True`` returns ``sql_resolved = false`` queries).
        in_loop: Optional boolean filter for queries executing inside a loop.
        has_limit: Optional boolean filter for queries carrying a SQL ``LIMIT`` clause.
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_d1_queries(
        scope=scope,
        binding_name=binding_name,
        operation=operation,
        table=table,
        injectable=injectable,
        unresolved=unresolved,
        in_loop=in_loop,
        has_limit=has_limit,
    )


@mcp.tool()
async def gristle_d1_tables(
    scope: str | None = None,
    binding_name: str | None = None,
    table: str | None = None,
    unresolved: bool | None = None,
    repo_id: str | None = None,
) -> dict:
    """Inspect Cloudflare D1 database tables, columns, indexes, and query links replayed from SQL migrations.

    Replays migration files in each canonical D1 binding's ``migrations_dir`` (defaulting to
    ``migrations/``, with optional ``migrations_pattern`` support) using Wrangler's numeric-then-lexical
    migration ordering and case-sensitive ``.sql`` matching (``CREATE TABLE``,
    ``ALTER TABLE ADD/RENAME/DROP COLUMN``, ``ALTER TABLE RENAME TO``, ``CREATE INDEX``,
    ``DROP INDEX``, ``DROP TABLE``). Replays one canonical binding per name per ``WorkerConfig``
    (preferring top-level ``[[d1_databases]]``; env-specific ``migrations_dir`` overrides on
    ``[env.<name>].d1_databases`` are not separately replayed when a top-level binding with the
    same name exists).

    Also reports ``dropped_tables``, ``unresolved_migrations`` (unknown, oversized, or unparseable
    SQL — never guessed), ``missing_tables`` (concrete tables referenced by ``D1Query`` nodes when
    ``migrations_resolved`` is ``true``), ``unverified_tables`` (concrete table names referenced
    when migration replay is incomplete or matching an unresolved ``CREATE``), and
    ``unknown_table_queries`` (queries with interpolated table names).

    Args:
        scope: Optional folder scope filter (e.g. ".", "apps/worker").
        binding_name: Optional D1 binding name filter (e.g. "DB").
        table: Optional case-insensitive table name filter.
        unresolved: Optional boolean filter for tables with ``sql_resolved = false``.
        repo_id: Repository identifier (optional, uses most recent if omitted).
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": "No repository ingested. Call gristle_ingest first."}

    return engine.get_d1_tables(
        scope=scope,
        binding_name=binding_name,
        table=table,
        unresolved=unresolved,
    )


@mcp.tool()
async def gristle_subgraph(
    view: Literal["call_hierarchy", "blast_radius", "request_trace", "component_tree"],
    center: str | None = None,
    depth: int = 2,
    edge_types: list[str] | None = None,
    repo_id: str | None = None,
    models_only: bool = False,
) -> dict:
    """Return a {nodes, edges, meta} subgraph for a code-visualization VIEW.

    Use this to SEE relationships, not just list them — the JSON is directly
    renderable (and `gristle viz` will turn the same data into a shareable HTML
    file in a later release):

    - call_hierarchy — who calls X and what X calls, transitively (center required)
    - blast_radius   — what breaks if X changes; includes covering tests + routes
    - request_trace  — HTTP route -> handler -> functions -> DB (table models AND
                       stored-procedure DBFunctions via CALLS_RPC), end to end
                       (center optional: a route path/id, or omit for all routes;
                       pass models_only=true to prune to just the route->DB paths).
                       Follows JSX RENDERS too, so a page component traces through
                       the child components it renders down to their data access.
    - component_tree — the JSX render tree around a component X: what X renders
                       (children, transitively) and what renders X (parents). Center
                       required — a component function id or qualified_name.

    Each node carries {id, label, props}; each edge {source, target, type} plus
    edge metadata where it applies (CALLS `resolution` confidence, USES_MODEL
    read/write `access`). `center` accepts a business id (func::…) or a
    qualified_name. Returns meta.truncated when the result was capped at
    GRISTLE_VIZ_MAX_NODES.

    OUTPUT SIZE: this is a rendering payload — at the default 300-node cap it can
    run to tens of thousands of tokens on a large repo. If you're READING the
    result rather than rendering it, keep it small: depth=1, a specific center,
    and models_only=true for request_trace. For "who calls X / what breaks"
    questions prefer gristle_impact or gristle_change_impact, which return capped,
    summarized lists instead of a full graph.

    Args:
        view: Which subgraph to build (see above).
        center: Focal function/route — business id or qualified_name (path for routes).
        depth: Traversal depth, clamped to 1..4.
        edge_types: Override which edge types appear (defaults to the view's set).
        repo_id: Repository identifier (uses most recent if omitted).
        models_only: request_trace only — prune to nodes on a path to a DB Model.
    """
    engine = _resolve_engine(repo_id)
    if engine is None:
        return {"error": f"Repo '{repo_id or '(default)'}' not found. Call gristle_ingest first."}

    return engine.get_subgraph(view=view, center=center, depth=depth, edge_types=edge_types, models_only=models_only)


# ======================================================================
# Resources
# ======================================================================


@mcp.resource(
    "gristle://repos",
    name="Ingested Repositories",
    description="List of all currently ingested repositories",
    mime_type="application/json",
)
async def list_repos() -> str:
    repos: list[dict[str, Any]] = []
    for rid, engine in _engines.items():
        repos.append({"repo_id": rid, "repo_path": engine.repo_path, "loaded": True})
    # Also surface graphs that exist in FalkorDB but aren't loaded in this
    # process (e.g. ingested before a restart) so they're discoverable — with
    # their identity metadata, so they aren't just opaque hashes.
    try:
        loaded_graph_names = {e.graph.graph_name for e in _engines.values()}
        probe = GraphClient(
            host=settings.falkordb_host,
            port=settings.falkordb_port,
            password=settings.falkordb_password,
        )
        for entry in probe.describe_gristle_graphs():
            if entry["graph"] not in loaded_graph_names:
                repos.append({**entry, "loaded": False})
    except Exception:
        logger.debug("Could not enumerate FalkorDB graphs", exc_info=True)
    return json.dumps(repos, indent=2)


@mcp.resource(
    "gristle://repos/{repo_id}/overview",
    name="Repository Overview",
    description="Statistics and structure for a specific repo",
    mime_type="application/json",
)
async def repo_overview(repo_id: str) -> str:
    engine = _resolve_engine(repo_id)
    if engine is None:
        return json.dumps({"error": f"Repo '{repo_id}' not found."})
    return json.dumps(engine.get_repo_overview(), indent=2, default=str)


# ======================================================================
# Helpers
# ======================================================================


def _resolve_engine(repo_id: str | None) -> QueryEngine | None:
    """Resolve a repo_id to a QueryEngine, defaulting to the last ingested.

    If the repo isn't loaded in this process but its graph still exists in
    FalkorDB (e.g. after a server restart), rehydrate a read-only engine from it
    instead of reporting "not ingested" and forcing a destructive re-ingest.
    """
    if repo_id:
        engine = _engines.get(repo_id)
        if engine is None:
            engine = _rehydrate_engine(repo_id)
        return engine
    if _engines:
        # Return the most recently added
        return list(_engines.values())[-1]
    return None


def _rehydrate_engine(repo_id: str) -> QueryEngine | None:
    """Rebuild a QueryEngine from an existing FalkorDB graph, or None if absent."""
    try:
        graph = GraphClient(
            host=settings.falkordb_host,
            port=settings.falkordb_port,
            repo_id=repo_id,
            password=settings.falkordb_password,
        )
        if not graph.graph_exists():
            return None
    except RedisConnectionError:
        # FalkorDB unreachable (the client connects eagerly on construction): we
        # can't rehydrate, so treat the repo as unavailable (None) rather than
        # letting the error escape — callers like the repo_overview resource
        # aren't wrapped by the tool error boundary.
        logger.debug("FalkorDB unreachable while rehydrating '%s'; treating as unavailable", repo_id)
        return None
    repo_path: str | None = None
    try:
        rows = graph.execute("MATCH (s:Snapshot) RETURN s.repo_path AS p ORDER BY s.captured_at DESC LIMIT 1").records
        if rows and rows[0].get("p"):
            repo_path = rows[0]["p"]
    except Exception:
        logger.debug("Could not read repo_path from snapshot for %s", repo_id, exc_info=True)
    engine = QueryEngine(graph, repo_path=repo_path)
    _engines[repo_id] = engine
    logger.info("Rehydrated engine for repo '%s' from existing FalkorDB graph", repo_id)
    return engine


# ======================================================================
# Entry point
# ======================================================================


def main():
    from gristle.logging import configure_logging

    transport = settings.transport
    if transport not in ("stdio", "streamable-http"):
        raise SystemExit(f"Unknown transport: {transport}. Use 'stdio' or 'streamable-http'.")

    configure_logging(transport)
    logger.info("Starting Gristle MCP server (transport=%s)", transport)
    mcp.run(transport=cast("Literal['stdio', 'streamable-http']", transport))


if __name__ == "__main__":
    main()
