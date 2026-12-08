# Precision harness

Measures whether Gristle's answers are *right*, on real code, against facts a person
verified by reading that code.

The unit suite uses a mock graph and the live smoke test only asserts that queries
execute. Neither can tell a correct call graph from a wrong one. This harness ingests
a repository into a throwaway graph, asks Gristle the questions in a truth set, and
reports precision and recall per area, with every missing and extra item listed.

## Run it

Needs a reachable FalkorDB (`docker compose up -d falkordb`).

```bash
python -m evals.precision                           # every truth set in evals/truth/
python -m evals.precision evals/truth/hono-fixture.toml
python -m evals.precision ~/private/my-app.toml     # a truth set kept outside this repo
python -m evals.precision --json report.json
```

Exit status is 0 when every check passed or is a recorded known gap, 1 otherwise, and
2 when FalkorDB is unreachable. Dependency registry and advisory lookups are turned
off for the run, so results do not depend on the network or the date. The graph is
dropped afterward.

## Truth sets shipped here

| File | Repository | What it is for |
|---|---|---|
| `truth/hono-fixture.toml` | `fixtures/hono-app` (in this repo) | Offline and deterministic. A small Hono service where each file exercises one pattern a real application was measured to get wrong |
| `truth/cloudflare-worker.toml` | `fixtures/cloudflare-worker` (in this repo) | Offline and deterministic. A small Cloudflare Worker + React client monorepo covering Worker routes, mounted Hono sub-apps, path-scoped auth, client calls, and test-file exclusion |
| `truth/realworld-express.toml` | A public Express and Prisma app, cloned at a pinned commit | A real codebase nobody wrote for Gristle. Cached under `~/.cache/gristle-evals` |

A truth set for a private repository belongs outside this repository: its entries name
that codebase's files, routes, and functions. Point `[repo] path` at a local checkout
and pass the file on the command line.

## Reading the report

```
area             checks  passed  gaps  precision   recall
callers               5       4     1     100.0%    87.5%
route auth            9       7     2      84.6%    84.6%
```

- **precision** is correct answers over everything Gristle reported. Low precision
  means false edges, false findings, wrong flags.
- **recall** is correct answers over everything the truth set expects. Low recall
  means things Gristle missed.

Below the table, each check that did not pass lists what was `missing` (expected,
absent) and `extra` (reported, not expected).

## Known gaps

A check Gristle fails today, for a reason that is understood, carries `known_gap` with
that reason. The harness reports it and does not fail.

If a check marked as a known gap starts passing, the harness **fails** with
`STALE GAP` until the marker is removed. That is deliberate: removing the marker is
what locks the improvement in. Left in place, the check could regress again without
anyone noticing.

Adding a `known_gap` to make a red run green is a decision that Gristle is allowed to
be wrong about that fact. Write the reason so a reader can judge it.

## Writing a truth set

**Write expectations from the source code, never from Gristle's output.** A truth set
copied from what Gristle says measures nothing.

```toml
[repo]
path = "../fixtures/hono-app"          # relative to this file, or:
# url = "https://github.com/owner/repo"
# commit = "<full 40-character SHA>"   # required with url: the facts are true of one commit

[[callers]]                            # direct callers of one function, by qualified name
target = "src/services/room.ts::RoomService.join"
expected = ["src/routes/v1/chat.ts::POST /stream", "src/services/di.ts::useRoom"]
# include_tests = true                 # callers in test files are left out by default

[[routes]]                             # routes one file registers
file = "src/routes/v1/chat.ts"
expected = [
    { route = "POST /v1/chat/stream", auth = true },   # route = method + URL as served
]
# Give `registered` (method + path as written) to score detection and the served URL
# separately; useful where mount prefixes are not resolved:
#   { registered = "GET /tags", route = "GET /api/tags", auth = false }
# known_gap, path_known_gap, auth_known_gap mark the three results independently.

[unauthenticated]                      # exactly what gristle_unauthenticated_routes should report
expected = ["GET /health"]

[[imports]]                            # repository files one file imports, after alias and barrel resolution
file = "src/services/room.ts"
expected = ["src/lib/index.ts"]

[[tests_for]]                          # test files linked to a function
target = "src/services/util.ts::formatLabel"
expected_files = ["src/__tests__/util.test.ts"]

[test_files]                           # which of the listed files are test files
test = ["src/__tests__/util.test.ts"]
not_test = ["src/routes/v1/test-gaps.ts"]

[dead_exports]                         # scored over the names listed here only
dead = ["unusedExport"]                # exported, imported nowhere
live = ["formatLabel"]                 # exported and imported by another file

[cycles]                               # the exact set of import cycles, in import order
expected = ["src/a.ts -> src/b.ts"]    # from the smallest path: a imports b, b imports a

[models]                               # the exact set of data models
expected = ["User", "Article"]

[security]                             # the exact set of findings, as "file: finding"
expected = ["src/services/unsafe.ts: unsafe_call:child_process.exec"]

[dependencies]                         # declared range and lockfile version
expected = [{ name = "hono", declared = "^4.12.34", resolved = "4.13.21" }]

[platforms]                            # exact (Repository)-[:RUNS_ON]->(Platform) facts
expected = [{ kind = "cloudflare_workers", scope = "apps/worker", config = "apps/worker/wrangler.toml" }]

[worker_configs]                       # exact (Repository)-[:HAS_WORKER_CONFIG]->(WorkerConfig) facts
expected = [{ file_path = "apps/worker/wrangler.toml", scope = "apps/worker", name = "my-worker", main = "src/index.ts", compatibility_date = "2026-01-15", routes = [], custom_domains = [], crons = [], var_names = ["APP_ENV"] }]

[bindings]                             # exact (WorkerConfig)-[:DECLARES_BINDING]->(Binding) facts
expected = [{ file_path = "apps/worker/wrangler.toml", kind = "d1", name = "DB", resource = "my-db" }]

[binding_uses]                         # exact (Function|File)-[:USES_BINDING]->(Binding) edges
expected = [{ caller = "apps/worker/src/index.ts::GET /", scope = "apps/worker", binding = "DB", in_wrangler = true, in_env_interface = true }]

[binding_audit]                        # exact reconciliation state of every Worker Binding node
expected = [{ scope = "apps/worker", name = "DB", kind = "d1", in_wrangler = true, in_env_interface = true, env_type = "D1Database", used_by_count = 1 }]

[worker_entry_points]                  # exact (WorkerConfig)-[:HAS_ENTRY_POINT]->(WorkerEntryPoint) facts
expected = [{ scope = "apps/worker", kind = "scheduled", handler_name = "scheduled", handler_style = "inline", function = "apps/worker/src/index.ts::scheduled", crons = ["0 * * * *"], queues = [], has_error_handling = true, swallows_errors = true, uses_wait_until = false }]

[worker_secrets]                       # exact (WorkerConfig)-[:HAS_SECRET]->(WorkerSecret) facts (names only)
expected = [{ scope = "apps/worker", name = "AUTH_SIGNING_SECRET", in_env_interface = true, in_dev_vars_template = true, in_secrets_store = false, in_wrangler_vars = false, referenced_by_count = 1 }]

[do_migrations]                        # exact (WorkerConfig)-[:HAS_DO_MIGRATION]->(DurableObjectMigration) entries
expected = [{ scope = "apps/worker", order = 1, tag = "v1", new_classes = [], new_sqlite_classes = ["TaskRoom"], renamed_classes = [], deleted_classes = [] }]

[durable_objects]                      # exact (WorkerConfig)-[:HAS_DURABLE_OBJECT]->(DurableObject) reconciliation
expected = [{ scope = "apps/worker", class_name = "TaskRoom", is_external = false, bindings = ["ROOMS"], in_code = true, exported_from_main = true, extends_durable_object = true, migration_status = "migrated", storage_backend = "sqlite", renamed_from = "", renamed_to = "" }]

[d1_queries]                           # exact D1Query facts with caller, binding, sql_resolved, interpolation, bind, limit, and loop flags
expected = [{ scope = "apps/worker", caller = "apps/worker/src/routes/tasks.ts::GET /:id", binding = "DB", method = "prepare", in_batch = false, sql_resolved = true, operation = "select", tables_read = ["tasks"], tables_written = [], interpolates = false, interpolation_kinds = [], is_injectable = false, has_bind = true, bind_count = 1, placeholder_count = 1, has_limit = false, in_loop = false }]

[d1_tables]                            # exact D1Table & D1Column schema replayed from migrations with indexes and query counts
expected = [{ scope = "apps/worker", binding = "DB", database = "task-board-db", name = "tasks", columns = ["id:TEXT", "title:TEXT", "status:TEXT", "created_at:TEXT", "archived:INTEGER"], renamed_columns = ["task_title->title"], primary_key = ["id"], indexes = ["idx_tasks_archived(archived)", "idx_tasks_status(status)"], sql_resolved = true, readers = 25, writers = 5 }]
```

A section name the harness does not know is an error, so a misspelling cannot pass by
being skipped.

Qualified names are `path::name` for a function, `path::Class.method` for a method,
and `path::METHOD /path` for an inline route handler.

## Limits

- It checks the facts in the truth set and nothing else. A truth set of ten callers
  says nothing about the eleventh function.
- `[dead_exports]` reads a capped list from the query engine, so keep it to small
  repositories.
- Both shipped truth sets are TypeScript. There is none for Python yet.
- The pinned public repository is fetched from GitHub on first use.
