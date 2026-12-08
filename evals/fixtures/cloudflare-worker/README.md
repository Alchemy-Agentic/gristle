# cloudflare-worker fixture

A small, generic Cloudflare Worker + React client monorepo written for the precision
harness (`evals/precision.py`). It is never installed or deployed; Gristle only parses it.

Each file exercises a pattern relevant to Cloudflare Worker repositories:

| Pattern | Where |
|---|---|
| Worker wrangler TOML with compatibility_date/flags, routes, custom domain, crons, assets, D1, R2, KV, Workers AI, Durable Objects (`ROOMS -> TaskRoom`) + `[[migrations]]` (`v1`, `v2` covering SQLite, KV, rename, delete, and missing-class drift), Queues, rate limiter, and `[vars]` | `apps/worker/wrangler.toml` |
| Durable Object classes covering a healthy renamed/migrated SQLite class (`TaskRoom`), an exported unmigrated class (`PresenceRoom`), and an unexported/unmigrated class (`DraftRoom`) | `apps/worker/src/do/task-room.ts`, `apps/worker/src/do/draft-room.ts`, `apps/worker/src/index.ts` |
| Worker `Env` and Hono `AppEnv` (`{ Bindings: Env; Variables }`) interface and `.dev.vars.example` template covering declared bindings, runtime secrets (matched, stale, template-only, plaintext `[vars]`, and undeclared), an `Env`-only resource, and intentional omissions | `apps/worker/src/env.ts`, `apps/worker/.dev.vars.example` |
| Pages wrangler JSONC (with comments + trailing comma, custom domain, service binding, `[vars]`), Pages Function reading `context.env.*`, and Vite config in a sibling folder | `apps/web/wrangler.jsonc`, `apps/web/functions/api/proxy.ts`, `apps/web/vite.config.ts` |
| Worker Hono entry with public routes, path-scoped `app.use('/v1/*', requireAuth())`, `app.route('/v1/tasks', tasks)`, inline `scheduled` cron handler (with error swallowing), cross-file imported `queue` handler (with `ctx.waitUntil`, `message.retry()`, and a looped D1 `UPDATE`), and `c.env.*` / destructured binding reads (including one undeclared `MISSING_KV`) | `apps/worker/src/index.ts`, `apps/worker/src/handlers/queue.ts`, `apps/worker/src/middleware/auth.ts`, `apps/worker/src/routes/tasks.ts` |
| D1 SQL migrations (`migrations/` default) exercising Wrangler numeric ordering (`1_`, `0002_`, `9_`, `10_`, unnumbered `init_indexes.sql`, case-sensitive `.sql` ignoring `Upper.SQL`), `CREATE TABLE`, `ALTER TABLE RENAME/ADD/DROP COLUMN`, `CREATE INDEX`, and `DROP TABLE`, plus a query targeting a missing table (`missing_metrics`) | `apps/worker/migrations/`, `apps/worker/src/services/d1-adversarial.ts` |
| Search Worker with incomplete D1 migration replay (`CREATE VIRTUAL TABLE docs`, `CREATE VIEW open_tasks`) proving queries on `docs`, `open_tasks`, and unmatched tables land in `unverified_tables` rather than `missing_tables` | `apps/search/wrangler.toml`, `apps/search/migrations/0001_search.sql`, `apps/search/src/index.ts` |
| D1 query patterns covering safe bound queries, AST-verified `quoteIdent(table)` and double-quote-doubling helpers through an `env.DB` alias, fixed column-list interpolation, raw-variable injection, `.batch([...])`, `Promise.all(ids.map(...))` loop query, plus adversarial soundness cases (pass-through `format*`/`sanitize*`/`safe*`/`placeholders` helpers, imported and member `unverified_helper` calls, wrong-param regex guard, quote stripping, same-file vs external SQL builders, `.concat`, parameter SQL, conditional reassignment, array `.unshift`/index mutation and declarator/property/object/array/return aliasing, 15-literal static concatenation, `?1` reuse, `SELECT count(*)`, and post-use allowlist guard) | `apps/worker/src/services/task-queries.ts`, `apps/worker/src/services/d1-adversarial.ts`, `apps/worker/src/services/sql-helpers.ts` |
| Browser API client object (`api`) with its own internal call and `import.meta.env` read | `apps/web/src/lib/api.ts` |
| React `.tsx` screen calling `api.get` / `api.post` / `api.patch` / `api.delete` with parameters, destructured props, member expressions, Promise chains, `FormData`, `JSON.stringify`, ternaries, and `useState` | `apps/web/src/screens/Tasks.tsx` |
| Test helper in singular `test/` directory building an unauthenticated Hono test app | `apps/worker/test/helpers.ts` |
| Unit test in `src/__tests__/` registering probe routes, mounting a production sub-app, and touching fake `env.*` bindings that must not leak | `apps/worker/src/__tests__/tasks.test.ts` |

The hand-verified expectations live in `evals/truth/cloudflare-worker.toml`. Update both
together when extending this fixture.
