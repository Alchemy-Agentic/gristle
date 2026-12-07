"""Pure Cloudflare Worker secret inventory and declaration-vs-reference reconciliation.

Compares secret **names** declared across:
- TypeScript ``Env`` / ``Bindings`` interfaces (string-typed fields absent from ``wrangler.*``),
- ``.dev.vars.example`` / ``.dev.vars.sample`` / ``.dev.vars.template`` template files,
- ``[[secrets_store_secrets]]`` in ``wrangler.*``, and
- secret-like entries placed in plaintext ``wrangler.*`` ``[vars]`` (``looks_secret=True``)

against production code reads (``env.X`` / ``c.env.X`` via ``USES_BINDING`` / ``USES_SECRET``).

Security boundary:
- NEVER opens or reads ``.dev.vars`` or ``.dev.vars.<env>`` (non-template files) or ``.env*``.
- NEVER stores, returns, or logs secret values — even when parsing ``.dev.vars.example``,
  only the variable name to the left of ``=`` is extracted and everything else is discarded.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from gristle.config import settings
from gristle.ingestion.textio import read_text_file
from gristle.ingestion.walker import _is_gitignored, _load_gitignore
from gristle.parsers.platforms import normalize_path, normalize_scope
from gristle.parsers.wrangler import _DEV_VARS_TEMPLATE_SUFFIXES, _PUBLIC_VAR_NAME_RE, _SECRET_VAR_NAME_RE

if TYPE_CHECKING:
    from gristle.parsers.binding_uses import ReconciledWorkerConfig

# Left-hand side variable name in a `.dev.vars.example` line (value on RHS is never captured).
_TEMPLATE_KEY_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

# Additional secret-like token/DSN names beyond wrangler.py's _SECRET_VAR_NAME_RE.
_EXTRA_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:API_TOKEN|BOT_TOKEN|WEBHOOK_TOKEN|SESSION_SECRET|HMAC_SECRET|SENTRY_DSN)(?:$|_)",
    re.IGNORECASE,
)

# Clearly public client/non-secret prefixes excluded from Env-interface string secret inference.
_PUBLIC_ENV_PREFIX_RE = re.compile(
    r"(?:^(?:PUBLIC|NEXT_PUBLIC|VITE|REACT_APP|EXPO_PUBLIC)_|(?:^|_)PUBLISHABLE_KEY(?:$|_))",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ReconciledSecret:
    """One Cloudflare Worker secret reconciled across declaration surfaces and code references.

    Stores secret names and boolean provenance flags ONLY — never secret values.
    """

    id: str
    name: str
    scope: str
    config_file_path: str
    in_env_interface: bool = False
    env_file_path: str = ""
    in_dev_vars_template: bool = False
    dev_vars_template_path: str = ""
    in_secrets_store: bool = False
    in_wrangler_vars: bool = False
    referenced_by_count: int = 0


@dataclass(slots=True)
class ReconciledWorkerSecrets:
    """Secret reconciliation result for a single ``WorkerConfig``."""

    worker_config_id: str
    dev_vars_template_files: list[str] = field(default_factory=list)
    secrets: list[ReconciledSecret] = field(default_factory=list)
    # Deduplicated, sorted (source_node_id, worker_secret_node_id) pairs for USES_SECRET edges.
    use_edges: list[tuple[str, str]] = field(default_factory=list)


def is_dev_vars_template_path(rel_path: str) -> bool:
    """True for ``.dev.vars.example`` / ``.sample`` / ``.template`` (including per-env variants).

    Always False for real ``.dev.vars`` or ``.dev.vars.<env>`` files.
    """
    normalized = normalize_path(rel_path)
    base = normalized.rsplit("/", 1)[-1]
    if not base.startswith(".dev.vars."):
        return False
    lower = base.lower()
    return any(lower.endswith(suffix) for suffix in _DEV_VARS_TEMPLATE_SUFFIXES)


def parse_dev_vars_template_names(content: str) -> list[str]:
    """Extract ONLY variable names from a ``.dev.vars.example`` template.

    Never stores, returns, or inspects anything to the right of ``=``.
    """
    names: set[str] = set()
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _TEMPLATE_KEY_RE.match(line)
        if m:
            names.add(m.group(1))
    return sorted(names)


def collect_dev_vars_templates(repo_path: str | Path) -> dict[str, dict[str, list[str]]]:
    """Walk *repo_path* for non-gitignored ``.dev.vars.{example,sample,template}`` files.

    Never opens or reads real ``.dev.vars`` files. Returns ``{scope: {rel_path: [names]}}``.
    """
    root = Path(repo_path).resolve()
    gitignore_spec = _load_gitignore(root)
    by_scope: dict[str, dict[str, list[str]]] = {}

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
            if not is_dev_vars_template_path(rel_path):
                continue
            try:
                if os.path.getsize(abs_path) > settings.max_file_size_bytes:
                    continue
                names = parse_dev_vars_template_names(read_text_file(abs_path))
            except OSError:
                continue
            idx = rel_path.rfind("/")
            scope = normalize_scope("." if idx == -1 else rel_path[:idx])
            by_scope.setdefault(scope, {})[rel_path] = names

    return by_scope


def is_secret_var_name(name: str) -> bool:
    """Whether *name* denotes a secret/credential (excluding clearly public config names)."""
    if not name or _PUBLIC_VAR_NAME_RE.search(name):
        return False
    return bool(_SECRET_VAR_NAME_RE.search(name) or _EXTRA_SECRET_NAME_RE.search(name))


def _is_string_env_type(env_type: str) -> bool:
    """True when a TS ``Env`` property type is ``string`` (optionally nullable/optional)."""
    cleaned = env_type.strip()
    if not cleaned:
        return False
    parts = [p.strip() for p in cleaned.split("|") if p.strip() not in ("", "undefined", "null")]
    return parts == ["string"]


def reconcile_worker_secrets(
    reconciled_configs: list[ReconciledWorkerConfig],
    dev_vars_templates: dict[str, dict[str, list[str]]] | None = None,
) -> list[ReconciledWorkerSecrets]:
    """Reconcile Worker secret declarations (``Env``, ``.dev.vars.example``, Secrets Store,
    plaintext ``[vars]``) against production code references (names only, never values)."""
    if not reconciled_configs:
        return []

    templates_by_scope = dev_vars_templates or {}
    primary_scope_claimed: set[str] = set()
    results: list[ReconciledWorkerSecrets] = []

    for item in reconciled_configs:
        cfg = item.config
        wc_id = item.worker_config_id
        scope_templates = templates_by_scope.get(cfg.scope, {})
        template_files = sorted(scope_templates.keys())

        if cfg.parse_error:
            results.append(
                ReconciledWorkerSecrets(
                    worker_config_id=wc_id,
                    dev_vars_template_files=template_files,
                )
            )
            continue

        # Map binding_id -> callers from item.use_edges, then aggregate per binding name.
        callers_by_bid: dict[str, set[str]] = {}
        for src_id, bid in item.use_edges:
            callers_by_bid.setdefault(bid, set()).add(src_id)

        wrangler_resource_names: set[str] = set()
        wrangler_plain_var_names: set[str] = set()
        wrangler_secret_var_names: set[str] = set()
        secrets_store_names: set[str] = set()
        env_string_file_by_name: dict[str, str] = {}
        env_all_file_by_name: dict[str, str] = {}
        undeclared_used_names: set[str] = set()
        callers_by_name: dict[str, set[str]] = {}

        for b in item.bindings:
            callers = callers_by_bid.get(b.id, set())
            if callers:
                callers_by_name.setdefault(b.name, set()).update(callers)

            if b.in_env_interface:
                env_all_file_by_name.setdefault(b.name, b.env_file_path)
                if _is_string_env_type(b.env_type):
                    env_string_file_by_name.setdefault(b.name, b.env_file_path)

            if b.in_wrangler:
                if b.kind == "secrets_store":
                    secrets_store_names.add(b.name)
                elif b.kind == "var":
                    if b.looks_secret:
                        wrangler_secret_var_names.add(b.name)
                    else:
                        wrangler_plain_var_names.add(b.name)
                else:
                    wrangler_resource_names.add(b.name)
            elif b.used_by_count > 0:
                undeclared_used_names.add(b.name)

        # Map each template key -> first template file declaring it in this scope.
        template_file_by_name: dict[str, str] = {}
        for tpath in template_files:
            for key in scope_templates[tpath]:
                template_file_by_name.setdefault(key, tpath)

        is_primary_in_scope = cfg.scope not in primary_scope_claimed
        primary_scope_claimed.add(cfg.scope)

        secret_names: set[str] = set()
        secret_names.update(secrets_store_names)
        secret_names.update(wrangler_secret_var_names)

        if is_primary_in_scope:
            # 1. Keys listed in .dev.vars.example (excluding non-secret wrangler resources/vars).
            for tname in template_file_by_name:
                if tname in wrangler_resource_names:
                    continue
                if tname in wrangler_plain_var_names and not is_secret_var_name(tname):
                    continue
                secret_names.add(tname)

            # 2. String-typed Env interface fields absent from wrangler (runtime `wrangler secret put`).
            for ename in env_string_file_by_name:
                if ename in wrangler_resource_names or ename in wrangler_plain_var_names:
                    continue
                if _PUBLIC_ENV_PREFIX_RE.search(ename):
                    continue
                secret_names.add(ename)

            # 3. Code-only undeclared references whose name looks like a secret/credential.
            for uname in undeclared_used_names:
                if uname in wrangler_resource_names or uname in wrangler_plain_var_names:
                    continue
                if is_secret_var_name(uname):
                    secret_names.add(uname)

        secrets: list[ReconciledSecret] = []
        edge_set: set[tuple[str, str]] = set()
        for sname in sorted(secret_names):
            sid = f"worker_secret::{cfg.file_path}::{sname}"
            secret_callers = sorted(callers_by_name.get(sname, set()))
            in_env = sname in env_string_file_by_name or (
                sname in secrets_store_names and sname in env_all_file_by_name
            )
            env_fp = env_string_file_by_name.get(sname) or (
                env_all_file_by_name.get(sname, "") if sname in secrets_store_names else ""
            )
            tpath = template_file_by_name.get(sname, "")
            secrets.append(
                ReconciledSecret(
                    id=sid,
                    name=sname,
                    scope=cfg.scope,
                    config_file_path=cfg.file_path,
                    in_env_interface=in_env,
                    env_file_path=env_fp,
                    in_dev_vars_template=bool(tpath),
                    dev_vars_template_path=tpath,
                    in_secrets_store=sname in secrets_store_names,
                    in_wrangler_vars=sname in wrangler_secret_var_names or sname in wrangler_plain_var_names,
                    referenced_by_count=len(secret_callers),
                )
            )
            for caller_id in secret_callers:
                edge_set.add((caller_id, sid))

        results.append(
            ReconciledWorkerSecrets(
                worker_config_id=wc_id,
                dev_vars_template_files=template_files,
                secrets=secrets,
                use_edges=sorted(edge_set),
            )
        )

    return results
