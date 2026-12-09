"""Wrangler config, Binding, and binding-use extraction phase.

Runs as an isolated, best-effort enrichment phase in ``IngestionPipeline`` after
``PlatformExtractor`` (which ensures the ``Repository`` node exists) and Phase 1
(which creates ``File`` and ``Function`` nodes). Walks only ``wrangler.toml``,
``wrangler.json``, and ``wrangler.jsonc`` files (plus checks non-gitignored
``.dev.vars`` filename existence without ever opening or reading ``.dev.vars``),
parses each Worker config via ``parsers.wrangler.parse_wrangler_config``, reconciles
declared bindings against TypeScript ``Env`` / ``Bindings`` interfaces and non-test
``env.X`` / ``c.env.X`` uses via ``parsers.binding_uses.reconcile_worker_bindings``,
and writes ``WorkerConfig``, ``Binding``, ``HAS_WORKER_CONFIG``, ``DECLARES_BINDING``,
``REFERENCES_BINDING``, and ``USES_BINDING`` through ``BatchCollector``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from gristle.config import settings
from gristle.ingestion.batch import BatchCollector
from gristle.ingestion.textio import read_text_file
from gristle.ingestion.walker import _is_gitignored, _load_gitignore
from gristle.models import ParsedWorkerConfig, WranglerExtractionResult
from gristle.parsers.binding_uses import ReconciledBinding, ReconciledWorkerConfig, reconcile_worker_bindings
from gristle.parsers.d1_queries import ReconciledWorkerD1Queries, reconcile_d1_queries
from gristle.parsers.d1_tables import (
    SQLITE_SYSTEM_TABLES,
    ReconciledBindingD1Schema,
    ReconciledWorkerD1Tables,
    _select_primary_d1_bindings,
    link_d1_queries_to_tables,
    link_single_d1_query_to_tables,
    reconcile_d1_tables,
    reconcile_d1_tables_for_binding,
)
from gristle.parsers.platforms import normalize_path, normalize_scope
from gristle.parsers.worker_durable_objects import reconcile_worker_durable_objects
from gristle.parsers.worker_entry_points import reconcile_worker_entry_points
from gristle.parsers.worker_secrets import collect_dev_vars_templates, reconcile_worker_secrets
from gristle.parsers.wrangler import (
    is_dev_vars_path,
    is_wrangler_config_path,
    parse_wrangler_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from gristle.graph.client import GraphClient
    from gristle.models import ParsedFile, ParsedImport

logger = logging.getLogger(__name__)


def collect_wrangler_configs(repo_path: str | Path) -> list[ParsedWorkerConfig]:
    """Walk *repo_path* and parse every non-gitignored wrangler config file.

    Respects ``.gitignore``, ``settings.excluded_dirs``, and ``settings.max_file_size_bytes``.
    Checks whether a non-gitignored ``.dev.vars`` file exists in each folder strictly by
    filename — never opens or reads ``.dev.vars``.
    """
    root = Path(repo_path).resolve()
    gitignore_spec = _load_gitignore(root)
    wrangler_files: dict[str, str] = {}
    dev_vars_scopes: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in settings.excluded_dirs
            and not _is_gitignored(
                gitignore_spec,
                os.path.relpath(os.path.join(dirpath, d), root).replace("\\", "/") + "/",
            )
        ]

        for fname in filenames:
            abs_path = os.path.join(dirpath, fname)
            try:
                rel_path = os.path.relpath(abs_path, root).replace("\\", "/")
            except ValueError:
                continue

            if _is_gitignored(gitignore_spec, rel_path):
                continue

            if is_dev_vars_path(rel_path):
                # Filename check ONLY — never open or read .dev.vars.
                idx = rel_path.rfind("/")
                scope = normalize_scope("." if idx == -1 else rel_path[:idx])
                dev_vars_scopes.add(scope)
                continue

            if not is_wrangler_config_path(rel_path):
                continue

            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    continue
                wrangler_files[rel_path] = read_text_file(abs_path)
            except OSError as exc:
                logger.warning("Failed to read wrangler config %s: %s", rel_path, exc)

    configs: list[ParsedWorkerConfig] = []
    for rel_path in sorted(wrangler_files):
        idx = rel_path.rfind("/")
        scope = normalize_scope("." if idx == -1 else rel_path[:idx])
        configs.append(
            parse_wrangler_config(
                rel_path,
                wrangler_files[rel_path],
                has_committed_dev_vars=scope in dev_vars_scopes,
            )
        )
    return configs


def _write_d1_tables_to_batch(
    batch: BatchCollector,
    bundles: list[ReconciledWorkerD1Tables],
) -> tuple[int, int]:
    """Queue ``D1Table`` and ``D1Column`` nodes plus ``HAS_D1_TABLE``, ``DEFINES_D1_TABLE``,
    and ``HAS_D1_COLUMN`` edges."""
    tables_total = 0
    columns_total = 0
    for bundle in bundles:
        wc_id = bundle.worker_config_id
        for bs in bundle.bindings:
            for tbl in bs.tables:
                batch.add_node(
                    "D1Table",
                    {
                        "id": tbl.id,
                        "name": tbl.name,
                        "scope": tbl.scope,
                        "config_file_path": tbl.config_file_path,
                        "binding_name": tbl.binding_name,
                        "database_name": tbl.database_name,
                        "migrations_dir": tbl.migrations_dir,
                        "file_path": tbl.file_path,
                        "created_in": tbl.created_in,
                        "last_modified_in": tbl.last_modified_in,
                        "migration_files": tbl.migration_files,
                        "primary_key": tbl.primary_key,
                        "indexes": tbl.indexes,
                        "index_names": tbl.index_names,
                        "column_count": len(tbl.columns),
                        "without_rowid": tbl.without_rowid,
                        "strict": tbl.strict,
                        "sql_resolved": tbl.sql_resolved,
                    },
                )
                batch.add_relationship("HAS_D1_TABLE", wc_id, tbl.id)
                if tbl.binding_node_id:
                    batch.add_relationship("DEFINES_D1_TABLE", tbl.binding_node_id, tbl.id)
                tables_total += 1
                for col in tbl.columns:
                    batch.add_node(
                        "D1Column",
                        {
                            "id": col.id,
                            "name": col.name,
                            "table_name": col.table_name,
                            "scope": col.scope,
                            "binding_name": col.binding_name,
                            "file_path": col.file_path,
                            "type": col.col_type,
                            "nullable": col.nullable,
                            "primary_key": col.primary_key,
                            "unique": col.unique,
                            "indexed": col.indexed,
                            "has_default": col.has_default,
                            "default_value": col.default_value,
                            "references": col.references,
                            "ordinal": col.ordinal,
                            "renamed_from": col.renamed_from,
                        },
                    )
                    batch.add_relationship("HAS_D1_COLUMN", tbl.id, col.id)
                    columns_total += 1
    return tables_total, columns_total


def _write_d1_queries_to_batch(batch: BatchCollector, bundles: list[ReconciledWorkerD1Queries]) -> int:
    """Queue ``D1Query`` nodes and ``HAS_D1_QUERY``/``EXECUTES_D1_QUERY``/``RUNS_ON_BINDING``/
    ``READS_D1_TABLE``/``WRITES_D1_TABLE`` edges."""
    total = 0
    for d1_bundle in bundles:
        wc_id = d1_bundle.worker_config_id
        for dq in d1_bundle.queries:
            batch.add_node(
                "D1Query",
                {
                    "id": dq.id,
                    "scope": dq.scope,
                    "config_file_path": dq.config_file_path,
                    "file_path": dq.file_path,
                    "line": dq.line,
                    "caller_qualified_name": dq.caller_qualified_name,
                    "binding_name": dq.binding_name,
                    "method": dq.method,
                    "terminal_method": dq.terminal_method,
                    "in_batch": dq.in_batch,
                    "sql_text": dq.sql_text,
                    "sql_resolved": dq.sql_resolved,
                    "operation": dq.operation,
                    "tables_read": dq.tables_read,
                    "tables_written": dq.tables_written,
                    "missing_tables_read": dq.missing_tables_read,
                    "missing_tables_written": dq.missing_tables_written,
                    "unverified_tables": dq.unverified_tables,
                    "unverified_tables_read": dq.unverified_tables_read,
                    "unverified_tables_written": dq.unverified_tables_written,
                    "has_unknown_table": dq.has_unknown_table,
                    "interpolates": dq.interpolates,
                    "interpolation_kinds": dq.interpolation_kinds,
                    "interpolation_exprs": dq.interpolation_exprs,
                    "is_injectable": dq.is_injectable,
                    "has_bind": dq.has_bind,
                    "bind_count": dq.bind_count,
                    "placeholder_count": dq.placeholder_count,
                    "has_limit": dq.has_limit,
                    "in_loop": dq.in_loop,
                },
            )
            batch.add_relationship("HAS_D1_QUERY", wc_id, dq.id)
            batch.add_relationship("EXECUTES_D1_QUERY", dq.caller_node_id, dq.id)
            if dq.binding_node_id:
                batch.add_relationship("RUNS_ON_BINDING", dq.id, dq.binding_node_id)
            for tid in dq.table_read_ids:
                batch.add_relationship("READS_D1_TABLE", dq.id, tid)
            for tid in dq.table_write_ids:
                batch.add_relationship("WRITES_D1_TABLE", dq.id, tid)
            total += 1
    return total


class WranglerExtractor:
    """Writes WorkerConfig, Binding, and WorkerEntryPoint nodes plus HAS_WORKER_CONFIG,
    ENTRY_FILE, DECLARES_BINDING, REFERENCES_BINDING, USES_BINDING, HAS_ENTRY_POINT,
    and HANDLES edges."""

    def __init__(self, graph: GraphClient, repo_path: str | Path) -> None:
        self.graph = graph
        self._repo_path = Path(repo_path).resolve()
        self.last_reconciled_configs: list[ReconciledWorkerConfig] = []

    def extract(
        self,
        parsed_files: list[ParsedFile] | None = None,
        configs: list[ParsedWorkerConfig] | None = None,
        import_resolver: Callable[[ParsedImport, ParsedFile], str | None] | None = None,
    ) -> WranglerExtractionResult:
        resolved_configs = configs if configs is not None else collect_wrangler_configs(self._repo_path)
        if not resolved_configs:
            self.last_reconciled_configs = []
            return WranglerExtractionResult()

        files_list = parsed_files or []
        reconciled = reconcile_worker_bindings(
            resolved_configs,
            files_list,
            repo_path=self._repo_path,
        )
        self.last_reconciled_configs = reconciled
        entry_by_wc = {ep.worker_config_id: ep for ep in reconcile_worker_entry_points(resolved_configs, files_list)}
        dev_vars_templates = collect_dev_vars_templates(self._repo_path)
        secrets_by_wc = {sec.worker_config_id: sec for sec in reconcile_worker_secrets(reconciled, dev_vars_templates)}
        do_by_wc = {
            do.worker_config_id: do
            for do in reconcile_worker_durable_objects(
                reconciled,
                files_list,
                repo_path=self._repo_path,
                import_resolver=import_resolver,
            )
        }
        d1_table_bundles = reconcile_d1_tables(reconciled, self._repo_path)
        d1_tables_by_wc = {tb.worker_config_id: tb for tb in d1_table_bundles}
        d1_schema_by_binding_id: dict[str, ReconciledBindingD1Schema] = {}
        for tb in d1_table_bundles:
            for bs in tb.bindings:
                d1_schema_by_binding_id[bs.binding_id] = bs

        d1_query_bundles = reconcile_d1_queries(reconciled, files_list)
        link_d1_queries_to_tables(d1_query_bundles, d1_table_bundles)
        d1_by_wc = {d1.worker_config_id: d1 for d1 in d1_query_bundles}

        batch = BatchCollector(self.graph, settings.ingestion_batch_size)
        repo_node_id = f"repo::{self.graph.repo_id}"
        bindings_total = 0
        undeclared_total = 0
        uses_total = 0
        entry_points_total = 0
        secrets_total = 0
        secret_uses_total = 0
        durable_objects_total = 0
        do_migrations_total = 0
        d1_tables_total = 0
        d1_columns_total = 0
        d1_queries_total = 0
        promoted_funcs: list[dict[str, str]] = []
        seen_promoted: set[str] = set()

        for item in reconciled:
            cfg = item.config
            wc_id = item.worker_config_id
            sec_bundle = secrets_by_wc.get(wc_id)
            do_bundle = do_by_wc.get(wc_id)
            batch.add_node(
                "WorkerConfig",
                {
                    "id": wc_id,
                    "file_path": cfg.file_path,
                    "scope": cfg.scope,
                    "name": cfg.name,
                    "main": cfg.main,
                    "main_path": cfg.main_path,
                    "compatibility_date": cfg.compatibility_date,
                    "compatibility_flags": cfg.compatibility_flags,
                    "routes": cfg.routes,
                    "custom_domains": cfg.custom_domains,
                    "crons": cfg.crons,
                    "queue_consumers": cfg.queue_consumers,
                    "pages_build_output_dir": cfg.pages_build_output_dir,
                    "assets_directory": cfg.assets_directory,
                    "assets_binding": cfg.assets_binding,
                    "var_names": cfg.var_names,
                    "environments": cfg.environments,
                    "has_committed_dev_vars": cfg.has_committed_dev_vars,
                    "parse_error": cfg.parse_error,
                    "has_env_interface": item.has_env_interface,
                    "env_interface_files": item.env_interface_files,
                    "dev_vars_template_files": sec_bundle.dev_vars_template_files if sec_bundle else [],
                    "migration_tags": do_bundle.migration_tags if do_bundle else [],
                },
            )
            batch.add_relationship("HAS_WORKER_CONFIG", repo_node_id, wc_id)

            for b in item.bindings:
                d1_schema = d1_schema_by_binding_id.get(b.id)
                batch.add_node(
                    "Binding",
                    {
                        "id": b.id,
                        "name": b.name,
                        "kind": b.kind,
                        "resource": b.resource,
                        "scope": b.scope,
                        "file_path": b.file_path,
                        "env": b.env,
                        "has_value": b.has_value,
                        "looks_secret": b.looks_secret,
                        "in_wrangler": b.in_wrangler,
                        "in_env_interface": b.in_env_interface,
                        "env_type": b.env_type,
                        "env_file_path": b.env_file_path,
                        "used_by_count": b.used_by_count,
                        "migrations_dir": b.migrations_dir,
                        "migrations_pattern": b.migrations_pattern,
                        "migration_files": d1_schema.migration_files if d1_schema else [],
                        "dropped_d1_tables": d1_schema.dropped_tables if d1_schema else [],
                        "unresolved_migrations": (
                            [u.format_entry() for u in d1_schema.unresolved_migrations] if d1_schema else []
                        ),
                        "unresolved_created_tables": (d1_schema.unresolved_created_tables if d1_schema else []),
                        "migrations_resolved": d1_schema.migrations_resolved if d1_schema else True,
                    },
                )
                if b.in_wrangler:
                    batch.add_relationship("DECLARES_BINDING", wc_id, b.id)
                    bindings_total += 1
                else:
                    batch.add_relationship("REFERENCES_BINDING", wc_id, b.id)
                    undeclared_total += 1

            for source_id, binding_id in item.use_edges:
                batch.add_relationship("USES_BINDING", source_id, binding_id)
                uses_total += 1

            ep_bundle = entry_by_wc.get(wc_id)
            if ep_bundle is not None:
                if ep_bundle.main_file_path:
                    batch.add_relationship("ENTRY_FILE", wc_id, f"file::{ep_bundle.main_file_path}")
                for ep in ep_bundle.entry_points:
                    batch.add_node(
                        "WorkerEntryPoint",
                        {
                            "id": ep.id,
                            "kind": ep.kind,
                            "scope": ep.scope,
                            "config_file_path": ep.config_file_path,
                            "file_path": ep.file_path,
                            "handler_name": ep.handler_name,
                            "handler_style": ep.handler_style,
                            "line": ep.line,
                            "crons": ep.crons,
                            "queues": ep.queues,
                            "has_error_handling": ep.has_error_handling,
                            "swallows_errors": ep.swallows_errors,
                            "uses_wait_until": ep.uses_wait_until,
                        },
                    )
                    batch.add_relationship("HAS_ENTRY_POINT", wc_id, ep.id)
                    if ep.target_function_id:
                        batch.add_relationship("HANDLES", ep.id, ep.target_function_id)
                    entry_points_total += 1
                for func_id, reason in ep_bundle.promoted_functions:
                    if func_id not in seen_promoted:
                        seen_promoted.add(func_id)
                        promoted_funcs.append({"id": func_id, "reason": reason})

            if sec_bundle is not None:
                for sec in sec_bundle.secrets:
                    batch.add_node(
                        "WorkerSecret",
                        {
                            "id": sec.id,
                            "name": sec.name,
                            "scope": sec.scope,
                            "config_file_path": sec.config_file_path,
                            "in_env_interface": sec.in_env_interface,
                            "env_file_path": sec.env_file_path,
                            "in_dev_vars_template": sec.in_dev_vars_template,
                            "dev_vars_template_path": sec.dev_vars_template_path,
                            "in_secrets_store": sec.in_secrets_store,
                            "in_wrangler_vars": sec.in_wrangler_vars,
                            "referenced_by_count": sec.referenced_by_count,
                        },
                    )
                    batch.add_relationship("HAS_SECRET", wc_id, sec.id)
                    secrets_total += 1
                for source_id, secret_id in sec_bundle.use_edges:
                    batch.add_relationship("USES_SECRET", source_id, secret_id)
                    secret_uses_total += 1

            if do_bundle is not None:
                for do in do_bundle.durable_objects:
                    batch.add_node(
                        "DurableObject",
                        {
                            "id": do.id,
                            "class_name": do.class_name,
                            "scope": do.scope,
                            "config_file_path": do.config_file_path,
                            "env": do.env,
                            "is_external": do.is_external,
                            "script_name": do.script_name,
                            "binding_names": do.binding_names,
                            "bound_by_scripts": do.bound_by_scripts,
                            "in_code": do.in_code,
                            "class_file_path": do.class_file_path,
                            "class_qualified_name": do.class_qualified_name,
                            "exported_from_main": do.exported_from_main,
                            "export_unresolved": do.export_unresolved,
                            "extends_durable_object": do.extends_durable_object,
                            "migration_status": do.migration_status,
                            "storage_backend": do.storage_backend,
                            "introduced_tag": do.introduced_tag,
                            "latest_migration_tag": do.latest_migration_tag,
                            "renamed_from": do.renamed_from,
                            "renamed_to": do.renamed_to,
                        },
                    )
                    batch.add_relationship("HAS_DURABLE_OBJECT", wc_id, do.id)
                    if do.class_node_id:
                        batch.add_relationship("IMPLEMENTED_BY", do.id, do.class_node_id)
                    for bid in do.binding_ids:
                        batch.add_relationship("BINDS_DURABLE_OBJECT", bid, do.id)
                    durable_objects_total += 1

                for mig in do_bundle.migrations:
                    batch.add_node(
                        "DurableObjectMigration",
                        {
                            "id": mig.id,
                            "tag": mig.tag,
                            "order": mig.order,
                            "scope": mig.scope,
                            "config_file_path": mig.config_file_path,
                            "env": mig.env,
                            "new_classes": mig.new_classes,
                            "new_sqlite_classes": mig.new_sqlite_classes,
                            "renamed_classes": mig.renamed_classes,
                            "deleted_classes": mig.deleted_classes,
                            "transferred_classes": mig.transferred_classes,
                        },
                    )
                    batch.add_relationship("HAS_DO_MIGRATION", wc_id, mig.id)
                    do_migrations_total += 1

            d1_table_bundle = d1_tables_by_wc.get(wc_id)
            if d1_table_bundle is not None:
                t_cnt, c_cnt = _write_d1_tables_to_batch(batch, [d1_table_bundle])
                d1_tables_total += t_cnt
                d1_columns_total += c_cnt

            d1_bundle = d1_by_wc.get(wc_id)
            if d1_bundle is not None:
                d1_queries_total += _write_d1_queries_to_batch(batch, [d1_bundle])

        counts = batch.flush()

        # Promote cross-file Worker handler functions to entry points in one batched update.
        if promoted_funcs:
            batch_size = settings.ingestion_batch_size
            for i in range(0, len(promoted_funcs), batch_size):
                self.graph.execute(
                    "UNWIND $items AS item "
                    "MATCH (f:Function) WHERE f.id = item.id "
                    "SET f.is_entry_point = true, "
                    "    f.entry_point_reason = CASE WHEN coalesce(f.entry_point_reason, '') = '' "
                    "        THEN item.reason ELSE f.entry_point_reason END",
                    {"items": promoted_funcs[i : i + batch_size]},
                )

        return WranglerExtractionResult(
            worker_configs_found=len(reconciled),
            bindings_found=bindings_total,
            undeclared_bindings_found=undeclared_total,
            binding_uses_created=uses_total,
            entry_points_found=entry_points_total,
            secrets_found=secrets_total,
            secret_uses_created=secret_uses_total,
            durable_objects_found=durable_objects_total,
            do_migrations_found=do_migrations_total,
            d1_tables_found=d1_tables_total,
            d1_columns_found=d1_columns_total,
            d1_queries_found=d1_queries_total,
            nodes_created=counts["nodes_created"],
            relationships_created=counts["relationships_created"],
        )

    def _load_worker_configs_from_graph(self) -> list[ReconciledWorkerConfig]:
        """Reconstruct minimal ``ReconciledWorkerConfig`` records from existing graph nodes
        so incremental ``update_file`` refreshes still work when no in-memory cache exists."""
        rows = self.graph.execute(
            "MATCH (w:WorkerConfig) "
            "OPTIONAL MATCH (w)-[r]->(b:Binding) "
            "WHERE type(r) IN ['DECLARES_BINDING', 'REFERENCES_BINDING'] "
            "RETURN w.id AS wc_id, w.file_path AS wc_file_path, w.scope AS scope, "
            "coalesce(w.parse_error, false) AS parse_error, "
            "b.id AS b_id, b.name AS b_name, b.kind AS b_kind, "
            "coalesce(b.resource, '') AS b_resource, "
            "coalesce(b.in_wrangler, true) AS in_wrangler, "
            "coalesce(b.env, '') AS b_env, coalesce(b.env_type, '') AS env_type, "
            "coalesce(b.migrations_dir, '') AS migrations_dir, "
            "coalesce(b.migrations_pattern, '') AS migrations_pattern"
        ).records
        by_wc: dict[str, ReconciledWorkerConfig] = {}
        for row in rows:
            wc_id = row.get("wc_id")
            if not wc_id:
                continue
            rc = by_wc.get(wc_id)
            if rc is None:
                rc = ReconciledWorkerConfig(
                    config=ParsedWorkerConfig(
                        file_path=row.get("wc_file_path") or "",
                        scope=row.get("scope") or ".",
                        parse_error=bool(row.get("parse_error")),
                    ),
                    worker_config_id=wc_id,
                )
                by_wc[wc_id] = rc
            b_id = row.get("b_id")
            if b_id:
                rc.bindings.append(
                    ReconciledBinding(
                        id=b_id,
                        name=row.get("b_name") or "",
                        kind=row.get("b_kind") or "",
                        resource=row.get("b_resource") or "",
                        scope=rc.config.scope,
                        in_wrangler=bool(row.get("in_wrangler")),
                        env=row.get("b_env") or "",
                        env_type=row.get("env_type") or "",
                        migrations_dir=row.get("migrations_dir") or "",
                        migrations_pattern=row.get("migrations_pattern") or "",
                    )
                )
        return list(by_wc.values())

    def _load_d1_table_maps_from_graph(
        self,
        binding_ids: set[str],
    ) -> dict[str, tuple[dict[str, str], bool, bool, frozenset[str]]]:
        """Load ``binding_id -> ({table_name_lower: table_id}, has_migrations, migrations_resolved,
        unresolved_created_tables)`` from FalkorDB."""
        if not binding_ids:
            return {}
        out: dict[str, tuple[dict[str, str], bool, bool, frozenset[str]]] = {}
        rows = self.graph.execute(
            "UNWIND $bids AS bid "
            "MATCH (b:Binding {id: bid}) "
            "OPTIONAL MATCH (b)-[:DEFINES_D1_TABLE]->(t:D1Table) "
            "RETURN b.id AS bid, coalesce(b.migration_files, []) AS migration_files, "
            "coalesce(b.migrations_resolved, false) AS migrations_resolved, "
            "coalesce(b.unresolved_created_tables, []) AS unresolved_created_tables, "
            "t.id AS tid, t.name AS tname",
            {"bids": sorted(binding_ids)},
        ).records
        for row in rows:
            bid = row.get("bid")
            if not bid:
                continue
            m_resolved = bool(row.get("migrations_resolved", False))
            has_migs_row = bool(row.get("migration_files")) or not m_resolved
            unres_created = frozenset(str(x).lower() for x in (row.get("unresolved_created_tables") or []))
            tmap, has_migs, prev_resolved, prev_unres = out.get(
                bid,
                ({}, has_migs_row, m_resolved, unres_created),
            )
            tid = row.get("tid")
            tname = row.get("tname")
            if tid and tname:
                tmap[str(tname).lower()] = str(tid)
            out[bid] = (tmap, has_migs or has_migs_row, prev_resolved and m_resolved, prev_unres | unres_created)
        return out

    def refresh_d1_queries_for_file(
        self,
        parsed: ParsedFile,
        reconciled_configs: list[ReconciledWorkerConfig] | None = None,
    ) -> dict[str, int]:
        """Re-extract and link ``D1Query`` nodes (including ``READS_D1_TABLE`` / ``WRITES_D1_TABLE``)
        for one incrementally updated code file."""
        if parsed.is_test_file or not parsed.d1_queries:
            return {"nodes_created": 0, "relationships_created": 0}
        configs = reconciled_configs if reconciled_configs else self._load_worker_configs_from_graph()
        if not configs:
            return {"nodes_created": 0, "relationships_created": 0}
        bundles = reconcile_d1_queries(configs, [parsed])
        binding_ids = {q.binding_node_id for b in bundles for q in b.queries if q.binding_node_id}
        table_maps = self._load_d1_table_maps_from_graph(binding_ids)
        for bundle in bundles:
            for q in bundle.queries:
                if q.binding_node_id and q.binding_node_id in table_maps:
                    tmap, has_migs, m_resolved, unres_created = table_maps[q.binding_node_id]
                    link_single_d1_query_to_tables(
                        q,
                        table_id_by_lower_name=tmap,
                        has_migrations=has_migs,
                        migrations_resolved=m_resolved,
                        unresolved_created_tables=unres_created,
                    )
        batch = BatchCollector(self.graph, settings.ingestion_batch_size)
        _write_d1_queries_to_batch(batch, bundles)
        return batch.flush()

    def refresh_d1_tables_for_migration(
        self,
        migration_path: str,
        reconciled_configs: list[ReconciledWorkerConfig] | None = None,
    ) -> dict[str, int]:
        """Replay D1 migrations for any D1 binding whose ``migrations_dir`` contains *migration_path*,
        replacing its ``D1Table`` / ``D1Column`` nodes and re-linking existing ``D1Query`` nodes."""
        norm_fp = normalize_path(migration_path)
        parent_dir = "." if "/" not in norm_fp else norm_fp.rsplit("/", 1)[0]
        configs = reconciled_configs if reconciled_configs else self._load_worker_configs_from_graph()
        if not configs:
            return {"nodes_created": 0, "relationships_created": 0}

        targets: list[tuple[ReconciledWorkerConfig, ReconciledBinding]] = []
        for rc in configs:
            if rc.config.parse_error:
                continue
            for b in _select_primary_d1_bindings(rc.bindings):
                if not b.migrations_dir:
                    continue
                norm_dir = normalize_path(b.migrations_dir)
                if norm_dir == parent_dir or (
                    b.migrations_pattern and (norm_dir == "." or norm_fp.startswith(norm_dir + "/"))
                ):
                    targets.append((rc, b))
        if not targets:
            return {"nodes_created": 0, "relationships_created": 0}

        batch = BatchCollector(self.graph, settings.ingestion_batch_size)
        query_prop_updates: list[dict[str, object]] = []

        for rc, binding in targets:
            # 1. Remove old D1Column and D1Table nodes for this binding (two non-nullable FalkorDB deletes).
            self.graph.execute(
                "MATCH (b:Binding {id: $bid})-[:DEFINES_D1_TABLE]->(t:D1Table)-[:HAS_D1_COLUMN]->(c:D1Column) "
                "DETACH DELETE c",
                {"bid": binding.id},
            )
            self.graph.execute(
                "MATCH (b:Binding {id: $bid})-[:DEFINES_D1_TABLE]->(t:D1Table) DETACH DELETE t",
                {"bid": binding.id},
            )

            # 2. Replay all current *.sql migrations in Wrangler migration order from disk.
            schema = reconcile_d1_tables_for_binding(
                binding,
                config_file_path=rc.config.file_path,
                repo_path=self._repo_path,
            )

            # 3. Refresh migration metadata on the Binding node.
            self.graph.execute(
                "MATCH (b:Binding {id: $bid}) "
                "SET b.migration_files = $migration_files, "
                "    b.dropped_d1_tables = $dropped_tables, "
                "    b.unresolved_migrations = $unresolved_migrations, "
                "    b.unresolved_created_tables = $unresolved_created_tables, "
                "    b.migrations_resolved = $migrations_resolved",
                {
                    "bid": binding.id,
                    "migration_files": schema.migration_files,
                    "dropped_tables": schema.dropped_tables,
                    "unresolved_migrations": [u.format_entry() for u in schema.unresolved_migrations],
                    "unresolved_created_tables": schema.unresolved_created_tables,
                    "migrations_resolved": schema.migrations_resolved,
                },
            )

            # 4. Queue recreated D1Table & D1Column nodes and edges.
            _write_d1_tables_to_batch(
                batch, [ReconciledWorkerD1Tables(worker_config_id=rc.worker_config_id, bindings=[schema])]
            )

            # 5. Re-link existing D1Query nodes on this binding against the new D1Table schema.
            table_map = {t.name.lower(): t.id for t in schema.tables}
            has_migrations = bool(schema.migration_files) or not schema.migrations_resolved
            m_resolved = schema.migrations_resolved
            unres_created_lower = {n.lower() for n in schema.unresolved_created_tables}
            q_rows = self.graph.execute(
                "MATCH (q:D1Query)-[:RUNS_ON_BINDING]->(b:Binding {id: $bid}) "
                "RETURN q.id AS id, coalesce(q.tables_read, []) AS tables_read, "
                "coalesce(q.tables_written, []) AS tables_written",
                {"bid": binding.id},
            ).records

            def _record_ci(bucket: dict[str, str], name: str) -> None:
                key = name.lower()
                existing = bucket.get(key)
                if existing is None or (name.islower() and not existing.islower()):
                    bucket[key] = name

            for row in q_rows:
                qid = row.get("id")
                if not qid:
                    continue
                reads = list(row.get("tables_read") or [])
                writes = list(row.get("tables_written") or [])
                read_ids: list[str] = []
                write_ids: list[str] = []
                missing_r: dict[str, str] = {}
                missing_w: dict[str, str] = {}
                unverified_r: dict[str, str] = {}
                unverified_w: dict[str, str] = {}
                unverified_all: dict[str, str] = {}
                has_unk = False
                for tname in reads:
                    if tname == "unknown":
                        has_unk = True
                        continue
                    t_str = str(tname)
                    lower = t_str.lower()
                    tid = table_map.get(lower)
                    if tid is not None:
                        if tid not in read_ids:
                            read_ids.append(tid)
                    elif lower in SQLITE_SYSTEM_TABLES:
                        continue
                    elif has_migrations:
                        if m_resolved and lower not in unres_created_lower:
                            _record_ci(missing_r, t_str)
                        else:
                            _record_ci(unverified_r, t_str)
                            _record_ci(unverified_all, t_str)
                for tname in writes:
                    if tname == "unknown":
                        has_unk = True
                        continue
                    t_str = str(tname)
                    lower = t_str.lower()
                    tid = table_map.get(lower)
                    if tid is not None:
                        if tid not in write_ids:
                            write_ids.append(tid)
                    elif lower in SQLITE_SYSTEM_TABLES:
                        continue
                    elif has_migrations:
                        if m_resolved and lower not in unres_created_lower:
                            _record_ci(missing_w, t_str)
                        else:
                            _record_ci(unverified_w, t_str)
                            _record_ci(unverified_all, t_str)
                for tid in sorted(read_ids):
                    batch.add_relationship("READS_D1_TABLE", str(qid), tid)
                for tid in sorted(write_ids):
                    batch.add_relationship("WRITES_D1_TABLE", str(qid), tid)
                query_prop_updates.append(
                    {
                        "id": str(qid),
                        "missing_tables_read": sorted(missing_r.values(), key=str.lower),
                        "missing_tables_written": sorted(missing_w.values(), key=str.lower),
                        "unverified_tables": sorted(unverified_all.values(), key=str.lower),
                        "unverified_tables_read": sorted(unverified_r.values(), key=str.lower),
                        "unverified_tables_written": sorted(unverified_w.values(), key=str.lower),
                        "has_unknown_table": has_unk,
                    }
                )

        counts = batch.flush()
        if query_prop_updates:
            batch_size = settings.ingestion_batch_size
            for i in range(0, len(query_prop_updates), batch_size):
                self.graph.execute(
                    "UNWIND $items AS item "
                    "MATCH (q:D1Query {id: item.id}) "
                    "SET q.missing_tables_read = item.missing_tables_read, "
                    "    q.missing_tables_written = item.missing_tables_written, "
                    "    q.unverified_tables = item.unverified_tables, "
                    "    q.unverified_tables_read = item.unverified_tables_read, "
                    "    q.unverified_tables_written = item.unverified_tables_written, "
                    "    q.has_unknown_table = item.has_unknown_table",
                    {"items": query_prop_updates[i : i + batch_size]},
                )
        return counts
