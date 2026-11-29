"""Auth checks recognized by behavior, optional-auth names, Express mounts and
chained routers, dispatch-table calls, and test-file classification.

Each class covers one rule, with the cases where it must NOT fire next to the ones
where it must: these rules decide what gristle_unauthenticated_routes hides, so a
rule that over-reaches hides an open route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from gristle.ingestion.batch import BatchCollector
from gristle.ingestion.pipeline import IngestionPipeline
from gristle.models import auth_name_verdict, mentions_auth, resolution_confidence
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser

if TYPE_CHECKING:
    from gristle.models import ParsedFile


def _parse(path: str, source: str) -> ParsedFile:
    parsed = TypeScriptParser().parse_file(path, source)
    assert parsed is not None
    return parsed


def _function(parsed: ParsedFile, name: str):
    return next(f for f in parsed.functions if f.name == name)


def _pipeline(files: dict[str, str]) -> tuple[IngestionPipeline, list[ParsedFile], MagicMock]:
    graph = MagicMock()
    graph.repo_id = "test"
    pipeline = IngestionPipeline(graph=graph)
    parsed = [_parse(path, source) for path, source in files.items()]
    for pf in parsed:
        pipeline._build_file_graph(pf, MagicMock())
    for pf in parsed:
        pipeline._parsed_files_by_path[pf.path] = pf
    return pipeline, parsed, graph


def _route_writes(files: dict[str, str]) -> tuple[dict[str, tuple[str, bool]], MagicMock]:
    """Run mount and auth resolution; ``{"<file>::<METHOD> <path>": (full_path, guarded)}``."""
    pipeline, parsed, graph = _pipeline(files)
    pipeline._resolve_router_mounts(parsed)
    names = {
        f"route::{r.file_path}::L{r.line}::{r.method}": f"{r.file_path}::{r.method} {r.path}"
        for pf in parsed
        for r in pf.routes
    }
    written: dict[str, tuple[str, bool]] = {}
    for call in graph.execute.call_args_list:
        if "full_path" in call.args[0]:
            for item in call.args[1]["items"]:
                written[names[item["id"]]] = (item["full_path"], item["guarded"])
    return written, graph


class TestAuthNames:
    @pytest.mark.parametrize(
        ("name", "verdict"),
        [
            ("auth.required", True),
            ("requireAuth", True),
            ("authorize", True),
            ("unauthorizedHandler", True),
            ("auth.optional", False),  # lets unauthenticated requests through
            ("optionalAuth", False),
            ("maybeAuthenticate", False),
            ("authorMapper", None),  # "author" is not authentication
            ("coAuthor", None),
            ("logger", None),
        ],
    )
    def test_auth_name_verdict(self, name, verdict):
        assert auth_name_verdict(name) is verdict

    @pytest.mark.parametrize(
        ("name", "expected"),
        [("requireAuth", True), ("authorize", True), ("authorMapper", False), ("optionalAuth", False)],
    )
    def test_mentions_auth(self, name, expected):
        assert mentions_auth(name) is expected


class TestAuthGuardDetection:
    def test_header_check_that_rejects_is_a_guard(self):
        parsed = _parse(
            "src/mw.ts",
            "export async function operatorOnly(c, next) {\n"
            "  if (c.req.header('x-operator-key') !== 'expected') return c.json({ error: 'forbidden' }, 403);\n"
            "  await next();\n}\n",
        )
        assert _function(parsed, "operatorOnly").auth_guard is True

    def test_credential_read_into_a_variable_first(self):
        parsed = _parse(
            "src/mw.ts",
            "export const requireUser = async (req, res, next) => {\n"
            "  const token = req.headers.authorization;\n"
            "  if (!token) {\n    return res.status(401).end();\n  }\n  next();\n};\n",
        )
        assert _function(parsed, "requireUser").auth_guard is True

    def test_401_for_a_wrong_password_in_the_body_is_not_a_guard(self):
        parsed = _parse(
            "src/login.ts",
            "export async function login(c) {\n"
            "  const body = await c.req.json();\n"
            "  if (body.password !== 'x') return c.json({ error: 'invalid' }, 401);\n"
            "  return c.json({ token: 't' });\n}\n",
        )
        assert _function(parsed, "login").auth_guard is False

    def test_credential_words_in_strings_and_comments_do_not_count(self):
        parsed = _parse(
            "src/errors.ts",
            "// reads the authorization header elsewhere\n"
            "export function onError(err, req, res, next) {\n"
            "  if (err.name === 'UnauthorizedError') {\n"
            "    return res.status(401).json({ message: 'missing authorization credentials' });\n"
            "  }\n  next(err);\n}\n",
        )
        assert _function(parsed, "onError").auth_guard is False

    def test_origin_allow_list_is_not_a_guard(self):
        """A 403 for a disallowed Origin is CORS policy, not authentication: any
        non-browser client sets whatever Origin it likes."""
        parsed = _parse(
            "src/proxy.ts",
            "export async function preflight(c) {\n"
            "  const origin = c.req.header('Origin');\n"
            "  const method = c.req.header('Access-Control-Request-Method') || 'GET';\n"
            "  if (!allowed(origin)) return c.json({ error: 'Origin not allowed' }, 403);\n"
            "  if (!routeAllowed(method)) return c.json({ error: 'no' }, 403);\n"
            "  return c.body(null, 204);\n}\n",
        )
        assert _function(parsed, "preflight").auth_guard is False

    def test_bearer_token_checked_after_an_origin_check_is_a_guard(self):
        parsed = _parse(
            "src/proxy.ts",
            "export async function forward(c) {\n"
            "  if (!allowed(c.req.header('Origin'))) return c.json({}, 403);\n"
            "  const auth = c.req.header('Authorization') || '';\n"
            "  const session = verifyJwt(auth);\n"
            "  if (!session) return c.json({ error: 'Invalid session token' }, 401);\n"
            "  return fetch(c.req.raw);\n}\n",
        )
        assert _function(parsed, "forward").auth_guard is True

    def test_header_named_by_a_constant_counts_as_a_credential(self):
        parsed = _parse(
            "src/mw.ts",
            "export async function identity(c, next) {\n"
            "  if (!c.req.header(SUBJECT_HEADER)) return c.json({ error: 'owner required' }, 401);\n"
            "  await next();\n}\n",
        )
        assert _function(parsed, "identity").auth_guard is True

    def test_cookie_session_check_is_a_guard(self):
        parsed = _parse(
            "src/mw.ts",
            "export function requireSession(req, res, next) {\n"
            "  if (!req.cookies.sid) return res.status(401).end();\n  next();\n}\n",
        )
        assert _function(parsed, "requireSession").auth_guard is True

    def test_reading_a_header_without_rejecting_is_not_a_guard(self):
        parsed = _parse(
            "src/mw.ts",
            "export async function optionalUser(c, next) {\n"
            "  const token = c.req.header('authorization');\n  if (token) c.set('user', token);\n  await next();\n}\n",
        )
        assert _function(parsed, "optionalUser").auth_guard is False


class TestAuthResolution:
    MIDDLEWARE = (
        "export async function operatorOnly(c, next) {\n"
        "  if (c.req.header('x-operator-key') !== 'ok') return c.json({}, 403);\n  await next();\n}\n"
    )

    def test_imported_middleware_that_is_a_guard_authenticates_the_router(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/ops.ts": (
                    "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                    "export const ops = new Hono();\nops.use('*', operatorOnly);\nops.get('/status', (c) => c.json({}));\n"
                ),
            }
        )
        assert written == {"src/ops.ts::GET /status": ("/status", True)}

    def test_route_registered_before_the_use_is_not_guarded(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/ops.ts": (
                    "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                    "export const ops = new Hono();\nops.get('/open', (c) => c.json({}));\n"
                    "ops.use('*', operatorOnly);\nops.get('/closed', (c) => c.json({}));\n"
                ),
            }
        )
        assert written == {"src/ops.ts::GET /closed": ("/closed", True)}

    def test_per_route_middleware_that_resolves_to_a_guard(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/ops.ts": (
                    "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                    "export const ops = new Hono();\nops.get('/status', operatorOnly, (c) => c.json({}));\n"
                ),
            }
        )
        assert written == {"src/ops.ts::GET /status": ("/status", True)}

    def test_handler_guard_is_applied_through_its_handles_edge(self):
        _, graph = _route_writes({"src/ops.ts": "import { Hono } from 'hono';\nexport const ops = new Hono();\n"})
        statements = [call.args[0] for call in graph.execute.call_args_list]
        assert any("HANDLES" in q and "f.auth_guard = true" in q for q in statements)

    def test_inline_handler_that_verifies_a_signature_is_a_guard(self):
        parsed = _parse(
            "src/hooks.ts",
            "import { Hono } from 'hono';\nexport const hooks = new Hono();\n"
            "hooks.post('/github', async (c) => {\n"
            "  if (!verify(await c.req.text(), c.req.header('x-hub-signature-256'))) return c.json({}, 401);\n"
            "  return c.json({ ok: true });\n});\n",
        )
        assert _function(parsed, "POST /github").auth_guard is True


class TestExpressMounts:
    CONTROLLER = (
        "import { Router } from 'express';\nimport auth from '../auth';\n"
        "const router = Router();\n"
        "router.get('/tags', auth.optional, async (req, res) => res.json([]));\n"
        "router.put('/user', auth.required, async (req, res) => res.json({}));\n"
        "export default router;\n"
    )
    ROUTES = (
        "import { Router } from 'express';\nimport tagsController from './tag/tag.controller';\n"
        "const api = Router()\n  .use(tagsController);\n\n"
        "export default Router().use('/api', api);\n"
    )
    MAIN = "import express from 'express';\nimport routes from './app/routes/routes';\nconst app = express();\napp.use(routes);\n"

    def test_chained_and_anonymous_routers_are_recorded(self):
        parsed = _parse("src/app/routes/routes.ts", self.ROUTES)
        assert set(parsed.router_exports) == {"default"}
        assert parsed.router_exports["default"].startswith("<router@")
        mounts = [(m.parent, m.prefix, m.child) for m in parsed.router_mounts]
        assert ("api", "/", "tagsController") in mounts
        assert (parsed.router_exports["default"], "/api", "api") in mounts

    def test_default_import_mounts_resolve_through_three_files(self):
        written, _ = _route_writes(
            {
                "src/main.ts": self.MAIN,
                "src/app/routes/routes.ts": self.ROUTES,
                "src/app/routes/tag/tag.controller.ts": self.CONTROLLER,
            }
        )
        assert written["src/app/routes/tag/tag.controller.ts::GET /tags"] == ("/api/tags", False)
        assert written["src/app/routes/tag/tag.controller.ts::PUT /user"][0] == "/api/user"

    def test_auth_in_the_mounting_call_guards_the_router(self):
        written, _ = _route_writes(
            {
                "src/admin.ts": "import { Router } from 'express';\nconst admin = Router();\n"
                "admin.get('/stats', (req, res) => res.json({}));\nexport default admin;\n",
                "src/app.ts": "import express from 'express';\nimport adminRouter from './admin';\n"
                "const app = express();\napp.use('/admin', requireAuth, adminRouter);\n",
            }
        )
        assert written == {"src/admin.ts::GET /stats": ("/admin/stats", True)}

    def test_named_middleware_from_a_router_file_is_not_a_mount(self):
        written, _ = _route_writes(
            {
                "src/users.ts": "import { Router } from 'express';\nconst users = Router();\n"
                "users.get('/me', (req, res) => res.json({}));\n"
                "export function logRequests(req, res, next) { next(); }\nexport default users;\n",
                "src/app.ts": "import express from 'express';\nimport { logRequests } from './users';\n"
                "const app = express();\napp.use(logRequests);\n",
            }
        )
        assert written == {}

    def test_javascript_chained_router(self):
        parsed = JavaScriptParser().parse_file(
            "src/routes.js",
            "const { Router } = require('express');\nmodule.exports = Router().get('/a', (req, res) => res.end());\n",
        )
        assert parsed is not None
        assert [(r.method, r.path) for r in parsed.routes] == [("GET", "/a")]


class TestDispatchCalls:
    SOURCE = (
        "function onCreate(n) { return n; }\nfunction onDelete(n) { return n; }\n"
        "const handlers = { create: onCreate, delete: onDelete };\n"
        "export function dispatch(kind, n) { return handlers[kind](n); }\n"
        "export function direct(n) { return onCreate(n); }\n"
    )

    def test_parser_lists_the_table_entries(self):
        parsed = _parse("src/dispatch.ts", self.SOURCE)
        assert _function(parsed, "dispatch").dispatch_calls == ["onCreate", "onDelete"]
        assert _function(parsed, "direct").dispatch_calls == []

    def test_optional_call_and_shorthand_entries(self):
        parsed = _parse(
            "src/d.ts",
            "function a() {}\nfunction b() {}\nexport const table = { a, b };\n"
            "export function run(k) { table[k]?.(); }\n",
        )
        assert _function(parsed, "run").dispatch_calls == ["a", "b"]

    def test_pipeline_links_them_at_low_confidence(self):
        pipeline, parsed, graph = _pipeline({"src/dispatch.ts": self.SOURCE})
        batch = BatchCollector(graph, 200)
        pf = parsed[0]
        pipeline._resolve_function_calls(_function(pf, "dispatch"), pf, batch)
        pipeline._resolve_function_calls(_function(pf, "direct"), pf, batch)
        batch.flush()
        edges = {
            (item["from_id"].rsplit("::", 1)[-1], item["to_id"].rsplit("::", 1)[-1]): item.get("resolution")
            for call in graph.batch_merge_relationships.call_args_list
            if call.args[0] == "CALLS"
            for item in call.args[1]
        }
        assert edges[("dispatch", "onCreate")] == "dispatch"
        assert edges[("dispatch", "onDelete")] == "dispatch"
        assert edges[("direct", "onCreate")] != "dispatch"  # a direct call keeps its own label
        assert resolution_confidence("dispatch") == "low"


class TestTestFileClassification:
    def test_production_file_named_test_dash_is_not_a_test(self):
        parsed = _parse(
            "src/routes/v1/test-gaps.ts",
            "import { Hono } from 'hono';\nexport const testGaps = new Hono();\ntestGaps.get('/', (c) => c.json([]));\n",
        )
        assert parsed.is_test_file is False

    def test_test_dash_file_with_test_blocks_is_a_test(self):
        parsed = _parse("scripts/test-smoke.ts", "describe('smoke', () => {\n  it('runs', () => {});\n});\n")
        assert parsed.is_test_file is True

    def test_conventional_locations_still_count_without_blocks(self):
        assert _parse("src/__tests__/helpers.ts", "export const x = 1;\n").is_test_file is True
        assert _parse("src/util.spec.ts", "export const x = 1;\n").is_test_file is True


class TestCredentialHeaders:
    def test_an_app_id_header_is_not_a_credential(self):
        """A 403 for an app the pilot scope does not allow is a scope check: `X-App-Id`
        identifies an app, it does not authenticate the caller."""
        parsed = _parse(
            "src/mw.ts",
            "export async function barrier(c, next) {\n"
            "  const appId = c.req.header('X-App-Id');\n"
            "  if (appId && blocked(appId)) return c.json({ error: 'pilot scope' }, 403);\n"
            "  await next();\n}\n",
        )
        assert _function(parsed, "barrier").auth_guard is False


class TestWrappedMiddleware:
    def test_create_middleware_wrapper_is_analyzed(self):
        parsed = _parse(
            "src/mw.ts",
            "export const operatorOnly = createMiddleware<Env>(async (c, next) => {\n"
            "  const verdict = verifyOperator(c.req.header('X-Operator-Key'));\n"
            "  if (verdict !== 'ok') return c.json({ error: 'operator key required' }, 401);\n"
            "  return next();\n});\n",
        )
        variable = next(v for v in parsed.variables if v.name == "operatorOnly")
        assert variable.auth_guard is True

    def test_wrapper_without_a_guard_is_not_one(self):
        parsed = _parse("src/mw.ts", "export const timing = createMiddleware(async (c, next) => { await next(); });\n")
        assert next(v for v in parsed.variables if v.name == "timing").auth_guard is False


class TestUsePathsFromVariables:
    def test_loop_over_literal_paths_expands_to_one_use_per_path(self):
        parsed = _parse(
            "src/app.ts",
            "import { Hono } from 'hono';\nexport function createApp() {\n  const app = new Hono();\n"
            "  for (const path of ['/legacy', '/legacy/*']) {\n    app.use(path, operatorOnly);\n  }\n  return app;\n}\n",
        )
        assert [(u.pattern, u.middleware) for u in parsed.router_uses] == [
            ("/legacy", ["operatorOnly"]),
            ("/legacy/*", ["operatorOnly"]),
        ]
        # The loop variable is a path, not a mounted router.
        assert [m.child for m in parsed.router_mounts] == ["operatorOnly", "operatorOnly"]

    def test_loop_over_a_const_array_and_a_const_path(self):
        parsed = _parse(
            "src/app.ts",
            "import { Hono } from 'hono';\nconst app = new Hono();\nconst LEGACY = ['/a', '/b'];\nconst ADMIN = '/admin/*';\n"
            "for (const p of LEGACY) app.use(p, guard);\napp.use(ADMIN, adminAuth);\n",
        )
        assert [u.pattern for u in parsed.router_uses] == ["/a", "/b", "/admin/*"]

    def test_parameter_path_is_unknown_and_never_applies(self):
        parsed = _parse(
            "src/app.ts",
            "import { Hono } from 'hono';\nconst app = new Hono();\n"
            "export function protect(path: string) {\n  app.use(path, keyAuth);\n}\n",
        )
        assert [u.pattern for u in parsed.router_uses] == ["?"]
        assert parsed.auth_middleware_paths == []

    def test_single_identifier_argument_is_still_middleware(self):
        parsed = _parse("src/app.ts", "import { Hono } from 'hono';\nconst app = new Hono();\napp.use(keyAuth);\n")
        assert [(u.pattern, u.middleware) for u in parsed.router_uses] == [("*", ["keyAuth"])]

    MIDDLEWARE = (
        "export const operatorOnly = createMiddleware(async (c, next) => {\n"
        "  if (c.req.header('X-Operator-Key') !== 'ok') return c.json({}, 401);\n  return next();\n});\n"
    )

    def test_loop_applied_wrapped_middleware_guards_the_mounted_routes(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/legacy.ts": "import { Hono } from 'hono';\nexport const legacy = new Hono();\n"
                "legacy.post('/run', (c) => c.json({}));\n",
                "src/health.ts": "import { Hono } from 'hono';\nexport const health = new Hono();\n"
                "health.get('/health', (c) => c.json({}));\n",
                "src/app.ts": "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                "import { legacy } from './legacy';\nimport { health } from './health';\n"
                "const app = new Hono();\nfor (const path of ['/legacy', '/legacy/*']) app.use(path, operatorOnly);\n"
                "app.route('/', health);\napp.route('/legacy', legacy);\n",
            }
        )
        assert written["src/legacy.ts::POST /run"] == ("/legacy/run", True)
        assert written["src/health.ts::GET /health"] == ("/health", False)

    def test_exact_pattern_covers_only_that_path(self):
        """Hono's `use('/admin', mw)` runs for /admin only; `/admin/*` covers what is under it."""
        written, _ = _route_writes(
            {
                "src/admin.ts": "import { Hono } from 'hono';\nexport const admin = new Hono();\n"
                "admin.get('/', (c) => c.json({}));\nadmin.get('/stats', (c) => c.json({}));\n",
                "src/app.ts": "import { Hono } from 'hono';\nimport { admin } from './admin';\nconst app = new Hono();\n"
                "app.use('/admin', keyAuth);\napp.route('/admin', admin);\n",
            }
        )
        assert written["src/admin.ts::GET /"] == ("/admin", True)
        assert written["src/admin.ts::GET /stats"] == ("/admin/stats", False)


class TestAuthExemptions:
    """An auth check that lets some requests through first: those routes stay open."""

    @staticmethod
    def _guard(code: str) -> list[str]:
        parsed = _parse("src/mw.ts", code)
        guards = [h for h in [*parsed.functions, *parsed.variables] if h.auth_guard]
        assert len(guards) == 1
        return guards[0].auth_exemptions

    def test_method_and_set_of_paths(self):
        exemptions = self._guard(
            "const PUBLIC_PATHS = new Set(['/public/info']);\n"
            "export const operatorOnly = createMiddleware(async (c, next) => {\n"
            "  const read = c.req.method === 'GET' || c.req.method === 'HEAD';\n"
            "  if (read && PUBLIC_PATHS.has(c.req.path)) return next();\n"
            "  if (c.req.header('X-Operator-Key') !== 'ok') return c.json({}, 401);\n"
            "  return next();\n});\n"
        )
        assert exemptions == ["GET /public/info", "HEAD /public/info"]

    @pytest.mark.parametrize(
        ("condition", "expected"),
        [
            ("c.req.method === 'OPTIONS'", ["OPTIONS *"]),
            ("c.req.path === '/health' || c.req.path.startsWith('/public/')", ["* /health", "* /public/*"]),
            ("featureOn && c.req.path === '/beta'", ["* /beta"]),  # a runtime flag is assumed possibly on
            ("isPublic(c)", []),  # cannot be read: no exemption, the check covers everything
        ],
    )
    def test_condition_shapes(self, condition, expected):
        exemptions = self._guard(
            f"export async function guard(c, next) {{\n  if ({condition}) return next();\n"
            "  if (!c.req.header('authorization')) return c.json({}, 401);\n  await next();\n}\n"
        )
        assert exemptions == expected

    def test_a_pass_through_after_the_rejection_is_not_an_exemption(self):
        exemptions = self._guard(
            "export async function guard(c, next) {\n"
            "  if (!c.req.header('authorization')) return c.json({}, 401);\n"
            "  if (c.req.path === '/x') return next();\n  await next();\n}\n"
        )
        assert exemptions == []

    MIDDLEWARE = (
        "const PUBLIC = new Set(['/legacy/status']);\n"
        "export const operatorOnly = createMiddleware(async (c, next) => {\n"
        "  if (c.req.method === 'GET' && PUBLIC.has(c.req.path)) return next();\n"
        "  if (c.req.header('X-Operator-Key') !== 'ok') return c.json({}, 401);\n"
        "  return next();\n});\n"
    )
    LEGACY = (
        "import { Hono } from 'hono';\nexport const legacy = new Hono();\n"
        "legacy.get('/status', (c) => c.json({}));\nlegacy.patch('/status', (c) => c.json({}));\n"
        "legacy.post('/run', (c) => c.json({}));\n"
    )

    def test_exempt_route_stays_open_and_other_methods_stay_guarded(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/legacy.ts": self.LEGACY,
                "src/app.ts": "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                "import { legacy } from './legacy';\nconst app = new Hono();\n"
                "for (const path of ['/legacy', '/legacy/*']) app.use(path, operatorOnly);\n"
                "app.route('/legacy', legacy);\n",
            }
        )
        assert written["src/legacy.ts::GET /status"] == ("/legacy/status", False)
        assert written["src/legacy.ts::PATCH /status"] == ("/legacy/status", True)
        assert written["src/legacy.ts::POST /run"] == ("/legacy/run", True)

    def test_a_second_auth_middleware_without_the_exemption_still_guards(self):
        written, _ = _route_writes(
            {
                "src/mw.ts": self.MIDDLEWARE,
                "src/legacy.ts": self.LEGACY,
                "src/app.ts": "import { Hono } from 'hono';\nimport { operatorOnly } from './mw';\n"
                "import { legacy } from './legacy';\nconst app = new Hono();\n"
                "app.use('/legacy/*', operatorOnly, keyAuth);\napp.route('/legacy', legacy);\n",
            }
        )
        assert written["src/legacy.ts::GET /status"] == ("/legacy/status", True)
