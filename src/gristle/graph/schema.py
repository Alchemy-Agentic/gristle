"""Graph schema: index creation and validation."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

from redis.exceptions import ResponseError

if TYPE_CHECKING:
    from gristle.graph.client import GraphClient

logger = logging.getLogger(__name__)

# Version of the graph's contents/shape. BUMP THIS whenever an ingestion change means
# existing graphs should be re-ingested to benefit — a new node/edge type, or new
# extraction that adds edges to existing types (e.g. the 0.9.0 SQL parser added
# DBFunction-[:USES_MODEL]->Model without a new label). It is NOT the package version:
# a query-only or perf release does not bump it. Consumers stamp this on their own
# graph record at ingest and re-ingest when the running service reports a higher value,
# so a gristle upgrade auto-refreshes stale graphs. Reported by /health, /ready, and
# gristle_ingest_github. History: 1 = first stamped schema (post-0.9.0 SQL edges);
# 2 = 0.10.0 recovered SQL functions tree-sitter couldn't parse (more accurate
# DBFunction-[:USES_MODEL]->Model coverage + removal of string/comment false edges);
# 3 = feature-flag graph: Flag nodes (registry + DB migrations) and Flag-[:GATES]->
# Function edges from configured flag-check call sites;
# 4 = IMPORTS edges carry a `names` list (the union of symbols each file imports from a
# target), enabling symbol-level dead-export detection instead of the file-level floor.
# 5 = inline test coverage: TestCase-[:TESTS_FUNCTION]->Function edges (depth=0) from the
# calls in it()/test() callback bodies, so describe/it blocks (which create no Function
# node) now carry precise test->production coverage and stop orphaning test helpers.
# 6 = Next.js App Router page/layout routes now link to their default-export component via
# HANDLES (previously synthesized with an inert handler_name="default" that never matched),
# so route -> page component -> CALLS/RENDERS -> USES_MODEL traces a page's data access.
# 7 = design tokens: Token nodes (CSS custom properties from :root / Tailwind v4 @theme
# blocks, categorized color/spacing/typography/radius/shadow/z_index/animation) with a
# File-[:CONTAINS]->Token home edge — the definition inventory for design-system analysis.
# 8 = design-token USAGE: Function-[:USES_TOKEN]->Token edges, resolved from literal
# className utility classes (Tailwind prefix -> token namespace) and var(--x) refs
# (name-gated to real tokens) — enables dead-token detection and token blast-radius.
# 9 = design drift: Function nodes carry hardcoded_colors / off_scale_values /
# inline_style_count (styling that BYPASSES the tokens — hardcoded hex/rgb/hsl, arbitrary
# off-scale utilities, inline styles), for the gristle_drift design-system audit.
# 10 = precision pass: (a) CALLS edges guessed from a bare method name on an unidentified
# receiver are no longer bound to built-ins/externals and carry resolution "method_name"
# (low) instead of "dotted" (medium) — existing graphs hold many false edges; (b) Route
# nodes gain `full_path` and inherit `has_auth` from the router they are mounted on, and
# routes on exported / factory-built / OpenAPIHono routers are now detected; (c) Dependency
# nodes gain `resolved_version` (lockfile) and are advisory-checked against it.
# 11 = auth and dispatch: Function.auth_guard (reads a request credential and rejects with
# 401/403); Route.has_auth now honors middleware that resolves to such a function, a
# handler that is one, Express `.use()` mounts, and `optional` auth names; CALLS edges
# with resolution "dispatch" for calls through a dispatch table.
# 12 = IMPORTS edges carry `type_only` (every import between the two files is
# `import type`), which import-cycle detection skips; Snapshot nodes carry `commit_sha`
# (the git HEAD ingested), which gristle_repos compares to report a stale graph.
# 13 = an API client's calls are no longer Route nodes: a `.get('/path', ...)` on a
# router-like name needs a handler as its last argument and is not awaited, so
# `api.post('/v1/people', body)` in a browser app stops creating a false route.
# 14 = test files never produce Route nodes (or synthetic route-handler functions or
# router wiring), singular `test/` and `spec/` directories count as test files, and
# remaining browser API-client calls (function_declaration and destructured parameters,
# member/subscript access on data-bound roots, Promise chains `.then`/`.catch`/`.finally`,
# `new` expressions, pure data built-ins, data ternaries, and local object/HTTP-client
# bindings) stop creating false routes.
# 15 = platform facts: Repository node, Platform nodes ({kind, scope, config, evidence,
# source, confidence}), and (Repository)-[:RUNS_ON]->(Platform) edges decided per folder
# from config files first (wrangler, supabase, prisma, drizzle, framework/hosting configs),
# then structure, packages, and non-test imports.
# 16 = wrangler config and Binding nodes: WorkerConfig nodes (per wrangler.toml/json/jsonc,
# including name, main, main_path, compatibility_date, compatibility_flags, routes,
# custom_domains, crons, queue_consumers, assets, pages_build_output_dir, var_names,
# environments, has_committed_dev_vars, parse_error) and Binding nodes (d1, kv, r2,
# durable_objects, queue, workers_ai, service, assets, rate_limit, var, etc. — never
# storing [vars] values, only name, has_value, and looks_secret) linked via
# (Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig)-[:DECLARES_BINDING]->(Binding).
# 17 = binding uses and Env interface reconciliation: Function-[:USES_BINDING]->Binding
# (and File-[:USES_BINDING]->Binding for non-function inline middleware / module-level reads)
# matched per WorkerConfig scope against wrangler bindings and TypeScript Env/Bindings
# interfaces; WorkerConfig gains has_env_interface and env_interface_files; Binding gains
# in_wrangler, in_env_interface, env_type, env_file_path, and used_by_count, with
# (WorkerConfig)-[:REFERENCES_BINDING]->(Binding) linking Env-only and code-only bindings
# not declared in wrangler.
# 18 = Cloudflare Worker entry points from wrangler `main`: WorkerEntryPoint nodes
# ({id, kind, scope, config_file_path, file_path, handler_name, handler_style, line,
# crons, queues, has_error_handling, swallows_errors, uses_wait_until}) covering fetch,
# scheduled, queue, email, and tail handlers (inline, named_ref, router_delegate,
# WorkerEntrypoint class methods), linked via (WorkerConfig)-[:ENTRY_FILE]->(File),
# (WorkerConfig)-[:HAS_ENTRY_POINT]->(WorkerEntryPoint)-[:HANDLES]->(Function), with
# inline and referenced handlers synthesized/promoted as real Function entry points.
# 19 = Cloudflare Worker secrets (names only, never values): WorkerSecret nodes
# ({id, name, scope, config_file_path, in_env_interface, env_file_path,
# in_dev_vars_template, dev_vars_template_path, in_secrets_store, in_wrangler_vars,
# referenced_by_count}) reconciled across TypeScript Env interfaces, .dev.vars.example
# templates, [[secrets_store_secrets]], plaintext [vars] (looks_secret=True), and
# production code reads via (WorkerConfig)-[:HAS_SECRET]->(WorkerSecret) and
# (Function|File)-[:USES_SECRET]->(WorkerSecret); WorkerConfig gains dev_vars_template_files.
# 20 = Cloudflare Durable Object classes against wrangler [[migrations]]: DurableObject
# nodes ({id, class_name, scope, config_file_path, env, is_external, script_name,
# binding_names, bound_by_scripts, in_code, class_file_path, class_qualified_name,
# exported_from_main, export_unresolved, extends_durable_object, migration_status,
# storage_backend, introduced_tag, latest_migration_tag, renamed_from, renamed_to}) and
# DurableObjectMigration nodes ({id, tag, order, scope, config_file_path, env, new_classes,
# new_sqlite_classes, renamed_classes, deleted_classes, transferred_classes}), linked via
# (WorkerConfig)-[:HAS_DURABLE_OBJECT]->(DurableObject),
# (WorkerConfig)-[:HAS_DO_MIGRATION]->(DurableObjectMigration),
# (DurableObject)-[:IMPLEMENTED_BY]->(Class), and (Binding)-[:BINDS_DURABLE_OBJECT]->(DurableObject);
# WorkerConfig gains migration_tags.
# 21 = Cloudflare D1 SQL queries as facts: D1Query nodes ({id, scope, config_file_path,
# file_path, line, caller_qualified_name, binding_name, method, terminal_method, in_batch,
# sql_text, sql_resolved, operation, tables_read, tables_written, interpolates,
# interpolation_kinds, interpolation_exprs, is_injectable, has_bind, bind_count,
# placeholder_count, has_limit, in_loop}) linked via (WorkerConfig)-[:HAS_D1_QUERY]->(D1Query),
# (Function|File)-[:EXECUTES_D1_QUERY]->(D1Query), and (D1Query)-[:RUNS_ON_BINDING]->(Binding).
# 22 = Cloudflare D1 tables from migrations: D1Table and D1Column nodes linked via
# (WorkerConfig)-[:HAS_D1_TABLE]->(D1Table), (Binding)-[:DEFINES_D1_TABLE]->(D1Table),
# (D1Table)-[:HAS_D1_COLUMN]->(D1Column), (D1Query)-[:READS_D1_TABLE]->(D1Table), and
# (D1Query)-[:WRITES_D1_TABLE]->(D1Table); Binding gains D1 migration metadata and D1Query gains
# missing_tables_read, missing_tables_written, and has_unknown_table.
GRAPH_SCHEMA_VERSION = 22

# Indexes to create for efficient lookups.
# Each entry is (NodeLabel, property_name).
_INDEXES: list[tuple[str, str]] = [
    ("File", "id"),
    ("File", "path"),
    ("Function", "id"),
    ("Function", "name"),
    ("Function", "qualified_name"),
    ("Function", "file_path"),
    ("Class", "id"),
    ("Class", "name"),
    ("Class", "qualified_name"),
    ("Class", "file_path"),
    ("Import", "id"),
    ("Import", "module_path"),
    ("Document", "id"),
    ("Document", "path"),
    ("Document", "doc_type"),
    ("DocumentSection", "id"),
    ("DocumentSection", "file_path"),
    ("Route", "id"),
    ("Route", "path"),
    ("Route", "method"),
    ("Dependency", "id"),
    ("Dependency", "name"),
    ("EnvVar", "id"),
    ("EnvVar", "name"),
    ("TypeField", "id"),
    ("TypeField", "name"),
    ("Snapshot", "captured_at"),
    ("Model", "id"),
    ("Model", "name"),
    ("Model", "file_path"),
    ("Model", "orm"),
    ("ModelField", "id"),
    ("ModelField", "name"),
    ("DBFunction", "id"),
    ("DBFunction", "name"),
    ("DBFunction", "file_path"),
    ("Variable", "id"),
    ("Variable", "name"),
    ("Variable", "file_path"),
    ("Flag", "id"),
    ("Flag", "key"),
    ("TestCase", "id"),
    ("Token", "id"),
    ("Token", "name"),
    ("Token", "category"),
    ("Repository", "id"),
    ("Platform", "id"),
    ("Platform", "kind"),
    ("Platform", "scope"),
    ("WorkerConfig", "id"),
    ("WorkerConfig", "scope"),
    ("WorkerConfig", "file_path"),
    ("WorkerConfig", "name"),
    ("Binding", "id"),
    ("Binding", "name"),
    ("Binding", "kind"),
    ("Binding", "scope"),
    ("WorkerEntryPoint", "id"),
    ("WorkerEntryPoint", "kind"),
    ("WorkerEntryPoint", "scope"),
    ("WorkerEntryPoint", "file_path"),
    ("WorkerSecret", "id"),
    ("WorkerSecret", "name"),
    ("WorkerSecret", "scope"),
    ("DurableObject", "id"),
    ("DurableObject", "class_name"),
    ("DurableObject", "scope"),
    ("DurableObjectMigration", "id"),
    ("DurableObjectMigration", "tag"),
    ("DurableObjectMigration", "scope"),
    ("D1Query", "id"),
    ("D1Query", "scope"),
    ("D1Query", "file_path"),
    ("D1Query", "operation"),
    ("D1Query", "binding_name"),
    ("D1Table", "id"),
    ("D1Table", "name"),
    ("D1Table", "scope"),
    ("D1Table", "binding_name"),
    ("D1Column", "id"),
    ("D1Column", "name"),
    ("D1Column", "table_name"),
]

# Full-text indexes for docstring search.
_FULLTEXT_INDEXES: list[tuple[str, str, str]] = [
    # (index_name, label, property)
    ("ft_function_doc", "Function", "docstring"),
    ("ft_class_doc", "Class", "docstring"),
]


def ensure_schema(client: GraphClient) -> None:
    """Create all required indexes if they don't already exist."""
    for label, prop in _INDEXES:
        with contextlib.suppress(ResponseError):
            client.execute(f"CREATE INDEX FOR (n:{label}) ON (n.{prop})")

    for _idx_name, label, prop in _FULLTEXT_INDEXES:
        with contextlib.suppress(ResponseError):
            client.execute(f"CALL db.idx.fulltext.createNodeIndex('{label}', '{prop}')")
