"""Ingestion pipeline: parse source files and build the code graph."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gristle.config import settings
from gristle.graph.schema import ensure_schema
from gristle.ingestion.batch import BatchCollector
from gristle.ingestion.textio import read_text_file
from gristle.ingestion.walker import WalkedFile, walk_config_files, walk_repo
from gristle.logging import Timer
from gristle.models import AUTH_MIDDLEWARE_KEYWORDS, RESOLUTION_RANK, ParsedFunction, auth_name_verdict, mentions_auth
from gristle.parsers.config import parse_config_file
from gristle.parsers.markdown import MarkdownParser
from gristle.parsers.registry import ParserRegistry

if TYPE_CHECKING:
    from gristle.graph.client import GraphClient
    from gristle.models import (
        CodeReference,
        ParsedClass,
        ParsedFile,
        ParsedImport,
        ParsedRoute,
        ParsedRouterMount,
        ParsedTestCase,
        ParsedVariable,
    )

logger = logging.getLogger(__name__)

_FILE_URL_RE = re.compile(r"file://[^\s'\"`<>|;,)\]]+", re.IGNORECASE)
_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>|;,)\]]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s'\"`<>|;,)\]]+")
_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])~[\\/][^\s'\"`<>|;,)\]]*")
_POSIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./:-])/(?:[^\s/'\"`<>|;,)\]]+/)+[^\s/'\"`<>|;,)\]]*")


def _sanitize_error_reason(exc: Exception, repo_path: str = "", *, max_len: int = 200) -> str:
    """Format an exception for caller-facing diagnostics without leaking absolute host paths.

    For ``OSError``, uses ``exc.strerror`` (omitting ``exc.filename``). For other errors,
    strips any forms of *repo_path*, ``file://`` URLs, Windows/UNC paths, home-relative
    ``~/...`` paths, and any multi-segment POSIX paths (``/seg/seg...``), collapses
    whitespace, and truncates to *max_len* characters.
    """
    exc_type = type(exc).__name__
    if isinstance(exc, OSError) and exc.strerror:
        detail = " ".join(exc.strerror.split())
        if len(detail) > max_len:
            detail = detail[: max_len - 3].rstrip() + "..."
        return f"{exc_type}: {detail}"

    msg = str(exc)
    # Strip file:// URLs whole before repo/drive substitutions so `file:///C:/...` is never mangled.
    msg = _FILE_URL_RE.sub("<path>", msg)
    if repo_path:
        raw_variants: set[str] = set()
        for candidate in (repo_path, str(Path(repo_path).resolve())):
            cleaned = candidate.rstrip("/\\")
            if not cleaned:
                continue
            raw_variants.add(cleaned)
            raw_variants.add(cleaned.replace("\\", "/"))
            raw_variants.add(cleaned.replace("/", "\\"))
        for prefix in sorted(raw_variants, key=len, reverse=True):
            flags = re.IGNORECASE if (os.name == "nt" or (len(prefix) >= 2 and prefix[1] == ":")) else 0
            # Strip `<repo>/` or `<repo>\` to leave the relative path; replace bare `<repo>` with `<repo>`.
            msg = re.sub(re.escape(prefix) + r"[\\/]+", "", msg, flags=flags)
            msg = re.sub(re.escape(prefix), "<repo>", msg, flags=flags)

    msg = _WIN_ABS_PATH_RE.sub("<path>", msg)
    msg = _UNC_PATH_RE.sub("<path>", msg)
    msg = _HOME_PATH_RE.sub("<path>", msg)
    msg = _POSIX_ABS_PATH_RE.sub("<path>", msg)
    msg = " ".join(msg.split())
    if len(msg) > max_len:
        msg = msg[: max_len - 3].rstrip() + "..."
    return f"{exc_type}: {msg}" if msg else exc_type


def compute_ingest_status(result: Any) -> str:
    """Return ``'success'``, ``'partial'``, or ``'failed'`` for an ingestion result.

    - ``'failed'``: at least one source file failed to read/parse/build
      (``source_files_unparsed > 0``) and no source files were processed
      (``files_processed == 0``). Doc-only failures never trigger ``'failed'``.
    - ``'partial'``: at least one source or doc file failed (``files_unparsed > 0``)
      without meeting the ``'failed'`` condition.
    - ``'success'``: no files failed to read/parse/build (``files_unparsed == 0``).
    """
    unparsed = getattr(result, "files_unparsed", 0)
    docs_unparsed = getattr(result, "docs_unparsed", 0)
    processed = getattr(result, "files_processed", 0)
    unparsed_count = unparsed if isinstance(unparsed, int) else 0
    docs_unparsed_count = docs_unparsed if isinstance(docs_unparsed, int) else 0
    processed_count = processed if isinstance(processed, int) else 0
    source_unparsed = max(0, unparsed_count - docs_unparsed_count)
    if source_unparsed > 0 and processed_count == 0:
        return "failed"
    if unparsed_count > 0:
        return "partial"
    return "success"


@dataclass
class IngestionResult:
    repo_id: str
    repo_path: str
    files_processed: int = 0
    files_skipped: int = 0
    # Source or doc files that failed to read, parse, or build graph nodes (path + reason, optional stale flag)
    files_unparsed: int = 0
    docs_unparsed: int = 0
    unparsed_files: list[dict[str, Any]] = field(default_factory=list)
    # Source files left out of the graph because they exceed max_file_size_bytes
    files_too_large: list[str] = field(default_factory=list)
    docs_processed: int = 0
    nodes_created: int = 0
    relationships_created: int = 0
    doc_references_total: int = 0
    doc_references_resolved: int = 0
    routes_found: int = 0
    components_found: int = 0
    test_files_found: int = 0
    test_cases_found: int = 0
    todos_found: int = 0
    dependencies_found: int = 0
    dependencies_outdated: int = 0
    dependencies_vulnerable: int = 0
    test_coverage_edges: int = 0
    config_files_processed: int = 0
    env_vars_found: int = 0
    models_found: int = 0
    model_fields_found: int = 0
    model_relations_found: int = 0
    platforms_found: int = 0
    worker_configs_found: int = 0
    bindings_found: int = 0
    binding_uses_found: int = 0
    worker_entry_points_found: int = 0
    worker_secrets_found: int = 0
    durable_objects_found: int = 0
    do_migrations_found: int = 0
    d1_tables_found: int = 0
    d1_columns_found: int = 0
    d1_queries_found: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        """Overall ingest outcome: ``'success'``, ``'partial'``, or ``'failed'``."""
        return compute_ingest_status(self)


class IngestionPipeline:
    """Orchestrates parsing source files and building the FalkorDB graph."""

    _DOC_EXTENSIONS = frozenset({"md", "mdx"})

    # Path patterns indicating documentation, storybook, design mockup, or fixture dirs
    _DOC_PATH_RE = re.compile(
        r"(?:^|/)"
        r"(?:docs?|stories|storybook|archive|design|handoffs?|examples?|fixtures?|mocks?|__mocks__)"
        r"/",
        re.IGNORECASE,
    )

    def __init__(
        self,
        graph: GraphClient,
        registry: ParserRegistry | None = None,
        batch_size: int | None = None,
    ):
        self.graph = graph
        self.registry = registry or ParserRegistry().build_default()
        self._batch_size = batch_size or settings.ingestion_batch_size
        self._md_parser = MarkdownParser()
        # Maps qualified_name -> node id for cross-file call resolution
        self._id_map: dict[str, str] = {}
        # Maps file paths and entity names for document reference resolution
        self._name_to_id: dict[str, str] = {}  # short name -> node id
        # Case-insensitive version for fuzzy doc reference resolution
        self._name_lower_to_id: dict[str, str] = {}  # lowered name -> node id

        # --- Import-aware call resolution maps ---
        # qualified_name -> node_id (unique, no collisions)
        self._qualified_map: dict[str, str] = {}
        # short_name -> [node_ids] (all candidates for that name)
        self._short_to_candidates: dict[str, list[str]] = {}
        # file_path -> {local_name -> node_id} (entities defined per file)
        self._file_entities: dict[str, dict[str, str]] = {}
        # file_path -> {local_name -> node_id} (exported entities only)
        self._exported_file_entities: dict[str, dict[str, str]] = {}
        # class node ids whose kind is a concrete "class" (React class components can
        # render), NOT interface/type/enum. A JSX `<Foo/>` is never a TS type, so
        # render resolution accepts a Class target only if it's in this set.
        self._renderable_class_ids: set[str] = set()
        # Pre-built path resolution maps (populated during Phase 1)
        self._path_to_id: dict[str, str] = {}
        self._stem_to_id: dict[str, str] = {}
        self._dir_index_to_id: dict[str, str] = {}
        self._pymodule_to_id: dict[str, str] = {}
        self._source_roots: list[str] = []
        # Cache for import entity resolution (cleared per ingestion)
        self._import_cache: dict[str, dict[str, str]] = {}
        # file path -> names bound by imports that did NOT resolve to a repo file
        self._external_names_cache: dict[str, frozenset[str]] = {}
        # Track test file paths for TESTS edge resolution
        self._test_file_paths: set[str] = set()
        # file_path -> {imported_name -> dep_id} for external imports
        self._file_external_imports: dict[str, dict[str, str]] = {}
        # __init__.py path -> {name -> node_id} for re-exported entities
        self._init_reexport_entities: dict[str, dict[str, str]] = {}
        # Parsed files by path (for re-export resolution)
        self._parsed_files_by_path: dict[str, ParsedFile] = {}
        # route_id -> has_auth from the route's own file, before mount resolution adds
        # what it inherits; the watcher resets routes to it before re-resolving mounts
        self._route_own_auth: dict[str, bool] = {}
        # Inheritance chain: class_id -> [base_class_ids] (populated after Phase 2)
        self._class_bases: dict[str, list[str]] = {}
        # class_id -> {method_name -> func_id} for MRO-aware method resolution
        self._class_methods: dict[str, dict[str, str]] = {}
        # class_qualified_name -> {field_name -> type_expr} for field-receiver
        # call resolution (this.svc.method() via the field's declared type)
        self._class_field_types: dict[str, dict[str, str]] = {}
        # Fixture map: fixture_name -> func_id (for USES_FIXTURE edges)
        self._fixture_map: dict[str, str] = {}
        # Dependency version map: package_name -> version_string
        self._dependency_versions: dict[str, str] = {}
        # package name -> exact version a lockfile installs (what is actually running)
        self._dependency_resolved_versions: dict[str, str] = {}
        # Dependency ecosystem map: package_name -> "npm" | "PyPI"
        self._dependency_ecosystems: dict[str, str] = {}
        # In-memory call adjacency: caller_id -> [callee_id] (for TESTS_FUNCTION)
        self._calls_adjacency: dict[str, list[str]] = {}
        # Set of test function node IDs (is_test=true)
        self._test_func_ids: set[str] = set()
        # EnvVar tracking: env_var_name -> node_id (for USES_ENV resolution)
        self._env_var_ids: dict[str, str] = {}
        # Type flow: func_id -> typed_parameters list (for ACCEPTS resolution)
        self._func_typed_params: dict[str, list[tuple[str, str | None]]] = {}
        # Type flow: func_id -> return_type string (for RETURNS resolution)
        self._func_return_types: dict[str, str] = {}
        # Route auth: func_id -> decorators list (for has_auth resolution)
        self._func_decorators: dict[str, list[str]] = {}
        # Functions that read a request credential and reject with 401/403 (auth checks)
        self._auth_guard_ids: set[str] = set()
        # auth check id -> requests it lets through: [(methods or None for any, path pattern)]
        self._auth_exemptions: dict[str, list[tuple[frozenset[str] | None, str]]] = {}
        # Import resolution tracking: import_id -> resolved boolean
        self._import_resolved: dict[str, bool] = {}
        # Test file import targets: test_file_path -> set of production file_ids (JS/TS only)
        self._test_file_import_targets: dict[str, set[str]] = {}
        # App-level auth middleware paths: (path_pattern, source_file_path)
        self._auth_middleware_paths: list[tuple[str, str]] = []
        # Unlinked routes: (route_id, handler_name, file_path) for Phase 2 resolution
        self._unlinked_routes: list[tuple[str, str, str]] = []
        # Unlinked route middleware: (route_id, middleware_name, file_path)
        self._unlinked_middleware: list[tuple[str, str, str]] = []
        # PASSED_TO target IDs for is_callback batch update
        self._callback_target_ids: set[str] = set()
        # Reconciled Wrangler configs cached for incremental D1Query updates
        self._reconciled_worker_configs: list[Any] = []
        # Resolved wrangler `main` file paths cached for incremental Worker handler synthesis
        self._worker_main_files: set[str] = set()

    def _register_name(self, name: str, node_id: str) -> None:
        """Register a name in both exact and case-insensitive lookup maps."""
        self._name_to_id[name] = node_id
        self._name_lower_to_id[name.lower()] = node_id

    def ingest_repo(self, repo_path: str | Path) -> IngestionResult:
        """Full ingestion: walk, parse, and build the graph for a repository."""
        total_timer = Timer()
        total_timer.__enter__()

        repo_path = str(Path(repo_path).resolve())
        self._repo_path = repo_path  # recorded in snapshots for engine rehydration
        result = IngestionResult(
            repo_id=self.graph.repo_id,
            repo_path=repo_path,
        )

        # Capture snapshot of previous state before clearing
        previous_snapshot: dict[str, Any] | None = None
        try:
            check = self.graph.execute("MATCH (n) RETURN count(n) AS c")
            if check.records and check.records[0]["c"] > 0:
                previous_snapshot = self._capture_snapshot()
                # The commit the existing graph was built from, not the one about to be.
                last = self.graph.execute(
                    "MATCH (s:Snapshot) RETURN s.commit_sha AS c ORDER BY s.captured_at DESC LIMIT 1"
                ).records
                previous_snapshot["commit_sha"] = (last[0]["c"] if last else None) or ""
        except Exception:
            pass  # No previous graph — first ingestion

        # Clear any existing graph data for this repo
        self.graph.clear()
        ensure_schema(self.graph)
        self._id_map.clear()
        self._name_to_id.clear()
        self._name_lower_to_id.clear()
        self._qualified_map.clear()
        self._short_to_candidates.clear()
        self._file_entities.clear()
        self._exported_file_entities.clear()
        self._renderable_class_ids.clear()
        self._path_to_id.clear()
        self._stem_to_id.clear()
        self._dir_index_to_id.clear()
        self._pymodule_to_id.clear()
        self._source_roots.clear()
        self._import_cache.clear()
        self._external_names_cache.clear()
        self._test_file_paths.clear()
        self._file_external_imports.clear()
        self._init_reexport_entities.clear()
        self._parsed_files_by_path.clear()
        self._route_own_auth.clear()
        self._class_bases.clear()
        self._class_methods.clear()
        self._class_field_types.clear()
        self._fixture_map.clear()
        self._dependency_versions.clear()
        self._dependency_resolved_versions.clear()
        self._dependency_ecosystems.clear()
        self._calls_adjacency.clear()
        self._test_func_ids.clear()
        self._env_var_ids.clear()
        self._func_typed_params.clear()
        self._func_return_types.clear()
        self._func_decorators.clear()
        self._auth_guard_ids.clear()
        self._auth_exemptions.clear()
        self._import_resolved.clear()
        self._test_file_import_targets.clear()
        self._auth_middleware_paths.clear()
        self._unlinked_routes.clear()
        self._unlinked_middleware.clear()
        self._callback_target_ids.clear()
        self._reconciled_worker_configs.clear()
        self._worker_main_files.clear()

        # Walk and collect source files (include .prisma/.sql for schema extraction,
        # .css for design-token extraction)
        schema_extensions = frozenset({"prisma", "sql", "css"})
        files = walk_repo(
            repo_path, self.registry.supported_extensions | schema_extensions, too_large=result.files_too_large
        )
        logger.info("Found %d parseable files in %s", len(files), repo_path)
        if result.files_too_large:
            logger.warning(
                "Skipped %d source file(s) over %d bytes; they are not in the graph: %s",
                len(result.files_too_large),
                settings.max_file_size_bytes,
                ", ".join(result.files_too_large[:10]),
            )

        # Pre-collect wrangler configs so Phase 1 knows which files are Worker `main`
        # entry points (synthesizing inline scheduled/queue/email/fetch handlers into real
        # Function nodes before Phase 2 call resolution and Wrangler binding-use linking).
        wrangler_configs = None
        worker_main_files: set[str] = set()
        try:
            from gristle.ingestion.wrangler_extractor import collect_wrangler_configs
            from gristle.parsers.worker_entry_points import resolve_main_file

            wrangler_configs = collect_wrangler_configs(repo_path)
            if wrangler_configs:
                walked_paths = {wf.relative_path for wf in files}
                for wcfg in wrangler_configs:
                    if not wcfg.parse_error and wcfg.main_path:
                        resolved_main = resolve_main_file(wcfg.main_path, walked_paths)
                        if resolved_main:
                            worker_main_files.add(resolved_main)
            self._worker_main_files = set(worker_main_files)
        except Exception as e:
            logger.warning("Wrangler pre-scan failed: %s", e, exc_info=True)

        # Phase 1: Parse all files and build nodes
        with Timer() as phase1:
            parsed_files: list[ParsedFile] = []
            for wf in files:
                parsed = self._parse_and_build(
                    wf,
                    result,
                    is_worker_main=(wf.relative_path in worker_main_files),
                )
                if parsed:
                    parsed_files.append(parsed)

            # Detect Python source roots and register stripped module keys
            self._register_python_source_roots(parsed_files)

            # Store parsed files by path (for re-export resolution)
            for pf in parsed_files:
                self._parsed_files_by_path[pf.path] = pf

            # Build re-export maps for Python __init__.py files
            self._build_init_reexport_maps(parsed_files)

        logger.info(
            "Phase 1 complete: parsed %d files, built %d nodes",
            result.files_processed,
            result.nodes_created,
            extra={
                "event": "phase1_done",
                "duration_ms": phase1.ms,
                "repo_id": self.graph.repo_id,
                "files": result.files_processed,
                "nodes": result.nodes_created,
            },
        )

        # Extract dependency versions from manifest files
        self._extract_dependency_versions(repo_path)

        # Collect tsconfig/jsconfig path aliases for deterministic TS/JS imports
        self._collect_ts_path_aliases(repo_path)

        # Phase 2: Resolve cross-file call relationships
        rels_before = result.relationships_created
        with Timer() as phase2:
            self._resolve_calls(parsed_files, result)
            # Routes exist as nodes now; give mounted routers their prefix and inherited auth.
            self._resolve_router_mounts(parsed_files)

        logger.info(
            "Phase 2 complete: resolved %d relationships",
            result.relationships_created - rels_before,
            extra={
                "event": "phase2_done",
                "duration_ms": phase2.ms,
                "repo_id": self.graph.repo_id,
                "rels": result.relationships_created - rels_before,
            },
        )

        # Config phase: Walk config files, create EnvVar nodes, resolve USES_ENV edges.
        # Enrichment phases are isolated: a failure here is logged and recorded but
        # must not abort the whole ingest (the core graph from Phases 1-2 is intact).
        try:
            with Timer() as config_phase:
                self._process_config_files(repo_path, parsed_files, result)

            logger.info(
                "Config phase complete: %d config files, %d env vars",
                result.config_files_processed,
                result.env_vars_found,
                extra={
                    "event": "config_phase_done",
                    "duration_ms": config_phase.ms,
                    "repo_id": self.graph.repo_id,
                },
            )
        except Exception as e:
            logger.warning("Config phase failed: %s", e, exc_info=True)
            result.errors.append(f"Config phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Schema phase: Detect ORM models, Prisma schemas, Drizzle tables
        try:
            with Timer() as schema_phase:
                from gristle.ingestion.schema_extractor import SchemaExtractor

                extractor = SchemaExtractor(self.graph, dict(self._path_to_id))
                schema_result = extractor.extract(files, parsed_files)
                result.nodes_created += schema_result.nodes_created
                result.relationships_created += schema_result.relationships_created
                result.models_found = schema_result.models_found
                result.model_fields_found = schema_result.fields_found
                result.model_relations_found = schema_result.relations_found

            logger.info(
                "Schema phase complete: %d models, %d fields, %d relations",
                schema_result.models_found,
                schema_result.fields_found,
                schema_result.relations_found,
                extra={
                    "event": "schema_phase_done",
                    "duration_ms": schema_phase.ms,
                    "repo_id": self.graph.repo_id,
                },
            )
        except Exception as e:
            logger.warning("Schema phase failed: %s", e, exc_info=True)
            result.errors.append(f"Schema phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Flag phase: Detect feature flags (registry + DB migrations) and link the
        # code that checks them (Flag-[:GATES]->Function). Runs after the schema
        # phase so Function nodes exist for GATES to point at.
        try:
            with Timer() as flag_phase:
                from gristle.ingestion.flag_extractor import FlagExtractor

                flag_result = FlagExtractor(self.graph, dict(self._path_to_id)).extract(files, parsed_files)
                result.nodes_created += flag_result.nodes_created
                result.relationships_created += flag_result.relationships_created

            if flag_result.flags_found:
                logger.info(
                    "Flag phase complete: %d flags, %d gates (%d orphan checks)",
                    flag_result.flags_found,
                    flag_result.gates_created,
                    flag_result.orphan_checks,
                    extra={
                        "event": "flag_phase_done",
                        "duration_ms": flag_phase.ms,
                        "repo_id": self.graph.repo_id,
                    },
                )
        except Exception as e:
            logger.warning("Flag phase failed: %s", e, exc_info=True)
            result.errors.append(f"Flag phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Token phase: Detect design tokens (CSS custom properties in :root / Tailwind v4
        # @theme blocks) and create Token nodes. Isolated like the schema/flag phases.
        try:
            with Timer() as token_phase:
                from gristle.ingestion.token_extractor import TokenExtractor

                token_result = TokenExtractor(self.graph, dict(self._path_to_id)).extract(files, parsed_files)
                result.nodes_created += token_result.nodes_created
                result.relationships_created += token_result.relationships_created

            if token_result.tokens_found:
                logger.info(
                    "Token phase complete: %d design tokens, %d USES_TOKEN edges",
                    token_result.tokens_found,
                    token_result.uses_created,
                    extra={
                        "event": "token_phase_done",
                        "duration_ms": token_phase.ms,
                        "repo_id": self.graph.repo_id,
                    },
                )
        except Exception as e:
            logger.warning("Token phase failed: %s", e, exc_info=True)
            result.errors.append(f"Token phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Platform phase: Detect what the repository runs on per folder (config files first,
        # then structure, manifests, and imports) and write (Repository)-[:RUNS_ON]->(Platform).
        try:
            with Timer() as platform_phase:
                from gristle.ingestion.platform_extractor import PlatformExtractor

                platform_result = PlatformExtractor(self.graph, repo_path).extract(parsed_files)
                result.platforms_found = platform_result.platforms_found
                result.nodes_created += platform_result.nodes_created
                result.relationships_created += platform_result.relationships_created

            logger.info(
                "Platform phase complete: %d platform fact(s)",
                platform_result.platforms_found,
                extra={
                    "event": "platform_phase_done",
                    "duration_ms": platform_phase.ms,
                    "repo_id": self.graph.repo_id,
                },
            )
        except Exception as e:
            logger.warning("Platform phase failed: %s", e, exc_info=True)
            result.errors.append(f"Platform phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Wrangler phase: Parse wrangler.toml/json/jsonc files per folder, reconcile
        # declared bindings against TypeScript Env interfaces and code env.X/c.env.X uses,
        # reconcile Worker `main` entry points (fetch/scheduled/queue/email/tail), and write
        # WorkerConfig/Binding/WorkerEntryPoint nodes and edges.
        try:
            with Timer() as wrangler_phase:
                from gristle.ingestion.wrangler_extractor import WranglerExtractor

                wrangler_extractor = WranglerExtractor(self.graph, repo_path)
                wrangler_result = wrangler_extractor.extract(
                    parsed_files,
                    configs=wrangler_configs,
                    import_resolver=self._resolve_import_to_file_id,
                )
                self._reconciled_worker_configs = wrangler_extractor.last_reconciled_configs
                result.worker_configs_found = wrangler_result.worker_configs_found
                result.bindings_found = wrangler_result.bindings_found
                result.binding_uses_found = wrangler_result.binding_uses_created
                result.worker_entry_points_found = wrangler_result.entry_points_found
                result.worker_secrets_found = wrangler_result.secrets_found
                result.durable_objects_found = wrangler_result.durable_objects_found
                result.do_migrations_found = wrangler_result.do_migrations_found
                result.d1_tables_found = wrangler_result.d1_tables_found
                result.d1_columns_found = wrangler_result.d1_columns_found
                result.d1_queries_found = wrangler_result.d1_queries_found
                result.nodes_created += wrangler_result.nodes_created
                result.relationships_created += wrangler_result.relationships_created

            if wrangler_result.worker_configs_found:
                logger.info(
                    "Wrangler phase complete: %d worker config(s), %d binding(s), %d undeclared, "
                    "%d use(s), %d entry point(s), %d secret(s), %d durable object(s), "
                    "%d migration(s), %d d1 table(s), %d d1 column(s), %d d1 quer(ies)",
                    wrangler_result.worker_configs_found,
                    wrangler_result.bindings_found,
                    wrangler_result.undeclared_bindings_found,
                    wrangler_result.binding_uses_created,
                    wrangler_result.entry_points_found,
                    wrangler_result.secrets_found,
                    wrangler_result.durable_objects_found,
                    wrangler_result.do_migrations_found,
                    wrangler_result.d1_tables_found,
                    wrangler_result.d1_columns_found,
                    wrangler_result.d1_queries_found,
                    extra={
                        "event": "wrangler_phase_done",
                        "duration_ms": wrangler_phase.ms,
                        "repo_id": self.graph.repo_id,
                    },
                )
        except Exception as e:
            logger.warning("Wrangler phase failed: %s", e, exc_info=True)
            result.errors.append(f"Wrangler phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Phase 3: Walk and process documentation files
        try:
            with Timer() as phase3:
                doc_batch = BatchCollector(self.graph, self._batch_size)
                doc_files = walk_repo(repo_path, self._DOC_EXTENSIONS)
                for wf in doc_files:
                    self._process_document(wf, result, doc_batch)
                doc_counts = doc_batch.flush()
                result.nodes_created += doc_counts["nodes_created"]
                result.relationships_created += doc_counts["relationships_created"]

            logger.info(
                "Phase 3 complete: processed %d docs (%d/%d refs resolved)",
                result.docs_processed,
                result.doc_references_resolved,
                result.doc_references_total,
                extra={"event": "phase3_done", "duration_ms": phase3.ms, "repo_id": self.graph.repo_id},
            )
        except Exception as e:
            logger.warning("Doc phase failed: %s", e, exc_info=True)
            result.errors.append(f"Doc phase failed: {_sanitize_error_reason(e, repo_path)}")

        # Write snapshots for changelog generation
        try:
            if previous_snapshot:
                self._write_snapshot(previous_snapshot)
            current_snapshot = self._capture_snapshot()
            # What gristle_repos compares against the checkout's HEAD to report staleness.
            from gristle.graph.client import GraphClient as _GraphClient

            current_snapshot["commit_sha"] = _GraphClient.head_commit(repo_path) or ""
            self._write_snapshot(current_snapshot)
        except Exception:
            logger.debug("Failed to write snapshots", exc_info=True)

        total_timer.__exit__(None, None, None)
        logger.info(
            "Ingestion complete: %d files (%d unparsed), %d docs, %d nodes, %d relationships in %.1fs",
            result.files_processed,
            result.files_unparsed,
            result.docs_processed,
            result.nodes_created,
            result.relationships_created,
            total_timer.ms / 1000,
            extra={
                "event": "ingestion_done",
                "duration_ms": total_timer.ms,
                "repo_id": self.graph.repo_id,
                "files": result.files_processed,
                "files_unparsed": result.files_unparsed,
                "nodes": result.nodes_created,
                "rels": result.relationships_created,
            },
        )
        return result

    def update_file(self, repo_path: str, relative_path: str) -> IngestionResult:
        """Re-index a single file (for incremental updates).

        Deletes old nodes, re-parses, rebuilds nodes, re-resolves the edges
        going OUT of the updated file (CALLS, INHERITS_FROM, IMPORTS, ACCEPTS,
        RETURNS, TESTS), restores the edges other files hold INTO it, and re-runs
        router mount resolution (routes' full_path and inherited auth).
        Requires that in-memory maps were populated by a prior full ingestion.

        Not rebuilt here, so absent for the file until the next full ingest: its
        edges to Dependency nodes (DEPENDS_ON, USES_DEPENDENCY) and anything the
        later phases add (env vars, models, flags, tokens).
        """
        result = IngestionResult(repo_id=self.graph.repo_id, repo_path=repo_path)
        norm_rel = relative_path.replace("\\", "/")

        # D1 SQL migration file edits/additions/deletions replay the owning D1 binding's
        # migrations_dir, replace its D1Table/D1Column nodes, and re-link D1Query edges.
        if norm_rel.lower().endswith(".sql"):
            self._refresh_d1_tables_for_migration(repo_path, norm_rel, result)
            return result

        abs_path = os.path.join(repo_path, relative_path)

        # 1. File deletion: remove old nodes + maps and refresh router mounts.
        if not os.path.exists(abs_path):
            self._delete_file_nodes(relative_path)
            self._purge_maps_for_file(relative_path)
            logger.info("Deleted from graph: %s", relative_path)
            self._refresh_router_mounts()
            return result

        # 2. Read and parse BEFORE touching existing graph nodes, so a read/parse
        # failure preserves the file's previous nodes and incoming edges intact.
        had_existing = relative_path in self._parsed_files_by_path or self._file_exists_in_graph(relative_path)
        try:
            content = read_text_file(abs_path)
        except OSError as e:
            logger.warning("Cannot read %s for update: %s", relative_path, e)
            reason = _sanitize_error_reason(e, repo_path)
            self._record_unparsed(
                result,
                relative_path,
                reason,
                error_message=f"Read error {relative_path}: {reason}",
                stale=had_existing,
            )
            return result

        try:
            parsed = self.registry.parse_file(relative_path, content)
        except Exception as e:
            logger.warning("Parse error %s during update: %s", relative_path, e)
            reason = _sanitize_error_reason(e, repo_path)
            self._record_unparsed(
                result,
                relative_path,
                reason,
                error_message=f"Parse error {relative_path}: {reason}",
                stale=had_existing,
            )
            return result

        if parsed is None:
            self._delete_file_nodes(relative_path)
            self._purge_maps_for_file(relative_path)
            result.files_skipped += 1
            self._refresh_router_mounts()
            return result

        if (
            not parsed.is_test_file
            and parsed.language in ("typescript", "javascript")
            and self._is_worker_main_file(parsed.path)
        ):
            try:
                from gristle.parsers.worker_entry_points import extract_worker_main_handlers

                extract_worker_main_handlers(parsed.path, content, parsed)
            except Exception as e:
                logger.warning("Worker main handler extraction failed for %s: %s", parsed.path, e)

        # 3. Swap: capture incoming edges and previous parsed state, delete old nodes,
        # rebuild from *parsed*, and roll back to previous state if building fails.
        prev_parsed = self._parsed_files_by_path.get(relative_path)
        incoming = self._capture_incoming_edges(relative_path)
        self._delete_file_nodes(relative_path)
        self._purge_maps_for_file(relative_path)

        try:
            self._write_parsed_file_and_edges(repo_path, parsed, incoming, result)
        except Exception as e:
            logger.warning("Graph build error %s during update: %s", relative_path, e)
            self._cleanup_partial_file(relative_path)
            result.nodes_created = 0
            result.relationships_created = 0
            restored = False
            if prev_parsed is not None:
                try:
                    rollback_result = IngestionResult(repo_id=self.graph.repo_id, repo_path=repo_path)
                    self._write_parsed_file_and_edges(repo_path, prev_parsed, incoming, rollback_result)
                    restored = True
                except Exception as restore_err:
                    logger.warning("Failed to restore previous graph state for %s: %s", relative_path, restore_err)
                    self._cleanup_partial_file(relative_path)
            reason = _sanitize_error_reason(e, repo_path)
            self._record_unparsed(
                result,
                relative_path,
                reason,
                error_message=f"Build error {relative_path}: {reason}",
                stale=restored,
            )
            self._refresh_router_mounts()
            return result

        result.files_processed += 1
        self._refresh_router_mounts()

        logger.info(
            "Updated %s: %d nodes, %d rels",
            relative_path,
            result.nodes_created,
            result.relationships_created,
        )
        return result

    def _file_exists_in_graph(self, file_path: str) -> bool:
        """True when a ``File`` node for *file_path* currently exists in the graph."""
        try:
            res = self.graph.execute("MATCH (f:File) WHERE f.path = $fp RETURN f.id LIMIT 1", {"fp": file_path})
            return bool(res.records)
        except Exception:
            return False

    def _cleanup_partial_file(self, file_path: str) -> None:
        """Remove any half-built graph nodes and in-memory maps for a file whose build failed."""
        try:
            self._delete_file_nodes(file_path)
        except Exception as cleanup_err:
            logger.warning("Failed to clean up partial graph nodes for %s: %s", file_path, cleanup_err)
        self._purge_maps_for_file(file_path)

    def _write_parsed_file_and_edges(
        self,
        repo_path: str,
        parsed: ParsedFile,
        incoming: list[dict[str, Any]],
        result: IngestionResult,
    ) -> None:
        """Build graph nodes, outgoing edges, incoming edges, and D1 queries for one updated file."""
        relative_path = parsed.path
        self._build_file_graph(parsed, result)
        self._parsed_files_by_path[parsed.path] = parsed

        # Re-resolve cross-file edges for this file
        self._import_cache.pop(relative_path, None)  # invalidate cache
        # A new/changed file can make another file's import resolvable.
        self._external_names_cache.clear()

        # Buffer CALLS/TESTS edges; INHERITS_FROM and IMPORTS below are written
        # directly via the graph client (single-file incremental path, not bulk).
        batch = BatchCollector(self.graph, self._batch_size)

        # CALLS: resolve calls in this file's functions
        for func in parsed.functions:
            self._resolve_function_calls(func, parsed, batch)
        for cls in parsed.classes:
            for method in cls.methods:
                self._resolve_function_calls(method, parsed, batch)
            # INHERITS_FROM
            class_id = f"class::{cls.qualified_name}"
            for base_name in cls.bases:
                base_id = self._resolve_base(base_name, parsed)
                if base_id:
                    self.graph.create_relationship(class_id, base_id, "INHERITS_FROM")
                    result.relationships_created += 1

        # IMPORTS: resolve this file's imports to other files
        file_id = f"file::{parsed.path}"
        file_dir = parsed.path.replace("\\", "/")
        file_dir = file_dir.rsplit("/", 1)[0] if "/" in file_dir else ""
        # target -> whether every import of it is `import type` (as _resolve_imports marks it)
        import_targets: dict[str, bool] = {}
        for imp in parsed.imports:
            target_id = self._resolve_single_import(
                imp,
                file_dir,
                parsed.language,
                self._path_to_id,
                self._stem_to_id,
                self._dir_index_to_id,
                self._pymodule_to_id,
                self._source_roots,
            )
            if target_id and target_id != file_id:
                import_targets[target_id] = import_targets.get(target_id, True) and imp.is_type_only
        for target_id, type_only in import_targets.items():
            self.graph.merge_relationship(file_id, target_id, "IMPORTS", {"type_only": type_only})
            result.relationships_created += 1

        # ACCEPTS / RETURNS: this file's functions to the types they take and return
        self._resolve_type_edges([parsed], batch)

        # TESTS: if this is a test file, create TESTS edges
        if parsed.is_test_file:
            self._resolve_test_edges([parsed], result, batch)

        # Flush buffered CALLS/TESTS edges for this file
        counts = batch.flush()
        result.nodes_created += counts["nodes_created"]
        result.relationships_created += counts["relationships_created"]

        # Put back the edges other files hold into this file's entities.
        self._restore_incoming_edges(parsed, incoming, result)

        # Re-extract and re-link D1Query nodes for this file (stale ones were deleted above).
        self._refresh_d1_queries_for_file(repo_path, parsed, result)

    def _is_worker_main_file(self, file_path: str) -> bool:
        """True when *file_path* is a wrangler ``main`` entry file."""
        if file_path in self._worker_main_files:
            return True
        if self._worker_main_files:
            return False
        try:
            from gristle.parsers.worker_entry_points import resolve_main_file

            rows = self.graph.execute(
                "MATCH (w:WorkerConfig) WHERE coalesce(w.main_path, '') <> '' RETURN w.main_path AS mp"
            ).records
            for row in rows:
                mp = row.get("mp") or ""
                if mp and resolve_main_file(mp, {file_path}) == file_path:
                    return True
        except Exception:
            return False
        return False

    def _refresh_d1_tables_for_migration(
        self,
        repo_path: str,
        migration_path: str,
        result: IngestionResult,
    ) -> None:
        """Replay D1 migrations and re-link ``D1Query`` edges when a ``.sql`` file changes."""
        try:
            from gristle.ingestion.wrangler_extractor import WranglerExtractor

            counts = WranglerExtractor(self.graph, repo_path).refresh_d1_tables_for_migration(
                migration_path,
                reconciled_configs=self._reconciled_worker_configs or None,
            )
            result.nodes_created += counts["nodes_created"]
            result.relationships_created += counts["relationships_created"]
        except Exception as e:
            logger.warning("Failed to refresh D1 tables for %s: %s", migration_path, e)

    def _refresh_d1_queries_for_file(
        self,
        repo_path: str,
        parsed: ParsedFile,
        result: IngestionResult,
    ) -> None:
        """Re-extract and link ``D1Query`` nodes for one incrementally updated file."""
        if parsed.is_test_file or not parsed.d1_queries:
            return
        try:
            from gristle.ingestion.wrangler_extractor import WranglerExtractor

            counts = WranglerExtractor(self.graph, repo_path).refresh_d1_queries_for_file(
                parsed,
                reconciled_configs=self._reconciled_worker_configs or None,
            )
            result.nodes_created += counts["nodes_created"]
            result.relationships_created += counts["relationships_created"]
        except Exception as e:
            logger.warning("Failed to refresh D1 queries for %s: %s", parsed.path, e)

    def _refresh_router_mounts(self) -> None:
        """Re-resolve router mounts after an incremental update.

        A route's full URL and the auth it inherits come from where its router is
        mounted, often another file, and mount resolution only ever adds auth. So
        every route is first reset to what its own file gives it; otherwise removing
        an auth ``.use()`` or a mount would leave routes in other files authenticated
        or prefixed until the next full ingest.
        """
        items = [{"id": rid, "has_auth": own} for rid, own in self._route_own_auth.items()]
        for i in range(0, len(items), self._batch_size):
            self.graph.execute(
                "UNWIND $items AS item MATCH (r:Route) WHERE r.id = item.id "
                "SET r.has_auth = item.has_auth, r.full_path = r.path",
                {"items": items[i : i + self._batch_size]},
            )
        all_parsed = list(self._parsed_files_by_path.values())
        if any(pf.routes for pf in all_parsed):
            self._resolve_router_mounts(all_parsed)

    def _purge_maps_for_file(self, file_path: str) -> None:
        """Remove a file's entries from in-memory resolution maps."""
        file_id = f"file::{file_path}"
        entity_marker = f"::{file_path}::"
        qn_prefix = f"{file_path}::"

        # A deleted or failed file must stop taking part in cross-file resolution.
        self._parsed_files_by_path.pop(file_path, None)
        route_prefix = f"route::{file_path}::"
        for route_id in [rid for rid in self._route_own_auth if rid.startswith(route_prefix)]:
            del self._route_own_auth[route_id]

        # Remove entities defined in this file
        old_entities = self._file_entities.pop(file_path, {})
        self._exported_file_entities.pop(file_path, None)
        self._file_external_imports.pop(file_path, None)
        self._import_cache.pop(file_path, None)

        # Remove from qualified_map and short_to_candidates
        for local_name, node_id in old_entities.items():
            qn = node_id.split("::", 1)[1] if "::" in node_id else None
            if qn and qn in self._qualified_map:
                del self._qualified_map[qn]
            candidates = self._short_to_candidates.get(local_name)
            if candidates and node_id in candidates:
                candidates.remove(node_id)
                if not candidates:
                    del self._short_to_candidates[local_name]
            self._renderable_class_ids.discard(node_id)

        for qn in [k for k in self._qualified_map if k.startswith(qn_prefix)]:
            del self._qualified_map[qn]
        for short, cands in list(self._short_to_candidates.items()):
            remaining = [nid for nid in cands if entity_marker not in nid]
            if remaining:
                self._short_to_candidates[short] = remaining
            else:
                del self._short_to_candidates[short]
        self._renderable_class_ids = {cid for cid in self._renderable_class_ids if entity_marker not in cid}

        # Remove path, name, and ID lookup entries pointing to this file or its entities
        for path_map in (self._path_to_id, self._stem_to_id, self._dir_index_to_id, self._pymodule_to_id):
            for k in [k for k, v in path_map.items() if v == file_id]:
                del path_map[k]
        for lookup_map in (self._id_map, self._name_to_id, self._name_lower_to_id):
            for k in [k for k, v in lookup_map.items() if v == file_id or entity_marker in v]:
                del lookup_map[k]

        # Remove class, fixture, auth, route, and test tracking for this file
        class_prefix = f"class::{file_path}::"
        for class_map in (self._class_methods, self._class_bases):
            for cid in [k for k in class_map if k.startswith(class_prefix)]:
                del class_map[cid]
        for qn in [k for k in self._class_field_types if k.startswith(qn_prefix)]:
            del self._class_field_types[qn]

        func_prefix = f"func::{file_path}::"
        for fname in [k for k, v in self._fixture_map.items() if v.startswith(func_prefix)]:
            del self._fixture_map[fname]
        self._test_file_paths.discard(file_path)
        self._test_func_ids = {fid for fid in self._test_func_ids if not fid.startswith(func_prefix)}

        for recorded in (self._func_return_types, self._func_typed_params, self._func_decorators):
            for func_id in [fid for fid in recorded if fid.startswith(func_prefix)]:
                del recorded[func_id]

        var_prefix = f"var::{file_path}::"
        self._auth_guard_ids = {gid for gid in self._auth_guard_ids if not gid.startswith((func_prefix, var_prefix))}
        for gid in [k for k in self._auth_exemptions if k.startswith((func_prefix, var_prefix))]:
            del self._auth_exemptions[gid]

        self._auth_middleware_paths = [(p, fp) for p, fp in self._auth_middleware_paths if fp != file_path]
        self._unlinked_routes = [entry for entry in self._unlinked_routes if entry[2] != file_path]
        self._unlinked_middleware = [entry for entry in self._unlinked_middleware if entry[2] != file_path]

    def _capture_incoming_edges(self, file_path: str) -> list[dict[str, Any]]:
        """Snapshot every edge that points INTO this file's nodes from outside it.

        Taken just before the file's nodes are deleted for an incremental update:
        ``DETACH DELETE`` removes these edges too, and nothing else can rebuild
        them without re-resolving every other file in the repo. Covers all edge
        types at once (CALLS, PASSED_TO, RENDERS, TESTS_FUNCTION, IMPORTS, TESTS,
        INHERITS_FROM, REFERENCES, GATES, ...), with their properties.
        """
        edges: list[dict[str, Any]] = []
        # D1Query nodes and their WorkerConfig -> HAS_D1_QUERY edges are rebuilt fresh
        # by `_refresh_d1_queries_for_file`, so skip capturing stale incoming edges to them.
        targets = [(label, "file_path") for label in self._FILE_PATH_LABELS if label != "D1Query"] + [("File", "path")]
        for label, key in targets:
            found = self.graph.execute(
                f"MATCH (s)-[r]->(t:{label}) WHERE t.{key} = $fp "
                "AND coalesce(s.file_path, s.path, '') <> $fp "
                "RETURN s.id AS from_id, type(r) AS rel_type, properties(r) AS props, t.id AS to_id",
                {"fp": file_path},
            )
            edges.extend(found.records)
        return edges

    def _restore_incoming_edges(
        self,
        parsed: ParsedFile,
        edges: list[dict[str, Any]],
        result: IngestionResult,
    ) -> None:
        """Re-create the edges captured by :meth:`_capture_incoming_edges`.

        Node ids are derived from path and qualified name, so an entity that
        survived the edit has the same id and gets its callers, tests, and
        importers back; an entity that was removed or renamed has no node to match
        and its edges are dropped, which is correct. Not re-resolved from source:
        a caller in another file that only now starts to resolve (a function added
        here that other files already called) is picked up by the next full ingest.

        Then refreshes the two Function properties derived from incoming edges
        (``tested_by_count``, ``is_callback``), which the rebuilt nodes reset.
        """
        grouped: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
        for edge in edges:
            props = edge.get("props") or {}
            if not edge.get("from_id") or not edge.get("to_id"):
                continue
            # One batch per (type, property set): the batch writer takes its
            # property columns from the first item.
            key = (edge["rel_type"], tuple(sorted(props)))
            grouped.setdefault(key, []).append({"from_id": edge["from_id"], "to_id": edge["to_id"], **props})
        for (rel_type, _props), items in grouped.items():
            for i in range(0, len(items), self._batch_size):
                # MERGE: update_file already re-created this file's own outgoing
                # edges, and an edge between two updated files must not double up.
                result.relationships_created += self.graph.batch_merge_relationships(
                    rel_type, items[i : i + self._batch_size]
                )

        if edges:
            self.graph.execute(
                "MATCH (f:Function) WHERE f.file_path = $fp "
                "OPTIONAL MATCH (t)-[:TESTS_FUNCTION]->(f) "
                "WITH f, count(DISTINCT t) AS tests SET f.tested_by_count = tests",
                {"fp": parsed.path},
            )
            self.graph.execute(
                "MATCH ()-[:PASSED_TO]->(f:Function) WHERE f.file_path = $fp SET f.is_callback = true",
                {"fp": parsed.path},
            )

        # Other files' cached import maps hold this file's entity ids; drop them so
        # the next resolution for those files reads the current ones.
        for cached_path in list(self._import_cache.keys()):
            if cached_path != parsed.path:
                self._import_cache.pop(cached_path, None)

    # ------------------------------------------------------------------
    # Internal: parse + build
    # ------------------------------------------------------------------

    @staticmethod
    def _record_unparsed(
        result: IngestionResult,
        path: str,
        reason: str,
        *,
        error_message: str,
        count_skipped: bool = True,
        stale: bool = False,
        is_doc: bool = False,
    ) -> None:
        """Record a file that failed to read, parse, or build without aborting the ingest."""
        result.files_unparsed += 1
        if is_doc:
            result.docs_unparsed += 1
        entry: dict[str, Any] = {"path": path, "reason": reason}
        if stale:
            entry["stale"] = True
        result.unparsed_files.append(entry)
        result.errors.append(error_message)
        if count_skipped:
            result.files_skipped += 1

    def _parse_and_build(
        self,
        wf: WalkedFile,
        result: IngestionResult,
        *,
        is_worker_main: bool = False,
    ) -> ParsedFile | None:
        try:
            content = read_text_file(wf.absolute_path)
        except OSError as e:
            logger.warning("Read error %s: %s", wf.relative_path, e)
            reason = _sanitize_error_reason(e, result.repo_path)
            self._record_unparsed(
                result,
                wf.relative_path,
                reason,
                error_message=f"Read error {wf.relative_path}: {reason}",
            )
            return None

        try:
            parsed = self.registry.parse_file(wf.relative_path, content)
        except Exception as e:
            logger.warning("Parse error %s: %s", wf.relative_path, e)
            reason = _sanitize_error_reason(e, result.repo_path)
            self._record_unparsed(
                result,
                wf.relative_path,
                reason,
                error_message=f"Parse error {wf.relative_path}: {reason}",
            )
            return None

        if parsed is None:
            result.files_skipped += 1
            return None

        if is_worker_main and not parsed.is_test_file and parsed.language in ("typescript", "javascript"):
            try:
                from gristle.parsers.worker_entry_points import extract_worker_main_handlers

                extract_worker_main_handlers(wf.relative_path, content, parsed)
            except Exception as e:
                logger.warning("Worker main handler extraction failed for %s: %s", wf.relative_path, e)

        try:
            self._build_file_graph(parsed, result)
        except Exception as e:
            logger.warning("Graph build error %s: %s", wf.relative_path, e)
            self._cleanup_partial_file(wf.relative_path)
            reason = _sanitize_error_reason(e, result.repo_path)
            self._record_unparsed(
                result,
                wf.relative_path,
                reason,
                error_message=f"Build error {wf.relative_path}: {reason}",
            )
            return None
        result.files_processed += 1
        if parsed.is_test_file:
            result.test_files_found += 1
        else:
            result.routes_found += len(parsed.routes)
        result.test_cases_found += len(parsed.test_cases)
        result.todos_found += len(parsed.todos)
        for func in parsed.functions:
            if func.is_component:
                result.components_found += 1
            result.todos_found += len(func.todos)
        for cls in parsed.classes:
            for method in cls.methods:
                result.todos_found += len(method.todos)
        return parsed

    def _build_file_graph(self, parsed: ParsedFile, result: IngestionResult) -> None:
        """Create graph nodes and structural edges for a single parsed file."""
        batch = BatchCollector(self.graph, self._batch_size)
        file_id = f"file::{parsed.path}"

        # Track file path for document reference resolution
        self._register_name(parsed.path, file_id)
        # Also track without extension and basename
        stem = parsed.path.rsplit(".", 1)[0] if "." in parsed.path else parsed.path
        self._register_name(stem, file_id)
        basename = parsed.path.rsplit("/", 1)[-1] if "/" in parsed.path else parsed.path
        self._register_name(basename, file_id)

        # File node
        is_doc = bool(self._DOC_PATH_RE.search(parsed.path))
        batch.add_node(
            "File",
            {
                "id": file_id,
                "path": parsed.path,
                "language": parsed.language,
                "line_count": parsed.line_count,
                "docstring": parsed.module_docstring or "",
                "is_test_file": parsed.is_test_file,
                "is_documentation": is_doc,
                "todo_count": len(parsed.todos),
                "react_directive": parsed.react_directive or "",
            },
        )

        # Track test files for TESTS edge resolution
        if parsed.is_test_file:
            self._test_file_paths.add(parsed.path)

        # Build path resolution maps (used by import-aware call resolution)
        normalized = parsed.path.replace("\\", "/")
        self._path_to_id[normalized] = file_id
        _all_exts = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".pyi"}
        for ext in _all_exts:
            if normalized.endswith(ext):
                self._stem_to_id[normalized[: -len(ext)]] = file_id
                break
        if basename.startswith("index."):
            dir_path = normalized.rsplit("/", 1)[0] if "/" in normalized else ""
            if dir_path:
                self._dir_index_to_id[dir_path] = file_id
        if parsed.language == "python":
            module = normalized.replace("/", ".")
            if module.endswith(".py"):
                module = module[:-3]
            self._pymodule_to_id[module] = file_id
            # Also register the __init__ as the package itself
            # e.g. src.marshmallow.__init__ -> also register as src.marshmallow
            if module.endswith(".__init__"):
                pkg_module = module[: -len(".__init__")]
                self._pymodule_to_id[pkg_module] = file_id
            parts = module.split(".")
            if parts and parts[-1] != "__init__":
                self._pymodule_to_id[parts[-1]] = file_id

        # Import nodes
        for imp in parsed.imports:
            imp_id = f"import::{parsed.path}::{imp.line}"
            batch.add_node(
                "Import",
                {
                    "id": imp_id,
                    "file_path": parsed.path,
                    "line": imp.line,
                    "module_path": imp.module_path,
                    "imported_names": imp.imported_names,
                    "is_relative": imp.is_relative,
                },
            )
            batch.add_relationship("CONTAINS", file_id, imp_id)

        # Classes
        for cls in parsed.classes:
            self._build_class(file_id, cls, batch)

        # Module-level functions
        for func in parsed.functions:
            self._build_function(file_id, None, func, batch)

        # Module-level variables/constants (config, schemas, registries, consts)
        for var in parsed.variables:
            self._build_variable(file_id, var, batch)

        # Collect app-level auth middleware paths and routes (never from test files)
        if not parsed.is_test_file:
            for path_pattern in parsed.auth_middleware_paths:
                self._auth_middleware_paths.append((path_pattern, parsed.path))

            # Routes
            for route in parsed.routes:
                self._build_route(file_id, route, batch)

        # Test cases (describe/it/test blocks)
        for tc in parsed.test_cases:
            self._build_test_case(file_id, tc, batch)

        # Flush all buffered nodes and relationships for this file
        counts = batch.flush()
        result.nodes_created += counts["nodes_created"]
        result.relationships_created += counts["relationships_created"]

    # Auth-related keywords in decorators and middleware names
    _AUTH_KEYWORDS = frozenset(
        {
            "auth",
            "login_required",
            "permission",
            "protect",
            "jwt",
            "token",
            "requires_auth",
            "authenticated",
            "verify",
            "guard",
            "session",
            "bearer",
            "oauth",
            "apikey",
            "api_key",
            "credentials",
        }
    )

    @staticmethod
    def _path_matches_pattern(route_path: str, pattern: str) -> bool:
        """Check if a route path matches an auth middleware path pattern.

        Supports:
        - Exact match: '/api/admin' matches '/api/admin'
        - Wildcard suffix: '/api/admin/*' matches '/api/admin/users'
        - Global wildcard: '*' matches everything
        """
        if pattern == "*":
            return True
        if pattern.endswith("/*"):
            prefix = pattern[:-2]
            return route_path == prefix or route_path.startswith(prefix + "/")
        return route_path == pattern

    def _detect_route_auth(self, route: ParsedRoute, handler_id: str | None) -> bool:
        """Detect whether a route has authentication based on middleware, decorators, and app-level middleware."""
        # Check route middleware for auth keywords
        for mw in route.middleware:
            if auth_name_verdict(mw, self._AUTH_KEYWORDS):
                return True

        # Check handler function decorators for auth keywords
        if handler_id:
            decorators = self._func_decorators.get(handler_id, [])
            for dec in decorators:
                if auth_name_verdict(dec, self._AUTH_KEYWORDS):
                    return True

        # Check app-level auth middleware paths
        for pattern, mw_file in self._auth_middleware_paths:
            if self._path_matches_pattern(route.path, pattern):
                # Same-file middleware is always relevant
                # Cross-file middleware with '*' only applies if same directory
                # (sub-router wildcard belongs to its own routes)
                if pattern == "*" and mw_file != route.file_path:
                    continue
                return True

        return False

    def _build_route(self, file_id: str, route: ParsedRoute, batch: BatchCollector) -> None:
        route_id = f"route::{route.file_path}::L{route.line}::{route.method}"

        # Link route to its handler function if we can find it
        handler_id = self._id_map.get(route.handler_name)
        if not handler_id:
            scoped = f"{route.file_path}::{route.handler_name}"
            handler_id = self._id_map.get(scoped)

        has_auth = self._detect_route_auth(route, handler_id)
        self._route_own_auth[route_id] = has_auth

        batch.add_node(
            "Route",
            {
                "id": route_id,
                "method": route.method,
                "path": route.path,
                # Refined in Phase 2 once sub-router mounts are known.
                "full_path": route.path,
                "handler_name": route.handler_name,
                "file_path": route.file_path,
                "line": route.line,
                "end_line": route.end_line,
                "middleware": route.middleware,
                "has_auth": has_auth,
            },
        )

        # Link route to its file
        batch.add_relationship("CONTAINS", file_id, route_id)

        if handler_id:
            batch.add_relationship("HANDLES", route_id, handler_id)
        elif route.handler_name and route.handler_name != "<serve>":
            # Track for Phase 2 import-aware resolution
            self._unlinked_routes.append((route_id, route.handler_name, route.file_path))

        # Link route to its middleware functions (USES_MIDDLEWARE). Same-file/global
        # middleware resolve now; cross-file (imported) ones defer to Phase 2.
        for mw_name in route.middleware:
            mw_id = self._id_map.get(mw_name) or self._id_map.get(f"{route.file_path}::{mw_name}")
            if mw_id:
                batch.add_relationship("USES_MIDDLEWARE", route_id, mw_id)
            else:
                self._unlinked_middleware.append((route_id, mw_name, route.file_path))

    # Deepest chain of nested mounts followed (also bounds a mount cycle).
    _MAX_MOUNT_DEPTH = 8

    def _resolve_router_mounts(self, parsed_files: list[ParsedFile]) -> int:
        """Give routes their served URL and the auth that guards them, across files.

        A route is registered against its own router with a file-local path
        (``chat.post('/stream')``); the prefix and usually the auth come from where
        that router is mounted, often in another file::

            v1.use('*', keyAuth)          // index.ts
            v1.route('/chat', chat)       // index.ts  -> POST /v1/chat/stream, authenticated

        Follows mounts from each router up to its roots: Hono ``parent.route(prefix,
        child)`` and Express ``parent.use([prefix], [middleware...], child)``, where
        the child is a router variable, an imported router, or a factory call.
        Updates the Route nodes: ``full_path`` gets the joined prefixes, and
        ``has_auth`` becomes true when any of these holds:

        - every mount chain passes an auth ``.use()`` registered before the mount
          (middleware added after a mount does not apply to it), or auth middleware
          given in the mounting call itself;
        - an auth ``.use()`` on the route's own router precedes the route;
        - a per-route middleware resolves to an auth check;
        - the route's handler is itself an auth check (it reads a credential and
          rejects with 401/403).

        "Auth" for a middleware name: its name says so (``auth_name_verdict``), or it
        resolves to a function that is an auth check. A router also mounted somewhere
        unguarded stays unauthenticated. Returns the number of routes updated.
        """
        Position = tuple[int, int]
        pf_by_path = {pf.path: pf for pf in parsed_files}
        routes_by_router: dict[tuple[str, str], list[ParsedRoute]] = {}
        file_routers: dict[str, set[str]] = {}
        router_exports: dict[str, dict[str, str]] = {}
        for pf in parsed_files:
            if pf.is_test_file:
                continue
            routers = file_routers.setdefault(pf.path, set())
            for route in pf.routes:
                if route.router:
                    routes_by_router.setdefault((pf.path, route.router), []).append(route)
                    routers.add(route.router)
            routers.update(m.parent for m in pf.router_mounts)
            routers.update(u.router for u in pf.router_uses)
            routers.update(pf.router_exports.values())
            if pf.router_exports:
                router_exports[pf.path] = pf.router_exports

        # A guard is a list of exemption lists, one per authenticating middleware in a
        # call: the call authenticates a request unless EVERY one of them lets it through.
        Guard = list[list[tuple[frozenset[str] | None, str]]]
        # (parent router, position of the mount, path as the parent sees it, guard from the mounting call)
        Hop = tuple[tuple[str, str], Position, str, Guard]

        # child router -> [(parent router, prefix, position of the mount, guard from the mounting call)]
        mounted_at: dict[tuple[str, str], list[tuple[tuple[str, str], str, Position, Guard]]] = {}
        # (file, parent, position, name): arguments that turned out to be routers, not middleware
        mounted_args: set[tuple[str, str, Position, str]] = set()
        for pf in parsed_files:
            if pf.is_test_file:
                continue
            for mount in pf.router_mounts:
                child = self._resolve_mounted_router(pf, mount, file_routers, router_exports)
                if child is None or child == (pf.path, mount.parent):
                    continue
                position = (mount.line, mount.column)
                mounted_args.add((pf.path, mount.parent, position, mount.child))
                guard = self._guard_for(mount.middleware, pf, mount.inline_guard)
                mounted_at.setdefault(child, []).append(((pf.path, mount.parent), mount.prefix, position, guard))

        # router -> [(position, pattern, guard)] of .use() calls that authenticate
        auth_uses: dict[tuple[str, str], list[tuple[Position, str, Guard]]] = {}
        for pf in parsed_files:
            if pf.is_test_file:
                continue
            for use in pf.router_uses:
                position = (use.line, use.column)
                names = [n for n in use.middleware if (pf.path, use.router, position, n) not in mounted_args]
                guard = self._guard_for(names, pf, use.inline_guard)
                if guard:
                    auth_uses.setdefault((pf.path, use.router), []).append((position, use.pattern, guard))

        def covers(pattern: str, path: str) -> bool:
            return pattern in ("*", "/*") or self._path_matches_pattern(path, pattern)

        def join(prefix: str, path: str) -> str:
            joined = f"{prefix.rstrip('/')}/{path.lstrip('/')}"
            return joined.rstrip("/") or "/"

        def applies(guard: Guard, method: str, paths: tuple[str, ...]) -> bool:
            """Whether *guard* authenticates *method* on a route seen at *paths* (the
            full path, and the path as the guarding router sees it: Hono's c.req.path
            is the first, Express's req.path the second)."""
            return any(not self._exempted(exemptions, method, paths) for exemptions in guard)

        def chains(router: tuple[str, str], path_below: str, depth: int) -> list[tuple[str, list[Hop]]]:
            """Every (url prefix, hops) by which a route at *path_below* on *router* is
            reachable; each hop is (parent, position of the mount, path as the parent
            sees it, guard from the mounting call)."""
            mounts = mounted_at.get(router)
            if not mounts or depth >= self._MAX_MOUNT_DEPTH:
                return [("", [])]
            found: list[tuple[str, list[Hop]]] = []
            for parent, prefix, position, mount_guard in mounts:
                path_at_parent = join(prefix, path_below)
                hop = (parent, position, path_at_parent, mount_guard)
                for parent_prefix, hops in chains(parent, path_at_parent, depth + 1):
                    found.append((join(parent_prefix, prefix), [hop, *hops]))
            return found

        def hop_guarded(hop: tuple[tuple[str, str], Position, str, Guard], method: str, full_path: str) -> bool:
            parent, position, path_at_parent, mount_guard = hop
            if mount_guard and applies(mount_guard, method, (full_path, path_at_parent)):
                return True
            return any(
                use_position < position
                and covers(pattern, path_at_parent)
                and applies(guard, method, (full_path, path_at_parent))
                for use_position, pattern, guard in auth_uses.get(parent, [])
            )

        updates: list[dict[str, Any]] = []
        for router, routes in routes_by_router.items():
            pf = pf_by_path[router[0]]
            mounted = router in mounted_at
            own_uses = auth_uses.get(router, [])
            for route in routes:
                reachable = sorted(chains(router, route.path, 0), key=lambda chain: chain[0]) if mounted else [("", [])]
                full_path = join(reachable[0][0], route.path) if mounted else route.path
                chain_guarded = mounted and all(
                    any(hop_guarded(hop, route.method, join(prefix, route.path)) for hop in hops)
                    for prefix, hops in reachable
                )
                route_guard = self._guard_for(route.middleware, pf, False)
                guarded = (
                    chain_guarded
                    or any(
                        position < (route.line, route.column)
                        and covers(pattern, route.path)
                        and applies(guard, route.method, (full_path, route.path))
                        for position, pattern, guard in own_uses
                    )
                    or (bool(route_guard) and applies(route_guard, route.method, (full_path, route.path)))
                )
                if not mounted and not guarded:
                    continue
                updates.append(
                    {
                        "id": f"route::{route.file_path}::L{route.line}::{route.method}",
                        "full_path": full_path,
                        "guarded": guarded,
                    }
                )
        for i in range(0, len(updates), self._batch_size):
            self.graph.execute(
                "UNWIND $items AS item MATCH (r:Route) WHERE r.id = item.id "
                "SET r.full_path = item.full_path, r.has_auth = (r.has_auth OR item.guarded)",
                {"items": updates[i : i + self._batch_size]},
            )
        # A handler that rejects unauthenticated requests itself guards its route.
        self.graph.execute("MATCH (r:Route)-[:HANDLES]->(f:Function) WHERE f.auth_guard = true SET r.has_auth = true")
        return len(updates)

    @staticmethod
    def _parse_exemptions(entries: list[str]) -> list[tuple[frozenset[str] | None, str]]:
        """``["GET,HEAD /public/info", "* /public/*"]`` -> ``[(methods or None, pattern)]``."""
        parsed: list[tuple[frozenset[str] | None, str]] = []
        for entry in entries:
            methods, _, pattern = entry.partition(" ")
            parsed.append((None if methods == "*" else frozenset(methods.split(",")), pattern))
        return parsed

    def _exempted(
        self, exemptions: list[tuple[frozenset[str] | None, str]], method: str, paths: tuple[str, ...]
    ) -> bool:
        """Whether an auth check lets *method* on any of *paths* through unchecked. A
        route registered for every method (``ALL``) is exempt only from a method-agnostic
        exemption."""
        for methods, pattern in exemptions:
            if methods is not None and method not in methods:
                continue
            for path in paths:
                normalized = path.rstrip("/") or "/"
                if pattern == "*" or self._path_matches_pattern(normalized, pattern.rstrip("/") or "/"):
                    return True
        return False

    def _guard_for(
        self, names: list[str], pf: ParsedFile, inline_guard: bool
    ) -> list[list[tuple[frozenset[str] | None, str]]]:
        """The guard a set of middleware names forms: one exemption list per name that
        authenticates (empty when none does). An inline auth check adds an unexempted entry."""
        guard: list[list[tuple[frozenset[str] | None, str]]] = [[]] if inline_guard else []
        for name in names:
            exemptions = self._middleware_auth(name, pf)
            if exemptions is not None:
                guard.append(exemptions)
        return guard

    def _middleware_auth(self, name: str, pf: ParsedFile) -> list[tuple[frozenset[str] | None, str]] | None:
        """None when a middleware named in *pf* does not authenticate; otherwise the
        requests it lets through (empty when it checks every request). Authenticates
        when its name says so, or when it resolves to an auth check (a function, or a
        middleware built by a wrapper call). A name marked optional never does."""
        verdict = auth_name_verdict(name, AUTH_MIDDLEWARE_KEYWORDS)
        if verdict is not None:
            return [] if verdict else None
        caller = ParsedFunction(
            name="<module>",
            qualified_name=f"{pf.path}::<module>",
            file_path=pf.path,
            start_line=0,
            end_line=0,
            signature="",
        )
        match = self._find_callee(name, caller, pf)
        if match is None or match[0] not in self._auth_guard_ids:
            return None
        return self._auth_exemptions.get(match[0], [])

    def _is_auth_middleware(self, name: str, pf: ParsedFile) -> bool:
        """Whether a middleware named in *pf* authenticates (see ``_middleware_auth``)."""
        return self._middleware_auth(name, pf) is not None

    def _resolve_mounted_router(
        self,
        pf: ParsedFile,
        mount: ParsedRouterMount,
        file_routers: dict[str, set[str]],
        router_exports: dict[str, dict[str, str]],
    ) -> tuple[str, str] | None:
        """Find the ``(file, router)`` a mount refers to, or None when the argument is
        not a router (an ordinary middleware passed to ``.use()``).

        ``mount.child`` is a router variable or, for ``parent.route('/x', make())``,
        a factory function. Resolved in the mounting file first, then through that
        file's imports: a named import must name a router the target exports, a
        default import maps to the target's default-exported router, and a factory
        maps to its file's router only when that file builds exactly one.
        """
        name = mount.child
        if not mount.child_is_call and name.lower() in file_routers.get(pf.path, set()):
            return pf.path, name.lower()

        target_path: str | None = None
        original = name
        for imp in pf.imports:
            if name not in imp.imported_names and name not in imp.aliases.values():
                continue
            target_id = self._resolve_import_to_file_id(imp, pf)
            if target_id:
                target_path = target_id[6:]  # strip "file::"
                original = next((orig for orig, alias in imp.aliases.items() if alias == name), name)
            break
        if target_path is None and mount.child_is_call and name in self._file_entities.get(pf.path, {}):
            target_path = pf.path  # factory defined in the mounting file
        if target_path is None:
            return None

        if mount.child_is_call:
            routers = file_routers.get(target_path, set())
            candidates = routers - {mount.parent} if target_path == pf.path else routers
            return (target_path, next(iter(candidates))) if len(candidates) == 1 else None

        exports = router_exports.get(target_path, {})
        if original in exports:
            return target_path, exports[original]
        named = self._exported_file_entities.get(target_path, {})
        if "default" in exports and original not in named:  # a default import
            return target_path, exports["default"]
        return None

    def _build_variable(self, file_id: str, var: ParsedVariable, batch: BatchCollector) -> None:
        var_id = f"var::{var.qualified_name}"
        # Register as a resolvable entity (for imports/references) without clobbering
        # a function/class of the same module-level name (those are built first).
        self._id_map.setdefault(var.qualified_name, var_id)
        self._id_map.setdefault(var.name, var_id)
        self._qualified_map.setdefault(var.qualified_name, var_id)
        self._file_entities.setdefault(var.file_path, {}).setdefault(var.name, var_id)
        if var.is_exported:
            self._exported_file_entities.setdefault(var.file_path, {}).setdefault(var.name, var_id)
        if var.auth_guard:
            self._auth_guard_ids.add(var_id)
            if var.auth_exemptions:
                self._auth_exemptions[var_id] = self._parse_exemptions(var.auth_exemptions)

        batch.add_node(
            "Variable",
            {
                "id": var_id,
                "name": var.name,
                "qualified_name": var.qualified_name,
                "file_path": var.file_path,
                "start_line": var.start_line,
                "end_line": var.end_line,
                "kind": var.kind,
                "value_kind": var.value_kind,
                "is_exported": var.is_exported,
            },
        )
        batch.add_relationship("CONTAINS", file_id, var_id)
        if var.is_exported:
            batch.add_relationship("EXPORTS", file_id, var_id)

    def _build_test_case(self, file_id: str, tc: ParsedTestCase, batch: BatchCollector) -> None:
        tc_id = f"testcase::{tc.file_path}::L{tc.start_line}"
        batch.add_node(
            "TestCase",
            {
                "id": tc_id,
                "name": tc.name,
                "block_type": tc.block_type,
                "file_path": tc.file_path,
                "start_line": tc.start_line,
                "end_line": tc.end_line,
                "parent_describe": tc.parent_describe or "",
                "parametrize_count": tc.parametrize_count,
            },
        )

        batch.add_relationship("CONTAINS", file_id, tc_id)

    def _build_class(self, file_id: str, cls: ParsedClass, batch: BatchCollector) -> None:
        class_id = f"class::{cls.qualified_name}"
        self._id_map[cls.qualified_name] = class_id
        self._id_map[cls.name] = class_id  # Also index by short name
        self._register_name(cls.name, class_id)
        self._qualified_map[cls.qualified_name] = class_id
        self._short_to_candidates.setdefault(cls.name, []).append(class_id)
        self._file_entities.setdefault(cls.file_path, {})[cls.name] = class_id
        if cls.kind == "class":
            self._renderable_class_ids.add(class_id)
        if cls.is_exported:
            self._exported_file_entities.setdefault(cls.file_path, {})[cls.name] = class_id

        batch.add_node(
            "Class",
            {
                "id": class_id,
                "name": cls.name,
                "qualified_name": cls.qualified_name,
                "file_path": cls.file_path,
                "start_line": cls.start_line,
                "end_line": cls.end_line,
                "signature": cls.signature,
                "docstring": cls.docstring or "",
                "decorators": cls.decorators,
                "is_abstract": cls.is_abstract,
                "visibility": cls.visibility,
                "bases": cls.bases,
                "kind": cls.kind,
                "is_exported": cls.is_exported,
                "permission_classes": cls.permission_classes,
            },
        )

        batch.add_relationship("CONTAINS", file_id, class_id)
        batch.add_relationship("DEFINED_IN", class_id, file_id)

        if cls.is_exported:
            batch.add_relationship("EXPORTS", file_id, class_id)

        # Create TypeField nodes for interface/type/class fields
        for tf in cls.fields:
            tf_id = f"typefield::{cls.qualified_name}.{tf.name}"
            batch.add_node(
                "TypeField",
                {
                    "id": tf_id,
                    "name": tf.name,
                    "type_annotation": tf.type_annotation or "",
                    "is_optional": tf.is_optional,
                    "default_value": tf.default_value or "",
                    "file_path": cls.file_path,
                    "line": tf.line,
                },
            )
            batch.add_relationship("HAS_FIELD", class_id, tf_id)

        # Store class method map for inheritance-aware resolution
        method_map: dict[str, str] = {}
        for method in cls.methods:
            func_id = f"func::{method.qualified_name}"
            method_map[method.name] = func_id
        self._class_methods[class_id] = method_map

        # Record field types (constructor param-properties + declared fields) so
        # field-receiver calls (`this.svc.method()`) resolve via the field's class.
        field_types: dict[str, str] = {}
        for method in cls.methods:
            if method.name in ("constructor", "__init__"):
                field_types.update({n: t for n, t in method.typed_parameters if t})
        field_types.update({tf.name: tf.type_annotation for tf in cls.fields if tf.type_annotation})
        if field_types:
            self._class_field_types[cls.qualified_name] = field_types

        # Methods
        for method in cls.methods:
            self._build_function(file_id, class_id, method, batch)

    def _build_function(
        self,
        file_id: str,
        class_id: str | None,
        func: ParsedFunction,
        batch: BatchCollector,
    ) -> None:
        func_id = f"func::{func.qualified_name}"
        self._id_map[func.qualified_name] = func_id
        self._id_map[func.name] = func_id  # Short name (may collide — last wins)
        self._register_name(func.name, func_id)
        self._qualified_map[func.qualified_name] = func_id
        self._short_to_candidates.setdefault(func.name, []).append(func_id)
        entities = self._file_entities.setdefault(func.file_path, {})
        entities[func.name] = func_id
        # Also store class-qualified form: "ClassName.method"
        local_name = func.qualified_name.split("::")[-1]
        if local_name != func.name:
            entities[local_name] = func_id
        if func.is_exported:
            exported = self._exported_file_entities.setdefault(func.file_path, {})
            exported[func.name] = func_id
            if local_name != func.name:
                exported[local_name] = func_id

        # Track fixtures by name for USES_FIXTURE edge resolution
        if func.is_fixture:
            self._fixture_map[func.name] = func_id
        # Store decorators for route auth detection
        if func.decorators:
            self._func_decorators[func_id] = func.decorators
        if func.auth_guard:
            self._auth_guard_ids.add(func_id)
            if func.auth_exemptions:
                self._auth_exemptions[func_id] = self._parse_exemptions(func.auth_exemptions)

        # Whether the body calls an auth/session helper (Next.js `auth()`,
        # NextAuth `getServerSession`, Clerk `currentUser`, ...). Captured from
        # raw call names so it works even when the callee import doesn't resolve.
        calls_auth = any(
            mentions_auth(c)
            or c.lower() in ("getserversession", "getsession", "currentuser", "getcurrentuser", "requireuser")
            for c in func.calls
        )

        batch.add_node(
            "Function",
            {
                "id": func_id,
                "name": func.name,
                "qualified_name": func.qualified_name,
                "file_path": func.file_path,
                "calls_auth": calls_auth,
                "auth_guard": func.auth_guard,
                "start_line": func.start_line,
                "end_line": func.end_line,
                "signature": func.signature,
                "docstring": func.docstring or "",
                "decorators": func.decorators,
                "is_async": func.is_async,
                "is_static": func.is_static,
                "is_classmethod": func.is_classmethod,
                "is_property": func.is_property,
                "is_fixture": func.is_fixture,
                "visibility": func.visibility,
                "return_type": func.return_type or "",
                "complexity": func.complexity,
                "is_exported": func.is_exported,
                "is_component": func.is_component,
                "is_test": func.is_test,
                "is_entry_point": func.is_entry_point,
                "entry_point_reason": func.entry_point_reason or "",
                "is_documentation": bool(self._DOC_PATH_RE.search(func.file_path)),
                "todo_count": len(func.todos),
                "security_finding_count": len(func.security_findings),
                "security_findings": func.security_findings,
                "raises": func.raises,
                "catches": func.catches,
                "has_error_handling": func.has_error_handling,
                "tested_by_count": 0,
                "hardcoded_colors": func.style_drift.hardcoded_colors,
                "off_scale_values": func.style_drift.off_scale_values,
                "inline_style_count": func.style_drift.inline_style_count,
            },
        )

        # Store typed parameters and return type for Phase 2 type edge resolution
        if func.typed_parameters:
            self._func_typed_params[func_id] = func.typed_parameters
        if func.return_type:
            self._func_return_types[func_id] = func.return_type

        batch.add_relationship("DEFINED_IN", func_id, file_id)

        if class_id:
            batch.add_relationship("CONTAINS", class_id, func_id)
        else:
            batch.add_relationship("CONTAINS", file_id, func_id)

        if func.is_exported:
            batch.add_relationship("EXPORTS", file_id, func_id)

    # ------------------------------------------------------------------
    # Phase 2: Cross-file resolution
    # ------------------------------------------------------------------

    def _resolve_calls(self, parsed_files: list[ParsedFile], result: IngestionResult) -> None:
        """Create CALLS edges by resolving call targets to known functions."""
        batch = BatchCollector(self.graph, self._batch_size)

        # Compute source roots for path alias resolution (needs all files)
        self._source_roots = self._detect_source_roots(parsed_files)
        self._import_cache.clear()
        self._external_names_cache.clear()

        # Resolve INHERITS_FROM edges and build the inheritance map FIRST: call
        # resolution walks it (`this.method()` defined on a base class, a method on a
        # returned or typed receiver's base). Built after the calls, it was empty when
        # they were resolved, and inherited calls fell to the name-only guess or nothing.
        for pf in parsed_files:
            for cls in pf.classes:
                class_id = f"class::{cls.qualified_name}"
                bases: list[str] = []
                for base_name in cls.bases:
                    base_id = self._resolve_base(base_name, pf)
                    if base_id:
                        batch.add_relationship("INHERITS_FROM", class_id, base_id)
                        bases.append(base_id)
                if bases:
                    self._class_bases[class_id] = bases

        for pf in parsed_files:
            # Module-level functions
            for func in pf.functions:
                self._resolve_function_calls(func, pf, batch)
            # Methods
            for cls in pf.classes:
                for method in cls.methods:
                    self._resolve_function_calls(method, pf, batch)

        # Resolve IMPORTS (File -> File) edges
        self._resolve_imports(parsed_files, result, batch)

        # Resolve TESTS (test File -> production File) edges
        self._resolve_test_edges(parsed_files, result, batch)

        # Resolve USES_FIXTURE edges (test function param -> fixture function)
        self._resolve_fixture_edges(parsed_files, batch)

        # Resolve unlinked route handlers via import-aware resolution
        self._resolve_unlinked_route_handlers(batch)

        # Resolve unlinked route middleware via import-aware resolution
        self._resolve_unlinked_middleware(batch)

        # Resolve TESTS_FUNCTION edges (test function -> production function, depth 1-2)
        self._resolve_test_function_edges(parsed_files, result, batch)

        # Resolve RETURNS and ACCEPTS edges (type flow)
        self._resolve_type_edges(parsed_files, batch)

        # Update is_callback on PASSED_TO target functions
        if self._callback_target_ids:
            ids = [{"id": fid} for fid in self._callback_target_ids]
            # Flush batch first so PASSED_TO edges are written
            counts = batch.flush()
            result.nodes_created += counts["nodes_created"]
            result.relationships_created += counts["relationships_created"]
            for i in range(0, len(ids), 200):
                chunk = ids[i : i + 200]
                self.graph.execute(
                    "UNWIND $items AS item MATCH (n:Function) WHERE n.id = item.id SET n.is_callback = true",
                    {"items": chunk},
                )

        # Flush all Phase 2 relationships
        counts = batch.flush()
        result.nodes_created += counts["nodes_created"]
        result.relationships_created += counts["relationships_created"]

    def _resolve_fixture_edges(self, parsed_files: list[ParsedFile], batch: BatchCollector) -> None:
        """Create USES_FIXTURE edges from test functions to pytest fixtures.

        Matches test function parameter names to known fixture names.
        """
        if not self._fixture_map:
            return

        for pf in parsed_files:
            if not pf.is_test_file:
                continue
            for func in pf.functions:
                if not func.is_test:
                    continue
                self._link_func_to_fixtures(func, batch)
            for cls in pf.classes:
                for method in cls.methods:
                    if not method.is_test:
                        continue
                    self._link_func_to_fixtures(method, batch)

    def _link_func_to_fixtures(self, func: ParsedFunction, batch: BatchCollector) -> None:
        """Link a test function to fixtures it uses via parameter names."""
        caller_id = f"func::{func.qualified_name}"
        for param in func.parameters:
            if param.startswith("*"):
                continue  # skip *args/**kwargs
            fixture_id = self._fixture_map.get(param)
            if fixture_id:
                batch.add_merge_relationship("USES_FIXTURE", caller_id, fixture_id)

    def _resolve_unlinked_route_handlers(self, batch: BatchCollector) -> None:
        """Resolve route handlers that couldn't be linked in Phase 1.

        During Phase 1, route handler resolution only checks the global ID map
        and file-scoped names. This misses handlers imported from other files
        (e.g. Supabase edge functions importing from _shared/ modules).
        Phase 2 has all file entities and import maps available, so we can use
        import-aware resolution.
        """
        if not self._unlinked_routes:
            return

        resolved = 0
        for route_id, handler_name, file_path in self._unlinked_routes:
            pf = self._parsed_files_by_path.get(file_path)
            if not pf:
                continue
            imported = self._get_imported_entities(pf)
            handler_id = imported.get(handler_name)
            if handler_id:
                batch.add_relationship("HANDLES", route_id, handler_id)
                resolved += 1

        if resolved:
            logger.debug(
                "Resolved %d/%d unlinked route handlers via imports",
                resolved,
                len(self._unlinked_routes),
            )

    def _resolve_unlinked_middleware(self, batch: BatchCollector) -> None:
        """Resolve route middleware imported from other files (Phase 2), mirroring
        :meth:`_resolve_unlinked_route_handlers`."""
        for route_id, mw_name, file_path in self._unlinked_middleware:
            pf = self._parsed_files_by_path.get(file_path)
            if not pf:
                continue
            mw_id = self._get_imported_entities(pf).get(mw_name)
            if mw_id:
                batch.add_relationship("USES_MIDDLEWARE", route_id, mw_id)

    def _resolve_test_function_edges(
        self,
        parsed_files: list[ParsedFile],
        result: IngestionResult,
        batch: BatchCollector,
    ) -> None:
        """Create TESTS_FUNCTION edges from test functions to production functions.

        Uses four strategies:
        1. Walk CALLS edges at depth 1 (direct calls from test functions)
        2. Walk CALLS edges at depth 2 (via helper functions)
        3. Import-based fallback: if a test file imports from a production file,
           link test functions in that file to exported functions in the production
           file at depth 3 (inferred from imports).
        4. Inline test blocks (depth 0): describe/it/test callbacks create no Function
           node, so their calls are resolved from the TestCase node directly — precise
           coverage that the coarse import fallback (3) only approximates.
        """
        has_test_case_calls = any(tc.calls for pf in parsed_files for tc in pf.test_cases)
        if not self._test_func_ids and not self._test_file_import_targets and not has_test_case_calls:
            return

        # tested_func_id -> set of test source ids (test Function or TestCase) that exercise it
        tested_by: dict[str, set[str]] = {}

        for test_id in self._test_func_ids:
            # Depth 1: direct callees
            depth1_callees = self._calls_adjacency.get(test_id, [])
            for callee_id in depth1_callees:
                # Only target non-test functions (func:: prefix)
                if not callee_id.startswith("func::"):
                    continue
                if callee_id in self._test_func_ids:
                    continue
                batch.add_merge_relationship(
                    "TESTS_FUNCTION",
                    test_id,
                    callee_id,
                    {"depth": 1},
                )
                result.test_coverage_edges += 1
                tested_by.setdefault(callee_id, set()).add(test_id)

            # Depth 2: callees of callees (via helpers)
            for mid_id in depth1_callees:
                depth2_callees = self._calls_adjacency.get(mid_id, [])
                for callee_id in depth2_callees:
                    if not callee_id.startswith("func::"):
                        continue
                    if callee_id in self._test_func_ids:
                        continue
                    # Skip if already covered at depth 1
                    if test_id in tested_by.get(callee_id, set()):
                        continue
                    batch.add_merge_relationship(
                        "TESTS_FUNCTION",
                        test_id,
                        callee_id,
                        {"depth": 2},
                    )
                    result.test_coverage_edges += 1
                    tested_by.setdefault(callee_id, set()).add(test_id)

        # Depth 3: import-based fallback for JS/TS test files.
        # In JS/TS, describe/it callbacks don't create Function nodes, so the call
        # graph misses most test→production relationships. This fallback infers
        # coverage from import statements. Not applied to Python where test_*
        # naming gives reliable call-graph resolution.
        self._resolve_import_based_test_edges(result, batch, tested_by)

        # Depth 0: precise inline it()/test() coverage straight from TestCase nodes.
        self._resolve_test_case_edges(parsed_files, result, batch, tested_by)

        # Update tested_by_count on production Function nodes via direct query
        if tested_by:
            updates = [{"id": fid, "count": len(tids)} for fid, tids in tested_by.items()]
            # Flush batch first so TESTS_FUNCTION edges are written, then update counts
            counts = batch.flush()
            result.nodes_created += counts["nodes_created"]
            result.relationships_created += counts["relationships_created"]
            for i in range(0, len(updates), 200):
                chunk = updates[i : i + 200]
                self.graph.execute(
                    "UNWIND $items AS item MATCH (n:Function) WHERE n.id = item.id SET n.tested_by_count = item.count",
                    {"items": chunk},
                )

    def _resolve_import_based_test_edges(
        self,
        result: IngestionResult,
        batch: BatchCollector,
        tested_by: dict[str, set[str]],
    ) -> None:
        """Create TESTS_FUNCTION edges from test files to production functions via imports.

        Fallback strategy for test functions that have NO depth 1-2 edges (i.e. their
        calls didn't resolve to any production functions). This is especially important
        for JS/TS where describe/it callbacks don't create Function nodes, so the call
        graph can't track what they test.

        Uses depth=3 to distinguish from call-based (1, 2) test edges.
        """
        if not self._test_file_import_targets:
            return

        # Identify test functions that already have good coverage (depth 1-2)
        test_funcs_with_coverage: set[str] = set()
        for _prod_id, test_ids in tested_by.items():
            test_funcs_with_coverage.update(test_ids)

        for test_file_path, target_file_ids in self._test_file_import_targets.items():
            # Find test function IDs in this file that lack depth 1-2 coverage
            test_func_ids_in_file = [
                tid
                for tid in self._test_func_ids
                if tid.startswith(f"func::{test_file_path}::") and tid not in test_funcs_with_coverage
            ]

            if not test_func_ids_in_file:
                continue

            # For each production file imported, find its exported functions
            for target_file_id in target_file_ids:
                target_path = target_file_id[6:]  # strip "file::"
                exported = self._exported_file_entities.get(target_path, {})
                # Fall back to all entities if nothing is explicitly exported
                entities = exported or self._file_entities.get(target_path, {})

                for _name, prod_func_id in entities.items():
                    if not prod_func_id.startswith("func::"):
                        continue
                    if prod_func_id in self._test_func_ids:
                        continue

                    # Create edges from each uncovered test function to production functions
                    for test_id in test_func_ids_in_file:
                        if test_id in tested_by.get(prod_func_id, set()):
                            continue
                        batch.add_merge_relationship(
                            "TESTS_FUNCTION",
                            test_id,
                            prod_func_id,
                            {"depth": 3},
                        )
                        result.test_coverage_edges += 1
                        tested_by.setdefault(prod_func_id, set()).add(test_id)

    def _resolve_test_case_edges(
        self,
        parsed_files: list[ParsedFile],
        result: IngestionResult,
        batch: BatchCollector,
        tested_by: dict[str, set[str]],
    ) -> None:
        """Link inline it()/test() blocks to the functions they exercise (depth 0).

        describe/it/test callbacks don't become Function nodes, so their calls are
        invisible to the call graph. Resolve each leaf block's captured bare calls
        (``ParsedTestCase.calls``) and emit ``TestCase-[:TESTS_FUNCTION {depth:0}]->
        Function``. This yields precise per-test coverage (feeds ``tested_by_count``)
        and stops orphaning test helpers — the coarse depth-3 import fallback only
        approximated this, and never fired for inline-only test files (no test
        Function nodes). Targets are NOT filtered by ``is_test``: helpers in a test
        file are themselves ``is_test`` Function nodes, and linking them is precisely
        the un-orphaning we want.
        """
        from gristle.models import ParsedFunction

        for pf in parsed_files:
            for tc in pf.test_cases:
                if not tc.calls:
                    continue
                tc_id = f"testcase::{tc.file_path}::L{tc.start_line}"
                # Minimal caller context: for bare names _find_callee never dereferences
                # the caller (only its dotted branch does, and tc.calls is bare-only), so
                # this stub just supplies the file for scoped/import/same-file resolution.
                caller = ParsedFunction(
                    name=tc.name or "<test>",
                    qualified_name=f"{tc.file_path}::<testcase L{tc.start_line}>",
                    file_path=tc.file_path,
                    start_line=tc.start_line,
                    end_line=tc.end_line,
                    signature="",
                )
                direct: list[str] = []
                for call_name in tc.calls:
                    match = self._find_callee(call_name, caller, pf)
                    if match is None:
                        continue
                    callee_id, method = match
                    if not callee_id.startswith("func::"):
                        continue
                    # Test bodies are full of bare framework calls (render, act, waitFor)
                    # that aren't imported; the weakest `unique_global` tier would bind
                    # them to a lone same-named local function. Real test->fn calls resolve
                    # via import/same-file, so dropping unique_global here is precision-safe.
                    if method == "unique_global":
                        continue
                    direct.append(callee_id)
                    if tc_id in tested_by.get(callee_id, set()):
                        continue
                    batch.add_merge_relationship(
                        "TESTS_FUNCTION",
                        tc_id,
                        callee_id,
                        {"depth": 0},
                    )
                    result.test_coverage_edges += 1
                    tested_by.setdefault(callee_id, set()).add(tc_id)

                # One hop further, as a test function's depth 2: a block that calls
                # dispatch() also exercises what dispatch() calls. Not through a test
                # helper: what a mock factory calls is setup, not the code under test.
                for mid_id in direct:
                    if mid_id in self._test_func_ids:
                        continue
                    for callee_id in self._calls_adjacency.get(mid_id, []):
                        if not callee_id.startswith("func::") or callee_id in self._test_func_ids:
                            continue
                        if tc_id in tested_by.get(callee_id, set()):
                            continue
                        batch.add_merge_relationship("TESTS_FUNCTION", tc_id, callee_id, {"depth": 2})
                        result.test_coverage_edges += 1
                        tested_by.setdefault(callee_id, set()).add(tc_id)

    # Primitives that don't need RETURNS/ACCEPTS edges
    _PRIMITIVE_TYPES = frozenset(
        {
            "str",
            "string",
            "int",
            "float",
            "number",
            "bool",
            "boolean",
            "void",
            "None",
            "null",
            "undefined",
            "any",
            "unknown",
            "never",
            "object",
            "bytes",
            "dict",
            "list",
            "tuple",
            "set",
            "frozenset",
            "Object",
            "String",
            "Number",
            "Boolean",
        }
    )

    @staticmethod
    def _unwrap_generic(type_str: str) -> str:
        """Reduce a (possibly nested) generic/optional annotation to its core type name.

        Peels wrappers repeatedly until stable, so deeply-nested annotations resolve to
        the inner class. Each pass strips at most one layer and strictly shortens the
        string, so iteration always terminates.

        Examples:
            Promise<User>          -> User
            Promise<UserEntity[]>  -> UserEntity   (nested: peel <>, then [])
            list[dict[str, User]]  -> User         (nested: peel list[], then dict value)
            Optional[User]         -> User
            Article | None         -> Article      (Optional shorthand)
            dict[str, User]        -> User          (extracts value type)
            User | Comment         -> User | Comment  (ambiguous union: left intact)
        """
        s = type_str.strip()

        for _ in range(10):  # bounded; each peel strictly shortens s
            prev = s

            # Optional shorthand: `X | None` -> `X` (only when exactly one non-None member)
            if "|" in s:
                members = [m.strip() for m in s.split("|")]
                non_none = [m for m in members if m not in ("None", "null", "undefined")]
                if len(non_none) == 1:
                    s = non_none[0]

            # T[] suffix
            if s.endswith("[]"):
                s = s[:-2].strip()
            else:
                # Generic<T> or Generic[T]
                for open_ch, close_ch in (("<", ">"), ("[", "]")):
                    idx = s.find(open_ch)
                    if idx > 0 and s.endswith(close_ch):
                        inner = s[idx + 1 : -1].strip()
                        wrapper = s[:idx].strip()
                        # For dict/Map types, extract the value type (second arg)
                        if wrapper.lower() in ("dict", "map", "record", "mapping"):
                            kv = inner.split(",", 1)
                            s = kv[1].strip() if len(kv) == 2 else inner
                        else:
                            s = inner
                        break

            if s == prev:
                break

        return s

    def _resolve_type_to_class(self, type_name: str, pf: ParsedFile) -> str | None:
        """Resolve a type name string to a Class node ID."""
        # 1. Exact qualified match
        if type_name in self._qualified_map:
            target = self._qualified_map[type_name]
            if target.startswith("class::"):
                return target

        # 2. File-scoped qualified match
        scoped = f"{pf.path}::{type_name}"
        if scoped in self._qualified_map:
            target = self._qualified_map[scoped]
            if target.startswith("class::"):
                return target

        # 3. Import-aware resolution
        imported = self._get_imported_entities(pf)
        if type_name in imported:
            target = imported[type_name]
            if target.startswith("class::"):
                return target

        # 4. Same-file entities
        file_ents = self._file_entities.get(pf.path, {})
        if type_name in file_ents:
            target = file_ents[type_name]
            if target.startswith("class::"):
                return target

        # 5. Single candidate globally
        candidates = self._short_to_candidates.get(type_name, [])
        class_candidates = [c for c in candidates if c.startswith("class::")]
        if len(class_candidates) == 1:
            return class_candidates[0]

        return None

    def _resolve_type_edges(self, parsed_files: list[ParsedFile], batch: BatchCollector) -> None:
        """Create RETURNS and ACCEPTS edges from function type annotations to Class nodes,
        for the functions defined in *parsed_files* (all files on a full ingest, the
        one changed file on an incremental update)."""
        pf_by_path = {pf.path: pf for pf in parsed_files}

        for func_id, return_type in self._func_return_types.items():
            # Extract file path from func_id to find ParsedFile context
            # func_id format: "func::file/path.ts::FuncName" or "func::file/path.ts::Class.method"
            qn = func_id[len("func::") :]
            file_path = qn.rsplit("::", 1)[0] if "::" in qn else ""
            pf = pf_by_path.get(file_path)
            if not pf:
                continue

            type_name = self._unwrap_generic(return_type)
            if type_name in self._PRIMITIVE_TYPES:
                continue
            class_id = self._resolve_type_to_class(type_name, pf)
            if class_id:
                batch.add_merge_relationship("RETURNS", func_id, class_id)

        for func_id, typed_params in self._func_typed_params.items():
            qn = func_id[len("func::") :]
            file_path = qn.rsplit("::", 1)[0] if "::" in qn else ""
            pf = pf_by_path.get(file_path)
            if not pf:
                continue

            for param_name, type_str in typed_params:
                if not type_str:
                    continue
                type_name = self._unwrap_generic(type_str)
                if type_name in self._PRIMITIVE_TYPES:
                    continue
                class_id = self._resolve_type_to_class(type_name, pf)
                if class_id:
                    batch.add_merge_relationship("ACCEPTS", func_id, class_id, {"param_name": param_name})

    # How a CALLS edge was resolved, ranked by confidence (higher = more reliable).
    # Recorded as the edge's `resolution` property so consumers can weight/filter.
    # Canonical ranking lives in models.RESOLUTION_RANK (the query engine reads it too).
    _RESOLUTION_RANK = RESOLUTION_RANK

    def _resolve_function_calls(self, func: ParsedFunction, pf: ParsedFile, batch: BatchCollector) -> None:
        caller_id = f"func::{func.qualified_name}"
        # Track test function IDs for TESTS_FUNCTION resolution
        if func.is_test:
            self._test_func_ids.add(caller_id)

        # Aggregate per callee: an edge may be reached from several call sites; keep
        # the highest-confidence resolution so the `resolution` property is stable.
        best: dict[str, str] = {}
        for call_name in func.calls:
            match = self._find_callee(call_name, func, pf)
            if match is None:
                continue
            callee_id, method = match
            if callee_id not in best or self._RESOLUTION_RANK[method] > self._RESOLUTION_RANK[best[callee_id]]:
                best[callee_id] = method
            # Build in-memory call adjacency for TESTS_FUNCTION traversal
            self._calls_adjacency.setdefault(caller_id, []).append(callee_id)

            # Create USES_HOOK edge for React hook calls (use* convention)
            bare_name = call_name.split(".")[-1] if "." in call_name else call_name
            if bare_name.startswith("use") and len(bare_name) > 3 and bare_name[3].isupper():
                batch.add_merge_relationship("USES_HOOK", caller_id, callee_id)

        # `handlers[kind](x)`: the body may call any function in the table. Linked at
        # low confidence, and only where no direct call already links the pair.
        for name in func.dispatch_calls:
            match = self._find_callee(name, func, pf)
            if match is None or not match[0].startswith("func::") or match[0] in best:
                continue
            best[match[0]] = "dispatch"
            self._calls_adjacency.setdefault(caller_id, []).append(match[0])

        for callee_id, method in best.items():
            batch.add_merge_relationship("CALLS", caller_id, callee_id, {"resolution": method})

        # RENDERS: JSX `<Foo/>` renders -> the component Function/Class. De-conflated
        # from CALLS. Resolved to a component node only (never a shadowing Variable).
        rendered: dict[str, str] = {}
        for comp_name in func.renders:
            match = self._find_render_target(comp_name, func, pf)
            if match is None:
                continue
            target_id, method = match
            if target_id == caller_id:
                continue  # a component doesn't render itself; skip self-loops
            if target_id not in rendered or self._RESOLUTION_RANK[method] > self._RESOLUTION_RANK[rendered[target_id]]:
                rendered[target_id] = method
        for target_id, method in rendered.items():
            batch.add_merge_relationship("RENDERS", caller_id, target_id, {"resolution": method})

        # Resolve callback/handler references -> PASSED_TO edges
        for ref_name, context in func.callback_refs:
            match = self._find_callee(ref_name, func, pf)
            if match:
                callee_id, _ = match
                batch.add_merge_relationship(
                    "PASSED_TO",
                    caller_id,
                    callee_id,
                    {"context": context},
                )
                self._callback_target_ids.add(callee_id)

        # Error flow: RAISES / CATCHES edges to locally-defined exception classes.
        # (Builtin/library exceptions stay in the func.raises/catches properties.)
        for exc in func.raises:
            class_id = self._resolve_exception_class(exc, pf)
            if class_id:
                batch.add_merge_relationship("RAISES", caller_id, class_id)
        for exc in func.catches:
            class_id = self._resolve_exception_class(exc, pf)
            if class_id:
                batch.add_merge_relationship("CATCHES", caller_id, class_id)

        # USES_VARIABLE: a method call on an IMPORTED module-level Variable
        # (`config.get()`, `schema.parse()`, `logger.info()`) links the function to
        # that Variable. Restricted to imported names (resolved via the file's import
        # map) and excludes the function's own parameters, so same-named params/locals
        # — the dominant false-positive risk for variable references — don't resolve.
        imported = self._get_imported_entities(pf)
        params = set(func.parameters)
        linked_vars: set[str] = set()
        for call_name in func.calls:
            if "." not in call_name:
                continue
            base = call_name.split(".", 1)[0]
            if base in params or base in linked_vars or base in ("self", "cls"):
                continue
            var_id = imported.get(base)
            if var_id and var_id.startswith("var::"):
                linked_vars.add(base)
                batch.add_merge_relationship("USES_VARIABLE", caller_id, var_id)

    def _resolve_exception_class(self, name: str, pf: ParsedFile) -> str | None:
        """Resolve an exception type name to a locally-defined Class node, if any."""
        class_id = self._file_entities.get(pf.path, {}).get(name) or self._id_map.get(name)
        return class_id if class_id and class_id.startswith("class::") else None

    def _find_callee(
        self,
        call_name: str,
        caller: ParsedFunction,
        context_file: ParsedFile,
    ) -> tuple[str, str] | None:
        """Resolve a call name to ``(function_node_id, resolution_method)``.

        The resolution method (one of :attr:`_RESOLUTION_RANK`) becomes the CALLS
        edge's ``resolution`` property. Strategy, in priority order:
        1. Exact qualified name
        2. File-scoped qualified name
        3. Dotted calls (self/this, ClassName.method, imported obj.method)
        3b. Typed receiver: obj.method() where obj's annotation names a class
        4. Import-aware: match against entities from imported files
        5. Same-file entity match
        6. Single-candidate short name (unambiguous global)
        """
        # 1. Exact qualified name (always unique)
        if call_name in self._qualified_map:
            return self._qualified_map[call_name], "exact"

        # 2. File-scoped qualified name
        scoped = f"{context_file.path}::{call_name}"
        if scoped in self._qualified_map:
            return self._qualified_map[scoped], "file_scoped"

        # 2b. A method called on another call's result: `getRoomService().join`.
        # Followed through the inner call's declared return type; without one, only
        # the fenced name-only fallback applies (as for an untyped `obj.method()`).
        if "()." in call_name:
            via_return = self._resolve_call_result_method(call_name, caller, context_file, 0)
            if via_return:
                return via_return, "return_type"
            method = call_name.rsplit(".", 1)[1]
            guessed = self._resolve_dotted_call(f"<call>.{method}", caller, context_file, allow_method_fallback=True)
            # A name guess that lands on the caller itself is the receiver's own same-named
            # method (an interface's `review` called from a class's `review`).
            if guessed and guessed != f"func::{caller.qualified_name}":
                return guessed, "method_name"
            return None

        # 3. Dotted calls: self.method, ClassName.method, obj.method
        if "." in call_name:
            # Strong dotted resolution first (self/this, ClassName.method, imports)
            result = self._resolve_dotted_call(call_name, caller, context_file, allow_method_fallback=False)
            if result:
                return result, "dotted"
            # 3b. Typed receiver: obj is a parameter/field annotated with a class —
            # precise, so it runs before the weak bare-method-name fallbacks.
            typed = self._resolve_typed_receiver_call(call_name, caller, context_file)
            if typed:
                return typed, "typed_receiver"
            # Weak dotted fallbacks (bare method name in same file / unique global).
            # Labeled apart from the strong matches above: the receiver was never
            # identified, so this is a guess on the method name alone.
            result = self._resolve_dotted_call(call_name, caller, context_file, allow_method_fallback=True)
            if result:
                return result, "method_name"

        # 4. Import-aware: check if this name was imported from a known file
        imported = self._get_imported_entities(context_file)
        if call_name in imported:
            return imported[call_name], "import"

        # 5. Same-file entity
        file_entities = self._file_entities.get(context_file.path, {})
        if call_name in file_entities:
            return file_entities[call_name], "same_file"

        # 6. Single-candidate short name (only if unambiguous). Never for a name the
        # file imports from outside the repo (`import { join } from 'node:path'` is
        # not the repo's lone `join`), and never onto a class method — a bare call
        # cannot invoke a method.
        candidates = self._short_to_candidates.get(call_name)
        if (
            candidates
            and len(candidates) == 1
            and not self._is_method_node(candidates[0])
            and not self._is_test_code_for(candidates[0], context_file)
            and call_name not in self._external_import_names(context_file)
        ):
            return candidates[0], "unique_global"

        return None

    # Receivers that are language/runtime globals: `JSON.parse`, `console.warn`,
    # `Math.max`. A method called on one is never a repo function.
    # fmt: off
    _BUILTIN_RECEIVERS = frozenset({
        # JS / TS
        "JSON", "console", "Math", "Object", "Array", "Promise", "Number", "String",
        "Boolean", "Date", "Reflect", "Symbol", "BigInt", "Intl", "Buffer", "process",
        "globalThis", "window", "document", "navigator", "localStorage", "sessionStorage",
        "crypto", "performance", "URL", "Atomics", "WebAssembly",
        # Python
        "os", "sys", "re", "json", "math", "time", "datetime", "logging", "itertools",
        "functools", "collections", "shutil", "subprocess", "random", "string", "typing",
    })

    # Method names of built-in types (arrays, strings, maps, sets, promises, dicts,
    # lists, event targets, fetch responses, loggers). On a receiver whose type is
    # unknown these are overwhelmingly built-in calls, so the weak method-name
    # fallback must not bind them to a same-named repo method.
    _BUILTIN_METHOD_NAMES = frozenset({
        # JS collections / strings
        "join", "push", "pop", "shift", "unshift", "slice", "splice", "concat", "map",
        "filter", "reduce", "reduceRight", "forEach", "find", "findIndex", "findLast",
        "some", "every", "includes", "indexOf", "lastIndexOf", "sort", "reverse", "flat",
        "flatMap", "fill", "at", "keys", "values", "entries", "get", "set", "has", "add",
        "delete", "clear", "split", "trim", "trimStart", "trimEnd", "replace",
        "replaceAll", "match", "matchAll", "test", "exec", "search", "startsWith",
        "endsWith", "padStart", "padEnd", "repeat", "substring", "substr", "charAt",
        "charCodeAt", "codePointAt", "normalize", "localeCompare", "toLowerCase",
        "toUpperCase", "toString", "toFixed", "toJSON", "toISOString",
        "toLocaleString", "toLocaleDateString", "toLocaleTimeString", "valueOf",
        "getTime", "from", "of", "isArray", "assign", "freeze", "parse", "stringify",
        # promises / functions / events / streams / fetch / request context
        "then", "catch", "finally", "resolve", "reject", "all", "allSettled", "race",
        "call", "apply", "bind", "on", "off", "once", "emit", "addEventListener",
        "removeEventListener", "dispatchEvent", "json", "text", "blob", "arrayBuffer",
        "formData", "append", "write", "read", "end", "close", "abort", "next",
        "send", "status", "header", "param", "query",
        # loggers
        "log", "info", "warn", "error", "debug", "trace",
        # Python builtins
        "items", "update", "setdefault", "extend", "insert", "remove", "index",
        "count", "copy", "format", "strip", "lstrip", "rstrip", "lower", "upper",
        "title", "encode", "decode", "startswith", "endswith", "splitlines",
        "isdigit", "isalpha", "union", "intersection", "difference", "discard",
    })
    # fmt: on

    @staticmethod
    def _is_method_node(node_id: str) -> bool:
        """True when a Function node id names a class member (``func::path::Class.method``)."""
        return node_id.startswith("func::") and "." in node_id.rsplit("::", 1)[-1]

    def _is_test_code_for(self, node_id: str, context_file: ParsedFile) -> bool:
        """True when *node_id* lives in a test file and the calling file does not.
        Production code never calls into a test file, so a name-only guess that
        lands there is wrong."""
        parts = node_id.split("::")
        target_path = parts[1] if len(parts) > 2 else ""
        return target_path in self._test_file_paths and context_file.path not in self._test_file_paths

    def _external_import_names(self, context_file: ParsedFile) -> frozenset[str]:
        """Names this file binds via imports that resolve to NO file in the repo
        (packages, runtime modules). A call through one of them leaves the repo, so
        the name-only fallbacks must not bind it to a same-named repo function."""
        cached = self._external_names_cache.get(context_file.path)
        if cached is not None:
            return cached
        names: set[str] = set()
        for imp in context_file.imports:
            # A relative or alias path that failed to resolve is still repo code.
            if imp.is_relative or imp.module_path.startswith((".", "/", "@/", "~/")):
                continue
            if self._resolve_import_to_file_id(imp, context_file):
                continue
            names.update(n for n in imp.imported_names if n != "*")
            names.update(imp.aliases.values())
        result = frozenset(names)
        self._external_names_cache[context_file.path] = result
        return result

    def _is_component_node(self, node_id: str) -> bool:
        """A render target must be a component: a Function, or a concrete Class (a
        React class component). Never a Variable, and never a TS interface/type/enum
        (a `<Foo/>` cannot be a type — that would mis-resolve `<Route/>` to a local
        `type Route`)."""
        if node_id.startswith("func::"):
            return True
        if node_id.startswith("class::"):
            return node_id in self._renderable_class_ids
        return False

    def _find_render_target(
        self,
        name: str,
        caller: ParsedFunction,
        context_file: ParsedFile,
    ) -> tuple[str, str] | None:
        """Resolve a JSX-rendered component name to a component ``(node_id, method)``.

        Renders point at a component (Function/Class), never a Variable. This
        deliberately SKIPS the file-scoped qualified match that :meth:`_find_callee`
        uses first, because a lazy ``const X = lazy(() => import('./X'))`` creates a
        shadowing Variable ``file::X`` in the rendering file — the file-scoped match
        would bind the render to that dead variable instead of the real component.
        Instead it resolves via the import map (the wildcard import a dynamic
        ``import()`` produces already carries the real component), same-file
        components, and an unambiguous global name.
        """
        # 1. Import-aware: explicit static import, or the wildcard import produced by
        #    a lazy `import('./X')` — both map the name to the real component.
        imported = self._get_imported_entities(context_file)
        tid = imported.get(name)
        if tid and self._is_component_node(tid):
            return tid, "import"

        # 2. Namespaced component `<NS.Member/>` (e.g. `<Tabs.Trigger/>`).
        if "." in name:
            result = self._resolve_dotted_call(name, caller, context_file, allow_method_fallback=False)
            if result and self._is_component_node(result):
                return result, "dotted"

        # 3. Same-file component definition.
        tid = self._file_entities.get(context_file.path, {}).get(name)
        if tid and self._is_component_node(tid):
            return tid, "same_file"

        # 4. Unambiguous global: exactly one component with this name repo-wide.
        candidates = [c for c in self._short_to_candidates.get(name, []) if self._is_component_node(c)]
        if len(candidates) == 1:
            return candidates[0], "unique_global"

        return None

    def _resolve_dotted_call(
        self,
        call_name: str,
        caller: ParsedFunction,
        context_file: ParsedFile,
        allow_method_fallback: bool = True,
    ) -> str | None:
        """Resolve dotted calls: self.method, this.method, ClassName.method, obj.method.

        When ``allow_method_fallback`` is False, the weak last-resort heuristics
        (bare method name matched in the same file or as a unique global) are
        skipped — used to let precise typed-receiver resolution run first, so
        ``svc.findAll()`` doesn't wrongly bind to a same-named local method.
        """
        parts = call_name.split(".")
        obj = parts[0]
        method = parts[-1]

        # self.method / this.method -> enclosing class's method (or inherited)
        if obj in ("self", "this"):
            local = caller.qualified_name.split("::")[-1]  # "ClassName.method"
            if "." in local:
                class_name = local.split(".")[0]
                target_qn = f"{context_file.path}::{class_name}.{method}"
                if target_qn in self._qualified_map:
                    return self._qualified_map[target_qn]
                # Try inherited methods via MRO
                class_id = self._id_map.get(class_name) or self._id_map.get(f"{context_file.path}::{class_name}")
                if class_id:
                    inherited = self._resolve_inherited_method(class_id, method)
                    if inherited:
                        return inherited
                # `this.m()` names the receiver: m is the class's own or inherited from a
                # base outside the repo (`this.setState` on a React component), so a guess
                # at another class's m would be wrong. Python's `self.m()` keeps the guess,
                # since mixins call methods only the final class defines.
                if obj == "this" and len(parts) == 2:
                    return None

        # Try file-scoped "ClassName.method" (defined in the same file)
        file_scoped = f"{context_file.path}::{call_name}"
        if file_scoped in self._qualified_map:
            return self._qualified_map[file_scoped]

        # Try inheritance for ClassName.method where ClassName is in same file
        class_id = self._id_map.get(obj) or self._id_map.get(f"{context_file.path}::{obj}")
        if class_id and class_id.startswith("class::"):
            inherited = self._resolve_inherited_method(class_id, method)
            if inherited:
                return inherited

        # Check imported entities for the dotted form
        imported = self._get_imported_entities(context_file)
        if call_name in imported:
            return imported[call_name]

        # obj.method where obj is an imported module/class — look up method
        # in the file that obj was imported from
        is_python = context_file.language == "python"
        for imp in context_file.imports:
            # Check if obj matches an imported name or the module basename
            mod_basename = imp.module_path.rsplit("/", 1)[-1].split(".")[0]
            # `aliases` maps original name -> local alias, so the receiver as written
            # in the calling file (`import { db as database }` -> `database.query()`)
            # is an alias VALUE.
            is_match = obj in imp.imported_names or obj in imp.aliases.values() or obj == mod_basename
            if not is_match:
                continue
            target_file_id = self._resolve_import_to_file_id(imp, context_file)
            if target_file_id:
                target_path = target_file_id[6:]  # strip "file::"
                # For JS/TS, prefer exported entities; Python allows all
                if is_python:
                    target_entities = self._file_entities.get(target_path, {})
                else:
                    target_entities = self._exported_file_entities.get(target_path, {})
                    if method not in target_entities:
                        # Fall back to all entities (some files may not mark exports)
                        target_entities = self._file_entities.get(target_path, {})
                if method in target_entities:
                    return target_entities[method]

                # Python: obj may be a submodule imported via __init__.py.
                # e.g. "from marshmallow import fields" -> fields.Nested
                # The import resolves to __init__.py but "fields" is a
                # submodule.  Try resolving "obj" as a module path.
                if is_python and target_path.endswith("/__init__.py"):
                    pkg_dir = target_path.rsplit("/", 1)[0]
                    submod_path = f"{pkg_dir}/{obj}"
                    # Check file entities for the submodule file
                    for ext in (".py", ""):
                        sub_file_id = self._path_to_id.get(submod_path + ext) or self._stem_to_id.get(submod_path)
                        if sub_file_id:
                            sub_path = sub_file_id[6:]
                            sub_entities = self._file_entities.get(sub_path, {})
                            if method in sub_entities:
                                return sub_entities[method]
                            break

        if not allow_method_fallback:
            return None

        # Everything below guesses from the bare method name: the receiver was not
        # identified. Refuse the guess when the receiver is plainly not repo code —
        # a runtime global (`JSON.parse`), a name imported from outside the repo
        # (`path.join`, `z.object`) — or when the method is a built-in type's
        # (`items.join`, `cache.set`), which is what an untyped receiver usually is.
        if (
            obj in self._BUILTIN_RECEIVERS
            or method in self._BUILTIN_METHOD_NAMES
            or obj in self._external_import_names(context_file)
        ):
            return None

        # Last resort: a method of that name in the same file. `x.method()` reaches a
        # class member, never the file's own top-level function of the same name
        # (`createHash(...).digest()` is not the file's `digest`).
        file_entities = self._file_entities.get(context_file.path, {})
        if method in file_entities and self._is_method_node(file_entities[method]):
            return file_entities[method]

        # Single-candidate for the method name. `x.method()` can only reach a class
        # member, never a lone top-level function that happens to share the name.
        candidates = self._short_to_candidates.get(method)
        if (
            candidates
            and len(candidates) == 1
            and self._is_method_node(candidates[0])
            and not self._is_test_code_for(candidates[0], context_file)
        ):
            return candidates[0]

        return None

    # Tokens that appear in type expressions but never name a user-defined class.
    _TYPE_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    _TYPE_NOISE = frozenset(
        {
            "Optional",
            "Union",
            "List",
            "list",
            "Dict",
            "dict",
            "Set",
            "set",
            "Tuple",
            "tuple",
            "Sequence",
            "Iterable",
            "Iterator",
            "Mapping",
            "Awaitable",
            "Coroutine",
            "Promise",
            "Array",
            "ReadonlyArray",
            "Record",
            "Map",
            "Any",
            "None",
            "null",
            "undefined",
            "void",
            "str",
            "int",
            "float",
            "bool",
            "bytes",
            "object",
            "string",
            "number",
            "boolean",
        }
    )

    # Resolutions precise enough to follow a declared return type from. A head guessed
    # from its name alone is not followed: the guess would compound.
    _FOLLOWABLE_RESOLUTIONS = frozenset(
        {"exact", "file_scoped", "typed_receiver", "return_type", "import", "dotted", "same_file"}
    )

    def _resolve_call_result_method(
        self, call_name: str, caller: ParsedFunction, context_file: ParsedFile, depth: int
    ) -> str | None:
        """Resolve ``make().method`` (or ``a().b().method``) through declared return types.

        The inner call is resolved first; its function's return annotation must name
        exactly one known class (``RoomService``, ``Promise<RoomService>``,
        ``RoomService | null``), and the method is looked up on that class and its
        bases. Untyped, ambiguous, or name-guessed steps give None.
        """
        if depth > 4:
            return None
        head, _, method = call_name.rpartition("().")
        if not head or not method:
            return None
        if "()." in head:
            head_id = self._resolve_call_result_method(head, caller, context_file, depth + 1)
        else:
            match = self._find_callee(head, caller, context_file)
            head_id = match[0] if match and match[1] in self._FOLLOWABLE_RESOLUTIONS else None
        if not head_id or not head_id.startswith("func::"):
            return None
        return_type = self._func_return_types.get(head_id)
        if not return_type:
            return None
        if return_type.strip() == "this":
            # `clone(): this` returns the receiver's own class. Known for `this.clone()`:
            # the caller's class, which may be a subclass of the one that declares clone.
            local = caller.qualified_name.split("::")[-1]
            if not head.startswith("this.") or "." not in local:
                return None
            class_id = self._id_map.get(f"{context_file.path}::{local.split('.')[0]}")
            if not class_id or not class_id.startswith("class::"):
                return None
            method_qn = f"{class_id[len('class::') :]}.{method}"
            return self._qualified_map.get(method_qn) or self._resolve_inherited_method(class_id, method)
        return self._resolve_method_on_type(return_type, method)

    def _resolve_typed_receiver_call(
        self,
        call_name: str,
        caller: ParsedFunction,
        context_file: ParsedFile,
    ) -> str | None:
        """Resolve ``obj.method()`` via ``obj``'s class type annotation.

        ``obj`` may be a parameter (``def handle(svc: UserService): svc.create()``)
        or a field of the calling method's class (``this.userService.create()``,
        where ``userService`` is a constructor-injected ``UserService``). Both
        resolve to ``UserService.create``. Precise by design: driven by the explicit
        annotation, and only when it names exactly one known class — ambiguous or
        untyped receivers are left unresolved rather than guessed.
        """
        parts = call_name.split(".")
        if len(parts) != 2:  # only single-level obj.method (this. is stripped by parsers)
            return None
        obj, method = parts

        # Receiver type: a parameter annotation, else a field of the caller's class.
        type_expr = next((ptype for pname, ptype in caller.typed_parameters if pname == obj and ptype), None)
        if not type_expr:
            type_expr = self._caller_field_type(caller, context_file, obj)
        if not type_expr:
            return None

        return self._resolve_method_on_type(type_expr, method)

    def _caller_field_type(self, caller: ParsedFunction, context_file: ParsedFile, field: str) -> str | None:
        """The declared type of ``field`` on the class enclosing ``caller`` (if any)."""
        local = caller.qualified_name.split("::")[-1]  # "ClassName.method" for a method
        if "." not in local:
            return None
        class_qn = f"{context_file.path}::{local.split('.')[0]}"
        return self._class_field_types.get(class_qn, {}).get(field)

    def _resolve_method_on_type(self, type_expr: str, method: str) -> str | None:
        """Resolve ``method`` on the single known class named in ``type_expr``."""
        class_ids: list[str] = []
        for tok in self._TYPE_IDENT_RE.findall(type_expr):
            if tok in self._TYPE_NOISE:
                continue
            cid = self._id_map.get(tok)
            if cid and cid.startswith("class::") and cid not in class_ids:
                class_ids.append(cid)
        if len(class_ids) != 1:
            return None  # zero or ambiguous -> stay precise

        class_id = class_ids[0]
        method_qn = f"{class_id[len('class::') :]}.{method}"  # "file::ClassName.method"
        if method_qn in self._qualified_map:
            return self._qualified_map[method_qn]
        return self._resolve_inherited_method(class_id, method)

    def _resolve_inherited_method(
        self, class_id: str, method_name: str, _visited: set[str] | None = None
    ) -> str | None:
        """Walk the inheritance chain iteratively to find a method defined in a base class."""
        visited: set[str] = set() if _visited is None else _visited
        if class_id in visited:
            return None  # prevent cycles
        visited.add(class_id)

        stack: list[str] = list(reversed(self._class_bases.get(class_id, [])))
        while stack:
            base_id = stack.pop()
            # Check if the base class directly defines this method
            base_methods = self._class_methods.get(base_id, {})
            if method_name in base_methods:
                return base_methods[method_name]
            if base_id in visited:
                continue
            visited.add(base_id)
            stack.extend(reversed(self._class_bases.get(base_id, [])))
        return None

    def _get_imported_entities(self, context_file: ParsedFile) -> dict[str, str]:
        """Build a map of name -> node_id for entities imported into a file.

        For wildcard imports (import * from), only exported entities are
        included. For named imports, we trust the import statement as the
        source of truth (the name was explicitly requested).

        For Python files, all entities are considered importable since Python
        has no export keyword — visibility is by convention only.

        Results are cached per file path to avoid recomputation.
        """
        cache_key = context_file.path
        if cache_key in self._import_cache:
            return self._import_cache[cache_key]

        is_python = context_file.language == "python"
        imported: dict[str, str] = {}

        for imp in context_file.imports:
            target_file_id = self._resolve_import_to_file_id(imp, context_file)
            if not target_file_id:
                continue
            target_path = target_file_id[6:]  # strip "file::"
            target_entities = self._file_entities.get(target_path, {})

            # Include re-exported entities (Python __init__.py / TS/JS barrel files)
            reexports = self._init_reexport_entities.get(target_path, {})

            if imp.is_wildcard:
                # Wildcard: only exported entities (or all for Python)
                if is_python:
                    imported.update(target_entities)
                    imported.update(reexports)
                else:
                    exported = self._exported_file_entities.get(target_path, {})
                    imported.update(exported)
                    imported.update(reexports)
            else:
                for name in imp.imported_names:
                    alias = imp.aliases.get(name)
                    if name in target_entities:
                        imported[name] = target_entities[name]
                        if alias:
                            imported[alias] = target_entities[name]
                    elif name in reexports:
                        imported[name] = reexports[name]
                        if alias:
                            imported[alias] = reexports[name]
                    elif alias and alias in target_entities:
                        imported[alias] = target_entities[alias]
                    elif alias and alias in reexports:
                        imported[alias] = reexports[alias]

        self._import_cache[cache_key] = imported
        return imported

    def _resolve_import_to_file_id(self, imp: ParsedImport, context_file: ParsedFile) -> str | None:
        """Resolve an import to a file ID using pre-built path maps."""
        file_dir = context_file.path.replace("\\", "/")
        file_dir = file_dir.rsplit("/", 1)[0] if "/" in file_dir else ""
        return self._resolve_single_import(
            imp,
            file_dir,
            context_file.language,
            self._path_to_id,
            self._stem_to_id,
            self._dir_index_to_id,
            self._pymodule_to_id,
            self._source_roots,
        )

    def _resolve_test_edges(
        self,
        parsed_files: list[ParsedFile],
        result: IngestionResult,
        batch: BatchCollector,
    ) -> None:
        """Create TESTS edges from test files to the production files they import.

        Skips imports that resolve to other test files or test helpers, and type-only
        imports (erased at runtime, so the test never runs that file's code).
        """
        for pf in parsed_files:
            if not pf.is_test_file:
                continue
            test_file_id = f"file::{pf.path}"
            file_dir = pf.path.replace("\\", "/")
            file_dir = file_dir.rsplit("/", 1)[0] if "/" in file_dir else ""

            targets_seen: set[str] = set()
            for imp in pf.imports:
                if imp.is_type_only:
                    continue
                target_id = self._resolve_single_import(
                    imp,
                    file_dir,
                    pf.language,
                    self._path_to_id,
                    self._stem_to_id,
                    self._dir_index_to_id,
                    self._pymodule_to_id,
                    self._source_roots,
                )
                if not target_id or target_id == test_file_id:
                    continue
                target_path = target_id[6:]  # strip "file::"
                # Skip if target is also a test file
                if target_path in self._test_file_paths:
                    continue
                # Deduplicate (a test file may import multiple names from same file)
                if target_id in targets_seen:
                    continue
                targets_seen.add(target_id)

                batch.add_merge_relationship("TESTS", test_file_id, target_id)
                result.test_coverage_edges += 1

    def _resolve_dependency_usage(self, parsed_files: list[ParsedFile], batch: BatchCollector) -> None:
        """Create USES_DEPENDENCY edges from functions to external dependencies.

        A function USES_DEPENDENCY a package when it calls a name that was
        imported from that package (and didn't resolve to an internal entity).
        """
        for pf in parsed_files:
            ext_map = self._file_external_imports.get(pf.path)
            if not ext_map:
                continue

            for func in pf.functions:
                self._link_func_to_deps(func, pf, ext_map, batch)
            for cls in pf.classes:
                for method in cls.methods:
                    self._link_func_to_deps(method, pf, ext_map, batch)

    def _link_func_to_deps(
        self,
        func: ParsedFunction,
        context_file: ParsedFile,
        ext_map: dict[str, str],
        batch: BatchCollector,
    ) -> None:
        """Check each call/render in a function against external imports."""
        caller_id = f"func::{func.qualified_name}"
        seen_deps: set[str] = set()

        def link(name: str, dep_id: str | None) -> None:
            if dep_id and dep_id not in seen_deps:
                seen_deps.add(dep_id)
                batch.add_merge_relationship("USES_DEPENDENCY", caller_id, dep_id)

        for call_name in func.calls:
            # Skip calls that resolved to internal entities
            if self._find_callee(call_name, func, context_file):
                continue
            bare = call_name.split(".")[-1] if "." in call_name else call_name
            obj = call_name.split(".")[0] if "." in call_name else call_name
            link(call_name, ext_map.get(bare) or ext_map.get(obj))

        # Render-only usage of a package: `import { Button } from '@mui/material'`
        # consumed purely as `<Button/>` (never called). The JSX tag is in `renders`,
        # not `calls`, so link it to the dependency too (unresolved => external).
        for comp_name in func.renders:
            if self._find_render_target(comp_name, func, context_file):
                continue
            bare = comp_name.split(".")[-1] if "." in comp_name else comp_name
            obj = comp_name.split(".")[0] if "." in comp_name else comp_name
            link(comp_name, ext_map.get(bare) or ext_map.get(obj))

    def _resolve_base(self, base_name: str, context_file: ParsedFile) -> str | None:
        """Resolve a base/extends name to a known class node ID.

        Handles generics (Foo<Bar> -> Foo), dotted refs (React.Component -> Component),
        and utility types (Omit<Foo, 'x'> -> Foo).
        """
        # Strip generic parameters: Component<Props> -> Component
        clean = base_name.split("<")[0].strip()
        if not clean:
            return None

        # Strip wrapping quotes (e.g. from Omit<...> inner types)
        clean = clean.strip("'\"")

        # Try exact match first
        if clean in self._id_map:
            return self._id_map[clean]

        # For dotted names like React.Component, try the last segment
        if "." in clean:
            last_part = clean.rsplit(".", 1)[-1]
            if last_part in self._id_map:
                return self._id_map[last_part]

        # Try file-scoped qualified name
        scoped = f"{context_file.path}::{clean}"
        if scoped in self._id_map:
            return self._id_map[scoped]

        # Try matching against imported names in the file
        for imp in context_file.imports:
            for iname in imp.imported_names:
                if iname == clean:
                    full_name = f"{imp.module_path}.{iname}" if imp.module_path else iname
                    if full_name in self._id_map:
                        return self._id_map[full_name]

        return None

    def _resolve_imports(
        self,
        parsed_files: list[ParsedFile],
        result: IngestionResult,
        batch: BatchCollector,
    ) -> None:
        """Create IMPORTS edges between File nodes based on import statements.

        Path maps and source roots are pre-built during Phase 1.
        """
        # Collect external dependencies (npm packages, Python stdlib/pypi)
        external_deps: dict[str, set[str]] = {}  # package_name -> set of importing files

        for pf in parsed_files:
            file_id = f"file::{pf.path}"
            file_dir = pf.path.replace("\\", "/")
            file_dir = file_dir.rsplit("/", 1)[0] if "/" in file_dir else ""
            # Union the names each importing file pulls from a given target, so the
            # IMPORTS edge carries WHICH symbols were imported (a file can import the
            # same target via several statements). Enables symbol-level dead-export
            # detection instead of the coarse "is the file imported at all" floor.
            edge_names: dict[str, set[str]] = {}
            # Names only passed on (`export * from`), never used here. Kept apart so the
            # dead-export check can follow a barrel instead of reading `*` as "uses all".
            edge_used: dict[str, set[str]] = {}
            edge_passed: dict[str, set[str]] = {}
            # Targets reached by at least one import that exists at runtime. An edge made
            # only of `import type` is erased by the compiler, so it cannot form a cycle.
            edge_runtime: set[str] = set()

            for imp in pf.imports:
                imp_id = f"import::{pf.path}::{imp.line}"
                target_id = self._resolve_single_import(
                    imp,
                    file_dir,
                    pf.language,
                    self._path_to_id,
                    self._stem_to_id,
                    self._dir_index_to_id,
                    self._pymodule_to_id,
                    self._source_roots,
                )
                if target_id and target_id != file_id:
                    edge_names.setdefault(target_id, set()).update(imp.imported_names)
                    split = edge_passed if imp.is_reexport else edge_used
                    split.setdefault(target_id, set()).update(imp.imported_names)
                    if not imp.is_type_only:
                        edge_runtime.add(target_id)
                    self._import_resolved[imp_id] = True
                    # Track test file import targets for TESTS_FUNCTION resolution (JS/TS only).
                    # A type-only import is erased at runtime, so it exercises nothing.
                    if pf.is_test_file and pf.language != "python" and not imp.is_type_only:
                        target_path = target_id[6:]  # strip "file::"
                        if target_path not in self._test_file_paths:
                            self._test_file_import_targets.setdefault(pf.path, set()).add(target_id)
                elif not target_id and not imp.is_relative:
                    self._import_resolved[imp_id] = False
                    # Unresolved non-relative import = external dependency
                    pkg = self._extract_package_name(imp.module_path, pf.language)
                    if pkg:
                        if pkg not in external_deps:
                            external_deps[pkg] = set()
                        external_deps[pkg].add(pf.path)
                        # Track which names this file imports from this package
                        ext_map = self._file_external_imports.setdefault(pf.path, {})
                        dep_id = f"dep::{pkg}"
                        for name in imp.imported_names:
                            ext_map[name] = dep_id
                            alias = imp.aliases.get(name)
                            if alias:
                                ext_map[alias] = dep_id
                        # Also map the module basename (e.g. "React" from "react")
                        mod_base = imp.module_path.rsplit("/", 1)[-1].split(".")[0]
                        ext_map[mod_base] = dep_id

            # One IMPORTS edge per (file, target) carrying the union of imported names,
            # so dead-export detection can ask "was THIS export imported by name?".
            # `reexports` holds the names the file only re-exports (not also imports), and
            # `type_only` marks an edge made only of type imports.
            for target_id, names in edge_names.items():
                passed = edge_passed.get(target_id, set()) - edge_used.get(target_id, set())
                batch.add_merge_relationship(
                    "IMPORTS",
                    file_id,
                    target_id,
                    {
                        "names": sorted(names),
                        "reexports": sorted(passed),
                        "type_only": target_id not in edge_runtime,
                    },
                )

        # Create Dependency nodes — with optional staleness/vulnerability enrichment
        from gristle.ingestion.dependency_checker import check_dependencies

        deps_to_check: list[tuple[str, str, str]] = []
        for pkg_name in external_deps:
            version = self._dependency_versions.get(pkg_name, "")
            if not version:
                normalized = pkg_name.lower().replace("-", "_")
                version = self._dependency_versions.get(normalized, "")
            ecosystem = self._dependency_ecosystems.get(
                pkg_name, self._dependency_ecosystems.get(pkg_name.lower().replace("-", "_"), "")
            )
            if version and ecosystem:
                # Check what is installed when a lockfile says so, else the declared range.
                deps_to_check.append((pkg_name, self._dependency_resolved_versions.get(pkg_name) or version, ecosystem))

        enrichments = check_dependencies(
            deps_to_check,
            timeout=settings.dependency_timeout_seconds,
            max_workers=settings.dependency_concurrency,
            enabled=settings.dependency_check_enabled,
        )

        for pkg_name, importers in external_deps.items():
            dep_id = f"dep::{pkg_name}"
            # Look up version from manifest files (try exact name, then normalized)
            version = self._dependency_versions.get(pkg_name, "")
            if not version:
                normalized = pkg_name.lower().replace("-", "_")
                version = self._dependency_versions.get(normalized, "")

            health = enrichments.get(pkg_name)
            batch.add_node(
                "Dependency",
                {
                    "id": dep_id,
                    "name": pkg_name,
                    "import_count": len(importers),
                    "version": version,
                    "resolved_version": self._dependency_resolved_versions.get(pkg_name, ""),
                    "latest_version": health.latest_version if health else "",
                    "is_outdated": health.is_outdated if health else False,
                    "vulnerability_count": len(health.vulnerability_ids) if health else 0,
                    "vulnerabilities": health.vulnerability_ids if health else [],
                    "checked_at": health.checked_at if health else "",
                },
            )
            result.dependencies_found += 1
            if health and health.is_outdated:
                result.dependencies_outdated += 1
            if health and health.vulnerability_ids:
                result.dependencies_vulnerable += 1
            # Link importing files to the dependency
            for file_path in importers:
                file_id = f"file::{file_path}"
                batch.add_merge_relationship("DEPENDS_ON", file_id, dep_id)

        # Link functions to the external dependencies they use
        self._resolve_dependency_usage(parsed_files, batch)

        # Update Import nodes with resolved status
        if self._import_resolved:
            updates = [{"id": imp_id, "resolved": resolved} for imp_id, resolved in self._import_resolved.items()]
            counts = batch.flush()
            result.nodes_created += counts["nodes_created"]
            result.relationships_created += counts["relationships_created"]
            for i in range(0, len(updates), 200):
                chunk = updates[i : i + 200]
                self.graph.execute(
                    "UNWIND $items AS item MATCH (n:Import) WHERE n.id = item.id SET n.resolved = item.resolved",
                    {"items": chunk},
                )

    @staticmethod
    def _load_npm_lock(directory: Path) -> dict[str, str]:
        """Read the npm/pnpm lockfile in *directory* as ``{install path: version}``.

        Keys follow package-lock's layout whatever the source format:
        ``node_modules/<name>`` for an install at that directory's top level,
        ``<workspace>/node_modules/<name>`` for a workspace member's own install,
        and ``<workspace>`` (any value) marking that member. Empty when the
        directory has no ``package-lock.json`` (v1-v3) or ``pnpm-lock.yaml``.
        """
        installs: dict[str, str] = {}

        lock_json = directory / "package-lock.json"
        if lock_json.is_file():
            try:
                data = json.loads(read_text_file(lock_json))
            except (json.JSONDecodeError, OSError):
                data = None
            if isinstance(data, dict):
                packages = data.get("packages")  # lockfile v2/v3
                if isinstance(packages, dict):
                    for key, entry in packages.items():
                        version = entry.get("version") if isinstance(entry, dict) else None
                        if key:
                            installs[key] = version if isinstance(version, str) else ""
                legacy = data.get("dependencies")  # lockfile v1
                if isinstance(legacy, dict):
                    for name, entry in legacy.items():
                        version = entry.get("version") if isinstance(entry, dict) else None
                        if isinstance(version, str):
                            installs.setdefault(f"node_modules/{name}", version)

        pnpm_lock = directory / "pnpm-lock.yaml"
        if pnpm_lock.is_file():
            try:
                import yaml

                data = yaml.safe_load(read_text_file(pnpm_lock))
            except (OSError, yaml.YAMLError):
                data = None
            if isinstance(data, dict):
                # v6+: importers.<dir>.<section>.<name>.version; older: top-level sections
                importers = data.get("importers")
                scopes = importers if isinstance(importers, dict) else {".": data}
                for importer, scope in scopes.items():
                    if not isinstance(scope, dict):
                        continue
                    prefix = "" if importer == "." else f"{importer}/"
                    if prefix:
                        installs.setdefault(importer, "")
                    for section in ("dependencies", "devDependencies", "optionalDependencies"):
                        deps = scope.get(section)
                        if not isinstance(deps, dict):
                            continue
                        for name, entry in deps.items():
                            version = entry.get("version") if isinstance(entry, dict) else entry
                            # "4.13.21(typescript@5.4.5)" carries peer info; "link:../x" is a workspace link
                            if isinstance(version, str) and version[:1].isdigit():
                                installs.setdefault(f"{prefix}node_modules/{name}", version.split("(", 1)[0])
        return installs

    def _read_npm_lockfiles(self, root: Path, declared_in: dict[str, str]) -> None:
        """Record the exact version each npm dependency is installed at.

        A manifest declares a range (``^4.12.34``); the lockfile pins what actually
        runs (``4.13.21``). Advisories must be checked against the pinned version —
        checking the bottom of the range reports vulnerabilities that were patched
        in the version in use. ``yarn.lock`` is not read.

        *declared_in* maps a package to the directory of the manifest declaring it
        ("." = repo root). The lockfile consulted is the one that governs that
        manifest: its own directory's, or the root's when the root lockfile lists
        the directory as a workspace member (then the member's own install wins
        over the hoisted one, which can be a different major pulled in by an
        unrelated dependency). A nested package with neither is left unresolved —
        the root's hoisted copy says nothing about what it installs.
        """
        locks: dict[str, dict[str, str]] = {}

        def lock_in(rel_dir: str) -> dict[str, str]:
            if rel_dir not in locks:
                locks[rel_dir] = self._load_npm_lock(root / rel_dir)
            return locks[rel_dir]

        root_lock = lock_in(".")
        for name, decl_dir in declared_in.items():
            version: str | None = None
            if decl_dir == ".":
                version = root_lock.get(f"node_modules/{name}")
            else:
                own_lock = lock_in(decl_dir)
                if own_lock:
                    version = own_lock.get(f"node_modules/{name}")
                elif decl_dir in root_lock:
                    version = root_lock.get(f"{decl_dir}/node_modules/{name}") or root_lock.get(f"node_modules/{name}")
            if version:
                self._dependency_resolved_versions[name] = version

    def _extract_dependency_versions(self, repo_path: str) -> None:
        """Extract dependency version strings from manifest files.

        Reads package.json, requirements.txt, and pyproject.toml to build
        a package_name -> version_string map used when creating Dependency nodes.
        """
        root = Path(repo_path)

        # package.json (JS/TS): the root manifest first, then every workspace
        # package's own manifest (apps/*, packages/*). The root wins on a clash; a
        # dependency declared only by a workspace package still gets a version.
        manifests = [root / "package.json"]
        declared_in: dict[str, str] = {}  # package -> dir of the manifest that declares it ("." = root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in settings.excluded_dirs)
            if "package.json" in filenames and Path(dirpath) != root:
                manifests.append(Path(dirpath) / "package.json")
        for pkg_json in manifests:
            if not pkg_json.is_file():
                continue
            try:
                data = json.loads(read_text_file(pkg_json))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, dict):
                continue
            for section in ("dependencies", "devDependencies", "peerDependencies"):
                deps = data.get(section, {})
                if isinstance(deps, dict):
                    for name, version in deps.items():
                        if isinstance(version, str) and name not in self._dependency_versions:
                            self._dependency_versions[name] = version
                            self._dependency_ecosystems[name] = "npm"
                            declared_in[name] = pkg_json.parent.relative_to(root).as_posix()

        self._read_npm_lockfiles(root, declared_in)

        # requirements.txt (Python)
        for req_file in ("requirements.txt", "requirements-dev.txt", "requirements_dev.txt"):
            req_path = root / req_file
            if req_path.is_file():
                try:
                    for line in read_text_file(req_path).splitlines():
                        line = line.strip()
                        if not line or line.startswith("#") or line.startswith("-"):
                            continue
                        # Parse: package==1.0.0, package>=1.0.0, package~=1.0.0, etc.
                        m = re.match(r"^([a-zA-Z0-9_.-]+)\s*([><=!~]+.+)?", line)
                        if m:
                            pkg = m.group(1).lower().replace("-", "_")
                            version = m.group(2)
                            if version:
                                self._dependency_versions[pkg] = version.strip()
                                self._dependency_ecosystems[pkg] = "PyPI"
                except OSError:
                    pass

        # pyproject.toml (Python)
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            try:
                import tomllib

                data = tomllib.loads(read_text_file(pyproject))
                # PEP 621: [project.dependencies]
                project_deps = data.get("project", {}).get("dependencies", [])
                for dep_str in project_deps:
                    if isinstance(dep_str, str):
                        m = re.match(r"^([a-zA-Z0-9_.-]+)\s*([><=!~]+.+)?", dep_str)
                        if m:
                            pkg = m.group(1).lower().replace("-", "_")
                            version = m.group(2)
                            if version:
                                self._dependency_versions[pkg] = version.strip()
                                self._dependency_ecosystems[pkg] = "PyPI"
                # Optional deps
                optional = data.get("project", {}).get("optional-dependencies", {})
                for group_deps in optional.values():
                    if isinstance(group_deps, list):
                        for dep_str in group_deps:
                            if isinstance(dep_str, str):
                                m = re.match(r"^([a-zA-Z0-9_.-]+)\s*([><=!~]+.+)?", dep_str)
                                if m:
                                    pkg = m.group(1).lower().replace("-", "_")
                                    version = m.group(2)
                                    if version:
                                        self._dependency_versions[pkg] = version.strip()
                                        self._dependency_ecosystems[pkg] = "PyPI"
            except (ImportError, OSError, Exception):
                pass

    def _process_config_files(
        self,
        repo_path: str,
        parsed_files: list[ParsedFile],
        result: IngestionResult,
    ) -> None:
        """Walk config files, create File/EnvVar nodes, and resolve USES_ENV edges."""
        batch = BatchCollector(self.graph, self._batch_size)

        # 1. Walk and parse config files
        config_walked = walk_config_files(repo_path)
        for wf in config_walked:
            try:
                content = read_text_file(wf.absolute_path)
            except OSError as e:
                logger.warning("Cannot read config file %s: %s", wf.relative_path, e)
                continue

            parsed_config = parse_config_file(wf.relative_path, content)
            if parsed_config is None:
                continue

            result.config_files_processed += 1
            file_id = f"file::{wf.relative_path}"

            # Create File node with config_type and config-specific properties
            props: dict[str, object] = {
                "id": file_id,
                "path": wf.relative_path,
                "language": "config",
                "line_count": parsed_config.line_count,
                "is_test_file": False,
                "config_type": parsed_config.config_type,
            }
            # Add config-specific properties (config_scripts, config_target, etc.)
            for key, value in parsed_config.properties.items():
                props[key] = value

            batch.add_node("File", props)

            # Create EnvVar nodes from this config file
            for env_var in parsed_config.env_vars:
                env_id = f"envvar::{env_var.name}"
                if env_var.name not in self._env_var_ids:
                    batch.add_node(
                        "EnvVar",
                        {
                            "id": env_id,
                            "name": env_var.name,
                            "default_value": env_var.default_value or "",
                            "required": env_var.required,
                        },
                    )
                    self._env_var_ids[env_var.name] = env_id
                    result.env_vars_found += 1
                # Link EnvVar to the config file it was defined in
                batch.add_merge_relationship("DEFINED_IN", env_id, file_id)

        # 2. Create EnvVar nodes from source file env_var_refs (if not already created)
        # and resolve USES_ENV edges from source files to EnvVar nodes
        for pf in parsed_files:
            if not pf.env_var_refs:
                continue
            file_id = f"file::{pf.path}"
            for var_name in pf.env_var_refs:
                env_id = f"envvar::{var_name}"
                if var_name not in self._env_var_ids:
                    # Create the EnvVar node (referenced but not defined in a config)
                    batch.add_node(
                        "EnvVar",
                        {
                            "id": env_id,
                            "name": var_name,
                            "default_value": "",
                            "required": False,
                        },
                    )
                    self._env_var_ids[var_name] = env_id
                    result.env_vars_found += 1
                # USES_ENV: source file -> env var
                batch.add_merge_relationship("USES_ENV", file_id, env_id)

        # Flush config batch
        counts = batch.flush()
        result.nodes_created += counts["nodes_created"]
        result.relationships_created += counts["relationships_created"]

    def _register_python_source_roots(self, parsed_files: list[ParsedFile]) -> None:
        """Detect Python source roots (e.g. ``src/``) and register module
        keys with the source root prefix stripped.

        A Python source root is a directory that contains packages
        (dirs with ``__init__.py``) but is not itself a Python package
        (no ``__init__.py``).  Common examples: ``src/``, ``lib/``.

        For a file like ``src/marshmallow/schema.py`` whose full module
        key is ``src.marshmallow.schema``, this method adds the key
        ``marshmallow.schema`` so that ``from marshmallow.schema import X``
        resolves correctly.
        """
        py_paths = {pf.path.replace("\\", "/") for pf in parsed_files if pf.language == "python"}
        if not py_paths:
            return

        # Find directories that contain __init__.py
        init_dirs: set[str] = set()
        for p in py_paths:
            basename = p.rsplit("/", 1)[-1] if "/" in p else p
            if basename == "__init__.py":
                pkg_dir = p.rsplit("/", 1)[0] if "/" in p else ""
                if pkg_dir:
                    init_dirs.add(pkg_dir)

        # A source root is a first-level directory that is NOT a package
        # but contains child packages.  e.g. "src" contains "src/marshmallow"
        # which has __init__.py, but "src/__init__.py" doesn't exist.
        first_dirs: set[str] = set()
        for p in py_paths:
            if "/" in p:
                first_dirs.add(p.split("/")[0])

        python_source_roots: list[str] = []
        for d in first_dirs:
            if d not in init_dirs and any(id_.startswith(d + "/") for id_ in init_dirs):
                python_source_roots.append(d)

        if not python_source_roots:
            return

        logger.info("Python source roots detected: %s", python_source_roots)

        # Register stripped module keys
        for full_module, file_id in list(self._pymodule_to_id.items()):
            for root in python_source_roots:
                prefix = root + "."
                if full_module.startswith(prefix):
                    stripped = full_module[len(prefix) :]
                    if stripped and stripped not in self._pymodule_to_id:
                        self._pymodule_to_id[stripped] = file_id

    def _build_init_reexport_maps(self, parsed_files: list[ParsedFile]) -> None:
        """Build re-export maps for barrel/package entry files.

        Handles both Python ``__init__.py`` and TS/JS ``index.ts``/``index.js``
        barrel files.  When a barrel file re-exports entities from siblings
        (e.g. ``from .schema import Schema`` or ``export { Button } from './Button'``),
        those names become available through the barrel's namespace.

        Uses fixed-point iteration (up to 5 passes) so that multi-level
        barrel chains (barrel → barrel → definition) resolve correctly.
        """
        # Identify barrel files once upfront
        barrel_files: list[tuple[ParsedFile, str, bool]] = []  # (pf, normalized, is_py_init)
        for pf in parsed_files:
            normalized = pf.path.replace("\\", "/")
            is_py_init = pf.language == "python" and normalized.endswith("/__init__.py")
            is_ts_index = (
                pf.language in ("typescript", "javascript")
                and "/" in normalized
                and normalized.rsplit("/", 1)[-1].startswith("index.")
            )
            if is_py_init or is_ts_index:
                barrel_files.append((pf, normalized, is_py_init))

        for _pass in range(5):
            new_count = 0
            for pf, normalized, is_py_init in barrel_files:
                new_count += self._resolve_barrel_reexports(pf, normalized, is_py_init)
            if new_count == 0:
                break
            logger.debug("Barrel re-export pass %d: %d new entities", _pass + 1, new_count)

    def _resolve_barrel_reexports(
        self,
        pf: ParsedFile,
        normalized: str,
        is_py_init: bool,
    ) -> int:
        """Resolve re-exports for a single barrel file. Returns count of new entities added."""
        file_dir = normalized.rsplit("/", 1)[0] if "/" in normalized else ""
        existing = self._init_reexport_entities.get(pf.path, {})
        reexports: dict[str, str] = dict(existing)

        for imp in pf.imports:
            target_file_id = self._resolve_single_import(
                imp,
                file_dir,
                pf.language,
                self._path_to_id,
                self._stem_to_id,
                self._dir_index_to_id,
                self._pymodule_to_id,
                self._source_roots,
            )
            if not target_file_id:
                continue
            target_path = target_file_id[6:]  # strip "file::"
            # Combine direct file entities with any re-exports from the target
            target_entities = dict(self._file_entities.get(target_path, {}))
            target_reexports = self._init_reexport_entities.get(target_path, {})
            target_entities.update(target_reexports)

            if imp.is_wildcard:
                if is_py_init:
                    reexports.update(target_entities)
                else:
                    exported = self._exported_file_entities.get(target_path, {})
                    if exported:
                        # Also include re-exports from the target barrel
                        merged = dict(exported)
                        merged.update(target_reexports)
                        reexports.update(merged)
                    else:
                        reexports.update(target_entities)
            else:
                for name in imp.imported_names:
                    alias = imp.aliases.get(name)
                    export_name = alias or name
                    if name in target_entities:
                        reexports[export_name] = target_entities[name]
                        if alias:
                            reexports[name] = target_entities[name]
                    elif alias and alias in target_entities:
                        reexports[alias] = target_entities[alias]

        new_count = len(reexports) - len(existing)
        if reexports:
            self._init_reexport_entities[pf.path] = reexports
            if new_count > 0:
                logger.debug("%s re-exports %d entities (+%d new)", pf.path, len(reexports), new_count)
        return new_count

    @staticmethod
    def _detect_source_roots(parsed_files: list[ParsedFile]) -> list[str]:
        """Auto-detect common source root prefixes like 'src/', 'lib/', 'app/'."""
        prefix_counts: dict[str, int] = {}
        for pf in parsed_files:
            if pf.language not in ("typescript", "javascript"):
                continue
            normalized = pf.path.replace("\\", "/")
            first_dir = normalized.split("/")[0] if "/" in normalized else ""
            if first_dir:
                prefix_counts[first_dir] = prefix_counts.get(first_dir, 0) + 1

        total_ts_js = sum(1 for pf in parsed_files if pf.language in ("typescript", "javascript"))
        if total_ts_js == 0:
            return []

        # A source root is a prefix that contains a significant portion of files
        roots: list[str] = []
        for prefix, count in sorted(prefix_counts.items(), key=lambda x: -x[1]):
            if count >= total_ts_js * 0.1:  # At least 10% of files
                roots.append(prefix)
        return roots

    def _resolve_single_import(
        self,
        imp: ParsedImport,
        file_dir: str,
        language: str,
        path_to_id: dict[str, str],
        stem_to_id: dict[str, str],
        dir_index_to_id: dict[str, str],
        pymodule_to_id: dict[str, str],
        source_roots: list[str] | None = None,
    ) -> str | None:
        """Resolve a single import to a file node ID."""
        module = imp.module_path

        # Python: use module-path lookup
        if language == "python":
            if imp.is_relative:
                # Resolve relative import based on importing file's directory.
                # file_dir is e.g. "src/marshmallow", module_path is "." or ".schema"
                pkg_module = file_dir.replace("/", ".")
                if module == ".":
                    # "from . import X" — X is a sibling module
                    for name in imp.imported_names:
                        target = f"{pkg_module}.{name}"
                        found = pymodule_to_id.get(target)
                        if found:
                            return found
                    return pymodule_to_id.get(pkg_module)
                else:
                    # "from .foo import X" — strip leading dots and resolve
                    dots = len(module) - len(module.lstrip("."))
                    relative_part = module.lstrip(".")
                    parts = pkg_module.split(".")
                    # Go up (dots - 1) levels: "." = same package, ".." = parent
                    up = dots - 1
                    if up > 0 and up < len(parts):
                        parts = parts[:-up]
                    base = ".".join(parts)
                    target = f"{base}.{relative_part}" if relative_part else base
                    return pymodule_to_id.get(target)
            return pymodule_to_id.get(module)

        # TS/JS: resolve relative paths and bare specifiers
        if imp.is_relative:
            # Resolve relative to the importing file's directory
            resolved = self._resolve_relative_path(module, file_dir)
            return self._lookup_resolved_path(resolved, path_to_id, stem_to_id, dir_index_to_id)

        # Non-relative: try tsconfig/jsconfig "paths" aliases first (deterministic),
        # then fall back to the heuristic alias stripping below.
        for candidate in self._resolve_ts_alias(module):
            found = self._lookup_resolved_path(candidate, path_to_id, stem_to_id, dir_index_to_id)
            if found:
                return found

        # Non-relative: could be a path alias like @/lib/foo or a package
        stripped = self._strip_path_alias(module)
        if stripped is None:
            # It's likely an npm package — skip
            return None

        # Try the stripped alias directly (project-root relative)
        found = self._lookup_resolved_path(stripped, path_to_id, stem_to_id, dir_index_to_id)
        if found:
            return found

        # Try with each detected source root prefix (e.g., src/lib/utils)
        for root in source_roots or []:
            prefixed = f"{root}/{stripped}"
            found = self._lookup_resolved_path(prefixed, path_to_id, stem_to_id, dir_index_to_id)
            if found:
                return found

        return None

    @staticmethod
    def _lookup_resolved_path(
        resolved: str,
        path_to_id: dict[str, str],
        stem_to_id: dict[str, str],
        dir_index_to_id: dict[str, str],
    ) -> str | None:
        """Try exact path, then stem (no extension), then directory index.

        Also handles the TypeScript convention where imports use ``.js``
        extensions but actual files are ``.ts`` (Node16/NodeNext module
        resolution).
        """
        if resolved in path_to_id:
            return path_to_id[resolved]
        if resolved in stem_to_id:
            return stem_to_id[resolved]
        if resolved in dir_index_to_id:
            return dir_index_to_id[resolved]

        # TypeScript convention: import './foo.js' resolves to foo.ts
        # Strip the .js/.jsx extension and retry as a stem lookup
        for js_ext in (".js", ".jsx", ".mjs", ".cjs"):
            if resolved.endswith(js_ext):
                stem = resolved[: -len(js_ext)]
                if stem in stem_to_id:
                    return stem_to_id[stem]
                if stem in dir_index_to_id:
                    return dir_index_to_id[stem]
                break

        return None

    @staticmethod
    def _resolve_relative_path(module_path: str, from_dir: str) -> str:
        """Resolve a relative import path like './utils' or '../lib/foo'."""
        parts = from_dir.split("/") if from_dir else []
        segments = module_path.split("/")

        for seg in segments:
            if seg == ".":
                continue
            elif seg == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(seg)

        return "/".join(parts)

    @staticmethod
    def _strip_path_alias(module_path: str) -> str | None:
        """Strip path alias prefix and return the resolved path, or None if npm package."""
        # @/ or ~/ or #/ prefix — common alias for project root
        for prefix in ("@/", "~/", "#/"):
            if module_path.startswith(prefix):
                return module_path[len(prefix) :]

        # @word/ prefix where word looks like a local alias (not a scoped npm package)
        if module_path.startswith("@") and "/" in module_path:
            first_part = module_path.split("/")[0]
            rest = module_path[len(first_part) + 1 :]
            # Scoped npm packages: @tanstack/query, @radix-ui/react-dialog, etc.
            # These typically have lowercase names with hyphens.
            # Local aliases: @app, @lib, @components — no hyphens, short.
            if "-" not in first_part and len(first_part) <= 15:
                # Likely a local alias — return the rest
                return rest

        return None

    # ------------------------------------------------------------------
    # tsconfig / jsconfig path-alias resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _norm_join(a: str, b: str) -> str:
        """Join two path segments and normalize ``.``/``..`` to a forward-slash path."""
        parts: list[str] = []
        for seg in f"{a}/{b}".replace("\\", "/").split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(seg)
        return "/".join(parts)

    @staticmethod
    def _load_jsonc(text: str) -> dict[str, Any]:
        """Parse JSON with comments / trailing commas (tsconfig is JSONC)."""
        import re as _re

        text = _re.sub(r"/\*.*?\*/", "", text, flags=_re.DOTALL)
        text = _re.sub(r"(?m)//.*$", "", text)
        text = _re.sub(r",(\s*[}\]])", r"\1", text)
        data = json.loads(text)
        return data if isinstance(data, dict) else {}

    def _collect_ts_path_aliases(self, repo_path: str) -> None:
        """Parse tsconfig/jsconfig ``compilerOptions.paths`` into project-relative
        targets so aliased/monorepo imports resolve deterministically.

        Stored on ``self._ts_path_aliases`` as ``(pattern, [project_relative_targets])``.
        """
        aliases: list[tuple[str, list[str]]] = []
        for wf in walk_repo(repo_path, frozenset({"json"})):
            name = Path(wf.relative_path).name
            if name != "jsconfig.json" and not name.startswith("tsconfig"):
                continue
            try:
                data = self._load_jsonc(read_text_file(wf.absolute_path))
            except Exception:
                continue
            opts = data.get("compilerOptions", {})
            paths = opts.get("paths", {}) if isinstance(opts, dict) else {}
            if not isinstance(paths, dict) or not paths:
                continue
            cfg_dir = str(Path(wf.relative_path).parent).replace("\\", "/")
            cfg_dir = "" if cfg_dir == "." else cfg_dir
            base_prefix = self._norm_join(cfg_dir, str(opts.get("baseUrl", ".")))
            for pattern, targets in paths.items():
                if isinstance(targets, list):
                    aliases.append((pattern, [self._norm_join(base_prefix, str(t)) for t in targets]))
        self._ts_path_aliases = aliases

    def _resolve_ts_alias(self, module: str) -> list[str]:
        """Return candidate project-relative paths for a tsconfig-aliased import."""
        candidates: list[str] = []
        for pattern, targets in getattr(self, "_ts_path_aliases", []):
            if "*" in pattern:
                pre, _, post = pattern.partition("*")
                if module.startswith(pre) and module.endswith(post):
                    captured = module[len(pre) : len(module) - len(post) if post else len(module)]
                    candidates.extend(t.replace("*", captured) for t in targets)
            elif module == pattern:
                candidates.extend(targets)
        return candidates

    @staticmethod
    def _extract_package_name(module_path: str, language: str) -> str | None:
        """Extract the npm package name or Python top-level module from an import path.

        Returns None for built-in modules or paths that don't look like packages.
        """
        if language == "python":
            # Python: top-level module name (e.g. "os.path" -> "os")
            top = module_path.split(".")[0]
            # Skip obvious stdlib modules
            _PY_STDLIB = {
                "os",
                "sys",
                "re",
                "json",
                "math",
                "typing",
                "collections",
                "functools",
                "itertools",
                "pathlib",
                "logging",
                "unittest",
                "dataclasses",
                "abc",
                "io",
                "datetime",
                "time",
                "hashlib",
                "copy",
                "enum",
                "contextlib",
                "operator",
                "string",
                "textwrap",
                "struct",
                "types",
                "importlib",
                "inspect",
                "warnings",
                "subprocess",
                "shutil",
                "tempfile",
                "glob",
                "fnmatch",
                "socket",
                "http",
                "urllib",
                "email",
                "html",
                "xml",
                "asyncio",
                "concurrent",
                "threading",
                "multiprocessing",
                "__future__",
                "builtins",
                "traceback",
                "pdb",
                "dis",
            }
            if top in _PY_STDLIB:
                return None
            return top

        # JS/TS: extract package name
        # Scoped: @scope/package/path -> @scope/package
        # Bare: package/path -> package
        if module_path.startswith("@") and "/" in module_path:
            parts = module_path.split("/")
            return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else module_path
        # Bare specifier
        return module_path.split("/")[0]

    # ------------------------------------------------------------------
    # Phase 3: Document processing
    # ------------------------------------------------------------------

    def _process_document(self, wf: WalkedFile, result: IngestionResult, batch: BatchCollector) -> None:
        """Parse a markdown file and build document nodes with code references."""
        try:
            content = read_text_file(wf.absolute_path)
        except OSError as e:
            logger.warning("Doc read error %s: %s", wf.relative_path, e)
            reason = _sanitize_error_reason(e, result.repo_path)
            self._record_unparsed(
                result,
                wf.relative_path,
                reason,
                error_message=f"Read error {wf.relative_path}: {reason}",
                count_skipped=False,
                is_doc=True,
            )
            return

        try:
            doc = self._md_parser.parse(wf.relative_path, content)
        except Exception as e:
            logger.warning("Doc parse error %s: %s", wf.relative_path, e)
            reason = _sanitize_error_reason(e, result.repo_path)
            self._record_unparsed(
                result,
                wf.relative_path,
                reason,
                error_message=f"Doc parse error {wf.relative_path}: {reason}",
                count_skipped=False,
                is_doc=True,
            )
            return

        doc_id = f"doc::{doc.path}"

        # Create Document node
        batch.add_node(
            "Document",
            {
                "id": doc_id,
                "path": doc.path,
                "title": doc.title,
                "doc_type": doc.doc_type,
                "line_count": doc.line_count,
                "section_count": len(doc.sections),
                "reference_count": len(doc.code_references),
            },
        )

        # Create DocumentSection nodes
        for _i, section in enumerate(doc.sections):
            section_id = f"docsec::{doc.path}::L{section.start_line}"
            batch.add_node(
                "DocumentSection",
                {
                    "id": section_id,
                    "heading": section.heading,
                    "level": section.level,
                    "start_line": section.start_line,
                    "end_line": section.end_line,
                    "file_path": doc.path,
                    "reference_count": len(section.code_references),
                },
            )
            batch.add_relationship("HAS_SECTION", doc_id, section_id)

            # Resolve code references in this section
            for ref in section.code_references:
                self._resolve_and_link_reference(ref, section_id, result, batch)

        # Resolve top-level references (before first heading)
        for ref in doc.code_references:
            if not any(ref in section.code_references for section in doc.sections):
                self._resolve_and_link_reference(ref, doc_id, result, batch)

        result.docs_processed += 1

    def _resolve_and_link_reference(
        self,
        ref: CodeReference,
        source_id: str,
        result: IngestionResult,
        batch: BatchCollector,
    ) -> None:
        """Resolve a code reference and create a REFERENCES edge if possible."""
        result.doc_references_total += 1
        target_id = self._resolve_doc_reference(ref)

        if target_id:
            ref.resolved = True
            ref.resolved_to = target_id
            batch.add_merge_relationship("REFERENCES", source_id, target_id)
            result.doc_references_resolved += 1

    def _resolve_doc_reference(self, ref: CodeReference) -> str | None:
        """Try to resolve a code reference from a document to a graph node.

        Uses a multi-strategy approach:
        1. Exact match on name/path
        2. Case-insensitive match
        3. Dotted name decomposition (obj.method -> method)
        4. Strip file extensions and common prefixes
        """
        text = ref.raw_text

        # File path references — try direct path match
        if ref.ref_type in ("file_path", "link"):
            # Normalize the path
            clean = text.lstrip("./").replace("\\", "/")
            # Remove anchor fragments like #L42
            if "#" in clean:
                clean = clean.split("#")[0]
            # Try exact match in name map
            if clean in self._name_to_id:
                return self._name_to_id[clean]
            # Try stripping file extension (docs often reference without .ts/.js)
            clean_stem = clean.rsplit(".", 1)[0] if "." in clean else clean
            if clean_stem in self._name_to_id:
                return self._name_to_id[clean_stem]
            # Try with common prefixes stripped/added
            for prefix in ("src/", "lib/", "app/", "packages/"):
                if clean.startswith(prefix):
                    stripped = clean[len(prefix) :]
                    if stripped in self._name_to_id:
                        return self._name_to_id[stripped]
                    stripped_stem = stripped.rsplit(".", 1)[0] if "." in stripped else stripped
                    if stripped_stem in self._name_to_id:
                        return self._name_to_id[stripped_stem]
                else:
                    prefixed = prefix + clean
                    if prefixed in self._name_to_id:
                        return self._name_to_id[prefixed]
            # Case-insensitive fallback
            clean_lower = clean.lower()
            if clean_lower in self._name_lower_to_id:
                return self._name_lower_to_id[clean_lower]
            return None

        # Inline code references — try as entity name
        if ref.ref_type == "inline_code":
            # Exact match (PascalCase class, function name, etc.)
            if text in self._name_to_id:
                return self._name_to_id[text]
            if text in self._id_map:
                return self._id_map[text]
            # Dotted name: try last segment (e.g. graph.query -> query)
            if "." in text:
                last = text.rsplit(".", 1)[-1]
                if last in self._name_to_id:
                    return self._name_to_id[last]
                # Also try "ClassName.method" as a qualified name
                if text in self._id_map:
                    return self._id_map[text]
            # Case-insensitive fallback
            text_lower = text.lower()
            if text_lower in self._name_lower_to_id:
                return self._name_lower_to_id[text_lower]
            # Try dotted segments case-insensitively
            if "." in text:
                last_lower = text.rsplit(".", 1)[-1].lower()
                if last_lower in self._name_lower_to_id:
                    return self._name_lower_to_id[last_lower]
            return None

        return None

    # Labels that carry a file_path property (kept in sync with node builders).
    # Every label _build_file_graph creates for a file. A label missing here is
    # never deleted on update, so each edit would add another copy of its nodes.
    _FILE_PATH_LABELS = (
        "Function",
        "Class",
        "TypeField",
        "Variable",
        "Route",
        "TestCase",
        "Import",
        "DocumentSection",
        "Model",
        "D1Query",
    )

    def _delete_file_nodes(self, file_path: str) -> None:
        """Remove all nodes associated with a file (incremental update path).

        Deletes per-label so FalkorDB scans only the relevant label (and uses the
        file_path index where one exists) instead of an all-node scan. Covers every
        label carrying a file_path; the File node keys on ``path``.
        """
        for label in self._FILE_PATH_LABELS:
            self.graph.execute(
                f"MATCH (n:{label}) WHERE n.file_path = $fp DETACH DELETE n",
                {"fp": file_path},
            )
        self.graph.execute(
            "MATCH (n:File) WHERE n.path = $fp DETACH DELETE n",
            {"fp": file_path},
        )

    # ------------------------------------------------------------------
    # Snapshot capture (for changelog generation)
    # ------------------------------------------------------------------

    def _capture_snapshot(self) -> dict[str, Any]:
        """Capture current graph state as a snapshot dict."""
        counts: dict[str, int] = {}
        for label in ("File", "Function", "Class", "Route", "TestCase", "Dependency"):
            result = self.graph.execute(f"MATCH (n:{label}) RETURN count(n) AS c")
            key = label.lower() + "_count"
            if label == "TestCase":
                key = "test_count"
            counts[key] = result.records[0]["c"] if result.records else 0

        # Component count (Function nodes with is_component=true)
        comp_result = self.graph.execute("MATCH (f:Function) WHERE f.is_component = true RETURN count(f) AS c")
        counts["component_count"] = comp_result.records[0]["c"] if comp_result.records else 0

        # Edge count
        edge_result = self.graph.execute("MATCH ()-[r]->() RETURN count(r) AS c")
        counts["edge_count"] = edge_result.records[0]["c"] if edge_result.records else 0

        # File paths for file-level changelog diffs
        file_result = self.graph.execute("MATCH (f:File) RETURN f.path AS path")
        file_paths = sorted([r["path"] for r in file_result.records if r.get("path")])

        return {
            "snapshot_id": str(uuid.uuid4()),
            "captured_at": datetime.now(UTC).isoformat(),
            # repo_path lets the server rehydrate a QueryEngine (incl. source
            # loading) from an existing graph after a restart.
            "repo_path": getattr(self, "_repo_path", ""),
            **counts,
            "file_paths_json": json.dumps(file_paths),
        }

    def _write_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Write a Snapshot node to the graph and prune old ones."""
        snapshot.setdefault("repo_path", "")
        snapshot.setdefault("commit_sha", "")
        self.graph.execute(
            """
            CREATE (s:Snapshot {
                snapshot_id: $snapshot_id,
                captured_at: $captured_at,
                repo_path: $repo_path,
                commit_sha: $commit_sha,
                file_count: $file_count,
                function_count: $function_count,
                class_count: $class_count,
                route_count: $route_count,
                test_count: $test_count,
                component_count: $component_count,
                dependency_count: $dependency_count,
                edge_count: $edge_count,
                file_paths_json: $file_paths_json
            })
            """,
            snapshot,
        )
        # Prune: keep only the 20 most recent snapshots
        self.graph.execute(
            """
            MATCH (s:Snapshot)
            WITH s ORDER BY s.captured_at DESC SKIP 20
            DELETE s
            """
        )
