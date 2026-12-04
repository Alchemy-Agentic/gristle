"""Platform-facts extraction phase — creates Repository and Platform nodes plus RUNS_ON edges.

Runs as an isolated, best-effort enrichment phase in ``IngestionPipeline`` (like the
schema, flag, and token phases). Walks only platform-relevant config/manifest files
(never ``.env*`` or ``.dev.vars*``), decides platform facts per folder from config files
first and packages second via ``parsers.platforms.detect_platforms_from_files``, and
writes ``(Repository)-[:RUNS_ON]->(Platform {kind, scope, config, evidence, source,
confidence})`` through ``BatchCollector``.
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
from gristle.models import PlatformExtractionResult
from gristle.parsers.platforms import (
    detect_platforms_from_files,
    is_platform_signal_path,
    needs_file_content,
)

if TYPE_CHECKING:
    from gristle.graph.client import GraphClient
    from gristle.models import ParsedFile

logger = logging.getLogger(__name__)


def collect_platform_files(repo_path: str | Path) -> dict[str, str]:
    """Walk *repo_path* for platform-relevant config/manifest/structure files.

    Respects ``.gitignore``, ``settings.excluded_dirs``, and ``settings.max_file_size_bytes``.
    Secret files (``.env*``, ``.dev.vars*``) are never matched or opened.
    """
    root = Path(repo_path).resolve()
    gitignore_spec = _load_gitignore(root)
    collected: dict[str, str] = {}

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
            if not is_platform_signal_path(rel_path):
                continue

            if not needs_file_content(rel_path):
                collected[rel_path] = ""
                continue

            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    continue
                collected[rel_path] = read_text_file(abs_path)
            except OSError as exc:
                logger.warning("Failed to read platform file %s: %s", rel_path, exc)

    return collected


class PlatformExtractor:
    """Writes the Repository node, Platform nodes, and Repository-[:RUNS_ON]->Platform edges."""

    def __init__(self, graph: GraphClient, repo_path: str | Path) -> None:
        self.graph = graph
        self._repo_path = Path(repo_path).resolve()

    def extract(self, parsed_files: list[ParsedFile] | None = None) -> PlatformExtractionResult:
        files = collect_platform_files(self._repo_path)
        platforms = detect_platforms_from_files(files, parsed_files=parsed_files)

        batch = BatchCollector(self.graph, settings.ingestion_batch_size)
        repo_node_id = f"repo::{self.graph.repo_id}"
        batch.add_node(
            "Repository",
            {
                "id": repo_node_id,
                "repo_id": self.graph.repo_id,
                "name": self._repo_path.name,
            },
        )

        for plat in platforms:
            plat_id = f"platform::{plat.kind}::{plat.scope}"
            batch.add_node(
                "Platform",
                {
                    "id": plat_id,
                    "kind": plat.kind,
                    "scope": plat.scope,
                    "config": plat.config,
                    "evidence": plat.evidence,
                    "source": plat.source,
                    "confidence": plat.confidence,
                },
            )
            batch.add_relationship("RUNS_ON", repo_node_id, plat_id)

        counts = batch.flush()
        return PlatformExtractionResult(
            platforms_found=len(platforms),
            nodes_created=counts["nodes_created"],
            relationships_created=counts["relationships_created"],
        )
