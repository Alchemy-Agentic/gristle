"""Wrangler config and Binding extraction phase.

Runs as an isolated, best-effort enrichment phase in ``IngestionPipeline`` after
``PlatformExtractor`` (which ensures the ``Repository`` node exists). Walks only
``wrangler.toml``, ``wrangler.json``, and ``wrangler.jsonc`` files (plus checks
non-gitignored ``.dev.vars`` filename existence without ever opening or reading
``.dev.vars``), parses each Worker config via ``parsers.wrangler.parse_wrangler_config``,
and writes ``(Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig)-[:DECLARES_BINDING]->(Binding)``
through ``BatchCollector``.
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
from gristle.parsers.platforms import normalize_scope
from gristle.parsers.wrangler import (
    is_dev_vars_path,
    is_wrangler_config_path,
    parse_wrangler_config,
)

if TYPE_CHECKING:
    from gristle.graph.client import GraphClient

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


class WranglerExtractor:
    """Writes WorkerConfig and Binding nodes plus HAS_WORKER_CONFIG and DECLARES_BINDING edges."""

    def __init__(self, graph: GraphClient, repo_path: str | Path) -> None:
        self.graph = graph
        self._repo_path = Path(repo_path).resolve()

    def extract(self) -> WranglerExtractionResult:
        configs = collect_wrangler_configs(self._repo_path)
        if not configs:
            return WranglerExtractionResult()

        batch = BatchCollector(self.graph, settings.ingestion_batch_size)
        repo_node_id = f"repo::{self.graph.repo_id}"
        bindings_total = 0

        for cfg in configs:
            wc_id = f"worker_config::{cfg.file_path}"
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
                },
            )
            batch.add_relationship("HAS_WORKER_CONFIG", repo_node_id, wc_id)

            for b in cfg.bindings:
                binding_id = (
                    f"binding::{cfg.file_path}::{b.env}::{b.kind}::{b.name}"
                    if b.env
                    else f"binding::{cfg.file_path}::{b.kind}::{b.name}"
                )
                batch.add_node(
                    "Binding",
                    {
                        "id": binding_id,
                        "name": b.name,
                        "kind": b.kind,
                        "resource": b.resource,
                        "scope": b.scope,
                        "file_path": b.file_path,
                        "env": b.env,
                        "has_value": b.has_value,
                        "looks_secret": b.looks_secret,
                    },
                )
                batch.add_relationship("DECLARES_BINDING", wc_id, binding_id)
                bindings_total += 1

        counts = batch.flush()
        return WranglerExtractionResult(
            worker_configs_found=len(configs),
            bindings_found=bindings_total,
            nodes_created=counts["nodes_created"],
            relationships_created=counts["relationships_created"],
        )
