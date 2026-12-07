"""Pure Cloudflare Durable Object class and ``[[migrations]]`` reconciliation.

Matches Durable Object classes defined in production Worker code, named exports from
each Worker's ``main`` entrypoint, ``[durable_objects]`` bindings, and ordered
``[[migrations]]`` entries (``new_classes``, ``new_sqlite_classes``, ``renamed_classes``,
``deleted_classes``, ``transferred_classes``).

Generic Cloudflare Workers support only; never reads ``.env*`` or ``.dev.vars*`` and
never stores or logs secret/var values.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gristle.parsers.binding_uses import resolve_worker_scope
from gristle.parsers.platforms import normalize_path
from gristle.parsers.worker_entry_points import resolve_main_file

if TYPE_CHECKING:
    from gristle.models import ParsedClass, ParsedDOMigration, ParsedFile
    from gristle.parsers.binding_uses import ReconciledWorkerConfig

_CF_DO_IMPORT_MODULES: frozenset[str] = frozenset({"cloudflare:workers", "@cloudflare/workers-types"})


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
    """One Durable Object class reconciled across code, ``main`` exports, bindings, and migrations."""

    id: str
    class_name: str
    scope: str
    config_file_path: str
    is_external: bool = False
    script_name: str = ""
    binding_names: list[str] = field(default_factory=list)
    binding_ids: list[str] = field(default_factory=list)
    in_code: bool = False
    class_file_path: str = ""
    class_qualified_name: str = ""
    class_node_id: str = ""
    exported_from_main: bool = False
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
    """Replay ordered ``[[migrations]]`` entries and return per-class state plus sequence issues."""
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


def _strip_generic(base: str) -> str:
    cleaned = base.split("<", 1)[0].strip()
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1].strip()
    return cleaned


def _do_alias_names_in_file(pf: ParsedFile) -> set[str]:
    names = {"DurableObject"}
    for imp in pf.imports:
        if imp.module_path in _CF_DO_IMPORT_MODULES and "DurableObject" in imp.imported_names:
            names.add(imp.aliases.get("DurableObject", "DurableObject"))
    return names


def _has_do_state_constructor(cls: ParsedClass) -> bool:
    """Classic pre-base-class DO pattern: ``constructor(state: DurableObjectState, env: Env)``."""
    for method in cls.methods:
        if method.name != "constructor":
            continue
        for _pname, ptype in method.typed_parameters[:2]:
            if ptype and "DurableObjectState" in ptype:
                return True
    return False


def _find_do_class_qnames(parsed_files: list[ParsedFile]) -> set[str]:
    """Identify every concrete or abstract class that directly or transitively subclasses DurableObject."""
    # Map class qualified_name -> (ParsedClass, ParsedFile) and short name -> list of qualified_names
    all_classes: dict[str, tuple[ParsedClass, ParsedFile]] = {}
    by_name: dict[str, list[str]] = {}
    for pf in parsed_files:
        if pf.is_test_file:
            continue
        for cls in pf.classes:
            if cls.kind != "class":
                continue
            all_classes[cls.qualified_name] = (cls, pf)
            by_name.setdefault(cls.name, []).append(cls.qualified_name)

    do_qnames: set[str] = set()
    # Pass 1: direct DurableObject base / interface or classic DurableObjectState constructor.
    for qname, (cls, pf) in all_classes.items():
        allowed_bases = _do_alias_names_in_file(pf)
        stripped_bases = {_strip_generic(b) for b in cls.bases}
        if stripped_bases & allowed_bases or _has_do_state_constructor(cls):
            do_qnames.add(qname)

    # Pass 2: transitive local inheritance (e.g. `abstract class BaseDO extends DurableObject`,
    # `class TaskRoom extends BaseDO`).
    changed = True
    while changed:
        changed = False
        do_short_names = {all_classes[q][0].name for q in do_qnames}
        for qname, (cls, _pf) in all_classes.items():
            if qname in do_qnames:
                continue
            stripped_bases = {_strip_generic(b) for b in cls.bases}
            if stripped_bases & do_short_names:
                do_qnames.add(qname)
                changed = True

    return do_qnames


def _resolve_relative_module(from_file: str, module_path: str, available_paths: set[str]) -> str | None:
    if not module_path.startswith("."):
        return None
    norm_from = normalize_path(from_file)
    base_dir = norm_from.rsplit("/", 1)[0] if "/" in norm_from else ""
    joined = posixpath.normpath(f"{base_dir}/{module_path}" if base_dir else module_path).lstrip("/")
    return resolve_main_file(joined, available_paths)


def _find_default_exported_class(pf: ParsedFile) -> ParsedClass | None:
    concrete = [c for c in pf.classes if c.kind == "class" and c.is_exported]
    if len(concrete) == 1:
        return concrete[0]
    return None


def _collect_exported_classes(
    pf: ParsedFile,
    parsed_by_path: dict[str, ParsedFile],
    available_paths: set[str],
    visited: frozenset[str] = frozenset(),
    depth: int = 0,
) -> dict[str, ParsedClass]:
    """Return ``{exported_class_name: ParsedClass}`` for all runtime classes exported by *pf*."""
    norm_path = normalize_path(pf.path)
    if depth > 5 or norm_path in visited:
        return {}
    next_visited = visited | {norm_path}

    out: dict[str, ParsedClass] = {}
    local_classes: dict[str, ParsedClass] = {c.name: c for c in pf.classes if c.kind == "class"}

    # 1. Direct `export class Foo` declarations.
    for cls in pf.classes:
        if cls.kind == "class" and cls.is_exported:
            out[cls.name] = cls

    # 2. Local export clauses without `from`: `export { Foo }` or `export { Impl as Foo }`.
    for exported_name, local_name in pf.local_exports.items():
        if local_name in local_classes:
            out[exported_name] = local_classes[local_name]
            continue
        # Handle `import { Impl } from './do.js'; export { Impl as Foo };`
        for imp in pf.imports:
            if imp.is_type_only or imp.is_reexport or not imp.is_relative:
                continue
            target_path = _resolve_relative_module(pf.path, imp.module_path, available_paths)
            if not target_path or target_path not in parsed_by_path:
                continue
            target_pf = parsed_by_path[target_path]
            for orig in imp.imported_names:
                bound_local = imp.aliases.get(orig, orig)
                if bound_local != local_name:
                    continue
                target_exports = _collect_exported_classes(
                    target_pf, parsed_by_path, available_paths, next_visited, depth + 1
                )
                if orig in target_exports:
                    out[exported_name] = target_exports[orig]
                else:
                    default_cls = _find_default_exported_class(target_pf)
                    if default_cls is not None:
                        out[exported_name] = default_cls
                break

    # 3. Relative runtime re-exports (`export { Foo } from './do'`, `export * from './do'`).
    for imp in pf.imports:
        if not imp.is_reexport or imp.is_type_only or not imp.is_relative:
            continue
        target_path = _resolve_relative_module(pf.path, imp.module_path, available_paths)
        if not target_path or target_path not in parsed_by_path:
            continue
        target_pf = parsed_by_path[target_path]
        target_exports = _collect_exported_classes(target_pf, parsed_by_path, available_paths, next_visited, depth + 1)

        if imp.is_wildcard:
            for name, cls in target_exports.items():
                out.setdefault(name, cls)
        else:
            for orig in imp.imported_names:
                exported_as = imp.aliases.get(orig, orig)
                if orig == "default":
                    default_cls = _find_default_exported_class(target_pf)
                    if default_cls is not None:
                        out[exported_as] = default_cls
                elif orig in target_exports:
                    out[exported_as] = target_exports[orig]

    return out


def _split_do_resource(resource: str, worker_name: str) -> tuple[str, str, bool]:
    """Split a ``durable_objects`` ``Binding.resource`` into ``(script_name, class_name, is_external)``."""
    raw = resource.strip()
    if not raw:
        return "", "", False
    if ":" in raw:
        script_name, class_name = raw.split(":", 1)
        script_name, class_name = script_name.strip(), class_name.strip()
        is_external = bool(script_name and script_name != worker_name)
        return script_name, class_name, is_external
    return "", raw, False


def reconcile_worker_durable_objects(
    reconciled_configs: list[ReconciledWorkerConfig],
    parsed_files: list[ParsedFile],
) -> list[ReconciledWorkerDurableObjects]:
    """Reconcile Durable Object classes and ``[[migrations]]`` for every ``WorkerConfig``."""
    if not reconciled_configs:
        return []

    non_test_files = [pf for pf in parsed_files if not pf.is_test_file]
    parsed_by_path: dict[str, ParsedFile] = {normalize_path(pf.path): pf for pf in non_test_files}
    available_paths = set(parsed_by_path.keys())
    do_qnames = _find_do_class_qnames(non_test_files)

    scopes = [item.config.scope for item in reconciled_configs]
    files_by_scope: dict[str, list[ParsedFile]] = {}
    for pf in non_test_files:
        owner = resolve_worker_scope(pf.path, scopes)
        if owner is not None:
            files_by_scope.setdefault(owner, []).append(pf)

    bundles: list[ReconciledWorkerDurableObjects] = []

    for item in reconciled_configs:
        cfg = item.config
        wc_id = item.worker_config_id
        if cfg.parse_error:
            bundles.append(ReconciledWorkerDurableObjects(worker_config_id=wc_id))
            continue

        # 1. Convert parsed [[migrations]] entries into FalkorDB-safe ReconciledDOMigration nodes.
        reconciled_migs: list[ReconciledDOMigration] = []
        for m in cfg.migrations:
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

        top_level_migs = [m for m in cfg.migrations if not m.env]
        timeline_migs = top_level_migs if top_level_migs else list(cfg.migrations)
        migration_states, _ = replay_do_migrations(timeline_migs)
        migration_tags = [m.tag for m in timeline_migs if m.tag]

        # 2. Resolve named class exports from Worker `main`.
        main_exported_classes: dict[str, ParsedClass] = {}
        if cfg.main_path:
            resolved_main = resolve_main_file(cfg.main_path, available_paths)
            if resolved_main and resolved_main in parsed_by_path:
                main_exported_classes = _collect_exported_classes(
                    parsed_by_path[resolved_main],
                    parsed_by_path,
                    available_paths,
                )

        # 3. Collect concrete classes inside this Worker's folder scope.
        main_exported_qnames = {cls.qualified_name for cls in main_exported_classes.values()}
        scope_classes_by_name: dict[str, ParsedClass] = {}
        scope_do_names: set[str] = set()
        for pf in files_by_scope.get(cfg.scope, []):
            for cls in pf.classes:
                if cls.kind != "class":
                    continue
                # Prefer an exported or DO-inheriting class when duplicate short names exist.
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

        # Also auto-discover concrete DurableObject subclasses exported from `main`
        # (even if the class definition lives in a shared package outside cfg.scope).
        main_do_names: set[str] = {
            exported_name
            for exported_name, cls in main_exported_classes.items()
            if not cls.is_abstract and cls.qualified_name in do_qnames
        }

        # 4. Collect `[durable_objects]` bindings (local vs external script_name).
        local_bindings: dict[str, list[tuple[str, str]]] = {}  # class_name -> [(binding_name, binding_id)]
        external_bindings: dict[tuple[str, str], list[tuple[str, str]]] = {}  # (script_name, class_name) -> [...]
        for b in item.bindings:
            if not b.in_wrangler or b.kind != "durable_objects":
                continue
            script_name, cls_name, is_external = _split_do_resource(b.resource, cfg.name)
            if not cls_name:
                continue
            if is_external:
                external_bindings.setdefault((script_name, cls_name), []).append((b.name, b.id))
            else:
                local_bindings.setdefault(cls_name, []).append((b.name, b.id))

        # 5. Reconcile every local Durable Object class name.
        local_universe = set(local_bindings) | set(migration_states) | main_do_names | scope_do_names
        reconciled_dos: list[ReconciledDurableObject] = []

        for cls_name in sorted(local_universe):
            b_entries = local_bindings.get(cls_name, [])
            b_names = sorted({name for name, _ in b_entries})
            b_ids = sorted({bid for _, bid in b_entries})

            main_cls = main_exported_classes.get(cls_name)
            scope_cls = scope_classes_by_name.get(cls_name)
            resolved_cls = main_cls or scope_cls
            exported_from_main = main_cls is not None
            in_code = resolved_cls is not None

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
                    id=f"durable_object::{cfg.file_path}::{cls_name}",
                    class_name=cls_name,
                    scope=cfg.scope,
                    config_file_path=cfg.file_path,
                    is_external=False,
                    script_name="",
                    binding_names=b_names,
                    binding_ids=b_ids,
                    in_code=in_code,
                    class_file_path=resolved_cls.file_path if resolved_cls else "",
                    class_qualified_name=resolved_cls.qualified_name if resolved_cls else "",
                    class_node_id=f"class::{resolved_cls.qualified_name}" if resolved_cls else "",
                    exported_from_main=exported_from_main,
                    extends_durable_object=(resolved_cls.qualified_name in do_qnames if resolved_cls else False),
                    migration_status=mig_status,
                    storage_backend=storage,
                    introduced_tag=intro_tag,
                    latest_migration_tag=latest_tag,
                    renamed_from=renamed_from,
                    renamed_to=renamed_to,
                )
            )

        # 6. Reconcile external Durable Object bindings (bound via another Worker's script_name).
        for (script_name, cls_name), b_entries in sorted(external_bindings.items()):
            b_names = sorted({name for name, _ in b_entries})
            b_ids = sorted({bid for _, bid in b_entries})
            reconciled_dos.append(
                ReconciledDurableObject(
                    id=f"durable_object::{cfg.file_path}::{script_name}:{cls_name}",
                    class_name=cls_name,
                    scope=cfg.scope,
                    config_file_path=cfg.file_path,
                    is_external=True,
                    script_name=script_name,
                    binding_names=b_names,
                    binding_ids=b_ids,
                    in_code=False,
                    class_file_path="",
                    class_qualified_name="",
                    class_node_id="",
                    exported_from_main=False,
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
