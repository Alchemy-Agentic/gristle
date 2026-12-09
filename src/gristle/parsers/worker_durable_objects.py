"""Pure Cloudflare Durable Object class and ``[[migrations]]`` reconciliation.

Matches Durable Object classes defined in production Worker code, named exports from
each Worker's ``main`` entrypoint (following relative imports, tsconfig/pipeline path
aliases, and workspace ``package.json`` packages), ``[durable_objects]`` bindings
(including cross-Worker ``script_name`` bindings), and per-environment ordered
``[[migrations]]`` entries (``new_classes``, ``new_sqlite_classes``, ``renamed_classes``,
``deleted_classes``, ``transferred_classes``).

Generic Cloudflare Workers support only; never reads ``.env*`` or ``.dev.vars*`` and
never stores or logs secret/var values.
"""

from __future__ import annotations

import json
import os
import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gristle.config import settings
from gristle.ingestion.textio import read_text_file
from gristle.ingestion.walker import _is_gitignored, _load_gitignore
from gristle.parsers.binding_uses import resolve_worker_scope
from gristle.parsers.platforms import normalize_path, strip_jsonc_comments
from gristle.parsers.worker_entry_points import resolve_main_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from gristle.models import ParsedClass, ParsedDOMigration, ParsedFile, ParsedImport, ParsedWorkerConfig
    from gristle.parsers.binding_uses import ReconciledBinding, ReconciledWorkerConfig

_CF_DO_IMPORT_MODULES: frozenset[str] = frozenset({"cloudflare:workers", "@cloudflare/workers-types"})
_EXPORT_CONDITIONS: tuple[str, ...] = (
    "source",
    "worker",
    "import",
    "default",
    "module",
    "node",
    "browser",
    "require",
    "types",
)


@dataclass(slots=True)
class ReconciledDOMigration:
    """One ``[[migrations]]`` entry prepared for graph storage."""

    id: str
    tag: str
    order: int
    scope: str
    config_file_path: str
    env: str = ""
    new_classes: list[str] = field(default_factory=list)
    new_sqlite_classes: list[str] = field(default_factory=list)
    renamed_classes: list[str] = field(default_factory=list)  # ["OldName->NewName"]
    deleted_classes: list[str] = field(default_factory=list)
    transferred_classes: list[str] = field(default_factory=list)  # ["from_script:From->To"]


@dataclass(slots=True)
class ReconciledDurableObject:
    """One Durable Object class reconciled across code, ``main`` exports, bindings, and migrations.

    Migration tag semantics:
    - ``introduced_tag`` is the migration tag that introduced **this class name**
      (``new_classes``, ``new_sqlite_classes``, ``transferred_classes``, or the
      ``renamed_classes`` tag for a renamed class).
    - ``latest_migration_tag`` is the most recent migration tag touching this class name.
    """

    id: str
    class_name: str
    scope: str
    config_file_path: str
    env: str = ""  # "" for top-level config, or named env from [env.<name>]
    is_external: bool = False
    script_name: str = ""
    binding_names: list[str] = field(default_factory=list)
    binding_ids: list[str] = field(default_factory=list)
    bound_by_scripts: list[str] = field(default_factory=list)  # Other Workers binding this class via script_name
    in_code: bool = False
    class_file_path: str = ""
    class_qualified_name: str = ""
    class_node_id: str = ""
    exported_from_main: bool = False
    export_unresolved: bool = False  # True when main re-exports from an unresolvable non-relative package
    extends_durable_object: bool = False
    migration_status: str = "unmigrated"  # migrated | unmigrated | renamed | deleted | external
    storage_backend: str = ""  # sqlite | kv | transferred | ""
    introduced_tag: str = ""
    latest_migration_tag: str = ""
    renamed_from: str = ""
    renamed_to: str = ""


@dataclass(slots=True)
class ReconciledWorkerDurableObjects:
    """Durable Object and migration reconciliation bundle for one ``WorkerConfig``."""

    worker_config_id: str
    migration_tags: list[str] = field(default_factory=list)
    durable_objects: list[ReconciledDurableObject] = field(default_factory=list)
    migrations: list[ReconciledDOMigration] = field(default_factory=list)


@dataclass(slots=True)
class _ClassMigrationState:
    status: str  # migrated | renamed | deleted
    storage_backend: str = ""
    introduced_tag: str = ""
    latest_tag: str = ""
    renamed_from: str = ""
    renamed_to: str = ""


def _parse_rename_str(entry: str) -> tuple[str, str] | None:
    if "->" not in entry:
        return None
    src_cls, dst_cls = entry.split("->", 1)
    src_cls, dst_cls = src_cls.strip(), dst_cls.strip()
    return (src_cls, dst_cls) if src_cls and dst_cls else None


def _parse_transfer_str(entry: str) -> tuple[str, str, str] | None:
    if "->" not in entry:
        return None
    left, dst_cls = entry.split("->", 1)
    dst_cls = dst_cls.strip()
    if ":" in left:
        from_script, src_cls = left.split(":", 1)
    else:
        from_script, src_cls = "", left
    from_script, src_cls = from_script.strip(), src_cls.strip()
    return (from_script, src_cls, dst_cls) if src_cls and dst_cls else None


def replay_do_migrations(
    migrations: list[ParsedDOMigration],
) -> tuple[dict[str, _ClassMigrationState], list[dict[str, Any]]]:
    """Replay ordered ``[[migrations]]`` entries and return per-class state plus sequence issues.

    For a renamed class (``renamed_classes``), ``introduced_tag`` records the rename tag
    (the tag that introduced the new class name), while ``storage_backend`` is inherited
    from the renamed source class.
    """
    active: dict[str, _ClassMigrationState] = {}
    history: dict[str, _ClassMigrationState] = {}
    issues: list[dict[str, Any]] = []
    seen_tags: set[str] = set()

    for m in sorted(migrations, key=lambda x: x.order):
        tag = m.tag
        if not tag:
            issues.append(
                {
                    "issue": "missing_tag",
                    "order": m.order,
                    "tag": "",
                    "class_name": "",
                    "detail": f"Migration at position {m.order} has no tag",
                }
            )
        elif tag in seen_tags:
            issues.append(
                {
                    "issue": "duplicate_tag",
                    "order": m.order,
                    "tag": tag,
                    "class_name": "",
                    "detail": f"Duplicate migration tag '{tag}' at position {m.order}",
                }
            )
        else:
            seen_tags.add(tag)

        for cls_name in m.new_classes:
            if cls_name in active:
                issues.append(
                    {
                        "issue": "duplicate_new_class",
                        "order": m.order,
                        "tag": tag,
                        "class_name": cls_name,
                        "detail": f"Class '{cls_name}' is already active before migration '{tag}'",
                    }
                )
            st = _ClassMigrationState(
                status="migrated",
                storage_backend="kv",
                introduced_tag=tag,
                latest_tag=tag,
            )
            active[cls_name] = st
            history[cls_name] = st

        for cls_name in m.new_sqlite_classes:
            if cls_name in active:
                issues.append(
                    {
                        "issue": "duplicate_new_class",
                        "order": m.order,
                        "tag": tag,
                        "class_name": cls_name,
                        "detail": f"Class '{cls_name}' is already active before migration '{tag}'",
                    }
                )
            st = _ClassMigrationState(
                status="migrated",
                storage_backend="sqlite",
                introduced_tag=tag,
                latest_tag=tag,
            )
            active[cls_name] = st
            history[cls_name] = st

        for _from_script, _src_cls, dst_cls in m.transferred_classes:
            if dst_cls in active:
                issues.append(
                    {
                        "issue": "duplicate_new_class",
                        "order": m.order,
                        "tag": tag,
                        "class_name": dst_cls,
                        "detail": f"Transferred class '{dst_cls}' is already active before migration '{tag}'",
                    }
                )
            st = _ClassMigrationState(
                status="migrated",
                storage_backend="transferred",
                introduced_tag=tag,
                latest_tag=tag,
            )
            active[dst_cls] = st
            history[dst_cls] = st

        for src_cls, dst_cls in m.renamed_classes:
            prev = active.pop(src_cls, None)
            if prev is None:
                issues.append(
                    {
                        "issue": "rename_unknown_source",
                        "order": m.order,
                        "tag": tag,
                        "class_name": src_cls,
                        "detail": f"Migration '{tag}' renames '{src_cls}' -> '{dst_cls}', but '{src_cls}' is not active",
                    }
                )
                prev_storage = ""
                prev_intro = ""
                prev_from = ""
            else:
                prev_storage = prev.storage_backend
                prev_intro = prev.introduced_tag
                prev_from = prev.renamed_from

            history[src_cls] = _ClassMigrationState(
                status="renamed",
                storage_backend=prev_storage,
                introduced_tag=prev_intro,
                latest_tag=tag,
                renamed_from=prev_from,
                renamed_to=dst_cls,
            )

            if dst_cls in active:
                issues.append(
                    {
                        "issue": "rename_target_exists",
                        "order": m.order,
                        "tag": tag,
                        "class_name": dst_cls,
                        "detail": f"Migration '{tag}' renames '{src_cls}' to already-active class '{dst_cls}'",
                    }
                )
            # For a renamed class, introduced_tag records the rename tag (when this class name was introduced).
            new_st = _ClassMigrationState(
                status="migrated",
                storage_backend=prev_storage,
                introduced_tag=tag,
                latest_tag=tag,
                renamed_from=src_cls,
            )
            active[dst_cls] = new_st
            history[dst_cls] = new_st

        for cls_name in m.deleted_classes:
            prev = active.pop(cls_name, None)
            if prev is None:
                issues.append(
                    {
                        "issue": "delete_unknown_class",
                        "order": m.order,
                        "tag": tag,
                        "class_name": cls_name,
                        "detail": f"Migration '{tag}' deletes '{cls_name}', which is not currently active",
                    }
                )
                history[cls_name] = _ClassMigrationState(
                    status="deleted",
                    storage_backend="",
                    introduced_tag="",
                    latest_tag=tag,
                )
            else:
                history[cls_name] = _ClassMigrationState(
                    status="deleted",
                    storage_backend=prev.storage_backend,
                    introduced_tag=prev.introduced_tag,
                    latest_tag=tag,
                    renamed_from=prev.renamed_from,
                )

    return history, issues


def validate_do_migration_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate stored ``DurableObjectMigration`` graph rows grouped by ``(config_file_path, env)``."""
    from gristle.models import ParsedDOMigration

    grouped: dict[tuple[str, str, str], list[ParsedDOMigration]] = {}
    for row in rows:
        key = (
            str(row.get("scope") or ""),
            str(row.get("config_file_path") or ""),
            str(row.get("env") or ""),
        )
        renamed: list[tuple[str, str]] = []
        for raw_r in row.get("renamed_classes") or []:
            parsed_r = _parse_rename_str(str(raw_r))
            if parsed_r:
                renamed.append(parsed_r)
        transferred: list[tuple[str, str, str]] = []
        for raw_t in row.get("transferred_classes") or []:
            parsed_t = _parse_transfer_str(str(raw_t))
            if parsed_t:
                transferred.append(parsed_t)

        grouped.setdefault(key, []).append(
            ParsedDOMigration(
                tag=str(row.get("tag") or ""),
                order=int(row.get("order") or 0),
                env=str(row.get("env") or ""),
                new_classes=list(row.get("new_classes") or []),
                new_sqlite_classes=list(row.get("new_sqlite_classes") or []),
                renamed_classes=renamed,
                deleted_classes=list(row.get("deleted_classes") or []),
                transferred_classes=transferred,
            )
        )

    all_issues: list[dict[str, Any]] = []
    for (scope, cfg_path, env), migs in sorted(grouped.items()):
        _, issues = replay_do_migrations(migs)
        for item in issues:
            all_issues.append(
                {
                    "scope": scope,
                    "config_file_path": cfg_path,
                    "env": env,
                    **item,
                }
            )
    return all_issues


# ------------------------------------------------------------------
# Module resolution (relative + pipeline resolver + workspace packages + tsconfig paths)
# ------------------------------------------------------------------


def _norm_join(base: str, rel: str) -> str:
    joined = f"{base}/{rel}" if base else rel
    norm = posixpath.normpath(joined.replace("\\", "/"))
    return "" if norm in (".", "") else norm.lstrip("/")


def _extract_export_targets(value: Any) -> list[str]:
    """Flatten a ``package.json`` ``exports`` entry into ordered relative path candidates."""
    out: list[str] = []
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            cleaned = cur.strip()
            if cleaned:
                out.append(cleaned)
        elif isinstance(cur, list):
            stack.extend(reversed(cur))
        elif isinstance(cur, dict):
            seen: set[str] = set()
            ordered: list[Any] = []
            for cond in _EXPORT_CONDITIONS:
                if cond in cur:
                    seen.add(cond)
                    ordered.append(cur[cond])
            for k, v in cur.items():
                if k not in seen:
                    ordered.append(v)
            stack.extend(reversed(ordered))
    return out


def _collect_workspace_manifests(
    repo_path: Path,
) -> tuple[dict[str, tuple[str, dict[str, Any]]], list[tuple[str, list[str]]]]:
    """Collect workspace ``package.json`` maps and ``tsconfig``/``jsconfig`` ``paths`` aliases."""
    root = repo_path.resolve()
    gitignore_spec = _load_gitignore(root)
    packages: dict[str, tuple[str, dict[str, Any]]] = {}
    ts_aliases: list[tuple[str, list[str]]] = []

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
            is_pkg = fname == "package.json"
            is_ts = fname == "jsconfig.json" or (fname.startswith("tsconfig") and fname.endswith(".json"))
            if not is_pkg and not is_ts:
                continue
            abs_path = os.path.join(dirpath, fname)
            try:
                rel_path = os.path.relpath(abs_path, root).replace("\\", "/")
            except ValueError:
                continue
            if _is_gitignored(gitignore_spec, rel_path):
                continue
            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    continue
                raw_text = read_text_file(abs_path)
            except OSError:
                continue

            cfg_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
            if is_pkg:
                try:
                    data = json.loads(raw_text)
                except Exception:
                    continue
                if isinstance(data, dict):
                    pkg_name = data.get("name")
                    if isinstance(pkg_name, str) and pkg_name.strip():
                        packages.setdefault(pkg_name.strip(), (cfg_dir, data))
            else:
                try:
                    data = json.loads(strip_jsonc_comments(raw_text))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                opts = data.get("compilerOptions")
                paths = opts.get("paths") if isinstance(opts, dict) else None
                if not isinstance(paths, dict):
                    continue
                base_url = opts.get("baseUrl", ".") if isinstance(opts, dict) else "."
                base_prefix = _norm_join(cfg_dir, str(base_url))
                for pattern, targets in paths.items():
                    if isinstance(targets, list):
                        ts_aliases.append((str(pattern), [_norm_join(base_prefix, str(t)) for t in targets]))

    return packages, ts_aliases


class _ModuleResolver:
    """Resolve TS/JS import specifiers to ingested repo-relative file paths."""

    def __init__(
        self,
        parsed_by_path: dict[str, ParsedFile],
        *,
        import_resolver: Callable[[ParsedImport, ParsedFile], str | None] | None = None,
        repo_path: str | Path | None = None,
    ) -> None:
        self._parsed_by_path = parsed_by_path
        self._available_paths = set(parsed_by_path.keys())
        self._import_resolver = import_resolver
        self._packages: dict[str, tuple[str, dict[str, Any]]] = {}
        self._ts_aliases: list[tuple[str, list[str]]] = []
        if repo_path is not None:
            p = Path(repo_path)
            if p.is_dir():
                self._packages, self._ts_aliases = _collect_workspace_manifests(p)

    def resolve(self, imp: ParsedImport, from_pf: ParsedFile) -> str | None:
        module_path = imp.module_path.strip()
        if not module_path:
            return None

        # 1. Relative specifier (`./x`, `../x`)
        if imp.is_relative or module_path.startswith("."):
            norm_from = normalize_path(from_pf.path)
            base_dir = norm_from.rsplit("/", 1)[0] if "/" in norm_from else ""
            joined = _norm_join(base_dir, module_path)
            return resolve_main_file(joined, self._available_paths)

        # 2. Existing pipeline resolver (tsconfig paths, @/ aliases, source roots)
        if self._import_resolver is not None:
            resolved = self._import_resolver(imp, from_pf)
            if resolved:
                norm = normalize_path(resolved[6:] if resolved.startswith("file::") else resolved)
                if norm in self._parsed_by_path:
                    return norm

        # 3. Standalone tsconfig/jsconfig paths fallback (when called outside IngestionPipeline)
        for cand in self._resolve_ts_alias(module_path):
            found = resolve_main_file(cand, self._available_paths)
            if found:
                return found

        # 4. Workspace package.json resolution (`@acme/chat`, `@acme/chat/rooms`)
        return self._resolve_workspace_package(module_path)

    def _resolve_ts_alias(self, module: str) -> list[str]:
        candidates: list[str] = []
        for pattern, targets in self._ts_aliases:
            if "*" in pattern:
                pre, _, post = pattern.partition("*")
                if module.startswith(pre) and module.endswith(post):
                    captured = module[len(pre) : len(module) - len(post) if post else len(module)]
                    candidates.extend(t.replace("*", captured) for t in targets)
            elif module == pattern:
                candidates.extend(targets)
        return candidates

    def _resolve_workspace_package(self, module: str) -> str | None:
        if not self._packages:
            return None
        matched_pkg: str | None = None
        for pkg_name in self._packages:
            if (module == pkg_name or module.startswith(pkg_name + "/")) and (
                matched_pkg is None or len(pkg_name) > len(matched_pkg)
            ):
                matched_pkg = pkg_name
        if matched_pkg is None:
            return None

        pkg_dir, pkg_json = self._packages[matched_pkg]
        subpath = "." if module == matched_pkg else "./" + module[len(matched_pkg) + 1 :]
        rel_candidates: list[str] = []

        exports = pkg_json.get("exports")
        if isinstance(exports, str) and subpath == ".":
            rel_candidates.append(exports)
        elif isinstance(exports, dict):
            if subpath in exports:
                rel_candidates.extend(_extract_export_targets(exports[subpath]))
            elif subpath == "." and not any(k.startswith(".") for k in exports):
                # Conditional root exports map: `{"import": "./src/index.ts"}`
                rel_candidates.extend(_extract_export_targets(exports))
            else:
                # Wildcard subpath exports: `"./*": "./src/*.ts"`
                for pat, target in exports.items():
                    if "*" not in pat:
                        continue
                    pre, _, post = pat.partition("*")
                    if subpath.startswith(pre) and subpath.endswith(post):
                        cap = subpath[len(pre) : len(subpath) - len(post) if post else len(subpath)]
                        for t in _extract_export_targets(target):
                            rel_candidates.append(t.replace("*", cap))

        if subpath == ".":
            for field_name in ("source", "module", "main", "types"):
                val = pkg_json.get(field_name)
                if isinstance(val, str) and val.strip():
                    rel_candidates.append(val.strip())
            rel_candidates.extend(["src/index", "index"])
        else:
            bare = subpath[2:]
            rel_candidates.extend([f"src/{bare}", bare])

        # Try exact/mapped candidates plus `dist/x.js` -> `src/x.ts` workspace source mapping.
        expanded: list[str] = []
        for cand in rel_candidates:
            expanded.append(cand)
            cleaned = cand.lstrip("./")
            for build_dir in ("dist/", "build/", "lib/"):
                if cleaned.startswith(build_dir):
                    expanded.append("src/" + cleaned[len(build_dir) :])

        for cand in expanded:
            full = _norm_join(pkg_dir, cand)
            found = resolve_main_file(full, self._available_paths)
            if found:
                return found
        return None


# ------------------------------------------------------------------
# Class export resolution & scoped DurableObject inheritance detection
# ------------------------------------------------------------------


def _find_default_exported_class(pf: ParsedFile) -> ParsedClass | None:
    """Return the explicitly default-exported class in *pf*, or ``None`` (never guesses)."""
    for cls in pf.classes:
        if cls.kind == "class" and cls.is_default_export:
            return cls
    return None


@dataclass(slots=True)
class _ExportResolution:
    exported_classes: dict[str, ParsedClass] = field(default_factory=dict)
    unresolved_named_exports: set[str] = field(default_factory=set)
    has_unresolved_wildcard: bool = False


def _collect_exported_classes_full(
    pf: ParsedFile,
    parsed_by_path: dict[str, ParsedFile],
    resolver: _ModuleResolver,
    visited: frozenset[str] = frozenset(),
    depth: int = 0,
) -> _ExportResolution:
    """Resolve runtime class exports of *pf*, tracking unresolvable non-relative re-exports."""
    norm_path = normalize_path(pf.path)
    if depth > 5 or norm_path in visited:
        return _ExportResolution()
    next_visited = visited | {norm_path}

    res = _ExportResolution()
    local_classes: dict[str, ParsedClass] = {c.name: c for c in pf.classes if c.kind == "class"}

    # 1. Direct named `export class Foo` declarations (default-only classes are NOT named exports).
    for cls in pf.classes:
        if cls.kind == "class" and cls.is_exported and not cls.is_default_export:
            res.exported_classes[cls.name] = cls

    # 2. Local export clauses without `from`: `export { Foo }` or `export { Impl as Foo }`.
    for exported_name, local_name in pf.local_exports.items():
        if local_name in local_classes:
            res.exported_classes[exported_name] = local_classes[local_name]
            continue
        # Handle `import { Impl } from './do.js' | '@acme/chat'; export { Impl as Foo };`
        for imp in pf.imports:
            if imp.is_type_only or imp.is_reexport:
                continue
            matched_orig: str | None = None
            for orig in imp.imported_names:
                if imp.aliases.get(orig, orig) == local_name:
                    matched_orig = orig
                    break
            if matched_orig is None:
                continue
            target_path = resolver.resolve(imp, pf)
            if not target_path or target_path not in parsed_by_path:
                if not imp.is_relative and not imp.module_path.startswith("."):
                    res.unresolved_named_exports.add(exported_name)
                break
            target_pf = parsed_by_path[target_path]
            target_res = _collect_exported_classes_full(target_pf, parsed_by_path, resolver, next_visited, depth + 1)
            if matched_orig in target_res.exported_classes:
                res.exported_classes[exported_name] = target_res.exported_classes[matched_orig]
            elif matched_orig in target_res.unresolved_named_exports or target_res.has_unresolved_wildcard:
                res.unresolved_named_exports.add(exported_name)
            else:
                default_cls = _find_default_exported_class(target_pf)
                if default_cls is not None:
                    res.exported_classes[exported_name] = default_cls
            break

    # 3. Runtime re-exports (`export { Foo } from '...'`, `export * from '...'`).
    for imp in pf.imports:
        if not imp.is_reexport or imp.is_type_only:
            continue
        target_path = resolver.resolve(imp, pf)
        if not target_path or target_path not in parsed_by_path:
            if not imp.is_relative and not imp.module_path.startswith("."):
                if imp.is_wildcard:
                    res.has_unresolved_wildcard = True
                else:
                    for orig in imp.imported_names:
                        exported_as = imp.aliases.get(orig, orig)
                        if exported_as and exported_as != "default":
                            res.unresolved_named_exports.add(exported_as)
            continue

        target_pf = parsed_by_path[target_path]
        target_res = _collect_exported_classes_full(target_pf, parsed_by_path, resolver, next_visited, depth + 1)

        if imp.is_wildcard:
            for name, cls in target_res.exported_classes.items():
                res.exported_classes.setdefault(name, cls)
            res.unresolved_named_exports.update(target_res.unresolved_named_exports)
            if target_res.has_unresolved_wildcard:
                res.has_unresolved_wildcard = True
        else:
            for orig in imp.imported_names:
                exported_as = imp.aliases.get(orig, orig)
                if orig == "default":
                    default_cls = _find_default_exported_class(target_pf)
                    if default_cls is not None:
                        res.exported_classes[exported_as] = default_cls
                elif orig in target_res.exported_classes:
                    res.exported_classes[exported_as] = target_res.exported_classes[orig]
                elif orig in target_res.unresolved_named_exports or target_res.has_unresolved_wildcard:
                    res.unresolved_named_exports.add(exported_as)

    return res


def _strip_generic_expr(base: str) -> str:
    return base.split("<", 1)[0].strip()


def _direct_do_base_match(cls: ParsedClass, pf: ParsedFile) -> bool:
    """Whether *cls* directly inherits/implements ``DurableObject`` (including aliased/namespace imports)."""
    allowed_names = {"DurableObject"}
    cf_namespaces: set[str] = set()
    for imp in pf.imports:
        if imp.module_path in _CF_DO_IMPORT_MODULES:
            if "DurableObject" in imp.imported_names:
                allowed_names.add(imp.aliases.get("DurableObject", "DurableObject"))
            if "*" in imp.imported_names and "*" in imp.aliases:
                cf_namespaces.add(imp.aliases["*"])

    for raw_base in cls.bases:
        expr = _strip_generic_expr(raw_base)
        if expr in allowed_names:
            return True
        if "." in expr:
            ns, member = expr.split(".", 1)
            if member == "DurableObject" and (not cf_namespaces or ns in cf_namespaces):
                return True
    return False


def _has_do_state_constructor(cls: ParsedClass) -> bool:
    """Classic pre-base-class DO pattern: ``constructor(state: DurableObjectState, env: Env)``."""
    for method in cls.methods:
        if method.name != "constructor":
            continue
        for _pname, ptype in method.typed_parameters[:2]:
            if ptype and "DurableObjectState" in ptype:
                return True
    return False


def _resolve_base_class(
    base_expr: str,
    pf: ParsedFile,
    parsed_by_path: dict[str, ParsedFile],
    resolver: _ModuleResolver,
    exports_cache: dict[str, _ExportResolution],
) -> ParsedClass | None:
    """Resolve a class's ``extends``/``implements`` base strictly within *pf* or its resolved imports."""
    expr = _strip_generic_expr(base_expr)
    if not expr:
        return None

    def get_exports(target_pf: ParsedFile) -> _ExportResolution:
        key = normalize_path(target_pf.path)
        cached = exports_cache.get(key)
        if cached is None:
            cached = _collect_exported_classes_full(target_pf, parsed_by_path, resolver)
            exports_cache[key] = cached
        return cached

    if "." in expr:
        ns_name, member_name = expr.split(".", 1)
        for imp in pf.imports:
            if imp.is_type_only or imp.is_reexport:
                continue
            if imp.aliases.get("*") != ns_name:
                continue
            target_path = resolver.resolve(imp, pf)
            if target_path and target_path in parsed_by_path:
                return get_exports(parsed_by_path[target_path]).exported_classes.get(member_name)
        return None

    # 1. Same-file class declaration
    for local_cls in pf.classes:
        if local_cls.kind == "class" and local_cls.name == expr:
            return local_cls

    # 2. Resolved import (relative, tsconfig alias, or workspace package)
    for imp in pf.imports:
        if imp.is_type_only or imp.is_reexport:
            continue
        for orig in imp.imported_names:
            if imp.aliases.get(orig, orig) != expr:
                continue
            target_path = resolver.resolve(imp, pf)
            if not target_path or target_path not in parsed_by_path:
                return None
            target_pf = parsed_by_path[target_path]
            target_exp = get_exports(target_pf)
            if orig in target_exp.exported_classes:
                return target_exp.exported_classes[orig]
            return _find_default_exported_class(target_pf)

    return None


def _find_do_class_qnames(
    non_test_files: list[ParsedFile],
    parsed_by_path: dict[str, ParsedFile],
    resolver: _ModuleResolver,
) -> set[str]:
    """Identify every concrete or abstract class that directly or transitively subclasses DurableObject.

    Transitive base resolution follows same-file declarations and resolved imports only
    (never repo-wide short-name matching).
    """
    all_classes: dict[str, tuple[ParsedClass, ParsedFile]] = {}
    for pf in non_test_files:
        for cls in pf.classes:
            if cls.kind == "class":
                all_classes[cls.qualified_name] = (cls, pf)

    do_qnames: set[str] = set()
    # Pass 1: direct DurableObject base / interface or classic DurableObjectState constructor.
    for qname, (cls, pf) in all_classes.items():
        if _direct_do_base_match(cls, pf) or _has_do_state_constructor(cls):
            do_qnames.add(qname)

    # Pass 2: transitive inheritance scoped to same-file declarations and resolved imports.
    exports_cache: dict[str, _ExportResolution] = {}
    changed = True
    while changed:
        changed = False
        for qname, (cls, pf) in all_classes.items():
            if qname in do_qnames or not cls.bases:
                continue
            for raw_base in cls.bases:
                parent_cls = _resolve_base_class(raw_base, pf, parsed_by_path, resolver, exports_cache)
                if parent_cls is not None and parent_cls.qualified_name in do_qnames:
                    do_qnames.add(qname)
                    changed = True
                    break

    return do_qnames


# ------------------------------------------------------------------
# Script-name helpers & main reconciliation entrypoint
# ------------------------------------------------------------------


def _self_script_names(cfg: ParsedWorkerConfig, env: str = "") -> set[str]:
    """All Cloudflare Worker script names belonging to *cfg* (top-level plus ``[env.<name>]``)."""
    names: set[str] = set()
    if cfg.name:
        names.add(cfg.name)
    for e in cfg.environments:
        if cfg.name:
            names.add(f"{cfg.name}-{e}")
        env_script = cfg.env_names.get(e, "")
        if env_script:
            names.add(env_script)
    if env:
        if cfg.name:
            names.add(f"{cfg.name}-{env}")
        env_script = cfg.env_names.get(env, "")
        if env_script:
            names.add(env_script)
    return names


def _env_target_script_names(cfg: ParsedWorkerConfig, env_name: str, *, single_top_level: bool) -> set[str]:
    """Script names under which external Workers may bind ``(cfg, env_name)``."""
    if env_name == "":
        if single_top_level:
            return _self_script_names(cfg)
        return {cfg.name} if cfg.name else set()
    names: set[str] = set()
    if cfg.name:
        names.add(f"{cfg.name}-{env_name}")
    env_script = cfg.env_names.get(env_name, "")
    if env_script:
        names.add(env_script)
    return names


def _split_do_resource(resource: str, cfg: ParsedWorkerConfig, env: str = "") -> tuple[str, str, bool]:
    """Split a ``durable_objects`` ``Binding.resource`` into ``(script_name, class_name, is_external)``."""
    raw = resource.strip()
    if not raw:
        return "", "", False
    if ":" in raw:
        script_name, class_name = raw.split(":", 1)
        script_name, class_name = script_name.strip(), class_name.strip()
        is_external = bool(script_name and script_name not in _self_script_names(cfg, env))
        return script_name, class_name, is_external
    return "", raw, False


def _do_node_id(config_file_path: str, env_name: str, key: str) -> str:
    if env_name:
        return f"durable_object::{config_file_path}::{env_name}::{key}"
    return f"durable_object::{config_file_path}::{key}"


def reconcile_worker_durable_objects(
    reconciled_configs: list[ReconciledWorkerConfig],
    parsed_files: list[ParsedFile],
    *,
    repo_path: str | Path | None = None,
    import_resolver: Callable[[ParsedImport, ParsedFile], str | None] | None = None,
) -> list[ReconciledWorkerDurableObjects]:
    """Reconcile Durable Object classes and ``[[migrations]]`` for every ``WorkerConfig``."""
    if not reconciled_configs:
        return []

    non_test_files = [pf for pf in parsed_files if not pf.is_test_file]
    parsed_by_path: dict[str, ParsedFile] = {normalize_path(pf.path): pf for pf in non_test_files}
    available_paths = set(parsed_by_path.keys())
    resolver = _ModuleResolver(parsed_by_path, import_resolver=import_resolver, repo_path=repo_path)
    do_qnames = _find_do_class_qnames(non_test_files, parsed_by_path, resolver)

    scopes = [item.config.scope for item in reconciled_configs]
    files_by_scope: dict[str, list[ParsedFile]] = {}
    for pf in non_test_files:
        owner = resolve_worker_scope(pf.path, scopes)
        if owner is not None:
            files_by_scope.setdefault(owner, []).append(pf)

    # Pre-pass: collect cross-Worker external DO bindings across all configs so a DO-host
    # Worker bound only by another Worker (`script_name = "<host>"`) is recognized as bound.
    external_callers: dict[tuple[str, str], set[str]] = {}
    for caller_item in reconciled_configs:
        caller_cfg = caller_item.config
        if caller_cfg.parse_error:
            continue
        for b in caller_item.bindings:
            if not b.in_wrangler or b.kind != "durable_objects":
                continue
            script_name, cls_name, is_external = _split_do_resource(b.resource, caller_cfg, b.env)
            if is_external and script_name and cls_name:
                env_script_name = caller_cfg.env_names.get(b.env, "") if b.env else ""
                caller_label = env_script_name or caller_cfg.name or caller_cfg.scope
                external_callers.setdefault((script_name, cls_name), set()).add(caller_label)

    bundles: list[ReconciledWorkerDurableObjects] = []

    for item in reconciled_configs:
        cfg = item.config
        wc_id = item.worker_config_id
        if cfg.parse_error:
            bundles.append(ReconciledWorkerDurableObjects(worker_config_id=wc_id))
            continue

        # 1. Convert parsed [[migrations]] entries into FalkorDB-safe ReconciledDOMigration nodes.
        reconciled_migs: list[ReconciledDOMigration] = []
        migs_by_env: dict[str, list[ParsedDOMigration]] = {}
        for m in cfg.migrations:
            migs_by_env.setdefault(m.env, []).append(m)
            env_part = f"::{m.env}" if m.env else ""
            mig_id = f"do_migration::{cfg.file_path}{env_part}::{m.order}:{m.tag}"
            reconciled_migs.append(
                ReconciledDOMigration(
                    id=mig_id,
                    tag=m.tag,
                    order=m.order,
                    scope=cfg.scope,
                    config_file_path=cfg.file_path,
                    env=m.env,
                    new_classes=list(m.new_classes),
                    new_sqlite_classes=list(m.new_sqlite_classes),
                    renamed_classes=[f"{src}->{dst}" for src, dst in m.renamed_classes],
                    deleted_classes=list(m.deleted_classes),
                    transferred_classes=[
                        f"{fscript}:{src}->{dst}" if fscript else f"{src}->{dst}"
                        for fscript, src, dst in m.transferred_classes
                    ],
                )
            )

        top_level_migs = migs_by_env.get("", [])
        migration_tags = (
            [m.tag for m in top_level_migs if m.tag]
            if top_level_migs
            else list(dict.fromkeys(m.tag for m in cfg.migrations if m.tag))
        )

        # 2. Resolve named class exports from Worker `main` (including workspace packages).
        main_exp = _ExportResolution()
        if cfg.main_path:
            resolved_main = resolve_main_file(cfg.main_path, available_paths)
            if resolved_main and resolved_main in parsed_by_path:
                main_exp = _collect_exported_classes_full(
                    parsed_by_path[resolved_main],
                    parsed_by_path,
                    resolver,
                )
        main_exported_classes = main_exp.exported_classes
        main_exported_qnames = {cls.qualified_name for cls in main_exported_classes.values()}

        # 3. Collect concrete classes inside this Worker's folder scope.
        scope_classes_by_name: dict[str, ParsedClass] = {}
        scope_do_names: set[str] = set()
        for pf in files_by_scope.get(cfg.scope, []):
            for cls in pf.classes:
                if cls.kind != "class":
                    continue
                existing = scope_classes_by_name.get(cls.name)
                if (
                    existing is None
                    or (cls.qualified_name in do_qnames and existing.qualified_name not in do_qnames)
                    or (existing.qualified_name not in do_qnames and cls.is_exported and not existing.is_exported)
                ):
                    scope_classes_by_name[cls.name] = cls
                # Auto-discover concrete (non-abstract) classes extending DurableObject
                # unless already exported from `main` under an alias (e.g. `export { Impl as TaskRoom }`).
                if (
                    not cls.is_abstract
                    and cls.qualified_name in do_qnames
                    and cls.qualified_name not in main_exported_qnames
                ):
                    scope_do_names.add(cls.name)

        main_do_names: set[str] = {
            exported_name
            for exported_name, cls in main_exported_classes.items()
            if not cls.is_abstract and cls.qualified_name in do_qnames
        }

        # 4. Group `[durable_objects]` bindings by `b.env`.
        bindings_by_env: dict[str, list[ReconciledBinding]] = {}
        for b in item.bindings:
            if b.in_wrangler and b.kind == "durable_objects":
                bindings_by_env.setdefault(b.env, []).append(b)

        # 5. Determine environments to evaluate independently (never merge named envs together).
        named_do_envs = sorted({e for e in (set(migs_by_env) | set(bindings_by_env)) if e})
        include_top_level = ("" in migs_by_env) or ("" in bindings_by_env) or (not named_do_envs)
        eval_envs = ([""] if include_top_level else []) + named_do_envs
        single_top_level = eval_envs == [""]

        reconciled_dos: list[ReconciledDurableObject] = []

        for env_name in eval_envs:
            # Replay per env: env-specific migrations if declared, else top-level migrations.
            # Top-level ("") NEVER pulls in named-env migrations.
            timeline_migs = top_level_migs if env_name == "" else (migs_by_env.get(env_name) or top_level_migs)
            migration_states, _ = replay_do_migrations(timeline_migs)

            local_bindings: dict[str, list[tuple[str, str]]] = {}
            external_bindings: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for b in bindings_by_env.get(env_name, []):
                script_name, cls_name, is_external = _split_do_resource(b.resource, cfg, env_name)
                if not cls_name:
                    continue
                if is_external:
                    external_bindings.setdefault((script_name, cls_name), []).append((b.name, b.id))
                else:
                    local_bindings.setdefault(cls_name, []).append((b.name, b.id))

            target_scripts = _env_target_script_names(cfg, env_name, single_top_level=single_top_level)
            local_universe = set(local_bindings) | set(migration_states) | main_do_names | scope_do_names

            for cls_name in sorted(local_universe):
                b_entries = local_bindings.get(cls_name, [])
                b_names = sorted({name for name, _ in b_entries})
                b_ids = sorted({bid for _, bid in b_entries})
                bound_by = sorted(
                    {caller for s in target_scripts for caller in external_callers.get((s, cls_name), ())}
                )

                main_cls = main_exported_classes.get(cls_name)
                scope_cls = scope_classes_by_name.get(cls_name)
                resolved_cls = main_cls or scope_cls
                exported_from_main = main_cls is not None
                in_code = resolved_cls is not None
                export_unresolved = not exported_from_main and (
                    cls_name in main_exp.unresolved_named_exports or (not in_code and main_exp.has_unresolved_wildcard)
                )

                mig_st = migration_states.get(cls_name)
                if mig_st is not None:
                    mig_status = mig_st.status
                    storage = mig_st.storage_backend
                    intro_tag = mig_st.introduced_tag
                    latest_tag = mig_st.latest_tag
                    renamed_from = mig_st.renamed_from
                    renamed_to = mig_st.renamed_to
                else:
                    mig_status = "unmigrated"
                    storage = ""
                    intro_tag = ""
                    latest_tag = ""
                    renamed_from = ""
                    renamed_to = ""

                reconciled_dos.append(
                    ReconciledDurableObject(
                        id=_do_node_id(cfg.file_path, env_name, cls_name),
                        class_name=cls_name,
                        scope=cfg.scope,
                        config_file_path=cfg.file_path,
                        env=env_name,
                        is_external=False,
                        script_name="",
                        binding_names=b_names,
                        binding_ids=b_ids,
                        bound_by_scripts=bound_by,
                        in_code=in_code,
                        class_file_path=resolved_cls.file_path if resolved_cls else "",
                        class_qualified_name=resolved_cls.qualified_name if resolved_cls else "",
                        class_node_id=f"class::{resolved_cls.qualified_name}" if resolved_cls else "",
                        exported_from_main=exported_from_main,
                        export_unresolved=export_unresolved,
                        extends_durable_object=(resolved_cls.qualified_name in do_qnames if resolved_cls else False),
                        migration_status=mig_status,
                        storage_backend=storage,
                        introduced_tag=intro_tag,
                        latest_migration_tag=latest_tag,
                        renamed_from=renamed_from,
                        renamed_to=renamed_to,
                    )
                )

            for (script_name, cls_name), b_entries in sorted(external_bindings.items()):
                b_names = sorted({name for name, _ in b_entries})
                b_ids = sorted({bid for _, bid in b_entries})
                reconciled_dos.append(
                    ReconciledDurableObject(
                        id=_do_node_id(cfg.file_path, env_name, f"{script_name}:{cls_name}"),
                        class_name=cls_name,
                        scope=cfg.scope,
                        config_file_path=cfg.file_path,
                        env=env_name,
                        is_external=True,
                        script_name=script_name,
                        binding_names=b_names,
                        binding_ids=b_ids,
                        bound_by_scripts=[],
                        in_code=False,
                        class_file_path="",
                        class_qualified_name="",
                        class_node_id="",
                        exported_from_main=False,
                        export_unresolved=False,
                        extends_durable_object=False,
                        migration_status="external",
                        storage_backend="",
                        introduced_tag="",
                        latest_migration_tag="",
                        renamed_from="",
                        renamed_to="",
                    )
                )

        bundles.append(
            ReconciledWorkerDurableObjects(
                worker_config_id=wc_id,
                migration_tags=migration_tags,
                durable_objects=reconciled_dos,
                migrations=reconciled_migs,
            )
        )

    return bundles
