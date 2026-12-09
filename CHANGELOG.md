# Changelog

All notable changes to Gristle are documented here. This file is intended for consuming applications to track what's new, what changed, and what might break.

---

## [Unreleased]

**Graph schema version 9 -> 22. Existing graphs should be re-ingested** — they hold false call
edges, routes and unauthenticated-route flags that this release stops producing, and lack the new
`Repository`, `Platform`, `WorkerConfig`, `Binding`, `USES_BINDING`, `WorkerEntryPoint`,
`WorkerSecret`, `DurableObject`, `DurableObjectMigration`, `D1Query`, `D1Table`, and `D1Column`
graph facts. A consumer that keys re-ingestion on `schema_version` will refresh on its next access.
(10 brought the call-edge, route, and dependency fixes; 11 the auth, dispatch, and test-file ones;
12 the type-only import flag and the ingested commit below; 13 drops API-client calls from routes;
14 drops routes from test files and remaining API-client call patterns; 15 adds per-folder platform
facts; 16 adds Cloudflare `WorkerConfig` and `Binding` nodes; 17 adds `USES_BINDING` edges,
`REFERENCES_BINDING`, and `Env` interface reconciliation; 18 adds `WorkerEntryPoint` nodes from
wrangler `main` including `scheduled`, `queue`, `email`, and `tail` handlers; 19 adds
`WorkerSecret` nodes reconciling declared vs referenced secret names; 20 adds `DurableObject` and
`DurableObjectMigration` nodes reconciling Durable Object classes against wrangler `[[migrations]]`;
21 adds `D1Query` nodes with SQL interpolation classification, `sql_resolved`, `.bind()` facts,
table access, `LIMIT`, and loop detection; 22 adds `D1Table` and `D1Column` nodes replayed from D1
SQL migrations and links `D1Query` table reads/writes to `D1Table` nodes with explicit missing and
unknown table facts.)

### Added
- **Cloudflare D1 tables from migrations (`(WorkerConfig)-[:HAS_D1_TABLE]->(D1Table)`, `(Binding)-[:DEFINES_D1_TABLE]->(D1Table)`, `(D1Table)-[:HAS_D1_COLUMN]->(D1Column)`, `(D1Query)-[:READS_D1_TABLE]->(D1Table)`, `(D1Query)-[:WRITES_D1_TABLE]->(D1Table)`).**
  Gristle now parses `migrations_dir` (defaulting to `migrations/` relative to the declaring
  wrangler config folder, rejecting path traversals outside the repo) and optional
  `migrations_pattern` on `[[d1_databases]]` (one canonical binding per name per `WorkerConfig`,
  preferring top-level over `[env.<name>]`) and replays case-sensitive `.sql` migration files in
  Cloudflare Wrangler's exact numeric-then-lexical order (`compareMigrationPaths` from
  `@cloudflare/workers-utils@0.63.0` / `wrangler@4.172.1`: `CREATE TABLE`,
  `ALTER TABLE ADD/RENAME/DROP COLUMN`, `ALTER TABLE RENAME TO`, `CREATE [UNIQUE] INDEX`,
  `DROP INDEX`, `DROP TABLE`) to produce the final `D1Table` and `D1Column` schema linked to its
  D1 `Binding` and database. Unknown, oversized (`> max_file_size_bytes`), rolled-back
  (`ROLLBACK` / `ROLLBACK TO`), or unparseable SQL (such as `CREATE TABLE ... AS SELECT`,
  `CREATE VIRTUAL TABLE`, `CREATE VIEW`, unsupported `ALTER TABLE` clauses, invalid
  `migrations_pattern`, missing target tables/columns, or syntax errors) is never guessed — it is
  recorded explicitly in `unresolved_migrations` with `migrations_resolved = false` (and
  `sql_resolved = false` on any affected `D1Table`). Each `D1Query`'s `tables_read` and
  `tables_written` are linked via `READS_D1_TABLE` / `WRITES_D1_TABLE`, while interpolated table
  names set `has_unknown_table = true`, concrete tables absent from a complete replay
  (`migrations_resolved = true`) are recorded in `missing_tables_read` / `missing_tables_written`
  (grouped case-insensitively in `get_d1_tables`), and unmatched names under incomplete replay or
  unresolved `CREATE` statements are recorded in `unverified_tables` rather than reported missing.
  Incremental `update_file` (and `watcher.py`) handles edited, added, and deleted `.sql`
  migration files, replacing stale `D1Table`/`D1Column` nodes and re-linking existing `D1Query`
  edges. Exposed via `QueryEngine.get_d1_tables()`, MCP tool `gristle_d1_tables`, and the
  `[d1_tables]` precision check.
- **Cloudflare D1 SQL queries as facts (`(WorkerConfig)-[:HAS_D1_QUERY]->(D1Query)`, `(Function|File)-[:EXECUTES_D1_QUERY]->(D1Query)`, `(D1Query)-[:RUNS_ON_BINDING]->(Binding)`).**
  Gristle now extracts Cloudflare D1 `.prepare()`, `.exec()`, and `.batch()` queries from
  production JS/TS ASTs (including `env.<BINDING>`, `c.env.<BINDING>`, `context.env`, `this.env`,
  destructured bindings, local aliases like `const db = env.DB`, and `D1Database`-typed receivers,
  excluding test files and non-D1 bindings). Each `D1Query` records normalized `sql_text` (with
  dynamic interpolations marked `${0}`, `${1}`, ...), `sql_resolved` (`false` when SQL cannot be
  statically resolved, such as parameter SQL or opaque external builders — unresolved queries are
  never counted as safe), per-part `interpolation_kinds` (`identifier_helper`, `fixed_column_list`,
  `constant`, `unverified_helper`, `raw_variable`), `is_injectable` (`true` when a `raw_variable`
  or `unverified_helper` reaches SQL text — local helpers are proven ONLY from their AST body,
  never by name; imported and member helpers are marked `unverified_helper`), `.bind()` counts
  against distinct `?NNN` plus bare `?` placeholders (including `.bind(...spread)`), `operation`,
  `tables_read` / `tables_written` (`"unknown"` when table names are interpolated), `has_limit`,
  `in_batch`, and `in_loop`. Incremental `update_file` purges stale `D1Query` nodes and
  re-extracts/re-links updated queries. Exposed via `QueryEngine.get_d1_queries()` (with
  `unresolved` filter, `unresolved_queries`, and `unbounded_selects` excluding `.first()` and
  aggregate-only `SELECT`s), MCP tool `gristle_d1_queries`, and the `[d1_queries]` precision check.
- **Cloudflare Durable Object classes against `[[migrations]]` (`(WorkerConfig)-[:HAS_DURABLE_OBJECT]->(DurableObject)`, `(WorkerConfig)-[:HAS_DO_MIGRATION]->(DurableObjectMigration)`, `(DurableObject)-[:IMPLEMENTED_BY]->(Class)`, `(Binding)-[:BINDS_DURABLE_OBJECT]->(DurableObject)`).**
  Gristle now parses ordered `[[migrations]]` entries (`new_classes`, `new_sqlite_classes`,
  `renamed_classes`, `deleted_classes`, `transferred_classes`) from `wrangler.toml`/`.json`/`.jsonc`,
  replays migration history per environment (using `[env.<name>]` migrations when present, else
  falling back to top-level migrations without merging environments), and reconciles against
  concrete Durable Object classes in production code, named exports/re-exports from wrangler `main`
  (including workspace `package.json` packages and tsconfig path aliases, flagging unresolvable
  non-relative package re-exports as `export_unresolved`), and `[durable_objects]` bindings
  (recognizing `<name>-<env>` self-bindings, cross-Worker `bound_by_scripts` references, and
  excluding external `script_name` bindings and abstract base classes from local mismatch checks).
  `WorkerConfig` gains `migration_tags`. Exposed via `QueryEngine.get_durable_objects()`, MCP tool
  `gristle_durable_objects`, and the `[durable_objects]` / `[do_migrations]` precision checks.
- **TypeScript/JavaScript parser precision (`src/gristle/parsers/typescript.py`):**
  - Type-only re-exports (`export type { Foo } from './x'` and `export { type Foo } from './x'`)
    now set `ParsedImport.is_type_only = True`, so `IMPORTS` edges formed solely of type-only
    re-exports carry `type_only: true` and drop runtime import-cycle / test-coverage edges.
  - JavaScript `class_heritage` (`class Child extends Base` / `extends ns.Base`) and TypeScript
    `member_expression` bases are now extracted into `Class.bases`, adding missing `INHERITS_FROM`
    edges for JavaScript class inheritance.
  - `ParsedClass` gains `is_default_export` (covering `export default class`, `export default Name`,
    and `export { Name as default }`), and `ParsedFile` gains `local_exports` for non-type-only
    local `export { A, B as C }` statements.
- **Cloudflare Worker secrets declared against referenced (`(WorkerConfig)-[:HAS_SECRET]->(WorkerSecret)`, `(Function|File)-[:USES_SECRET]->(WorkerSecret)`).**
  Gristle now reconciles Worker secret **names** (never values) per `WorkerConfig` scope across
  TypeScript `Env` interfaces (string-typed fields absent from `wrangler.*`),
  `.dev.vars.{example,sample,template}` files (key names left of `=` only — real `.dev.vars` is
  never opened or read), `[[secrets_store_secrets]]`, secret-like entries placed in plaintext
  `[vars]` (`looks_secret: true`), and production code references (`env.X` / `c.env.X`).
  `WorkerConfig` gains `dev_vars_template_files`. Exposed via `QueryEngine.get_worker_secrets()`,
  MCP tool `gristle_worker_secrets`, and the `[worker_secrets]` precision harness check.
- **Docs note:** Documented in `README.md` and `docs/integration-guide.md` that `swallows_errors`
  on a `fetch` handler returning 4xx/5xx is normal web behavior and consumers should judge
  `swallows_errors` only for `scheduled` and `queue` handlers.
- **Cloudflare Worker entry points from wrangler `main` (`(WorkerConfig)-[:HAS_ENTRY_POINT]->(WorkerEntryPoint)-[:HANDLES]->(Function)`).**
  Gristle now resolves each `WorkerConfig.main_path` to its source file (`(WorkerConfig)-[:ENTRY_FILE]->(File)`)
  and extracts exported `fetch`, `scheduled`, `queue`, `email`, and `tail` handlers across default-exported
  handler objects, wrapper calls (`withSentry(opts, { ... })`), local `const` objects, `satisfies`/`as`
  expressions, `export { x as default }`, `WorkerEntrypoint` classes (named and anonymous), and Hono/router
  delegates. Inline handlers are synthesized into real `Function` entry-point nodes before Phase 2 so
  `CALLS`, `USES_BINDING`, impact analysis, and dead-export checks trace directly through them; local and
  cross-file imported named handlers are resolved and promoted to `is_entry_point = true`. Each
  `WorkerEntryPoint` carries configured `crons` / `queues` plus AST reliability signals
  (`has_error_handling`, `swallows_errors`, `uses_wait_until`). Exposed via
  `QueryEngine.get_worker_entry_points()`, MCP tool `gristle_worker_entry_points`, and the
  `[worker_entry_points]` precision check.
- **Cloudflare Worker binding uses and `Env` interface reconciliation (`(Function|File)-[:USES_BINDING]->(Binding)`).**
  Gristle's TypeScript and JavaScript tree-sitter parsers now extract Worker binding accesses
  (`env.X`, `c.env.X`, `context.env.X`, `this.env.X`, optional chaining, static subscript keys,
  local `env` aliases, and destructuring from `env` or typed `Env` parameters) across module
  functions, class methods, inline route handlers, and non-function inline middleware / default
  export handlers — excluding `process.env`, `import.meta.env`, `Deno.env`, `Bun.env`, shadowed
  primitive `env` variables, direct calls on `env`, and test files. Each Worker folder scope's
  wrangler bindings and code uses are reconciled against TypeScript `Env` / `Bindings` interfaces
  (supporting `interface Env`, `extends`, intersection types, Hono `{ Bindings: ... }`, ambient
  `declare namespace Cloudflare { interface Env }` / `declare global { interface CloudflareBindings }`,
  and oversized `worker-configuration.d.ts` fallback). `WorkerConfig` gains `has_env_interface` and
  `env_interface_files`; `Binding` gains `in_wrangler`, `in_env_interface`, `env_type`,
  `env_file_path`, and `used_by_count`; undeclared `Env`-only or code-only references link via
  `(WorkerConfig)-[:REFERENCES_BINDING]->(Binding)` (`kind: "undeclared"`, `in_wrangler: false`).
  Exposed via `QueryEngine.get_binding_usage()`, `QueryEngine.get_bindings(include_undeclared=...)`,
  MCP tool `gristle_binding_usage`, and `[binding_uses]` / `[binding_audit]` precision checks.
- **Wrangler configuration and `Binding` nodes (`(Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig)-[:DECLARES_BINDING]->(Binding)`).**
  Gristle now parses `wrangler.toml`, `wrangler.json`, and `wrangler.jsonc` per folder, recording
  `name`, `main`, `main_path`, `compatibility_date`, `compatibility_flags`, `routes`,
  `custom_domains`, `crons`, `queue_consumers`, `assets_directory`, `assets_binding`,
  `pages_build_output_dir`, `var_names`, `environments`, `has_committed_dev_vars` (filename check
  only — `.dev.vars` is never opened or read), and `parse_error`, along with `Binding` nodes for
  D1, KV, R2, Durable Objects, Queue producers, Workers AI, Services, Assets, Rate Limiters
  (`[[ratelimits]]` and `[[unsafe.bindings]]` `type = "ratelimit"`), Hyperdrive, Vectorize,
  Analytics Engine, Browser, Images, Workflows, Send Email, mTLS, Dispatch Namespaces, Version
  Metadata, Secrets Store, unsafe bindings, and `[vars]`. Never stores or logs `[vars]` values —
  only `name`, `has_value`, and `looks_secret`. Exposed via `QueryEngine.get_worker_configs()`,
  `QueryEngine.get_bindings()`, MCP tools `gristle_worker_configs` and `gristle_bindings`, and
  precision harness `[worker_configs]` / `[bindings]` checks. Additive schema change: adds
  `WorkerConfig`, `Binding`, `HAS_WORKER_CONFIG`, and `DECLARES_BINDING`.
- **Platform facts per folder (`(Repository)-[:RUNS_ON]->(Platform)`).** Gristle now records what
  each repository runs on per folder (`scope`), decided from configuration files first
  (`wrangler.toml`/`wrangler.json`/`wrangler.jsonc` including Cloudflare Workers, Pages, D1, KV,
  R2, Durable Objects, Queues, and Workers AI; `supabase/config.toml`; `schema.prisma`;
  `drizzle.config.*`; framework and hosting configs), then project structure, package manifests
  (`package.json`, `pyproject.toml`, `requirements.txt`, `go.mod`, `Cargo.toml`, `Gemfile`,
  `composer.json`), and non-test imports. Never reads `.env*`/`.dev.vars*` or stores `[vars]` or
  secret values. Exposed via `QueryEngine.get_platforms()`, the `gristle_platforms` MCP tool, and
  the `[platforms]` precision harness check. Additive schema change: adds `Repository` (`id`,
  `repo_id`, `name`), `Platform` (`id`, `kind`, `scope`, `config`, `evidence`, `source`,
  `confidence`), and `RUNS_ON`.

### Fixed
- **Eliminated `RecursionError` on deeply nested ASTs and hardened per-file ingest failure isolation (no schema change).**
  Converted all unbounded input-controlled recursive AST and tree walks in `typescript.py`, `python.py`,
  `d1_queries.py`, `d1_tables.py`, `worker_entry_points.py`, `binding_uses.py`, `supabase.py`,
  `worker_durable_objects.py`, and `IngestionPipeline._resolve_inherited_method` to explicit iterative
  stacks or iterative DP (without raising Python's recursion limit), and skipped D1 extraction /
  scope-binding walks when no `.prepare`/`.exec`/`.batch` call is present. Hardened `IngestionPipeline`
  so a failure on one file never aborts ingestion: failed files are recorded in `files_unparsed` /
  `unparsed_files` with sanitized host-path-free reasons, partial nodes/maps from a failed build are
  cleaned up, and a failed `update_file` preserves (or rolls back to) the file's previous graph nodes
  and incoming edges (marking the `unparsed_files` entry `stale: true`). `gristle_ingest` and
  `gristle_ingest_github` now return `status: "partial"` when any file is unparsed (without setting
  `error`) and `status: "failed"` with an `error` message when source files were attempted and
  `files_processed == 0` (and `gristle ingest` exits nonzero on `"failed"`).
- **Test files no longer create routes, and remaining browser API-client calls are dropped.**
  Route extraction, synthetic inline route-handler functions, and router wiring are now skipped
  for test files in TypeScript, JavaScript, and Python (and the pipeline ignores test-file
  routes as defense in depth). Singular `test/` and `spec/` directories (and Python `*_test.py`
  files) are now classified as test files alongside `tests/`, `specs/`, `__tests__/`,
  `*.test.*`, and `*.spec.*`. Client-call filtering also now catches `function_declaration`
  parameters, destructured parameters and `for...of` bindings, member/subscript access on
  data-bound roots (`plan.fields`, `state.body`, `rows[0]`), Promise-chained calls
  (`.then()`/`.catch()`/`.finally()`), `new` expressions (`new FormData()`), pure data
  built-ins (`JSON.stringify()`), data ternaries, non-null assertions (`body!`), and local
  plain-object or HTTP-client bindings (`const api = { ... }`, `axios.create(...)`). No new
  node labels, edge types, or property names are added; only false `Route` nodes and synthetic
  test-file handlers are removed.
- **A browser's API client no longer creates routes.** A web app's calls to its own API,
  `api.get('/v1/people')` or `await api.post('/v1/people', body)`, look like route
  registrations because `api` is a conventional router name, so each became a `Route` with no
  auth and showed up in `gristle_unauthenticated_routes`. A registration now has to pass a
  handler as its last argument (a function, a call, a member such as `controller.create`, a
  spread, an Express handler array such as `[requireAuth, listUsers]`, or a name the file does
  not bind to data) and is never awaited. The elements of a handler array now count as the
  route's middleware and handler, so the `requireAuth` in it authenticates the route. A name bound to data
  is a parameter, a `for...of` variable, an array destructuring (`const [form] = useState()`)
  or a `const` holding a literal. No schema properties change; only false `Route` nodes go. On a
  production Cloudflare Worker monorepo (a Hono API plus a React client), routes drop from 164
  to 106 and routes without auth from 65 to 7; every one of the 58 removed was a client call.
  Known limit: a registration that is awaited (`await app.get(...)` in an async setup) is not
  read as a route.
- **A shell command is found through the file's own `child_process` bindings.** In
  TypeScript and JavaScript, `exec`, `execSync`, `execFile`, `execFileSync`, `spawn` and
  `spawnSync` are tagged only when the call reaches `child_process`: a named or aliased import
  (`import { exec as run }`), the module itself (`import * as cp`, `import cp from`), or
  `require('child_process')` destructured or assigned. Before, a bare `exec` counted whenever the
  file's text contained "child_process", so a `/re/.exec(s)` in such a file, or in a file that
  only named it in a comment, was tagged, and `cp.exec(...)` or an aliased import was missed.
  The same resolved calls feed `llm_output_risk`, so a regex `.exec` after an LLM call is no
  longer a risk. **Tag name change:** a command is now tagged `unsafe_call:child_process.<name>`
  (for example `unsafe_call:child_process.exec`), not `unsafe_call:exec`; `unsafe_call:exec`
  remains Python's builtin. On Kiln (132 TypeScript files) the four `RegExp.prototype.exec`
  calls stay untagged, and one real `execFileSync` in a script, missed before, is found.
- **Auth checks recognized by what they do, not their name.** Middleware such as `operatorOnly`
  that rejects with 401/403 when a request credential is missing, and a handler that verifies
  a webhook signature itself, now authenticate their routes (`Function.auth_guard`). An Origin
  or app-id allow-list answering 403 does not count, nor a login that answers 401 to a wrong
  password: the credential must be a cookie or a header whose name marks one
  (`Authorization`, `*-Key`, `*-Token`, `*-Secret`, `*-Signature`, ...). Middleware built with a
  wrapper, `createMiddleware(async (c, next) => ...)`, is analyzed too.
- **Auth applied in a loop over paths is followed.** `for (const path of ['/a', '/b'])
  app.use(path, mw)` registers the middleware on each path (also over a `const` array, and
  `app.use(PATH, mw)` with `const PATH = '/a'`). On a 2,000-file Hono app this authenticated 16
  operator-only routes reported as open. A parent's `.use()` pattern is now matched against
  each route's path rather than the mount prefix, so `use('/admin', mw)` no longer covers
  `/admin/stats`.
- **Paths an auth middleware exempts stay open.** `if (read && PUBLIC.has(c.req.path)) return
  next()` ahead of the check (literal paths, `startsWith`, method tests) is read, and the matching
  routes and methods are not marked authenticated by that middleware. On the same app this
  returns one deliberately public route to the unauthenticated list. A condition that cannot
  be read (`isPublic(c)`) gives no exemption.
- **`auth.optional` and `optionalAuth` no longer count as authentication**, and names containing
  `author` (`authorMapper`) no longer count as auth anywhere. On a public Express app the five
  routes using `auth.optional` were reported as authenticated, and three of them were also
  hidden from the unauthenticated list by a helper named `authorMapper`. Session loaders
  (`session()`, `cookieSession()`, `passport.initialize()`, `passport.session()`) do not count
  either: they reject nothing.
- **Per-route middleware built by a call is recorded.** `app.get('/me',
  passport.authenticate('jwt'), handler)` and `requireRole('admin')` were dropped from
  `Route.middleware`, so the auth they apply was never seen. They are now recorded by the
  function called.
- **Express mounts are followed.** `app.use(routes)`, `Router().use('/api', api)`, default-exported
  and chained routers now give routes their served URL (`/api/tags`, not `/tags`) and carry
  auth from the mounting call (`app.use('/admin', requireAuth, adminRouter)`).
- **`gristle_unauthenticated_routes` no longer hides a route because it has any middleware.** It
  relies on `has_auth`, so a route whose only middleware is a validator is reported.
- **Production files named `test-*.ts` were classified as tests** (a coverage route, a test
  runner). Such a file is a test only if it has top-level `describe`/`it`/`test` blocks.
- **False `CALLS` edges from method calls on built-ins.** `JSON.parse`, `console.warn`,
  `items.join`, `cache.set`, `c.req.param` were bound to whichever repo function shared the
  method name and reported at *medium* confidence. On a 2,000-file Hono app this was at least
  15% of all call edges (one method showed 515 callers; it has 3). A name-only match on an
  unidentified receiver now carries the new resolution label **`method_name`** (low
  confidence), targets class members only, and is refused for runtime globals, receivers
  imported from a package, and built-in method names. A bare `name()` is no longer bound to a
  class method, to a name imported from a package, or (from production code) into a test file.
  `import { db as database }` receivers now resolve through the import (the alias lookup was
  reversed).
- **Inherited methods were missed during ingestion.** `self.m()` / `this.m()` reaching a base
  class's method looked up the inheritance map before Phase 2 had built it, so the call fell to
  a name guess or produced no edge. The map is now built first; on a 2,000-file Hono app this
  added 141 `dotted` edges and moved 1,457 `this.m()` edges from `same_file` to `dotted`.
- **TypeScript `this.m()` was recorded as a bare `m()`**, so it could not reach an inherited
  method, and a `this.m()` the class does not define (`this.setState` on a React component) was
  bound to another class's `m`. The call keeps its receiver, and such a call gets no edge.
- **A method called on another call's result is followed through the return type.**
  `getService().join()`, `this.clone().run()` (a `this` return type), `new Foo().bar()`, and
  chains of them resolve to the declared return type's method, labeled **`return_type`** (high
  confidence). Without a declared type the call gets the low-confidence `method_name` guess,
  and never a file's own top-level function (`createHash(...).digest()` is not the file's
  `digest`) or the caller itself.
- **Exports used through an `export *` barrel were reported dead.** A hook exported by
  `hooks/useThings.ts` and imported from `@/hooks` (`export * from './useThings'`) was dead,
  because the barrel's edge read as using no names. The barrel chain is now followed. Namespace
  imports (`import * as ns`, `export * as ns`) and whole-module dynamic imports use every export
  (they used none). A destructured dynamic import (`const { a } = await import('./x')`,
  `(await import('./x')).a`) uses only what it takes, and a type-position `import('./x').T` or
  `typeof import('./x')` only that type. On a 2,000-file Hono app: 299 dead exports -> 199, each
  of the 100 removed confirmed in use in another file, and none added.
- **A test that imports only types from a file is no longer linked to it.** `import type { X }`
  (or `import { type A, type B }`) is erased at runtime, but the depth-3 import fallback linked
  the test to every exported function of that file, and a file-level `TESTS` edge was written
  too. On the same app this removes 3,271 depth-3 `TESTS_FUNCTION` edges and 311 `TESTS`
  edges, and adds none.
- **An inline `it()` block now covers what the functions it calls call.** A block calling
  `dispatch()` was linked to `dispatch` only (depth 0), never to what `dispatch` calls, as a
  test function already was (depth 2). It now gets those depth-2 edges, through production
  functions only: what a test helper such as a mock factory calls is setup. On the same app
  this adds 7,868 depth-2 edges from 2,999 blocks (median 2 per block). Like the existing
  depth 2, it follows calls, not branches, so a test whose input returns early can be linked
  to a function it never reaches.
- **`gristle_ingest_github` with a commit SHA.** `ref` was passed to `git clone --branch`,
  which accepts only branch and tag names, so every SHA failed. A full 40-character SHA is now
  fetched directly.
- **Access token left on disk.** The token-bearing clone URL stayed in the stored clone's
  `.git/config`. The remote is reset to the plain URL after cloning, and the token is redacted
  from the error returned (and logged) when a clone fails.
- **`repo_id` used as an unchecked directory name.** `gristle_ingest_github` and `gristle_drop`
  joined the caller's `repo_id` onto the storage root and deleted recursively. An id that is
  not a single path segment (`../x`, `a/b`, an absolute path) is now rejected for ingest and
  skipped for stored-clone removal.
- **Routes on exported, factory-built, and OpenAPI routers were missed.** `export const x = new
  Hono()`, a router created inside a function, and `new OpenAPIHono()` with
  `.openapi(createRoute({...}), handler)` are now detected (117 more routes on the same app).
- **Unauthenticated-route false positives.** Auth applied by the router a sub-router is mounted
  on (`v1.use('*', keyAuth); v1.route('/chat', chat)`) now reaches the mounted routes, across
  files and through nested mounts, honoring registration order. `gristle_unauthenticated_routes`
  now respects `Route.has_auth` (it previously ignored it) and skips routes defined in test
  files. Same app: 537 routes flagged -> 83.
- **Security rule false positives.** `unsafe_call:exec` no longer fires on `RegExp.exec()` in
  JS/TS (a bare `exec`/`spawn` counts only when the file imports `child_process`);
  `hardcoded_secret:GENERIC_SECRET` skips values with whitespace, a `${...}` placeholder, or
  brackets (a CSS selector, markup, prose), while passwords with other punctuation are still
  reported; `sql_injection` requires a string that reads as a SQL statement (the whole
  template literal, which may span lines) and a file that actually calls an executor.
- **Vulnerabilities reported for versions that are not installed.** Advisories were looked up
  for the bottom of the declared range (`^4.12.34`) even when the lockfile installs a patched
  version. The lockfile version is used when a `package-lock.json` or `pnpm-lock.yaml` governs
  the declaring manifest (its own directory's, or the root's for a workspace member).
- **Workspace package dependencies had no version** (and so were never health-checked): nested
  `package.json` manifests are now read; the root manifest wins on a clash.
- **Dependency check downloaded every package's full history.** The npm lookup fetched the
  package root (7 MB for `react`; the registry ignores the `fields` filter) for each
  dependency, in parallel, which spiked ingestion memory to 500+ MB on a monorepo. It now
  fetches the 2 KB `/latest` document.
- JavaScript files now carry app-level auth middleware paths (only TypeScript did).
- **Editing a file made everything in it look uncalled and untested** (file watcher /
  `update_file`). Rebuilding a file's nodes deleted every edge other files held into them, and
  the step meant to restore them was an empty stub. Incoming edges of every type (callers,
  tests, importers, renders, doc references) are now captured before the rebuild and merged
  back, and `tested_by_count` / `is_callback` are refreshed. Also on this path: `TypeField`
  and `Variable` nodes are deleted before the rebuild (each edit used to add a duplicate set),
  and the file's `ACCEPTS` / `RETURNS` edges are re-created. Still not rebuilt until the next
  full ingest: the file's edges to `Dependency` nodes and what the later phases add (env vars,
  models, flags, tokens).
- **Editing a router file no longer drops its routes' prefix and inherited auth.** The watcher
  rebuilt the file's `Route` nodes with only their own path and auth, so a sub-router's routes
  showed as `/stream` and unauthenticated until the next full ingest. Router mounts are now
  re-resolved after each incremental update, from each route's own values, so removing a
  mount or an auth `.use()` (or deleting the file that held it) also takes effect.
- **Import cycles no longer count `import type`.** A cycle whose back edge is only type imports
  is erased by the compiler and is not a runtime cycle; `gristle_cycles` reported it.
- **A name that matches nothing is an error, and a shared name is flagged.** `gristle_tests`
  answered "no tests found" for a misspelled function name. It now says no such function or
  class exists. `gristle_explore`, `gristle_impact`, `gristle_impact_score` and `gristle_tests`
  add `ambiguous_matches` and an `ambiguity_note` when several functions or classes share the
  name, saying which one the answer is for (or that it may combine them).

### Added
- `Route.full_path` — the route path with the prefixes of the routers it is mounted on
  (`/v1/chat/stream` for a route registered as `/stream`). Equals `path` when no mount was
  resolved. Returned by `gristle_routes` and `gristle_unauthenticated_routes`; `gristle_routes`
  also returns `has_auth`.
- `Dependency.resolved_version` — the version the lockfile installs (empty when none is found).
- `CALLS.resolution = "method_name"` (see Fixed). Additive: existing labels are unchanged.
- `IMPORTS.reexports` — the names an importing file only re-exports (`["*"]` for
  `export * from`). `IMPORTS.names` is unchanged.
- `CALLS.resolution = "return_type"` (high confidence): a method called on a call's result,
  resolved through the inner call's declared return type.
- `CALLS.resolution = "dispatch"` (low confidence): `handlers[kind](x)` with a module-level
  `const handlers = { create: onCreate, ... }` links to each entry.
- `Function.auth_guard` (see Fixed).
- `IMPORTS.type_only` — true when every import between the two files is `import type`.
- `Snapshot.commit_sha` — the git `HEAD` the graph was ingested from. `gristle_repos` (and
  `gristle repos`) now report `ingested_commit`, `current_commit`, and `stale` (true when the
  checkout has moved to another commit; null when either is unknown). Uncommitted edits are not
  detected. `gristle_repos` also reports `watching`, since a watched graph reads stale after a
  commit even though the watcher applied each edit.
- Ingest results name the source files skipped for exceeding `GRISTLE_MAX_FILE_SIZE_BYTES`
  (`files_too_large`, capped at 20, with `files_too_large_count`), so a caller knows the graph
  is missing them. They are also logged as a warning.
- The precision harness has a `[cycles]` check: the exact set of import cycles.

### Changed
- **`gristle_flag_analysis` precision (labelling fixes, no schema change).** These change the
  tool's **output fields only** — the graph schema is unchanged, so **no re-ingest is needed**
  (stays schema version 9). Consumers reading the affected keys must update:
  - **`client_only_gated` no longer over-reports.** It previously listed every flag gated only
    in the UI as a possible server-side bypass — on a real repo, 32 entries, mostly noise. It now
    returns only candidates with no in-graph explanation (each tagged `reason: "no server-side
    check found"`) and moves the rest to a new **`client_only_downgraded`** list, each with a
    `reason` — gates only its own accessor, gates only presentation components, or declares a
    server-side counterpart. (32 → 4 real on the pig-knuckle graph.)
  - **`flag_reach`: `models_touched` → `models_in_reach`, plus a new `models_directly_gated`**
    (both with `_count`). `models_in_reach` is the depth-N call-closure superset — it scales with
    the size of the components a flag sits in, so a presentation flag on a large page surfaced 23
    unrelated models. `models_directly_gated` is what the gated functions themselves read/write
    (plus RPCs they call directly) — the number to rank retire-risk by. **Breaking:** switch
    `models_touched`/`models_touched_count` reads to `models_in_reach`/`models_in_reach_count`.
  - **`in_db` → `in_seed` in the report `counts` and the per-flag facts** (`gristle_flag_analysis`
    with a `key`). The value counts flags seeded in migration *source*, not the live flag table —
    it read as a live count (63) when the live table held 96; the honest name says so. **Breaking**
    for consumers reading those output keys. The `Flag` node property `in_db` is unchanged.

## [0.12.0] - 2026-08-07

### Added
- **Design tokens — `Token` nodes from CSS custom properties.** Gristle now models an
  app's design system: it parses CSS custom-property definitions (`--primary: 215 75% 25%`)
  from `:root` selectors and Tailwind v4 `@theme` blocks into `Token` nodes, each
  categorized (color / spacing / typography / radius / shadow / z_index / animation / other)
  and homed in its file via `File-[:CONTAINS]->Token`. A token records the tokens it
  references through `var(--x)` (so a v4 `--color-primary: hsl(var(--primary))` links to
  `--primary`) and whether it lives in the `@theme` utility layer (`source_kind: css_theme`)
  or the semantic `:root` layer (`css_root`). The new `gristle_tokens` tool returns the
  inventory — total, per-category and per-source breakdown, defining files, and the token
  list. This is the first slice of design-system analysis (the definition inventory);
  token *usage* and *drift* detection follow. Detection is on by default
  (`GRISTLE_DESIGN_TOKENS_ENABLED=false` to skip). **Schema version 6 → 7** (re-ingest to
  populate). Now **39 MCP tools**.
- **Design-token usage — `Function-[:USES_TOKEN]->Token` edges.** Gristle now links the
  components/functions that use a design token to it, resolved from two signals: literal
  `className` utility classes (a Tailwind prefix→namespace map turns `bg-primary` into the
  `--color-primary` token, `p-4` into `--spacing-4`, disambiguating `text-primary` (color)
  from `text-lg` (size) by which token exists) and `var(--x)` references in a function's
  body. Both are **name-gated** — only a class/var that resolves to a real Token yields an
  edge, so stock utilities (`flex`), default-scale classes, and arbitrary values
  (`bg-[#fff]`) produce nothing. `gristle_tokens` now reports each token's `used_by` count
  plus `total_uses` and `unused_count` (tokens nothing uses and no other token aliases — the
  dead-token / retire-candidate signal, computed alias-aware so a `:root` `--primary`
  referenced by a `@theme` `--color-primary` isn't called dead). Measured: lax-flow 814
  edges (39/137 tokens unused), pig-knuckle 6,360 edges. **Schema version 7 → 8** (re-ingest
  to populate). Drift detection (styling that bypasses tokens) is the next slice.
- **Design-system drift — `gristle_drift` + `Function` drift properties.** Gristle now
  detects styling that **bypasses** the design tokens: each `Function` carries
  `hardcoded_colors` (hex/rgb/hsl literals), `off_scale_values` (arbitrary dimensions like
  `text-[10px]`/`h-[300px]` that bypass the scale), and `inline_style_count` — all scoped to
  styling context (className arbitrary values + inline `style={{...}}`), deliberately **not**
  bare hex anywhere (which would flag chart palettes / SVG). The new `gristle_drift` tool
  aggregates these into a `summary`, `recurring_colors` (a hardcoded color and how many
  components repeat it — the recurring ones are candidate new tokens; normalized so `#FFF`/
  `#fff` count once), and `worst_files` (ranked by total drift). Together with `gristle_tokens`
  this is the *"does the app match its design system?"* audit. Colors that reference a token
  (`hsl(var(--x))`), state-variant arbitraries (`data-[state=open]`), and `style={var}`
  passthroughs are correctly excluded. Measured: lax-flow 53 hardcoded colors / 200 off-scale
  / 41 inline styles; pig-knuckle 166 / 848 / 2069. **Schema version 8 → 9** (re-ingest to
  populate). Now **40 MCP tools**.

## [0.11.0] - 2026-08-04

### Added
- **`gristle_graph_health` — structural meta-analysis of the ingested graph.** Answers
  two questions about the code graph itself: is it *fully utilized* (are the schema's
  node/edge types populated?) and is it *too flat* (weak connectivity, dead islands,
  shallow call chains?). Returns totals (node/edge counts, edge-to-node ratio),
  `schema_utilization` (present vs. **absent** core node/edge types + coverage ratios:
  routes→`HANDLES`, models→`USES_MODEL`, functions→tested, functions→with-a-caller),
  `topology` (connectivity %, call-graph roles isolated/root/leaf/intermediate as a
  flatness proxy, dark-orphan count, top fan-in hubs), an `assessment` (connectivity
  level + call-graph shape), and factual `flags`. Dual use: read a codebase's
  architecture (well-connected vs. a flat pancake with dead islands), and self-diagnose
  gristle's own extraction coverage — a surprisingly low ratio flags either a thin app
  or a missing extractor (a low `HANDLES` % is how the Next.js page-route gap first
  surfaced). Read-only, runs on the existing graph — no re-ingest, no schema change.
  Now **38 MCP tools**.
- **Next.js App Router page routes now link to their component (`HANDLES`).** A
  `page.tsx`/`layout.tsx` route was synthesized with an inert `handler_name="default"`
  that never matched the file's real default export (`export default function Account()`),
  so the route dead-ended with no `HANDLES` edge — only `route.ts` API handlers connected,
  leaving Next.js *page* routes disconnected from the flagship route→DB story. Page routes
  now resolve their handler to the file's default-export component (named `export default
  function`/`class`, or a bare `export default Name`), so `route → page component →
  CALLS`/`RENDERS` → `USES_MODEL` traces a Server Component page's data access. Anonymous
  or HOC-wrapped default exports (no name to resolve) stay unlinked rather than mis-linking.
  Measured: nextjs-subscription-payments HANDLES 38%→100%; page routes now reach their
  data models (`/account → customers`). **Schema version 5 → 6** (re-ingest to benefit).
- **Inline test coverage — `TestCase-[:TESTS_FUNCTION]->Function` edges (depth 0).** In
  JS/TS, `describe`/`it`/`test` callbacks don't create Function nodes, so the functions a
  test exercises inside an `it('...', () => { ... })` block were invisible to the call
  graph — production functions looked untested and test-file helpers looked dead. Gristle
  now captures the bare calls in each leaf `it()`/`test()` block and links the `TestCase`
  node straight to the functions it exercises, resolved with the same precise machinery as
  regular calls (assertion libs like `expect`/`vi.fn` don't resolve to local functions, so
  they're dropped). This yields **precise per-test coverage** — feeding `tested_by_count`,
  `get_tests_for_entity`, `find_untested`, and `blast_radius` — that the previous coarse
  import-based fallback only approximated (and which never fired for inline-only test
  files), and it **un-orphans test helpers** exercised only inside `it()` blocks. Because
  the new edges originate from `TestCase` nodes, every `CALLS` edge stays `Function ->
  Function` (no consumer query that walks `(:Function)-[:CALLS]->` changes). `TESTS_FUNCTION`
  now has a `depth: 0` tier (inline block) alongside 1/2 (call graph) and 3 (import
  fallback); consumers that read `TESTS_FUNCTION` should accept a `TestCase` source as well
  as `Function`. Measured on real TS repos: pig-knuckle +10.3k precise inline edges / 682
  helpers un-orphaned; zod +787 edges. **Schema version 4 -> 5** (re-ingest to benefit).
- **Feature-flag analysis — `Flag` nodes and `Flag-[:GATES]->Function` edges.** Gristle
  now models an app's feature flags as first-class graph entities and links the code that
  checks them, so "which flags can we retire, what does each gate, how do they interact"
  becomes a query (`gristle_flag_analysis`) instead of a manual grep. A `Flag` is merged
  per key across two definition surfaces — a client registry object
  (`const featureFlags = { KEY: bool }`) and DB migration rows on a configured flag table
  (`INSERT`/`DELETE` on `feature_flags`, netted; reversal/rollback scripts excluded) — and
  three check surfaces: configured check calls (`useFeatureFlag('K')`,
  `isFeatureFlagEnabled(sb, 'K', id)`), direct flag-table reads
  (`.from('feature_flags').eq('id','K')`), and registry/cache member reads
  (`featureFlags.K` / `runtimeFlagCache.K`, which cover wrapper accessors so a flag used
  only through its `isXEnabled()` helper isn't mistaken for dead). A key passed as a
  `const` resolves to the const's value, and key extraction is **position-configured** so a
  non-key string argument (e.g. a 4th-arg log tag) is never taken as the key. Node props:
  `in_registry`, `in_db`, `retired`, `orphan` (checked but defined nowhere),
  `registry_default`, `gates_count`. The report surfaces retire candidates (declared, zero
  gates), orphans, config-gaps (default-off + DB-controlled + no seed row → can't be flipped
  from admin), superseded version families, a dependency/interaction map, and
  **`client_only_gated`** — flags gated in the UI but not server-side (from a client/server
  classification of the gate files), a possible enforcement bypass for anything gating a
  paid/privileged feature. Per-flag `surfaces` (`client`/`server`) is on the detail view.
  **Detection is convention-configured, not heuristic** — `GRISTLE_FLAG_*` settings declare the check
  functions, flag table, and registry/accessor symbols; defaults describe the
  Supabase/`useFeatureFlag` shape, and other conventions (LaunchDarkly, Unleash, …) are just
  alternate values. "Dead"/"config-gap" are code-derived candidates to verify — the
  "fully rolled out → safe to retire" signal needs the live flag table and is not decidable
  from code.
- **MCP tool `gristle_flag_analysis`** — no `key`: the flag health report; with a `key`:
  that flag's facts, the functions it gates, and its **reach / blast radius** — the
  user-facing routes, data models (read/write), and co-gating flags reachable from
  the gated functions, traced through the call / USES_MODEL / CALLS_RPC graph. This is
  the safety check a retire decision needs and that neither grep nor the flag table can
  answer: e.g. a flag whose gate reaches a `write` to a billing table, or whose gating
  function is shared by eight other flags, is not safe to remove in isolation. Reach is
  at function granularity (an upper bound — "what to review", not "what dies").
  `QueryEngine` exposes `analyze_flags` / `flag_gates` / `flag_reach`.

- **Symbol-level dead-export detection.** `detect_dead_exports` now asks "does any file
  import this export **by name**?" instead of the old file-level floor ("is this export's
  file imported by anything at all?"), which marked every export of a file as used the
  moment anything imported that file. `IMPORTS` edges now carry a `names` list (the union
  of symbols each importer pulls from a target); a barrel re-export (`export { X } from
  './x'`) counts as a use of `X`, and an edge without a `names` list keeps a file's exports
  alive (conservative, never over-reports). Measured on a real repo (pig-knuckle): dead
  exports found went from 218 to 724 — the extra 506 were genuinely unused exports living
  in files that were imported for *other* symbols (e2e helpers, script utilities), which
  the floor hid. Barrel-re-exported-but-never-consumed symbols are still counted as used
  (a tighter floor, not yet exhaustive).

### Changed
- **`GRAPH_SCHEMA_VERSION` 2 → 6.** Additive only across all four bumps — no existing label,
  property, or edge was removed or renamed, so existing Cypher keeps working. A consumer that
  tracks the version should re-ingest to benefit: **v3** adds `Flag` nodes + `GATES` edges;
  **v4** adds a `names` list on `IMPORTS` edges (symbol-level dead-export); **v5** adds inline
  `TestCase-[:TESTS_FUNCTION {depth: 0}]->Function` edges; **v6** links Next.js App Router page
  routes to their component via `HANDLES`. The only consumer-facing note: `TESTS_FUNCTION` may
  now originate from a `TestCase` node (not only `Function`) — see the inline-coverage entry.

## [0.10.1] - 2026-08-02

### Fixed
- **BOM-encoded (UTF-16/UTF-32) source files are no longer silently skipped or
  mis-read.** Files were read as UTF-8 and any file with a NUL byte was treated as
  binary and dropped — so a wide-encoding source file (e.g. a Supabase `types_db.ts`
  produced by `supabase gen types typescript > types_db.ts` under PowerShell, which
  emits UTF-16LE with a BOM) was skipped entirely, leaving its models/functions and all
  their data-access edges missing. All source reading is now BOM-aware
  (`ingestion/textio.py`: UTF-32/UTF-16 LE/BE, UTF-8-SIG, else UTF-8), the walker's
  binary check treats a leading wide-encoding BOM as text, and the source read-back that
  backs the `source_code` field decodes the same way (so line numbers still match).
  Verified on a fresh Supabase repo: the data layer (5 models + their `USES_MODEL`
  edges) went from invisible to fully ingested. CRLF/CR newlines are normalized to `\n`
  (unchanged from the prior reader); a UTF-8-BOM file that contains NUL bytes is still
  treated as binary.
- **A BOM-encoded dependency manifest no longer aborts ingestion.** `package.json` /
  `requirements.txt` / `pyproject.toml` were read with strict UTF-8; a UTF-16 manifest
  raised `UnicodeDecodeError` (uncaught) and failed the whole ingest, and a UTF-8-BOM
  manifest silently yielded no dependencies. All three now read BOM-aware.

### Changed
- **`GRAPH_SCHEMA_VERSION` bumped to `2`.** The SQL coverage below adds/repairs
  `DBFunction-[:USES_MODEL]->Model` edges, so existing graphs benefit from a re-ingest.
  Consumers that stamp the schema version auto-refresh once the running service reports
  the higher value.

### Added
- **SQL functions tree-sitter couldn't parse are now recovered.** tree-sitter-sql's
  incomplete plpgsql coverage left ~23% of `CREATE FUNCTION` definitions with no AST
  node at all — most commonly the `SECURITY DEFINER SET search_path = ... ` header
  combined with `IF ... RAISE ... END IF` guards. Table access is now collected from a
  masked, standalone re-parse of each function's dollar-quoted body, so those
  functions' `DBFunction-[:USES_MODEL {access}]->Model` edges appear. Verified on a
  large real schema: +12 correct table edges across previously-invisible stored
  procedures, 0 false positives.

### Fixed
- **SQL table extraction no longer reads tables out of strings or comments.** A table
  named inside a `RAISE`/`EXECUTE` message (`RAISE EXCEPTION $m$cannot delete from
  orders$m$`), and a `CREATE FUNCTION` sitting inside a block comment (a commented-out
  old definition) or a dynamic-SQL string, were being parsed as live SQL — fabricating
  edges or displacing the real definition. Comments and string/dollar-quoted literals
  are now masked before both boundary scanning and table extraction. Signature
  parameters, `DECLARE`/loop variables, and CTE names are subtracted so a standalone
  body's locals can't masquerade as tables.
- **SQL parsing is no longer O(n²) on large function bodies.** `_collect_accesses`
  read `Node.parent` per node (expensive in tree-sitter); parent context is now
  threaded down the walk, cutting a 340 KB function body from ~17 s to ~2 s.

### Added
- **`schema_version` reported by `/health`, `/ready`, and `gristle_ingest_github`.**
  A `GRAPH_SCHEMA_VERSION` integer (in `graph/schema.py`) that bumps only when an
  ingestion change means existing graphs should be re-ingested to benefit (a new
  node/edge type, or new extraction like the 0.9.0 SQL→table edges). Consumers can
  stamp it on their own graph record and re-ingest when the running service reports a
  higher value, so a Gristle upgrade auto-refreshes stale graphs.

### Fixed
- **Capped `mcp[cli]` to `<2`.** `mcp` 2.0 removed `mcp.server.fastmcp` (FastMCP moved
  to the standalone `fastmcp` package), which would break the server import on a fresh
  install/rebuild. Pinned to the 1.x line until a deliberate migration.

## [0.9.0] - 2026-07-18

### Added
- **SQL migrations are parsed to reveal what stored procedures touch.** A new
  tree-sitter-sql parser reads `.sql` files' `CREATE FUNCTION` bodies and links each
  Postgres stored procedure to the tables it reads/writes via
  `DBFunction-[:USES_MODEL {access}]->Model` (`INSERT`/`UPDATE`/`DELETE` = `write`,
  `SELECT`/`FROM`/`JOIN` = `read`). This completes the data-layer trace:
  `route → handler → CALLS_RPC → DBFunction → USES_MODEL → Model`, which previously
  dead-ended at the `DBFunction` node — so a table written *only* by an RPC body
  (credit deduction, entitlement grants) is now visible as a write target.
  `request_trace` crosses RPC bodies to their tables; `gristle_db_functions` now
  returns `writes_tables`/`reads_tables` per function. Both ends are name-gated
  (the SQL function must match a declared `DBFunction`, the table a known `Model`).
  On a real app (595 `.sql` files, 204 functions): 147 `DBFunction→USES_MODEL` edges,
  86/102 functions linked, 48 routes now reach a table through an RPC body.
  `USES_MODEL` edges may now originate from a `DBFunction` as well as a `Function` —
  `MATCH (x)-[:USES_MODEL]->(m:Model)` returns all accessors; pin `(x:Function)` for
  code-only (existing Function-source queries are unaffected). Adds the
  `tree-sitter-sql` dependency.

## [0.8.0] - 2026-07-18

### Added
- **JSX component rendering is now a first-class `RENDERS` edge.** A `<Foo/>` in a
  component's body creates `Function-[:RENDERS]->Function|Class` to the rendered
  component, so the frontend component tree is finally connected in the graph.
  Resolution targets a **component** only (a `Function`, or a concrete `Class` for a
  React class component) — never a `Variable` or a TS interface/type/enum. Crucially
  it resolves **lazy/dynamic-imported** components (`const X = lazy(() => import('./X'))`),
  which previously left every code-split panel islanded. New `component_tree`
  subgraph view (`gristle_subgraph(view="component_tree", center=...)`) walks the
  render tree both directions (what X renders / what renders X). `gristle_explore`
  on a component now returns `renders` and `rendered_by`; impact/blast-radius count a
  component's renderers as dependents; `request_trace` crosses renders so a page
  component reaches its children's data access. On a real app (2,917 files) this
  added 2,325 RENDERS edges and reconnected ~80 previously-islanded components
  (islanded app components 248 → 169).

### Changed (breaking for raw-Cypher consumers)
- **A JSX `<Foo/>` is no longer a `CALLS` edge — it is a `RENDERS` edge.** Renders
  were previously conflated into `CALLS` (a component render appeared as a call).
  They are now de-conflated: `CALLS` is the call graph, `RENDERS` is the render tree.
  Queries that relied on `(:Function)-[:CALLS]->(:Function)` reaching a rendered
  child component must add `|RENDERS` to the relationship pattern (e.g.
  `-[:CALLS|RENDERS]->`). Gristle's own traversal tools (`gristle_impact`,
  `gristle_change_impact`, `blast_radius`/`request_trace` subgraphs) were updated to
  traverse both, so their results do not regress; `gristle_callers`/`gristle_callees`
  stay pure call-graph by design.

## [0.7.0] - 2026-07-17

### Added
- **Cloudflare Workers and services are now recognized as routes.** The
  edge-function route synthesis is generalized: a Worker/service entry file
  (`workers/<name>/src/index.ts`, `services/<name>/src/index.ts`, or
  `apps/<name>/worker/index.ts`) is an HTTP endpoint via its `fetch` handler, so
  it synthesizes an `ALL /<name>` route. It reuses the same handler detection as
  edge functions and adds the common `const handler = {...}; export default
  wrap(opts, handler)` indirection (the handler ref is resolved to its const
  initializer). Worker handlers that delegate to an internal Hono app keep their
  own routes. Detection stays path-gated, so a frontend `export default {...}` is
  never mistaken for a worker. On a real app this added 9 worker routes (all
  handler-linked) and reconnected ~150 previously-islanded worker functions to
  the data layer — `ALL /job-orchestrator` now traces to 16 tables and 7 RPCs.

## [0.6.0] - 2026-07-17

### Added
- **Supabase/Postgres stored functions (RPCs) are now in the graph.** A
  `supabase.rpc('name', {...})` call targets a Postgres function whose body lives
  in SQL — invisible to the table-access edges, yet often where the
  business-critical writes happen (credit deduction, entitlement checks). The
  Supabase generated types' `public.Functions` block is now parsed into
  **`DBFunction`** nodes (typed args, return type, schema), and `.rpc()` calls
  create **`Function-[:CALLS_RPC]->DBFunction`** edges — matched only when the RPC
  name is a declared function, so a stray `.rpc()` on another client never links.
  A new **`gristle_db_functions`** tool lists them with their callers
  (most-used first), and they join the `request_trace` subgraph via `CALLS_RPC`,
  extending the route→DB path to stored procedures. New node type + edge type are
  additive. On a real app: 103 `DBFunction` nodes, 81 `CALLS_RPC` edges across 54
  functions; the most-called are exactly the credit/entitlement procedures. (35
  MCP tools.)
- **Supabase edge functions are now recognized as routes.** A file at
  `supabase/functions/<name>/index.ts` is deployed as an HTTP endpoint, but only
  the classic `serve(...)`/`Deno.serve(...)` form was detected — so on a real
  Supabase app the entire edge-function backend was invisible as routes, and the
  handlers (which do the DB work) were disconnected from the route graph. Route
  synthesis now keys on the **directory convention** (`POST /<name>`) and finds
  the handler across every common registration style: `serve()`/`Deno.serve()`,
  any `serve`-prefixed wrapper (e.g. `serveWithInstrumentation('name', handler,
  {opts})`), `export default { fetch: handler }`, and `addEventListener('fetch',
  handler)`. The inline handler is synthesized into a Function so
  `(:Route)-[:HANDLES]->()-[:CALLS*]->()-[:USES_MODEL]->(:Model)` traces resolve
  an edge function all the way to the Supabase tables it touches; a named handler
  is linked by name. `_`-prefixed shared dirs are skipped, and edge functions
  that route internally with Hono/Express keep their specific routes. On a real
  2,335-file app this took routes from 63 → 190 (all 127 edge functions,
  100% handler-linked) and routes reaching a DB table from 5 → 121.

## [0.5.0] - 2026-07-16

### Added
- **Supabase data-layer extraction.** Repos whose data layer is the Supabase
  client (no ORM) previously produced zero `Model` nodes, so the route→handler→DB
  story was empty exactly where Supabase apps live. Two new sources fix that:
  - The generated types file (`supabase gen types typescript` output) is parsed
    into `Model`/`ModelField` nodes — every table *and view* with columns,
    nullability, and FK relationships (`REFERENCES` + `RELATED_TO` edges,
    `orm: "supabase"`, views marked `docstring: "Supabase view"`). Duplicate
    copies of the generated file are deduplicated: one Model per table,
    preferring the most complete copy.
  - `supabase.from('table').select()/insert()/update()/upsert()/delete()` chains
    now create `USES_MODEL` edges with read/write access. Precision guards:
    string-literal tables only, matched *only* via the chain descriptor (a
    lowercase table name like `users` never links from an ordinary variable such
    as `users.filter(...)`), and the storage API (`.storage.from('bucket')`,
    including the `const storage = supabase.storage` idiom) is excluded.
  Scope: TS/JS clients (`@supabase/supabase-js`); `.rpc('fn')` calls and the
  Python client are not yet linked.

### Changed
- **`gristle_models` is now capped for agent consumption.** Supabase generated
  types put ~200 tables in one repo, and the uncapped list view measured 134k
  tokens on a real app. The list now returns at most 50 models
  (`models_omitted` records the cut; `count` stays exact) with at most 10
  inline `fields`/`relations` per model (`fields_omitted`/`relations_omitted`
  siblings; `fieldCount` still carries the full count), and drops null/false
  field attributes plus `""`-coerced relation props from the list view
  (~11k tokens on the same repo). `gristle_model_detail` keeps the complete,
  uncompacted shape for a single model.

### Fixed
- **Phantom relation on models without relationships.** `gristle_models` and
  `gristle_model_detail` reported one all-null relation entry (`{targetModel:
  null, ...}`) for every model with no `RELATED_TO` edges — 92 of 188 models on
  a real repo. Same FalkorDB behavior as the phantom-caller fix in 0.3.0: a map
  literal inside `collect()` survives an `OPTIONAL MATCH` that matched nothing.
  All-null entries are now filtered from `fields`, `relations`, and
  incoming/outgoing relations.

## [0.4.0] - 2026-07-16

### Added
- **Worktree-aware repo identity.** A git worktree is a checkout of a repository,
  not a separate repository — but identity was a hash of the ingest path, so an
  agent running `gristle_ingest` from each worktree of one repo created one full,
  near-identical graph per worktree (a repo with ~90 worktrees ≈ millions of
  duplicate nodes, unidentifiable afterwards). Worktrees now take their identity
  from the main working tree and share its graph; re-ingesting from any worktree
  refreshes it. Submodules and orphaned (pruned) worktree dirs keep their own
  identity. Passing an explicit `repo_id` still isolates deliberately.
- **`gristle_repos` tool + `gristle repos` / `gristle drop` CLI commands** — the
  graph lifecycle story. Lists every Gristle graph on the server with its source
  `repo_path`, `last_ingested_at`, and node count (read from each graph's own
  ingest snapshot), so stale or orphaned graphs are identifiable and removable
  instead of opaque `gristle_<hash>` names. The `gristle://repos` resource now
  carries the same metadata. (34 MCP tools total.)

### Changed
- **Tool outputs are now capped for agent consumption.** Dogfooding against a
  2,335-file monorepo measured single calls at 28k–68k tokens (`infer_conventions`
  listed all ~1,200 entry points; a hub function's impact returned 588 callers
  three ways) — enough to flood a calling agent's context. Unbounded list fields
  are now capped (callers/files/tests at 25; changeset unions at 50; entry points
  at 20; repo file list at 100; dead exports and env-var listings at 50) with a
  `<field>_omitted: N` sibling whenever items were cut. **All counts and scores are
  computed from the full data** — capping happens only at the projection, so
  `*_count` fields and changeset unions remain exact. `recommendation` now leads
  the change-impact payloads. Measured effect: the audit's worst offenders shrank
  92% (55.5k → 2.8k tokens for hub-function impact) with no information an agent
  acts on lost.
- **Impact payload counts now reconcile with their lists.** Every `*_count` counts
  the same-named list field (`len(field) + field_omitted == field_count`), and
  `gristle_impact` gained the count fields outright. Previously
  `affected_files_count` counted the *transitive* file union while the
  `affected_files` list held only direct-caller files; `gristle_change_impact`'s
  `affected_files` is now that transitive union (the full blast surface — what its
  recommendation always counted), and `gristle_impact_score` reports the union
  separately as `total_affected_files` / `total_affected_files_count`.
- **`gristle ingest` (CLI) now canonicalizes the path before hashing.** Previously
  the raw string was hashed, so `gristle ingest .` produced the *same* repo_id for
  every repository it was run in (silent graph collision between different repos).
  Any CLI-created graph whose ingest path wasn't already in fully-resolved form
  (relative paths, `.`/`..`, different drive-letter case, symlinks) gets a fresh
  graph on next ingest; use `gristle repos` to find and drop the old one. The MCP
  tool already resolved paths, so its graph identities only change for worktrees.
- **`gristle://repos` resource entries for unloaded graphs** now carry
  `repo_id`/`graph`/`repo_path`/`last_ingested_at`/`nodes` (from
  `describe_gristle_graphs`) instead of the old bare `graph_name` key.
- **`gristle_drop` evicts loaded engines by graph name**, so dropping via the
  sanitized repo_id shown by `gristle_repos` (e.g. `my_app` for a repo ingested as
  `my-app`) can no longer leave a stale in-memory engine that resurrects the graph
  on its next query. The CLI no longer tracebacks when FalkorDB is down — every
  command prints the "start it with docker compose" hint instead.

## [0.3.0] - 2026-06-30

### Added
- **Call confidence in impact tools.** Gristle's call resolution is name/heuristic-based,
  not type-resolved, so CALLS edges vary in reliability — every edge has recorded *how*
  it was resolved since 0.1.0, but the tools never exposed it. Now `gristle_impact`,
  `gristle_impact_score` and `gristle_change_impact` return `direct_callers_detail`
  (`[{caller, resolution, confidence}]`) and `low_confidence_callers`, and
  `gristle_changeset_impact` aggregates `low_confidence_callers` across the diff. The
  `recommendation` calls out weakly-resolved edges. `confidence` buckets the resolution
  strategy as `high` (`exact`/`file_scoped`/`typed_receiver`), `medium` (`import`/`dotted`),
  `low` (`same_file`/`unique_global`), or `unknown` (pre-`resolution` graphs). For a
  transitive path it's the weakest edge on the best route — a path is only as reliable as
  its weakest link. Lets an agent act on `high` edges and verify `low` ones instead of
  treating every edge as fact. Existing fields (`direct_callers`, …) are unchanged — this
  is purely additive.
- **Call confidence in `gristle_explore`** — exploring a function now also returns
  `callers_detail` / `callees_detail` (`[{name, resolution, confidence}]`) alongside the
  existing plain `callers` / `callees` name lists, so every tool that reports call edges
  now reports how far to trust them.

## [0.2.0] - 2026-06-30

### Added
- **`gristle_change_impact` tool** — a one-call pre-edit safety check for agents.
  Bundles the scored blast radius + risk level (`get_impact_analysis`) with the
  exact covering tests to run (`get_tests_for_entity`) and a one-line
  recommendation, so an agent can answer "what breaks if I change this, and what
  must I run?" in a single call instead of chaining `gristle_impact_score` +
  `gristle_tests`. (32 MCP tools total.)
- **`gristle_changeset_impact` tool** — the pre-edit safety check for a whole diff.
  Pass every function/class an edit touches and get one aggregated, deduplicated
  view: `external_callers` (callers *outside* the changeset — co-edited symbols are
  excluded, so this is the real surface the edit might break), the de-duplicated
  union of covering `tests_to_run`, `affected_files` (excluding the files being
  edited), and the worst-case `overall_risk_level` / `max_blast_radius_score`.
  Vets a multi-symbol change in a single call. (33 MCP tools total.)

### Fixed
- **`gristle_conventions` errored on every Next.js repo.** The framework-detection
  queries (Next.js API routes / middleware, CSS modules, Supabase edge functions)
  used the Cypher regex operator `=~`, which FalkorDB does not support — so
  `infer_conventions` raised on any repo where the Next.js/Supabase branch ran,
  taking down the whole tool for a core audience. Rewritten to use FalkorDB's
  supported `CONTAINS` / `ENDS WITH` predicates (verified: ai-chatbot now reports
  its 11 `app/api/**/route.ts` endpoints correctly). A mock-only suite can't catch
  this class of bug, so a CI guard (`tests/test_cypher_dialect.py`) now fails fast
  if a FalkorDB-incompatible operator reappears in the shipped Cypher.

## [0.1.1] - 2026-06-29

### Fixed
- **Duplicate-id nodes inflated impact analysis.** Nodes are written with `CREATE`,
  so multiple same-named entities in one file (e.g. several local `create_app`
  helpers, which collide on `qualified_name`) produced duplicate nodes sharing one
  id — and `MERGE` relationships then matched the Cartesian product of those
  duplicate endpoints, fanning one logical edge into many (a `CALLS` pair seen up to
  9×). This inflated `gristle_impact`/`gristle_impact_score` caller counts.
  `BatchCollector` now enforces the id-uniqueness invariant: an already-seen node id
  is dropped (first write wins). On flask: `CALLS` 1090 → 1036 edges with no
  duplicate pairs; node id-duplicates eliminated.
- **Unreachable FalkorDB during engine rehydration** no longer escapes as an
  unhandled `ConnectionError` (which crashed the `repo_overview` resource); an
  unreachable backend now degrades to "repo unavailable."

## [0.1.0] - 2026-06-26

First public release.

### Added
- **Vue / Svelte / Astro single-file components** — `.vue`, `.svelte`, and `.astro`
  files are now parsed (previously skipped entirely). The parser locates the
  embedded `<script>` block (or Astro `---` frontmatter) and analyzes it with the
  existing TypeScript parser, so the script's functions, classes, imports, and
  module variables become first-class graph nodes. The TS/JS is parsed by
  tree-sitter; only the SFC container is scanned to find the block, and non-script
  regions are blanked so line numbers map to the SFC file. No new dependencies. On
  real apps: a Vue RealWorld repo's 22 components yield functions/composables/imports
  linked to their files; a SvelteKit RealWorld repo's components parse cleanly.
- **`gristle_subgraph` MCP tool** — returns a `{nodes, edges, meta}` subgraph for a
  code-visualization *view*, so consumers can SEE relationships, not just list
  them. Three views: `call_hierarchy` (who calls X / what X calls), `blast_radius`
  (what breaks if X changes — callers + covering tests + routes), and
  `request_trace` (HTTP route → handler → functions → DB model, end to end). The
  JSON is directly renderable. Read-only over existing node/edge types — **no
  schema change**. Node `id` is the business id and `label` is the real node label
  (never id-prefix-decoded); edges never dangle; node props are trimmed to a
  per-label allowlist; results cap at `GRISTLE_VIZ_MAX_NODES` (default 300) with
  `meta.truncated`. On a real Express+Prisma app, `request_trace` returns the whole
  surface in one shot: 20 routes + 45 functions + 3 models, 70 edges
  (HANDLES/CALLS/USES_MODEL), zero dangling. New `GRISTLE_VIZ_MAX_NODES` /
  `GRISTLE_VIZ_DEFAULT_DEPTH` / `GRISTLE_VIZ_OUTPUT_PATH` settings.
- **`gristle` CLI** — `ingest`, `overview`, `explore`, `query`, `doctor`, and
  `serve` subcommands (bare `gristle` still starts the MCP server).
- **Engine rehydration** — tools work against previously-ingested repos after a
  server restart (rebuilt from the FalkorDB graph) instead of re-ingesting.
- **`/ready` endpoint** — pings FalkorDB; `/health` is now liveness-only.
- **Parsers** — TS/JS decorator extraction, NestJS controller routes, tsconfig
  `paths`/`baseUrl` import resolution, and SQLAlchemy/Django/TypeORM model
  detection (Model/ModelField/relation nodes).
- **Code → data edges** — new `USES_MODEL` edge (Function → Model, with a
  read/write `access` property) links code that queries a model to it. Covers
  method-chain access (Django/SQLAlchemy/Prisma, e.g. `User.objects.filter()`)
  **and** model/table passed as a call argument — Drizzle `db.insert(chat)` /
  `db.select().from(chat)` and SQLAlchemy `session.query(User)` / `select(User)`.
  Precise by design: an edge requires a read/write verb in the call's method name
  (never from an argument), so incidental name reuse doesn't create false edges.
  Also covers the TypeORM/NestJS repository pattern: a field typed
  `Repository<ArticleEntity>` (constructor param-property) maps
  `this.articleRepository.findOne()` to the `ArticleEntity` model via the field's
  type. On a real NestJS+TypeORM app: USES_MODEL 1 → 32, enabling route → controller
  → service → entity tracing.
- **Inline route handlers** — Express/Hono routes whose handler is an inline
  arrow/function (`app.get('/x', (c) => …)`) now synthesize an entry-point
  Function node, so the route gets a `HANDLES` edge and route→handler→callee/
  model tracing works (previously the callback was anonymous and unlinked).
  On a real Hono repo: routes with a handler went from ~0.5% to 93.8%.
- **Django support** — two fixes that take Gristle from nearly-blind to fully
  connected on Django apps:
  - *URLconf routes*: `urls.py` `path()`/`re_path()`/`url()` and DRF
    `router.register()` now become `Route` nodes (method `ALL`; `include()` and
    `admin.site.urls` mounts are skipped). For class-based views the `HANDLES`
    edge targets the view `Class`.
  - *Transitive model bases*: ORM models are detected even when they subclass a
    custom base (`class Article(TimestampedModel)`) defined in another file;
    abstract Django bases (`class Meta: abstract = True`) are excluded.
    On a real Django REST app: routes 0→11, models 1→5, USES_MODEL 0→26, with
    route→view→model tracing end-to-end.
- **Traversable middleware** — route middleware (`app.get('/x', requireAuth, handler)`)
  was a string list on the Route node; it now also gets `USES_MIDDLEWARE` edges
  (Route → the middleware function/class), resolved same-file and cross-file via
  imports, so you can traverse which middleware guards which routes.
- **Error-flow edges** — functions now record raised/thrown and caught exception
  types (`raises`/`catches` properties), and get `RAISES`/`CATCHES` edges to
  locally-defined exception classes (Python `raise`/`except <Type>`, JS/TS
  `throw new X()`). Re-raised variables (`raise exc`) are excluded — only
  PascalCase types are recorded. On real repos: rw-fastapi 51 RAISES + 19 CATCHES
  edges to custom exceptions; builtins (`ValueError`, …) stay in the property.
- **`USES_VARIABLE` edge** — links a function to an **imported** module-level
  `Variable` it calls a method on (`config.get()`, `schema.parse()`,
  `logger.info()`), making the previously-island `Variable` nodes queryable
  ("which functions use this config / Zod schema / registry?"). Deliberately
  scoped for precision: imported names only (resolved via the file's import map)
  and the function's own parameters are excluded — a measurement across real repos
  showed module-variable names collide with parameter names up to ~30% of the time
  (Python singletons like `app`/`config`/`logger`/`settings`), so a broad
  identifier match would be noisy; import-resolution + parameter-exclusion sidesteps
  it. On real repos: ai-chatbot links Zod schemas / registries / model lists,
  rw-fastapi links auth/cache/service singletons, flask links context-locals — all
  precise. Same-file variable use is not linked (lower value, higher shadowing risk).
- **DRF `permission_classes` on classes** — Django REST Framework class-based
  views now record their `permission_classes = (IsAuthenticated, ...)` attribute
  as a `permission_classes` list on the `Class` node. Class-based-view routes link
  `(:Route)-[:HANDLES]->(:Class)`, so joining through it surfaces a CBV route's auth
  posture (e.g. `AllowAny` vs `IsAuthenticated`) — previously invisible. On a real
  Django REST app: all 11 view classes annotated. Additive data only; it does **not**
  change unauthenticated-route flagging (DRF global defaults are invisible to static
  analysis, so flagging CBVs would risk false positives).
- **`has_error_handling` on functions** — a boolean Function property, true when
  the body contains a `try`/`except` (Python) or `try`/`catch` (JS/TS). Unlike the
  `catches` list it covers bare `except:`, `try`/`finally`, and **all** JS/TS catch
  clauses (which can't name a type), so it's the only error-handling signal for
  TypeScript. On real repos: rw-fastapi 75/659 functions (8 with no named catch),
  ai-chatbot 45/520 (all 45 invisible to `catches`). (Additive boolean property.)
- **`Variable` node type** — module-level `const`/`let`/`var` (TS/JS) and module
  assignments (Python) that aren't functions or classes — config objects,
  validation schemas (Zod), handler/route registries, React contexts, constants —
  are now nodes (`kind`, `value_kind`, `is_exported`) with `CONTAINS`/`EXPORTS`
  edges, instead of being dropped. They register as resolvable entities so imports
  can point at them. (Additive: existing queries are unaffected.)
- **Packaging** — tag-triggered PyPI + GHCR release workflow, single-source
  version (hatch dynamic), and `examples/sample-app`.

### Changed
- **RETURNS/ACCEPTS resolve nested generic return/param types** — type-flow
  edges now peel nested wrappers (`Promise<UserEntity[]>` → `UserEntity`,
  `list[dict[str, User]]` → `User`) and the `X | None` Optional shorthand,
  instead of unwrapping a single layer. Ambiguous multi-type unions
  (`User | Comment`) are left intact (no edge). On a real NestJS+TypeORM app:
  RETURNS edges 28 → 32 (the `Promise<Entity[]>` service signatures), zero new
  false edges.
- **CALLS edges carry a `resolution` confidence property** — `exact`,
  `file_scoped`, `import`, `typed_receiver`, `dotted`, `same_file`, or
  `unique_global` — so consumers can weight/filter call edges by how reliably the
  callee was resolved (e.g. ai-chatbot is ~94% exact/import; heuristic-heavy repos
  are dominated by `dotted`). Multi-site edges keep their highest-confidence label.
- Dotted calls `obj.method()` resolve via the receiver's type annotation —
  whether `obj` is a parameter (`def h(svc: UserService): svc.create()`) or a
  field of the calling method's class (`this.userService.create()`, where
  `userService` is constructor-injected). This precise, annotation-driven step
  runs *before* the weak bare-method-name fallback, fixing a mis-resolution where
  `this.articleService.findAll()` bound to a same-named method on the caller's own
  class (a false self-edge) instead of the service. On a real NestJS app this
  connects controller → service correctly, enabling route → controller → service
  → entity tracing end-to-end.
- Relationship writes are label-scoped so FalkorDB uses the id index instead of
  a full-scan Cartesian product (~2× faster ingest on large repos).
- GitHub ingests keep the clone under `GRISTLE_REPO_STORAGE_PATH` so source
  loading works (removed by `gristle_drop`).

### Fixed
- Ingest no longer aborts on a null `RELATED_TO` relation property; enrichment
  phases (config/schema/docs) are isolated so one failure degrades gracefully.
- MCP tools return a structured `{"error": ...}` (with an actionable message
  when FalkorDB is unreachable) instead of leaking raw exceptions.
- Incremental watch path passed the wrong type to call resolution
  (`AttributeError`); now uses a `BatchCollector`.
- `MERGE` relationship writes mis-bound per-row properties (a property map in a
  MERGE pattern is match criteria in FalkorDB); now applied with `SET`. Affected
  `RELATED_TO` and any merged edge with properties.
- Drizzle foreign keys/relations on multi-line column chains were dropped
  (line-based parsing detached `.references()`); now split on top-level commas
  (e.g. ai-chatbot: 0 → 6 model relations).
- `gristle_impact` double-counted transitive callers (one row per path); now
  one row per node (min depth).
- `detect_unauthenticated_routes` flagged routes that authenticate via an inline
  `auth()` call (e.g. Next.js); now honors a `calls_auth` signal + auth callees.
- Python `is_exported` only fired on `__all__`, leaving `gristle_public_api` and
  coverage empty for most repos; now public module-level names are exported.

---

## [0.0.1] - 2026-02-03

Initial internal scaffold (never published to PyPI; its contents ship as part of
the first public `0.1.0` release above).

### Supported Languages

- **Python** (`.py`, `.pyi`) — full support including pytest patterns, FastAPI/Flask/Django routes
- **TypeScript** (`.ts`, `.tsx`) — full support including React/Next.js, Express/Hono/Fastify routes
- **JavaScript** (`.js`, `.jsx`) — full support including React, Express/Hono/Fastify routes
- **Markdown** (`.md`, `.mdx`) — documentation parsing and code reference extraction
- **ORM schemas** — Prisma (`.prisma`) and Drizzle (`.ts`/`.js`) model/field extraction

### Graph Schema

- **14 node types:** File, Function, Class, Import, Route, TestCase, Document, DocumentSection, Dependency, EnvVar, TypeField, Model, ModelField, Snapshot
- **24 edge types:** CONTAINS, DEFINED_IN, EXPORTS, CALLS, PASSED_TO, USES_HOOK, INHERITS_FROM, IMPORTS, TESTS, TESTS_FUNCTION, USES_FIXTURE, USES_DEPENDENCY, DEPENDS_ON, USES_ENV, REFERENCES, HAS_SECTION, HANDLES, HAS_FIELD, RETURNS, ACCEPTS, HAS_MODEL_FIELD, RELATED_TO, PROMOTED_FROM, USES_MODEL
- **33 property indexes + 2 full-text indexes** (Function.docstring, Class.docstring)

### MCP Tools (30)

| Category | Tools |
|----------|-------|
| Ingestion | `gristle_ingest`, `gristle_ingest_github` |
| Exploration | `gristle_explore`, `gristle_search`, `gristle_conventions`, `gristle_semantic_search`, `gristle_embed` |
| Analysis | `gristle_impact`, `gristle_impact_score`, `gristle_trace`, `gristle_tests`, `gristle_type_usage`, `gristle_data_contract` |
| API surface | `gristle_routes`, `gristle_components`, `gristle_deps`, `gristle_docs`, `gristle_public_api`, `gristle_models`, `gristle_model_detail` |
| Code quality | `gristle_dead_exports`, `gristle_cycles` |
| Security | `gristle_security`, `gristle_unauthenticated_routes` |
| Dependencies & services | `gristle_dependency_health`, `gristle_services` |
| Config & history | `gristle_config`, `gristle_changelog` |
| Lifecycle | `gristle_drop`, `gristle_watch` |

### MCP Resources (2)

- `gristle://repos` — list all ingested repositories
- `gristle://repos/{repo_id}/overview` — statistics for a specific repo

### Deployment Options

- **Local** — stdio transport for local MCP clients
- **Remote** — Streamable HTTP transport with optional bearer token auth
- **Docker** — multi-stage Dockerfile with health check
- **Railway** — `railway.toml` included, one-click deploy

### Key Features

- Three-phase ingestion pipeline with batched `UNWIND` writes
- 6-step call resolution with inheritance-aware MRO walking
- Barrel file (re-export) resolution for Python `__init__.py` and TS/JS `index.ts`
- Framework-aware entry point detection (`is_entry_point` + `entry_point_reason`)
- Function-level test coverage (`TESTS_FUNCTION` edges, `tested_by_count`)
- Callback/handler detection (`PASSED_TO` edges with context)
- Config file parsing and env var extraction (`EnvVar` nodes, `USES_ENV` edges)
- Dead export detection, import cycle detection, public API surface mapping
- Type/data-contract flow (`RETURNS`/`ACCEPTS`/`HAS_FIELD` edges, `TypeField` nodes)
- Security pattern detection and unauthenticated-route flagging
- External service mapping and dependency staleness/CVE checks (npm/PyPI/OSV)
- ORM schema extraction (Prisma, Drizzle) into `Model`/`ModelField` nodes
- Graph snapshots with cross-run changelog diffing
- Per-repo graph isolation (`gristle_{repo_id}`)
- Optional semantic search via sentence-transformers
- Incremental file watching
