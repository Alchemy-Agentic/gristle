# cloudflare-worker fixture

A small, generic Cloudflare Worker + React client monorepo written for the precision
harness (`evals/precision.py`). It is never installed or deployed; Gristle only parses it.

Each file exercises a pattern relevant to Cloudflare Worker repositories:

| Pattern | Where |
|---|---|
| Worker wrangler TOML with compatibility_date/flags, routes, custom domain, crons, assets, D1, R2, KV, Workers AI, Durable Objects, Queues, rate limiter, and `[vars]` | `apps/worker/wrangler.toml` |
| Pages wrangler JSONC (with comments + trailing comma, custom domain, service binding, `[vars]`) and Vite config in a sibling folder | `apps/web/wrangler.jsonc`, `apps/web/vite.config.ts` |
| Worker Hono entry with public routes, path-scoped `app.use('/v1/*', requireAuth())`, and `app.route('/v1/tasks', tasks)` | `apps/worker/src/index.ts`, `apps/worker/src/middleware/auth.ts`, `apps/worker/src/routes/tasks.ts` |
| Browser API client object (`api`) with its own internal call | `apps/web/src/lib/api.ts` |
| React `.tsx` screen calling `api.get` / `api.post` / `api.patch` / `api.delete` with parameters, destructured props, member expressions, Promise chains, `FormData`, `JSON.stringify`, ternaries, and `useState` | `apps/web/src/screens/Tasks.tsx` |
| Test helper in singular `test/` directory building an unauthenticated Hono test app | `apps/worker/test/helpers.ts` |
| Unit test in `src/__tests__/` registering probe routes and mounting a production sub-app | `apps/worker/src/__tests__/tasks.test.ts` |

The hand-verified expectations live in `evals/truth/cloudflare-worker.toml`. Update both
together when extending this fixture.
