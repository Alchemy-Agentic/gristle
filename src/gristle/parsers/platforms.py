"""Pure platform-facts detector: determines what a repository runs on, per folder.

Trust order (highest first):
1. Configuration files (wrangler.toml/json/jsonc, supabase/config.toml, schema.prisma,
   drizzle.config.*, next/vite/astro/svelte/nuxt/vercel/netlify/railway/fly/replit/
   firebase/deno/bun configs).
2. Project structure (supabase/migrations/*, supabase/functions/*, Lovable Supabase client).
3. Package manifests (package.json, pyproject.toml, requirements.txt, go.mod, Cargo.toml,
   Gemfile, composer.json).
4. Code imports from parsed non-test files (e.g. ``@supabase/*``).

Security boundary: never reads ``.env*`` or ``.dev.vars*`` files, and never reads, stores,
or logs ``[vars]`` values or secret values from any config file.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gristle.models import ParsedPlatform

if TYPE_CHECKING:
    from collections.abc import Callable

    from gristle.models import ParsedFile

# Canonical platform kinds — Cloudflare first, aligned with Ziggy's StackProfile kinds.
PLATFORM_KINDS: tuple[str, ...] = (
    "cloudflare_workers",
    "cloudflare_pages",
    "d1",
    "kv",
    "r2",
    "durable_objects",
    "queues",
    "workers_ai",
    "hono",
    "supabase",
    "postgres",
    "sqlite",
    "mysql",
    "mongodb",
    "redis",
    "prisma",
    "drizzle",
    "firebase",
    "nextjs",
    "react",
    "vite",
    "astro",
    "sveltekit",
    "nuxt",
    "remix",
    "express",
    "fastify",
    "nestjs",
    "fastapi",
    "flask",
    "django",
    "vercel",
    "netlify",
    "railway",
    "flyio",
    "replit",
    "node",
    "python",
    "bun",
    "deno",
    "go",
    "rust",
    "ruby",
    "php",
)

_KIND_ORDER: dict[str, int] = {kind: idx for idx, kind in enumerate(PLATFORM_KINDS)}

_SOURCE_CONFIDENCE: dict[str, float] = {
    "config": 0.95,
    "structure": 0.90,
    "package": 0.85,
    "dev_package": 0.75,
    "import": 0.75,
}

_SOURCE_LABEL: dict[str, str] = {
    "config": "config",
    "structure": "structure",
    "package": "package",
    "dev_package": "package",
    "import": "import",
}

_SOURCE_RANK: dict[str, int] = {
    "config": 4,
    "structure": 3,
    "package": 2,
    "dev_package": 1,
    "import": 1,
}

# Filenames that define a package/service root scope.
SCOPE_ROOT_FILENAMES: frozenset[str] = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "Cargo.toml",
        "Gemfile",
        "composer.json",
        "wrangler.toml",
        "wrangler.json",
        "wrangler.jsonc",
    }
)

_WRANGLER_RE = re.compile(r"^wrangler\.(?:toml|jsonc?)$")
_DRIZZLE_CONFIG_RE = re.compile(r"^drizzle\.config\.(?:js|mjs|ts|cjs)$")
_NEXT_CONFIG_RE = re.compile(r"^next\.config\.(?:js|mjs|ts|cjs)$")

_CONFIG_FILENAME_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_NEXT_CONFIG_RE, "nextjs"),
    (re.compile(r"^vite\.config\.(?:js|mjs|ts|cjs)$"), "vite"),
    (re.compile(r"^astro\.config\.(?:js|mjs|ts|cjs)$"), "astro"),
    (re.compile(r"^svelte\.config\.(?:js|mjs|ts|cjs)$"), "sveltekit"),
    (re.compile(r"^nuxt\.config\.(?:js|mjs|ts|cjs)$"), "nuxt"),
    (re.compile(r"^vercel\.json$"), "vercel"),
    (re.compile(r"^netlify\.toml$"), "netlify"),
    (re.compile(r"^railway\.(?:json|toml)$"), "railway"),
    (re.compile(r"^fly\.toml$"), "flyio"),
    (re.compile(r"^(?:\.replit|replit\.nix|\.replit\.toml)$"), "replit"),
    (re.compile(r"^(?:firebase\.json|\.firebaserc|firestore\.rules)$"), "firebase"),
    (re.compile(r"^deno\.jsonc?$"), "deno"),
    (re.compile(r"^bunfig\.toml$"), "bun"),
)

_SUPABASE_CONFIG_RE = re.compile(r"^(?:(.+)/)?supabase/config\.toml$")
_SUPABASE_FOLDER_RE = re.compile(r"^(?:(.+)/)?supabase/(?:migrations|functions)/")
_LOVABLE_SUPABASE_RE = re.compile(r"^(?:(.+)/)?src/integrations/supabase/(?:client|types)\.[cm]?[jt]sx?$")

_PRISMA_DATASOURCE_RE = re.compile(r"datasource\s+\w+\s*\{([\s\S]*?)\}")
_PRISMA_PROVIDER_RE = re.compile(r"""\bprovider\s*=\s*["']([^"']+)["']""")
_DRIZZLE_DIALECT_RE = re.compile(r"""\bdialect\s*:\s*["'`]([^"'`]+)["'`]""")
_DRIZZLE_DRIVER_RE = re.compile(r"""\bdriver\s*:\s*["'`]([^"'`]+)["'`]""")

_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")

_NPM_PACKAGE_RULES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    (
        "cloudflare_workers",
        lambda p: p in {"wrangler", "@cloudflare/workers-types", "@cloudflare/vite-plugin", "miniflare"},
    ),
    ("hono", lambda p: p == "hono" or p.startswith("@hono/")),
    ("supabase", lambda p: p.startswith("@supabase/")),
    ("prisma", lambda p: p in {"@prisma/client", "prisma"}),
    ("drizzle", lambda p: p in {"drizzle-orm", "drizzle-kit"}),
    ("postgres", lambda p: p in {"pg", "postgres", "@neondatabase/serverless", "@vercel/postgres"}),
    ("sqlite", lambda p: p in {"better-sqlite3", "sqlite3", "sql.js", "@libsql/client", "@turso/client"}),
    ("mysql", lambda p: p in {"mysql", "mysql2"}),
    ("mongodb", lambda p: p in {"mongodb", "mongoose"}),
    ("redis", lambda p: p in {"redis", "ioredis", "@upstash/redis"}),
    ("firebase", lambda p: p in {"firebase", "firebase-admin", "@firebase/app"}),
    ("nextjs", lambda p: p == "next"),
    ("react", lambda p: p in {"react", "react-dom"}),
    ("vite", lambda p: p == "vite"),
    ("astro", lambda p: p == "astro"),
    ("sveltekit", lambda p: p == "@sveltejs/kit"),
    ("nuxt", lambda p: p in {"nuxt", "nuxt3"}),
    ("remix", lambda p: p in {"@remix-run/node", "@remix-run/react", "@remix-run/cloudflare"}),
    ("express", lambda p: p == "express"),
    ("fastify", lambda p: p == "fastify"),
    ("nestjs", lambda p: p == "@nestjs/core"),
    ("vercel", lambda p: p in {"vercel", "@vercel/node", "@vercel/edge", "@vercel/analytics"}),
    ("node", lambda p: p in {"@hono/node-server", "express", "fastify", "@nestjs/core", "better-sqlite3"}),
)

# Normalized PEP 503 package name (lowercase, hyphens) -> platform kind.
_PYTHON_PACKAGE_KINDS: dict[str, str] = {
    "supabase": "supabase",
    "psycopg": "postgres",
    "psycopg2": "postgres",
    "psycopg2-binary": "postgres",
    "asyncpg": "postgres",
    "pymongo": "mongodb",
    "motor": "mongodb",
    "redis": "redis",
    "firebase-admin": "firebase",
    "fastapi": "fastapi",
    "flask": "flask",
    "django": "django",
}


def is_platform_signal_path(rel_path: str) -> bool:
    """Whether *rel_path* is a manifest, config, or structural file relevant to platform facts.

    Explicitly excludes ``.env*`` and ``.dev.vars*`` so secret files are never opened.
    """
    normalized = normalize_path(rel_path)
    base = _basename(normalized)
    if base.startswith(".env") or base.startswith(".dev.vars"):
        return False
    if base in SCOPE_ROOT_FILENAMES:
        return True
    if base == "schema.prisma" or base.endswith(".prisma"):
        return True
    if _DRIZZLE_CONFIG_RE.match(base):
        return True
    if any(pattern.match(base) for pattern, _ in _CONFIG_FILENAME_RULES):
        return True
    if _SUPABASE_CONFIG_RE.match(normalized):
        return True
    if _SUPABASE_FOLDER_RE.match(normalized):
        return True
    return bool(_LOVABLE_SUPABASE_RE.match(normalized))


def needs_file_content(rel_path: str) -> bool:
    """Whether platform detection needs to read the contents of *rel_path*."""
    normalized = normalize_path(rel_path)
    base = _basename(normalized)
    if base in {"package.json", "pyproject.toml", "requirements.txt"}:
        return True
    if _WRANGLER_RE.match(base):
        return True
    if base == "schema.prisma" or base.endswith(".prisma"):
        return True
    return bool(_DRIZZLE_CONFIG_RE.match(base))


def normalize_path(file_path: str) -> str:
    """Normalize a repo-relative path to forward slashes without leading ``./`` or ``/``."""
    cleaned = file_path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def normalize_scope(scope: str) -> str:
    """Normalize a folder scope: ``""`` or ``"."`` -> ``"."``, else trimmed relative dir."""
    cleaned = normalize_path(scope).rstrip("/")
    return "." if cleaned in ("", ".") else cleaned


def _dirname(normalized_path: str) -> str:
    idx = normalized_path.rfind("/")
    return "." if idx == -1 else normalized_path[:idx]


def _basename(normalized_path: str) -> str:
    idx = normalized_path.rfind("/")
    return normalized_path if idx == -1 else normalized_path[idx + 1 :]


def _nearest_scope(normalized_path: str, known_scopes: set[str]) -> str:
    """Return the deepest scope in *known_scopes* covering *normalized_path*, else ``"."``."""
    directory = _dirname(normalized_path)
    if directory == ".":
        return "."
    parts = directory.split("/")
    for length in range(len(parts), 0, -1):
        candidate = "/".join(parts[:length])
        if candidate in known_scopes:
            return candidate
    return "."


def strip_jsonc_comments(text: str) -> str:
    """Strip ``//`` and ``/* ... */`` comments and trailing commas from JSONC, respecting strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(n, i + 2)
            continue
        out.append(ch)
        i += 1

    no_comments = "".join(out)
    cleaned: list[str] = []
    i = 0
    m = len(no_comments)
    in_string = False
    escaped = False
    while i < m:
        ch = no_comments[i]
        if in_string:
            cleaned.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            cleaned.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < m and no_comments[j] in " \t\r\n":
                j += 1
            if j < m and no_comments[j] in "}]":
                i += 1
                continue
        cleaned.append(ch)
        i += 1
    return "".join(cleaned)


@dataclass(slots=True)
class _WranglerPlatformInfo:
    ok: bool
    is_workers: bool
    is_pages: bool
    # kind -> (config_key, sorted binding names)
    bindings: dict[str, tuple[str, set[str]]] = field(default_factory=dict)


def _add_wrangler_binding(
    bindings: dict[str, tuple[str, set[str]]],
    kind: str,
    key: str,
    name: str | None = None,
) -> None:
    if kind not in bindings:
        bindings[kind] = (key, set())
    if name and name.strip():
        bindings[kind][1].add(name.strip())


def _collect_wrangler_table_bindings(table: dict[str, Any], bindings: dict[str, tuple[str, set[str]]]) -> None:
    """Collect Cloudflare binding kinds and names from one wrangler table (root or env.<name>).

    Intentionally never inspects ``vars`` or secret values.
    """

    def from_list(raw: Any, kind: str, key: str, name_field: str = "binding") -> None:
        if not isinstance(raw, list) or not raw:
            return
        _add_wrangler_binding(bindings, kind, key)
        for item in raw:
            if isinstance(item, dict):
                val = item.get(name_field) or item.get("binding")
                if isinstance(val, str):
                    _add_wrangler_binding(bindings, kind, key, val)

    from_list(table.get("d1_databases"), "d1", "d1_databases", "binding")
    from_list(table.get("kv_namespaces"), "kv", "kv_namespaces", "binding")
    from_list(table.get("r2_buckets"), "r2", "r2_buckets", "binding")

    durable = table.get("durable_objects")
    if isinstance(durable, dict):
        from_list(durable.get("bindings"), "durable_objects", "durable_objects.bindings", "name")

    queues = table.get("queues")
    if isinstance(queues, dict):
        from_list(queues.get("producers"), "queues", "queues.producers", "binding")
        from_list(queues.get("consumers"), "queues", "queues.consumers", "queue")

    ai = table.get("ai")
    if isinstance(ai, dict):
        binding = ai.get("binding")
        _add_wrangler_binding(bindings, "workers_ai", "ai", binding if isinstance(binding, str) else None)


def _parse_wrangler_for_platforms(content: str, is_toml: bool) -> _WranglerPlatformInfo:
    try:
        data = tomllib.loads(content) if is_toml else json.loads(strip_jsonc_comments(content))
    except Exception:
        return _WranglerPlatformInfo(ok=False, is_workers=True, is_pages=False)

    if not isinstance(data, dict):
        return _WranglerPlatformInfo(ok=False, is_workers=True, is_pages=False)

    bindings: dict[str, tuple[str, set[str]]] = {}
    _collect_wrangler_table_bindings(data, bindings)

    envs = data.get("env")
    if isinstance(envs, dict):
        for env_table in envs.values():
            if isinstance(env_table, dict):
                _collect_wrangler_table_bindings(env_table, bindings)

    pages_dir = data.get("pages_build_output_dir")
    is_pages = isinstance(pages_dir, str) and bool(pages_dir.strip())
    main = data.get("main")
    has_main = isinstance(main, str) and bool(main.strip())
    is_workers = (not is_pages) or has_main or bool(bindings)
    return _WranglerPlatformInfo(ok=True, is_workers=is_workers, is_pages=is_pages, bindings=bindings)


def _parse_prisma_provider(content: str) -> str | None:
    stripped = strip_jsonc_comments(content)
    block = _PRISMA_DATASOURCE_RE.search(stripped)
    if not block:
        return None
    provider = _PRISMA_PROVIDER_RE.search(block.group(1))
    return provider.group(1).strip().lower() if provider else None


def _parse_drizzle_config(content: str) -> tuple[str | None, str | None]:
    stripped = strip_jsonc_comments(content)
    dialect_match = _DRIZZLE_DIALECT_RE.search(stripped)
    driver_match = _DRIZZLE_DRIVER_RE.search(stripped)
    dialect = dialect_match.group(1).strip().lower() if dialect_match else None
    driver = driver_match.group(1).strip().lower() if driver_match else None
    return dialect, driver


def _normalize_py_pkg(spec: str) -> str | None:
    match = _REQ_NAME_RE.match(spec.strip())
    if not match:
        return None
    return re.sub(r"[-_.]+", "-", match.group(1).lower())


def _extract_python_packages(base: str, content: str) -> list[tuple[str, bool]]:
    """Return ``(normalized_pkg_name, is_dev)`` pairs from pyproject.toml or requirements.txt."""
    pkgs: list[tuple[str, bool]] = []
    if base == "requirements.txt":
        for raw_line in content.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            name = _normalize_py_pkg(line)
            if name:
                pkgs.append((name, False))
        return pkgs

    if base == "pyproject.toml":
        try:
            data = tomllib.loads(content)
        except Exception:
            return pkgs
        project = data.get("project")
        if isinstance(project, dict):
            for spec in project.get("dependencies") or []:
                if isinstance(spec, str):
                    name = _normalize_py_pkg(spec)
                    if name:
                        pkgs.append((name, False))
            opt = project.get("optional-dependencies")
            if isinstance(opt, dict):
                for group_name, specs in opt.items():
                    is_dev = str(group_name).lower() in {"dev", "test", "tests", "lint", "typing"}
                    for spec in specs or []:
                        if isinstance(spec, str):
                            name = _normalize_py_pkg(spec)
                            if name:
                                pkgs.append((name, is_dev))
        dep_groups = data.get("dependency-groups")
        if isinstance(dep_groups, dict):
            for specs in dep_groups.values():
                for spec in specs or []:
                    if isinstance(spec, str):
                        name = _normalize_py_pkg(spec)
                        if name:
                            pkgs.append((name, True))
        poetry = (data.get("tool") or {}).get("poetry") if isinstance(data.get("tool"), dict) else None
        if isinstance(poetry, dict):
            deps = poetry.get("dependencies")
            if isinstance(deps, dict):
                for raw_name in deps:
                    if str(raw_name).lower() != "python":
                        name = _normalize_py_pkg(str(raw_name))
                        if name:
                            pkgs.append((name, False))
            groups = poetry.get("group")
            if isinstance(groups, dict):
                for group_name, grp in groups.items():
                    is_dev = str(group_name).lower() in {"dev", "test", "tests", "lint"}
                    grp_deps = grp.get("dependencies") if isinstance(grp, dict) else None
                    if isinstance(grp_deps, dict):
                        for raw_name in grp_deps:
                            name = _normalize_py_pkg(str(raw_name))
                            if name:
                                pkgs.append((name, is_dev))
    return pkgs


@dataclass(slots=True)
class _Accumulator:
    kind: str
    scope: str
    best_tier: str
    config: str
    evidences: list[tuple[int, str]] = field(default_factory=list)


def detect_platforms_from_files(
    files: dict[str, str],
    parsed_files: list[ParsedFile] | None = None,
) -> list[ParsedPlatform]:
    """Detect platform facts per folder from repo files and optional parsed source imports.

    Args:
        files: Mapping of repo-relative file path -> text content (content may be empty
            for files whose presence alone carries the signal, such as ``go.mod`` or
            ``supabase/migrations/001.sql``).
        parsed_files: Already-parsed source files whose non-test imports feed Tier 4
            import detection (e.g. ``@supabase/*``).
    """
    normalized_files: dict[str, str] = {normalize_path(p): c for p, c in files.items()}

    # Pass 1: discover enclosing package/config scopes so nested files (e.g.
    # src/prisma/schema.prisma or source imports) attach to their package root.
    known_scopes: set[str] = {"."}
    for path in normalized_files:
        base = _basename(path)
        directory = _dirname(path)
        if base in SCOPE_ROOT_FILENAMES or _DRIZZLE_CONFIG_RE.match(base) or _NEXT_CONFIG_RE.match(base):
            known_scopes.add(directory)

    acc: dict[tuple[str, str], _Accumulator] = {}

    def add(kind: str, raw_scope: str, evidence: str, tier: str, config_path: str = "") -> None:
        scope = normalize_scope(raw_scope)
        key = (kind, scope)
        rank = _SOURCE_RANK[tier]
        entry = acc.get(key)
        if entry is None:
            entry = _Accumulator(kind=kind, scope=scope, best_tier=tier, config=config_path)
            acc[key] = entry
        else:
            if rank > _SOURCE_RANK[entry.best_tier]:
                entry.best_tier = tier
            if config_path and (not entry.config or config_path < entry.config):
                entry.config = config_path
        if not any(existing == evidence for _, existing in entry.evidences):
            entry.evidences.append((rank, evidence))

    # Pass 2: walk signals in deterministic path order.
    for path in sorted(normalized_files):
        content = normalized_files[path]
        base = _basename(path)
        directory = _dirname(path)

        # Never touch secret files even if a caller passes them in.
        if base.startswith(".env") or base.startswith(".dev.vars"):
            continue

        # 1. Wrangler configuration files
        if _WRANGLER_RE.match(base):
            info = _parse_wrangler_for_platforms(content, is_toml=base.endswith(".toml"))
            if info.is_workers:
                ev = path if info.ok else f"{path} (unparsed)"
                add("cloudflare_workers", directory, ev, "config", config_path=path)
            if info.is_pages:
                add("cloudflare_pages", directory, f"{path} (pages_build_output_dir)", "config", config_path=path)
            for kind, (cfg_key, names) in sorted(info.bindings.items()):
                detail = f"{cfg_key}: {', '.join(sorted(names))}" if names else cfg_key
                add(kind, directory, f"{path} ({detail})", "config", config_path=path)
            continue

        # 2. Supabase config and structure
        supa_cfg = _SUPABASE_CONFIG_RE.match(path)
        if supa_cfg:
            add("supabase", supa_cfg.group(1) or ".", path, "config", config_path=path)
            continue
        supa_dir = _SUPABASE_FOLDER_RE.match(path)
        if supa_dir:
            add("supabase", supa_dir.group(1) or ".", path, "structure")
            continue
        lovable_supa = _LOVABLE_SUPABASE_RE.match(path)
        if lovable_supa:
            add("supabase", _nearest_scope(path, known_scopes), path, "structure")
            continue

        # 3. Prisma schema
        if base == "schema.prisma" or base.endswith(".prisma"):
            prisma_scope = _nearest_scope(path, known_scopes)
            if prisma_scope == "." and directory.endswith("/prisma"):
                candidate = directory[: -len("/prisma")]
                if candidate and candidate != "src":
                    prisma_scope = candidate
            provider = _parse_prisma_provider(content)
            ev = f'{path} (datasource.provider = "{provider}")' if provider else path
            add("prisma", prisma_scope, ev, "config", config_path=path)
            if provider in {"postgresql", "postgres", "cockroachdb"}:
                add("postgres", prisma_scope, ev, "config", config_path=path)
            elif provider == "sqlite":
                add("sqlite", prisma_scope, ev, "config", config_path=path)
            elif provider == "mysql":
                add("mysql", prisma_scope, ev, "config", config_path=path)
            elif provider == "mongodb":
                add("mongodb", prisma_scope, ev, "config", config_path=path)
            continue

        # 4. Drizzle config
        if _DRIZZLE_CONFIG_RE.match(base):
            dialect, driver = _parse_drizzle_config(content)
            parts = [p for p in (f"dialect: {dialect}" if dialect else "", f"driver: {driver}" if driver else "") if p]
            ev = f"{path} ({', '.join(parts)})" if parts else path
            add("drizzle", directory, ev, "config", config_path=path)
            if dialect in {"postgresql", "pg"}:
                add("postgres", directory, ev, "config", config_path=path)
            elif dialect in {"sqlite", "turso"} or driver in {"turso", "libsql", "better-sqlite"}:
                add("sqlite", directory, ev, "config", config_path=path)
            elif dialect == "mysql" or driver == "mysql2":
                add("mysql", directory, ev, "config", config_path=path)
            if driver in {"d1", "d1-http"}:
                add("d1", directory, ev, "config", config_path=path)
                add("sqlite", directory, ev, "config", config_path=path)
            continue

        # 5. Framework and hosting config files
        matched_cfg = False
        for pattern, kind in _CONFIG_FILENAME_RULES:
            if pattern.match(base):
                add(kind, directory, path, "config", config_path=path)
                matched_cfg = True
        if matched_cfg:
            continue

        # 6. package.json
        if base == "package.json":
            try:
                pkg_data = json.loads(content)
            except Exception:
                continue
            if not isinstance(pkg_data, dict):
                continue

            for field_name, tier, label in (
                ("dependencies", "package", "package"),
                ("peerDependencies", "package", "peerDependency"),
                ("devDependencies", "dev_package", "package"),
                ("optionalDependencies", "dev_package", "optionalDependency"),
            ):
                section = pkg_data.get(field_name)
                if not isinstance(section, dict):
                    continue
                for pkg_name in sorted(section):
                    for kind, matcher in _NPM_PACKAGE_RULES:
                        if matcher(pkg_name):
                            add(kind, directory, f"{path} ({label}: {pkg_name})", tier)

            engines = pkg_data.get("engines")
            if isinstance(engines, dict) and isinstance(engines.get("node"), str) and engines["node"].strip():
                add("node", directory, f"{path} (engines.node)", "package")
            continue

        # 7. Other language manifests
        if base in {"requirements.txt", "pyproject.toml"}:
            add("python", directory, path, "package")
            for py_pkg, is_dev in _extract_python_packages(base, content):
                py_kind = _PYTHON_PACKAGE_KINDS.get(py_pkg)
                if py_kind:
                    add(py_kind, directory, f"{path} (package: {py_pkg})", "dev_package" if is_dev else "package")
            continue
        if base == "go.mod":
            add("go", directory, path, "package")
            continue
        if base == "Cargo.toml":
            add("rust", directory, path, "package")
            continue
        if base == "Gemfile":
            add("ruby", directory, path, "package")
            continue
        if base == "composer.json":
            add("php", directory, path, "package")
            continue

    # Pass 3: non-test source imports (Tier 4)
    for pf in parsed_files or []:
        if pf.is_test_file:
            continue
        norm_pf = normalize_path(pf.path)
        for imp in pf.imports:
            mod = imp.module_path
            if mod.startswith("@supabase/"):
                scope = _nearest_scope(norm_pf, known_scopes)
                add("supabase", scope, f"{norm_pf} (import: {mod})", "import")

    platforms: list[ParsedPlatform] = []
    for entry in acc.values():
        ordered_ev = sorted(entry.evidences, key=lambda item: (-item[0], item[1]))[:6]
        platforms.append(
            ParsedPlatform(
                kind=entry.kind,
                scope=entry.scope,
                config=entry.config,
                evidence="; ".join(text for _, text in ordered_ev),
                source=_SOURCE_LABEL[entry.best_tier],
                confidence=_SOURCE_CONFIDENCE[entry.best_tier],
            )
        )

    platforms.sort(key=lambda p: (p.scope, _KIND_ORDER.get(p.kind, 999), p.kind))
    return platforms
