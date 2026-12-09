"""Pure parser for Cloudflare Wrangler configuration files (wrangler.toml / json / jsonc).

Extracts Worker metadata (name, main, compatibility_date, compatibility_flags, routes,
custom domains, cron triggers, queue consumers, assets, pages_build_output_dir, named
environments) and declared bindings (D1, KV, R2, Durable Objects, Queue producers,
Workers AI, Services, Assets, Rate Limiters, Hyperdrive, Vectorize, Analytics Engine,
Browser, Images, Workflows, Send Email, mTLS, Dispatch Namespaces, Version Metadata,
Secrets Store, unsafe bindings, and ``[vars]``).

Security boundary:
- NEVER stores or logs ``[vars]`` values. For each ``[vars]`` entry, records ONLY its
  name, ``has_value`` (whether a non-empty value is present), and ``looks_secret``
  (boolean shape check computed in memory and discarded immediately).
- NEVER opens or reads ``.dev.vars`` files; callers pass ``has_committed_dev_vars`` from
  filename existence alone.
"""

from __future__ import annotations

import datetime
import json
import posixpath
import re
import tomllib
from typing import Any

from gristle.models import ParsedBinding, ParsedDOMigration, ParsedWorkerConfig
from gristle.parsers.platforms import normalize_path, normalize_scope, strip_jsonc_comments
from gristle.parsers.security import _NOT_A_SECRET_RE, _SECRET_PATTERNS, _SECRET_SKIP_RE

_WRANGLER_FILENAME_RE = re.compile(r"^wrangler\.(?:toml|jsonc?)$")
_DEV_VARS_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")

# Additional provider token prefixes common in Workers configs beyond security.py.
_EXTRA_SECRET_VALUE_RE = re.compile(
    r"(?:"
    r"whsec_[A-Za-z0-9_\-]{12,}"
    r"|\bre_[A-Za-z0-9_\-]{20,}"
    r"|\bsk_(?:live|test)_[A-Za-z0-9_\-]{16,}"
    r"|\bpk_live_[A-Za-z0-9_\-]{16,}"
    r"|\bBearer\s+[A-Za-z0-9._\-]{20,}"
    r")"
)

# Var names that clearly denote a credential/secret rather than public config.
_SECRET_VAR_NAME_RE = re.compile(
    r"(?:^|_)(?:SECRET|API_?KEY|ACCESS_KEY|PRIVATE_KEY|PASSWORD|PASSWD|"
    r"AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|BEARER_TOKEN|PRIVATE_TOKEN|"
    r"CLIENT_SECRET|SIGNING_KEY|SIGNING_SECRET|WEBHOOK_SECRET|JWT_SECRET|"
    r"ENCRYPTION_KEY|MASTER_KEY|SERVICE_ROLE_KEY)(?:$|_)",
    re.IGNORECASE,
)

# Public/benign prefixes or suffixes that are NOT secrets even if they contain "KEY".
_PUBLIC_VAR_NAME_RE = re.compile(
    r"(?:^(?:PUBLIC|NEXT_PUBLIC|VITE|REACT_APP|EXPO_PUBLIC)_|"
    r"(?:^|_)PUBLISHABLE_KEY(?:$|_)|"
    r"_(?:URL|ORIGIN|HOST|HOSTNAME|ENV|ENVIRONMENT|MODE|ENABLED|FLAG|TIMEOUT|PORT|REGION|ID)$)",
    re.IGNORECASE,
)

_PLACEHOLDER_VALUE_RE = re.compile(
    r"^(?:changeme|replace[_-]?me|placeholder|dummy|todo|tbd|none|null|n/a|test|dev|local|xxx+|your[_-].*)$",
    re.IGNORECASE,
)


def is_wrangler_config_path(rel_path: str) -> bool:
    """Whether *rel_path* is a ``wrangler.toml``, ``wrangler.json``, or ``wrangler.jsonc`` file."""
    normalized = normalize_path(rel_path)
    base = normalized.rsplit("/", 1)[-1]
    return bool(_WRANGLER_FILENAME_RE.match(base))


def is_dev_vars_path(rel_path: str) -> bool:
    """Whether *rel_path* is a ``.dev.vars`` file (excluding ``.example``/``.sample``/``.template``)."""
    normalized = normalize_path(rel_path)
    base = normalized.rsplit("/", 1)[-1]
    if base == ".dev.vars":
        return True
    if base.startswith(".dev.vars."):
        return not any(base.lower().endswith(suffix) for suffix in _DEV_VARS_TEMPLATE_SUFFIXES)
    return False


def _resolve_main_path(scope: str, main: str) -> str:
    """Resolve wrangler ``main`` relative to folder *scope*, returning a clean repo-relative path."""
    cleaned = main.strip().replace("\\", "/")
    if not cleaned:
        return ""
    joined = cleaned if scope == "." else f"{scope}/{cleaned}"
    resolved = posixpath.normpath(joined)
    return "" if resolved in (".", "") else resolved.lstrip("/")


def _resolve_migrations_dir(scope: str, raw_dir: str) -> str:
    """Resolve a D1 ``migrations_dir`` (defaulting to ``migrations``) relative to *scope*.

    Rejects absolute paths and path traversals that escape the repository root.
    """
    cleaned = raw_dir.strip().replace("\\", "/") or "migrations"
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        return ""
    joined = cleaned if scope == "." else f"{scope}/{cleaned}"
    resolved = posixpath.normpath(joined)
    if resolved == ".." or resolved.startswith("../"):
        return ""
    return "." if resolved in (".", "") else resolved.lstrip("/")


def _var_has_value(value: Any) -> bool:
    """Whether a ``[vars]`` entry carries a non-empty value (without returning the value)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _var_looks_secret(name: str, value: Any) -> bool:
    """In-memory boolean check for whether a ``[vars]`` entry looks key- or secret-like.

    Never stores, returns, or logs *value*.
    """
    if not _var_has_value(value) or not isinstance(value, str):
        return False

    stripped = value.strip()
    if _PLACEHOLDER_VALUE_RE.match(stripped) or _SECRET_SKIP_RE.search(stripped):
        return False

    # 1. Provider token / private-key value prefixes (even if var name is generic).
    if _EXTRA_SECRET_VALUE_RE.search(stripped):
        return True
    for _, pattern, _ in _SECRET_PATTERNS:
        if pattern.search(stripped):
            return True

    # 2. Secret-like variable name with a non-placeholder, non-URL, unbroken string value.
    if _PUBLIC_VAR_NAME_RE.search(name):
        return False
    if not _SECRET_VAR_NAME_RE.search(name):
        return False
    if stripped.startswith(("http://", "https://")) or _NOT_A_SECRET_RE.search(stripped):
        return False
    return len(stripped) >= 8


def _str_field(obj: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, datetime.date):
            return val.isoformat()
        if isinstance(val, int) and not isinstance(val, bool):
            return str(val)
    return ""


def _collect_routes_from_table(table: dict[str, Any], routes: set[str], custom_domains: set[str]) -> None:
    """Collect route patterns and custom domains from ``route`` and ``routes`` in one wrangler table."""

    def handle_entry(entry: Any) -> None:
        if isinstance(entry, str):
            val = entry.strip()
            if val:
                routes.add(val)
            return
        if isinstance(entry, dict):
            pattern = _str_field(entry, "pattern")
            if not pattern:
                return
            if entry.get("custom_domain") is True:
                custom_domains.add(pattern)
            else:
                routes.add(pattern)

    single = table.get("route")
    if single is not None:
        handle_entry(single)

    many = table.get("routes")
    if isinstance(many, list):
        for item in many:
            handle_entry(item)


def _collect_crons_from_table(table: dict[str, Any], crons: set[str]) -> None:
    triggers = table.get("triggers")
    if not isinstance(triggers, dict):
        return
    raw_crons = triggers.get("crons")
    if isinstance(raw_crons, list):
        for item in raw_crons:
            if isinstance(item, str) and item.strip():
                crons.add(item.strip())


def _str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def _collect_migrations_from_table(
    table: dict[str, Any],
    *,
    env: str,
    migrations: list[ParsedDOMigration],
) -> None:
    """Extract ordered Durable Object ``[[migrations]]`` entries from one wrangler table."""
    raw = table.get("migrations")
    if not isinstance(raw, list):
        return
    order = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        order += 1
        tag = _str_field(item, "tag")
        new_classes = _str_list(item.get("new_classes"))
        new_sqlite_classes = _str_list(item.get("new_sqlite_classes"))
        deleted_classes = _str_list(item.get("deleted_classes"))

        renamed: list[tuple[str, str]] = []
        raw_renamed = item.get("renamed_classes")
        if isinstance(raw_renamed, list):
            for entry in raw_renamed:
                if not isinstance(entry, dict):
                    continue
                src_cls = _str_field(entry, "from")
                dst_cls = _str_field(entry, "to")
                if src_cls and dst_cls:
                    renamed.append((src_cls, dst_cls))

        transferred: list[tuple[str, str, str]] = []
        raw_transferred = item.get("transferred_classes")
        if isinstance(raw_transferred, list):
            for entry in raw_transferred:
                if not isinstance(entry, dict):
                    continue
                from_script = _str_field(entry, "from_script")
                src_cls = _str_field(entry, "from")
                dst_cls = _str_field(entry, "to")
                if src_cls and dst_cls:
                    transferred.append((from_script, src_cls, dst_cls))

        migrations.append(
            ParsedDOMigration(
                tag=tag,
                order=order,
                env=env,
                new_classes=new_classes,
                new_sqlite_classes=new_sqlite_classes,
                renamed_classes=renamed,
                deleted_classes=deleted_classes,
                transferred_classes=transferred,
            )
        )


def _collect_bindings_from_table(
    table: dict[str, Any],
    *,
    scope: str,
    file_path: str,
    env: str,
    bindings: list[ParsedBinding],
    var_names: set[str],
    queue_consumers: set[str],
) -> None:
    """Extract all Cloudflare bindings (and queue consumer names) from one wrangler table."""

    def add(
        kind: str,
        name: str,
        resource: str = "",
        *,
        has_value: bool = False,
        looks_secret: bool = False,
        migrations_dir: str = "",
        migrations_pattern: str = "",
    ) -> None:
        cleaned = name.strip()
        if not cleaned:
            return
        bindings.append(
            ParsedBinding(
                name=cleaned,
                kind=kind,
                resource=resource,
                scope=scope,
                file_path=file_path,
                env=env,
                has_value=has_value,
                looks_secret=looks_secret,
                migrations_dir=migrations_dir,
                migrations_pattern=migrations_pattern,
            )
        )

    def from_list(raw: Any, kind: str, name_keys: tuple[str, ...], resource_keys: tuple[str, ...]) -> None:
        if not isinstance(raw, list):
            return
        for item in raw:
            if isinstance(item, dict):
                add(kind, _str_field(item, *name_keys), _str_field(item, *resource_keys))

    # D1, KV, R2
    raw_d1 = table.get("d1_databases")
    if isinstance(raw_d1, list):
        for item in raw_d1:
            if isinstance(item, dict):
                add(
                    "d1",
                    _str_field(item, "binding"),
                    _str_field(item, "database_name", "database_id"),
                    migrations_dir=_resolve_migrations_dir(scope, _str_field(item, "migrations_dir")),
                    migrations_pattern=_str_field(item, "migrations_pattern"),
                )
    from_list(table.get("kv_namespaces"), "kv", ("binding",), ("id", "preview_id"))
    from_list(table.get("r2_buckets"), "r2", ("binding",), ("bucket_name", "preview_bucket_name"))

    # Durable Objects
    durable = table.get("durable_objects")
    if isinstance(durable, dict) and isinstance(durable.get("bindings"), list):
        for item in durable["bindings"]:
            if not isinstance(item, dict):
                continue
            b_name = _str_field(item, "name", "binding")
            cls_name = _str_field(item, "class_name")
            script_name = _str_field(item, "script_name")
            resource = f"{script_name}:{cls_name}" if script_name and cls_name else cls_name
            add("durable_objects", b_name, resource)

    # Queues: producers are env.<binding> bindings; consumers feed WorkerConfig.queue_consumers.
    queues = table.get("queues")
    if isinstance(queues, dict):
        from_list(queues.get("producers"), "queue", ("binding",), ("queue",))
        consumers = queues.get("consumers")
        if isinstance(consumers, list):
            for item in consumers:
                if isinstance(item, dict):
                    q_name = _str_field(item, "queue")
                    if q_name:
                        queue_consumers.add(q_name)

    # Workers AI
    ai = table.get("ai")
    if isinstance(ai, dict):
        add("workers_ai", _str_field(ai, "binding"))

    # Service bindings
    services = table.get("services")
    if isinstance(services, list):
        for item in services:
            if not isinstance(item, dict):
                continue
            b_name = _str_field(item, "binding")
            svc = _str_field(item, "service")
            ep = _str_field(item, "entrypoint")
            resource = f"{svc}:{ep}" if svc and ep else svc
            add("service", b_name, resource)

    # Assets binding (when `assets.binding` is declared)
    assets = table.get("assets")
    if isinstance(assets, dict):
        a_binding = _str_field(assets, "binding")
        if a_binding:
            add("assets", a_binding, _str_field(assets, "directory"))

    # Rate limiters (modern [[ratelimits]])
    from_list(table.get("ratelimits"), "rate_limit", ("name", "binding"), ("namespace_id",))

    # Unsafe bindings (classic [[unsafe.bindings]], including type = "ratelimit")
    unsafe = table.get("unsafe")
    if isinstance(unsafe, dict) and isinstance(unsafe.get("bindings"), list):
        for item in unsafe["bindings"]:
            if not isinstance(item, dict):
                continue
            u_name = _str_field(item, "name", "binding")
            u_type = _str_field(item, "type").lower()
            if u_type == "ratelimit":
                add("rate_limit", u_name, _str_field(item, "namespace_id"))
            else:
                add("unsafe", u_name, u_type)

    # Additional standard Cloudflare bindings
    from_list(table.get("hyperdrive"), "hyperdrive", ("binding",), ("id",))
    from_list(table.get("vectorize"), "vectorize", ("binding",), ("index_name",))
    from_list(table.get("analytics_engine_datasets"), "analytics_engine", ("binding",), ("dataset",))
    from_list(table.get("workflows"), "workflow", ("binding",), ("class_name", "name"))
    from_list(table.get("send_email"), "send_email", ("name", "binding"), ("destination_address",))
    from_list(table.get("mtls_certificates"), "mtls", ("binding",), ("certificate_id",))
    from_list(table.get("dispatch_namespaces"), "dispatch_namespace", ("binding",), ("namespace",))
    from_list(table.get("secrets_store_secrets"), "secrets_store", ("binding",), ("secret_name",))

    browser = table.get("browser")
    if isinstance(browser, dict):
        add("browser", _str_field(browser, "binding"))

    images = table.get("images")
    if isinstance(images, dict):
        add("images", _str_field(images, "binding"))

    version_meta = table.get("version_metadata")
    if isinstance(version_meta, dict):
        add("version_metadata", _str_field(version_meta, "binding"))

    # Plaintext [vars]: NEVER store values; record ONLY name, has_value, and looks_secret.
    raw_vars = table.get("vars")
    if isinstance(raw_vars, dict):
        for raw_key in sorted(raw_vars):
            key = str(raw_key).strip()
            if not key:
                continue
            val = raw_vars[raw_key]
            var_names.add(key)
            add(
                "var",
                key,
                "",
                has_value=_var_has_value(val),
                looks_secret=_var_looks_secret(key, val),
            )


def parse_wrangler_config(
    file_path: str,
    content: str,
    *,
    has_committed_dev_vars: bool = False,
) -> ParsedWorkerConfig:
    """Parse one ``wrangler.toml`` / ``wrangler.json`` / ``wrangler.jsonc`` file.

    Returns a :class:`ParsedWorkerConfig` with ``parse_error=True`` if the file cannot
    be parsed cleanly. Never stores or logs ``[vars]`` values.
    """
    normalized = normalize_path(file_path)
    idx = normalized.rfind("/")
    scope = normalize_scope("." if idx == -1 else normalized[:idx])
    is_toml = normalized.endswith(".toml")

    try:
        data = tomllib.loads(content) if is_toml else json.loads(strip_jsonc_comments(content))
    except Exception:
        return ParsedWorkerConfig(
            file_path=normalized,
            scope=scope,
            has_committed_dev_vars=has_committed_dev_vars,
            parse_error=True,
        )

    if not isinstance(data, dict):
        return ParsedWorkerConfig(
            file_path=normalized,
            scope=scope,
            has_committed_dev_vars=has_committed_dev_vars,
            parse_error=True,
        )

    name = _str_field(data, "name")
    main = _str_field(data, "main")
    main_path = _resolve_main_path(scope, main) if main else ""
    compat_date = _str_field(data, "compatibility_date")
    raw_flags = data.get("compatibility_flags")
    compat_flags = (
        [f.strip() for f in raw_flags if isinstance(f, str) and f.strip()] if isinstance(raw_flags, list) else []
    )
    pages_dir = _str_field(data, "pages_build_output_dir")

    assets = data.get("assets")
    assets_dir = _str_field(assets, "directory") if isinstance(assets, dict) else ""
    assets_binding = _str_field(assets, "binding") if isinstance(assets, dict) else ""

    routes: set[str] = set()
    custom_domains: set[str] = set()
    crons: set[str] = set()
    queue_consumers: set[str] = set()
    var_names: set[str] = set()
    bindings: list[ParsedBinding] = []
    migrations: list[ParsedDOMigration] = []

    _collect_routes_from_table(data, routes, custom_domains)
    _collect_crons_from_table(data, crons)
    _collect_migrations_from_table(data, env="", migrations=migrations)
    _collect_bindings_from_table(
        data,
        scope=scope,
        file_path=normalized,
        env="",
        bindings=bindings,
        var_names=var_names,
        queue_consumers=queue_consumers,
    )

    environments: list[str] = []
    env_names: dict[str, str] = {}
    envs = data.get("env")
    if isinstance(envs, dict):
        for raw_env_name in sorted(envs):
            env_table = envs[raw_env_name]
            if not isinstance(env_table, dict):
                continue
            env_name = str(raw_env_name).strip()
            if not env_name:
                continue
            environments.append(env_name)
            explicit_env_name = _str_field(env_table, "name")
            if explicit_env_name:
                env_names[env_name] = explicit_env_name
            elif name:
                env_names[env_name] = f"{name}-{env_name}"
            _collect_routes_from_table(env_table, routes, custom_domains)
            _collect_crons_from_table(env_table, crons)
            _collect_migrations_from_table(env_table, env=env_name, migrations=migrations)
            _collect_bindings_from_table(
                env_table,
                scope=scope,
                file_path=normalized,
                env=env_name,
                bindings=bindings,
                var_names=var_names,
                queue_consumers=queue_consumers,
            )

    # Dedupe bindings per (env, kind, name), keeping deterministic order.
    deduped: dict[tuple[str, str, str], ParsedBinding] = {}
    for b in bindings:
        deduped.setdefault((b.env, b.kind, b.name), b)
    sorted_bindings = sorted(deduped.values(), key=lambda b: (b.env, b.kind, b.name))

    return ParsedWorkerConfig(
        file_path=normalized,
        scope=scope,
        name=name,
        main=main,
        main_path=main_path,
        compatibility_date=compat_date,
        compatibility_flags=compat_flags,
        routes=sorted(routes),
        custom_domains=sorted(custom_domains),
        crons=sorted(crons),
        queue_consumers=sorted(queue_consumers),
        pages_build_output_dir=pages_dir,
        assets_directory=assets_dir,
        assets_binding=assets_binding,
        var_names=sorted(var_names),
        environments=environments,
        env_names=env_names,
        has_committed_dev_vars=has_committed_dev_vars,
        parse_error=False,
        bindings=sorted_bindings,
        migrations=migrations,
    )
