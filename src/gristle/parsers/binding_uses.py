"""Pure Cloudflare Worker binding-use and ``Env`` interface reconciliation.

Matches Worker binding accesses extracted by the TS/JS parser (``env.X``, ``c.env.X``,
``this.env.X``, destructuring from ``env``) and TypeScript ``Env`` / ``Bindings`` interface
declarations against per-folder ``wrangler.toml`` / ``wrangler.json`` / ``wrangler.jsonc``
declarations.

Security boundary:
- Never reads ``.env*`` or ``.dev.vars*`` files.
- Never stores or logs ``[vars]`` values or secret values — operates on binding names and
  TypeScript type annotations only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from gristle.ingestion.textio import read_text_file
from gristle.ingestion.walker import _is_gitignored, _load_gitignore
from gristle.models import ParsedEnvField, ParsedEnvInterface, ParsedWorkerConfig
from gristle.parsers.platforms import normalize_path, normalize_scope

if TYPE_CHECKING:
    from pathlib import Path

    from gristle.models import ParsedFile

# Conventional Cloudflare Worker Env interface names recognized inside a WorkerConfig scope.
_CONVENTIONAL_ENV_NAMES: frozenset[str] = frozenset(
    {
        "Env",
        "Bindings",
        "Cloudflare.Env",
        "CloudflareBindings",
        "WorkerEnv",
        "WorkerBindings",
        "CloudflareEnv",
    }
)

# Generated wrangler-types declaration filenames that may exceed max_file_size_bytes in
# walk_repo (their `declare namespace Cloudflare { interface Env }` block sits at the top).
_GENERATED_ENV_DTS_NAMES: tuple[str, ...] = (
    "worker-configuration.d.ts",
    "cloudflare-env.d.ts",
    "env.d.ts",
)
_FALLBACK_DTS_READ_BYTES = 131_072  # 128 KiB prefix is plenty for Env declarations


@dataclass(slots=True)
class ReconciledBinding:
    """A Cloudflare Worker binding reconciled across wrangler config, ``Env`` interface, and code."""

    id: str
    name: str
    kind: str  # wrangler binding kind (d1, kv, r2, ..., var) or "undeclared"
    resource: str = ""
    scope: str = "."
    file_path: str = ""
    env: str = ""
    has_value: bool = False
    looks_secret: bool = False
    in_wrangler: bool = True
    in_env_interface: bool = False
    env_type: str = ""
    env_file_path: str = ""
    used_by_count: int = 0
    migrations_dir: str = ""
    migrations_pattern: str = ""


@dataclass(slots=True)
class ReconciledWorkerConfig:
    """A ``ParsedWorkerConfig`` paired with its reconciled bindings and ``USES_BINDING`` edges."""

    config: ParsedWorkerConfig
    worker_config_id: str
    has_env_interface: bool = False
    env_interface_files: list[str] = field(default_factory=list)
    bindings: list[ReconciledBinding] = field(default_factory=list)
    # Deduplicated, sorted (source_node_id, binding_node_id) pairs for USES_BINDING edges.
    use_edges: list[tuple[str, str]] = field(default_factory=list)


@dataclass(slots=True)
class _TypeDef:
    name: str
    file_path: str
    bases: list[str] = field(default_factory=list)
    fields: list[ParsedEnvField] = field(default_factory=list)
    bindings_alias: str = ""


def resolve_worker_scope(file_path: str, scopes: set[str] | list[str]) -> str | None:
    """Map *file_path* to its nearest enclosing ``WorkerConfig`` scope (longest prefix match)."""
    if not scopes:
        return None
    normalized = normalize_path(file_path)
    best: str | None = None
    best_len = -1
    for raw_scope in scopes:
        scope = normalize_scope(raw_scope)
        if scope == ".":
            matched = True
            score = 0
        else:
            matched = normalized == scope or normalized.startswith(scope + "/")
            score = len(scope)
        if matched and score > best_len:
            best = scope
            best_len = score
    return best


def _fallback_parse_env_dts(
    repo_path: Path,
    scope: str,
    already_parsed: set[str],
) -> tuple[list[ParsedEnvInterface], list[tuple[str, _TypeDef]]]:
    """Read only the top of large generated ``worker-configuration.d.ts`` files skipped by walk_repo."""
    from gristle.parsers.typescript import TypeScriptParser

    scope_dir = repo_path if scope == "." else repo_path / scope
    if not scope_dir.is_dir():
        return [], []

    gitignore_spec = _load_gitignore(repo_path)
    parser: TypeScriptParser | None = None
    extra_ifaces: list[ParsedEnvInterface] = []
    extra_defs: list[tuple[str, _TypeDef]] = []

    for fname in _GENERATED_ENV_DTS_NAMES:
        candidate = scope_dir / fname
        if not candidate.is_file():
            continue
        rel = fname if scope == "." else f"{scope}/{fname}"
        if rel in already_parsed or _is_gitignored(gitignore_spec, rel):
            continue
        try:
            raw = read_text_file(str(candidate))
        except OSError:
            continue
        snippet = raw[:_FALLBACK_DTS_READ_BYTES]
        if parser is None:
            parser = TypeScriptParser()
        env_ifaces, classes = parser.extract_env_interfaces_from_source(rel, snippet)
        extra_ifaces.extend(env_ifaces)
        for cls in classes:
            if cls.kind not in ("interface", "type"):
                continue
            extra_defs.append(
                (
                    cls.name,
                    _TypeDef(
                        name=cls.name,
                        file_path=cls.file_path,
                        bases=list(cls.bases),
                        fields=[
                            ParsedEnvField(
                                name=tf.name,
                                type_annotation=" ".join((tf.type_annotation or "").split())[:120],
                                is_optional=tf.is_optional,
                                file_path=tf.file_path or cls.file_path,
                                line=tf.line,
                            )
                            for tf in cls.fields
                        ],
                    ),
                )
            )
    return extra_ifaces, extra_defs


def _build_type_index(
    files: list[ParsedFile],
) -> tuple[dict[str, list[_TypeDef]], list[ParsedEnvInterface], list[str]]:
    """Index interfaces/types, env_interfaces, and env_type_refs from *files* (non-test only)."""
    index: dict[str, list[_TypeDef]] = {}
    root_ifaces: list[ParsedEnvInterface] = []
    refs: list[str] = []

    for pf in files:
        if pf.is_test_file:
            continue

        # Track names handled with richer shape in pf.env_interfaces (intersections, Hono Bindings).
        rich_names: set[str] = set()
        for ei in pf.env_interfaces:
            rich_names.add(ei.name)
            tdef = _TypeDef(
                name=ei.name,
                file_path=ei.file_path,
                bases=list(ei.bases),
                fields=list(ei.fields),
                bindings_alias=ei.bindings_alias,
            )
            index.setdefault(ei.name, []).append(tdef)
            if ei.is_env_root:
                root_ifaces.append(ei)

        for cls in pf.classes:
            if cls.kind not in ("interface", "type"):
                continue
            if cls.name in rich_names:
                continue
            fields = [
                ParsedEnvField(
                    name=tf.name,
                    type_annotation=" ".join((tf.type_annotation or "").split())[:120],
                    is_optional=tf.is_optional,
                    file_path=tf.file_path or cls.file_path,
                    line=tf.line,
                )
                for tf in cls.fields
            ]
            field_names = {f.name for f in fields}
            is_hono = "Bindings" in field_names and field_names <= {"Bindings", "Variables"}
            bindings_alias = ""
            if is_hono:
                for f in fields:
                    if f.name == "Bindings":
                        candidate = f.type_annotation.strip()
                        if candidate and "{" not in candidate and " " not in candidate:
                            bindings_alias = candidate
                        break
            index.setdefault(cls.name, []).append(
                _TypeDef(
                    name=cls.name,
                    file_path=cls.file_path,
                    bases=list(cls.bases),
                    fields=[] if is_hono else fields,
                    bindings_alias=bindings_alias,
                )
            )

        for ref in pf.env_type_refs:
            if ref not in refs:
                refs.append(ref)

    return index, root_ifaces, refs


def resolve_env_fields_for_scope(
    scope: str,
    scope_files: list[ParsedFile],
    global_type_index: dict[str, list[_TypeDef]],
    *,
    repo_path: Path | None = None,
    all_parsed_paths: set[str] | None = None,
) -> tuple[dict[str, ParsedEnvField], list[str]]:
    """Resolve all Cloudflare ``Env`` / ``Bindings`` fields declared for *scope*.

    Returns ``(fields_by_name, env_interface_files)``. Follows interface ``extends``,
    intersection types, Hono ``{ Bindings: ... }`` wrappers, explicit generic/parameter
    references, and ambient ``declare namespace Cloudflare { interface Env }`` /
    ``declare global { interface CloudflareBindings }`` blocks.
    """
    scope_index, root_ifaces, env_refs = _build_type_index(scope_files)

    if repo_path is not None:
        extra_ifaces, extra_defs = _fallback_parse_env_dts(repo_path, scope, all_parsed_paths or set())
        for ei in extra_ifaces:
            scope_index.setdefault(ei.name, []).append(
                _TypeDef(
                    name=ei.name,
                    file_path=ei.file_path,
                    bases=list(ei.bases),
                    fields=list(ei.fields),
                    bindings_alias=ei.bindings_alias,
                )
            )
            if ei.is_env_root:
                root_ifaces.append(ei)
        for name, tdef in extra_defs:
            if name not in scope_index:
                scope_index.setdefault(name, []).append(tdef)

    # Determine root type names for this scope.
    root_names: list[str] = []

    def add_root(name: str) -> None:
        if name and name not in root_names:
            root_names.append(name)

    for ei in root_ifaces:
        add_root(ei.name)
    for ref in env_refs:
        add_root(ref)
    for conv in sorted(_CONVENTIONAL_ENV_NAMES):
        if conv in scope_index:
            add_root(conv)

    if not root_names:
        return {}, []

    fields_by_name: dict[str, ParsedEnvField] = {}
    source_files: set[str] = set()
    visited: set[str] = set()

    def lookup(type_name: str) -> list[_TypeDef]:
        # Prefer declarations inside this Worker scope; fall back to repo-wide (e.g. shared BaseEnv).
        if type_name in scope_index:
            return scope_index[type_name]
        return global_type_index.get(type_name, [])

    work: list[tuple[str, str | _TypeDef]] = [("VISIT", rn) for rn in reversed(root_names)]
    while work:
        tag, item = work.pop()
        if tag == "APPLY_FIELDS":
            assert isinstance(item, _TypeDef)
            for f in item.fields:
                if f.name in ("Bindings", "Variables"):
                    continue
                # First declaration (closest to scope) wins, or fill empty type_annotation.
                existing = fields_by_name.get(f.name)
                if existing is None or (not existing.type_annotation and f.type_annotation):
                    fields_by_name[f.name] = f
            continue

        assert isinstance(item, str)
        type_name = item
        if not type_name or type_name in visited:
            continue
        visited.add(type_name)
        defs = lookup(type_name)
        if not defs:
            # Handle `Cloudflare.Env` when only `Env` exists or vice versa if explicitly referenced.
            if "." in type_name:
                short = type_name.rsplit(".", 1)[-1]
                if short in scope_index:
                    work.append(("VISIT", short))
            continue
        for tdef in reversed(defs):
            source_files.add(tdef.file_path)
            work.append(("APPLY_FIELDS", tdef))
            for base in reversed(tdef.bases):
                work.append(("VISIT", base))
            if tdef.bindings_alias:
                work.append(("VISIT", tdef.bindings_alias))

    return fields_by_name, sorted(source_files)


def reconcile_worker_bindings(
    configs: list[ParsedWorkerConfig],
    parsed_files: list[ParsedFile],
    *,
    repo_path: Path | None = None,
) -> list[ReconciledWorkerConfig]:
    """Reconcile wrangler configs, TypeScript ``Env`` interfaces, and code binding uses per scope."""
    if not configs:
        return []

    scopes = {cfg.scope for cfg in configs}
    all_parsed_paths = {normalize_path(pf.path) for pf in parsed_files}
    global_type_index, _, _ = _build_type_index(parsed_files)

    # Group non-test files and binding uses by owning WorkerConfig scope.
    files_by_scope: dict[str, list[ParsedFile]] = {s: [] for s in scopes}
    uses_by_scope: dict[str, dict[str, set[str]]] = {s: {} for s in scopes}

    for pf in parsed_files:
        if pf.is_test_file:
            continue
        owner_scope = resolve_worker_scope(pf.path, scopes)
        if owner_scope is None:
            continue
        files_by_scope[owner_scope].append(pf)

        scope_use_map = uses_by_scope[owner_scope]
        for func in pf.functions:
            if func.is_test:
                continue
            func_id = f"func::{func.qualified_name}"
            for bname in func.binding_uses:
                scope_use_map.setdefault(bname, set()).add(func_id)
        for cls in pf.classes:
            for method in cls.methods:
                if method.is_test:
                    continue
                func_id = f"func::{method.qualified_name}"
                for bname in method.binding_uses:
                    scope_use_map.setdefault(bname, set()).add(func_id)
        if pf.binding_uses:
            file_id = f"file::{pf.path}"
            for bname in pf.binding_uses:
                scope_use_map.setdefault(bname, set()).add(file_id)

    # Resolve Env interfaces once per scope.
    env_by_scope: dict[str, tuple[dict[str, ParsedEnvField], list[str]]] = {}
    for scope in sorted(scopes):
        env_by_scope[scope] = resolve_env_fields_for_scope(
            scope,
            files_by_scope[scope],
            global_type_index,
            repo_path=repo_path,
            all_parsed_paths=all_parsed_paths,
        )

    # Track which scopes already received undeclared bindings (in case a folder has two wrangler files).
    primary_scope_claimed: set[str] = set()
    declared_names_by_scope: dict[str, set[str]] = {s: set() for s in scopes}
    for cfg in configs:
        for b in cfg.bindings:
            declared_names_by_scope[cfg.scope].add(b.name)

    results: list[ReconciledWorkerConfig] = []
    for cfg in configs:
        wc_id = f"worker_config::{cfg.file_path}"
        env_fields, env_files = env_by_scope.get(cfg.scope, ({}, []))
        scope_use_map = uses_by_scope.get(cfg.scope, {})

        reconciled_bindings: list[ReconciledBinding] = []
        edge_set: set[tuple[str, str]] = set()

        for b in cfg.bindings:
            binding_id = (
                f"binding::{cfg.file_path}::{b.env}::{b.kind}::{b.name}"
                if b.env
                else f"binding::{cfg.file_path}::{b.kind}::{b.name}"
            )
            ef = env_fields.get(b.name)
            callers = sorted(scope_use_map.get(b.name, set()))
            reconciled_bindings.append(
                ReconciledBinding(
                    id=binding_id,
                    name=b.name,
                    kind=b.kind,
                    resource=b.resource,
                    scope=b.scope,
                    file_path=b.file_path,
                    env=b.env,
                    has_value=b.has_value,
                    looks_secret=b.looks_secret,
                    in_wrangler=True,
                    in_env_interface=ef is not None,
                    env_type=ef.type_annotation if ef else "",
                    env_file_path=ef.file_path if ef else "",
                    used_by_count=len(callers),
                    migrations_dir=b.migrations_dir,
                    migrations_pattern=b.migrations_pattern,
                )
            )
            for caller_id in callers:
                edge_set.add((caller_id, binding_id))

        # Add Env-only or code-only undeclared bindings once per valid (non-parse-error) Worker scope.
        if not cfg.parse_error and cfg.scope not in primary_scope_claimed:
            primary_scope_claimed.add(cfg.scope)
            declared_in_scope = declared_names_by_scope[cfg.scope]
            undeclared_names = sorted((set(env_fields) | set(scope_use_map)) - declared_in_scope)
            for uname in undeclared_names:
                binding_id = f"binding::{cfg.file_path}::undeclared::{uname}"
                ef = env_fields.get(uname)
                callers = sorted(scope_use_map.get(uname, set()))
                reconciled_bindings.append(
                    ReconciledBinding(
                        id=binding_id,
                        name=uname,
                        kind="undeclared",
                        resource="",
                        scope=cfg.scope,
                        file_path=cfg.file_path,
                        env="",
                        has_value=False,
                        looks_secret=False,
                        in_wrangler=False,
                        in_env_interface=ef is not None,
                        env_type=ef.type_annotation if ef else "",
                        env_file_path=ef.file_path if ef else "",
                        used_by_count=len(callers),
                    )
                )
                for caller_id in callers:
                    edge_set.add((caller_id, binding_id))

        results.append(
            ReconciledWorkerConfig(
                config=cfg,
                worker_config_id=wc_id,
                has_env_interface=bool(env_files),
                env_interface_files=env_files,
                bindings=reconciled_bindings,
                use_edges=sorted(edge_set),
            )
        )

    return results
