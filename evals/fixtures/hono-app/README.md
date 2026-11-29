# hono-app fixture

A small Hono service written for the precision harness (`evals/precision.py`). It is
never run or installed; Gristle only parses it. Each file exists to exercise one
pattern that a real application was measured to get wrong:

| Pattern | Where |
|---|---|
| Sub-router mounted under a parent that applies auth | `src/routes/v1/index.ts` |
| Router mounted *before* the parent's auth, with its own | `src/routes/v1/admin.ts` |
| Exported router declaration | `src/routes/v1/chat.ts` |
| Router built inside a factory function | `src/routes/v1/items.ts` |
| OpenAPI routes next to zod `.openapi('Name')` schema calls | `src/routes/docs.ts` |
| Method calls on built-ins that share a name with repo code | `src/routes/v1/chat.ts`, `src/services/items.ts` |
| Import through a path alias and a barrel | `src/services/room.ts` |
| Exports used only through two `export *` barrels, a namespace import, and `export * as ns` | `src/hooks/`, `src/services/hooks-use.ts` |
| Call through a typed parameter | `src/services/di.ts` |
| `this.method()` defined on a base class, one and two levels up | `src/services/audit.ts`, `src/services/audit-use.ts` |
| Call on another call's result, with and without a declared return type | `src/services/di.ts` (`viaFactory`, `viaUntypedFactory`) |
| Dispatch through a map | `src/services/dispatch.ts` |
| Production file named `test-*.ts` | `src/routes/v1/test-gaps.ts` |
| A runtime import cycle, and a pair whose back edge is `import type` only (no cycle) | `src/cycles/` |
| Auth that no keyword reveals | `src/routes/ops.ts`, `src/routes/v1/webhooks.ts` |
| A 401 that is not authentication (wrong password in the body) | `src/routes/session.ts` |
| Middleware named auth that lets everyone through | `src/routes/feed.ts` |
| Express session loaders (`session()`, `passport.initialize()`) that authenticate nothing | `src/express/server.ts` |
| A real test whose file name starts with `test-` | `scripts/test-smoke.ts` |
| A test that imports only a type from a file, so runs none of its code | `src/__tests__/label-shape.test.ts` |
| An `it()` block that reaches a function through another it calls | `src/__tests__/room.test.ts` |
| Auth applied in a loop over paths, by middleware built with `createMiddleware(...)` | `src/app.ts`, `src/routes/legacy.ts` |
| A path the auth middleware exempts before checking | `src/middleware/auth.ts` (`LEGACY_PUBLIC`), `GET /legacy/status` |

The expected answers are in `evals/truth/hono-fixture.toml`. Change a file here and
its entry there together.
