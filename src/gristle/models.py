"""Data models for parsed code entities."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# How a CALLS edge was resolved, ranked by confidence (higher = more reliable).
# Written to the edge's `resolution` property during ingestion and surfaced by the
# query engine so consumers can weight or filter edges. Single source of truth for
# the ranking — the ingestion pipeline and the query engine both read it.
RESOLUTION_RANK: dict[str, int] = {
    "exact": 6,  # exact qualified name — always unique
    "file_scoped": 5,  # qualified within the calling file
    "typed_receiver": 5,  # obj.method() where obj's type annotation names a class
    "return_type": 5,  # make().method() where make() declares the class it returns
    "import": 4,  # name/method imported from a resolved file
    "dotted": 4,  # self/this, ClassName.method, imported-module method
    "same_file": 3,  # bare name defined in the same file
    "dispatch": 3,  # a call through a dispatch table (`handlers[kind](x)`): may reach this entry
    "method_name": 2,  # obj.method(), receiver unidentified: matched on the method name alone
    "unique_global": 2,  # only one function with that name repo-wide (weakest)
}


# Names that mark middleware as authentication. Shared by the TS/JS parser (for
# `.use()` registrations) and the pipeline (for resolving middleware across files).
AUTH_MIDDLEWARE_KEYWORDS: frozenset[str] = frozenset(
    {
        "auth",
        "login",
        "permission",
        "protect",
        "jwt",
        "token",
        "verify",
        "guard",
        "session",
        "bearer",
        "oauth",
        "apikey",
        "api_key",
        "credentials",
        "clerk",
        "passport",
        "unkey",
    }
)

# A name with one of these lets unauthenticated requests through: `auth.optional`,
# `optionalAuth`, `maybeUser`. Checked before the keywords, so it wins.
NOT_AUTH_MARKERS: tuple[str, ...] = ("optional", "maybe")

# Middleware that loads a session if the request has one and never rejects a request
# without it. Its name carries an auth keyword ("session", "passport"), but
# `app.use(session(...))` or `app.use(passport.initialize())` authenticates nothing.
# Matched on the whole name: `requireSession` and `passport.authenticate` still count.
SESSION_LOADERS: frozenset[str] = frozenset(
    {"session", "cookiesession", "expresssession", "passport.initialize", "passport.session"}
)


# "author" contains "auth" but is not about authentication (`authorMapper`, `coAuthor`);
# "authorize" / "authorization" / "unauthorized" are.
_AUTHOR_RE = re.compile(r"author(?!i[sz])")


def auth_name_verdict(name: str, keywords: frozenset[str] = AUTH_MIDDLEWARE_KEYWORDS) -> bool | None:
    """What a middleware or decorator NAME says about authentication.

    False when it is marked optional or is a session loader, True when it carries an
    auth keyword, None when the name says nothing (the caller may then look at what
    the function does).
    """
    lower = name.lower()
    if lower in SESSION_LOADERS or any(marker in lower for marker in NOT_AUTH_MARKERS):
        return False
    scrubbed = _AUTHOR_RE.sub("", lower)
    if any(keyword in scrubbed for keyword in keywords):
        return True
    return None


def mentions_auth(name: str) -> bool:
    """Whether a called function's name is about authentication: ``requireAuth``,
    ``authorize``, ``isAuthenticated``; not ``authorMapper`` or ``optionalAuth``."""
    lower = name.lower()
    if any(marker in lower for marker in NOT_AUTH_MARKERS):
        return False
    return "auth" in _AUTHOR_RE.sub("", lower)


def resolution_confidence(resolution: str | None) -> str:
    """Bucket a CALLS `resolution` label into high / medium / low.

    Gives agents a coarse "how much should I trust this edge?" signal without
    needing to know the resolution strategies. Edges ingested before the
    `resolution` property existed have no label and report ``"unknown"``.
    """
    rank = RESOLUTION_RANK.get(resolution or "", 0)
    if rank >= 5:
        return "high"
    if rank == 4:
        return "medium"
    if rank >= 2:
        return "low"
    return "unknown"


def weakest_resolution(resolutions: list[str | None]) -> str | None:
    """The least-confident label in a call path — a path is only as good as its
    weakest edge. Returns None for an empty path."""
    if not resolutions:
        return None
    return min(resolutions, key=lambda r: RESOLUTION_RANK.get(r or "", 0))


@dataclass(slots=True)
class ParsedImport:
    line: int
    module_path: str
    imported_names: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)
    is_relative: bool = False
    is_wildcard: bool = False
    is_reexport: bool = False  # `export { X } from` / `export * from`: passes names on, uses none
    is_type_only: bool = False  # `import type { X }` / every specifier `type`: erased at runtime


@dataclass(slots=True)
class StyleDrift:
    """Design-system drift found in a function's styling — values that BYPASS the design
    tokens, scoped to styling context (className arbitrary values + inline `style`). Not
    bare hex anywhere (that would catch chart palettes / SVG). See the design-token slices."""

    hardcoded_colors: list[str] = field(default_factory=list)  # #hex / rgb() / hsl() literals
    off_scale_values: list[str] = field(default_factory=list)  # arbitrary dims, e.g. "text-[10px]"
    inline_style_count: int = 0  # number of inline `style={{...}}` attributes


@dataclass(slots=True)
class ParsedFunction:
    name: str
    qualified_name: str
    file_path: str
    start_line: int
    end_line: int
    signature: str  # e.g. "def foo(a: int, b: str) -> bool"
    docstring: str | None = None
    decorators: list[str] = field(default_factory=list)
    is_async: bool = False
    is_static: bool = False
    is_classmethod: bool = False
    is_property: bool = False
    is_exported: bool = False
    is_component: bool = False  # Returns JSX (React component)
    is_test: bool = False  # test_ prefix, it()/describe()/test() etc.
    is_entry_point: bool = False  # Route handler, main(), page default export
    entry_point_reason: str | None = None  # Why it's an entry point (e.g. "route_handler", "react_component")
    is_fixture: bool = False  # pytest.fixture
    visibility: str = "public"  # public / private / protected
    return_type: str | None = None
    complexity: int = 1
    calls: list[str] = field(default_factory=list)
    # Call descriptors that include positional identifier arguments, e.g.
    # "session.query(User)" or "db.insert(chat)". Lets the schema linker see a
    # model passed as an argument (the model name is dropped from `calls`, which
    # keeps only the callee name). Consumed in-memory by SchemaExtractor.
    calls_with_args: list[str] = field(default_factory=list)
    # JSX components rendered in this function's body, e.g. ["UsersPanel", "Tabs.Trigger"].
    # De-conflated from `calls`: a `<Foo/>` is a render, not a call. Resolved to a
    # Function/Class component (never a Variable) as a RENDERS edge by the pipeline.
    renders: list[str] = field(default_factory=list)
    # Utility classes from literal `className="..."` JSX attrs (e.g. ["bg-primary",
    # "text-muted-foreground", "p-4"]) and `var(--x)` token names referenced in the body
    # (e.g. ["--primary"]). Resolved to Token nodes as USES_TOKEN edges by the pipeline;
    # only literal classNames are captured (dynamic `className={cn(...)}` is skipped).
    style_class_uses: list[str] = field(default_factory=list)
    token_var_uses: list[str] = field(default_factory=list)
    style_drift: StyleDrift = field(default_factory=StyleDrift)  # hardcoded styling bypassing tokens
    callback_refs: list[tuple[str, str]] = field(default_factory=list)  # (callee_name, context)
    parameters: list[str] = field(default_factory=list)  # Parameter names
    typed_parameters: list[tuple[str, str | None]] = field(default_factory=list)  # (name, type) pairs
    todos: list[str] = field(default_factory=list)  # TODO/FIXME/HACK comments
    security_findings: list[str] = field(default_factory=list)  # e.g. ["unsafe_call:eval", "llm_output_risk:exec"]
    raises: list[str] = field(
        default_factory=list
    )  # Exception type names raised/thrown (Python raise, JS/TS throw new)
    catches: list[str] = field(default_factory=list)  # Exception type names caught (Python except <Type>)
    has_error_handling: bool = False  # Body contains a try/except (Python) or try/catch (JS/TS)
    # Reads a request header or cookie and rejects with 401/403 in a branch: an
    # authentication check, whatever the function is called (JS/TS only).
    auth_guard: bool = False
    # Requests the auth check lets through before checking, as "METHODS PATTERN":
    # "GET,HEAD /public/info", "* /public/*", "OPTIONS *" (JS/TS only).
    auth_exemptions: list[str] = field(default_factory=list)
    # Functions a dispatch table this body indexes and calls may reach:
    # `const handlers = { a: onA }` ... `handlers[kind](x)` gives ["onA"] (JS/TS only).
    dispatch_calls: list[str] = field(default_factory=list)
    # Cloudflare Worker binding names accessed in this function (env.X / c.env.X /
    # this.env.X / destructuring from env; never process.env or import.meta.env;
    # empty in test files). Resolved to Function-[:USES_BINDING]->Binding per Worker scope.
    binding_uses: list[str] = field(default_factory=list)
    # In-memory Worker handler reliability signals (JS/TS): whether a catch block catches
    # without rethrowing/retrying/returning an error status, and whether the body invokes waitUntil().
    swallows_errors: bool = False
    uses_wait_until: bool = False


@dataclass(slots=True)
class ParsedClass:
    name: str
    qualified_name: str
    file_path: str
    start_line: int
    end_line: int
    signature: str  # e.g. "class Foo(Base, Mixin):"
    docstring: str | None = None
    decorators: list[str] = field(default_factory=list)
    is_abstract: bool = False
    is_exported: bool = False
    is_default_export: bool = False
    visibility: str = "public"
    bases: list[str] = field(default_factory=list)
    methods: list[ParsedFunction] = field(default_factory=list)
    kind: str = "class"  # class / interface / type / enum
    fields: list[ParsedTypeField] = field(default_factory=list)
    # DRF class-based view `permission_classes = (IsAuthenticated, ...)` — the
    # permission class names. Lets consumers read a CBV route's auth posture by
    # joining Route-[:HANDLES]->Class. Empty for non-DRF classes.
    permission_classes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ParsedTypeField:
    """A field/property of a type (interface field, class property, dataclass field)."""

    name: str
    type_annotation: str | None = None
    is_optional: bool = False
    default_value: str | None = None
    file_path: str = ""
    line: int = 0


@dataclass(slots=True)
class ParsedTestCase:
    """A test case block: describe/it/test (JS/TS) or TestClass/test_func (Python)."""

    name: str  # The test description or function/class name
    block_type: str  # "describe", "it", "test", "class"
    file_path: str
    start_line: int
    end_line: int
    parent_describe: str | None = None  # Enclosing describe/class name
    parametrize_count: int = 0  # Number of parametrize variants (0 = not parametrized)
    # Bare call names in a LEAF (it/test) block's callback body. describe/it callbacks
    # don't create Function nodes, so these calls are otherwise lost; the pipeline
    # resolves them to TestCase-[:TESTS_FUNCTION]->Function edges (precise inline-test
    # coverage + un-orphans test helpers). Empty for describe/class blocks.
    calls: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ParsedRoute:
    """An HTTP route/endpoint definition."""

    method: str  # GET, POST, PUT, DELETE, PATCH, ALL
    path: str  # /api/users/:id
    handler_name: str  # function name
    file_path: str
    line: int
    end_line: int = 0  # End line of handler body (for source loading)
    middleware: list[str] = field(default_factory=list)
    router: str = ""  # Router the route was registered on (lower-cased variable, or a synthetic name)
    column: int = 0  # Column of the registration, to order it against `.use()` on the same router


@dataclass(slots=True)
class ParsedRouterMount:
    """A sub-router mounted on a parent router: ``v1.route('/chat', chat)``.

    Lets the pipeline give the child's routes their full URL prefix and the auth
    the parent applied before the mount, across files."""

    parent: str  # Parent router (lower-cased variable, or a synthetic name)
    prefix: str  # Mount path, e.g. "/chat"; "/" for Express `app.use(router)`
    child: str  # Mounted identifier as written (router variable or factory function)
    child_is_call: bool  # True for ``parent.route('/x', makeRouter())``
    line: int
    column: int = 0
    # Express: middleware passed before the router in the same call,
    # `app.use('/admin', requireAuth, adminRouter)` gives ["requireAuth"].
    middleware: list[str] = field(default_factory=list)
    inline_guard: bool = False  # an inline middleware before the router is an auth check


@dataclass(slots=True)
class ParsedRouterUse:
    """Middleware registered on a router: ``v1.use('*', keyAuth)``, ``app.use(cors())``.

    Every ``.use()`` is recorded; whether it authenticates is decided in the pipeline,
    where a middleware name can be resolved to the function it refers to."""

    router: str  # Router (lower-cased variable, or a synthetic name)
    pattern: str  # Path pattern, "*" when none was given
    line: int
    column: int = 0
    middleware: list[str] = field(default_factory=list)  # names referenced by the arguments
    inline_guard: bool = False  # an inline middleware argument is an auth check


@dataclass(slots=True)
class ParsedVariable:
    """A module-level variable/constant binding that is not a function or class —
    a TS/JS ``const``/``let``/``var`` or a Python module-level assignment.

    Captures config objects, Zod/validation schemas, handler/route registries, and
    plain constants that are otherwise dropped (and unresolvable as import targets).
    """

    name: str
    qualified_name: str
    file_path: str
    start_line: int
    end_line: int
    kind: str = "const"  # const / let / var / assignment
    is_exported: bool = False
    # RHS shape hint: object / array / call / new / literal / reference / function
    value_kind: str = ""
    # A middleware built by a wrapper call whose function argument is an auth check:
    # `const mw = createMiddleware(async (c, next) => { ...401... })` (JS/TS only).
    auth_guard: bool = False
    auth_exemptions: list[str] = field(default_factory=list)  # as on ParsedFunction


@dataclass(slots=True)
class ParsedEnvVar:
    """An environment variable reference found in source or config."""

    name: str
    source_file: str  # File where it was defined/referenced
    default_value: str | None = None
    required: bool = False  # True for .env.example vars without defaults


@dataclass(slots=True)
class ParsedConfigFile:
    """Config file metadata extracted during parsing."""

    path: str
    config_type: str  # "package", "tsconfig", "dockerfile", "compose", "ci", "env_template"
    properties: dict[str, str] = field(default_factory=dict)  # config-specific properties
    env_vars: list[ParsedEnvVar] = field(default_factory=list)
    line_count: int = 0


@dataclass(slots=True)
class SecurityFinding:
    """A security issue detected during parsing."""

    category: str  # "hardcoded_secret", "sql_injection", "unsafe_call", "llm_output_risk"
    detail: str  # e.g. "eval", "cursor.execute", "AWS_ACCESS_KEY"
    line: int  # line number in source file
    severity: str = "high"  # "high", "medium", "low"


@dataclass(slots=True)
class ParsedFile:
    path: str
    language: str
    classes: list[ParsedClass] = field(default_factory=list)
    functions: list[ParsedFunction] = field(default_factory=list)
    imports: list[ParsedImport] = field(default_factory=list)
    routes: list[ParsedRoute] = field(default_factory=list)
    test_cases: list[ParsedTestCase] = field(default_factory=list)
    variables: list[ParsedVariable] = field(default_factory=list)
    module_docstring: str | None = None
    line_count: int = 0
    is_test_file: bool = False
    todos: list[str] = field(default_factory=list)  # File-level TODOs
    env_var_refs: list[str] = field(default_factory=list)  # Env var names referenced in source
    security_findings: list[SecurityFinding] = field(default_factory=list)  # File-level findings
    auth_middleware_paths: list[str] = field(default_factory=list)  # Path patterns with auth middleware
    router_mounts: list[ParsedRouterMount] = field(default_factory=list)  # parent.route(prefix, child)
    router_uses: list[ParsedRouterUse] = field(default_factory=list)  # router.use(pattern, ...middleware)
    # Export name -> router it exports ("default" for a default export)
    router_exports: dict[str, str] = field(default_factory=dict)
    react_directive: str | None = None  # "use client" or "use server" (Next.js)
    # Non-function (module-level / inline middleware / default-export handler) Worker
    # binding accesses in this file (JS/TS non-test files only).
    binding_uses: list[str] = field(default_factory=list)
    # Ambient/intersection/inline Cloudflare Env interface declarations found in this file.
    env_interfaces: list[ParsedEnvInterface] = field(default_factory=list)
    # Type names explicitly referenced as Worker Env / Hono Bindings in this file.
    env_type_refs: list[str] = field(default_factory=list)
    # Cloudflare Worker entry-point handlers exported from a wrangler `main` file.
    worker_handlers: list[ParsedWorkerHandler] = field(default_factory=list)
    # Non-type-only local export statements without `from`: `export { A, B as C }` -> {"A": "A", "C": "B"}.
    local_exports: dict[str, str] = field(default_factory=dict)
    # Cloudflare D1 queries extracted from production JS/TS AST (empty in test files).
    d1_queries: list[ParsedD1Query] = field(default_factory=list)


# ------------------------------------------------------------------
# Document models (for markdown, RST, etc.)
# ------------------------------------------------------------------


@dataclass(slots=True)
class CodeReference:
    """A reference to a code entity found in a document."""

    raw_text: str  # The text as written in the doc
    ref_type: str  # inline_code, file_path, link, code_block
    line: int
    resolved: bool = False
    resolved_to: str | None = None  # qualified_name or file path if resolved


@dataclass(slots=True)
class DocumentSection:
    """A heading-delimited section in a document."""

    heading: str
    level: int  # 1-6
    start_line: int
    end_line: int
    code_references: list[CodeReference] = field(default_factory=list)


@dataclass(slots=True)
class ParsedDocument:
    """A parsed documentation file."""

    path: str
    title: str  # First H1 heading or filename
    doc_type: str  # readme, changelog, architecture, guide, adr, other
    sections: list[DocumentSection] = field(default_factory=list)
    code_references: list[CodeReference] = field(default_factory=list)
    line_count: int = 0


@dataclass(slots=True)
class ParsedModelField:
    """A field/column in a database model."""

    name: str
    field_type: str  # Application type: "string", "number", "boolean", "Date", etc.
    db_type: str | None = None  # DB type if explicit: "uuid", "varchar(255)", "text"
    is_primary_key: bool = False
    is_nullable: bool = True  # Default to nullable; ORMs override
    is_unique: bool = False
    is_indexed: bool = False
    has_default: bool = False
    default_value: str | None = None
    is_foreign_key: bool = False
    references_model: str | None = None  # FK target model name
    references_field: str | None = None  # FK target field (usually "id")
    line: int = 0


@dataclass(slots=True)
class ParsedModelRelation:
    """A relationship between two models."""

    target_model: str  # Name of the related model
    relation_type: str  # "one-to-one" | "one-to-many" | "many-to-one" | "many-to-many"
    foreign_key_field: str | None = None  # FK field on this model (for many-to-one)
    through_model: str | None = None  # Junction table (for many-to-many)
    source_field: str | None = None  # ORM relation field name (e.g., Prisma relation field)
    orm_hint: str = ""  # How detected: "prisma_relation", "fk_inference", "decorator"


@dataclass(slots=True)
class ParsedModel:
    """A database model/table definition detected from ORM or schema DSL."""

    name: str
    qualified_name: str
    file_path: str
    line_start: int
    line_end: int
    orm: str  # "prisma" | "drizzle" | "mongoose" | "typeorm" | "sqlalchemy" | "django" | "sequelize"
    table_name: str | None = None  # Explicit table name override (null = inferred from model name)
    primary_key: str | None = None  # PK field name(s)
    is_junction: bool = False
    is_enum: bool = False  # True for enum definitions (Prisma enums, TS enums, etc.)
    docstring: str | None = None
    fields: list[ParsedModelField] = field(default_factory=list)
    relations: list[ParsedModelRelation] = field(default_factory=list)
    source_class_qualified_name: str | None = None  # For ORM class promoter: links back to Class node


@dataclass(slots=True)
class ParsedDBFunction:
    """A database stored function / RPC — a Postgres function invoked from code via
    ``supabase.rpc('name', {...})``. Declared in the Supabase generated types under
    ``public.Functions`` with typed args and a return type. Its body lives in SQL
    (not parsed), so this captures the callable signature only."""

    name: str
    qualified_name: str
    file_path: str
    line: int
    args: list[str] = field(default_factory=list)  # parameter names (e.g. ["p_user_id", "p_amount"])
    returns: str | None = None  # return type text (e.g. "boolean", "Json")
    schema: str = "public"


@dataclass(slots=True)
class ParsedSQLFunction:
    """A Postgres function parsed from a ``.sql`` migration/definition file, with the
    tables its body reads and writes. Unlike ``ParsedDBFunction`` (the callable
    signature from the generated types), this parses the FUNCTION BODY — where the
    stored procedure's actual table mutations live — so a DBFunction can be linked to
    the tables it touches (``DBFunction-[:USES_MODEL]->Model``). Names are schema-
    stripped (``public.deduct_credits`` -> ``deduct_credits``) to match DBFunction /
    Model node names."""

    name: str
    file_path: str
    line: int
    reads: set[str] = field(default_factory=set)  # bare table names read (SELECT/FROM/JOIN)
    writes: set[str] = field(default_factory=set)  # bare table names written (INSERT/UPDATE/DELETE)


@dataclass(slots=True)
class SchemaExtractionResult:
    """Result of schema extraction phase."""

    models_found: int = 0
    fields_found: int = 0
    relations_found: int = 0
    db_functions_found: int = 0
    nodes_created: int = 0
    relationships_created: int = 0


@dataclass(slots=True)
class ParsedFlag:
    """A feature-flag DEFINITION observed from one source — a client registry entry
    (``const featureFlags = { KEY: true }``) or a DB migration row (``INSERT`` /
    ``DELETE`` on a configured ``feature_flags`` table). Check SITES are NOT
    ParsedFlags; they ride the ``flag('KEY')`` call descriptor in ``calls_with_args``.
    The FlagExtractor merges per-key across sources into Flag nodes + GATES edges."""

    key: str
    source: str  # "registry" | "db"
    default: bool | None = None  # registry: the literal default; db: the seeded `enabled`
    description: str | None = None
    retired: bool = False  # db-only: the row was later DELETEd (net-removed from the table)
    file_path: str | None = None
    line: int | None = None


@dataclass(slots=True)
class FlagExtractionResult:
    """Result of feature-flag extraction phase."""

    flags_found: int = 0  # distinct Flag nodes (union of registry + db + check-only)
    gates_created: int = 0  # Flag-[:GATES]->Function edges
    orphan_checks: int = 0  # keys checked in code but defined nowhere
    nodes_created: int = 0
    relationships_created: int = 0


@dataclass(slots=True)
class ParsedToken:
    """A design-token DEFINITION observed from one source — a CSS custom property
    (``--primary: 215 75% 25%``) declared in a ``:root`` selector or a Tailwind v4
    ``@theme`` block. ``category`` is inferred from the name/value; ``references`` are
    the other tokens this value points at via ``var(--x)`` (e.g. a v4 ``@theme`` token
    ``--color-primary: hsl(var(--primary))`` references ``--primary``). Token USAGE in
    components is NOT a ParsedToken — that arrives as USES_TOKEN edges in a later slice.
    The TokenExtractor dedupes per name into Token nodes + File-[:CONTAINS]->Token."""

    name: str  # custom-property name WITHOUT the leading `--` (e.g. "primary", "color-accent")
    value: str  # the declared value, verbatim (e.g. "215 75% 25%", "hsl(var(--primary))")
    category: str  # color | spacing | typography | radius | shadow | z_index | animation | other
    source_kind: str  # "css_theme" (Tailwind v4 @theme block) | "css_root" (:root / other selector)
    references: list[str] = field(default_factory=list)  # token names it references via var()
    file_path: str | None = None
    line: int | None = None


@dataclass(slots=True)
class TokenExtractionResult:
    """Result of design-token extraction phase."""

    tokens_found: int = 0  # distinct Token nodes (deduped per name)
    uses_created: int = 0  # Function-[:USES_TOKEN]->Token edges
    nodes_created: int = 0
    relationships_created: int = 0


@dataclass(slots=True)
class ParsedPlatform:
    """A runtime, framework, database, or hosting platform fact for a folder scope.

    Extracted from configuration files first (wrangler, supabase, prisma, drizzle,
    framework configs), then project structure, then package manifests, then code
    imports. Written as ``(Repository)-[:RUNS_ON]->(Platform {kind, scope, config,
    evidence, source, confidence})``.
    """

    kind: str  # Canonical stack kind (e.g. "cloudflare_workers", "d1", "hono")
    scope: str  # Folder scope: "." for repo root, or relative dir (e.g. "apps/worker")
    config: str = ""  # Authoritative config file path if detected from config, else ""
    evidence: str = ""  # Semicolon-joined evidence (file paths, package/binding names; never secret values)
    source: str = "package"  # Highest-trust tier: "config" | "structure" | "package" | "import"
    confidence: float = 0.85


@dataclass(slots=True)
class PlatformExtractionResult:
    """Result of the platform-facts extraction phase."""

    platforms_found: int = 0  # Distinct (kind, scope) Platform nodes
    nodes_created: int = 0
    relationships_created: int = 0


@dataclass(slots=True)
class ParsedBinding:
    """A Cloudflare Worker binding declared in a wrangler config file.

    For ``kind == "var"`` (``[vars]`` entries), ``resource`` is ALWAYS ``""`` and the
    variable's value is NEVER stored or logged — only ``name``, ``has_value`` (whether a
    non-empty value is present), and ``looks_secret`` (boolean shape check computed in
    memory) are recorded.
    """

    name: str  # JS binding identifier on env.<name> / c.env.<name>
    kind: str  # d1 | kv | r2 | durable_objects | queue | workers_ai | service | assets | rate_limit | var | ...
    resource: str = ""  # External resource name/id (database_name, bucket_name, class_name, etc.); "" for var
    scope: str = "."  # Folder scope of the declaring wrangler file
    file_path: str = ""  # Repo-relative path to wrangler.toml/json/jsonc
    env: str = ""  # "" for top-level, or named environment from [env.<name>]
    has_value: bool = False  # For kind == "var": whether a non-empty value is present
    looks_secret: bool = False  # For kind == "var": True when name/value looks key- or secret-like
    migrations_dir: str = (
        ""  # For kind == "d1": repo-relative resolved migrations directory (default: <scope>/migrations)
    )
    migrations_pattern: str = ""  # For kind == "d1": raw configured migrations_pattern glob (if set)


@dataclass(slots=True)
class ParsedDOMigration:
    """One ``[[migrations]]`` entry parsed from a wrangler config file."""

    tag: str
    order: int  # 1-based position within the migrations array
    env: str = ""  # "" for top-level [[migrations]], or named env from [env.<name>]
    new_classes: list[str] = field(default_factory=list)
    new_sqlite_classes: list[str] = field(default_factory=list)
    renamed_classes: list[tuple[str, str]] = field(default_factory=list)  # (from_class, to_class)
    deleted_classes: list[str] = field(default_factory=list)
    transferred_classes: list[tuple[str, str, str]] = field(default_factory=list)  # (from_script, from_class, to_class)


@dataclass(slots=True)
class ParsedWorkerConfig:
    """Structured metadata extracted from one ``wrangler.toml`` / ``wrangler.json`` / ``wrangler.jsonc`` file.

    Never stores ``[vars]`` values or secret values; ``var_names`` holds names only.
    """

    file_path: str
    scope: str
    name: str = ""
    main: str = ""
    main_path: str = ""  # Repo-relative resolved path of `main` within `scope`
    compatibility_date: str = ""
    compatibility_flags: list[str] = field(default_factory=list)
    routes: list[str] = field(default_factory=list)
    custom_domains: list[str] = field(default_factory=list)
    crons: list[str] = field(default_factory=list)
    queue_consumers: list[str] = field(default_factory=list)
    pages_build_output_dir: str = ""
    assets_directory: str = ""
    assets_binding: str = ""
    var_names: list[str] = field(default_factory=list)
    environments: list[str] = field(default_factory=list)
    env_names: dict[str, str] = field(default_factory=dict)  # env -> deployed script name (explicit or "<name>-<env>")
    has_committed_dev_vars: bool = False
    parse_error: bool = False
    bindings: list[ParsedBinding] = field(default_factory=list)
    migrations: list[ParsedDOMigration] = field(default_factory=list)


@dataclass(slots=True)
class ParsedEnvField:
    """A binding field declared on a Cloudflare Worker Env/Bindings TypeScript interface or type."""

    name: str
    type_annotation: str = ""
    is_optional: bool = False
    file_path: str = ""
    line: int = 0


@dataclass(slots=True)
class ParsedEnvInterface:
    """A TypeScript interface/type shape relevant to Cloudflare Worker Env resolution.

    Captures ambient declarations (``declare namespace Cloudflare { interface Env }``,
    ``declare global { interface CloudflareBindings }``), intersection type aliases
    (``type Env = BaseEnv & { ... }``), and Hono ``{ Bindings: ... }`` wrappers without
    altering the core ``Class`` / ``TypeField`` graph.
    """

    name: str
    file_path: str
    line: int = 0
    bases: list[str] = field(default_factory=list)
    fields: list[ParsedEnvField] = field(default_factory=list)
    is_env_root: bool = False
    bindings_alias: str = ""


@dataclass(slots=True)
class ParsedWorkerHandler:
    """A Cloudflare Worker entry-point handler exported from a wrangler ``main`` file."""

    kind: str  # fetch | scheduled | queue | email | tail
    handler_name: str  # e.g. "scheduled", "handleQueue", "app.fetch", "MyWorker.fetch"
    handler_style: str  # inline | named_ref | router_delegate | class_method
    file_path: str
    line: int = 0
    target_qualified_name: str = ""  # Function.qualified_name when resolved locally/inline/class_method
    target_ref_name: str = ""  # Raw referenced name for cross-file resolution
    has_error_handling: bool = False
    swallows_errors: bool = False
    uses_wait_until: bool = False


@dataclass(slots=True)
class ParsedD1Query:
    """A Cloudflare D1 SQL query extracted from production JS/TS code."""

    file_path: str
    line: int
    column: int = 0
    caller_qualified_name: str = ""  # Function.qualified_name, or "" for module-level
    binding_name: str = ""  # Resolved env.<BINDING> name (e.g. "DB"), or "" if D1Database-typed param
    receiver_typed_d1: bool = False  # True when receiver was typed D1Database without an env.<NAME> root
    method: str = "prepare"  # prepare | exec
    terminal_method: str = ""  # all | first | run | raw | batch | exec | ""
    in_batch: bool = False
    sql_text: str = ""  # SQL text with dynamic interpolations replaced by ${0}, ${1}, ...
    sql_resolved: bool = True  # False when SQL text could not be statically resolved (never counted as safe)
    operation: str = "other"  # select | insert | update | delete | other
    tables_read: list[str] = field(default_factory=list)
    tables_written: list[str] = field(default_factory=list)
    interpolates: bool = False
    interpolation_kinds: list[str] = field(default_factory=list)
    interpolation_exprs: list[str] = field(default_factory=list)
    is_injectable: bool = False
    has_bind: bool = False
    bind_count: int = 0  # Exact arg count, or -1 for dynamic spread `.bind(...args)`
    placeholder_count: int = 0  # Count of `?` bind placeholders in sql_text
    has_limit: bool = False
    in_loop: bool = False


@dataclass(slots=True)
class WranglerExtractionResult:
    """Result of the wrangler config, Binding, binding-use, entry-point, secret, Durable Object, D1 table, and D1 query phase."""

    worker_configs_found: int = 0
    bindings_found: int = 0
    undeclared_bindings_found: int = 0
    binding_uses_created: int = 0
    entry_points_found: int = 0
    secrets_found: int = 0
    secret_uses_created: int = 0
    durable_objects_found: int = 0
    do_migrations_found: int = 0
    d1_tables_found: int = 0
    d1_columns_found: int = 0
    d1_queries_found: int = 0
    nodes_created: int = 0
    relationships_created: int = 0
