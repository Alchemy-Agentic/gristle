"""TypeScript/JavaScript parser using tree-sitter."""

from __future__ import annotations

import re

import tree_sitter_javascript as ts_js
import tree_sitter_typescript as ts_ts
from tree_sitter import Language, Node, Parser

from gristle.config import settings
from gristle.models import (
    AUTH_MIDDLEWARE_KEYWORDS,
    ParsedClass,
    ParsedEnvField,
    ParsedEnvInterface,
    ParsedFile,
    ParsedFunction,
    ParsedImport,
    ParsedRoute,
    ParsedRouterMount,
    ParsedRouterUse,
    ParsedTestCase,
    ParsedTypeField,
    ParsedVariable,
    StyleDrift,
    auth_name_verdict,
)
from gristle.parsers.base import LanguageParser

# Patterns for TODO/FIXME/HACK comments
_TODO_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX|BUG|WARN(?:ING)?)\b[:\s]*(.*)", re.IGNORECASE)

# A SCREAMING_SNAKE flag key, for member-read flag descriptors (featureFlags.KEY).
_FLAG_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")

# Patterns for detecting test files
# Require test[-_]/spec[-_] at a path-segment boundary (after / or start)
# to avoid false positives like "test-runner/" or "v1-specs/"
_TEST_FILE_RE = re.compile(
    r"(?:"
    r"__tests__"  # __tests__/ directory
    r"|__mocks__"  # __mocks__/ directory
    r"|\.test\."  # file.test.ts
    r"|\.spec\."  # file.spec.ts
    r"|(?:^|/)tests?/"  # test/ or tests/ directory at segment boundary
    r"|(?:^|/)specs?/"  # spec/ or specs/ directory at segment boundary
    r")",
    re.IGNORECASE,
)
# `test-foo.ts` / `spec_foo.ts` is as often a production file about tests (a coverage
# route, a test runner) as a test. A file that only matches this counts as a test
# when it also has top-level describe/it/test blocks.
_TEST_NAMED_FILE_RE = re.compile(r"(?:^|/)(?:test|spec)[-_][^/]*\.[tj]sx?$", re.IGNORECASE)
_TEST_BLOCK_FUNCTIONS = frozenset({"describe", "it", "test", "suite", "context"})

# A function that reads one of these and rejects with 401/403 is an auth check.
_CREDENTIAL_READS = (".header(", ".headers", "getheader(", ".cookie(", ".cookies", "getcookie(", "authorization")
_REJECT_STATUSES = frozenset({"401", "403"})
# A request header carries a credential when its name says so. `X-App-Id`, `Origin`,
# `Content-Type` do not; a 403 that depends only on them (an app or Origin
# allow-list) is not an authentication check. A header given by a constant rather
# than a literal counts: its name is unknown.
_CREDENTIAL_HEADER_PARTS = (
    "authorization",
    "auth",
    "cookie",
    "token",
    "key",
    "secret",
    "signature",
    "session",
    "credential",
    "password",
    "proof",
    "jwt",
    "bearer",
)
# The path a `.use()` argument stands for when it cannot be known (a function
# parameter, a loop over computed values). Never matches a route.
_UNKNOWN_PATH = "?"

# Router-building calls: `Router()`, `express()`, `express.Router()`, `new Hono()`.
_ROUTER_CONSTRUCTORS = frozenset({"hono", "openapihono", "express", "fastify", "koa", "router"})

# Test function names
_TEST_FUNC_RE = re.compile(r"^(?:test|it|describe|beforeAll|beforeEach|afterAll|afterEach|expect)$")

# Next.js app router page files
_NEXTJS_PAGE_RE = re.compile(r"(?:^|/)(?:app|pages)/.*?(?:page|route|layout|loading|error|not-found)\.[tj]sx?$")

# Route method patterns for Express/Hono/Fastify etc.
_ROUTE_METHODS = frozenset({"get", "post", "put", "delete", "patch", "all", "options", "head"})
# Conventional names for a router/app object; variables assigned from a framework
# constructor are detected per file on top of these.
_ROUTER_OBJECT_NAMES = frozenset({"app", "router", "server", "route", "api", "blueprint"})

# Supabase edge function path pattern: supabase/functions/<name>/index.ts
_SUPABASE_FUNC_RE = re.compile(r"(?:^|/)supabase/functions/([^/]+)/index\.[tj]sx?$")
# Cloudflare Worker / service entry conventions: workers|services/<name>/src/index.ts
# and apps/<name>/worker/index.ts. These are HTTP endpoints via an
# `export default { fetch }` (or a wrapper thereof).
_WORKER_ENTRY_RE = re.compile(
    r"(?:^|/)(?:workers|services)/([^/]+)/src/index\.[tj]sx?$"
    r"|(?:^|/)apps/([^/]+)/worker/index\.[tj]sx?$"
)


def _serverless_entry(file_path: str) -> tuple[str, str] | None:
    """``(route_name, http_method)`` for a serverless entry file, else None.

    The gate for all serverless handler detection — the handler idioms
    (``serve``-prefixed calls, ``export default { fetch }``, a wrapper thereof,
    ``addEventListener``) also appear in ordinary app code (a default-exported
    component, an HOC call), so they must only be recognized in these entry files.

    - Supabase edge functions (``supabase/functions/<name>/index.ts``, non-``_``)
      are invoked via POST → ``POST /<name>``.
    - Cloudflare Workers / services serve all HTTP methods via one ``fetch``
      handler → ``ALL /<name>``.
    """
    p = file_path.replace("\\", "/")
    m = _SUPABASE_FUNC_RE.search(p)
    if m:
        return None if m.group(1).startswith("_") else (m.group(1), "POST")
    m = _WORKER_ENTRY_RE.search(p)
    if m:
        return ((m.group(1) or m.group(2)), "ALL")
    return None


# Storybook story files
_STORYBOOK_RE = re.compile(r"\.stories\.[tj]sx?$")

# First quoted argument of a decorator call, e.g. Get(':id') -> ':id'
_DECORATOR_ARG_RE = re.compile(r"""\(\s*['"]([^'"]*)['"]""")

# Serverless handler export patterns (AWS Lambda convention)
_SERVERLESS_HANDLER_NAMES = frozenset({"handler"})

# Non-Cloudflare runtime env objects whose `.env` properties are runtime env vars,
# NOT Cloudflare Worker bindings (e.g. `process.env.X`, `import.meta.env.X`, `Deno.env`, `Bun.env`).
_NON_WORKER_ENV_OWNERS = frozenset({"process", "Deno", "Bun"})

# Built-in JS Object/String/Array/Promise properties that are never Cloudflare Worker bindings.
_IGNORED_ENV_PROPERTIES = frozenset(
    {
        "toString",
        "valueOf",
        "hasOwnProperty",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toLocaleString",
        "constructor",
        "prototype",
        "__proto__",
        "length",
        "then",
        "catch",
        "finally",
        "trim",
        "trimStart",
        "trimEnd",
        "toLowerCase",
        "toUpperCase",
        "startsWith",
        "endsWith",
        "includes",
        "indexOf",
        "lastIndexOf",
        "slice",
        "substring",
        "substr",
        "split",
        "replace",
        "replaceAll",
        "match",
        "matchAll",
        "search",
        "padStart",
        "padEnd",
        "repeat",
        "charAt",
        "charCodeAt",
        "concat",
        "localeCompare",
        "normalize",
        "at",
        "map",
        "filter",
        "forEach",
        "reduce",
        "find",
        "some",
        "every",
        "join",
        "push",
        "pop",
        "shift",
        "unshift",
        "keys",
        "values",
        "entries",
        "bind",
        "call",
        "apply",
    }
)

_BINDING_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

# Primitive / non-env type names that shadow a bare `env` parameter as non-Worker-Env.
_NON_ENV_PARAM_TYPES = frozenset(
    {
        "string",
        "number",
        "boolean",
        "symbol",
        "bigint",
        "null",
        "undefined",
        "void",
        "never",
        "RegExp",
        "Date",
        "URL",
        "Error",
        "Array",
        "Map",
        "Set",
        "Promise",
        "Response",
        "Request",
    }
)

# Type wrapper utilities that preserve the wrapped Env interface (e.g. `Readonly<Env>`).
_ENV_TYPE_WRAPPERS = frozenset({"Readonly", "Partial", "Required", "Pick", "Omit"})

# Conventional Cloudflare Worker Env/Bindings type names recognized on non-`env` params.
_KNOWN_ENV_TYPE_NAMES = frozenset(
    {
        "Env",
        "Bindings",
        "CloudflareBindings",
        "WorkerEnv",
        "WorkerBindings",
        "CloudflareEnv",
        "AppBindings",
        "Cloudflare.Env",
    }
)

# Generic Hono / Cloudflare wrappers whose first type argument carries Env or `{ Bindings: Env }`.
_HONO_ENV_GENERICS = frozenset(
    {"Hono", "OpenAPIHono", "Context", "MiddlewareHandler", "createMiddleware", "createFactory"}
)
_CLOUDFLARE_ENV_GENERICS = frozenset(
    {
        "ExportedHandler",
        "DurableObject",
        "WorkerEntrypoint",
        "WorkflowEntrypoint",
        "PagesFunction",
        "EventContext",
    }
)
_TYPE_SUBTREE_NODES = frozenset(
    {
        "type_annotation",
        "type_alias_declaration",
        "interface_declaration",
        "type_arguments",
        "type_parameters",
        "ambient_declaration",
    }
)
_FUNC_SCOPE_NODES = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "function",
        "generator_function",
        "arrow_function",
        "method_definition",
    }
)


class TypeScriptParser(LanguageParser):
    """Parses TypeScript and TSX source files."""

    def __init__(self) -> None:
        self._ts_parser = Parser(Language(ts_ts.language_typescript()))
        self._tsx_parser = Parser(Language(ts_ts.language_tsx()))
        # Per-file `const NAME = 'stringliteral'` bindings, so a flag key passed to a
        # check as a const (`const QC='K'; isFeatureFlagEnabled(sb, QC, id)`) resolves
        # to 'K'. Set per file in parse_file; only consulted at flag-key positions.
        self._flag_const_bindings: dict[str, str] = {}
        self._synth_route_handlers: list[ParsedFunction] = []
        self._dynamic_router_names: set[str] = set()
        self._non_router_names: set[str] = set()
        self._func_byte_spans: list[tuple[int, int]] = []

    @property
    def language_name(self) -> str:
        return "typescript"

    @property
    def file_extensions(self) -> list[str]:
        return ["ts", "tsx"]

    def parse_file(self, file_path: str, content: str) -> ParsedFile:
        parser = self._tsx_parser if file_path.endswith(".tsx") else self._ts_parser
        tree = parser.parse(content.encode())
        root = tree.root_node
        src = content.encode()

        self._flag_const_bindings = (
            self._collect_flag_const_bindings(root, src) if settings.flag_detection_enabled else {}
        )

        is_test_file = self._is_test_file(file_path, root, src)
        self._func_byte_spans = []
        self._dispatch_tables = self._collect_dispatch_tables(root, src)
        self._collect_string_bindings(root, src)
        functions = self._extract_module_functions(root, src, file_path)
        is_tsx = file_path.endswith(".tsx") or file_path.endswith(".jsx")

        # Detect serve() / Deno.serve() entry point patterns (Deno/Supabase edge functions)
        serve_callees = self._detect_serve_entry_points(root, src, file_path)

        # Post-process: detect components, tests, entry points
        for func in functions:
            if is_tsx and func.name and func.name[0].isupper():
                func.is_component = self._body_contains_jsx(root, src, func)
            if is_test_file or _TEST_FUNC_RE.match(func.name):
                func.is_test = True
            reason = self._classify_entry_point(func, file_path)
            if reason:
                func.is_entry_point = True
                func.entry_point_reason = reason
            # Functions called from inside a serve() handler are entry points
            if func.name in serve_callees:
                func.is_entry_point = True
                if not func.entry_point_reason:
                    func.entry_point_reason = "serve_handler"

        # Also check methods in classes
        classes = self._extract_classes(root, src, file_path)
        for cls in classes:
            for method in cls.methods:
                if is_test_file or _TEST_FUNC_RE.match(method.name):
                    method.is_test = True

        # Extract TODOs from comments
        file_todos = self._extract_todos(root, src)
        # Extract routes and auth middleware paths (never from test files)
        if not is_test_file:
            routes = self._extract_routes(root, src, file_path)
            # Inline arrow/function route handlers become real Function nodes.
            functions.extend(self._synth_route_handlers)
            auth_mw_paths, router_uses, router_mounts = self._extract_router_wiring(root, src)
            router_exports = self._extract_router_exports(root, src)
        else:
            self._synth_route_handlers = []
            self._dynamic_router_names = set()
            self._non_router_names = set()
            routes = []
            auth_mw_paths, router_uses, router_mounts = [], [], []
            router_exports = {}
        # Extract test cases (describe/it/test blocks) from test files
        test_cases = self._extract_test_cases(root, src, file_path) if is_test_file else []

        # Extract env var references
        from gristle.parsers.env_vars import extract_env_var_refs

        env_var_refs = extract_env_var_refs(content, "typescript")

        # Security pattern detection
        from gristle.parsers.security import detect_hardcoded_secrets, detect_sql_injection

        file_security = (
            detect_hardcoded_secrets(content, "typescript") + detect_sql_injection(content, "typescript")
            if not is_test_file
            else []
        )

        if not is_test_file:
            all_funcs = list(functions)
            for cls in classes:
                all_funcs.extend(cls.methods)
            self._tag_unsafe_calls(all_funcs, root, src)
            for finding in file_security:
                tag = f"{finding.category}:{finding.detail}"
                for func in all_funcs:
                    if func.start_line <= finding.line <= func.end_line and tag not in func.security_findings:
                        func.security_findings.append(tag)
                        break
            file_binding_uses = self._extract_orphan_binding_uses(root, src, self._func_byte_spans)
            env_interfaces, env_type_refs = self._extract_env_interfaces_and_refs(root, src, file_path)
            from gristle.parsers.d1_queries import extract_d1_queries_from_ast

            d1_queries = extract_d1_queries_from_ast(root, src, file_path, functions, classes)
        else:
            for func in functions:
                func.binding_uses = []
            for cls in classes:
                for method in cls.methods:
                    method.binding_uses = []
            file_binding_uses = []
            env_interfaces, env_type_refs = [], []
            d1_queries = []

        return ParsedFile(
            path=file_path,
            language="typescript",
            classes=classes,
            functions=functions,
            imports=self._extract_imports(root, src)
            + self._extract_reexports(root, src)
            + self._extract_dynamic_imports(root, src),
            routes=routes,
            test_cases=test_cases,
            variables=self._extract_module_variables(root, src, file_path),
            module_docstring=self._extract_module_docstring(root, src),
            line_count=content.count("\n") + 1,
            is_test_file=is_test_file,
            todos=file_todos,
            env_var_refs=env_var_refs,
            security_findings=file_security,
            auth_middleware_paths=auth_mw_paths,
            router_mounts=router_mounts,
            router_uses=router_uses,
            router_exports=router_exports,
            react_directive=self._detect_react_directive(root, src),
            binding_uses=file_binding_uses,
            env_interfaces=env_interfaces,
            env_type_refs=env_type_refs,
            local_exports=self._extract_local_exports(root, src),
            d1_queries=d1_queries,
        )

    # ------------------------------------------------------------------
    # React directive detection
    # ------------------------------------------------------------------

    def _detect_react_directive(self, root: Node, src: bytes) -> str | None:
        """Detect 'use client' or 'use server' directive at the top of a file."""
        for child in root.children:
            if child.type == "expression_statement":
                named = child.named_children
                if len(named) == 1 and named[0].type == "string":
                    text = self._text(named[0], src).strip("'\"")
                    if text in ("use client", "use server"):
                        return text
            elif child.type in ("comment", "import_statement", "export_statement"):
                continue
            else:
                break
        return None

    # ------------------------------------------------------------------
    # Imports
    # ------------------------------------------------------------------

    def _extract_imports(self, root: Node, src: bytes) -> list[ParsedImport]:
        imports: list[ParsedImport] = []
        for node in root.children:
            if node.type == "import_statement":
                imp = self._parse_import(node, src)
                if imp:
                    imports.append(imp)
        return imports

    def _parse_import(self, node: Node, src: bytes) -> ParsedImport | None:
        source_node = node.child_by_field_name("source")
        if not source_node:
            return None

        module_path = self._text(source_node, src).strip("'\"")
        names: list[str] = []
        aliases: dict[str, str] = {}

        # Find the import clause
        clause = None
        for child in node.children:
            if child.type == "import_clause":
                clause = child
                self._extract_import_names(child, src, names, aliases)

        is_relative = module_path.startswith(".")

        return ParsedImport(
            line=node.start_point[0] + 1,
            module_path=module_path,
            imported_names=names,
            aliases=aliases,
            is_relative=is_relative,
            is_type_only=self._is_type_only_import(node, clause),
        )

    @staticmethod
    def _is_type_only_import(node: Node, clause: Node | None) -> bool:
        """True when the import is erased at runtime: `import type ...`, or a clause whose
        every specifier is `type`-qualified (`import { type A, type B }`). A test that only
        imports types from a file cannot run that file's code."""
        if any(child.type == "type" for child in node.children):
            return True
        if clause is None:
            return False  # side-effect import: `import './x'` runs the module
        specifiers: list[Node] = []
        for child in clause.children:
            if child.type in ("identifier", "namespace_import"):
                return False  # a default or namespace import binds a runtime value
            if child.type == "named_imports":
                specifiers.extend(s for s in child.children if s.type == "import_specifier")
        return bool(specifiers) and all(any(c.type == "type" for c in s.children) for s in specifiers)

    def _extract_import_names(self, node: Node, src: bytes, names: list[str], aliases: dict[str, str]) -> None:
        for child in node.children:
            if child.type == "identifier":
                # Default import
                names.append(self._text(child, src))
            elif child.type == "named_imports":
                for spec in child.children:
                    if spec.type == "import_specifier":
                        name_node = spec.child_by_field_name("name")
                        alias_node = spec.child_by_field_name("alias")
                        if name_node:
                            name = self._text(name_node, src)
                            names.append(name)
                            if alias_node:
                                aliases[name] = self._text(alias_node, src)
            elif child.type == "namespace_import":
                # import * as X
                alias = self._find_child(child, "identifier")
                if alias:
                    names.append("*")
                    aliases["*"] = self._text(alias, src)

    def _extract_reexports(self, root: Node, src: bytes) -> list[ParsedImport]:
        """Extract re-export statements as ParsedImport objects.

        Handles barrel file patterns like::

            export { Foo, Bar } from './module';
            export * from './module';
            export type { Baz } from './module';
            export { default as Qux } from './module';
        """
        reexports: list[ParsedImport] = []
        for node in root.children:
            if node.type != "export_statement":
                continue
            source_node = node.child_by_field_name("source")
            if not source_node:
                continue  # Not a re-export — no ``from`` clause

            module_path = self._text(source_node, src).strip("'\"")
            is_relative = module_path.startswith(".")

            names: list[str] = []
            aliases: dict[str, str] = {}
            is_wildcard = False
            is_namespace = False

            is_type_reexport = any(c.type == "type" for c in node.children)
            specifiers_seen = 0
            type_specifiers = 0

            for child in node.children:
                if child.type == "namespace_export":
                    # `export * as ns from './x'` hands on the namespace object, as
                    # `import * as ns` would: every export of ./x is reachable through it.
                    is_namespace = True
                    names.append("*")
                    alias = self._find_child(child, "identifier")
                    if alias:
                        aliases["*"] = self._text(alias, src)
                elif child.type == "export_clause":
                    for spec in child.children:
                        if spec.type == "export_specifier":
                            specifiers_seen += 1
                            if any(c.type == "type" for c in spec.children):
                                type_specifiers += 1
                            name_node = spec.child_by_field_name("name")
                            alias_node = spec.child_by_field_name("alias")
                            if name_node:
                                name = self._text(name_node, src)
                                names.append(name)
                                if alias_node:
                                    aliases[name] = self._text(alias_node, src)
                elif child.type == "*":
                    is_wildcard = True
                    names.append("*")

            if not is_type_reexport and specifiers_seen > 0 and specifiers_seen == type_specifiers:
                is_type_reexport = True

            reexports.append(
                ParsedImport(
                    line=node.start_point[0] + 1,
                    module_path=module_path,
                    imported_names=names,
                    aliases=aliases,
                    is_relative=is_relative,
                    is_wildcard=is_wildcard,
                    is_reexport=not is_namespace,
                    is_type_only=is_type_reexport,
                )
            )
        return reexports

    def _extract_local_exports(self, root: Node, src: bytes) -> dict[str, str]:
        """Extract local runtime export clauses without ``from``: ``export { Foo, Impl as Bar }``.

        Returns a mapping of ``{exported_name: local_name}`` (excluding type-only exports
        and ``default`` aliases).
        """
        exports: dict[str, str] = {}
        for node in root.children:
            if node.type != "export_statement":
                continue
            if node.child_by_field_name("source") is not None:
                continue
            if any(c.type == "type" for c in node.children):
                continue
            for child in node.children:
                if child.type != "export_clause":
                    continue
                for spec in child.children:
                    if spec.type != "export_specifier":
                        continue
                    if any(c.type == "type" for c in spec.children):
                        continue
                    name_node = spec.child_by_field_name("name")
                    alias_node = spec.child_by_field_name("alias")
                    if name_node is None:
                        continue
                    local_name = self._text(name_node, src).strip()
                    exported_name = self._text(alias_node, src).strip() if alias_node is not None else local_name
                    if local_name and exported_name and exported_name != "default":
                        exports[exported_name] = local_name
        return exports

    # ------------------------------------------------------------------
    # Dynamic imports
    # ------------------------------------------------------------------

    def _extract_dynamic_imports(self, root: Node, src: bytes) -> list[ParsedImport]:
        """Extract dynamic ``import()`` and ``require()`` calls as imports.

        These are ``call_expression`` nodes rather than ``import_statement``
        nodes, so the normal import extractor misses them.  Only string-literal
        arguments are captured; template literals and variable references are
        skipped because the module path is not statically known.
        """
        results: list[ParsedImport] = []
        self._walk_dynamic_imports(root, src, results)
        return results

    def _walk_dynamic_imports(self, node: Node, src: bytes, out: list[ParsedImport]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "call_expression":
                func = cur.child_by_field_name("function")
                if func is not None:
                    # import('./utils')  — func.type == "import"
                    # require('./lib')  — func.type == "identifier", text == "require"
                    is_dynamic = func.type == "import" or (
                        func.type == "identifier" and self._text(func, src) == "require"
                    )
                    if is_dynamic:
                        args = cur.child_by_field_name("arguments")
                        if args is not None and args.named_child_count > 0:
                            first_arg = args.named_children[0]
                            if first_arg.type == "string":
                                module_path = self._text(first_arg, src).strip("'\"")
                                is_relative = module_path.startswith(".")
                                type_names = self._type_position_import_names(cur, src)
                                destructured = None if type_names is not None else self._destructured_names(cur, src)
                                aliases: dict[str, str]
                                if type_names is not None:
                                    names, aliases = type_names, {}
                                else:
                                    names, aliases = destructured or (["*"], {})
                                out.append(
                                    ParsedImport(
                                        line=cur.start_point[0] + 1,
                                        module_path=module_path,
                                        imported_names=names,
                                        aliases=aliases,
                                        is_relative=is_relative,
                                        is_wildcard=type_names is None and destructured is None,
                                    )
                                )
                                continue  # Don't descend into children

            children = cur.children
            if children:
                stack.extend(reversed(children))

    # Where an `import('./x')` names a type, not a module loaded at runtime.
    _TYPE_CONTEXTS = frozenset(
        {"type_annotation", "type_arguments", "type_alias_declaration", "type_query", "constraint", "default_type"}
    )
    _RUNTIME_BOUNDARIES = frozenset(
        {"statement_block", "program", "expression_statement", "lexical_declaration", "arguments", "return_statement"}
    )

    def _type_position_import_names(self, call: Node, src: bytes) -> list[str] | None:
        """``ent: import('./x').Ent`` uses the type Ent only; ``typeof import('./x')`` uses
        the module's shape, no export at runtime. Returns the names used in a type
        position, or None when the import runs."""
        head, member = call, None
        parent = call.parent
        if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == call:
            prop = parent.child_by_field_name("property")
            member = self._text(prop, src) if prop is not None else None
            head = parent
        elif parent is not None and parent.type == "unary_expression" and self._text(parent, src).startswith("typeof"):
            # Always a type: at runtime it is just "object". Inside generics tree-sitter
            # often reads `f<typeof import('./x')>()` as a comparison, so no context check.
            return []
        ancestor = head.parent
        while ancestor is not None and ancestor.type not in self._RUNTIME_BOUNDARIES:
            if ancestor.type in self._TYPE_CONTEXTS:
                return [member] if member else []
            ancestor = ancestor.parent
        return None

    def _destructured_names(self, call: Node, src: bytes) -> tuple[list[str], dict[str, str]] | None:
        """Names taken from a dynamic import by destructuring it at once:
        ``const { a, b: c } = await import('./x')`` -> (["a", "b"], {"b": "c"}).

        None when the module object is kept whole (``const m = await import(...)``,
        ``.then(...)``) or a ``...rest`` element takes the remainder: every export may be used.
        """
        inner, holder = call, call.parent
        while holder is not None and holder.type in ("await_expression", "parenthesized_expression"):
            inner, holder = holder, holder.parent
        # `(await import('./x')).member`
        if inner is not call and holder is not None and holder.type == "member_expression":
            prop = holder.child_by_field_name("property")
            if holder.child_by_field_name("object") == inner and prop is not None:
                return [self._text(prop, src)], {}
        if holder is None or holder.type != "variable_declarator":
            return None
        pattern = holder.child_by_field_name("name")
        if pattern is None or pattern.type != "object_pattern":
            return None
        names: list[str] = []
        aliases: dict[str, str] = {}
        for prop in pattern.named_children:
            if prop.type == "object_assignment_pattern":  # `{ a = fallback }`
                prop = prop.child_by_field_name("left") or prop
            if prop.type == "shorthand_property_identifier_pattern":
                names.append(self._text(prop, src))
            elif prop.type == "pair_pattern":
                key = prop.child_by_field_name("key")
                value = prop.child_by_field_name("value")
                if key is None or key.type != "property_identifier":
                    return None  # computed key: the name is not known
                name = self._text(key, src)
                names.append(name)
                if value is not None and value.type == "identifier":
                    aliases[name] = self._text(value, src)
            elif prop.type != "comment":
                return None  # `...rest` or a nested pattern
        return (names, aliases) if names else None

    # ------------------------------------------------------------------
    # Classes
    # ------------------------------------------------------------------

    def _extract_classes(self, root: Node, src: bytes, file_path: str) -> list[ParsedClass]:
        classes: list[ParsedClass] = []
        default_exported_names: set[str] = set()
        for node in root.children:
            if node.type in ("class_declaration", "abstract_class_declaration"):
                classes.append(self._parse_class(node, src, file_path))
            elif node.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
                classes.append(self._parse_interface(node, src, file_path))
            elif node.type == "export_statement":
                is_default = any(c.type == "default" for c in node.children)
                decl = node.child_by_field_name("declaration")
                if decl and decl.type in ("class_declaration", "abstract_class_declaration"):
                    cls = self._parse_class(decl, src, file_path)
                    cls.is_exported = True
                    cls.is_default_export = is_default
                    classes.append(cls)
                elif decl and decl.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
                    cls = self._parse_interface(decl, src, file_path)
                    cls.is_exported = True
                    cls.is_default_export = is_default
                    classes.append(cls)
                elif is_default:
                    val = node.child_by_field_name("value")
                    if val is not None and val.type == "identifier":
                        default_exported_names.add(self._text(val, src).strip())
                elif node.child_by_field_name("source") is None:
                    for child in node.children:
                        if child.type != "export_clause":
                            continue
                        for spec in child.children:
                            if spec.type != "export_specifier":
                                continue
                            name_node = spec.child_by_field_name("name")
                            alias_node = spec.child_by_field_name("alias")
                            if (
                                name_node is not None
                                and alias_node is not None
                                and self._text(alias_node, src).strip() == "default"
                            ):
                                default_exported_names.add(self._text(name_node, src).strip())
        if default_exported_names:
            for cls in classes:
                if cls.kind == "class" and cls.name in default_exported_names:
                    cls.is_exported = True
                    cls.is_default_export = True
        return classes

    def _extract_decorators(self, node: Node, src: bytes) -> list[str]:
        """Collect decorator expressions attached to a class or method.

        tree-sitter places ``decorator`` nodes as siblings immediately preceding
        the decorated node (before any ``export``/``abstract``/``default``
        keyword). Stored as the text after ``@`` to match the Python parser
        (e.g. ``Controller('users')``, ``Get(':id')``).
        """
        decorators: list[str] = []
        sib = node.prev_sibling
        while sib is not None:
            if sib.type == "decorator":
                decorators.insert(0, self._text(sib, src).lstrip("@").strip())
            elif sib.type in ("export", "default", "abstract", "comment"):
                pass  # keywords/comments may sit between decorators and the node
            else:
                break
            sib = sib.prev_sibling
        return decorators

    def _parse_class(self, node: Node, src: bytes, file_path: str) -> ParsedClass:
        name = self._text(node.child_by_field_name("name"), src)
        body = node.child_by_field_name("body")
        bases = self._extract_heritage(node, src)
        methods = self._extract_class_methods(body, src, file_path, name) if body else []

        bases_str = f" extends {', '.join(bases)}" if bases else ""
        sig = f"class {name}{bases_str}"

        class_fields = self._extract_type_fields(node, src, file_path)

        return ParsedClass(
            name=name,
            qualified_name=f"{file_path}::{name}",
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=sig,
            docstring=self._extract_jsdoc(node, src),
            is_abstract=(node.type == "abstract_class_declaration" or self._has_modifier(node, "abstract")),
            visibility="public",
            bases=bases,
            methods=methods,
            fields=class_fields,
            decorators=self._extract_decorators(node, src),
        )

    def _parse_interface(self, node: Node, src: bytes, file_path: str) -> ParsedClass:
        name = self._text(node.child_by_field_name("name"), src)
        kind_map = {
            "interface_declaration": "interface",
            "type_alias_declaration": "type",
            "enum_declaration": "enum",
        }
        kind = kind_map.get(node.type, "class")
        bases = self._extract_heritage(node, src)
        type_fields = self._extract_type_fields(node, src, file_path)

        sig_text = self._get_first_line(node, src)

        return ParsedClass(
            name=name,
            qualified_name=f"{file_path}::{name}",
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=sig_text,
            docstring=self._extract_jsdoc(node, src),
            is_abstract=False,
            visibility="public",
            bases=bases,
            methods=[],
            kind=kind,
            fields=type_fields,
        )

    def _extract_heritage(self, node: Node, src: bytes) -> list[str]:
        """Extract extends/implements clauses."""
        bases: list[str] = []
        for child in node.children:
            # tree-sitter wraps extends/implements in a class_heritage node
            if child.type == "class_heritage":
                for heritage_child in child.children:
                    if heritage_child.type in ("extends_clause", "extends_type_clause", "implements_clause"):
                        for sub in heritage_child.children:
                            if sub.type in (
                                "identifier",
                                "nested_identifier",
                                "member_expression",
                                "generic_type",
                                "type_identifier",
                                "nested_type_identifier",
                            ):
                                bases.append(self._text(sub, src))
                    elif heritage_child.type in ("identifier", "member_expression"):
                        # tree-sitter-javascript puts the base expression directly under class_heritage
                        bases.append(self._text(heritage_child, src))
            # Also check direct children (interfaces use extends_clause directly)
            elif child.type in ("extends_clause", "extends_type_clause", "implements_clause"):
                for sub in child.children:
                    if sub.type in (
                        "identifier",
                        "nested_identifier",
                        "generic_type",
                        "type_identifier",
                        "nested_type_identifier",
                    ):
                        bases.append(self._text(sub, src))
        return bases

    def _extract_class_methods(self, body: Node, src: bytes, file_path: str, class_name: str) -> list[ParsedFunction]:
        methods: list[ParsedFunction] = []
        if body is None:
            return methods
        for child in body.children:
            if child.type in ("method_definition", "public_field_definition") and child.type == "method_definition":
                methods.append(self._parse_method(child, src, file_path, class_name))
        return methods

    def _extract_type_fields(self, node: Node, src: bytes, file_path: str) -> list[ParsedTypeField]:
        """Extract fields from interface/type/class body."""
        fields: list[ParsedTypeField] = []
        body = node.child_by_field_name("body")
        if body is None:
            # type_alias_declaration uses 'value' field for the type body
            body = node.child_by_field_name("value")
        if body is None:
            return fields

        for child in body.named_children:
            if child.type in ("property_signature", "public_field_definition"):
                name_node = child.child_by_field_name("name")
                if not name_node:
                    continue
                name = self._text(name_node, src)
                # Extract type annotation
                type_node = child.child_by_field_name("type")
                type_text = self._text(type_node, src).lstrip(": ") if type_node else None
                # Check for optional marker (?)
                is_optional = any(c.type == "?" for c in child.children)
                # Check for default value
                default_node = child.child_by_field_name("value")
                default_value = self._text(default_node, src) if default_node else None

                fields.append(
                    ParsedTypeField(
                        name=name,
                        type_annotation=type_text,
                        is_optional=is_optional,
                        default_value=default_value,
                        file_path=file_path,
                        line=child.start_point[0] + 1,
                    )
                )
            elif child.type == "enum_assignment":
                # Enum member: enum Status { Active = 0, Inactive = 1 }
                name_node = child.child_by_field_name("name")
                if not name_node:
                    continue
                name = self._text(name_node, src)
                value_node = child.child_by_field_name("value")
                default_value = self._text(value_node, src) if value_node else None
                fields.append(
                    ParsedTypeField(
                        name=name,
                        type_annotation=None,
                        default_value=default_value,
                        file_path=file_path,
                        line=child.start_point[0] + 1,
                    )
                )
        return fields

    def _extract_typed_params(self, params_node: Node | None, src: bytes) -> list[tuple[str, str | None]]:
        """Extract (name, type) pairs from a function's parameters node."""
        if params_node is None:
            return []
        result: list[tuple[str, str | None]] = []
        for child in params_node.named_children:
            if child.type in ("required_parameter", "optional_parameter"):
                # Get name: could be identifier, or pattern (destructuring)
                name_node = child.child_by_field_name("pattern") or child.child_by_field_name("name")
                if not name_node:
                    continue
                name = self._text(name_node, src)
                # Get type annotation
                type_node = child.child_by_field_name("type")
                type_text = self._text(type_node, src).lstrip(": ") if type_node else None
                result.append((name, type_text))
            elif child.type == "rest_pattern":
                # ...args: string[]
                for sub in child.named_children:
                    if sub.type == "identifier":
                        name = f"...{self._text(sub, src)}"
                        type_node = child.child_by_field_name("type")
                        type_text = self._text(type_node, src).lstrip(": ") if type_node else None
                        result.append((name, type_text))
                        break
        return result

    def _parse_method(self, node: Node, src: bytes, file_path: str, class_name: str) -> ParsedFunction:
        name = self._text(node.child_by_field_name("name"), src)
        params_node = node.child_by_field_name("parameters")
        return_node = node.child_by_field_name("return_type")
        body = node.child_by_field_name("body")

        params_text = self._text(params_node, src) if params_node else "()"
        return_text = self._text(return_node, src).lstrip(": ") if return_node else None
        is_async = self._has_modifier(node, "async")
        typed_params = self._extract_typed_params(params_node, src)

        sig = f"{'async ' if is_async else ''}{name}{params_text}{f': {return_text}' if return_text else ''}"
        qualified = f"{file_path}::{class_name}.{name}"

        calls = self._extract_calls(body, src) if body else []
        renders = self._extract_renders(body, src) if body else []
        calls_with_args = self._extract_call_arg_refs(body, src) if body else []
        callback_refs = self._extract_callback_refs(body, src) if body else []
        raises, catches = self._extract_error_flow(body, src) if body else ([], [])
        has_error_handling = self._has_try(body) if body else False
        binding_uses = self._extract_binding_uses(node, src) if body else []
        self._func_byte_spans.append((node.start_byte, node.end_byte))

        return ParsedFunction(
            name=name,
            qualified_name=qualified,
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=sig,
            docstring=self._extract_jsdoc(node, src),
            is_async=is_async,
            is_static=self._has_modifier(node, "static"),
            visibility=self._ts_visibility(node, src),
            return_type=return_text,
            complexity=self._cyclomatic_complexity(body) if body else 1,
            calls=calls,
            auth_guard=self._detect_auth_guard(body, src) if body else False,
            auth_exemptions=self._detect_auth_exemptions(body, src) if body else [],
            dispatch_calls=self._extract_dispatch_calls(body, src) if body else [],
            binding_uses=binding_uses,
            swallows_errors=self._detect_swallows_errors(body, src, is_fetch=(name == "fetch")) if body else False,
            uses_wait_until=self._detect_uses_wait_until(body, src) if body else False,
            renders=renders,
            calls_with_args=calls_with_args,
            callback_refs=callback_refs,
            parameters=[p[0] for p in typed_params],
            typed_parameters=typed_params,
            raises=raises,
            catches=catches,
            has_error_handling=has_error_handling,
            style_class_uses=self._extract_style_class_uses(body, src) if body else [],
            token_var_uses=self._extract_var_refs(node, src),
            style_drift=self._extract_style_drift(body, src) if body else StyleDrift(),
            decorators=self._extract_decorators(node, src),
        )

    # ------------------------------------------------------------------
    # Functions (module-level)
    # ------------------------------------------------------------------

    def _extract_module_functions(self, root: Node, src: bytes, file_path: str) -> list[ParsedFunction]:
        functions: list[ParsedFunction] = []
        for node in root.children:
            func = self._try_extract_function(node, src, file_path)
            if func:
                functions.append(func)
            elif node.type == "export_statement":
                decl = node.child_by_field_name("declaration")
                if decl:
                    func = self._try_extract_function(decl, src, file_path)
                    if func:
                        func.is_exported = True
                        functions.append(func)
                # Also handle export default function
                for child in node.children:
                    if child is decl:
                        continue
                    func = self._try_extract_function(child, src, file_path)
                    if func and func.name not in [f.name for f in functions]:
                        func.is_exported = True
                        functions.append(func)
        return functions

    def _try_extract_function(self, node: Node, src: bytes, file_path: str) -> ParsedFunction | None:
        if node.type == "function_declaration":
            return self._parse_function_decl(node, src, file_path)
        if node.type == "lexical_declaration":
            # const foo = () => {} or const foo = function() {}
            return self._parse_variable_function(node, src, file_path)
        return None

    def _parse_function_decl(self, node: Node, src: bytes, file_path: str) -> ParsedFunction:
        name = self._text(node.child_by_field_name("name"), src)
        params_node = node.child_by_field_name("parameters")
        return_node = node.child_by_field_name("return_type")
        body = node.child_by_field_name("body")

        params_text = self._text(params_node, src) if params_node else "()"
        return_text = self._text(return_node, src).lstrip(": ") if return_node else None
        is_async = "async" in self._text(node, src).split("function")[0]
        typed_params = self._extract_typed_params(params_node, src)

        sig = f"{'async ' if is_async else ''}function {name}{params_text}{f': {return_text}' if return_text else ''}"

        calls = self._extract_calls(body, src) if body else []
        renders = self._extract_renders(body, src) if body else []
        calls_with_args = self._extract_call_arg_refs(body, src) if body else []
        callback_refs = self._extract_callback_refs(body, src) if body else []
        raises, catches = self._extract_error_flow(body, src) if body else ([], [])
        has_error_handling = self._has_try(body) if body else False
        binding_uses = self._extract_binding_uses(node, src) if body else []
        self._func_byte_spans.append((node.start_byte, node.end_byte))

        return ParsedFunction(
            name=name,
            qualified_name=f"{file_path}::{name}",
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=sig,
            docstring=self._extract_jsdoc(node, src),
            is_async=is_async,
            visibility="public",
            return_type=return_text,
            complexity=self._cyclomatic_complexity(body) if body else 1,
            calls=calls,
            auth_guard=self._detect_auth_guard(body, src) if body else False,
            auth_exemptions=self._detect_auth_exemptions(body, src) if body else [],
            dispatch_calls=self._extract_dispatch_calls(body, src) if body else [],
            binding_uses=binding_uses,
            swallows_errors=self._detect_swallows_errors(body, src, is_fetch=(name == "fetch")) if body else False,
            uses_wait_until=self._detect_uses_wait_until(body, src) if body else False,
            renders=renders,
            calls_with_args=calls_with_args,
            callback_refs=callback_refs,
            parameters=[p[0] for p in typed_params],
            typed_parameters=typed_params,
            raises=raises,
            catches=catches,
            has_error_handling=has_error_handling,
            style_class_uses=self._extract_style_class_uses(body, src) if body else [],
            token_var_uses=self._extract_var_refs(node, src),
            style_drift=self._extract_style_drift(body, src) if body else StyleDrift(),
        )

    def _parse_variable_function(self, node: Node, src: bytes, file_path: str) -> ParsedFunction | None:
        """Parse `const foo = (...) => { ... }` or `const foo = function(...) { ... }`."""
        for child in node.children:
            if child.type == "variable_declarator":
                name_node = child.child_by_field_name("name")
                value_node = child.child_by_field_name("value")
                if not name_node or not value_node:
                    continue
                if value_node.type not in ("arrow_function", "function_expression", "function"):
                    continue

                name = self._text(name_node, src)
                params_node = value_node.child_by_field_name("parameters")
                return_node = value_node.child_by_field_name("return_type")
                body = value_node.child_by_field_name("body")

                params_text = self._text(params_node, src) if params_node else "()"
                return_text = self._text(return_node, src).lstrip(": ") if return_node else None
                is_async = "async" in self._text(value_node, src).split("=>")[0].split("function")[0]
                typed_params = self._extract_typed_params(params_node, src)

                sig = (
                    f"const {name} = {'async ' if is_async else ''}{params_text} => ..."
                    if value_node.type == "arrow_function"
                    else f"const {name} = {'async ' if is_async else ''}function{params_text}"
                )

                calls = self._extract_calls(body, src) if body else []
                renders = self._extract_renders(body, src) if body else []
                calls_with_args = self._extract_call_arg_refs(body, src) if body else []
                callback_refs = self._extract_callback_refs(body, src) if body else []
                raises, catches = self._extract_error_flow(body, src) if body else ([], [])
                has_error_handling = self._has_try(body) if body else False
                binding_uses = self._extract_binding_uses(value_node, src) if body else []
                self._func_byte_spans.append((node.start_byte, node.end_byte))

                return ParsedFunction(
                    name=name,
                    qualified_name=f"{file_path}::{name}",
                    file_path=file_path,
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=sig,
                    docstring=self._extract_jsdoc(node, src),
                    is_async=is_async,
                    visibility="public",
                    return_type=return_text,
                    complexity=self._cyclomatic_complexity(body) if body else 1,
                    calls=calls,
                    auth_guard=self._detect_auth_guard(body, src) if body else False,
                    auth_exemptions=self._detect_auth_exemptions(body, src) if body else [],
                    dispatch_calls=self._extract_dispatch_calls(body, src) if body else [],
                    binding_uses=binding_uses,
                    swallows_errors=(
                        self._detect_swallows_errors(body, src, is_fetch=(name == "fetch")) if body else False
                    ),
                    uses_wait_until=self._detect_uses_wait_until(body, src) if body else False,
                    renders=renders,
                    calls_with_args=calls_with_args,
                    callback_refs=callback_refs,
                    parameters=[p[0] for p in typed_params],
                    typed_parameters=typed_params,
                    raises=raises,
                    catches=catches,
                    has_error_handling=has_error_handling,
                    style_class_uses=self._extract_style_class_uses(body, src) if body else [],
                    token_var_uses=self._extract_var_refs(node, src),
                    style_drift=self._extract_style_drift(body, src) if body else StyleDrift(),
                )
        return None

    # ------------------------------------------------------------------
    # Module-level variables / constants
    # ------------------------------------------------------------------

    _VALUE_KIND_MAP = {
        "object": "object",
        "array": "array",
        "call_expression": "call",
        "new_expression": "new",
        "string": "literal",
        "template_string": "literal",
        "number": "literal",
        "true": "literal",
        "false": "literal",
        "null": "literal",
        "identifier": "reference",
        "member_expression": "reference",
    }
    _FUNCTION_VALUE_TYPES = ("arrow_function", "function_expression", "function")

    def _extract_module_variables(self, root: Node, src: bytes, file_path: str) -> list[ParsedVariable]:
        """Extract module-level const/let/var bindings that aren't functions.

        Functions (``const f = () => …``) are handled by
        :meth:`_extract_module_functions`; this captures the rest — config
        objects, Zod schemas, registries, constants.
        """
        variables: list[ParsedVariable] = []
        for node in root.children:
            if node.type in ("lexical_declaration", "variable_declaration"):
                variables.extend(self._vars_from_declaration(node, src, file_path, is_exported=False))
            elif node.type == "export_statement":
                decl = node.child_by_field_name("declaration")
                if decl is not None and decl.type in ("lexical_declaration", "variable_declaration"):
                    variables.extend(self._vars_from_declaration(decl, src, file_path, is_exported=True))
        return variables

    def _vars_from_declaration(self, node: Node, src: bytes, file_path: str, is_exported: bool) -> list[ParsedVariable]:
        keyword = self._text(node.children[0], src) if node.children else "const"
        kind = keyword if keyword in ("const", "let", "var") else "const"
        out: list[ParsedVariable] = []
        for child in node.children:
            if child.type != "variable_declarator":
                continue
            name_node = child.child_by_field_name("name")
            value_node = child.child_by_field_name("value")
            if name_node is None or name_node.type != "identifier":
                continue  # skip destructuring patterns
            if value_node is not None and value_node.type in self._FUNCTION_VALUE_TYPES:
                continue  # a function — handled elsewhere
            name = self._text(name_node, src)
            out.append(
                ParsedVariable(
                    name=name,
                    qualified_name=f"{file_path}::{name}",
                    file_path=file_path,
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    kind=kind,
                    is_exported=is_exported,
                    value_kind=self._VALUE_KIND_MAP.get(value_node.type, "other") if value_node else "",
                    auth_guard=self._wrapped_auth_guard(value_node, src),
                    auth_exemptions=self._wrapped_auth_exemptions(value_node, src),
                )
            )
        return out

    def _wrapped_auth_exemptions(self, value: Node | None, src: bytes) -> list[str]:
        """Exemptions of the auth check inside a wrapper call (see ``_wrapped_auth_guard``)."""
        if value is None or value.type != "call_expression":
            return []
        args = value.child_by_field_name("arguments")
        for arg in args.named_children if args else []:
            if arg.type in ("arrow_function", "function_expression", "function") and self._detect_auth_guard(arg, src):
                return self._detect_auth_exemptions(arg, src)
        return []

    def _wrapped_auth_guard(self, value: Node | None, src: bytes) -> bool:
        """True for ``createMiddleware(async (c, next) => { ... })`` and similar wrappers
        whose function argument is an auth check (Hono ``createMiddleware``, Express
        ``asyncHandler``, ...)."""
        if value is None or value.type != "call_expression":
            return False
        args = value.child_by_field_name("arguments")
        return any(
            arg.type in ("arrow_function", "function_expression", "function") and self._detect_auth_guard(arg, src)
            for arg in (args.named_children if args else [])
        )

    # ------------------------------------------------------------------
    # Call extraction
    # ------------------------------------------------------------------

    # Method names that indicate a callback/handler pattern
    _MIDDLEWARE_METHODS = frozenset({"use", "middleware"})
    _ROUTE_METHODS = frozenset({"get", "post", "put", "delete", "patch", "all", "head", "options"})
    _EVENT_METHODS = frozenset({"on", "once", "addEventListener", "addListener", "removeListener"})
    _PROMISE_METHODS = frozenset({"then", "catch", "finally"})
    _ARRAY_METHODS = frozenset(
        {
            "map",
            "filter",
            "reduce",
            "forEach",
            "find",
            "findIndex",
            "some",
            "every",
            "flatMap",
            "sort",
            "reduceRight",
        }
    )

    def _extract_calls(self, node: Node, src: bytes) -> list[str]:
        calls: list[str] = []
        self._walk_calls(node, src, calls)
        seen: set[str] = set()
        unique: list[str] = []
        for c in calls:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        return unique

    def _extract_callback_refs(
        self,
        node: Node,
        src: bytes,
    ) -> list[tuple[str, str]]:
        """Extract (callee_name, context) for function references passed as arguments."""
        refs: list[tuple[str, str]] = []
        self._walk_callback_refs(node, src, refs)
        # Deduplicate while preserving order
        seen: set[tuple[str, str]] = set()
        unique: list[tuple[str, str]] = []
        for r in refs:
            if r not in seen:
                seen.add(r)
                unique.append(r)
        return unique

    _JSX_EVENT_PREFIX = "on"
    _STYLE_ATTR_NAMES = frozenset({"className", "class"})
    _TOKEN_VAR_RE = re.compile(r"var\(\s*(--[A-Za-z0-9_-]+)")
    # Color literal: a hex, or a color function allowing ONE level of nested parens (so
    # `rgb(calc(..),0,0)` / `hsl(0 0% var(--l))` match whole, not truncated at the inner `)`).
    _COLOR_LIT_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|(?:rgba?|hsla?|okl(?:ch|ab))\((?:[^()]|\([^()]*\))*\)")
    _ARBITRARY_RE = re.compile(r"^(.+?)-\[([^\]]+)\]$")
    # A single dimension value inside an arbitrary utility (`10px`, `3.5rem`, `80vh`, `-4px`).
    # Requiring this (vs. "contains a digit") keeps `url(/img2.png)`, `aspect-[16/9]`, and grid
    # templates out of off-scale drift.
    _DIM_ARBITRARY_RE = re.compile(r"^-?[\d.]+(?:px|rem|em|vh|vw|vmin|vmax|ch|%|fr|deg|s|ms|pt)?$")
    # Trailing opacity / line-height / important modifiers on an arbitrary class (`bg-[#fff]/50`,
    # `text-[10px]/6`, `bg-[#fff]!`) — stripped before classification so they aren't missed.
    _ARB_TRAILING_RE = re.compile(r"(?:/[\d.]+|!)+$")
    # Arbitrary-value classes whose prefix is a STATE VARIANT (data-[state=open], aria-[…],
    # group-data-[…]) are Tailwind syntax, not drift — excluded from off-scale drift.
    _DRIFT_VARIANT_ROOTS = frozenset({"data", "aria", "group", "peer", "has", "supports"})

    def _walk_callback_refs(
        self,
        node: Node,
        src: bytes,
        out: list[tuple[str, str]],
    ) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "call_expression":
                func_node = cur.child_by_field_name("function")
                args_node = cur.child_by_field_name("arguments")
                if func_node and args_node:
                    method_name = self._get_method_name(func_node, src)
                    context = self._classify_callback_context(method_name)
                    if context:
                        self._collect_callback_args(args_node, src, context, out)
            # JSX attributes: <Component onClick={handler} /> -> PASSED_TO
            if cur.type == "jsx_attribute":
                self._collect_jsx_callback(cur, src, out)
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _collect_jsx_callback(
        self,
        attr_node: Node,
        src: bytes,
        out: list[tuple[str, str]],
    ) -> None:
        """Extract callback from JSX event handler attributes (e.g. onClick={handler})."""
        named = attr_node.named_children
        if len(named) < 2:
            return
        # First named child is property_identifier, second is jsx_expression
        name_node = named[0]
        if name_node.type != "property_identifier":
            return
        attr_name = self._text(name_node, src)
        if not attr_name:
            return
        # Only treat on* attributes as callbacks (onClick, onChange, onSubmit, etc.)
        if not (attr_name.startswith(self._JSX_EVENT_PREFIX) and len(attr_name) > 2 and attr_name[2].isupper()):
            return
        value_node = named[1]
        if value_node.type != "jsx_expression":
            return
        # The expression inside {}: look for identifier or member_expression
        for child in value_node.named_children:
            if child.type in ("identifier", "member_expression"):
                name = self._resolve_call_name(child, src)
                if name:
                    out.append((name, "jsx_callback"))

    def _extract_style_class_uses(self, body: Node, src: bytes) -> list[str]:
        """Utility classes from literal `className="..."` / `class="..."` JSX attributes in
        this body (dynamic `className={...}` is skipped). De-duped, order preserved."""
        out: list[str] = []
        self._walk_style_classes(body, src, out)
        return list(dict.fromkeys(out))  # de-dupe, order preserved

    def _walk_style_classes(self, node: Node, src: bytes, out: list[str]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "jsx_attribute":
                named = cur.named_children
                if (
                    len(named) >= 2
                    and named[0].type == "property_identifier"
                    and self._text(named[0], src) in self._STYLE_ATTR_NAMES
                ):
                    value = self._string_literal_value(named[1], src)
                    if value:
                        out.extend(value.split())
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _extract_var_refs(self, node: Node, src: bytes) -> list[str]:
        """`var(--token)` names referenced anywhere in this function's source (inline
        styles, template literals, CSS-in-JS). De-duped, order preserved."""
        text = self._text(node, src)
        text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)  # strip block comments
        text = re.sub(r"(?<!:)//[^\n]*", " ", text)  # strip line comments (keep `://` in URLs)
        matches = (m.group(1) for m in self._TOKEN_VAR_RE.finditer(text))
        return list(dict.fromkeys(matches))  # de-dupe, order preserved

    def _extract_style_drift(self, body: Node, src: bytes) -> StyleDrift:
        """Styling that BYPASSES the design tokens, scoped to styling context: hardcoded
        colors (hex/rgb/hsl in a className arbitrary value or an inline `style`), off-scale
        arbitrary utilities (`text-[10px]`, `h-[300px]`), and the count of inline `style`
        attributes. Deliberately NOT bare hex anywhere (avoids chart/SVG false positives)."""
        colors: list[str] = []
        dims: list[str] = []
        inline = [0]
        self._walk_style_drift(body, src, colors, dims, inline)
        # Normalize colors (drop whitespace, lowercase) so `hsl(18, 100%, 60%)` and
        # `hsl(18,100%,60%)` / `#FFF` and `#fff` count as one recurring candidate token.
        norm = [re.sub(r"\s+", "", c).lower() for c in colors]
        return StyleDrift(
            hardcoded_colors=list(dict.fromkeys(norm)),
            off_scale_values=list(dict.fromkeys(dims)),
            inline_style_count=inline[0],
        )

    def _walk_style_drift(self, node: Node, src: bytes, colors: list[str], dims: list[str], inline: list[int]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "jsx_attribute":
                named = cur.named_children
                if named and named[0].type == "property_identifier":
                    attr = self._text(named[0], src)
                    if attr in self._STYLE_ATTR_NAMES and len(named) >= 2:
                        value = self._string_literal_value(named[1], src)
                        if value:
                            for cls in value.split():
                                self._classify_arbitrary(cls, colors, dims)
                    # Only an inline OBJECT literal (`style={{...}}`) is drift — a `style={var}`
                    # passthrough or `style={theme.card}` token ref is not.
                    elif (
                        attr == "style"
                        and len(named) >= 2
                        and named[1].type == "jsx_expression"
                        and any(ch.type == "object" for ch in named[1].named_children)
                    ):
                        inline[0] += 1
                        found = self._COLOR_LIT_RE.findall(self._text(named[1], src))
                        colors.extend(c for c in found if "var(" not in c)  # var() is a token ref
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _classify_arbitrary(self, cls: str, colors: list[str], dims: list[str]) -> None:
        """Classify a Tailwind class: an arbitrary color (`bg-[#fff]`) -> hardcoded color; an
        arbitrary dimension (`text-[10px]`) -> off-scale; a state variant / plain class -> ignore."""
        base = cls.split(":")[-1]  # strip variant prefixes
        base = self._ARB_TRAILING_RE.sub("", base)  # strip trailing /opacity, /line-height, !
        m = self._ARBITRARY_RE.match(base)
        if not m:
            return
        prefix, inner = m.group(1), m.group(2)
        if prefix.split("-")[0] in self._DRIFT_VARIANT_ROOTS:
            return  # data-[state=open] etc. — Tailwind syntax, not drift
        found = [c for c in self._COLOR_LIT_RE.findall(inner) if "var(" not in c]
        if found:
            colors.extend(found)
        elif self._DIM_ARBITRARY_RE.match(inner):
            dims.append(base)  # a single arbitrary dimension bypassing the scale

    def _get_method_name(self, func_node: Node, src: bytes) -> str | None:
        """Extract the method name from a call expression's function node."""
        if func_node.type == "member_expression":
            prop = func_node.child_by_field_name("property")
            if prop:
                return self._text(prop, src)
        if func_node.type == "identifier":
            return self._text(func_node, src)
        return None

    def _classify_callback_context(self, method_name: str | None) -> str | None:
        """Return the callback context for a known method, or None."""
        if not method_name:
            return None
        if method_name in self._MIDDLEWARE_METHODS:
            return "middleware"
        if method_name in self._ROUTE_METHODS:
            return "route_handler"
        if method_name in self._EVENT_METHODS:
            return "callback"
        if method_name in self._PROMISE_METHODS:
            return "callback"
        if method_name in self._ARRAY_METHODS:
            return "array_method"
        return None

    def _collect_callback_args(
        self,
        args_node: Node,
        src: bytes,
        context: str,
        out: list[tuple[str, str]],
    ) -> None:
        """Collect identifier/member_expression arguments as callback refs."""
        for child in args_node.named_children:
            if child.type in ("identifier", "member_expression"):
                name = self._resolve_call_name(child, src)
                if name:
                    out.append((name, context))

    def _walk_calls(self, node: Node, src: bytes, out: list[str]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "call_expression":
                func_node = cur.child_by_field_name("function")
                if func_node:
                    call_name = (
                        self._this_call_name(func_node, src)
                        or self._chained_call_name(func_node, src)
                        or self._resolve_call_name(func_node, src)
                    )
                    if call_name:
                        out.append(call_name)
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _this_call_name(self, func_node: Node, src: bytes) -> str | None:
        """``this.method()`` -> ``"this.method"``, so the pipeline resolves it on the
        enclosing class and, failing that, its bases. Only for a call directly on
        ``this``: ``this.field.method()`` keeps its usual ``"field.method"`` name, which
        typed-receiver resolution reads through the field's declared type."""
        if func_node.type != "member_expression":
            return None
        obj = func_node.child_by_field_name("object")
        prop = func_node.child_by_field_name("property")
        if obj is None or prop is None or obj.type != "this":
            return None
        return f"this.{self._text(prop, src)}"

    def _chained_call_name(self, func_node: Node, src: bytes, depth: int = 0) -> str | None:
        """Name a method call made on another call's result, or on a new object.

        ``getRoomService(graph).join(x)`` gives ``"getRoomService().join"`` and
        ``a().b().c()`` gives ``"a().b().c"``, so the pipeline can follow each call's
        declared return type. ``new Foo().bar()`` gives ``"Foo.bar"``. ``(await
        getX()).m()`` is read through the ``await``. Anything else gives None and the
        call is named as before.
        """
        if func_node.type != "member_expression" or depth > 4:
            return None
        prop = func_node.child_by_field_name("property")
        obj = func_node.child_by_field_name("object")
        while obj is not None and obj.type in ("parenthesized_expression", "await_expression", "non_null_expression"):
            obj = obj.named_children[0] if obj.named_children else None
        if prop is None or obj is None:
            return None
        method = self._text(prop, src)
        if obj.type == "new_expression":
            ctor = obj.child_by_field_name("constructor")
            if ctor is not None and ctor.type == "identifier":
                return f"{self._text(ctor, src)}.{method}"
            return None
        if obj.type != "call_expression":
            return None
        inner = obj.child_by_field_name("function")
        if inner is None:
            return None
        head = (
            self._this_call_name(inner, src)
            or self._chained_call_name(inner, src, depth + 1)
            or self._resolve_call_name(inner, src)
        )
        return f"{head}().{method}" if head else None

    def _extract_renders(self, node: Node, src: bytes) -> list[str]:
        """Component names rendered as JSX in a function body (de-conflated from calls).

        A ``<Foo/>`` is a render, not a call, so it is tracked separately and
        resolved to a RENDERS edge. Only PascalCase tags are custom components;
        lowercase tags are HTML/host elements and are ignored.
        """
        renders: list[str] = []
        self._walk_renders(node, src, renders)
        seen: set[str] = set()
        unique: list[str] = []
        for r in renders:
            if r not in seen:
                seen.add(r)
                unique.append(r)
        return unique

    def _walk_renders(self, node: Node, src: bytes, out: list[str]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type in ("jsx_self_closing_element", "jsx_opening_element"):
                tag = cur.child_by_field_name("name")
                if tag:
                    tag_text = self._text(tag, src)
                    # Only capture PascalCase custom components (`<Foo/>`, `<Foo.Bar/>`),
                    # not HTML host tags (`<div>`) or member tags on a lowercase base
                    # (`<motion.div>`), which start lowercase.
                    if tag_text and tag_text[0].isupper():
                        out.append(tag_text)
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _resolve_call_name(self, node: Node, src: bytes) -> str | None:
        parts: list[str] = []
        cur: Node | None = node
        while cur is not None:
            if cur.type == "identifier":
                ident = self._text(cur, src)
                if ident:
                    parts.append(ident)
                break
            if cur.type == "member_expression":
                obj = cur.child_by_field_name("object")
                prop = cur.child_by_field_name("property")
                if obj and prop:
                    parts.append(self._text(prop, src))
                    cur = obj
                    continue
            break
        if not parts:
            return None
        parts.reverse()
        return ".".join(parts)

    # ------------------------------------------------------------------
    # Unsafe calls
    # ------------------------------------------------------------------

    def _tag_unsafe_calls(self, funcs: list[ParsedFunction], root: Node, src: bytes) -> None:
        """Set each function's unsafe-call and LLM-output-risk tags.

        A call list holds ``exec`` both for ``/re/.exec(s)`` and for a command run
        through ``child_process`` (a call on a literal or expression receiver is
        reduced to its method name), so the bare command names are dropped and the
        calls that really reach ``child_process`` are added back by line, resolved
        through the file's own imports and requires, as ``child_process.<name>``.
        """
        from gristle.parsers.security import (
            JS_CHILD_PROCESS_COMMANDS,
            detect_llm_output_risks,
            detect_unsafe_calls,
        )

        command_calls = self._child_process_calls(root, src)
        for func in funcs:
            calls = [c for c in func.calls if c not in JS_CHILD_PROCESS_COMMANDS]
            for line, name in command_calls:
                if func.start_line <= line <= func.end_line and name not in calls:
                    calls.append(name)
            func.security_findings = detect_unsafe_calls(calls, "typescript") + detect_llm_output_risks(calls)

    def _child_process_calls(self, root: Node, src: bytes) -> list[tuple[int, str]]:
        """Calls that run a command through Node's child_process, as ``(line, "child_process.<name>")``.

        Resolved through the file's bindings: ``import { exec as run } from 'child_process'``,
        ``import * as cp``, ``import cp from``, ``const { exec } = require(...)`` and
        ``const cp = require(...)``. A file that binds nothing from child_process has none.
        """
        from gristle.parsers.security import JS_CHILD_PROCESS_COMMANDS

        named, namespaces = self._child_process_bindings(root, src)
        if not named and not namespaces:
            return []
        out: list[tuple[int, str]] = []
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type == "call_expression":
                callee = node.child_by_field_name("function")
                name: str | None = None
                if callee is not None and callee.type == "identifier":
                    name = named.get(self._text(callee, src))
                elif callee is not None and callee.type == "member_expression":
                    obj = callee.child_by_field_name("object")
                    prop = callee.child_by_field_name("property")
                    if obj is not None and prop is not None and obj.type == "identifier":
                        method = self._text(prop, src)
                        if self._text(obj, src) in namespaces and method in JS_CHILD_PROCESS_COMMANDS:
                            name = method
                if name:
                    out.append((node.start_point[0] + 1, f"child_process.{name}"))
            stack.extend(node.children)
        return out

    def _child_process_bindings(self, root: Node, src: bytes) -> tuple[dict[str, str], set[str]]:
        """Local names this file binds to child_process.

        Returns ``(named, namespaces)``: ``named`` maps a local name to the command it
        is (``{"run": "exec"}`` for ``import { exec as run }``); ``namespaces`` holds the
        local names of the module itself (``cp`` in ``import * as cp`` or ``const cp = require(...)``).
        """
        from gristle.parsers.security import CHILD_PROCESS_MODULES, JS_CHILD_PROCESS_COMMANDS

        named: dict[str, str] = {}
        namespaces: set[str] = set()
        for imp in self._extract_imports(root, src):
            if imp.module_path not in CHILD_PROCESS_MODULES:
                continue
            for imported in imp.imported_names:
                if imported == "*":
                    namespaces.add(imp.aliases["*"])
                elif imported in JS_CHILD_PROCESS_COMMANDS:
                    named[imp.aliases.get(imported, imported)] = imported
                else:
                    namespaces.add(imported)  # default import: `import cp from 'child_process'`

        stack = [root]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if node.type != "variable_declarator":
                continue
            value = node.child_by_field_name("value")
            target = node.child_by_field_name("name")
            if value is None or target is None or value.type != "call_expression":
                continue
            callee = value.child_by_field_name("function")
            args = value.child_by_field_name("arguments")
            if callee is None or self._text(callee, src) != "require" or args is None or not args.named_children:
                continue
            if self._text(args.named_children[0], src).strip("'\"`") not in CHILD_PROCESS_MODULES:
                continue
            if target.type == "identifier":
                namespaces.add(self._text(target, src))
            elif target.type == "object_pattern":
                for prop in target.named_children:
                    if prop.type == "shorthand_property_identifier_pattern":
                        local = self._text(prop, src)
                        if local in JS_CHILD_PROCESS_COMMANDS:
                            named[local] = local
                    elif prop.type == "pair_pattern":
                        key = prop.child_by_field_name("key")
                        local_node = prop.child_by_field_name("value")
                        if key is not None and local_node is not None and local_node.type == "identifier":
                            command = self._text(key, src)
                            if command in JS_CHILD_PROCESS_COMMANDS:
                                named[self._text(local_node, src)] = command
        return named, namespaces

    def _extract_call_arg_refs(self, node: Node, src: bytes) -> list[str]:
        """Extract call descriptors that include positional identifier arguments.

        For ``db.insert(chat)`` this records ``"db.insert(chat)"`` so the schema
        linker can see both the access verb and the model passed as an argument.
        :meth:`_extract_calls` keeps only the callee name, dropping args.
        """
        refs: list[str] = []
        self._walk_call_arg_refs(node, src, refs)
        seen: set[str] = set()
        unique: list[str] = []
        for r in refs:
            if r not in seen:
                seen.add(r)
                unique.append(r)
        return unique

    # Drizzle select-builders whose table arrives via a later `.from(table)` call.
    _DRIZZLE_SELECT_METHODS = frozenset({"select", "selectDistinct", "selectDistinctOn"})

    # PostgREST/Supabase table verbs chained after `.from('table')`.
    _POSTGREST_VERBS = frozenset({"select", "insert", "update", "upsert", "delete"})

    def _walk_call_arg_refs(self, node: Node, src: bytes, out: list[str]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "call_expression":
                func_node = cur.child_by_field_name("function")
                args_node = cur.child_by_field_name("arguments")
                if func_node and args_node:
                    arg_idents = self._positional_arg_idents(args_node, src)
                    if arg_idents:
                        # Prefer the synthetic select-chain name so Drizzle reads carry
                        # a read verb; otherwise the plain callee name.
                        call_name = self._select_from_chain_name(func_node, src) or self._resolve_call_name(
                            func_node, src
                        )
                        if call_name:
                            out.append(f"{call_name}({','.join(arg_idents)})")
                    supabase_ref = self._supabase_from_descriptor(func_node, src)
                    if supabase_ref:
                        out.append(supabase_ref)
                    rpc_ref = self._supabase_rpc_descriptor(func_node, args_node, src)
                    if rpc_ref:
                        out.append(rpc_ref)
                    flag_ref = self._flag_check_descriptor(func_node, args_node, src)
                    if flag_ref:
                        out.append(flag_ref)
                    flag_eq_ref = self._flag_table_id_descriptor(func_node, args_node, src)
                    if flag_eq_ref:
                        out.append(flag_eq_ref)
            if cur.type == "member_expression":
                flag_member = self._flag_member_descriptor(cur, src)
                if flag_member:
                    out.append(flag_member)
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _flag_member_descriptor(self, node: Node, src: bytes) -> str | None:
        """For a flag read via member access on a configured accessor symbol —
        ``featureFlags.KEY`` or the runtime cache ``runtimeFlagCache.KEY`` — return
        ``"flag('KEY')"``. This captures the wrapper-accessor surface (the
        ``isXEnabled()`` helpers read the cache), so a flag used only through its
        wrapper still gets a GATES edge instead of looking dead. A SCREAMING_SNAKE
        property is required so ``featureFlags.length`` / method calls never match.
        """
        if not settings.flag_detection_enabled or not settings.flag_accessor_symbols:
            return None
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is None or prop is None:
            return None
        if self._text(obj, src) not in settings.flag_accessor_symbols:
            return None
        key = self._text(prop, src)
        if not key or not _FLAG_KEY_RE.match(key):
            return None
        return f"flag('{key}')"

    def _flag_check_descriptor(self, func_node: Node, args_node: Node, src: bytes) -> str | None:
        """For a configured flag-check call — ``useFeatureFlag('K')`` or the server
        ``isFeatureFlagEnabled(supabase, 'K', userId)`` — return ``"flag('K')"``.

        The key is the string literal at the first configured key-arg index
        (``settings.flag_check_functions[name]``) that has one, so the same name
        works whether the key sits at arg 0 (client) or arg 1 (server), and a
        non-key string elsewhere (a 4th-arg log tag) is never taken as the key. A
        key passed as a variable/const at the key position is skipped, not guessed.
        Precision comes from the configured name allowlist: only those callees
        produce a descriptor. Undeclared keys still surface — that is how a check
        with no matching definition (an orphan) is found by the FlagExtractor.
        """
        if not settings.flag_detection_enabled or not settings.flag_check_functions:
            return None
        name = self._callee_simple_name(func_node, src)
        if name is None:
            return None
        indices = settings.flag_check_functions.get(name)
        if indices is None:
            return None
        named = args_node.named_children
        for idx in indices:
            if idx >= len(named):
                continue
            arg = named[idx]
            key = self._string_literal_value(arg, src)
            if not key and arg.type == "identifier":
                # `const QC = 'K'; isFeatureFlagEnabled(sb, QC, id)` — resolve the const.
                key = self._flag_const_bindings.get(self._text(arg, src))
            if key:
                return f"flag('{key}')"
        return None

    def _collect_flag_const_bindings(self, root: Node, src: bytes) -> dict[str, str]:
        """Map every ``<name> = '<string literal>'`` binding in the file to its value.
        Only consulted when ``<name>`` sits at a flag-key position, so mapping all
        string consts is harmless — a non-flag const is never resolved unless it is
        actually passed to a configured check as the key."""
        bindings: dict[str, str] = {}
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type == "variable_declarator":
                name = node.child_by_field_name("name")
                value = node.child_by_field_name("value")
                if name is not None and name.type == "identifier" and value is not None:
                    key = self._string_literal_value(value, src)
                    if key:
                        bindings.setdefault(self._text(name, src) or "", key)
            stack.extend(node.children)
        return bindings

    def _flag_table_id_descriptor(self, func_node: Node, args_node: Node, src: bytes) -> str | None:
        """For a direct flag-table read ``X.from('<flag_table>')…eq('id','K')``,
        return ``"flag('K')"`` — the flag key is the second argument of an
        ``.eq('id', …)`` whose receiver chain reads a configured flag table
        (``settings.flag_tables``). Catches server-side reads that hit the table
        instead of going through a helper function. The ``.from('<table>')`` guard
        keeps a generic ``.eq('id', X)`` on some other table from matching.
        """
        if not settings.flag_detection_enabled or not settings.flag_tables:
            return None
        if func_node.type != "member_expression":
            return None
        prop = func_node.child_by_field_name("property")
        if prop is None or self._text(prop, src) != "eq":
            return None
        named = args_node.named_children
        if len(named) < 2 or self._string_literal_value(named[0], src) != "id":
            return None
        key = self._string_literal_value(named[1], src)
        if not key:
            return None
        if not self._chain_reads_flag_table(func_node.child_by_field_name("object"), src):
            return None
        return f"flag('{key}')"

    def _callee_simple_name(self, func_node: Node, src: bytes) -> str | None:
        """Bare-function name (``useFeatureFlag``) or the method name of a member
        call (``x.isEnabled`` -> ``isEnabled``)."""
        if func_node.type == "identifier":
            return self._text(func_node, src)
        if func_node.type == "member_expression":
            prop = func_node.child_by_field_name("property")
            return self._text(prop, src) if prop else None
        return None

    def _string_literal_value(self, node: Node, src: bytes) -> str | None:
        """Value of a plain string literal with exactly one fragment (no interpolation
        / escapes), or None. Mirrors the string handling in the rpc/from descriptors."""
        if node is None or node.type != "string":
            return None
        fragments = [c for c in node.children if c.type == "string_fragment"]
        if len(fragments) != 1:
            return None
        return self._text(fragments[0], src)

    def _chain_reads_flag_table(self, node: Node | None, src: bytes) -> bool:
        """Walk down the ``.object`` receiver chain looking for a
        ``.from('<flag_table>')`` call, so ``.eq('id', …)`` is only treated as a flag
        read when the chain actually targets a configured flag table."""
        depth = 0
        while node is not None and depth < 12:
            depth += 1
            if node.type == "call_expression":
                fn = node.child_by_field_name("function")
                if fn is None:
                    return False
                if fn.type == "member_expression":
                    p = fn.child_by_field_name("property")
                    if p is not None and self._text(p, src) == "from":
                        a = node.child_by_field_name("arguments")
                        if a is not None and a.named_children:
                            table = self._string_literal_value(a.named_children[0], src)
                            if table in settings.flag_tables:
                                return True
                    node = fn.child_by_field_name("object")
                    continue
                node = fn
                continue
            if node.type == "member_expression":
                node = node.child_by_field_name("object")
                continue
            break
        return False

    def _supabase_rpc_descriptor(self, func_node: Node, args_node: Node, src: bytes) -> str | None:
        """For Supabase ``X.rpc('fn', {...})``, return ``"rpc('fn')"`` — a call to a
        Postgres stored function whose name is the first string-literal argument.

        No receiver check is needed: precision comes from the schema linker, which
        only creates an edge when ``'fn'`` matches a DBFunction declared in the
        Supabase generated types. A stray ``x.rpc('foo')`` on some other object
        won't match unless ``foo`` is a real declared function.
        """
        if func_node.type != "member_expression":
            return None
        prop = func_node.child_by_field_name("property")
        if prop is None or self._text(prop, src) != "rpc":
            return None
        named = args_node.named_children
        if not named or named[0].type != "string":
            return None
        fragments = [c for c in named[0].children if c.type == "string_fragment"]
        if len(fragments) != 1:
            return None
        name = self._text(fragments[0], src)
        if not name:
            return None
        return f"rpc('{name}')"

    def _supabase_from_descriptor(self, func_node: Node, src: bytes) -> str | None:
        """For Supabase/PostgREST ``X.from('table').verb(...)``, return
        ``"<verb>.from('table')"`` — quotes kept so the schema linker can tell a
        string-literal table access from a Drizzle identifier descriptor.

        Fires only when the table is a plain string literal and the verb chained
        directly after ``.from()`` is a PostgREST table verb. The receiver is
        checked so ``supabase.storage.from('bucket')`` (a storage bucket, not a
        table) and ``Buffer.from(...)``/``Array.from(...)`` never match.
        """
        if func_node.type != "member_expression":
            return None
        verb_node = func_node.child_by_field_name("property")
        verb = self._text(verb_node, src) if verb_node else None
        if verb not in self._POSTGREST_VERBS:
            return None
        from_call = func_node.child_by_field_name("object")
        if from_call is None or from_call.type != "call_expression":
            return None
        from_fn = from_call.child_by_field_name("function")
        if from_fn is None or from_fn.type != "member_expression":
            return None
        from_prop = from_fn.child_by_field_name("property")
        if from_prop is None or self._text(from_prop, src) != "from":
            return None
        receiver = from_fn.child_by_field_name("object")
        receiver_text = self._text(receiver, src) if receiver else None
        if not receiver_text:
            return None
        # `const storage = supabase.storage` is the common idiom, so a bare
        # `storage` receiver is treated as the storage API too.
        if receiver_text in ("Buffer", "Array") or receiver_text.rsplit(".", 1)[-1] == "storage":
            return None
        args_node = from_call.child_by_field_name("arguments")
        if args_node is None:
            return None
        named = args_node.named_children
        if len(named) != 1 or named[0].type != "string":
            return None
        fragments = [c for c in named[0].children if c.type == "string_fragment"]
        if len(fragments) != 1:
            return None
        table = self._text(fragments[0], src)
        if not table:
            return None
        return f"{verb}.from('{table}')"

    def _select_from_chain_name(self, func_node: Node, src: bytes) -> str | None:
        """For Drizzle ``db.select().from(table)``, return ``"select.from"``.

        The table is the argument to ``.from()`` but the read verb (``select``)
        lives in an earlier call of the chain, so a plain callee name would lose
        it. Fires only when ``.from()`` is called directly on a select-builder
        call — ``Array.from(x)`` and other ``.from()`` uses are not matched.
        """
        if func_node.type != "member_expression":
            return None
        prop = func_node.child_by_field_name("property")
        if not prop or self._text(prop, src) != "from":
            return None
        obj = func_node.child_by_field_name("object")
        if not obj or obj.type != "call_expression":
            return None
        inner_fn = obj.child_by_field_name("function")
        if inner_fn and self._get_method_name(inner_fn, src) in self._DRIZZLE_SELECT_METHODS:
            return "select.from"
        return None

    def _positional_arg_idents(self, args_node: Node, src: bytes) -> list[str]:
        """Return the text of positional identifier/member-expression arguments."""
        idents: list[str] = []
        for child in args_node.named_children:
            if child.type in ("identifier", "member_expression"):
                text = self._text(child, src)
                if text:
                    idents.append(text)
        return idents

    # ------------------------------------------------------------------
    # Error flow (throw)
    # ------------------------------------------------------------------

    def _extract_error_flow(self, node: Node, src: bytes) -> tuple[list[str], list[str]]:
        """Return (thrown, caught) exception type names. Only ``throw new X()``
        yields a type; JS/TS ``catch`` clauses can't name an exception type, so
        the caught list is always empty (kept for symmetry with Python)."""
        raises: list[str] = []
        self._walk_throws(node, src, raises)
        return list(dict.fromkeys(raises)), []

    def _walk_throws(self, node: Node, src: bytes, raises: list[str]) -> None:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "throw_statement":
                for child in cur.named_children:
                    if child.type == "new_expression":
                        ctor = child.child_by_field_name("constructor")
                        name = self._exception_ctor_name(ctor, src) if ctor is not None else None
                        if name:
                            raises.append(name)
                    break  # only the thrown expression
            children = cur.children
            if children:
                stack.extend(reversed(children))

    def _exception_ctor_name(self, node: Node, src: bytes) -> str | None:
        if node.type == "identifier":
            return self._text(node, src)
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            return self._text(prop, src) if prop is not None else None
        return None

    def _has_try(self, node: Node) -> bool:
        """True if the subtree contains a ``try`` statement (any error handling)."""
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "try_statement":
                return True
            children = cur.children
            if children:
                stack.extend(children)
        return False

    # ------------------------------------------------------------------
    # JSDoc extraction
    # ------------------------------------------------------------------

    def _extract_jsdoc(self, node: Node, src: bytes) -> str | None:
        """Look for a JSDoc comment immediately before the node."""
        if node.prev_named_sibling and node.prev_named_sibling.type == "comment":
            text = self._text(node.prev_named_sibling, src)
            if text.startswith("/**"):
                # Strip /** ... */ and leading *
                lines = text.split("\n")
                cleaned = []
                for line in lines:
                    line = line.strip()
                    line = line.lstrip("/*").rstrip("*/").strip()
                    if line:
                        cleaned.append(line)
                return " ".join(cleaned) if cleaned else None
        return None

    def _extract_module_docstring(self, root: Node, src: bytes) -> str | None:
        """Extract the leading comment block from a file as the module description.

        Looks for:
        - A JSDoc block (/** ... */) before any code, preferring @module/@fileoverview tags
        - A leading // comment block before any code
        - Skips license/copyright headers

        Truncates to 200 characters.
        """
        for child in root.children:
            if child.type == "comment":
                text = self._text(child, src)
                # Skip license/copyright headers
                lower = text.lower()
                if "license" in lower or "copyright" in lower:
                    continue
                if text.startswith("/**"):
                    # JSDoc block — extract meaningful content
                    cleaned = self._clean_jsdoc_for_module(text)
                    if cleaned:
                        return cleaned[:200]
                elif text.startswith("//"):
                    # Single-line comment block — take the first meaningful line
                    cleaned = text.lstrip("/").strip()
                    if cleaned:
                        return cleaned[:200]
            elif child.type in ("import_statement", "export_statement"):
                # Imports/exports before comments are fine — keep looking
                continue
            else:
                # Hit actual code — stop looking
                break
        return None

    @staticmethod
    def _clean_jsdoc_for_module(text: str) -> str | None:
        """Clean a JSDoc comment for use as a module description."""
        lines = text.split("\n")
        cleaned: list[str] = []
        for line in lines:
            line = line.strip().lstrip("/*").rstrip("*/").strip()
            if not line:
                continue
            # Prefer @module or @fileoverview content
            for tag in ("@module", "@fileoverview"):
                if line.startswith(tag):
                    content = line[len(tag) :].strip()
                    if content:
                        return content
            # Skip other JSDoc tags
            if line.startswith("@"):
                continue
            cleaned.append(line)
        return " ".join(cleaned) if cleaned else None

    # ------------------------------------------------------------------
    # Complexity
    # ------------------------------------------------------------------

    def _cyclomatic_complexity(self, node: Node) -> int:
        decision_types = {
            "if_statement",
            "else_clause",
            "for_statement",
            "for_in_statement",
            "while_statement",
            "do_statement",
            "switch_case",
            "catch_clause",
            "ternary_expression",
            "binary_expression",  # counted only for && and ||
        }
        count = 1
        count += self._count_decisions(node, decision_types)
        return count

    def _count_decisions(self, node: Node, types: set[str]) -> int:
        count = 0
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type in types:
                if cur.type == "binary_expression":
                    op = cur.child_by_field_name("operator")
                    if op and self._text(op, cur.text or b"") in ("&&", "||"):
                        count += 1
                else:
                    count += 1
            children = cur.children
            if children:
                stack.extend(children)
        return count

    # ------------------------------------------------------------------
    # Component detection
    # ------------------------------------------------------------------

    def _body_contains_jsx(self, root: Node, src: bytes, func: ParsedFunction) -> bool:
        """Check if a function body contains JSX return statements."""
        # Find the function's AST node by line range and check for JSX
        for node in self._iter_descendants(root):
            if node.type in ("return_statement", "parenthesized_expression"):
                line = node.start_point[0] + 1
                if func.start_line <= line <= func.end_line and self._subtree_has_jsx(node):
                    return True
            # Arrow functions with implicit JSX return
            if node.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
                line = node.start_point[0] + 1
                if func.start_line <= line <= func.end_line:
                    return True
        return False

    @staticmethod
    def _subtree_has_jsx(node: Node) -> bool:
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
                return True
            children = cur.children
            if children:
                stack.extend(children)
        return False

    @staticmethod
    def _iter_descendants(node: Node):
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            yield cur
            children = cur.children
            if children:
                stack.extend(reversed(children))

    # ------------------------------------------------------------------
    # Entry point detection
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_entry_point(func: ParsedFunction, file_path: str) -> str | None:
        """Classify a function's entry point reason, or return None if not an entry point.

        Returns the entry_point_reason string.
        """
        # Next.js page/route/layout exports (check before generic react_component)
        if _NEXTJS_PAGE_RE.search(file_path):
            if func.is_exported and func.name in (
                "default",
                "GET",
                "POST",
                "PUT",
                "DELETE",
                "PATCH",
                "HEAD",
                "OPTIONS",
                "generateMetadata",
                "generateStaticParams",
            ):
                return "nextjs_page"
            # Default exported component in a page file
            if func.is_exported and func.name and func.name[0].isupper():
                return "nextjs_page"

        # Storybook stories (check before generic react_component)
        if _STORYBOOK_RE.search(file_path) and func.is_exported:
            return "storybook_story"

        # React components — entry points by convention
        if func.is_component:
            return "react_component"

        # Serverless handler exports (AWS Lambda convention)
        if func.is_exported and func.name in _SERVERLESS_HANDLER_NAMES:
            return "serverless_handler"

        # Express/Hono-style route handler decorators
        for dec in func.decorators:
            if any(m in dec.lower() for m in ("get", "post", "put", "delete", "route")):
                return "route_handler"

        # Exported hooks in barrel files only
        # use* prefixed functions re-exported from index.{ts,js} are consumed by convention
        if (
            func.is_exported
            and func.name.startswith("use")
            and len(func.name) > 3
            and func.name[3].isupper()
            and re.search(r"(?:^|/)index\.[tj]sx?$", file_path)
        ):
            return "react_hook"

        # main() function
        if func.name == "main" and func.is_exported:
            return "main"

        return None

    def _detect_serve_entry_points(self, root: Node, src: bytes, file_path: str) -> set[str]:
        """Return the names of functions that are entry points via a serverless
        request handler (Supabase edge function or Cloudflare Worker/service).

        Gated to serverless entry files — the handler idioms (``serve``-prefixed
        calls, ``export default { fetch }`` or a wrapper thereof,
        ``addEventListener``) also appear in ordinary app code (a default-exported
        component, an HOC call), and marking those as entry points would corrupt
        dead-export/impact analysis repo-wide.

        If the handler is inline, the *named functions it calls* are the entry
        points; if it is a named reference (``serve(handleRequest)``), that name
        is the entry point. See :meth:`_find_edge_handler`.
        """
        entry = _serverless_entry(file_path)
        if entry is None:
            return set()
        handler_node, handler_ref = self._find_serverless_handler(root, src, entry[1])
        callees: set[str] = set()
        if handler_node is not None:
            self._collect_call_names(handler_node, src, callees)
        elif handler_ref:
            callees.add(handler_ref)
        return callees

    @staticmethod
    def _collect_call_names(node: Node, src: bytes, out: set[str]) -> None:
        """Iteratively collect function call names from a subtree."""
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "call_expression":
                func_node = cur.child_by_field_name("function")
                if func_node and func_node.type == "identifier":
                    out.add(src[func_node.start_byte : func_node.end_byte].decode(errors="replace"))
            children = cur.children
            if children:
                stack.extend(children)

    # ------------------------------------------------------------------
    # Supabase edge function handler + route extraction
    # ------------------------------------------------------------------
    #
    # Registration idioms recognised (all top-level in
    # supabase/functions/<name>/index.ts):
    #   serve(handler) / Deno.serve(handler)              - Deno std / native
    #   serveWithInstrumentation('name', handler)         - any wrapper whose name starts "serve"
    #   export default { fetch: handler | wrapper(...) }  - modern default-export form
    #   addEventListener('fetch', handler)                - service-worker form
    # The handler is either an inline arrow (synthesised into a Function so its
    # calls chain to the DB) or a named reference (linked by name in Phase 2).

    def _find_edge_handler(self, root: Node, src: bytes) -> tuple[Node | None, str | None]:
        """Locate a Supabase edge function's request handler from its top-level
        registration. Returns ``(inline_handler_node, named_handler)`` with
        exactly one set, or ``(None, None)`` if no registration is recognised.
        Scans only top-level statements — edge functions register at module scope.
        """
        for node in root.named_children:
            # export default { fetch: <handler> }  |  export default <handler>
            if node.type == "export_statement":
                for c in node.named_children:
                    if c.type in (
                        "object",
                        "arrow_function",
                        "function_expression",
                        "function",
                        "call_expression",
                        "identifier",
                    ):
                        found = self._unwrap_default_value(c, src)
                        if found != (None, None):
                            return found
                continue

            call = self._statement_call(node)
            if call is None:
                continue
            name = self._callee_name(call.child_by_field_name("function"), src)
            if name and name.lower().startswith("serve"):
                node2, ref2 = self._unwrap_handler(call, src)
                if node2 is not None:
                    return (node2, None)  # inline handler arg — trust any serve* wrapper
                # A named handler is trusted for the classic serve()/Deno.serve()
                # forms, or a wrapper keyed by a function-name string
                # (serveWithInstrumentation('name', handleRequest)) — but not a bare
                # `server(app)` / `serveData(collectMetrics)` whose first arg is the
                # value itself, nor `serveStatic('/x')` (no handler arg at all).
                if ref2 is not None and (name == "serve" or self._first_arg_is_string(call, src)):
                    return (None, ref2)
            elif name == "addEventListener":
                handler = self._event_listener_handler(call, "fetch", src)
                if handler is not None:
                    return self._unwrap_handler(handler, src)
        return (None, None)

    def _find_serverless_handler(self, root: Node, src: bytes, method: str) -> tuple[Node | None, str | None]:
        """The request handler for a serverless entry, by kind.

        - Supabase edge function (``POST``): the permissive edge finder
          (``serve``/``addEventListener``/``export default``/named ref) — the
          ``supabase/functions/`` path is unambiguous, so any handler shape there
          is a real handler.
        - Cloudflare Worker / service (``ALL``): STRICT — only a ``fetch``-bearing
          default export (an object, a wrapper call's ``{ fetch }`` object arg, or
          a resolved ``const``). ``workers/`` and ``services/`` are generic
          directories where a bare ``export default authService`` / factory call /
          plain function (an ordinary package entry) would otherwise fabricate a
          route; requiring a ``fetch`` member is the Cloudflare Worker contract.
        """
        if method != "POST":
            return self._find_worker_handler(root, src)
        return self._find_edge_handler(root, src)

    def _find_worker_handler(self, root: Node, src: bytes) -> tuple[Node | None, str | None]:
        """A Cloudflare Worker's request handler: the ``fetch`` member of the
        default export (directly, via a wrapper call's object arg, or via a
        resolved local const). Returns ``(None, None)`` when the default export
        has no ``fetch`` handler — a bare identifier / plain function / factory
        default is NOT a worker."""
        for node in root.named_children:
            if node.type == "export_statement":
                for c in node.named_children:
                    found = self._fetch_handler_from_value(c, root, src, 0)
                    if found != (None, None):
                        return found
        return (None, None)

    @staticmethod
    def _strip_type_wrapper(node: Node) -> Node:
        """Unwrap TS type wrappers around a value — ``x satisfies T``, ``x as T``,
        ``x!``, ``(x)`` — to the value itself (``{ fetch } satisfies ExportedHandler`` is a
        common way to type a Cloudflare Worker handler)."""
        while (
            node.type in ("satisfies_expression", "as_expression", "non_null_expression", "parenthesized_expression")
            and node.named_children
        ):
            node = node.named_children[0]
        return node

    def _fetch_handler_from_value(
        self, val: Node, root: Node, src: bytes, depth: int
    ) -> tuple[Node | None, str | None]:
        """Resolve an export-default value to its ``fetch`` handler, requiring a
        ``fetch`` member: an object → its ``fetch`` value; a call → the first arg
        (reversed) that yields one (``withSentry(opts, { fetch })``); an identifier
        → a resolved local const that yields one. Bounded to avoid a cyclic-const
        loop."""
        if depth > 4:
            return (None, None)
        val = self._strip_type_wrapper(val)
        if val.type == "object":
            fetch = self._object_pair_value(val, "fetch", src)
            return self._unwrap_handler(fetch, src) if fetch is not None else (None, None)
        if val.type == "call_expression":
            args = val.child_by_field_name("arguments")
            for cand in reversed(args.named_children if args else []):
                found = self._fetch_handler_from_value(cand, root, src, depth + 1)
                if found != (None, None):
                    return found
            return (None, None)
        if val.type == "identifier":
            resolved = self._resolve_local_const(root, self._text(val, src), src)
            if resolved is not None:
                return self._fetch_handler_from_value(resolved, root, src, depth + 1)
        return (None, None)

    def _unwrap_default_value(self, val: Node, src: bytes) -> tuple[Node | None, str | None]:
        """Unwrap an ``export default``-style value: an object literal → its
        ``fetch`` member; otherwise the value itself (arrow/function/wrapper-call/
        named ref) via :meth:`_unwrap_handler`."""
        if val.type == "object":
            fetch = self._object_pair_value(val, "fetch", src)
            return self._unwrap_handler(fetch, src) if fetch is not None else (None, None)
        return self._unwrap_handler(val, src)

    def _resolve_local_const(self, root: Node, name: str, src: bytes) -> Node | None:
        """The initializer value of a top-level ``const/let/var <name> = <value>``."""
        for node in root.named_children:
            decl = node.named_children[0] if node.type == "export_statement" and node.named_children else node
            if decl.type in ("lexical_declaration", "variable_declaration"):
                for declarator in decl.named_children:
                    if declarator.type == "variable_declarator":
                        nm = declarator.child_by_field_name("name")
                        if nm is not None and self._text(nm, src) == name:
                            return declarator.child_by_field_name("value")
        return None

    @staticmethod
    def _unwrap_to_call(node: Node) -> Node | None:
        """A call_expression, unwrapping a leading ``await``."""
        if node.type == "call_expression":
            return node
        if node.type == "await_expression":
            for c in node.named_children:
                if c.type == "call_expression":
                    return c
        return None

    @staticmethod
    def _statement_call(node: Node) -> Node | None:
        """The call_expression of a top-level statement, if any — handling a bare
        call, ``await serve(...)``, and ``const s = Deno.serve(...)``."""
        direct = TypeScriptParser._unwrap_to_call(node)
        if direct is not None:
            return direct
        if node.type == "expression_statement":
            for child in node.named_children:
                call = TypeScriptParser._unwrap_to_call(child)
                if call is not None:
                    return call
        if node.type == "lexical_declaration":
            for decl in node.named_children:
                if decl.type == "variable_declarator":
                    value = decl.child_by_field_name("value")
                    if value is not None:
                        call = TypeScriptParser._unwrap_to_call(value)
                        if call is not None:
                            return call
        return None

    def _callee_name(self, callee: Node | None, src: bytes) -> str | None:
        """Rightmost identifier of a call target: ``serve`` / ``Deno.serve`` → 'serve'."""
        if callee is None:
            return None
        if callee.type == "identifier":
            return self._text(callee, src)
        if callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            return self._text(prop, src) if prop else None
        return None

    # Argument handler types (an arg is never a method_definition). The inline set
    # additionally covers `method_definition` for the `{ async fetch(req){} }` form.
    _HANDLER_FN_TYPES = ("arrow_function", "function_expression", "function")
    _INLINE_HANDLER_TYPES = ("arrow_function", "function_expression", "function", "method_definition")

    def _unwrap_handler(self, expr: Node, src: bytes) -> tuple[Node | None, str | None]:
        """Resolve a handler expression to ``(inline_node, named)``.

        An arrow/function/method is the handler itself; a call contributes its
        handler argument — the *last function-typed* arg, since the handler is not
        always the final argument (``withSupabase(opts, fn)`` puts it last but
        ``serveWithInstrumentation('name', fn, {options})`` puts it in the
        middle) — or, for a config-object call (``serve({ fetch: fn })``), the
        object's ``fetch`` value; falling back to the last identifier/member arg (a
        named handler reference, ``serve(handleRequest)``). A bare
        identifier/member/shorthand is itself a named handler reference.
        """
        cur = expr
        while True:
            cur = self._strip_type_wrapper(cur)
            if cur.type in self._INLINE_HANDLER_TYPES:
                return (cur, None)
            if cur.type == "call_expression":
                args = cur.child_by_field_name("arguments")
                named = args.named_children if args else []
                for cand in reversed(named):
                    if cand.type in self._HANDLER_FN_TYPES:
                        return (cand, None)
                unwrapped: Node | None = None
                for cand in reversed(named):
                    if cand.type == "object":
                        val = self._object_pair_value(cand, "fetch", src)
                        if val is not None:
                            unwrapped = val
                            break
                if unwrapped is not None:
                    cur = unwrapped
                    continue
                for cand in reversed(named):
                    if cand.type in ("identifier", "member_expression"):
                        return (None, self._text(cand, src))
                return (None, None)
            if cur.type in ("identifier", "member_expression", "shorthand_property_identifier"):
                return (None, self._text(cur, src))
            return (None, None)

    def _object_pair_value(self, obj: Node, key: str, src: bytes) -> Node | None:
        """The handler node for ``<key>`` in an object literal, across the three
        member forms: ``{ fetch: fn }`` (pair → value), ``{ async fetch(){} }``
        (method_definition → the method itself), and ``{ fetch }`` (shorthand →
        the shorthand identifier, a named ref). Returns None if absent.
        """
        for member in obj.named_children:
            if member.type == "pair":
                k = member.child_by_field_name("key")
                if k is not None and self._object_key_text(k, src) == key:
                    return member.child_by_field_name("value")
            elif member.type == "method_definition":
                name = member.child_by_field_name("name")
                if name is not None and self._text(name, src) == key:
                    return member
            elif member.type == "shorthand_property_identifier" and self._text(member, src) == key:
                return member
        return None

    def _object_key_text(self, key: Node, src: bytes) -> str | None:
        """Property-key text, unwrapping a computed key (``['fetch']`` → 'fetch')."""
        if key.type == "computed_property_name":
            for c in key.named_children:
                if c.type == "string":
                    return self._string_value(c, src)
            return None
        return self._text(key, src).strip("'\"")

    def _first_arg_is_string(self, call: Node, src: bytes) -> bool:
        """True when the call's first argument is a string literal (a wrapper keyed
        by a function-name string, e.g. ``serveWithInstrumentation('name', fn)``)."""
        args = call.child_by_field_name("arguments")
        named = args.named_children if args else []
        return bool(named) and named[0].type == "string"

    def _event_listener_handler(self, call: Node, event: str, src: bytes) -> Node | None:
        """Second arg of ``addEventListener('<event>', handler)``, else None."""
        args = call.child_by_field_name("arguments")
        named = args.named_children if args else []
        if len(named) >= 2 and named[0].type == "string" and self._string_value(named[0], src) == event:
            return named[1]
        return None

    @staticmethod
    def _string_value(node: Node, src: bytes) -> str | None:
        """Text of a single-fragment string literal (``'fetch'`` → 'fetch')."""
        fragments = [c for c in node.children if c.type == "string_fragment"]
        if len(fragments) != 1:
            return None
        return src[fragments[0].start_byte : fragments[0].end_byte].decode(errors="replace")

    def _is_router_delegate(self, handler_ref: str) -> bool:
        """True when a named handler delegates to a framework app rather than being
        a real function — ``app.fetch`` (a member reference) or a bare router
        instance (``export default app`` where ``app`` is a detected Hono/Express
        router). Such a handler can never resolve to a Function, and the app's own
        routes are the real endpoints, so the directory envelope is skipped.
        """
        base = handler_ref.split(".")[0]
        return "." in handler_ref or base in getattr(self, "_dynamic_router_names", set())

    def _extract_serverless_routes(self, root: Node, src: bytes, file_path: str) -> list[ParsedRoute]:
        """Synthesize a route for a serverless entry file — a Supabase edge
        function (``POST /<name>``) or a Cloudflare Worker/service (``ALL /<name>``).

        The file's location IS the route, regardless of how the handler registers
        inside. An inline handler is synthesised into a Function (reusing the
        inline-handler machinery) so route → handler → …calls… → Model/DBFunction
        resolves; a named handler is linked by name in Phase 2.

        When the handler delegates to a framework app (``Deno.serve(app.fetch)``,
        ``export default app``), the app's own ``app.get(...)`` routes are the real
        endpoints, so the envelope is skipped to avoid a dangling or duplicate
        route. (Known limitation: a worker whose *inline* fetch handler forwards to
        an in-file router — ``export default { fetch: (req) => app.fetch(req) }``
        alongside ``app.get(...)`` — keeps both the ``ALL`` envelope and the app's
        routes, since the delegation is inside the handler body rather than the
        registration.)
        """
        entry = _serverless_entry(file_path)
        if entry is None:
            return []
        name, method = entry

        handler_node, handler_ref = self._find_serverless_handler(root, src, method)
        if handler_node is not None:
            synth = self._synthesize_arrow_handler(handler_node, src, method, f"/{name}", file_path)
            self._synth_route_handlers.append(synth)
            handler_name = synth.name
            line = handler_node.start_point[0] + 1
            end_line = handler_node.end_point[0] + 1
        elif handler_ref and not self._is_router_delegate(handler_ref):
            handler_name, line, end_line = handler_ref, 1, 0
        else:
            # No handler, or a delegate to a framework app (member ref like
            # app.fetch, or a bare router instance). Stay precise — emit no
            # envelope route; the app's own routes (if any) already cover it.
            return []

        return [
            ParsedRoute(
                method=method,
                path=f"/{name}",
                handler_name=handler_name,
                file_path=file_path,
                line=line,
                end_line=end_line,
            )
        ]

    # ------------------------------------------------------------------
    # TODO/FIXME extraction
    # ------------------------------------------------------------------

    def _extract_todos(self, root: Node, src: bytes) -> list[str]:
        """Extract TODO/FIXME/HACK comments from the AST."""
        todos: list[str] = []
        for node in self._iter_descendants(root):
            if node.type == "comment":
                text = self._text(node, src)
                m = _TODO_RE.search(text)
                if m:
                    tag = m.group(1).upper()
                    msg = m.group(2).strip().rstrip("*/").strip()
                    line = node.start_point[0] + 1
                    todos.append(f"{tag}(L{line}): {msg}" if msg else f"{tag}(L{line})")
        return todos

    # ------------------------------------------------------------------
    # Route extraction
    # ------------------------------------------------------------------

    def _extract_routes(self, root: Node, src: bytes, file_path: str) -> list[ParsedRoute]:
        """Extract HTTP route definitions from Express/Hono/Fastify patterns."""
        routes: list[ParsedRoute] = []

        # Detect router-like variable names by scanning for framework constructors
        # e.g. const health = new Hono<AppEnv>()  →  "health" is a router object
        self._dynamic_router_names = self._detect_router_variables(root, src)
        self._data_bindings = self._collect_data_bindings(root, src)
        # Inline arrow/function handlers synthesized during this call; drained by
        # parse_file into ParsedFile.functions so they become Function nodes.
        self._synth_route_handlers = []

        # Next.js app router convention: file path IS the route
        if _NEXTJS_PAGE_RE.search(file_path):
            route_path = self._nextjs_route_from_path(file_path)
            if route_path:
                # Check for route.ts (API route) with named exports
                if "/route." in file_path:
                    for node in root.children:
                        func = self._try_get_exported_func_name(node, src)
                        if func and func.upper() in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
                            routes.append(
                                ParsedRoute(
                                    method=func.upper(),
                                    path=route_path,
                                    handler_name=func,
                                    file_path=file_path,
                                    line=node.start_point[0] + 1,
                                )
                            )
                else:
                    # Page/layout component — a GET route served by the file's default
                    # export (the page component). Resolve its real name so HANDLES links
                    # the route to the component (enabling route -> component -> DB
                    # tracing); fall back to "default" (stays unlinked) for an anonymous
                    # or HOC-wrapped default export we can't name.
                    routes.append(
                        ParsedRoute(
                            method="GET",
                            path=route_path,
                            handler_name=self._default_export_name(root, src) or "default",
                            file_path=file_path,
                            line=1,
                        )
                    )

        # Express/Hono-style: router.get('/path', handler) or app.post('/path', ...)
        for node in self._iter_descendants(root):
            if node.type == "call_expression":
                route = self._try_parse_route_call(node, src, file_path)
                if route:
                    routes.append(route)

        # Serverless entry convention (Supabase edge functions, Cloudflare
        # Workers/services): the file's location IS the endpoint. Always attempt it
        # (a stray false framework route in the body must not suppress the real
        # one); _extract_serverless_routes itself skips the envelope when the
        # handler delegates to an internal Hono/Express app.
        routes.extend(self._extract_serverless_routes(root, src, file_path))

        # NestJS: @Controller(base) classes with @Get/@Post/... decorated methods
        routes.extend(self._extract_nestjs_routes(root, src, file_path))

        return routes

    _HTTP_VERB_DECORATORS = frozenset({"Get", "Post", "Put", "Delete", "Patch", "All", "Options", "Head"})

    @staticmethod
    def _join_route(base: str, sub: str) -> str:
        parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
        return "/" + "/".join(parts) if parts else "/"

    def _extract_nestjs_routes(self, root: Node, src: bytes, file_path: str) -> list[ParsedRoute]:
        """Synthesize routes from NestJS @Controller classes + @Get/@Post methods."""
        routes: list[ParsedRoute] = []
        for node in self._iter_descendants(root):
            if node.type not in ("class_declaration", "abstract_class_declaration"):
                continue
            base: str | None = None
            for deco in self._extract_decorators(node, src):
                if deco.split("(", 1)[0].strip() == "Controller":
                    arg = _DECORATOR_ARG_RE.search(deco)
                    base = arg.group(1) if arg else ""
                    break
            if base is None:
                continue  # not a NestJS controller
            body = node.child_by_field_name("body")
            if body is None:
                continue
            for child in body.children:
                if child.type != "method_definition":
                    continue
                for deco in self._extract_decorators(child, src):
                    verb = deco.split("(", 1)[0].strip()
                    if verb not in self._HTTP_VERB_DECORATORS:
                        continue
                    arg = _DECORATOR_ARG_RE.search(deco)
                    sub = arg.group(1) if arg else ""
                    name_node = child.child_by_field_name("name")
                    routes.append(
                        ParsedRoute(
                            method="ALL" if verb == "All" else verb.upper(),
                            path=self._join_route(base, sub),
                            handler_name=self._text(name_node, src) if name_node else "",
                            file_path=file_path,
                            line=child.start_point[0] + 1,
                            end_line=child.end_point[0] + 1,
                        )
                    )
                    break  # one HTTP verb per method
        return routes

    # Auth keywords for detecting auth middleware in .use() calls
    _AUTH_MW_KEYWORDS = AUTH_MIDDLEWARE_KEYWORDS

    # Calls that return the router they are called on, so a chain like
    # `Router().use(a).get('/x', h)` is one router. `basePath()` is left out: it
    # returns a router with a different prefix.
    _ROUTER_CHAIN_METHODS = frozenset(_ROUTE_METHODS | {"use", "route", "openapi", "on", "mount"})

    def _router_chain_base(self, node: Node | None, src: bytes) -> Node | None:
        """Walk ``X.use(...).get(...)`` back to ``X``: the expression the chain starts from."""
        while node is not None:
            if node.type == "parenthesized_expression":
                node = node.named_children[0] if node.named_children else None
                continue
            if node.type != "call_expression":
                return node
            func = node.child_by_field_name("function")
            if func is None or func.type != "member_expression":
                return node
            prop = func.child_by_field_name("property")
            if prop is None or self._text(prop, src) not in self._ROUTER_CHAIN_METHODS:
                return node
            node = func.child_by_field_name("object")
        return None

    def _is_router_constructor(self, node: Node, src: bytes) -> bool:
        """``new Hono()``, ``Router()``, ``express()``, ``express.Router()``."""
        if node.type == "new_expression":
            ctor = node.child_by_field_name("constructor")
            return ctor is not None and self._text(ctor, src).split("<")[0].lower() in _ROUTER_CONSTRUCTORS
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func is None or func.type not in ("identifier", "member_expression"):
                return False
            parts = self._text(func, src).split(".")
            return parts[0].lower() in _ROUTER_CONSTRUCTORS or parts[-1].lower() == "router"
        return False

    def _router_name_for(self, node: Node | None, src: bytes) -> str | None:
        """The router an expression refers to, or None if it is not a router.

        A variable bound to a router gives its lower-cased name; a router built in
        place (``export default Router().use('/api', api)``) gets a synthetic name
        from its position, so its uses, mounts, and routes still line up.
        """
        base = self._router_chain_base(node, src)
        if base is None:
            return None
        if base.type in ("new_expression", "call_expression"):
            if not self._is_router_constructor(base, src):
                return None
            named = getattr(self, "_chain_root_names", {}).get(base.start_byte)
            return named or f"<router@L{base.start_point[0] + 1}:{base.start_point[1] + 1}>"
        if base.type not in ("identifier", "member_expression", "this"):
            return None
        text = self._text(base, src).lower()
        name = text.split(".")[-1]
        dynamic: set[str] = getattr(self, "_dynamic_router_names", set())
        if base.type == "identifier" and name in getattr(self, "_non_router_names", set()) and name not in dynamic:
            return None
        return name if name in _ROUTER_OBJECT_NAMES or name in dynamic else None

    def _router_receiver(self, func_node: Node, src: bytes) -> str | None:
        """The router a ``x.get(...)`` / ``x.use(...)`` call is made on (not ``req.query`` / ``c.req``)."""
        return self._router_name_for(func_node.child_by_field_name("object"), src)

    def _middleware_names(self, node: Node, src: bytes) -> list[str]:
        """Names a ``.use()`` argument refers to, for the auth-keyword check.

        A bare reference gives its own name. A factory call (``requireAuth()``,
        ``every(verifyKey, loadApp)``) gives the factory and its identifier
        arguments. An inline ``(c, next) => ...`` gives every function it calls, so
        a wrapper that picks between two auth middlewares is still seen as auth.
        """
        name = self._resolve_call_name(node, src)
        if name:
            return [name]
        names: list[str] = []
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            fn_name = self._resolve_call_name(func, src) if func else None
            if fn_name:
                names.append(fn_name)
            args = node.child_by_field_name("arguments")
            for arg in args.children if args else []:
                arg_name = self._resolve_call_name(arg, src)
                if arg_name:
                    names.append(arg_name)
        elif node.type in ("arrow_function", "function_expression", "function"):
            for inner in self._iter_descendants(node):
                if inner.type == "call_expression":
                    func = inner.child_by_field_name("function")
                    fn_name = self._resolve_call_name(func, src) if func else None
                    if fn_name:
                        names.append(fn_name)
        return names

    def _use_path_patterns(self, node: Node, src: bytes) -> list[str] | None:
        """The path(s) a ``.use()`` argument stands for, or None when it is not a path.

        - a string literal: itself
        - a variable bound by an enclosing ``for (const p of ['/a', '/b'])``: each string,
          also when the loop runs over a ``const PATHS = ['/a', '/b']``
        - a ``const P = '/a'`` in the file: its value
        - a loop variable over anything else, or a parameter of an enclosing function:
          ``_UNKNOWN_PATH``, a path that cannot be known and matches no route
        """
        if node.type in ("string", "template_string"):
            return [self._text(node, src).strip("'\"`")]
        if node.type != "identifier":
            return None
        name = self._text(node, src)
        scope = node.parent
        while scope is not None:
            if scope.type == "for_in_statement":
                left = scope.child_by_field_name("left")
                if left is not None and self._text(left, src) == name:
                    values = self._string_list(scope.child_by_field_name("right"), src)
                    return values or [_UNKNOWN_PATH]
            if scope.type in (
                "function_declaration",
                "function_expression",
                "function",
                "arrow_function",
                "method_definition",
            ):
                params = scope.child_by_field_name("parameters")
                for param in params.named_children if params else []:
                    bound = self._text(param, src).split(":")[0].split("=")[0].strip().lstrip(".")
                    if bound == name:
                        return [_UNKNOWN_PATH]
            scope = scope.parent
        value = getattr(self, "_string_consts", {}).get(name)
        return [value] if value is not None else None

    def _string_list(self, node: Node | None, src: bytes) -> list[str] | None:
        """The strings of an array literal, or of a ``const`` bound to one; None otherwise."""
        if node is None:
            return None
        if node.type == "identifier":
            return getattr(self, "_string_arrays", {}).get(self._text(node, src))
        if node.type != "array":
            return None
        items = [c for c in node.named_children if c.type != "comment"]
        if not items or any(c.type != "string" for c in items):
            return None
        return [self._text(c, src).strip("'\"`") for c in items]

    def _mount_target(self, node: Node, src: bytes) -> tuple[str | None, bool]:
        """``(name, is_call)`` when an argument could be a mounted router: a bare
        identifier (``chat``) or a call to one (``makeRoutes()``)."""
        if node.type == "identifier":
            return self._text(node, src), False
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None and func.type == "identifier":
                return self._text(func, src), True
        return None, False

    def _extract_router_wiring(
        self, root: Node, src: bytes
    ) -> tuple[list[str], list[ParsedRouterUse], list[ParsedRouterMount]]:
        """Extract how routers are guarded and nested in this file.

        Records every ``.use()`` with the names its arguments refer to, and every
        possible sub-router mount:

        - Hono: ``v1.route('/chat', chat)``, ``admin.route('/', makeRoutes())``
        - Express: ``app.use(routes)``, ``api.use('/api', router)``,
          ``app.use('/admin', requireAuth, adminRouter)``. An identifier passed to
          ``.use()`` may be a router or a middleware; the pipeline keeps it as a
          mount only if it resolves to a router.

        Returns ``(auth path patterns, uses, mounts)``. The patterns (from names
        alone) feed the same-file check in Phase 1; uses and mounts carry the
        router and position so the pipeline can resolve middleware across files
        and carry a parent's auth and URL prefix down to mounted routers.
        """
        paths: list[str] = []
        uses: list[ParsedRouterUse] = []
        mounts: list[ParsedRouterMount] = []

        for node in self._iter_descendants(root):
            if node.type != "call_expression":
                continue
            func_node = node.child_by_field_name("function")
            if not func_node or func_node.type != "member_expression":
                continue
            prop = func_node.child_by_field_name("property")
            prop_name = self._text(prop, src) if prop else ""
            if prop is None or prop_name not in ("use", "route"):
                continue
            router = self._router_receiver(func_node, src)
            if router is None:
                continue
            args = node.child_by_field_name("arguments")
            if not args:
                continue
            arg_nodes = [c for c in args.named_children if c.type != "comment"]
            line, column = prop.start_point[0] + 1, prop.start_point[1] + 1

            if prop_name == "route":
                # parent.route('/prefix', child) or parent.route('/prefix', makeChild())
                if len(arg_nodes) != 2 or arg_nodes[0].type not in ("string", "template_string"):
                    continue
                child, is_call = self._mount_target(arg_nodes[1], src)
                if child is not None:
                    mounts.append(
                        ParsedRouterMount(
                            parent=router,
                            prefix=self._text(arg_nodes[0], src).strip("'\"`"),
                            child=child,
                            child_is_call=is_call,
                            line=line,
                            column=column,
                        )
                    )
                continue

            # .use([path], ...middleware or routers) — no path means every path. The path
            # may be a literal, or a variable bound to one or several literals
            # (`for (const path of ['/a', '/b']) app.use(path, mw)`).
            patterns = ["*"]
            mw_nodes = arg_nodes
            if arg_nodes:
                first = arg_nodes[0]
                bound = self._use_path_patterns(first, src)
                if bound is not None and (len(arg_nodes) > 1 or first.type in ("string", "template_string")):
                    patterns = bound
                    mw_nodes = arg_nodes[1:]
            names: list[str] = []
            inline_guard = False
            candidates: list[tuple[str, bool, list[str], bool]] = []  # (child, is_call, middleware before, guarded)
            for mw in mw_nodes:
                child, is_call = self._mount_target(mw, src)
                if child is not None:
                    candidates.append((child, is_call, list(names), inline_guard))
                names.extend(self._middleware_names(mw, src))
                if mw.type in ("arrow_function", "function_expression", "function") and self._detect_auth_guard(
                    mw, src
                ):
                    inline_guard = True
            for pattern in patterns:
                if pattern != _UNKNOWN_PATH:  # a router mounted at an unknown path cannot be placed
                    for child, is_call, before, guarded in candidates:
                        mounts.append(
                            ParsedRouterMount(
                                parent=router,
                                prefix="/" if pattern in ("*", "/*") else pattern,
                                child=child,
                                child_is_call=is_call,
                                line=line,
                                column=column,
                                middleware=before,
                                inline_guard=guarded,
                            )
                        )
                uses.append(
                    ParsedRouterUse(
                        router=router,
                        pattern=pattern,
                        line=line,
                        column=column,
                        middleware=names,
                        inline_guard=inline_guard,
                    )
                )
                # Names only: this list feeds the order-insensitive same-file check in
                # Phase 1. An inline guard is judged in the pipeline, against route order.
                if pattern != _UNKNOWN_PATH and any(auth_name_verdict(name, self._AUTH_MW_KEYWORDS) for name in names):
                    paths.append(pattern)

        return paths, uses, mounts

    # HTTP client factories whose return value is never a server router, even if
    # bound to a conventional router name like `api`.
    _CLIENT_FACTORY_CALLEES = frozenset(
        {
            "axios.create",
            "ky.create",
            "ky.extend",
            "ofetch.create",
            "wretch",
        }
    )

    def _detect_router_variables(self, root: Node, src: bytes) -> set[str]:
        """Detect variable names assigned from router/app framework constructors.

        Scans for patterns like:
        - ``const health = new Hono<AppEnv>()``
        - ``export const admin = new Hono()``  (an exported declaration)
        - ``const routes = new Hono()`` inside a factory function
        - ``const docs = new OpenAPIHono()``
        - ``const api = express()``, ``const router = Router()``
        - ``const api = Router().use(a).use(b)``  (a chain on a new router)

        Declarations are found at any depth: a router is as often built inside a
        ``function makeRoutes() { ... }`` factory or behind ``export`` as at the top
        level. Also records ``const x = createRoute({...})`` definitions in
        ``self._openapi_route_defs`` for ``router.openapi(x, handler)``, which
        constructor call each named chain starts from in ``self._chain_root_names``,
        and local variables explicitly bound to plain objects or HTTP clients in
        ``self._non_router_names``.
        """
        names: set[str] = set()
        non_routers: set[str] = set()
        self._openapi_route_defs: dict[str, Node] = {}
        self._chain_root_names: dict[int, str] = {}

        for decl in self._iter_descendants(root):
            if decl.type != "variable_declarator":
                continue
            name_node = decl.child_by_field_name("name")
            value_node = decl.child_by_field_name("value")
            if not name_node or not value_node or name_node.type != "identifier":
                continue
            unwrapped = self._strip_type_wrapper(value_node)
            if unwrapped.type == "object":
                non_routers.add(self._text(name_node, src).lower())
                continue
            if unwrapped.type == "call_expression":
                func = unwrapped.child_by_field_name("function")
                if func is not None:
                    callee = self._text(func, src)
                    if callee == "createRoute":
                        self._openapi_route_defs[self._text(name_node, src)] = unwrapped
                        continue
                    if callee.lower() in self._CLIENT_FACTORY_CALLEES:
                        non_routers.add(self._text(name_node, src).lower())
                        continue
            base = self._router_chain_base(value_node, src)
            if (
                base is not None
                and base.type in ("new_expression", "call_expression")
                and self._is_router_constructor(base, src)
            ):
                name = self._text(name_node, src).lower()
                names.add(name)
                self._chain_root_names[base.start_byte] = name

        self._non_router_names = non_routers
        return names

    def _extract_router_exports(self, root: Node, src: bytes) -> dict[str, str]:
        """Which routers this file exports, by export name (``"default"`` for a default export).

        Lets the pipeline tell ``import admin from './admin'`` (the default router)
        and ``import { chat } from './chat'`` (a named one) from an imported
        middleware with the same shape.
        """
        exports: dict[str, str] = {}
        routers: set[str] = getattr(self, "_dynamic_router_names", set())
        for node in root.children:
            if node.type != "export_statement":
                continue
            value = node.child_by_field_name("value")
            if value is not None and any(c.type == "default" for c in node.children):
                router = self._router_name_for(value, src)
                if router:
                    exports["default"] = router
                continue
            decl = node.child_by_field_name("declaration")
            if decl is not None and decl.type in ("lexical_declaration", "variable_declaration"):
                for d in decl.named_children:
                    name_node = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                    if name_node is not None and self._text(name_node, src).lower() in routers:
                        exports[self._text(name_node, src)] = self._text(name_node, src).lower()
                continue
            for clause in node.named_children:
                if clause.type != "export_clause":
                    continue
                for spec in clause.named_children:
                    if spec.type != "export_specifier":
                        continue
                    name_node = spec.child_by_field_name("name")
                    alias_node = spec.child_by_field_name("alias")
                    if name_node is not None and self._text(name_node, src).lower() in routers:
                        exports[self._text(alias_node or name_node, src)] = self._text(name_node, src).lower()
        return exports

    def _collect_string_bindings(self, root: Node, src: bytes) -> None:
        """``const P = '/x'`` and ``const PATHS = ['/a', '/b']`` / ``new Set(['/a'])`` anywhere in
        the file, for resolving ``.use(P, mw)`` paths and path exemptions in middleware."""
        self._string_consts: dict[str, str] = {}
        self._string_arrays: dict[str, list[str]] = {}
        for decl in self._iter_descendants(root):
            if decl.type != "variable_declarator":
                continue
            name_node = decl.child_by_field_name("name")
            value = decl.child_by_field_name("value")
            if name_node is None or value is None or name_node.type != "identifier":
                continue
            name = self._text(name_node, src)
            if value.type == "string":
                self._string_consts.setdefault(name, self._text(value, src).strip("'\"`"))
                continue
            if value.type == "new_expression":  # new Set([...])
                ctor = value.child_by_field_name("constructor")
                args = value.child_by_field_name("arguments")
                if ctor is None or self._text(ctor, src).split("<")[0] != "Set" or not args or not args.named_children:
                    continue
                value = args.named_children[0]
            values = self._string_list(value, src) if value.type == "array" else None
            if values is not None:
                self._string_arrays.setdefault(name, values)

    _PATH_READS = (".path", ".url", "pathname", "originalurl")

    def _detect_auth_exemptions(self, node: Node, src: bytes) -> list[str]:
        """Requests an auth check lets through before it checks: an
        ``if (...) return next()`` ahead of the rejecting branch whose condition tests
        the request path against literals, optionally narrowed by method.

        Recognized tests: ``PUBLIC.has(path)`` / ``.includes(path)`` against a const
        array or ``new Set([...])``, ``path === '/x'``, ``path.startsWith('/x/')``,
        ``c.req.method === 'GET'``, and a const in the function bound to one of these
        (``const read = method === 'GET' || method === 'HEAD'``), combined with
        ``&&`` and ``||``. A part of the condition that is none of these (a runtime
        flag) is assumed possibly true, so the routes it narrows count as exempt.
        Returns ``"METHODS PATTERN"`` strings, e.g. ``"GET,HEAD /public/info"``.
        """
        if not self._detect_auth_guard(node, src):
            return []
        ifs = [n for n in self._iter_descendants(node) if n.type == "if_statement"]

        def rejects(stmt: Node) -> bool:
            branch = stmt.child_by_field_name("consequence")
            return branch is not None and any(
                n.type == "number" and self._text(n, src) in _REJECT_STATUSES for n in self._iter_descendants(branch)
            )

        first_reject = next((stmt.start_byte for stmt in ifs if rejects(stmt)), None)
        if first_reject is None:
            return []
        locals_: dict[str, Node] = {}
        for decl in self._iter_descendants(node):
            if decl.type == "variable_declarator":
                name_node = decl.child_by_field_name("name")
                value = decl.child_by_field_name("value")
                if name_node is not None and value is not None and name_node.type == "identifier":
                    locals_.setdefault(self._text(name_node, src), value)

        exemptions: list[str] = []
        for stmt in ifs:
            if stmt.start_byte >= first_reject or rejects(stmt):
                continue
            branch = stmt.child_by_field_name("consequence")
            if (
                branch is None
                or "next(" not in self._code_text(branch, src)
                or "return" not in self._code_text(branch, src)
            ):
                continue
            condition = stmt.child_by_field_name("condition")
            for clause in self._exemption_clauses(condition, src, locals_, 0) if condition is not None else []:
                if clause is None:
                    continue
                methods, paths = clause
                if methods is None and paths is None:
                    continue
                method_text = ",".join(sorted(methods)) if methods else "*"
                for path in paths or ["*"]:
                    entry = f"{method_text} {path}"
                    if entry not in exemptions:
                        exemptions.append(entry)
        return exemptions

    def _exemption_clauses(
        self, node: Node | None, src: bytes, locals_: dict[str, Node], depth: int
    ) -> list[tuple[frozenset[str] | None, list[str] | None] | None]:
        """Disjunction of ``(methods, paths)`` clauses under which *node* is true. ``None``
        stands for a part that is not a path or method test."""
        Clause = tuple[frozenset[str] | None, list[str] | None] | None
        work: list[tuple[str, Node | None, int]] = [("EVAL", node, depth)]
        values: list[list[Clause]] = []

        while work:
            tag, cur, cur_depth = work.pop()
            if tag == "OR":
                rhs = values.pop()
                lhs = values.pop()
                clauses: list[Clause] = [c for c in lhs + rhs if c is not None]
                values.append(clauses or [None])
                continue
            if tag == "AND":
                rhs = values.pop()
                lhs = values.pop()
                if lhs == [None]:
                    values.append(rhs)
                    continue
                if rhs == [None]:
                    values.append(lhs)
                    continue
                combined: list[Clause] = []
                for a in lhs:
                    for b in rhs:
                        if a is None or b is None:
                            combined.append(a or b)
                            continue
                        methods = a[0] & b[0] if a[0] is not None and b[0] is not None else (a[0] or b[0])
                        if a[1] is not None and b[1] is not None:
                            paths: list[str] | None = [p for p in a[1] if p in b[1]]
                        else:
                            paths = a[1] if a[1] is not None else b[1]
                        if methods == frozenset() or paths == []:
                            continue  # can never be true together
                        combined.append((methods, paths))
                values.append(combined or [None])
                continue

            while cur is not None and cur.type == "parenthesized_expression":
                cur = cur.named_children[0] if cur.named_children else None
            if cur is None or cur_depth > 4:
                values.append([None])
                continue
            if cur.type == "identifier" and self._text(cur, src) in locals_:
                work.append(("EVAL", locals_[self._text(cur, src)], cur_depth + 1))
                continue
            if cur.type == "binary_expression":
                op = cur.child_by_field_name("operator")
                op_text = self._text(op, src) if op is not None else ""
                left = cur.child_by_field_name("left")
                right = cur.child_by_field_name("right")
                if op_text == "||":
                    work.append(("OR", None, cur_depth))
                    work.append(("EVAL", right, cur_depth))
                    work.append(("EVAL", left, cur_depth))
                    continue
                if op_text == "&&":
                    work.append(("AND", None, cur_depth))
                    work.append(("EVAL", right, cur_depth))
                    work.append(("EVAL", left, cur_depth))
                    continue
                if op_text in ("===", "=="):
                    matched: list[Clause] | None = None
                    for one, other in ((left, right), (right, left)):
                        if one is None or other is None or other.type != "string":
                            continue
                        literal = self._text(other, src).strip("'\"`")
                        text = self._code_text(one, src).lower()
                        if text.endswith(".method"):
                            matched = [(frozenset({literal.upper()}), None)]
                            break
                        if any(marker in text for marker in self._PATH_READS):
                            matched = [(None, [literal])]
                            break
                    values.append(matched if matched is not None else [None])
                    continue
                values.append([None])
                continue
            if cur.type == "call_expression":
                func = cur.child_by_field_name("function")
                args = cur.child_by_field_name("arguments")
                arg_vals = [a for a in args.named_children if a.type != "comment"] if args else []
                if func is None or func.type != "member_expression" or not arg_vals:
                    values.append([None])
                    continue
                prop = func.child_by_field_name("property")
                obj = func.child_by_field_name("object")
                method = self._text(prop, src) if prop is not None else ""
                arg_text = self._code_text(arg_vals[0], src).lower()
                if method in ("has", "includes") and obj is not None and obj.type == "identifier":
                    listed = getattr(self, "_string_arrays", {}).get(self._text(obj, src))
                    if listed and any(marker in arg_text for marker in self._PATH_READS):
                        values.append([(None, list(listed))])
                        continue
                if (
                    method == "startsWith"
                    and obj is not None
                    and arg_vals[0].type == "string"
                    and any(marker in self._code_text(obj, src).lower() for marker in self._PATH_READS)
                ):
                    prefix = self._text(arg_vals[0], src).strip("'\"`").rstrip("/")
                    values.append([(None, [f"{prefix}/*" if prefix else "*"])])
                    continue
            values.append([None])

        return values[-1] if values else [None]

    def _detect_auth_guard(self, node: Node, src: bytes) -> bool:
        """True when the code rejects with 401 or 403 in a branch whose condition
        depends on a request credential: an authentication check, whatever it is
        called (``operatorOnly``, a webhook handler that verifies a signature).

        A credential is a cookie, or a request header whose name marks one
        (``_CREDENTIAL_HEADER_PARTS``: ``Authorization``, ``X-Api-Key``, a signature or
        session header, ...). The condition may read it directly, or test a variable assigned from it
        (``const token = req.headers.authorization; if (!token) ...``, followed one
        step further, ``const user = verify(token)``). That keeps a login handler that
        answers 401 to a wrong password in the body, and an Origin or app-id check
        that answers 403, from counting as authentication.
        """
        # Cheap prefilter on the raw source: almost no function mentions both.
        raw = self._text(node, src).lower()
        if ("401" not in raw and "403" not in raw) or not any(marker in raw for marker in _CREDENTIAL_READS):
            return False

        reads = [n for n in self._iter_descendants(node) if self._is_credential_read(n, src)]
        if not reads:
            return False
        read_spans = [(n.start_byte, n.end_byte) for n in reads]

        def contains_read(target: Node) -> bool:
            return any(target.start_byte <= start and end <= target.end_byte for start, end in read_spans)

        tainted: set[str] = set()
        declarators = [n for n in self._iter_descendants(node) if n.type == "variable_declarator"]
        for _ in range(2):  # the read itself, then one assignment further
            for decl in declarators:
                name_node = decl.child_by_field_name("name")
                value = decl.child_by_field_name("value")
                if name_node is None or value is None or name_node.type != "identifier":
                    continue
                if contains_read(value) or any(
                    n.type == "identifier" and self._text(n, src) in tainted for n in self._iter_descendants(value)
                ):
                    tainted.add(self._text(name_node, src))

        for inner in self._iter_descendants(node):
            if inner.type != "if_statement":
                continue
            branch = inner.child_by_field_name("consequence")
            condition = inner.child_by_field_name("condition")
            if branch is None or condition is None:
                continue
            if not any(
                n.type == "number" and self._text(n, src) in _REJECT_STATUSES for n in self._iter_descendants(branch)
            ):
                continue
            if contains_read(condition) or any(
                n.type == "identifier" and self._text(n, src) in tainted for n in self._iter_descendants(condition)
            ):
                return True
        return False

    def _is_credential_read(self, node: Node, src: bytes) -> bool:
        """A read of a cookie, or of a request header that can carry a credential.

        Recognizes ``c.req.header('x')``, ``req.get('x')``, ``req.header('x')``,
        ``request.headers.get('x')``, ``getHeader('x')``, ``req.headers.x``,
        ``req.headers['x']``, ``getCookie(c, 'x')``, ``req.cookies``. A header given by
        a constant rather than a literal counts: its name is unknown.
        """

        def header_name(args: Node | None, index: int = 0) -> str | None:
            values = [a for a in args.named_children if a.type != "comment"] if args else []
            if len(values) <= index:
                return None
            arg = values[index]
            return self._text(arg, src).strip("'\"`").lower() if arg.type == "string" else None

        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func is None:
                return False
            callee = self._text(func, src).lower()
            args = node.child_by_field_name("arguments")
            if callee.endswith(("getcookie", ".cookie", ".signedcookie")):
                return True
            obj = func.child_by_field_name("object") if func.type == "member_expression" else None
            obj_text = self._text(obj, src).lower() if obj is not None else ""
            is_header_call = (
                callee.endswith((".header", "getheader"))
                or callee.endswith(".headers.get")
                or (callee.endswith(".get") and obj_text.split(".")[-1] in ("req", "request"))
            )
            if not is_header_call:
                return False
            name = header_name(args)
            return name is None or any(part in name for part in _CREDENTIAL_HEADER_PARTS)
        if node.type in ("member_expression", "subscript_expression"):
            obj = node.child_by_field_name("object")
            if obj is None:
                return False
            obj_text = self._text(obj, src).lower()
            if node.type == "member_expression" and self._text(node, src).lower().endswith(
                (".cookies", ".signedcookies")
            ):
                return True
            if not obj_text.endswith(".headers"):
                return False
            if node.type == "member_expression":
                prop = node.child_by_field_name("property")
                name = self._text(prop, src).lower() if prop is not None else None
                if name == "get":  # `.headers.get(...)` is handled as a call
                    return False
            else:
                index = node.child_by_field_name("index")
                name = (
                    self._text(index, src).strip("'\"`").lower()
                    if index is not None and index.type == "string"
                    else None
                )
            return name is None or any(part in name for part in _CREDENTIAL_HEADER_PARTS)
        return False

    def _code_text(self, node: Node, src: bytes) -> str:
        """A node's source with string literals and comments blanked, so prose like
        ``'missing authorization credentials'`` is not read as code."""
        chunk = bytearray(src[node.start_byte : node.end_byte])
        for inner in self._iter_descendants(node):
            if inner.type in ("string", "template_string", "comment"):
                start, end = inner.start_byte - node.start_byte, inner.end_byte - node.start_byte
                chunk[start:end] = b" " * (end - start)
        return chunk.decode("utf-8", errors="replace")

    def _collect_dispatch_tables(self, root: Node, src: bytes) -> dict[str, list[str]]:
        """Module-level objects whose values are references: ``const handlers = { a: onA, b }``.

        Maps the variable to the names it holds, so ``handlers[kind](x)`` can be
        linked to each function it may call.
        """
        tables: dict[str, list[str]] = {}
        for stmt in root.children:
            decl = stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
            if decl is None or decl.type not in ("lexical_declaration", "variable_declaration"):
                continue
            for d in decl.named_children:
                if d.type != "variable_declarator":
                    continue
                name_node = d.child_by_field_name("name")
                value = d.child_by_field_name("value")
                while value is not None and value.type in (
                    "as_expression",
                    "satisfies_expression",
                    "parenthesized_expression",
                ):
                    value = value.named_children[0] if value.named_children else None
                if name_node is None or value is None or value.type != "object":
                    continue
                targets: list[str] = []
                for member in value.named_children:
                    if member.type == "pair":
                        target = member.child_by_field_name("value")
                        if target is not None and target.type == "identifier":
                            targets.append(self._text(target, src))
                    elif member.type == "shorthand_property_identifier":
                        targets.append(self._text(member, src))
                if targets:
                    tables[self._text(name_node, src)] = targets
        return tables

    def _extract_dispatch_calls(self, node: Node, src: bytes) -> list[str]:
        """Names reachable through a dispatch-table call in this body (``handlers[kind](x)``)."""
        tables: dict[str, list[str]] = getattr(self, "_dispatch_tables", {})
        if not tables:
            return []
        found: list[str] = []
        for inner in self._iter_descendants(node):
            if inner.type != "call_expression":
                continue
            func = inner.child_by_field_name("function")
            if func is None or func.type != "subscript_expression":
                continue
            obj = func.child_by_field_name("object")
            if obj is None or obj.type != "identifier":
                continue
            for target in tables.get(self._text(obj, src), []):
                if target not in found:
                    found.append(target)
        return found

    def _is_test_file(self, file_path: str, root: Node, src: bytes) -> bool:
        """Test location or suffix (``__tests__/``, ``test/``, ``.test.ts``), or a
        ``test-*.ts`` / ``spec-*.ts`` file that actually contains top-level test blocks."""
        normalized = file_path.replace("\\", "/")
        if _TEST_FILE_RE.search(normalized):
            return True
        if not _TEST_NAMED_FILE_RE.search(normalized):
            return False
        for stmt in root.children:
            if stmt.type != "expression_statement" or not stmt.named_children:
                continue
            call = stmt.named_children[0]
            func = call.child_by_field_name("function") if call.type == "call_expression" else None
            if func is not None and self._text(func, src).split(".")[0] in _TEST_BLOCK_FUNCTIONS:
                return True
        return False

    def _openapi_route_spec(self, node: Node, src: bytes) -> tuple[str, str] | None:
        """``(method, path)`` of a ``createRoute({ method, path, ... })`` definition
        (@hono/zod-openapi), given the call itself or an identifier bound to one."""
        if node.type == "identifier":
            bound = getattr(self, "_openapi_route_defs", {}).get(self._text(node, src))
            if bound is None:
                return None
            node = bound
        if node.type != "call_expression":
            return None
        func = node.child_by_field_name("function")
        if not func or self._text(func, src) != "createRoute":
            return None
        args = node.child_by_field_name("arguments")
        spec = next((c for c in args.children if c.type == "object"), None) if args else None
        if spec is None:
            return None
        method: str | None = None
        path: str | None = None
        for pair in spec.children:
            if pair.type != "pair":
                continue
            key = pair.child_by_field_name("key")
            value = pair.child_by_field_name("value")
            if not key or not value or value.type not in ("string", "template_string"):
                continue
            key_text = self._text(key, src).strip("'\"")
            value_text = self._text(value, src).strip("'\"`")
            if key_text == "method":
                method = value_text.lower()
            elif key_text == "path":
                path = value_text
        if method in _ROUTE_METHODS and path and path.startswith("/"):
            return method, path
        return None

    def _try_parse_route_call(self, node: Node, src: bytes, file_path: str) -> ParsedRoute | None:
        """Try to parse a call like ``router.get('/users', handler)`` or
        ``router.openapi(createRoute({ method: 'get', path: '/users' }), handler)``."""
        func_node = node.child_by_field_name("function")
        if not func_node or func_node.type != "member_expression":
            return None

        # The method name first: it is the cheap test, and most member calls fail it.
        prop = func_node.child_by_field_name("property")
        if not prop:
            return None
        method_name = self._text(prop, src).lower()
        if method_name not in _ROUTE_METHODS and method_name != "openapi":
            return None

        # Only match router-like objects, not request/response objects
        router = self._router_receiver(func_node, src)
        if router is None:
            return None

        args = node.child_by_field_name("arguments")
        if not args:
            return None
        arg_nodes = [c for c in args.children if c.type not in (",", "(", ")")]
        if not arg_nodes:
            return None

        path_arg: str | None = None
        if method_name == "openapi":
            spec = self._openapi_route_spec(arg_nodes[0], src)
            if spec is None:
                return None
            method_name, path_arg = spec
        elif arg_nodes[0].type in ("string", "template_string"):
            # Route path — must be a string starting with /
            val = self._text(arg_nodes[0], src).strip("'\"`")
            if val.startswith("/"):
                path_arg = val
        if not path_arg:
            return None

        middleware: list[str] = []
        callback_nodes = arg_nodes[1:]
        if method_name != "openapi" and not self._is_route_registration(node, callback_nodes, src):
            return None
        # Express also takes handlers in arrays (`[requireAuth, listUsers]`): each
        # element is a callback in its own right.
        callback_nodes = self._flatten_handler_arrays(callback_nodes, src)

        # The last callback argument is the route handler; earlier callbacks are
        # middleware. An inline arrow/function handler is synthesized into a
        # Function node (the callback is otherwise anonymous and never linked).
        handler_name = None
        if callback_nodes:
            *middleware_nodes, handler_node = callback_nodes
            for mw in middleware_nodes:
                mw_name = self._resolve_call_name(mw, src)
                if not mw_name and mw.type == "call_expression":
                    # A middleware factory, `passport.authenticate('jwt')` or
                    # `requireRole('admin')`: named by the function it calls.
                    factory = mw.child_by_field_name("function")
                    mw_name = self._resolve_call_name(factory, src) if factory is not None else None
                if mw_name:
                    middleware.append(mw_name)
            if handler_node.type in ("arrow_function", "function_expression", "function"):
                synth = self._synthesize_arrow_handler(handler_node, src, method_name, path_arg, file_path)
                handler_name = synth.name
                self._synth_route_handlers.append(synth)
            else:
                handler_name = self._resolve_call_name(handler_node, src)

        return ParsedRoute(
            method=method_name.upper(),
            path=path_arg,
            handler_name=handler_name or "<anonymous>",
            file_path=file_path,
            # The method name's position, not the call's: every call in a chain
            # (`Router().get(...).post(...)`) starts where the chain starts.
            line=prop.start_point[0] + 1,
            column=prop.start_point[1] + 1,
            end_line=node.end_point[0] + 1,
            middleware=middleware,
            router=router,
        )

    # Values a route handler never is: an argument of one of these kinds is request
    # data, as in a client call `api.post('/v1/people', { name })` or `new FormData()`.
    _DATA_VALUE_TYPES = frozenset(
        {
            "object",
            "array",
            "string",
            "template_string",
            "number",
            "true",
            "false",
            "null",
            "undefined",
            "binary_expression",
            "unary_expression",
            "await_expression",
            "new_expression",
        }
    )

    # Pure data-producing built-in calls that never return an HTTP route handler.
    _DATA_CALL_NAMES = frozenset(
        {
            "JSON.stringify",
            "JSON.parse",
            "Object.assign",
            "Object.fromEntries",
            "Object.keys",
            "Object.values",
            "Object.entries",
            "Array.from",
            "structuredClone",
            "encodeURIComponent",
            "encodeURI",
            "String",
            "Number",
            "Boolean",
            "BigInt",
            "Date.now",
        }
    )

    _PROMISE_CHAIN_METHODS = frozenset({"then", "catch", "finally"})

    def _is_route_registration(self, call: Node, callback_nodes: list[Node], src: bytes) -> bool:
        """Whether ``x.get('/path', ...)`` registers a route rather than calling an API.

        A client wrapper looks the same (``api.get('/v1/people')``,
        ``api.post('/v1/people', body)``), so a registration must pass a handler as
        its last argument, and its result is never awaited or Promise-chained
        (``.then()`` / ``.catch()`` / ``.finally()``). The last argument is a
        handler when it is a function, a call (a factory or wrapper, not a pure data
        built-in like ``JSON.stringify``), a member on a non-data receiver
        (``controller.create``), a spread, an array of handlers, or a name not bound
        in this file to data: an enclosing function parameter (plain or destructured),
        a ``for...of`` variable, an array destructuring (``const [form] = useState()``),
        or a ``const`` holding a data expression.
        Known limit: an awaited registration (``await app.get(...)`` in an async
        setup) is not read as a route.
        """
        if not callback_nodes:
            return False
        expr = call
        parent = call.parent
        while parent is not None and parent.type == "parenthesized_expression":
            expr = parent
            parent = parent.parent
        if parent is not None and parent.type == "await_expression":
            return False
        if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == expr:
            prop = parent.child_by_field_name("property")
            if prop is not None and self._text(prop, src) in self._PROMISE_CHAIN_METHODS:
                return False
        return self._is_handler_value(callback_nodes[-1], src)

    def _is_data_call(self, node: Node, src: bytes) -> bool:
        """Whether a ``call_expression`` is a built-in that always returns data."""
        if node.type != "call_expression":
            return False
        func = node.child_by_field_name("function")
        return func is not None and self._text(func, src) in self._DATA_CALL_NAMES

    def _member_root(self, node: Node) -> Node:
        """Walk ``a.b[0]?.c`` down to its base expression ``a``."""
        cur = self._strip_type_wrapper(node)
        while cur.type in ("member_expression", "subscript_expression"):
            obj = cur.child_by_field_name("object")
            if obj is None:
                break
            cur = self._strip_type_wrapper(obj)
        return cur

    def _is_handler_value(self, node: Node, src: bytes) -> bool:
        """Whether an argument can be a route handler (see :meth:`_is_route_registration`).
        An array is a handler list (Express ``[requireAuth, listUsers]``) when every
        element is one; an array of literals is request data."""
        stack: list[Node] = [node]
        while stack:
            cur = self._strip_type_wrapper(stack.pop())
            if cur.type == "array":
                items = [c for c in cur.named_children if c.type != "comment"]
                if not items:
                    return False
                stack.extend(reversed(items))
                continue
            if cur.type in self._DATA_VALUE_TYPES:
                return False
            if cur.type == "call_expression":
                if self._is_data_call(cur, src):
                    return False
                continue
            if cur.type == "ternary_expression":
                consequence = cur.child_by_field_name("consequence")
                alternative = cur.child_by_field_name("alternative")
                if consequence is None or alternative is None:
                    return False
                stack.append(alternative)
                stack.append(consequence)
                continue
            if cur.type in ("member_expression", "subscript_expression"):
                root_obj = self._member_root(cur)
                if root_obj.type == "identifier":
                    if self._bound_to_data(root_obj, src):
                        return False
                elif self._is_data_literal(root_obj, src):
                    return False
                continue
            if cur.type == "identifier":
                if self._bound_to_data(cur, src):
                    return False
                continue
        return True

    def _flatten_handler_arrays(self, nodes: list[Node], src: bytes) -> list[Node]:
        """Replace each handler-list array among a route's callbacks with its elements."""
        flat: list[Node] = []
        # Each entry is (node, already_verified_handler_array_element)
        stack: list[tuple[Node, bool]] = [(n, False) for n in reversed(nodes)]
        while stack:
            cur, verified = stack.pop()
            inner = self._strip_type_wrapper(cur)
            if inner.type == "array" and (verified or self._is_handler_value(inner, src)):
                items = [c for c in inner.named_children if c.type != "comment"]
                for item in reversed(items):
                    stack.append((item, True))
            else:
                flat.append(cur)
        return flat

    def _binding_names(self, node: Node | None, src: bytes) -> set[str]:
        """Identifiers bound by a parameter or destructuring pattern."""
        names: set[str] = set()
        if node is None:
            return names
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type in ("identifier", "shorthand_property_identifier_pattern"):
                names.add(self._text(cur, src))
            elif cur.type in ("required_parameter", "optional_parameter"):
                pat = cur.child_by_field_name("pattern")
                if pat is not None:
                    stack.append(pat)
            elif cur.type in ("assignment_pattern", "object_assignment_pattern"):
                left = cur.child_by_field_name("left")
                if left is not None:
                    stack.append(left)
            elif cur.type == "pair_pattern":
                val = cur.child_by_field_name("value")
                if val is not None:
                    stack.append(val)
            elif cur.type in ("object_pattern", "array_pattern", "rest_pattern"):
                stack.extend(cur.named_children)
        return names

    def _bound_to_data(self, ident: Node, src: bytes) -> bool:
        """Whether a name passed as a route's last argument is bound to data, not a
        handler: an enclosing function's parameter or ``for...of`` variable (plain or
        destructured), or (when no function, import or other value in the file shares
        the name) an array destructuring or a ``const`` holding a data expression."""
        name = self._text(ident, src)
        scope = ident.parent
        while scope is not None:
            if scope.type == "for_in_statement" and name in self._binding_names(scope.child_by_field_name("left"), src):
                return True
            if scope.type in (
                "function_declaration",
                "generator_function_declaration",
                "function_expression",
                "function",
                "generator_function",
                "arrow_function",
                "method_definition",
            ):
                params = scope.child_by_field_name("parameters")
                if (
                    params is None
                    and scope.type == "arrow_function"
                    and name in self._binding_names(scope.child_by_field_name("parameter"), src)
                ):
                    return True
                for param in params.named_children if params else []:
                    if name in self._binding_names(param, src):
                        return True
            scope = scope.parent
        data, callable_ = getattr(self, "_data_bindings", (set(), set()))
        return name in data and name not in callable_

    def _is_data_literal(self, node: Node, src: bytes) -> bool:
        """A ``const`` value that holds data: a literal, a ``new`` expression, a pure
        data call (``JSON.stringify``), a ternary whose branches both hold data, or an
        array that is empty or holds a data literal. An array of names or functions
        (``const guards = [auth, check]``) may be a handler list, so it does not count."""
        # Short-circuiting iterative evaluator for mixed ANY (array) / ALL (ternary) trees.
        frames: list[tuple[str, list[Node], int]] = []
        cur: Node | None = node
        result: bool | None = None
        while True:
            if cur is not None:
                if cur.type == "array":
                    items = [c for c in cur.named_children if c.type != "comment"]
                    if not items:
                        result = True
                    else:
                        frames.append(("ANY", items, 1))
                        cur = self._strip_type_wrapper(items[0])
                        continue
                elif cur.type == "call_expression":
                    result = self._is_data_call(cur, src)
                elif cur.type == "ternary_expression":
                    consequence = cur.child_by_field_name("consequence")
                    alternative = cur.child_by_field_name("alternative")
                    if consequence is None or alternative is None:
                        result = False
                    else:
                        frames.append(("ALL", [consequence, alternative], 1))
                        cur = self._strip_type_wrapper(consequence)
                        continue
                else:
                    result = cur.type in self._DATA_VALUE_TYPES
                cur = None

            assert result is not None
            if not frames:
                return result
            mode, items, idx = frames[-1]
            if mode == "ANY":
                if result:
                    frames.pop()
                    continue
                if idx < len(items):
                    frames[-1] = (mode, items, idx + 1)
                    cur = self._strip_type_wrapper(items[idx])
                    result = None
                else:
                    frames.pop()
                    result = False
            else:
                if not result:
                    frames.pop()
                    continue
                if idx < len(items):
                    frames[-1] = (mode, items, idx + 1)
                    cur = self._strip_type_wrapper(items[idx])
                    result = None
                else:
                    frames.pop()
                    result = True

    def _collect_data_bindings(self, root: Node, src: bytes) -> tuple[set[str], set[str]]:
        """``(names bound to data, names bound to anything else)`` across the file, for
        :meth:`_bound_to_data`. Imports and function declarations count as the second."""
        data: set[str] = set()
        other: set[str] = set()
        for node in self._iter_descendants(root):
            if node.type == "variable_declarator":
                name_node = node.child_by_field_name("name")
                value = node.child_by_field_name("value")
                if name_node is None:
                    continue
                if name_node.type == "array_pattern":
                    data.update(self._binding_names(name_node, src))
                elif name_node.type == "identifier":
                    if value is not None and self._is_data_literal(self._strip_type_wrapper(value), src):
                        data.add(self._text(name_node, src))
                    else:
                        other.add(self._text(name_node, src))
            elif node.type in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    other.add(self._text(name_node, src))
            elif node.type in ("import_specifier", "namespace_import", "import_clause"):
                for c in node.named_children:
                    if c.type == "identifier":
                        other.add(self._text(c, src))
        return data, other

    def _synthesize_arrow_handler(
        self, node: Node, src: bytes, method: str, path: str, file_path: str
    ) -> ParsedFunction:
        """Create a Function for an inline route-handler callback.

        Express/Hono handlers are usually inline arrows — ``app.get('/x', (c) => …)``
        — that never become Function nodes, so route→handler→callee/model tracing
        dead-ends. This synthesizes a named entry-point Function for the callback,
        capturing the calls it makes, so the route HANDLES a real, traceable node.
        """
        body = node.child_by_field_name("body")
        name = f"{method.upper()} {path}"
        binding_uses = self._extract_binding_uses(node, src) if body else []
        raises, catches = self._extract_error_flow(body, src) if body else ([], [])
        has_error_handling = self._has_try(body) if body else False
        self._func_byte_spans.append((node.start_byte, node.end_byte))
        return ParsedFunction(
            name=name,
            qualified_name=f"{file_path}::{name}",
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=f"{name} (inline handler)",
            is_async=self._text(node, src).lstrip().startswith("async"),
            is_entry_point=True,
            entry_point_reason="route_handler",
            visibility="public",
            complexity=self._cyclomatic_complexity(body) if body else 1,
            calls=self._extract_calls(body, src) if body else [],
            renders=self._extract_renders(body, src) if body else [],
            calls_with_args=self._extract_call_arg_refs(body, src) if body else [],
            raises=raises,
            catches=catches,
            has_error_handling=has_error_handling,
            auth_guard=self._detect_auth_guard(body, src) if body else False,
            auth_exemptions=self._detect_auth_exemptions(body, src) if body else [],
            dispatch_calls=self._extract_dispatch_calls(body, src) if body else [],
            binding_uses=binding_uses,
            swallows_errors=self._detect_swallows_errors(body, src, is_fetch=True) if body else False,
            uses_wait_until=self._detect_uses_wait_until(body, src) if body else False,
        )

    def _synthesize_worker_handler_function(
        self,
        node: Node,
        src: bytes,
        kind: str,
        file_path: str,
        *,
        name_override: str | None = None,
    ) -> ParsedFunction:
        """Synthesize a real ``Function`` node for an inline Cloudflare Worker entry handler
        (``fetch``, ``scheduled``, ``queue``, ``email``, or ``tail``)."""
        body = node.child_by_field_name("body")
        params_node = node.child_by_field_name("parameters")
        return_node = node.child_by_field_name("return_type")
        name = name_override or kind
        params_text = self._text(params_node, src) if params_node else "()"
        return_text = self._text(return_node, src).lstrip(": ") if return_node else None
        is_async = self._has_modifier(node, "async") or self._text(node, src).lstrip().startswith("async")
        typed_params = self._extract_typed_params(params_node, src)
        raises, catches = self._extract_error_flow(body, src) if body else ([], [])
        has_error_handling = self._has_try(body) if body else False
        return ParsedFunction(
            name=name,
            qualified_name=f"{file_path}::{name}",
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=f"{'async ' if is_async else ''}{name}{params_text}{f': {return_text}' if return_text else ''}",
            is_async=is_async,
            is_exported=True,
            is_entry_point=True,
            entry_point_reason=f"worker_{kind}",
            visibility="public",
            return_type=return_text,
            complexity=self._cyclomatic_complexity(body) if body else 1,
            calls=self._extract_calls(body, src) if body else [],
            renders=self._extract_renders(body, src) if body else [],
            calls_with_args=self._extract_call_arg_refs(body, src) if body else [],
            callback_refs=self._extract_callback_refs(body, src) if body else [],
            parameters=[p[0] for p in typed_params],
            typed_parameters=typed_params,
            raises=raises,
            catches=catches,
            has_error_handling=has_error_handling,
            auth_guard=self._detect_auth_guard(body, src) if body else False,
            auth_exemptions=self._detect_auth_exemptions(body, src) if body else [],
            dispatch_calls=self._extract_dispatch_calls(body, src) if body else [],
            binding_uses=self._extract_binding_uses(node, src) if body else [],
            swallows_errors=self._detect_swallows_errors(body, src, is_fetch=(kind == "fetch")) if body else False,
            uses_wait_until=self._detect_uses_wait_until(body, src) if body else False,
        )

    def _detect_uses_wait_until(self, body: Node, src: bytes) -> bool:
        """True when *body* invokes ``*.waitUntil(...)`` or ``waitUntil(...)``."""
        for node in self._iter_descendants(body):
            if node.type != "call_expression":
                continue
            func = node.child_by_field_name("function")
            if func is None:
                continue
            if func.type == "identifier" and self._text(func, src) == "waitUntil":
                return True
            if func.type == "member_expression":
                prop = func.child_by_field_name("property")
                if prop is not None and self._text(prop, src) == "waitUntil":
                    return True
        return False

    def _detect_swallows_errors(self, body: Node, src: bytes, *, is_fetch: bool = False) -> bool:
        """True when *body* has a ``catch`` clause that neither rethrows nor propagates failure.

        Propagation counts as:
        - a ``throw`` statement in the catch block;
        - a call to ``.retry(...)``, ``.retryAll(...)``, ``Promise.reject(...)``, ``reject(...)``,
          or ``Response.error(...)``;
        - for ``fetch`` handlers, a ``return`` containing a 4xx/5xx numeric status literal.
        """
        for node in self._iter_descendants(body):
            if node.type != "catch_clause":
                continue
            catch_body = node.child_by_field_name("body")
            if catch_body is None:
                return True
            propagates = False
            for inner in self._iter_descendants(catch_body):
                if inner.type == "throw_statement":
                    propagates = True
                    break
                if inner.type == "call_expression":
                    callee = inner.child_by_field_name("function")
                    if callee is not None:
                        text = self._text(callee, src)
                        last = text.rsplit(".", 1)[-1]
                        if last in ("retry", "retryAll", "reject") or text == "Response.error":
                            propagates = True
                            break
                if is_fetch and inner.type == "return_statement":
                    for sub in self._iter_descendants(inner):
                        if sub.type == "number":
                            raw_num = self._text(sub, src)
                            if raw_num.isdigit() and 400 <= int(raw_num) <= 599:
                                propagates = True
                                break
                    if propagates:
                        break
            if not propagates:
                return True
        return False

    def _try_get_exported_func_name(self, node: Node, src: bytes) -> str | None:
        """Get the name of an exported function."""
        if node.type == "export_statement":
            decl = node.child_by_field_name("declaration")
            if decl:
                if decl.type == "function_declaration":
                    name_node = decl.child_by_field_name("name")
                    return self._text(name_node, src) if name_node else None
                if decl.type == "lexical_declaration":
                    for child in decl.children:
                        if child.type == "variable_declarator":
                            name_node = child.child_by_field_name("name")
                            return self._text(name_node, src) if name_node else None
        return None

    def _default_export_name(self, root: Node, src: bytes) -> str | None:
        """Name the file's default export resolves to, for HANDLES-linking a Next.js
        page route to its component. Handles ``export default function Name(){}`` /
        ``class Name`` (inherently local), and ``export default Name`` (bare identifier)
        ONLY when ``Name`` is a local binding in this file — an *imported* identifier is
        left unresolved so the route stays unlinked rather than mis-linking to a
        same-named symbol elsewhere. Returns None for anonymous (`export default () =>
        {}`) or HOC-wrapped (`export default wrap(Name)`) default exports too."""
        for node in root.children:
            if node.type != "export_statement":
                continue
            if not any(c.type == "default" for c in node.children):
                continue
            decl = node.child_by_field_name("declaration")
            if decl and decl.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
                name_node = decl.child_by_field_name("name")
                return self._text(name_node, src) if name_node else None
            value = node.child_by_field_name("value")
            if value and value.type == "identifier":
                name = self._text(value, src)
                return name if self._has_local_binding(root, name, src) else None
            return None  # anonymous function/arrow or HOC call — unresolvable by name
        return None

    def _has_local_binding(self, root: Node, name: str, src: bytes) -> bool:
        """True if a top-level function/class/const/let/var named ``name`` is declared in
        this file — i.e. ``name`` is local, not imported."""
        for node in root.children:
            target = node.child_by_field_name("declaration") if node.type == "export_statement" else node
            target = target or node
            if target.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
                name_node = target.child_by_field_name("name")
                if name_node and self._text(name_node, src) == name:
                    return True
            elif target.type in ("lexical_declaration", "variable_declaration"):
                for child in target.children:
                    if child.type == "variable_declarator":
                        name_node = child.child_by_field_name("name")
                        if name_node and self._text(name_node, src) == name:
                            return True
        return False

    @staticmethod
    def _nextjs_route_from_path(file_path: str) -> str | None:
        """Convert a Next.js file path to its route path."""
        # app/users/[id]/page.tsx -> /users/[id]
        # app/api/users/route.ts -> /api/users
        # pages/about.tsx -> /about
        normalized = file_path.replace("\\", "/")

        # Strip leading dirs up to app/ or pages/
        for prefix in ("app/", "pages/"):
            idx = normalized.find(prefix)
            if idx >= 0:
                normalized = normalized[idx + len(prefix) :]
                break
        else:
            return None

        # Remove the filename (page.tsx, route.ts, index.tsx, etc.)
        parts = normalized.split("/")
        if parts:
            last = parts[-1]
            if last.startswith(("page.", "route.", "layout.", "loading.", "error.", "not-found.")):
                parts = parts[:-1]
            elif "." in last:
                # pages/ dir style: about.tsx -> /about
                parts[-1] = last.rsplit(".", 1)[0]
                if parts[-1] == "index":
                    parts = parts[:-1]

        route = "/" + "/".join(parts)
        # Convert Next.js [param] to :param for readability
        route = re.sub(r"\[\.\.\.(\w+)\]", r"*\1", route)
        route = re.sub(r"\[(\w+)\]", r":\1", route)
        return route if route != "/" or not parts else route

    # ------------------------------------------------------------------
    # Test case extraction (describe/it/test blocks)
    # ------------------------------------------------------------------

    _TEST_BLOCK_NAMES = frozenset({"describe", "it", "test"})

    def _extract_test_cases(self, root: Node, src: bytes, file_path: str) -> list[ParsedTestCase]:
        """Extract describe/it/test blocks from Vitest/Jest/Mocha test files."""
        cases: list[ParsedTestCase] = []
        self._walk_test_blocks(root, src, file_path, None, cases)
        return cases

    def _walk_test_blocks(
        self,
        node: Node,
        src: bytes,
        file_path: str,
        parent_describe: str | None,
        out: list[ParsedTestCase],
    ) -> None:
        """Iteratively walk the AST extracting test blocks."""
        stack: list[tuple[Node, str | None]] = [(c, parent_describe) for c in reversed(node.children)]
        while stack:
            child, cur_describe = stack.pop()
            if child.type == "expression_statement":
                # The call_expression is a child of the expression_statement
                expr = child.children[0] if child.children else None
                if expr and expr.type == "call_expression":
                    tc = self._try_parse_test_block(expr, src, file_path, cur_describe)
                    if tc:
                        out.append(tc)
                        # If it's a describe block, descend into its body
                        if tc.block_type == "describe":
                            body = self._get_test_block_body(expr)
                            if body:
                                for body_child in reversed(body.children):
                                    stack.append((body_child, tc.name))
                        continue
            # Descend into statement blocks, arrow function bodies, etc.
            if child.type in (
                "statement_block",
                "program",
                "export_statement",
                "lexical_declaration",
                "variable_declarator",
            ):
                for grand in reversed(child.children):
                    stack.append((grand, cur_describe))

    def _try_parse_test_block(
        self, node: Node, src: bytes, file_path: str, parent_describe: str | None
    ) -> ParsedTestCase | None:
        """Try to parse a call like describe('name', () => { ... })."""
        func = node.child_by_field_name("function")
        if not func:
            return None

        # describe(...), it(...), test(...), or describe.each(...), it.skip(...)
        func_name = ""
        if func.type == "identifier":
            func_name = self._text(func, src)
        elif func.type == "member_expression":
            obj = func.child_by_field_name("object")
            if obj:
                func_name = self._text(obj, src)

        if func_name not in self._TEST_BLOCK_NAMES:
            return None

        args = node.child_by_field_name("arguments")
        if not args:
            return None

        # First argument should be the test description (string)
        name = ""
        for child in args.children:
            if child.type in (",", "(", ")"):
                continue
            if child.type in ("string", "template_string"):
                name = self._text(child, src).strip("'\"`")
                break
            break  # first non-punctuation arg wasn't a string

        if not name:
            return None

        # Leaf test blocks (it/test) run a callback that isn't a Function node, so its
        # calls are otherwise lost. Capture the BARE call names in that body so the
        # pipeline can link the TestCase to the functions it exercises. Bare-only (no
        # dotted method calls) — matches call resolution's precise slice; assertion
        # libs (expect, vi.fn) simply don't resolve to local functions. A `.skip`
        # modifier (it.skip/test.skip) marks a disabled test that never runs, so its
        # calls are NOT coverage — skip extraction for those.
        calls: list[str] = []
        if func_name in ("it", "test") and not self._is_skipped_test(func, src):
            body = self._get_test_block_body(node)
            if body is not None:
                calls = [c for c in self._extract_calls(body, src) if "." not in c]

        return ParsedTestCase(
            name=name,
            block_type=func_name,
            file_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            parent_describe=parent_describe,
            calls=calls,
        )

    def _get_test_block_body(self, call_node: Node) -> Node | None:
        """Get the callback body from a describe/it/test call."""
        args = call_node.child_by_field_name("arguments")
        if not args:
            return None
        for child in args.children:
            if child.type in ("arrow_function", "function_expression"):
                return child.child_by_field_name("body")
        return None

    @staticmethod
    def _is_skipped_test(func_node: Node, src: bytes) -> bool:
        """True for it.skip(...) / test.skip(...) — a disabled test whose body never runs."""
        if func_node.type != "member_expression":
            return False
        prop = func_node.child_by_field_name("property")
        return prop is not None and src[prop.start_byte : prop.end_byte].decode(errors="replace") == "skip"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _text(node: Node | None, src: bytes) -> str:
        if node is None:
            return ""
        return src[node.start_byte : node.end_byte].decode(errors="replace")

    @staticmethod
    def _find_child(node: Node, child_type: str) -> Node | None:
        for child in node.children:
            if child.type == child_type:
                return child
        return None

    @staticmethod
    def _has_modifier(node: Node, modifier: str) -> bool:
        for child in node.children:
            if child.type == modifier:
                return True
            if child.type == "accessibility_modifier" or child.type == modifier + "_modifier":
                return True
        return False

    @staticmethod
    def _ts_visibility(node: Node, src: bytes) -> str:
        for child in node.children:
            if child.type == "accessibility_modifier":
                text = src[child.start_byte : child.end_byte].decode()
                if text in ("private", "protected", "public"):
                    return text
        return "public"

    # ------------------------------------------------------------------
    # Cloudflare Worker binding uses & Env interface extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _is_env_type_hint(type_name: str | None) -> bool:
        """Whether a TS type name looks like a Worker Env / Bindings interface."""
        if not type_name:
            return False
        base = type_name.rsplit(".", 1)[-1]
        if type_name in _KNOWN_ENV_TYPE_NAMES or base in _KNOWN_ENV_TYPE_NAMES:
            return True
        return base.endswith(("Env", "Bindings")) and base not in {"AppEnv", "HonoEnv"}

    def _unwrap_env_type_name(self, node: Node | None, src: bytes) -> str | None:
        """Extract the underlying type name from a TS type annotation/expression, if concrete."""
        cur = node
        while cur is not None:
            if cur.type == "type_annotation":
                named = cur.named_children
                if not named:
                    return None
                cur = named[0]
            while cur.type == "parenthesized_type" and cur.named_children:
                cur = cur.named_children[0]
            if cur.type in ("type_identifier", "nested_type_identifier", "identifier"):
                name = self._text(cur, src).strip()
                base = name.rsplit(".", 1)[-1]
                if base in _NON_ENV_PARAM_TYPES or base in ("any", "unknown", "object", "Record"):
                    return None
                return name
            if cur.type == "generic_type":
                name_node = cur.child_by_field_name("name")
                if name_node is None:
                    return None
                gname = self._text(name_node, src).strip()
                gbase = gname.rsplit(".", 1)[-1]
                if gbase in _ENV_TYPE_WRAPPERS:
                    targs = cur.child_by_field_name("type_arguments")
                    if targs is not None and targs.named_children:
                        cur = targs.named_children[0]
                        continue
                    return None
                if gbase in _NON_ENV_PARAM_TYPES or gbase in ("any", "unknown", "object", "Record"):
                    return None
                return gname
            return None
        return None

    def _is_non_env_type(self, type_node: Node | None, src: bytes) -> bool:
        """True when a parameter's type annotation is explicitly a primitive/non-Env type."""
        if type_node is None:
            return False
        cur = type_node
        if cur.type == "type_annotation":
            named = cur.named_children
            if not named:
                return False
            cur = named[0]
        while cur.type == "parenthesized_type" and cur.named_children:
            cur = cur.named_children[0]
        if cur.type in ("predefined_type", "literal_type", "array_type", "tuple_type"):
            text = self._text(cur, src).strip()
            return text not in ("any", "unknown", "object")
        if cur.type in ("type_identifier", "identifier"):
            return self._text(cur, src).strip() in _NON_ENV_PARAM_TYPES
        return False

    def _extract_destructured_prop_names(self, pattern: Node, src: bytes) -> list[str]:
        """Extract static property names read from an ``object_pattern`` (``{ DB, DOCS: d, CACHE = x }``)."""
        if pattern.type != "object_pattern":
            return []
        names: list[str] = []
        for child in pattern.named_children:
            prop_node = child
            if prop_node.type == "object_assignment_pattern":
                prop_node = prop_node.child_by_field_name("left") or prop_node
            if prop_node.type == "shorthand_property_identifier_pattern":
                name = self._text(prop_node, src).strip()
                if self._is_valid_binding_name(name):
                    names.append(name)
            elif prop_node.type == "pair_pattern":
                key = prop_node.child_by_field_name("key")
                if key is None:
                    continue
                if key.type in ("property_identifier", "identifier"):
                    name = self._text(key, src).strip()
                elif key.type == "string":
                    name = (self._string_value(key, src) or "").strip()
                else:
                    continue
                if self._is_valid_binding_name(name):
                    names.append(name)
        return names

    @staticmethod
    def _is_valid_binding_name(name: str) -> bool:
        if not name or name in _IGNORED_ENV_PROPERTIES:
            return False
        if name in ("Bindings", "Variables"):
            return False
        return bool(_BINDING_IDENT_RE.match(name))

    def _is_non_worker_env_owner(self, owner: Node, src: bytes) -> bool:
        """True for ``process``, ``import.meta``, ``Deno``, ``Bun``, or ``globalThis.process``."""
        owner = self._strip_type_wrapper(owner)
        if owner.type == "meta_property":
            return True
        if owner.type == "identifier":
            return self._text(owner, src) in _NON_WORKER_ENV_OWNERS
        if owner.type == "member_expression":
            prop = owner.child_by_field_name("property")
            if prop is not None and self._text(prop, src) in _NON_WORKER_ENV_OWNERS:
                return True
        return self._text(owner, src) == "import.meta"

    def _is_env_root_expr(
        self,
        node: Node | None,
        src: bytes,
        env_aliases: set[str],
        env_shadowed: bool,
    ) -> bool:
        """True when *node* evaluates to a Cloudflare Worker ``env`` bindings object."""
        cur = node
        hops = 0
        base = False
        while cur is not None:
            cur = self._strip_type_wrapper(cur)
            if cur.type == "identifier":
                name = self._text(cur, src)
                base = (name == "env" and not env_shadowed) or (name in env_aliases)
                break
            if cur.type == "member_expression":
                prop = cur.child_by_field_name("property")
                if prop is None or self._text(prop, src) != "env":
                    base = False
                    break
                owner = cur.child_by_field_name("object")
                if owner is None or self._is_non_worker_env_owner(owner, src):
                    base = False
                    break
                # Do not treat `c.env.env` (a binding literally named `env`) as another env root.
                hops += 1
                cur = owner
                continue
            base = False
            break
        return (not base) if (hops % 2 == 1) else base

    def _is_direct_callee(self, node: Node) -> bool:
        """True when *node* is directly called as a function (``env.toString()`` / ``env.get('k')``).

        Cloudflare Worker bindings are objects/values (``env.DB.prepare()``, ``env.APP_ENV``),
        never directly callable functions on ``env``.
        """
        cur = node
        parent = cur.parent
        while parent is not None and parent.type in (
            "parenthesized_expression",
            "non_null_expression",
            "as_expression",
            "satisfies_expression",
        ):
            cur = parent
            parent = parent.parent
        return parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == cur

    def _apply_func_params_to_env_scope(
        self,
        func_node: Node,
        src: bytes,
        env_aliases: set[str],
        env_shadowed: bool,
        out: set[str],
    ) -> tuple[set[str], bool]:
        """Update lexical ``env`` aliasing/shadowing and collect destructured Env params."""
        aliases = set(env_aliases)
        shadowed = env_shadowed

        param_nodes: list[Node] = []
        params = func_node.child_by_field_name("parameters")
        if params is not None:
            param_nodes.extend(params.named_children)
        else:
            single = func_node.child_by_field_name("parameter")
            if single is not None:
                param_nodes.append(single)

        for param in param_nodes:
            if param.type in ("required_parameter", "optional_parameter"):
                pat = param.child_by_field_name("pattern") or param.child_by_field_name("name")
                t_node = param.child_by_field_name("type")
            elif param.type == "identifier":
                pat = param
                t_node = None
            else:
                continue
            if pat is None:
                continue

            if pat.type == "identifier":
                pname = self._text(pat, src)
                if pname == "env":
                    shadowed = self._is_non_env_type(t_node, src)
                else:
                    aliases.discard(pname)
                    t_name = self._unwrap_env_type_name(t_node, src)
                    if self._is_env_type_hint(t_name):
                        aliases.add(pname)
            elif pat.type == "object_pattern":
                t_name = self._unwrap_env_type_name(t_node, src)
                if self._is_env_type_hint(t_name):
                    out.update(self._extract_destructured_prop_names(pat, src))
        return aliases, shadowed

    def _is_non_env_initializer(
        self,
        value: Node | None,
        src: bytes,
        env_aliases: set[str],
        env_shadowed: bool,
    ) -> bool:
        """True when ``const env = <value>`` clearly binds a non-Env value (e.g. ``c.env.APP_ENV``)."""
        if value is None:
            return False
        v = self._strip_type_wrapper(value)
        if v.type in (
            "string",
            "template_string",
            "number",
            "true",
            "false",
            "null",
            "undefined",
            "array",
            "unary_expression",
        ):
            return True
        if v.type in ("member_expression", "subscript_expression"):
            obj = v.child_by_field_name("object")
            if self._is_env_root_expr(obj, src, env_aliases, env_shadowed):
                return True
            if obj is not None and self._is_non_worker_env_owner(obj, src):
                return True
            if obj is not None and obj.type == "member_expression":
                inner_obj = obj.child_by_field_name("object")
                inner_prop = obj.child_by_field_name("property")
                if (
                    inner_obj is not None
                    and inner_prop is not None
                    and self._text(inner_prop, src) == "env"
                    and self._is_non_worker_env_owner(inner_obj, src)
                ):
                    return True
        return False

    def _extract_binding_uses(self, func_node: Node, src: bytes) -> list[str]:
        """Extract Cloudflare Worker binding names accessed in *func_node* via AST."""
        body = func_node.child_by_field_name("body")
        if body is None:
            return []
        out: set[str] = set()
        aliases, shadowed = self._apply_func_params_to_env_scope(func_node, src, set(), False, out)
        self._walk_binding_uses(body, src, [aliases, shadowed], out, skip_spans=None)
        return sorted(out)

    def _extract_orphan_binding_uses(
        self,
        root: Node,
        src: bytes,
        covered_spans: list[tuple[int, int]],
    ) -> list[str]:
        """Extract binding accesses outside any ``ParsedFunction`` span (e.g. inline ``app.use``)."""
        out: set[str] = set()
        self._walk_binding_uses(root, src, [set(), False], out, skip_spans=covered_spans)
        return sorted(out)

    @staticmethod
    def _span_covered(node: Node, spans: list[tuple[int, int]] | None) -> bool:
        if not spans:
            return False
        ns, ne = node.start_byte, node.end_byte
        return any(s <= ns and ne <= e for s, e in spans)

    def _walk_binding_uses(
        self,
        node: Node,
        src: bytes,
        scope: list[object],
        out: set[str],
        skip_spans: list[tuple[int, int]] | None,
    ) -> None:
        stack: list[tuple[str, Node, list[object], Node | None, bool]] = [("VISIT", node, scope, None, False)]
        while stack:
            tag, cur, cur_scope, extra, snap_shadowed = stack.pop()
            aliases: set[str] = cur_scope[0]  # type: ignore[assignment]
            shadowed: bool = cur_scope[1]  # type: ignore[assignment]

            if tag == "POST_VAR_DECL":
                value_node = extra
                if value_node is not None:
                    if cur.type == "object_pattern" and self._is_env_root_expr(value_node, src, aliases, snap_shadowed):
                        out.update(self._extract_destructured_prop_names(cur, src))
                    elif cur.type == "identifier":
                        vname = self._text(cur, src)
                        if self._is_env_root_expr(value_node, src, aliases, snap_shadowed):
                            if vname == "env":
                                cur_scope[1] = False
                            else:
                                aliases.add(vname)
                        elif vname == "env" and self._is_non_env_initializer(value_node, src, aliases, snap_shadowed):
                            cur_scope[1] = True
                        elif vname in aliases:
                            aliases.discard(vname)
                continue

            if tag == "POST_ASSIGN_DESTRUCT":
                right = extra
                if right is not None and self._is_env_root_expr(right, src, aliases, snap_shadowed):
                    out.update(self._extract_destructured_prop_names(cur, src))
                continue

            if cur.type in _TYPE_SUBTREE_NODES:
                continue
            if self._span_covered(cur, skip_spans):
                continue

            if cur.type in _FUNC_SCOPE_NODES:
                child_aliases, child_shadowed = self._apply_func_params_to_env_scope(cur, src, aliases, shadowed, out)
                body = cur.child_by_field_name("body")
                if body is not None:
                    stack.append(("VISIT", body, [child_aliases, child_shadowed], None, False))
                continue

            if cur.type == "statement_block":
                block_scope: list[object] = [set(aliases), shadowed]
                for child in reversed(cur.children):
                    stack.append(("VISIT", child, block_scope, None, False))
                continue

            if cur.type == "variable_declarator":
                name_node = cur.child_by_field_name("name")
                value_node = cur.child_by_field_name("value")
                if name_node is not None and value_node is not None:
                    stack.append(("POST_VAR_DECL", name_node, cur_scope, value_node, shadowed))
                if value_node is not None:
                    stack.append(("VISIT", value_node, cur_scope, None, False))
                continue

            if cur.type == "assignment_expression":
                left = cur.child_by_field_name("left")
                right = cur.child_by_field_name("right")
                if left is not None and left.type != "object_pattern":
                    stack.append(("VISIT", left, cur_scope, None, False))
                if right is not None and left is not None and left.type == "object_pattern":
                    stack.append(("POST_ASSIGN_DESTRUCT", left, cur_scope, right, shadowed))
                if right is not None:
                    stack.append(("VISIT", right, cur_scope, None, False))
                continue

            if cur.type == "member_expression":
                obj = cur.child_by_field_name("object")
                prop = cur.child_by_field_name("property")
                if (
                    obj is not None
                    and prop is not None
                    and self._is_env_root_expr(obj, src, aliases, shadowed)
                    and not self._is_direct_callee(cur)
                ):
                    pname = self._text(prop, src).strip()
                    if self._is_valid_binding_name(pname):
                        out.add(pname)
                # Still walk object for nested expressions (e.g. getCtx(c.env.A).env.B).
                if obj is not None:
                    stack.append(("VISIT", obj, cur_scope, None, False))
                continue

            if cur.type == "subscript_expression":
                obj = cur.child_by_field_name("object")
                index = cur.child_by_field_name("index")
                if (
                    obj is not None
                    and index is not None
                    and self._is_env_root_expr(obj, src, aliases, shadowed)
                    and not self._is_direct_callee(cur)
                ):
                    key: str | None = None
                    if index.type == "string":
                        key = self._string_value(index, src)
                    elif index.type == "template_string" and not any(
                        c.type == "template_substitution" for c in index.children
                    ):
                        key = self._text(index, src).strip("`")
                    if key and self._is_valid_binding_name(key.strip()):
                        out.add(key.strip())
                if index is not None:
                    stack.append(("VISIT", index, cur_scope, None, False))
                if obj is not None:
                    stack.append(("VISIT", obj, cur_scope, None, False))
                continue

            for child in reversed(cur.children):
                stack.append(("VISIT", child, cur_scope, None, False))

    @staticmethod
    def _normalize_type_text(text: str) -> str:
        collapsed = " ".join(text.split())
        return collapsed[:120]

    def _extract_env_fields_from_body(self, body: Node | None, src: bytes, file_path: str) -> list[ParsedEnvField]:
        """Extract ``ParsedEnvField`` entries from an ``interface_body`` or ``object_type``."""
        if body is None:
            return []
        fields: list[ParsedEnvField] = []
        for child in body.named_children:
            if child.type != "property_signature":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            raw_name = self._text(name_node, src).strip()
            if name_node.type == "string":
                raw_name = (self._string_value(name_node, src) or "").strip()
            if not raw_name:
                continue
            type_node = child.child_by_field_name("type")
            type_text = self._normalize_type_text(self._text(type_node, src).lstrip(": ")) if type_node else ""
            is_optional = any(c.type == "?" for c in child.children)
            fields.append(
                ParsedEnvField(
                    name=raw_name,
                    type_annotation=type_text,
                    is_optional=is_optional,
                    file_path=file_path,
                    line=child.start_point[0] + 1,
                )
            )
        return fields

    def _collect_env_type_shape(
        self,
        node: Node | None,
        src: bytes,
        file_path: str,
    ) -> tuple[list[str], list[ParsedEnvField]]:
        """Extract ``(base_type_names, inline_fields)`` from a type expression (including intersections)."""
        if node is None:
            return [], []
        bases: list[str] = []
        fields: list[ParsedEnvField] = []
        stack: list[Node] = [node]
        while stack:
            cur = stack.pop()
            if cur.type == "type_annotation":
                named = cur.named_children
                if not named:
                    continue
                cur = named[0]
            while cur.type == "parenthesized_type" and cur.named_children:
                cur = cur.named_children[0]

            if cur.type == "object_type":
                fields.extend(self._extract_env_fields_from_body(cur, src, file_path))
                continue
            if cur.type == "intersection_type":
                stack.extend(reversed(cur.named_children))
                continue
            tname = self._unwrap_env_type_name(cur, src)
            if tname:
                bases.append(tname)
        return bases, fields

    def _extract_bindings_prop_node(self, body: Node | None, src: bytes) -> Node | None:
        """If *body* is a Hono-style env shape containing ``Bindings: ...``, return the ``Bindings`` type node."""
        if body is None:
            return None
        prop_names: list[str] = []
        bindings_type: Node | None = None
        for child in body.named_children:
            if child.type != "property_signature":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            pname = self._text(name_node, src).strip().strip("'\"")
            prop_names.append(pname)
            if pname == "Bindings":
                bindings_type = child.child_by_field_name("type")
        if bindings_type is not None and set(prop_names) <= {"Bindings", "Variables"}:
            return bindings_type
        return None

    def _extract_env_interfaces_and_refs(
        self,
        root: Node,
        src: bytes,
        file_path: str,
    ) -> tuple[list[ParsedEnvInterface], list[str]]:
        """Extract ambient/intersection/Hono ``Env`` declarations and explicit Env type references."""
        env_interfaces: list[ParsedEnvInterface] = []
        env_refs: list[str] = []

        def add_ref(name: str | None) -> None:
            if name and name not in env_refs:
                env_refs.append(name)

        def record_interface(iface: Node, namespace: str, is_ambient: bool) -> None:
            name_node = iface.child_by_field_name("name")
            if name_node is None:
                return
            short = self._text(name_node, src).strip()
            if not short:
                return
            full_name = f"{namespace}.{short}" if namespace else short
            body = iface.child_by_field_name("body")
            bases = self._extract_heritage(iface, src)
            bindings_prop = self._extract_bindings_prop_node(body, src)
            if bindings_prop is not None:
                b_bases, b_fields = self._collect_env_type_shape(bindings_prop, src, file_path)
                env_interfaces.append(
                    ParsedEnvInterface(
                        name=full_name,
                        file_path=file_path,
                        line=iface.start_point[0] + 1,
                        bases=b_bases,
                        fields=b_fields,
                        is_env_root=False,
                        bindings_alias=b_bases[0] if len(b_bases) == 1 and not b_fields else "",
                    )
                )
            elif is_ambient:
                fields = self._extract_env_fields_from_body(body, src, file_path)
                is_root = full_name in _KNOWN_ENV_TYPE_NAMES or short in _KNOWN_ENV_TYPE_NAMES
                env_interfaces.append(
                    ParsedEnvInterface(
                        name=full_name,
                        file_path=file_path,
                        line=iface.start_point[0] + 1,
                        bases=bases,
                        fields=fields,
                        is_env_root=is_root,
                    )
                )

        def record_type_alias(alias: Node, is_ambient: bool) -> None:
            name_node = alias.child_by_field_name("name")
            val_node = alias.child_by_field_name("value")
            if name_node is None or val_node is None:
                return
            name = self._text(name_node, src).strip()
            if not name:
                return
            if val_node.type == "object_type":
                bindings_prop = self._extract_bindings_prop_node(val_node, src)
                if bindings_prop is not None:
                    b_bases, b_fields = self._collect_env_type_shape(bindings_prop, src, file_path)
                    env_interfaces.append(
                        ParsedEnvInterface(
                            name=name,
                            file_path=file_path,
                            line=alias.start_point[0] + 1,
                            bases=b_bases,
                            fields=b_fields,
                            is_env_root=False,
                            bindings_alias=b_bases[0] if len(b_bases) == 1 and not b_fields else "",
                        )
                    )
                    return
                if is_ambient:
                    fields = self._extract_env_fields_from_body(val_node, src, file_path)
                    env_interfaces.append(
                        ParsedEnvInterface(
                            name=name,
                            file_path=file_path,
                            line=alias.start_point[0] + 1,
                            fields=fields,
                            is_env_root=name in _KNOWN_ENV_TYPE_NAMES,
                        )
                    )
                return

            if val_node.type in ("intersection_type", "type_identifier", "nested_type_identifier", "generic_type"):
                bases, fields = self._collect_env_type_shape(val_node, src, file_path)
                if bases or fields:
                    env_interfaces.append(
                        ParsedEnvInterface(
                            name=name,
                            file_path=file_path,
                            line=alias.start_point[0] + 1,
                            bases=bases,
                            fields=fields,
                            is_env_root=is_ambient and name in _KNOWN_ENV_TYPE_NAMES,
                        )
                    )

        decl_stack: list[tuple[Node, str, bool]] = [(c, "", False) for c in reversed(root.named_children)]
        while decl_stack:
            child, namespace, is_ambient = decl_stack.pop()
            if child.type == "interface_declaration":
                record_interface(child, namespace, is_ambient)
            elif child.type == "type_alias_declaration":
                record_type_alias(child, is_ambient)
            elif child.type == "export_statement":
                decl = child.child_by_field_name("declaration")
                if decl is not None:
                    if decl.type == "interface_declaration":
                        record_interface(decl, namespace, is_ambient)
                    elif decl.type == "type_alias_declaration":
                        record_type_alias(decl, is_ambient)
            elif child.type == "ambient_declaration":
                for sub in reversed(child.named_children):
                    decl_stack.append((sub, namespace, True))
            elif child.type in ("internal_module", "module"):
                ns_node = child.child_by_field_name("name")
                ns_name = self._text(ns_node, src).strip().strip("'\"") if ns_node else ""
                next_ns = f"{namespace}.{ns_name}" if namespace and ns_name else (ns_name or namespace)
                body = child.child_by_field_name("body")
                if body is not None:
                    for sub in reversed(body.named_children):
                        decl_stack.append((sub, next_ns, True))
            elif child.type == "statement_block" and is_ambient:
                for sub in reversed(child.named_children):
                    decl_stack.append((sub, namespace, True))

        def inspect_generic_first_arg(targs: Node | None, is_hono: bool, line: int) -> None:
            if targs is None or not targs.named_children:
                return
            first = targs.named_children[0]
            if first.type == "object_type":
                bindings_prop = self._extract_bindings_prop_node(first, src)
                if bindings_prop is not None:
                    b_bases, b_fields = self._collect_env_type_shape(bindings_prop, src, file_path)
                    for b in b_bases:
                        add_ref(b)
                    if b_fields:
                        env_interfaces.append(
                            ParsedEnvInterface(
                                name=f"<inline:{file_path}:L{line}:Bindings>",
                                file_path=file_path,
                                line=line,
                                bases=b_bases,
                                fields=b_fields,
                                is_env_root=True,
                            )
                        )
                elif not is_hono:
                    fields = self._extract_env_fields_from_body(first, src, file_path)
                    if fields:
                        env_interfaces.append(
                            ParsedEnvInterface(
                                name=f"<inline:{file_path}:L{line}:Env>",
                                file_path=file_path,
                                line=line,
                                fields=fields,
                                is_env_root=True,
                            )
                        )
            else:
                add_ref(self._unwrap_env_type_name(first, src))

        for node in self._iter_descendants(root):
            if node.type == "new_expression":
                ctor = node.child_by_field_name("constructor")
                targs = node.child_by_field_name("type_arguments")
                if ctor is not None and targs is not None:
                    cname = self._text(ctor, src).rsplit(".", 1)[-1]
                    if cname in _HONO_ENV_GENERICS:
                        inspect_generic_first_arg(targs, True, node.start_point[0] + 1)
            elif node.type == "call_expression":
                func = node.child_by_field_name("function")
                targs = node.child_by_field_name("type_arguments")
                if func is not None and targs is not None:
                    fname = self._text(func, src).rsplit(".", 1)[-1]
                    if fname in _HONO_ENV_GENERICS:
                        inspect_generic_first_arg(targs, True, node.start_point[0] + 1)
            elif node.type == "extends_clause":
                targs = node.child_by_field_name("type_arguments")
                if targs is not None:
                    base_val = node.child_by_field_name("value")
                    bname = self._text(base_val, src).rsplit(".", 1)[-1] if base_val else ""
                    if not bname:
                        for c in node.named_children:
                            if c != targs:
                                bname = self._text(c, src).rsplit(".", 1)[-1]
                                break
                    if bname in _CLOUDFLARE_ENV_GENERICS:
                        inspect_generic_first_arg(targs, False, node.start_point[0] + 1)
            elif node.type == "generic_type":
                gname_node = node.child_by_field_name("name")
                targs = node.child_by_field_name("type_arguments")
                if gname_node is not None and targs is not None:
                    gname = self._text(gname_node, src).rsplit(".", 1)[-1]
                    if gname in _HONO_ENV_GENERICS:
                        inspect_generic_first_arg(targs, True, node.start_point[0] + 1)
                    elif gname in _CLOUDFLARE_ENV_GENERICS:
                        inspect_generic_first_arg(targs, False, node.start_point[0] + 1)
            elif node.type in ("required_parameter", "optional_parameter"):
                pat = node.child_by_field_name("pattern") or node.child_by_field_name("name")
                t_node = node.child_by_field_name("type")
                if pat is None or t_node is None:
                    continue
                if pat.type == "identifier" and self._text(pat, src) == "env":
                    add_ref(self._unwrap_env_type_name(t_node, src))
                elif pat.type == "object_pattern":
                    tname = self._unwrap_env_type_name(t_node, src)
                    if self._is_env_type_hint(tname):
                        add_ref(tname)

        return env_interfaces, env_refs

    def extract_env_interfaces_from_source(
        self,
        file_path: str,
        content: str,
    ) -> tuple[list[ParsedEnvInterface], list[ParsedClass]]:
        """Parse only interfaces and ambient Env declarations from a TypeScript source snippet.

        Used as a fallback for large generated ``worker-configuration.d.ts`` files that exceed
        ``settings.max_file_size_bytes`` in the normal repo walk.
        """
        tree = self._ts_parser.parse(content.encode())
        root = tree.root_node
        src = content.encode()
        env_interfaces, _ = self._extract_env_interfaces_and_refs(root, src, file_path)
        classes = self._extract_classes(root, src, file_path)
        return env_interfaces, classes

    @staticmethod
    def _get_first_line(node: Node, src: bytes) -> str:
        text = src[node.start_byte : node.end_byte].decode(errors="replace")
        first_line = text.split("\n")[0].strip()
        return first_line


class JavaScriptParser(LanguageParser):
    """Parses JavaScript and JSX source files.

    Delegates to the TypeScript parser since TS is a superset of JS,
    and tree-sitter-typescript handles JS syntax fine. We just use
    the JS-specific grammar for accuracy.
    """

    def __init__(self) -> None:
        self._js_parser = Parser(Language(ts_js.language()))
        self._ts_parser = TypeScriptParser()

    @property
    def language_name(self) -> str:
        return "javascript"

    @property
    def file_extensions(self) -> list[str]:
        return ["js", "jsx", "mjs", "cjs"]

    def parse_file(self, file_path: str, content: str) -> ParsedFile:
        # Use the JS grammar for parsing, but reuse TS extraction logic
        tree = self._js_parser.parse(content.encode())
        root = tree.root_node
        src = content.encode()

        is_test_file = self._ts_parser._is_test_file(file_path, root, src)
        # Delegate to TS parser's parse_file logic but with JS language tag
        # Extract env var references
        from gristle.parsers.env_vars import extract_env_var_refs

        env_var_refs = extract_env_var_refs(content, "javascript")

        # Security pattern detection
        from gristle.parsers.security import detect_hardcoded_secrets, detect_sql_injection

        self._ts_parser._func_byte_spans = []
        self._ts_parser._dispatch_tables = self._ts_parser._collect_dispatch_tables(root, src)
        self._ts_parser._collect_string_bindings(root, src)
        classes = self._ts_parser._extract_classes(root, src, file_path)
        functions = self._ts_parser._extract_module_functions(root, src, file_path)
        # Extract routes now (never from test files) so inline arrow/function handlers
        # can be drained into `functions` (becoming Function nodes) before the security scan below.
        if not is_test_file:
            routes = self._ts_parser._extract_routes(root, src, file_path)
            functions.extend(self._ts_parser._synth_route_handlers)
            auth_mw_paths, router_uses, router_mounts = self._ts_parser._extract_router_wiring(root, src)
            router_exports = self._ts_parser._extract_router_exports(root, src)
        else:
            self._ts_parser._synth_route_handlers = []
            self._ts_parser._dynamic_router_names = set()
            self._ts_parser._non_router_names = set()
            routes = []
            auth_mw_paths, router_uses, router_mounts = [], [], []
            router_exports = {}

        file_security = (
            detect_hardcoded_secrets(content, "javascript") + detect_sql_injection(content, "javascript")
            if not is_test_file
            else []
        )

        if not is_test_file:
            all_funcs = list(functions)
            for cls in classes:
                all_funcs.extend(cls.methods)
            self._ts_parser._tag_unsafe_calls(all_funcs, root, src)
            for finding in file_security:
                tag = f"{finding.category}:{finding.detail}"
                for func in all_funcs:
                    if func.start_line <= finding.line <= func.end_line and tag not in func.security_findings:
                        func.security_findings.append(tag)
                        break
            file_binding_uses = self._ts_parser._extract_orphan_binding_uses(
                root, src, self._ts_parser._func_byte_spans
            )
            from gristle.parsers.d1_queries import extract_d1_queries_from_ast

            d1_queries = extract_d1_queries_from_ast(root, src, file_path, functions, classes)
        else:
            for func in functions:
                func.binding_uses = []
            for cls in classes:
                for method in cls.methods:
                    method.binding_uses = []
            file_binding_uses = []
            d1_queries = []

        ts_result = ParsedFile(
            path=file_path,
            language="javascript",
            classes=classes,
            functions=functions,
            imports=self._ts_parser._extract_imports(root, src)
            + self._ts_parser._extract_reexports(root, src)
            + self._ts_parser._extract_dynamic_imports(root, src),
            routes=routes,
            test_cases=self._ts_parser._extract_test_cases(root, src, file_path) if is_test_file else [],
            variables=self._ts_parser._extract_module_variables(root, src, file_path),
            module_docstring=self._ts_parser._extract_module_docstring(root, src),
            line_count=content.count("\n") + 1,
            is_test_file=is_test_file,
            todos=self._ts_parser._extract_todos(root, src),
            env_var_refs=env_var_refs,
            security_findings=file_security,
            auth_middleware_paths=auth_mw_paths,
            router_mounts=router_mounts,
            router_uses=router_uses,
            router_exports=router_exports,
            react_directive=self._ts_parser._detect_react_directive(root, src),
            binding_uses=file_binding_uses,
            local_exports=self._ts_parser._extract_local_exports(root, src),
            d1_queries=d1_queries,
        )

        # Detect serve() / Deno.serve() entry points
        serve_callees = self._ts_parser._detect_serve_entry_points(root, src, file_path)

        # Post-process functions for component/test/entry_point detection
        is_jsx = file_path.endswith(".jsx")
        for func in ts_result.functions:
            if is_jsx and func.name and func.name[0].isupper():
                func.is_component = self._ts_parser._body_contains_jsx(root, src, func)
            if ts_result.is_test_file or _TEST_FUNC_RE.match(func.name):
                func.is_test = True
            reason = TypeScriptParser._classify_entry_point(func, file_path)
            if reason:
                func.is_entry_point = True
                func.entry_point_reason = reason
            if func.name in serve_callees:
                func.is_entry_point = True
                if not func.entry_point_reason:
                    func.entry_point_reason = "serve_handler"

        return ts_result
