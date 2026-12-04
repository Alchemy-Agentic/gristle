"""Route detection on routers that are exported, built in a factory, or OpenAPI-typed,
and the Phase 2 step that carries a parent router's URL prefix and auth down to
routers mounted on it from another file.

These parse real TypeScript snippets shaped like a Hono app (the patterns that were
measured as missed on a 600-route production codebase) rather than hand-built models,
because the behavior under test starts in the parser.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from gristle.ingestion.pipeline import IngestionPipeline
from gristle.models import auth_name_verdict
from gristle.parsers.typescript import JavaScriptParser, TypeScriptParser

if TYPE_CHECKING:
    from gristle.models import ParsedFile


def _parse(path: str, source: str) -> ParsedFile:
    parsed = TypeScriptParser().parse_file(path, source)
    assert parsed is not None
    return parsed


class TestRouterDetection:
    def test_exported_router_declaration(self):
        parsed = _parse(
            "src/routes/caps.ts",
            "import { Hono } from 'hono';\n"
            "export const adminCapabilities = new Hono();\n"
            "adminCapabilities.get('/', (c) => c.json({}));\n"
            "adminCapabilities.post('/:id', (c) => c.json({}));\n",
        )
        assert [(r.method, r.path, r.router) for r in parsed.routes] == [
            ("GET", "/", "admincapabilities"),
            ("POST", "/:id", "admincapabilities"),
        ]

    def test_router_built_inside_a_factory_function(self):
        parsed = _parse(
            "src/routes/connectors.ts",
            "import { Hono } from 'hono';\n"
            "export function connectorRoutes() {\n"
            "  const routes = new Hono();\n"
            "  routes.get('/connectors', (c) => c.json([]));\n"
            "  return routes;\n"
            "}\n",
        )
        assert [(r.method, r.path) for r in parsed.routes] == [("GET", "/connectors")]

    def test_openapi_hono_routes(self):
        parsed = _parse(
            "src/routes/docs.ts",
            "import { OpenAPIHono, createRoute } from '@hono/zod-openapi';\n"
            "const docs = new OpenAPIHono();\n"
            "const listRoute = createRoute({ method: 'get', path: '/items', responses: {} });\n"
            "docs.openapi(listRoute, (c) => c.json([]));\n"
            "docs.openapi(\n"
            "  createRoute({ method: 'post', path: '/items', responses: {} }),\n"
            "  (c) => c.json({}),\n"
            ");\n"
            "docs.get('/reference', (c) => c.text('ok'));\n",
        )
        assert sorted((r.method, r.path) for r in parsed.routes) == [
            ("GET", "/items"),
            ("GET", "/reference"),
            ("POST", "/items"),
        ]
        # Inline handlers are still synthesized so the route links to a function.
        assert all(r.handler_name != "<anonymous>" for r in parsed.routes)

    def test_zod_schema_openapi_call_is_not_a_route(self):
        """`z.object({...}).openapi('Name')` names a schema; it registers nothing."""
        parsed = _parse(
            "src/routes/docs.ts",
            "import { OpenAPIHono, z } from '@hono/zod-openapi';\n"
            "const docs = new OpenAPIHono();\n"
            "const Item = z.object({ id: z.string() }).openapi('Item');\n",
        )
        assert parsed.routes == []


class TestRouterWiringExtraction:
    def test_mounts_and_auth_uses(self):
        parsed = _parse(
            "src/routes/index.ts",
            "import { Hono } from 'hono';\n"
            "import { admin } from './admin.js';\n"
            "import { chat } from './chat.js';\n"
            "import { makeRoutes } from './factory.js';\n"
            "const v1 = new Hono();\n"
            "v1.route('/admin', admin);\n"
            "v1.use('*', keyAuth);\n"
            "v1.route('/chat', chat);\n"
            "v1.route('/', makeRoutes());\n",
        )
        # `keyAuth` passed to .use() is recorded as a possible Express mount too; the
        # pipeline keeps it only if it resolves to a router.
        assert [(m.parent, m.prefix, m.child, m.child_is_call, m.line) for m in parsed.router_mounts] == [
            ("v1", "/admin", "admin", False, 6),
            ("v1", "/", "keyAuth", False, 7),
            ("v1", "/chat", "chat", False, 8),
            ("v1", "/", "makeRoutes", True, 9),
        ]
        assert [(u.router, u.pattern, u.line, u.middleware) for u in parsed.router_uses] == [
            ("v1", "*", 7, ["keyAuth"])
        ]
        assert parsed.auth_middleware_paths == ["*"]

    def test_inline_wrapper_that_calls_auth_middleware_counts_as_auth(self):
        parsed = _parse(
            "src/routes/index.ts",
            "import { Hono } from 'hono';\n"
            "const v1 = new Hono();\n"
            "v1.use('*', async (c, next) => (isOwner(c) ? ownerDelegation(c, next) : keyAuth(c, next)));\n",
        )
        assert {"isOwner", "ownerDelegation", "keyAuth"} <= set(parsed.router_uses[0].middleware)
        assert parsed.auth_middleware_paths == ["*"]

    def test_inline_middleware_without_auth_calls_is_not_auth(self):
        parsed = _parse(
            "src/app.ts",
            "import { Hono } from 'hono';\n"
            "const app = new Hono();\n"
            "app.use('*', async (c, next) => { c.set('startedAt', Date.now()); await next(); });\n"
            "app.use('*', logger());\n",
        )
        assert len(parsed.router_uses) == 2
        assert not any(u.inline_guard for u in parsed.router_uses)
        assert parsed.auth_middleware_paths == []

    def test_use_without_a_path_and_factory_middleware(self):
        parsed = _parse(
            "src/app.ts",
            "import express from 'express';\n"
            "const app = express();\n"
            "app.use(requireAuth());\n"
            "app.use('/api', every(verifyKey, loadApp));\n",
        )
        assert [(u.pattern, u.line) for u in parsed.router_uses] == [("*", 3), ("/api", 4)]
        assert parsed.auth_middleware_paths == ["*", "/api"]

    def test_session_loaders_are_not_auth(self):
        """`session()` and `passport.initialize()` load a session when there is one and
        let every request through; only `passport.authenticate(...)` rejects."""
        parsed = _parse(
            "src/app.ts",
            "import express from 'express';\n"
            "import session from 'express-session';\n"
            "import passport from 'passport';\n"
            "const app = express();\n"
            "app.use(session({ secret: 's', resave: false, saveUninitialized: false }));\n"
            "app.use(passport.initialize());\n"
            "app.use(passport.session());\n"
            "app.use('/api', passport.authenticate('jwt', { session: false }));\n",
        )
        assert parsed.auth_middleware_paths == ["/api"]
        loaders = [n for u in parsed.router_uses[:3] for n in u.middleware]
        assert loaders and all(auth_name_verdict(n) is False for n in loaders)
        assert auth_name_verdict("passport.authenticate") is True
        assert auth_name_verdict("requireSession") is True

    def test_javascript_files_carry_wiring_too(self):
        parsed = JavaScriptParser().parse_file(
            "src/app.js",
            "const express = require('express');\nconst app = express();\napp.use('/api/admin/*', requireAuth);\n",
        )
        assert parsed is not None
        assert parsed.auth_middleware_paths == ["/api/admin/*"]


def _resolve(files: dict[str, str]) -> dict[str, tuple[str, bool]]:
    """Parse *files*, run mount resolution, and return what was written per route:
    ``{"<file>::<METHOD> <local path>": (full_path, inherited_auth)}``."""
    graph = MagicMock()
    graph.repo_id = "test"
    pipeline = IngestionPipeline(graph=graph)
    parsed = [_parse(path, source) for path, source in files.items()]
    for pf in parsed:
        pipeline._build_file_graph(pf, MagicMock())
    for pf in parsed:
        pipeline._parsed_files_by_path[pf.path] = pf
    pipeline._resolve_router_mounts(parsed)

    route_names = {
        f"route::{r.file_path}::L{r.line}::{r.method}": f"{r.file_path}::{r.method} {r.path}"
        for pf in parsed
        for r in pf.routes
    }
    written: dict[str, tuple[str, bool]] = {}
    for call in graph.execute.call_args_list:
        if "full_path" not in call.args[0]:
            continue
        for item in call.args[1]["items"]:
            written[route_names[item["id"]]] = (item["full_path"], item["guarded"])
    return written


_CHAT = "import { Hono } from 'hono';\nexport const chat = new Hono();\nchat.post('/stream', (c) => c.json({}));\n"
_APP = "import { Hono } from 'hono';\nimport { v1 } from './routes/index.js';\nconst app = new Hono();\napp.route('/v1', v1);\n"


class TestRouterMountResolution:
    def test_child_inherits_prefix_and_auth_registered_before_the_mount(self):
        written = _resolve(
            {
                "src/app.ts": _APP,
                "src/routes/index.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from './chat.js';\n"
                    "export const v1 = new Hono();\n"
                    "v1.use('*', keyAuth);\n"
                    "v1.route('/chat', chat);\n"
                ),
                "src/routes/chat.ts": _CHAT,
            }
        )
        assert written == {"src/routes/chat.ts::POST /stream": ("/v1/chat/stream", True)}

    def test_router_mounted_before_the_auth_middleware_is_not_guarded(self):
        """Hono applies middleware in registration order: a router mounted above
        `use('*', auth)` (webhooks, admin with its own auth) does not get it."""
        written = _resolve(
            {
                "src/routes/index.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from './chat.js';\n"
                    "export const v1 = new Hono();\n"
                    "v1.route('/chat', chat);\n"
                    "v1.use('*', keyAuth);\n"
                ),
                "src/routes/chat.ts": _CHAT,
            }
        )
        assert written == {"src/routes/chat.ts::POST /stream": ("/chat/stream", False)}

    def test_auth_is_inherited_through_two_levels(self):
        written = _resolve(
            {
                "src/routes/index.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { admin } from './admin.js';\n"
                    "export const v1 = new Hono();\n"
                    "v1.route('/admin', admin);\n"
                ),
                "src/routes/admin.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { agents } from './agents.js';\n"
                    "export const admin = new Hono();\n"
                    "admin.use('*', adminAuth);\n"
                    "admin.route('/agents', agents);\n"
                ),
                "src/routes/agents.ts": (
                    "import { Hono } from 'hono';\n"
                    "export const agents = new Hono();\n"
                    "agents.get('/:id', (c) => c.json({}));\n"
                ),
            }
        )
        assert written == {"src/routes/agents.ts::GET /:id": ("/admin/agents/:id", True)}

    def test_factory_built_router_is_resolved_through_its_file(self):
        written = _resolve(
            {
                "src/routes/admin.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { connectorRoutes } from './connectors.js';\n"
                    "export const admin = new Hono();\n"
                    "admin.use('*', adminAuth);\n"
                    "admin.route('/', connectorRoutes());\n"
                ),
                "src/routes/connectors.ts": (
                    "import { Hono } from 'hono';\n"
                    "export function connectorRoutes() {\n"
                    "  const routes = new Hono();\n"
                    "  routes.get('/connectors', (c) => c.json([]));\n"
                    "  return routes;\n"
                    "}\n"
                ),
            }
        )
        assert written == {"src/routes/connectors.ts::GET /connectors": ("/connectors", True)}

    def test_router_also_mounted_in_the_open_stays_unguarded(self):
        written = _resolve(
            {
                "src/routes/index.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from './chat.js';\n"
                    "export const v1 = new Hono();\n"
                    "v1.use('*', keyAuth);\n"
                    "v1.route('/chat', chat);\n"
                ),
                "src/public.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from './routes/chat.js';\n"
                    "export const open = new Hono();\n"
                    "open.route('/public-chat', chat);\n"
                ),
                "src/routes/chat.ts": _CHAT,
            }
        )
        assert written["src/routes/chat.ts::POST /stream"][1] is False

    def test_a_test_file_mounting_a_production_router_is_ignored(self):
        written = _resolve(
            {
                "src/routes/index.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from './chat.js';\n"
                    "export const v1 = new Hono();\n"
                    "v1.use('*', keyAuth);\n"
                    "v1.route('/chat', chat);\n"
                ),
                "src/__tests__/chat.test.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from '../routes/chat.js';\n"
                    "const app = new Hono();\n"
                    "app.get('/probe', (c) => c.text('ok'));\n"
                    "app.route('/', chat);\n"
                ),
                "test/helpers.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { chat } from '../src/routes/chat.js';\n"
                    "const app = new Hono();\n"
                    "app.get('/helper-probe', (c) => c.text('ok'));\n"
                    "app.route('/', chat);\n"
                ),
                "src/routes/chat.ts": _CHAT,
            }
        )
        assert written == {"src/routes/chat.ts::POST /stream": ("/chat/stream", True)}

    def test_mount_cycle_terminates(self):
        written = _resolve(
            {
                "src/a.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { b } from './b.js';\n"
                    "export const a = new Hono();\n"
                    "a.get('/x', (c) => c.json({}));\n"
                    "a.route('/b', b);\n"
                ),
                "src/b.ts": (
                    "import { Hono } from 'hono';\n"
                    "import { a } from './a.js';\n"
                    "export const b = new Hono();\n"
                    "b.get('/y', (c) => c.json({}));\n"
                    "b.route('/a', a);\n"
                ),
            }
        )
        assert set(written) == {"src/a.ts::GET /x", "src/b.ts::GET /y"}
