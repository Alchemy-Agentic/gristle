"""File system walker that respects .gitignore and size limits."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import pathspec

from gristle.config import settings
from gristle.ingestion.textio import is_wide_bom

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WalkedFile:
    relative_path: str  # Relative to repo root, forward-slash separated
    absolute_path: str
    extension: str


def walk_repo(
    repo_path: str | Path,
    supported_extensions: frozenset[str] | None = None,
    too_large: list[str] | None = None,
) -> list[WalkedFile]:
    """Walk a repository and yield parseable source files.

    Respects ``.gitignore``, skips excluded directories, binary files,
    and files exceeding the configured size limit. When *too_large* is given, the
    relative path of every file with a supported extension that was skipped for its
    size is appended to it, so the caller can say what the graph is missing.
    """
    repo_path = Path(repo_path).resolve()
    gitignore_spec = _load_gitignore(repo_path)
    results: list[WalkedFile] = []

    for dirpath, dirnames, filenames in os.walk(repo_path, topdown=True):
        # Prune excluded directories in-place
        dirnames[:] = [
            d
            for d in dirnames
            if d not in settings.excluded_dirs
            and not _is_gitignored(
                gitignore_spec,
                os.path.relpath(os.path.join(dirpath, d), repo_path) + "/",
            )
        ]

        for fname in filenames:
            abs_path = os.path.join(dirpath, fname)
            try:
                rel_path = os.path.relpath(abs_path, repo_path).replace("\\", "/")
            except ValueError:
                continue  # Skip paths on different drives or special device names

            # Skip gitignored files
            if _is_gitignored(gitignore_spec, rel_path):
                continue

            # Extract extension
            ext = fname.rsplit(".", 1)[-1] if "." in fname else ""
            if not ext:
                continue

            # Skip unsupported extensions if a whitelist is provided
            if supported_extensions and ext not in supported_extensions:
                continue

            # Skip files that are too large
            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    if too_large is not None:
                        too_large.append(rel_path)
                    continue
            except OSError:
                continue

            # Skip likely binary files
            if _is_binary(abs_path):
                continue

            results.append(
                WalkedFile(
                    relative_path=rel_path,
                    absolute_path=abs_path,
                    extension=ext,
                )
            )

    return results


def _load_gitignore(repo_path: Path) -> pathspec.PathSpec | None:
    gitignore_file = repo_path / ".gitignore"
    if not gitignore_file.exists():
        return None
    try:
        text = gitignore_file.read_text(encoding="utf-8", errors="replace")
        return pathspec.PathSpec.from_lines("gitwildmatch", text.splitlines())
    except OSError as e:
        logger.warning("Could not read .gitignore: %s", e)
        return None


def _is_gitignored(spec: pathspec.PathSpec | None, path: str) -> bool:
    if spec is None:
        return False
    return spec.match_file(path)


def walk_config_files(
    repo_path: str | Path,
) -> list[WalkedFile]:
    """Walk a repository for config files (by exact filename or path pattern).

    Config files are dispatched by filename (e.g. ``Dockerfile``,
    ``package.json``) rather than extension, so they need a separate walk.
    """
    from gristle.parsers.config import CONFIG_FILENAMES, CONFIG_PATH_PATTERNS

    repo_path = Path(repo_path).resolve()
    gitignore_spec = _load_gitignore(repo_path)
    results: list[WalkedFile] = []

    for dirpath, dirnames, filenames in os.walk(repo_path, topdown=True):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in settings.excluded_dirs
            and not _is_gitignored(
                gitignore_spec,
                os.path.relpath(os.path.join(dirpath, d), repo_path) + "/",
            )
        ]

        for fname in filenames:
            abs_path = os.path.join(dirpath, fname)
            try:
                rel_path = os.path.relpath(abs_path, repo_path).replace("\\", "/")
            except ValueError:
                continue

            if _is_gitignored(gitignore_spec, rel_path):
                continue

            # Check if this is a known config file (by name or path pattern)
            is_config = fname in CONFIG_FILENAMES
            if not is_config:
                for pattern, _config_type in CONFIG_PATH_PATTERNS:
                    if pattern.search(rel_path):
                        is_config = True
                        break

            if not is_config:
                continue

            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    continue
            except OSError:
                continue

            ext = fname.rsplit(".", 1)[-1] if "." in fname else ""
            results.append(
                WalkedFile(
                    relative_path=rel_path,
                    absolute_path=abs_path,
                    extension=ext,
                )
            )

    return results


def _is_binary(path: str, chunk_size: int = 8192) -> bool:
    """Heuristic: if the first chunk contains null bytes, treat as binary — EXCEPT when
    the file opens with a UTF-16/UTF-8 BOM. UTF-16 text is full of NUL bytes but is
    source, not binary (e.g. `supabase gen types > types.ts` under PowerShell); without
    this, such files are silently skipped and their models/functions never ingested."""
    try:
        with open(path, "rb") as f:
            chunk = f.read(chunk_size)
    except (OSError, PermissionError):
        return True
    if is_wide_bom(chunk):
        return False
    return b"\x00" in chunk
