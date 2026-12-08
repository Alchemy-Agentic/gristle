# Gristle Integration Guide

For AI agents and applications that consume Gristle via MCP. This is the single reference for graph schema, tool usage, configuration, and deployment.

For internal architecture (parsers, pipeline, call resolution), see [ARCHITECTURE.md](../ARCHITECTURE.md).

---

## Setup

Before any other tool works, you must ingest a repository:

```
gristle_ingest(repo_path="/absolute/path/to/repo")
```

This returns a `repo_id` (a short hash). All other tools accept an optional `repo_id` parameter — if omitted, they default to the most recently ingested repo.

Ingestion parses all source files, builds a graph of functions, classes, imports, and their relationships, then processes documentation. It only needs to be run once per repo. Re-running it rebuilds the graph from scratch.

**Git worktrees share their main repo's graph.** Identity comes from the canonical
repo root: ingesting from a worktree refreshes the main repo's graph (with that
worktree's tree) instead of creating a separate graph per worktree. Submodules keep
their own identity. Pass an explicit `repo_id` if you deliberately want an isolated
graph for a worktree.

**Output caps.** Tool outputs are sized for an agent's context: unbounded list
fields (callers, files, tests, entry points, dead exports, env vars) are capped,
and a sibling `<field>_omitted: N` appears whenever items were cut. Counts and
scores (`*_count`, blast radius, changeset unions) are always computed from the
full data before capping — `len(field) + field_omitted` always equals
`field_count`. For exhaustive listings, run raw Cypher yourself: `gristle query
"<cypher>" --repo-id <id>` from the terminal, or `GraphClient.execute` from
Python (there is no raw-query MCP tool by design — agents get the capped,
summarized views).

For GitHub repos (including private ones), use `gristle_ingest_github` instead:

```
gristle_ingest_github(repo_url="https://github.com/owner/repo", github_token="ghp_...")
```

This clones the repo and runs full ingestion in one step.

---

## Graph Schema

### Node Types

| Label | Key Properties | Purpose |
|-------|---------------|---------|
| `File` | `id`, `path`, `language`, `line_count`, `is_test_file`, `todo_count`, `config_type` | Source or config file |
| `Function` | `id`, `name`, `qualified_name`, `file_path`, `start_line`, `signature`, `docstring`, `is_async`, `is_test`, `is_exported`, `is_component`, `is_entry_point`, `entry_point_reason`, `is_fixture`, `complexity`, `decorators`, `visibility`, `return_type`, `tested_by_count`, `is_callback`, `raises`, `catches`, `has_error_handling`, `hardcoded_colors`, `off_scale_values`, `inline_style_count`, `auth_guard` | Function or method (`raises`/`catches` are exception type-name lists; see `RAISES`/`CATCHES` edges for locally-defined ones. `has_error_handling` is a boolean — true if the body has a `try`/`except` or `try`/`catch`, including bare `except:`/`finally` and all JS/TS catches that name no type. `hardcoded_colors`/`off_scale_values`/`inline_style_count` are design-system **drift** — styling that bypasses the tokens, scoped to className arbitrary values + inline `style`; aggregate with `gristle_drift`) |
| `Class` | `id`, `name`, `qualified_name`, `file_path`, `start_line`, `signature`, `docstring`, `bases`, `is_abstract`, `is_exported`, `kind`, `permission_classes` | Class, interface, type, or enum. `permission_classes` holds a DRF class-based view's `permission_classes` names (e.g. `["IsAuthenticated"]`); join `(:Route)-[:HANDLES]->(:Class)` to read a CBV route's auth posture. Empty for non-DRF classes. |
| `Import` | `id`, `file_path`, `line`, `module_path`, `imported_names`, `is_relative`, `resolved` | Import statement |
| `Route` | `id`, `method`, `path`, `full_path`, `handler_name`, `file_path`, `line`, `middleware`, `has_auth` | HTTP endpoint. Only server registrations in non-test files: test files and browser API client calls (`api.post('/v1/people', body)`) are not routes. `path` is as written at the registration (`/stream`); `full_path` adds the prefixes of the routers it is mounted on (`/v1/chat/stream`) and equals `path` when no mount was resolved. `has_auth` includes auth inherited from a parent router, middleware that resolves to an auth check, and a handler that is one (`Function.auth_guard`: rejects with 401/403 when a request credential is missing or wrong) |
| `TestCase` | `id`, `name`, `block_type`, `file_path`, `start_line`, `parent_describe`, `parametrize_count` | Test block |
| `Document` | `id`, `path`, `title`, `doc_type`, `line_count`, `reference_count` | Markdown file |
| `DocumentSection` | `id`, `file_path`, `heading`, `level`, `start_line`, `end_line` | Doc section |
| `Dependency` | `id`, `name`, `version`, `resolved_version`, `latest_version`, `is_outdated`, `vulnerability_count`, `vulnerabilities`, `checked_at` | External package. `version` is the declared range (`^4.12.34`); `resolved_version` is what the lockfile installs (`4.13.21`, empty without `package-lock.json` / `pnpm-lock.yaml`). Staleness and advisories are checked against `resolved_version` when present |
| `EnvVar` | `id`, `name`, `default_value`, `required` | Environment variable |
| `Model` | `id`, `name`, `qualified_name`, `file_path`, `line_start`, `line_end`, `orm`, `table_name`, `is_junction`, `is_enum`, `primary_key`, `field_count`, `docstring` | Database model/table definition (Prisma, Drizzle, ORM class, Supabase generated types — `orm: "supabase"`, views carry `docstring: "Supabase view"`) |
| `ModelField` | `id`, `name`, `field_type`, `db_type`, `is_primary_key`, `is_nullable`, `is_unique`, `is_indexed`, `has_default`, `default_value`, `is_foreign_key`, `references_model`, `references_field`, `line` | Column/field in a database model |
| `DBFunction` | `id`, `name`, `qualified_name`, `file_path`, `line`, `args`, `arg_count`, `returns`, `schema` | Postgres stored function / RPC (a `supabase.rpc('name')` target), from the Supabase generated types' `public.Functions` block. Body is SQL (not parsed); the callable signature is captured |
| `Variable` | `id`, `name`, `qualified_name`, `file_path`, `start_line`, `end_line`, `kind`, `value_kind`, `is_exported` | Module-level const/let/var (TS/JS) or module assignment (Python) that isn't a function or class — config objects, validation schemas, registries, constants. `kind`: `const`/`let`/`var`/`assignment`; `value_kind`: `object`/`array`/`call`/`new`/`literal`/`reference` |
| `Flag` | `id`, `key`, `in_registry`, `in_db`, `retired`, `orphan`, `registry_default`, `db_seeded_enabled`, `gates_count`, `description`, `line` | Feature flag, merged per key across a client registry object (`const featureFlags = { KEY: bool }`) and DB migration rows on a configured flag table (`feature_flags`). `in_registry`/`in_db` say which surfaces declare it; `orphan` = checked in code but defined nowhere; `retired` = removed by a cleanup migration (reversal/rollback scripts excluded); `registry_default` is the static default. Detection is convention-configured (`GRISTLE_FLAG_*` settings), defaulting to the Supabase/`useFeatureFlag` shape. Query with `gristle_flag_analysis` |
| `Token` | `id`, `name`, `raw_name`, `value`, `category`, `source_kind`, `references`, `file_path`, `line` | Design token — a CSS custom property (`--primary: 215 75% 25%`) from a `:root` selector or a Tailwind v4 `@theme` block. `category` is inferred (`color`/`spacing`/`typography`/`radius`/`shadow`/`z_index`/`animation`/`other`); `source_kind` is `css_theme` (the v4 utility layer) or `css_root` (semantic values); `references` are the token names this value points at via `var(--x)` (a v4 `--color-primary: hsl(var(--primary))` references `--primary`). Deduped per name (first/`:root` definition wins). Query with `gristle_tokens` |
| `Repository` | `id`, `repo_id`, `name` | Root node for the ingested repository, linked to detected `Platform` facts via `RUNS_ON` |
| `Platform` | `id`, `kind`, `scope`, `config`, `evidence`, `source`, `confidence` | Detected runtime, framework, database, or hosting platform fact per folder (`scope`: `"."` or relative directory). Decided from config files first (`wrangler.toml/json/jsonc`, `supabase/config.toml`, `schema.prisma`, `drizzle.config.*`, framework/hosting configs), then project structure, package manifests, and non-test imports. `config` holds the authoritative config path (or `""` when package/structure-only); `evidence` names the proving files/keys/packages and never stores secret or `[vars]` values. Query with `gristle_platforms` |
| `WorkerConfig` | `id`, `file_path`, `scope`, `name`, `main`, `main_path`, `compatibility_date`, `compatibility_flags`, `routes`, `custom_domains`, `crons`, `queue_consumers`, `pages_build_output_dir`, `assets_directory`, `assets_binding`, `var_names`, `environments`, `has_committed_dev_vars`, `parse_error`, `has_env_interface`, `env_interface_files`, `dev_vars_template_files`, `migration_tags` | Parsed Cloudflare Wrangler configuration per `wrangler.toml`/`wrangler.json`/`wrangler.jsonc` file. Never stores `[vars]` values (`var_names` holds names only) and never opens `.dev.vars` (`has_committed_dev_vars` checks filename presence only). `has_env_interface` / `env_interface_files` record TypeScript `Env` interfaces; `dev_vars_template_files` lists `.dev.vars.{example,sample,template}` files in scope; `migration_tags` records ordered `[[migrations]]` tags. Query with `gristle_worker_configs` |
| `Binding` | `id`, `name`, `kind`, `resource`, `scope`, `file_path`, `env`, `has_value`, `looks_secret`, `in_wrangler`, `in_env_interface`, `env_type`, `env_file_path`, `used_by_count`, `migrations_dir`, `migrations_pattern`, `migration_files`, `dropped_d1_tables`, `unresolved_migrations`, `unresolved_created_tables`, `migrations_resolved` | Cloudflare Worker binding declared in a wrangler file (`d1`, `kv`, `r2`, `durable_objects`, `queue`, `workers_ai`, `service`, `assets`, `rate_limit`, `var`, `hyperdrive`, `vectorize`, `analytics_engine`, `browser`, `images`, `workflow`, `send_email`, `mtls`, `dispatch_namespace`, `version_metadata`, `secrets_store`, `unsafe`) or referenced only in a TypeScript `Env` interface / Worker code (`kind: "undeclared"`, `in_wrangler: false`). For `kind: "var"`, `resource` is always `""` and the value is never stored — only `name`, `has_value`, and `looks_secret`. For `kind: "d1"`, `migrations_dir` (defaulting to `migrations/` relative to scope), `migrations_pattern`, `migration_files`, `dropped_d1_tables`, `unresolved_migrations`, `unresolved_created_tables`, and `migrations_resolved` track D1 SQL migration replay (one canonical binding per name per `WorkerConfig`, preferring top-level `[[d1_databases]]`). Query with `gristle_bindings`, `gristle_binding_usage`, and `gristle_d1_tables` |
| `WorkerEntryPoint` | `id`, `kind`, `scope`, `config_file_path`, `file_path`, `handler_name`, `handler_style`, `line`, `crons`, `queues`, `has_error_handling`, `swallows_errors`, `uses_wait_until` | Cloudflare Worker entry-point handler resolved from a wrangler config's `main` file (`kind`: `fetch`, `scheduled`, `queue`, `email`, `tail`; `handler_style`: `inline`, `named_ref`, `router_delegate`, `class_method`). Carries configured `crons` (for `scheduled`) and `queues` (for `queue`), plus handler reliability facts (`has_error_handling`, `swallows_errors`, `uses_wait_until`). Judge `swallows_errors` only for `scheduled` and `queue` handlers — catching errors on a `fetch` handler to return 4xx/5xx is normal web behavior. Query with `gristle_worker_entry_points` |
| `WorkerSecret` | `id`, `name`, `scope`, `config_file_path`, `in_env_interface`, `env_file_path`, `in_dev_vars_template`, `dev_vars_template_path`, `in_secrets_store`, `in_wrangler_vars`, `referenced_by_count` | Cloudflare Worker secret **name** reconciled across TypeScript `Env` interfaces, `.dev.vars.{example,sample,template}` files, `[[secrets_store_secrets]]`, secret-like plaintext `[vars]`, and production code reads. Never reads `.dev.vars` and never stores secret values. Query with `gristle_worker_secrets` |
| `DurableObject` | `id`, `class_name`, `scope`, `config_file_path`, `env`, `is_external`, `script_name`, `binding_names`, `bound_by_scripts`, `in_code`, `class_file_path`, `class_qualified_name`, `exported_from_main`, `export_unresolved`, `extends_durable_object`, `migration_status`, `storage_backend`, `introduced_tag`, `latest_migration_tag`, `renamed_from`, `renamed_to` | Cloudflare Durable Object class reconciled per environment (`env`: `""` for top-level or named `[env.<name>]`) across production code, named exports from wrangler `main` (following workspace packages and tsconfig aliases; `export_unresolved` is `true` when re-exported from an unresolvable non-relative package), `[durable_objects]` bindings (local, `<name>-<env>`, external `script_name`, plus `bound_by_scripts` listing other Workers binding this host class), and replayed `[[migrations]]` (`migration_status`: `migrated`/`unmigrated`/`renamed`/`deleted`/`external`; `storage_backend`: `sqlite`/`kv`/`transferred`/`""`). `introduced_tag` records the migration tag that introduced this class name (the `renamed_classes` tag for a renamed class); `latest_migration_tag` is the most recent tag touching this class name. Query with `gristle_durable_objects` |
| `DurableObjectMigration` | `id`, `tag`, `order`, `scope`, `config_file_path`, `env`, `new_classes`, `new_sqlite_classes`, `renamed_classes`, `deleted_classes`, `transferred_classes` | Ordered Cloudflare Wrangler `[[migrations]]` entry (`order` 1-based; `renamed_classes` formatted as `"From->To"`; `transferred_classes` as `"from_script:From->To"`). Query with `gristle_durable_objects` |
| `D1Query` | `id`, `scope`, `config_file_path`, `file_path`, `line`, `caller_qualified_name`, `binding_name`, `method`, `terminal_method`, `in_batch`, `sql_text`, `sql_resolved`, `operation`, `tables_read`, `tables_written`, `missing_tables_read`, `missing_tables_written`, `unverified_tables`, `unverified_tables_read`, `unverified_tables_written`, `has_unknown_table`, `interpolates`, `interpolation_kinds`, `interpolation_exprs`, `is_injectable`, `has_bind`, `bind_count`, `placeholder_count`, `has_limit`, `in_loop` | Cloudflare D1 SQL query extracted from production JS/TS code (`env.<BINDING>.prepare/exec/batch`, including local aliases and `D1Database`-typed receivers). `sql_text` marks dynamic interpolations as `${0}`, `${1}`, ...; `sql_resolved` is `false` when SQL cannot be statically resolved (never counted as safe); `interpolation_kinds` classifies each part (`identifier_helper`, `fixed_column_list`, `constant`, `unverified_helper`, `raw_variable`); `is_injectable` is `true` when a `raw_variable` or `unverified_helper` reaches SQL text. Interpolated table names record `"unknown"` (`has_unknown_table: true`); concrete tables absent from D1 migrations record `missing_tables_read`/`missing_tables_written` only when `migrations_resolved` is `true`, and otherwise record `unverified_tables` (`unverified_tables_read`/`unverified_tables_written`). Query with `gristle_d1_queries` |
| `D1Table` | `id`, `name`, `scope`, `config_file_path`, `binding_name`, `database_name`, `migrations_dir`, `file_path`, `created_in`, `last_modified_in`, `migration_files`, `primary_key`, `indexes`, `index_names`, `column_count`, `without_rowid`, `strict`, `sql_resolved` | Final Cloudflare D1 table schema replayed in Wrangler's numeric-then-lexical migration order (case-sensitive `.sql`, optional `migrations_pattern`) from its binding's `migrations_dir` (default `migrations/`). `sql_resolved` is `false` if any unknown, rolled-back, or unparseable DDL targeted this table. Query with `gristle_d1_tables` |
| `D1Column` | `id`, `name`, `table_name`, `scope`, `binding_name`, `file_path`, `type`, `nullable`, `primary_key`, `unique`, `indexed`, `has_default`, `default_value`, `references`, `ordinal`, `renamed_from` | Column of a `D1Table` after replaying `CREATE TABLE`, `ALTER TABLE ADD/RENAME/DROP COLUMN`, and `CREATE INDEX` migrations (`renamed_from` preserves the prior name after `RENAME COLUMN`). Query with `gristle_d1_tables` |

### Edge Types

| Type | From | To | Description |
|------|------|----|-------------|
| `CONTAINS` | File, Class | Function, Class, Import, Route, TestCase, Variable, Model, Flag, Token | Container relationship |
| `DEFINED_IN` | Function, Class | File | Reverse of CONTAINS |
| `EXPORTS` | File | Function, Class, Variable | Module exports |
| `CALLS` | Function | Function | Function call. Carries a `resolution` property recording how the callee was resolved, by confidence: `exact` / `file_scoped` / `typed_receiver` / `return_type` / `import` / `dotted` / `same_file` / `dispatch` / `method_name` / `unique_global` — lets consumers weight or filter by reliability. JSX renders are **not** CALLS — see `RENDERS` |
| `RENDERS` | Function | Function, Class | JSX component render (`<Foo/>` in a component's body → `Foo`). De-conflated from `CALLS` so the call graph and the render tree stay separate — a `<Foo/>` never appears as a CALLS edge. Targets a component only: a `Function`, or a concrete `Class` (a React class component), never a `Variable` or a TS interface/type/enum. Carries a `resolution` confidence like CALLS. Resolves lazy/dynamic-imported components (`const X = lazy(() => import('./X'))`) to the real component, not the local lazy binding. Query the render tree with the `component_tree` subgraph view |
| `PASSED_TO` | Function | Function | Function reference passed as argument (with `context` property: middleware, route_handler, callback, array_method, argument, jsx_callback) |
| `USES_HOOK` | Function | Function | React hook usage (subset of CALLS) |
| `RAISES` | Function | Class | Function raises/throws a locally-defined exception class (Python `raise`, JS/TS `throw new`). Builtin/library exceptions (no Class node) stay in the function's `raises` property |
| `CATCHES` | Function | Class | Function catches a locally-defined exception class (Python `except <Type>`). Other caught types stay in the function's `catches` property |
| `INHERITS_FROM` | Class | Class | Class inheritance |
| `IMPORTS` | File | File | File-level import dependency. Carries `names` — the union of the symbols the importing file pulls from the target across all its import statements (a barrel `export { X } from './x'` records `X`; `export * from` and `import * as` record `*`). Also carries `reexports` — the names the file only re-exports and does not use itself (`["*"]` for `export * from './x'`), so dead-export detection can follow a barrel instead of reading its `*` as "uses everything". Powers symbol-level dead-export detection; both are absent on edges written by the incremental watcher (treated conservatively as importing everything). `type_only` is true when every import between the two files is `import type`; `gristle_cycles` skips such edges |
| `TESTS` | File | File | Test file covers production file (it imports a runtime value from it; a type-only import does not count) |
| `TESTS_FUNCTION` | Function, TestCase | Function | A test exercises a production (or helper) function. The source is a test `Function` **or** a `TestCase` node — inline `it()`/`test()` blocks create no Function node, so their callback's calls are attributed to the `TestCase` directly. `depth` property: `0`=inline test-block call (precise), `1`=direct call from a test function, `2`=one call further (what a test function's or an inline block's direct callee calls), `3`=import-based JS/TS fallback (not through a type-only import). Feeds `Function.tested_by_count`; un-orphans test helpers that are only exercised inside `it()` blocks |
| `USES_FIXTURE` | Function | Function | Test uses pytest fixture (by parameter name) |
| `USES_DEPENDENCY` | Function | Dependency | Uses external package |
| `USES_VARIABLE` | Function | Variable | Function calls a method on an **imported** module-level `Variable` (`config.get()`, `schema.parse()`, `logger.info()`). Import-resolved and parameter-excluded for precision (same-named params/locals don't link); same-file variable use is intentionally not linked |
| `DEPENDS_ON` | File | Dependency | File-level external dependency |
| `REFERENCES` | DocumentSection | Function, Class, File | Doc references code |
| `HAS_SECTION` | Document | DocumentSection | Doc contains section |
| `HANDLES` | Route, WorkerEntryPoint | Function, Class | Route or Worker entry-point handler. From `Route`: targets a `Function` for function/arrow handlers or a `Class` for Django/DRF CBVs. From `WorkerEntryPoint`: targets the concrete `Function` (inline, named/imported ref, or `WorkerEntrypoint` class method) serving `fetch`/`scheduled`/`queue`/`email`/`tail` |
| `USES_MIDDLEWARE` | Route | Function, Class | Middleware applied to a route (`app.get('/x', requireAuth, handler)`), resolved to the middleware function/class. Unresolved names remain in the route's `middleware` property |
| `DEFINED_IN` | EnvVar | File | Env var defined in config file |
| `USES_ENV` | File | EnvVar | Source file references env var |
| `HAS_MODEL_FIELD` | Model | ModelField | Model's column/field |
| `REFERENCES` | ModelField | Model | FK relationship (when `is_foreign_key: true`) |
| `RELATED_TO` | Model | Model | High-level relationship (with `relation_type`, `foreign_key_field`, `through_model`, `orm_hint` properties) |
| `PROMOTED_FROM` | Model | Class | Link to source Class node (ORM class promoter) |
| `USES_MODEL` | Function, DBFunction | Model | Reads/writes a data model (with `access`: `read`/`write`). From a **`Function`**: method-chain access (Django/SQLAlchemy/Prisma), model/table passed as an argument (Drizzle `db.insert(x)` / `db.select().from(x)`, SQLAlchemy `session.query(X)`), the TypeORM/NestJS repository pattern (a `Repository<Entity>`-typed field → `this.fooRepository.find()` links to `Entity`), and Supabase/PostgREST string-literal table access (`supabase.from('users').select()`; `.storage.from('bucket')` excluded). From a **`DBFunction`**: the tables a Postgres stored-procedure BODY touches, parsed from `.sql` migrations (`INSERT`/`UPDATE`/`DELETE` = `write`, `SELECT`/`FROM`/`JOIN` = `read`), so a table written only by an RPC is visible as a write target. `MATCH (x)-[:USES_MODEL]->(m:Model)` gets all accessors; pin `(x:Function)` for code-only |
| `CALLS_RPC` | Function | DBFunction | Code invokes a Postgres stored function via `supabase.rpc('name', {...})`. Created only when `'name'` matches a declared `DBFunction`, so a stray `.rpc()` on another client never links. Extends the route→DB path to stored procedures — and with the `DBFunction-[:USES_MODEL]->Model` edges above, all the way to the tables the procedure mutates (they appear in a `request_trace` subgraph) |
| `USES_TOKEN` | Function | Token | A component/function uses a design token — resolved from a literal `className` utility class (a Tailwind prefix→namespace map: `bg-primary`→`--color-primary`, `p-4`→`--spacing-4`, `text-lg` vs `text-primary` disambiguated by which token exists) or a `var(--x)` reference in its body. **Name-gated**: only a class/var that resolves to a real `Token` yields an edge (stock utilities like `flex`, default-scale classes, and arbitrary `bg-[#fff]` values produce nothing). Feeds each token's `used_by` count and the dead-token / retire-candidate signal |
| `GATES` | Flag | Function | A feature flag gates a function that checks it, via a configured check call (`useFeatureFlag('K')`, `isFeatureFlagEnabled(sb, 'K', id)`), a direct flag-table read (`.from('feature_flags').eq('id','K')`), or a registry/cache member read (`featureFlags.K` / `runtimeFlagCache.K`). A key passed as a `const` resolves to the const's value. The count mirrors `Flag.gates_count`; a registry flag with zero gates is a retire candidate. Key extraction is position-configured, so a non-key string argument (a log tag) is never taken as the key |
| `RUNS_ON` | Repository | Platform | The repository runs on a detected platform fact (`Platform.kind`) in folder `Platform.scope`, backed by `Platform.config` and `Platform.evidence` |
| `HAS_WORKER_CONFIG` | Repository | WorkerConfig | Connects the repository to each parsed Wrangler configuration file |
| `DECLARES_BINDING` | WorkerConfig | Binding | A Wrangler configuration declares a Cloudflare binding (`env.<name>`, `in_wrangler: true`) |
| `REFERENCES_BINDING` | WorkerConfig | Binding | A binding referenced by a Worker scope's TypeScript `Env` interface and/or production code (`env.X` / `c.env.X`) that is not declared in `wrangler.*` (`kind: "undeclared"`, `in_wrangler: false`) |
| `USES_BINDING` | Function, File | Binding | Production Worker code accesses `env.<name>` / `c.env.<name>` / `this.env.<name>` (or destructures from `env`). Source is `Function` (including methods and inline route handlers), or `File` for non-function inline middleware / module-level default-export handlers. Excludes `process.env`, `import.meta.env`, `Deno.env`, `Bun.env`, and test files |
| `ENTRY_FILE` | WorkerConfig | File | Connects a Wrangler configuration to its resolved `main` source file |
| `HAS_ENTRY_POINT` | WorkerConfig | WorkerEntryPoint | Connects a Wrangler configuration to each Worker handler exported from its `main` file (`fetch`, `scheduled`, `queue`, `email`, `tail`) |
| `HAS_SECRET` | WorkerConfig | WorkerSecret | Connects a Wrangler configuration to each Worker secret name declared or referenced in its folder scope (names only, never values) |
| `USES_SECRET` | Function, File | WorkerSecret | Production Worker code accesses a Worker secret via `env.<name>` / `c.env.<name>` (excludes test files) |
| `HAS_DURABLE_OBJECT` | WorkerConfig | DurableObject | Connects a Wrangler configuration to each Durable Object class reconciled for its scope (local classes from code, bindings, and migrations, plus external `script_name` bindings) |
| `HAS_DO_MIGRATION` | WorkerConfig | DurableObjectMigration | Connects a Wrangler configuration to each ordered `[[migrations]]` entry |
| `IMPLEMENTED_BY` | DurableObject | Class | Connects a `DurableObject` node to its concrete implementing `Class` node in the code graph when present in code |
| `BINDS_DURABLE_OBJECT` | Binding | DurableObject | Connects a `[durable_objects]` `Binding` node (`kind: "durable_objects"`) to the `DurableObject` class it binds |
| `HAS_D1_QUERY` | WorkerConfig | D1Query | Connects a Wrangler configuration to each D1 SQL query executed in its folder scope |
| `EXECUTES_D1_QUERY` | Function, File | D1Query | Connects the calling production `Function` (or `File` for module-level queries) to each `D1Query` it constructs/executes |
| `RUNS_ON_BINDING` | D1Query | Binding | Connects a `D1Query` to the D1 `Binding` node it executes against |
| `HAS_D1_TABLE` | WorkerConfig | D1Table | Connects a Wrangler configuration to each active D1 table replayed from its migrations |
| `DEFINES_D1_TABLE` | Binding | D1Table | Connects a D1 `Binding` (`kind: "d1"`) to each active `D1Table` in its database schema |
| `HAS_D1_COLUMN` | D1Table | D1Column | Connects a `D1Table` to each of its final columns |
| `READS_D1_TABLE` | D1Query | D1Table | Connects a `D1Query` to each matching `D1Table` it reads (interpolated/missing tables create no guessed edge) |
| `WRITES_D1_TABLE` | D1Query | D1Table | Connects a `D1Query` to each matching `D1Table` it writes (interpolated/missing tables create no guessed edge) |

### Indexes

73 property indexes on node `id`, `name`, `class_name`, `tag`, `qualified_name`, `file_path`, `path`, `module_path`, `method`, `doc_type`, `orm`, `kind`, `scope`, `operation`, `binding_name`, `table_name`. Two full-text indexes on `Function.docstring` and `Class.docstring`.

---

## MCP Tools Reference

### Recommended First Call: `gristle_conventions`

When you start working on an unfamiliar codebase, call this first. It returns:
- Language breakdown (Python, TypeScript, etc.)
- File structure patterns (where components live, where tests live)
- Route methods and entry points
- Most-imported files (core modules)
- Visibility distribution
- `frameworks` object with detected frameworks and their conventions
- `production_components` and `documentation_components` counts

This gives you the mental model of the project before you start exploring specifics.

**Example response (abbreviated):**
```json
{
  "project_overview": {
    "nodes": {"File": 38, "Function": 928, "Class": 161, "Import": 167, "Route": 5},
    "relationships": {"CALLS": 1546, "INHERITS_FROM": 62, "IMPORTS": 58, "TESTS": 27},
    "languages": ["python"],
    "most_called_functions": [
      {"name": "src/marshmallow/schema.py::Schema.dump", "caller_count": 89},
      {"name": "src/marshmallow/schema.py::Schema.load", "caller_count": 72}
    ]
  },
  "conventions": {
    "languages": {"python": 38},
    "test_locations": {"tests": 27},
    "entry_points": [],
    "most_imported_files": [
      {"path": "src/marshmallow/schema.py", "imports": 12},
      {"path": "src/marshmallow/fields.py", "imports": 8}
    ]
  }
}
```

---

### `gristle_explore(entity)`

The general-purpose "tell me about this" tool. Pass a function name, class name, qualified name, or file path. Gristle auto-detects the type and returns the appropriate detail.

**When to use:** You know the name of something and want to understand it — its signature, where it lives, what it calls, what calls it.

**Entity name formats (from most specific to least):**
| Format | Example | Precision |
|--------|---------|-----------|
| Qualified name | `src/marshmallow/schema.py::Schema.validate` | Exact match |
| Class.method | `Schema.validate` | Usually unique |
| Short name | `validate` | May match multiple entities |
| File path | `src/marshmallow/schema.py` | Returns file overview |

**Prefer qualified names** when you already know the file path. Use short names for discovery.

**Example — exploring a function:**
```
gristle_explore(entity="Schema.validate")
```
```json
{
  "type": "function",
  "name": "validate",
  "qualified_name": "src/marshmallow/schema.py::Schema.validate",
  "signature": "def validate(self, data, *, many=None, partial=None) -> dict[str, list[str]]",
  "docstring": "Validate data against the schema...",
  "file_path": "src/marshmallow/schema.py",
  "start_line": 811,
  "end_line": 838,
  "class_name": "Schema",
  "is_async": false,
  "complexity": 3,
  "callers": [
    "tests/test_schema.py::test_multiple_errors_can_be_stored_for_a_given_index",
    "tests/test_schema.py::TestRequiredFields.test_allow_none_custom_message"
  ],
  "callees": ["src/marshmallow/schema.py::Schema._do_load"],
  "callers_detail": [
    {"name": "tests/test_schema.py::test_multiple_errors_can_be_stored_for_a_given_index",
     "resolution": "import", "confidence": "medium"},
    {"name": "tests/test_schema.py::TestRequiredFields.test_allow_none_custom_message",
     "resolution": "import", "confidence": "medium"}
  ],
  "callees_detail": [
    {"name": "src/marshmallow/schema.py::Schema._do_load",
     "resolution": "file_scoped", "confidence": "high"}
  ],
  "source_code": "def validate(self, data, *, many=None, partial=None):\n    ..."
}
```

`callers` / `callees` are plain name lists; `callers_detail` / `callees_detail` add how
reliably each call edge was resolved — see [Call confidence](#call-confidence). Verify
`low`-confidence edges before relying on them.

**Example — exploring a class:**
```
gristle_explore(entity="Schema")
```
```json
{
  "type": "class",
  "name": "Schema",
  "qualified_name": "src/marshmallow/schema.py::Schema",
  "bases": [],
  "file_path": "src/marshmallow/schema.py",
  "methods": [
    {"name": "dump", "signature": "def dump(self, obj, *, many=None)", "visibility": "public"},
    {"name": "load", "signature": "def load(self, data, *, many=None, partial=None)", "visibility": "public"},
    {"name": "_do_load", "visibility": "protected"}
  ],
  "hierarchy": ["Schema"]
}
```

**Example — exploring a file:**
```
gristle_explore(entity="src/marshmallow/fields.py")
```
```json
{
  "type": "file",
  "path": "src/marshmallow/fields.py",
  "language": "python",
  "line_count": 1872,
  "classes": [
    {"name": "Field", "start_line": 52},
    {"name": "String", "start_line": 310},
    {"name": "Integer", "start_line": 380}
  ],
  "functions": [],
  "tested_by": ["tests/test_deserialization.py", "tests/test_serialization.py"]
}
```

**Fallback behavior:** If no exact match is found, Gristle automatically runs a search and returns matching results.

---

### `gristle_impact(entity_name)`

**When to use:** BEFORE modifying any function or class. This tells you the blast radius — everything that would break if you change this entity.

```
gristle_impact(entity_name="Schema.dump")
```
```json
{
  "target": "src/marshmallow/schema.py::Schema.dump",
  "target_type": "Function",
  "target_file": "src/marshmallow/schema.py",
  "direct_callers": [
    "tests/test_serialization.py::test_nested_field_many_serializing_generator",
    "tests/test_serialization.py::TestSchemaSerialization.test_serialize_with_missing_param_callable"
  ],
  "affected_files": ["tests/test_serialization.py", "tests/test_schema.py"],
  "transitive_callers": ["..."],
  "total_affected_files": ["tests/test_serialization.py", "tests/test_schema.py", "tests/test_registry.py"],
  "test_files": ["tests/test_serialization.py"],
  "test_functions": [
    {"test_name": "test_nested_field_many_serializing_generator", "via": "calls"}
  ]
}
```

Key fields to check:
- `direct_callers` — functions that call this directly (will break first)
- `total_affected_files` — every file that transitively depends on this
- `test_files` / `test_functions` — what tests cover this (run these after your change)
- `direct_callers_detail` — each direct caller with **how reliably its call edge was
  resolved**: `[{caller, resolution, confidence}]`
- `low_confidence_callers` — the subset whose edges are weakly resolved

#### Call confidence

Gristle's call resolution is name- and heuristic-based, not type-resolved (see
[Scope](../README.md#scope-and-what-it-isnt)), so **not every CALLS edge is equally
trustworthy**. Every edge records *how* it was resolved, and the impact tools bucket
that into a `confidence` you can act on:

| `confidence` | `resolution` strategies | How to treat it |
|--------------|------------------------|-----------------|
| `high` | `exact`, `file_scoped`, `typed_receiver`, `return_type` | Trust it. `return_type` means a method called on another call's result (`getService().join()`), followed through the inner call's declared return type |
| `medium` | `import`, `dotted` | Normally right; spot-check on risky edits |
| `low` | `same_file`, `dispatch`, `method_name`, `unique_global` | Verify the call site by hand before relying on it. `dispatch` means a call through a dispatch table that may reach this function |
| `unknown` | (edge has no label) | Graph ingested before `resolution` existed — re-ingest |

For a transitive path, confidence is the **weakest edge on the best route** — a path is
only as reliable as its weakest link. This lets an agent calibrate: act on `high`
edges, and verify `low` ones before treating them as blast radius.

---

### `gristle_impact_score(entity_name, include_source?)`

Enhanced impact analysis with blast radius scoring (0-100) and risk classification. Returns:
- `blast_radius_score` (0-100): Combined impact metric
- `risk_level`: low/medium/high/critical classification
- `direct_impact_score`: Based on direct callers, callbacks, routes, entry points
- `transitive_impact_score`: Based on transitive callers, affected files, test coverage

Higher scores indicate more risk. Critical (85+) changes require extra care.

---

### `gristle_change_impact(entity_name, repo_id?)`

One-call **pre-edit safety check** — call it before modifying a function/class.
Bundles, in a single response:
- `blast_radius_score` (0-100) + `risk_level`, plus `direct_callers` / `affected_files`
- `direct_callers_detail` + `low_confidence_callers` — see [Call confidence](#call-confidence)
- `tests_to_run`: the exact covering tests to run before and after the change
- `recommendation`: a one-line summary (calls out low-confidence edges when present)

Saves chaining `gristle_impact_score` + `gristle_tests` — the whole "is this safe to
edit, and how do I verify it?" question at once. Returns `{"error": ...}` if the
entity isn't found.

---

### `gristle_changeset_impact(entity_names, repo_id?)`

The `gristle_change_impact` of a whole **diff**. Pass every function/class your
change touches; get one aggregated, deduplicated view:
- `external_callers` / `external_callers_count`: callers **outside** the changeset —
  a co-edited symbol calling another isn't blast radius, so it's excluded. This is
  the real surface the edit might break.
- `tests_to_run` / `tests_to_run_count`: the de-duplicated union of every entity's
  covering tests.
- `affected_files`: files touched by external callers, excluding the files being edited.
- `overall_risk_level` + `max_blast_radius_score`: worst case across the set.
- `low_confidence_callers`: external callers whose call edge was weakly resolved — see
  [Call confidence](#call-confidence).
- `entities`: per-entity risk summary; `not_found`: requested names that didn't resolve.
- `recommendation`: a one-line summary.

Use it when an edit spans multiple functions/files to vet the combined blast radius
and the full test set in a single call. Returns `{"error": ...}` only if **none** of
the requested entities resolve.

---

### `gristle_data_contract(entity_name, repo_id?)`

Returns the input/output data contract for a function — what types it accepts and returns, with field details.

- `entity`: qualified name of the function
- `signature`: full function signature
- `inputs`: list of `{param_name, type, kind, fields}` — each accepted type with its fields
- `output`: `{type, kind, fields}` — the return type with its fields, or `null`

Useful for: understanding API boundaries, validating data flow between functions, architecture reviews.

---

### `gristle_type_usage(type_name, repo_id?)`

Returns all usage of a type across the codebase — where it's accepted, returned, and referenced as a field.

- `type`: name of the type/interface/class
- `kind`: interface, class, type, dataclass, etc.
- `fields`: list of fields on the type
- `accepted_by`: functions that accept this type as a parameter
- `returned_by`: functions that return this type
- `referenced_in_fields`: other types that reference this type in their fields

Useful for: understanding type dependencies, finding all consumers/producers of a data type.

---

### `gristle_search(query, search_type?, limit?)`

**When to use:** You don't know the exact name. You're looking for something related to a concept.

**Search types:**
- `"name"` — match against function/class/file names (fast, precise)
- `"docstring"` — match against docstrings (finds by description)
- `"all"` — match both name and docstring (default)

```
gristle_search(query="serialize", search_type="name", limit=5)
```
```json
{
  "query": "serialize",
  "count": 5,
  "results": [
    {"type": "Function", "name": "serialize", "qualified_name": "src/marshmallow/schema.py::Schema.serialize", "file_path": "src/marshmallow/schema.py"},
    {"type": "Function", "name": "_serialize", "qualified_name": "src/marshmallow/fields.py::Field._serialize"},
    {"type": "Class", "name": "TestSchemaSerialization", "qualified_name": "tests/test_serialization.py::TestSchemaSerialization"}
  ]
}
```

**Tips:**
- Search is case-sensitive for names. Use `"all"` type if unsure.
- Search uses `CONTAINS` matching, not prefix. `"serial"` matches `"serialize"` and `"_serialize"`.
- After finding what you need, use `gristle_explore` on the qualified name for full detail.

---

### `gristle_trace(from_entity, to_entity, max_hops?)`

**When to use:** You want to understand how two pieces of code are connected. "How does data flow from the HTTP handler to the database?"

```
gristle_trace(from_entity="create_order", to_entity="validate", max_hops=5)
```
```json
{
  "from": "create_order",
  "to": "validate",
  "paths": [
    {"path": ["OrderService.create_order", "Schema.load", "Schema._do_load", "Schema.validate"], "hops": 3}
  ]
}
```

If no path is found, the entities may not be connected through call relationships within the hop limit. Try increasing `max_hops` or check if the connection is through imports/inheritance rather than calls.

---

### `gristle_tests(entity?, mode?)`

**Mode `"find"`** — find tests that exercise a specific entity:
```
gristle_tests(entity="Schema.dump", mode="find")
```
Returns test functions that call this entity (directly or transitively up to 3 hops), plus test files that cover the entity's file.

**Mode `"coverage"`** — find untested code:
```
gristle_tests(mode="coverage")
```
Returns exported, non-test functions with no test callers, ordered by complexity (most complex untested functions first).

**Mode `"coverage_detail"`** — function-level coverage with depth info.

**Mode `"untested_critical"`** — exported functions with callers but no tests.

---

### `gristle_routes(method?)`

**When to use:** Understanding the API surface. Finding which handler to modify for a specific endpoint.

```
gristle_routes()                    # All routes
gristle_routes(method="POST")       # Only POST endpoints
```
```json
{
  "count": 5,
  "routes": [
    {"method": "ALL", "path": "/new_quote", "handler": "new_quote", "file_path": "examples/flask_example.py", "line": 28}
  ]
}
```

**Supported route patterns:**
- **Python:** FastAPI/Flask/Django decorators (`@app.get("/path")`, `@router.post()`)
- **TypeScript/JavaScript:** Express/Hono/Fastify method calls (`app.get('/path', handler)`)
- **Next.js:** App router file conventions — `app/api/users/route.ts` → `GET /api/users` (linked to its `GET`/`POST`/… export), and `app/users/[id]/page.tsx` → `GET /users/:id` linked via `HANDLES` to the file's **default-export page component**, so `route → page component → CALLS`/`RENDERS` → `USES_MODEL` traces a Server Component page's data access. Layout/loading/error files link the same way; an anonymous or HOC-wrapped default export (no name to resolve) stays unlinked
- **Supabase/Deno:** Edge functions (`supabase/functions/<name>/index.ts` → `POST /<name>`) — the directory is the route regardless of how the handler registers (`serve()`/`Deno.serve()`, a `serve`-prefixed wrapper such as `serveWithInstrumentation(...)`, `export default { fetch }`, or `addEventListener('fetch', …)`). The handler is synthesized so `HANDLES` → handler → `CALLS` → `USES_MODEL`/`CALLS_RPC` traces resolve into the data layer.
- **Cloudflare Workers / services:** Worker entry files (`workers/<name>/src/index.ts`, `services/<name>/src/index.ts`, `apps/<name>/worker/index.ts`) → `ALL /<name>`. Same handler detection as edge functions (`export default { fetch }`, `export default withWrapper(opts, { fetch })`, `const handler = {...}; export default …`), so a worker's DB access is traceable from its route. A worker that routes internally with Hono keeps its own routes.

---

### `gristle_deps(name?, limit?)`

**Without `name`** — list all external dependencies ranked by usage:
```json
{
  "dependencies": [
    {"name": "typing", "file_count": 15, "function_count": 42},
    {"name": "datetime", "file_count": 8, "function_count": 23}
  ]
}
```

**With `name`** — drill into a specific package:
```
gristle_deps(name="datetime")
```
```json
{
  "dependency": "datetime",
  "files": ["src/marshmallow/fields.py", "src/marshmallow/utils.py"],
  "functions": [
    {"name": "_serialize", "qualified_name": "src/marshmallow/fields.py::DateTime._serialize", "is_test": false}
  ],
  "file_count": 2,
  "function_count": 5
}
```

---

### `gristle_docs(entity?, mode?)`

**Mode `"find"`** — find docs that reference a code entity:
```
gristle_docs(entity="Schema", mode="find")
```

**Mode `"staleness"`** — find docs with potentially stale code references.

**Mode `"overview"`** — doc statistics (counts by type, most-referenced entities).

---

### `gristle_components(limit?, include_docs?)`

For React/TypeScript projects. Lists components (PascalCase functions returning JSX) with usage counts. Not relevant for pure Python repos.

**Parameters:**
- `limit` — Maximum number of components to return
- `include_docs` (bool, default False) — Include components in documentation/mockup directories (docs/, design/, stories/, etc.)

---

### `gristle_config(mode?)`

Config and environment variable queries.

- **`mode="env_vars"`** — all env vars with definitions and usage
- **`mode="config_files"`** — config files with types (package.json, Dockerfile, CI, etc.)
- **`mode="setup_requirements"`** — full setup checklist: env vars, config files, dependencies

---

### `gristle_dead_exports()`

Find exported functions/classes that are never imported by other files. Identifies unused public API surface — useful for finding dead code in barrel files and libraries. Excludes entry points.

An export counts as used when another file imports it by name, through any chain of `export * from` barrels (an export behind `hooks/index.ts` is used when a file imports it from that barrel). Namespace imports (`import * as ns`, `export * as ns`) and dynamic imports that keep the module object (`const m = await import('./x')`) use every export. A destructured dynamic import (`const { a } = await import('./x')`, `(await import('./x')).a`) uses only the names it takes. A type-position import (`import('./x').T`, `typeof import('./x')`) uses only that type. A named re-export (`export { X } from './x'`) counts as a use of `X`, so an export reached only that way is never reported.

---

### `gristle_flag_analysis(key?, repo_id?)`

Analyze feature flags — what to retire, what each gates, how they interact. Two modes:
- **No `key`** — a health report: `dead_candidates` (declared but nothing checks them → retire candidates), `orphan_checks` (checked in code but defined nowhere), `config_gap` (default-off + DB-controlled + no seed row, so they can't be flipped from the admin panel), `superseded_families` (version pairs), `retired`, an `interactions` map (flag → the flags it depends on), and `client_only_gated` (UI-gated with no server-side check found → possible bypass) — with the ones the repo's own data explains split into `client_only_downgraded` (each with a `reason`: gates only its own accessor, gates only presentation components, or declares a server-side counterpart). `counts.in_seed` is the number seeded in migration *source*, not the live table.
- **With a `key`** — that flag's facts, the functions it `GATES`, and its reach/blast radius: the user-facing routes, co-gating flags, and two model sets — `models_directly_gated` (what the gated functions themselves read/write plus RPCs they call directly — rank retire-risk by this) and `models_in_reach` (the wider depth-N call-closure upper bound, which scales with component size — a review boundary, not fact). The safety check before retiring — *"what does this flag's code touch, and is it still gated by something else?"*

Requires an app whose flag convention matches the configured profile (`GRISTLE_FLAG_*` settings; defaults to the Supabase/`useFeatureFlag` shape). `dead_candidates` is code-derived — verify before removing (the "fully rolled out → safe to retire" signal needs the live flag table). See the `Flag` node and `GATES` edge in **Graph Schema**.

---

### `gristle_tokens(category?, repo_id?)`

Design-token inventory — the CSS custom properties (`:root` / Tailwind v4 `@theme`) an app defines as its design system. Returns the total, a per-category breakdown (`color`/`spacing`/`typography`/`radius`/`shadow`/`z_index`/`animation`/`other`), a split by source (`css_theme` = the v4 theme/utility layer vs. `css_root` = semantic `:root` values), the defining `.css` files, and the token list — each with its value, category, source, the tokens it references via `var(--x)` (so a v4 `--color-primary: hsl(var(--primary))` shows its link to `--primary`), and a `used_by` count (components/functions that use it via a Tailwind class or `var()`, the `USES_TOKEN` edge). Also `total_uses` and `unused_count` — tokens nothing uses and no other token aliases (the dead-token / retire-candidate signal, computed alias-aware). Pass `category` to filter the list (the breakdown stays global). Capped at 50 (`tokens_omitted` gives the cut, `count` is exact).

Answers *"do we have tokens, what kind, and which are used vs. dead?"*. Pair with `gristle_drift` for what *bypasses* the tokens. See the `Token` node and `USES_TOKEN` edge in **Graph Schema**.

---

### `gristle_drift(repo_id?)`

Design-system **drift** — styling that bypasses the design tokens (*"what in the app doesn't match the design system?"*). Scans styling context — className arbitrary values (`bg-[#3b82f6]`, `text-[10px]`) and inline `style={{...}}` — for hardcoded colors (hex/rgb/hsl), off-scale arbitrary dimensions, and inline-style count. Deliberately **not** bare hex anywhere (avoids flagging chart palettes / SVG). Returns:
- **`summary`** — totals (`hardcoded_colors`, `off_scale_values`, `inline_styles`) + `functions_affected`.
- **`recurring_colors`** — a hardcoded color and how many functions repeat it; the recurring ones are the best candidates to **promote to a token** (colors are normalized so `#FFF`/`#fff` and spacing variants count as one).
- **`worst_files`** — ranked by total drift (where to start cleaning up).

Pair with `gristle_tokens` (what tokens exist / are unused) for the full design-system picture. Deciding what *should* become a token is a judgment call for the caller. See the `Function` node's `hardcoded_colors`/`off_scale_values`/`inline_style_count` in **Graph Schema**.

---

### `gristle_platforms(kind?, scope?, repo_id?)`

List detected platform facts — what the repository runs on, per folder (`(Repository)-[:RUNS_ON]->(Platform)`). Returns `total`, distinct sorted `kinds`, a `by_scope` map (`{scope: [kind, ...]}`), and the `platforms` list (`kind`, `scope`, `config`, `evidence`, `source`, `confidence`). Pass `kind` (e.g. `"cloudflare_workers"`, `"d1"`, `"hono"`) and/or `scope` (e.g. `"."`, `"apps/worker"`) to filter.

---

### `gristle_worker_configs(scope?, repo_id?)`

List parsed Cloudflare Wrangler configurations (`wrangler.toml`/`wrangler.json`/`wrangler.jsonc`) per folder (`(Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig)`), each with its `name`, `main`, `main_path`, `compatibility_date`, `compatibility_flags`, `routes`, `custom_domains`, `crons`, `queue_consumers`, `assets_directory`, `assets_binding`, `pages_build_output_dir`, `var_names`, `environments`, `has_committed_dev_vars`, `parse_error`, and declared `bindings`. Never returns `[vars]` values.

---

### `gristle_bindings(kind?, scope?, name?, include_undeclared?, repo_id?)`

List Cloudflare Worker `Binding` nodes (`(WorkerConfig)-[:DECLARES_BINDING]->(Binding)` by default; pass `include_undeclared=true` to also include `REFERENCES_BINDING` nodes with `in_wrangler: false`), optionally filtered by `kind` (e.g. `"d1"`, `"r2"`, `"kv"`, `"rate_limit"`, `"var"`, `"undeclared"`), folder `scope`, or binding `name`. Each binding also reports `in_wrangler`, `in_env_interface`, `env_type`, `env_file_path`, and `used_by_count`. For `kind: "var"`, returns only `name`, `has_value`, and `looks_secret` — never values.

---

### `gristle_binding_usage(scope?, name?, repo_id?)`

Audit Cloudflare Worker binding uses against wrangler declarations and TypeScript `Env` interfaces. Returns `used_bindings` (with calling functions/files via `USES_BINDING`), `declared_unused` (wrangler bindings with zero production uses), `used_undeclared` (code reads absent from `wrangler.*`, annotated with `in_env_interface` and `env_type` so runtime secrets typed as `string` are distinct from missing resource bindings or typos), and `env_interface_mismatches` for scopes that define a TypeScript `Env` / `Bindings` interface.

---

### `gristle_worker_entry_points(scope?, kind?, repo_id?)`

List Cloudflare Worker entry-point handlers resolved from wrangler `main` files (`fetch`, `scheduled`, `queue`, `email`, `tail`), paired with each Worker's configured `crons` and `queue_consumers`, handler reliability facts (`has_error_handling`, `swallows_errors`, `uses_wait_until`), `missing_handlers` (configured crons without a `scheduled` handler, queue consumers without a `queue` handler, or unresolvable `main` files), and `unconfigured_handlers`. Note: catching errors on a `fetch` handler to return a 4xx/5xx response is normal web behavior; consumers should judge `swallows_errors` only for `scheduled` and `queue` handlers.

---

### `gristle_worker_secrets(scope?, name?, repo_id?)`

Audit Cloudflare Worker secret names declared against those referenced in production code (names and provenance flags only — never reads `.dev.vars` or stores/returns secret values). Reconciles TypeScript `Env` interfaces, `.dev.vars.{example,sample,template}` files, `[[secrets_store_secrets]]`, secret-like entries placed in plaintext `[vars]`, and `USES_SECRET` code reads, returning `secrets`, `declared_unreferenced`, `referenced_undeclared`, `plaintext_in_wrangler_vars`, `declaration_drift`, and `committed_dev_vars_scopes`.

---

### `gristle_durable_objects(scope?, class_name?, env?, repo_id?)`

Audit Cloudflare Durable Object classes against wrangler `[[migrations]]` and `main` exports. Reconciles per environment (`env`: `""` for top-level or `[env.<name>]`) across concrete Durable Object classes in production code (extending/implementing `DurableObject`, local subclasses resolved via imports, or classic `DurableObjectState` constructors; excluding abstract base classes and test files), named exports and re-export chains from wrangler `main` (resolving workspace packages and tsconfig aliases, and flagging unresolvable external package re-exports as `export_unresolved`), `[durable_objects]` bindings (separating local/`<name>-<env>` classes from external `script_name` bindings and recording cross-Worker `bound_by_scripts`), and ordered `[[migrations]]` (`new_classes`, `new_sqlite_classes`, `renamed_classes`, `deleted_classes`, `transferred_classes`). Returns `durable_objects`, `migrations`, `unmigrated_classes`, `missing_classes`, `not_exported_from_main`, `deleted_still_referenced`, `renamed_still_referenced`, `unbound_classes`, and `migration_issues`.

---

### `gristle_d1_queries(scope?, binding_name?, operation?, table?, injectable?, unresolved?, in_loop?, has_limit?, repo_id?)`

Inspect Cloudflare D1 SQL queries extracted from production Worker code (`env.<BINDING>.prepare/exec/batch`, destructured bindings, local aliases like `const db = env.DB`, and `D1Database`-typed parameters/fields). Returns every query with its normalized `sql_text` (interpolations replaced by `${0}`, `${1}`, ...), `sql_resolved` (`false` when SQL cannot be statically resolved — excluded from `injectable=False` so unresolved SQL is never counted as safe), structured `interpolations` (`identifier_helper`, `fixed_column_list`, `constant`, `unverified_helper`, `raw_variable`), `is_injectable` (`true` when a `raw_variable` or `unverified_helper` reaches SQL text), `.bind()` counts against distinct `?NNN` plus bare `?` placeholders, `operation`, `tables_read`/`tables_written` (`"unknown"` when interpolated), `missing_tables_read`/`missing_tables_written`, `has_unknown_table`, `has_limit`, `in_batch`, and `in_loop`, plus `injectable_queries`, `unresolved_queries`, `loop_queries`, `unbounded_selects` (excluding `.first()` and aggregate-only `SELECT`s), `bind_mismatches` (skipped when unresolved), and `missing_table_queries`.

---

### `gristle_d1_tables(scope?, binding_name?, table?, unresolved?, repo_id?)`

Inspect Cloudflare D1 database tables, columns, indexes, and query-to-table links replayed from SQL migration files in each D1 binding's `migrations_dir` (defaulting to `migrations/`). Applies `CREATE TABLE`, `ALTER TABLE ADD/RENAME/DROP COLUMN`, `ALTER TABLE RENAME TO`, `CREATE [UNIQUE] INDEX`, `DROP INDEX`, and `DROP TABLE` in lexicographical filename order. Unknown or unparseable SQL is never guessed — it is surfaced in `unresolved_migrations` (and sets `sql_resolved = false` on any affected table). Returns `tables` (with ordered `columns`, `indexes`, `readers`, `writers`), `bindings`, `dropped_tables`, `unresolved_migrations`, `missing_tables` (tables queried by `D1Query` nodes that do not exist in migrations), and `unknown_table_queries` (queries with interpolated table names).

---

### `gristle_graph_health()`

Structural meta-analysis of the ingested graph itself — *is it too flat, and is it fully utilized?* Returns:
- **`totals`** — node/edge counts per type and the edge-to-node ratio.
- **`schema_utilization`** — which core node/edge types are present vs. **absent** (a `Model`/`USES_MODEL` absence means either no data layer or an extraction gap), plus coverage ratios: routes→`HANDLES`, models→`USES_MODEL`, functions→tested, functions→with-a-caller.
- **`topology`** — connectivity %, **call-graph roles** (isolated / root / leaf / intermediate — the `intermediate` share is a flatness/depth proxy), dark-orphan count, and the top fan-in hubs.
- **`assessment`** — connectivity level (well-connected / moderate / sparse) and call-graph shape (layered / moderate / flat).
- **`flags`** — factual callouts (unhandled routes, never-referenced models, high dark-orphan or isolated %, absent core edge types).

Dual use: read a codebase's architecture (well-connected vs. a flat pancake with dead islands), and self-diagnose gristle's own extraction coverage — a surprisingly low ratio flags either a thin app or a missing extractor. Note it analyzes the **code graph gristle built** (one per ingested repo), not any runtime graph the app maintains itself.

---

### `gristle_cycles(max_length?)`

Detect circular import dependencies. Returns cycle paths as file path lists, grouped by cycle length. Cycles are deduplicated. An edge made only of type imports (`IMPORTS.type_only`) is erased at compile time and is not followed.

---

### `gristle_public_api(include_internal?)`

List all public API entities (exported functions and classes). Returns total count, entities list, counts by type/file, and documentation percentage. Excludes test files and internal paths by default.

---

### `gristle_security(repo_id?)`

Combined security overview: code findings + unauthenticated routes + vulnerable dependencies. Detects hardcoded secrets, SQL injection risks, unsafe calls (eval, exec, pickle), LLM insecure output handling (OWASP LLM05), routes lacking authentication, and dependencies with known CVEs.

Returns `total_issues`, `code_findings` (grouped by category), `unauthenticated_routes`, and `vulnerable_dependencies`.

---

### `gristle_unauthenticated_routes(repo_id?)`

Find HTTP routes whose handlers lack authentication decorators or middleware. Checks for common auth patterns (`login_required`, `jwt`, `protect`, `verify`, etc.) and middleware presence. Useful for focused auth audits — call `gristle_security` for the full picture.

---

### `gristle_dependency_health(severity?, repo_id?)`

Check dependency staleness and known vulnerabilities. Compares declared versions against latest releases from npm/PyPI registries and reports known CVEs from OSV.dev.

**Parameters:**
- `severity`: `"all"` (all outdated, default), `"vulnerable"` (CVEs only), `"safe"` (outdated but no CVEs)

Returns `total`, `outdated` (list with name, declared_version, latest_version, vulnerability_count, vulnerabilities), `vulnerable_count`, and `summary`.

**Config:** Set `GRISTLE_DEPENDENCY_CHECK_ENABLED=false` to disable API calls (CI, air-gapped). `GRISTLE_DEPENDENCY_TIMEOUT_SECONDS` (default 5.0) and `GRISTLE_DEPENDENCY_CONCURRENCY` (default 20) control fetch behavior.

---

> Repository statistics and the high-level codebase summary are served by the
> `gristle://repos/{repo_id}/overview` resource (see **Resources**), not by a tool.

---

### `gristle_watch(action)`

Start incremental re-indexing so the graph stays up to date as files change:
```
gristle_watch(action="start")    # Begin watching
gristle_watch(action="status")   # Check if watching
gristle_watch(action="stop")     # Stop watching
```

---

### `gristle_ingest_github(repo_url, github_token?)`

Clone and index a GitHub repository in one step.

**When to use:** The repo is on GitHub and you don't have a local clone. Works with private repos if you provide a `github_token`.

```
gristle_ingest_github(repo_url="https://github.com/owner/repo")
```
```json
{
  "repo_id": "a1b2c3d4e5f6",
  "clone_duration_ms": 1234,
  "files_processed": 847,
  "nodes_created": 12340,
  "relationships_created": 8921,
  "duration_ms": 4231
}
```

For private repos:
```
gristle_ingest_github(repo_url="https://github.com/owner/private-repo", github_token="ghp_xxxx")
```

---

### `gristle_repos()`

List every Gristle graph on the FalkorDB server with its identity and freshness —
the cleanup companion to `gristle_drop`.

```json
{
  "repos": [
    {
      "repo_id": "a1b2c3d4e5f6",
      "graph": "gristle_a1b2c3d4e5f6",
      "repo_path": "D:/projects/my-app",
      "last_ingested_at": "2026-06-30T10:00:00",
      "ingested_commit": "3f9c2a1e...",
      "current_commit": "3f9c2a1e...",
      "stale": false,
      "nodes": 87332,
      "loaded": true,
      "watching": false
    }
  ],
  "count": 1
}
```

`repo_path` / `last_ingested_at` come from each graph's own ingest snapshot
(`null` for graphs ingested before snapshots existed — those are old and safe to
re-ingest or drop). `ingested_commit` is the git `HEAD` the graph was built from,
`current_commit` the checkout's `HEAD` now, and `stale` is `true` when they differ:
re-ingest before trusting impact answers. `stale` is `null` when either commit is
unknown (no git, a path not on this machine, a graph ingested before commits were
recorded); uncommitted edits are not detected. A folder that is not itself in git
but sits inside another repository reads `null`, not that repository's commit.
`watching` is true while this server's file watcher updates the graph: the commits
come from the last full ingest, so a watched graph reads stale after a commit even
though each edit was applied. Same data from the terminal:
`gristle repos`, then `gristle drop <repo_id>`.

---

### `gristle_drop(repo_id)`

Remove a repo's graph from FalkorDB entirely.

**When to use:** You no longer need a repo's graph and want to free memory/storage.
Use `gristle_repos` to see what exists and identify stale graphs.

```
gristle_drop(repo_id="a1b2c3d4e5f6")
```

This is irreversible — re-ingestion is required to restore the graph.

---

### `gristle_embed(repo_id?)` + `gristle_semantic_search(query, limit?)`

Optional. Requires `pip install gristle[search]`.

`gristle_embed` builds vector embeddings for all functions and classes. After that, `gristle_semantic_search` accepts natural language:
```
gristle_semantic_search(query="validates email addresses")
```

This is useful when you don't know the name but know what the code does.

---

### `gristle_services(repo_id?)`

**When to use:** You want to understand what external services and integrations are used by the codebase. Classifies dependencies into categories: database, auth, payments, email, AI, storage, analytics, UI, forms, and state management.

```
gristle_services()                    # All services
gristle_services(repo_id="a1b2c3d4")  # For a specific repo
```
```json
{
  "database": [
    {"name": "postgresql", "file_count": 12, "usage_count": 45}
  ],
  "auth": [
    {"name": "firebase", "file_count": 8, "usage_count": 23}
  ],
  "payments": [
    {"name": "stripe", "file_count": 5, "usage_count": 15}
  ],
  "email": [
    {"name": "sendgrid", "file_count": 3, "usage_count": 8}
  ],
  "ai": [
    {"name": "openai", "file_count": 4, "usage_count": 12}
  ],
  "storage": [
    {"name": "s3", "file_count": 6, "usage_count": 18}
  ],
  "analytics": [],
  "ui": [
    {"name": "react", "file_count": 24, "usage_count": 156}
  ],
  "forms": [],
  "state_management": [
    {"name": "redux", "file_count": 8, "usage_count": 32}
  ]
}
```

---

### `gristle_changelog(repo_id?)`

**When to use:** You want to see what changed since the last ingestion. Compares graph snapshots to show count deltas for files, functions, classes, routes, tests, components, dependencies, and edges.

```
gristle_changelog()                   # Since last ingestion
gristle_changelog(repo_id="a1b2c3d4") # For a specific repo
```
```json
{
  "timestamp": "2025-02-03T10:30:45Z",
  "compared_to": "2025-02-02T14:15:22Z",
  "deltas": {
    "files": {"added": 3, "removed": 1, "modified": 12, "total": 234},
    "functions": {"added": 15, "removed": 2, "modified": 8, "total": 1245},
    "classes": {"added": 2, "removed": 0, "modified": 3, "total": 156},
    "routes": {"added": 1, "removed": 0, "modified": 2, "total": 45},
    "tests": {"added": 8, "removed": 1, "modified": 4, "total": 289},
    "components": {"added": 5, "removed": 2, "modified": 6, "total": 98},
    "dependencies": {"added": 2, "removed": 0, "modified": 1, "total": 67},
    "edges": {"added": 45, "removed": 8, "modified": 0, "total": 4521}
  },
  "summary": "45 new calls, 8 edges removed. 3 new files with 15 functions added. 1 route modified."
}
```

### `gristle_models(repo_id?)`

**When to use:** You want to see all database models detected in the codebase. Returns models from Prisma schemas, Drizzle table definitions, ORM class patterns, and Supabase generated types (`supabase gen types typescript` output — every table and view with columns and FK relationships, `orm: "supabase"`).

This is the landscape view, sized for agent context windows: at most 50 models (`models_omitted` records the cut; `count` stays exact) with at most 10 inline `fields`/`relations` each (`fields_omitted`/`relations_omitted` siblings; `fieldCount` always carries the full count) and null/false field attributes dropped. `gristle_model_detail` returns the complete, uncompacted shape for one model.

```
gristle_models()
gristle_models(repo_id="a1b2c3d4")
```
```json
{
  "models": [
    {
      "name": "User",
      "orm": "prisma",
      "tableName": "users",
      "filePath": "prisma/schema.prisma",
      "fieldCount": 6,
      "primaryKey": "id",
      "fields": [{"name": "id", "fieldType": "string", "isPrimaryKey": true}, ...],
      "relations": [{"targetModel": "Post", "relationType": "one-to-many"}]
    }
  ],
  "count": 5
}
```

### `gristle_model_detail(model_name, repo_id?)`

**When to use:** You want full details about a specific model including all field constraints and both incoming/outgoing relationships.

```
gristle_model_detail(model_name="User")
```
```json
{
  "name": "User",
  "orm": "prisma",
  "tableName": "users",
  "filePath": "prisma/schema.prisma",
  "lineStart": 5,
  "lineEnd": 15,
  "primaryKey": "id",
  "fields": [
    {"name": "id", "fieldType": "string", "isPrimaryKey": true, "isNullable": false},
    {"name": "email", "fieldType": "string", "isUnique": true, "isNullable": false},
    {"name": "name", "fieldType": "string", "isNullable": true}
  ],
  "outgoingRelations": [{"targetModel": "Post", "relationType": "one-to-many"}],
  "incomingRelations": [{"sourceModel": "Profile", "relationType": "one-to-one"}]
}
```

---
### `gristle_db_functions(repo_id?)`

**When to use:** You want the Postgres stored functions (Supabase RPCs) and who calls them — the `supabase.rpc('name', ...)` targets that often hold business-critical writes (credit deduction, entitlement checks). Each function also carries the tables its **body** reads/writes (`writes_tables`/`reads_tables`), parsed from the `.sql` migrations — so you can see what a stored procedure actually mutates without reading the SQL. Ordered by caller count (most-used first). Capped for context: at most 50 functions (`db_functions_omitted`, `count` exact), each with up to 15 inline callers (`callers_omitted`, `caller_count` exact). These also appear in a `request_trace` subgraph via `CALLS_RPC` → `DBFunction` → `USES_MODEL` → the tables.

```
gristle_db_functions()
```
```json
{
  "db_functions": [
    {
      "name": "deduct_credits",
      "schema": "public",
      "args": ["p_user_id", "p_amount", "p_action"],
      "argCount": 6,
      "returns": "boolean",
      "filePath": "src/types/database.types.ts",
      "callers": ["src/hooks/useCredits.ts::spend", "..."],
      "caller_count": 9,
      "writes_tables": ["credit_ledger", "profiles"],
      "reads_tables": ["subscription_tiers"]
    }
  ],
  "count": 103
}
```

---
### `gristle_subgraph(view, center?, depth?, edge_types?, repo_id?)`

**When to use:** You want to *see* a region of the graph as connected nodes+edges
(to render or reason over structure), not a flat list. Read-only over existing
node/edge types — no schema impact.

```
gristle_subgraph(view="request_trace")                       # every route -> handler -> ... -> model
gristle_subgraph(view="request_trace", center="/articles")   # one route's trace
gristle_subgraph(view="call_hierarchy", center="create_order", depth=2)
gristle_subgraph(view="blast_radius", center="UserService.save")
```

**Views:**

| `view` | Answers | Traverses |
|--------|---------|-----------|
| `call_hierarchy` | Who calls X, and what X calls (transitively)? | `CALLS` |
| `blast_radius` | What breaks if X changes? (callers + renderers + covering tests + routes) | `CALLS`, `RENDERS`, `TESTS_FUNCTION`, `HANDLES` |
| `request_trace` | How does a request flow route → handler → functions → DB model? (crosses JSX renders to a page's children, and RPC bodies — `CALLS_RPC` → `DBFunction` → `USES_MODEL` — to the tables a stored procedure mutates) | `HANDLES`, `CALLS`, `RENDERS`, `USES_MODEL`, `CALLS_RPC` |
| `component_tree` | The JSX render tree around a component X: what X renders (children) and what renders X (parents), transitively | `RENDERS` |

`center` accepts a business `id` (`func::…`) or a `qualified_name` (a route `path`
or `id` for `request_trace`; omit it to get all routes). `depth` is clamped to
`1..4`. `edge_types` overrides which edge types appear in the output (defaults to
the view's set above).

**Return contract** (stable `{meta, nodes, edges}`):

```json
{
  "meta": {
    "view": "request_trace", "kind": "node_link", "repo_id": "myrepo",
    "center": null, "depth": 2, "edge_types": ["HANDLES", "CALLS", "USES_MODEL"],
    "node_count": 68, "edge_count": 70, "truncated": false, "limit": 300,
    "layout_hint": "dagre-lr", "generated_with": "gristle 0.x"
  },
  "nodes": [
    { "id": "func::src/x.ts::getUser", "label": "Function",
      "props": { "name": "getUser", "file_path": "src/x.ts", "start_line": 12 } }
  ],
  "edges": [
    { "source": "route::…", "target": "func::…getUser", "type": "HANDLES" },
    { "source": "func::…getUser", "target": "model::User", "type": "USES_MODEL", "access": "read" }
  ]
}
```

Invariants: node `id` is the business id (never FalkorDB's internal id); `label`
is the node's real label; no dangling edges (every edge's endpoints are present);
node props are trimmed to a per-label allowlist. When the result exceeds `limit`
(`GRISTLE_VIZ_MAX_NODES`, default 300) the lowest-degree nodes are dropped and
`meta.truncated` is `true`. Edge metadata is included where it applies — CALLS
carries a `resolution` confidence, USES_MODEL a read/write `access`.

---
## MCP Resources

| Resource URI | Description |
|-------------|-------------|
| `gristle://repos` | List all ingested repositories |
| `gristle://repos/{repo_id}/overview` | Statistics and overview for a specific repo |

---

## Entity Name Resolution

Gristle tools accept entity names in several formats. Here is how resolution works, from most to least specific:

| You pass | Gristle matches | Notes |
|----------|----------------|-------|
| `src/marshmallow/schema.py::Schema.validate` | Exact qualified name | Always unambiguous |
| `Schema.validate` | Name search | Usually unique, may match multiple classes |
| `validate` | Short name search | May match many functions named "validate" |
| `src/marshmallow/schema.py` | File path | Returns file overview in `gristle_explore` |

**Best practice:** Start with short names for discovery. Once you find the right entity, use the qualified name from the response for follow-up queries.

**Qualified name format:**
- Functions: `file_path::function_name`
- Methods: `file_path::ClassName.method_name`
- Classes: `file_path::ClassName`
- Files: just the relative path (forward slashes)

---

## Common Workflows

### 1. "I'm new to this codebase"

```
gristle_ingest(repo_path="/path/to/repo")          # Local repo
# OR
gristle_ingest_github(repo_url="owner/repo")        # GitHub repo

gristle_conventions()                                # Understand structure
gristle_graph_health()                               # Is it well-connected? What's populated vs. absent?
gristle_explore(entity="<main_module>.py")           # Explore core files
```

### 2. "I need to modify function X"

```
gristle_explore(entity="X")                  # Understand what X does
gristle_impact(entity_name="X")              # See what breaks if you change X
gristle_tests(entity="X", mode="find")       # Find tests to run after
```

### 3. "Where is feature Y implemented?"

```
gristle_search(query="Y")                    # Find by name
gristle_search(query="Y", search_type="docstring")  # Find by description
gristle_explore(entity="<result>")           # Drill into the match
```

### 4. "How does data flow from A to B?"

```
gristle_trace(from_entity="A", to_entity="B")
```

### 5. "What's the API surface?"

```
gristle_routes()                             # All endpoints
gristle_explore(entity="<handler_name>")     # Explore a specific handler
```

### 6. "What needs tests?"

```
gristle_tests(mode="coverage")               # Untested exported functions
```

### 7. "What depends on external package X?"

```
gristle_deps(name="redis")                   # All code using redis
```

### 8. "What Supabase edge functions exist?"

```
gristle_routes(method="POST")               # All edge functions show as POST routes
gristle_explore(entity="<handler_name>")     # Explore a specific handler
gristle_impact(entity_name="<handler>")      # See what depends on it
```

Supabase edge functions at `supabase/functions/<name>/index.ts` are automatically detected as `POST /<name>` routes. The handler is found across every common registration style (`serve()`/`Deno.serve()`, a `serve`-prefixed wrapper like `serveWithInstrumentation(...)`, `export default { fetch }`, or `addEventListener('fetch', …)`) and linked via `HANDLES`, so a `request_trace` subgraph (or a manual `(:Route)-[:HANDLES]->()-[:CALLS*]->()-[:USES_MODEL]->(:Model)` query) follows an edge function all the way to the Supabase tables it reads and writes.

---

## Configuration Reference

All settings use the `GRISTLE_` env prefix. Defined in `src/gristle/config.py` with Pydantic field validators:

| Setting | Default | Description |
|---------|---------|-------------|
| `GRISTLE_FALKORDB_HOST` | `localhost` | FalkorDB host |
| `GRISTLE_FALKORDB_PORT` | `6390` | FalkorDB port (validated: 1-65535) |
| `GRISTLE_FALKORDB_PASSWORD` | *(none)* | FalkorDB password (optional) |
| `GRISTLE_MAX_FILE_SIZE_BYTES` | `512000` | Skip files larger than this (validated: >= 1) |
| `GRISTLE_REPO_STORAGE_PATH` | `./repos` | Where cloned repos are stored |
| `GRISTLE_WATCHER_DEBOUNCE_SECONDS` | `2.0` | File watcher debounce delay |
| `GRISTLE_INGESTION_BATCH_SIZE` | `200` | Nodes/edges per batched UNWIND query (validated: >= 1) |
| `GRISTLE_TRANSPORT` | `stdio` | MCP transport: `stdio` or `streamable-http` (validated) |
| `GRISTLE_HTTP_HOST` | `0.0.0.0` | Bind address for HTTP transport |
| `GRISTLE_HTTP_PORT` | `8080` | HTTP port (Railway overrides via `PORT`) (validated: 1-65535) |
| `GRISTLE_API_KEY` | *(none)* | Bearer token for auth; unset = no auth |
| `GRISTLE_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `GRISTLE_LOG_FORMAT` | *(auto)* | `json` for structured, `text` for human-readable; auto-detected from transport if unset |

Excluded directories (always skipped): `node_modules`, `.git`, `__pycache__`, `dist`, `build`, `.venv`, `venv`, `.tox`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `egg-info`, `.eggs`.

---

## Deployment

### Prerequisites

```bash
# Start FalkorDB (Redis-compatible graph database)
docker run -d -p 6390:6379 falkordb/falkordb
```

### Installation

```bash
cd gristle
pip install -e ".[dev]"
# Optional: pip install -e ".[search]" for semantic search
```

### Local (stdio)

Add to your MCP client configuration (e.g., Claude Desktop `claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "gristle": {
      "command": "gristle"
    }
  }
}
```

Then the agent can call:
1. `gristle_ingest(repo_path="/path/to/repo")` to index
2. `gristle_conventions()` to understand project structure
3. `gristle_explore("function_name")` to inspect entities
4. `gristle_impact("function_name")` before making changes

### Remote (Streamable HTTP)

For remote access, run with Streamable HTTP transport:

```bash
GRISTLE_TRANSPORT=streamable-http GRISTLE_HTTP_PORT=8080 gristle
```

MCP clients connect via URL:

```json
{
  "mcpServers": {
    "gristle": {
      "type": "streamable-http",
      "url": "https://your-host/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY"
      }
    }
  }
}
```

Set `GRISTLE_API_KEY` to enable bearer token auth. When unset, no authentication is required (suitable for private networks).

### Docker

Multi-stage Dockerfile included. Build and run:

```bash
docker build -t gristle .
docker run -p 8080:8080 \
  -e GRISTLE_FALKORDB_HOST=host.docker.internal \
  gristle
```

Health check endpoint at `GET /health` (no auth required).

### Railway

Gristle includes `railway.toml` for one-click Railway deployment. Deploy as a service in the same project as your FalkorDB instance:

| Env Variable | Value |
|-------------|-------|
| `GRISTLE_FALKORDB_HOST` | `falkordb.railway.internal` |
| `GRISTLE_FALKORDB_PORT` | `6390` |
| `GRISTLE_API_KEY` | *(your token)* |

Railway injects `PORT` automatically. The Dockerfile sets `GRISTLE_TRANSPORT=streamable-http` by default.

---

## Health & Diagnostics

Gristle outputs structured JSON logs in production (HTTP transport) and coloured human-readable logs in development (stdio). All ingestion operations include timing data:

```json
{"ts": "2026-01-31T14:22:03", "level": "INFO", "logger": "gristle.ingestion.pipeline",
 "msg": "Ingestion complete: 847 files, 12 docs, 12340 nodes, 8921 relationships in 4.2s",
 "event": "ingestion_done", "duration_ms": 4231.7, "repo_id": "a1b2c3d4e5f6",
 "files": 847, "nodes": 12340, "rels": 8921}
```

The `/health` endpoint returns server status without auth:

```bash
curl https://your-gristle-host/health
# {"status": "ok", "server": "gristle", "version": "0.1.0", "repos_loaded": 2, ...}
```

---

## What Gristle Knows

### It tracks:
- All functions and methods (signature, parameters, docstring, return type, complexity, decorators)
- All classes (bases, methods, inheritance chain)
- All imports (module path, named imports, aliases, relative imports, dynamic `import()` and `require()` calls)
- Barrel file re-exports — `export { X } from './module'` and `export * from './module'` in TS/JS `index.ts` files (and Python `__init__.py`) are followed to the original definition, including multi-level barrel chains (barrel -> barrel -> definition)
- Call relationships (which function calls which, resolved across files, through inheritance, and through barrel file re-exports)
- HTTP routes (method, path, handler) — including Express, Hono, Fastify, Next.js, FastAPI, Flask, Django, and Supabase/Deno edge functions
- Test coverage (which test files cover which production files, which tests call which functions)
- pytest fixtures and which tests use them
- External dependencies and which code uses them
- Documentation and its references to code entities
- TODO/FIXME/HACK comments
- React components and their usage (JS/TS)
- React hook usage (USES_HOOK edges for custom hooks like `useAuth`, `useMetrics`)
- Config files and environment variables

### It does NOT track:
- Runtime behavior or dynamic dispatch
- Variable types or type inference (only annotated return types)
- Database schemas or SQL queries
- Conditional imports (`if TYPE_CHECKING:` imports are tracked but not distinguished)
- Monkey-patching or dynamic attribute assignment

### Languages supported:
- **Python** (`.py`, `.pyi`) — full support including pytest patterns
- **TypeScript** (`.ts`, `.tsx`) — full support including React/Next.js
- **JavaScript** (`.js`, `.jsx`) — full support including React
- **Markdown** (`.md`, `.mdx`) — documentation parsing and code reference extraction

---

## Validated Against

Gristle has been tested against these real-world repositories:

| Repository | Language | Files | Nodes | Relationships | Test Cases | Fixtures |
|-----------|----------|-------|-------|--------------|------------|----------|
| marshmallow | Python | 38 | 2,151 | 5,758 | 656 | 19 |
| httpx | Python | 60 | -- | -- | 541 | 7 |
| Flask | Python | 83 | -- | -- | 399 | 24 |
| Django REST Framework | Python | 158 | -- | -- | 1,038 | 0 |

---

## Tips for Effective Use

1. **Call `gristle_conventions` first** on any new repo. It gives you the lay of the land in one call.

2. **Use `gristle_impact` before modifying code.** It tells you the blast radius and which tests to run.

3. **Chain explore + impact.** First understand what something does (`explore`), then understand what depends on it (`impact`).

4. **Qualified names are in the response.** Every `gristle_explore` and `gristle_search` result includes `qualified_name`. Use that for precise follow-up queries.

5. **Search falls back gracefully.** `gristle_explore` automatically falls back to search if the exact name isn't found.

6. **File paths use forward slashes** regardless of OS. Always use `src/marshmallow/schema.py`, not backslashes.

7. **The graph persists.** Once ingested, the graph survives server restarts (FalkorDB stores it). But the MCP server's in-memory engine map is reset on restart — you'll need to call `gristle_ingest` again to re-register the repo (this is fast if the graph already exists, though it rebuilds from scratch).

8. **Multiple repos are supported.** Each gets its own graph. Pass `repo_id` to target a specific one, or omit it to use the most recent.

9. **Barrel file imports resolve correctly.** If a project uses `index.ts` barrel files (e.g., `export { Button } from './Button'`), Gristle follows the re-export chain — even through multiple levels of barrel files. `import { Button } from './components'` correctly resolves to the actual `Button.tsx` definition, not just the barrel file.

10. **Supabase edge functions are routes.** Each `supabase/functions/<name>/index.ts` file with a `serve()` call appears as a `POST /<name>` route in `gristle_routes()`.
