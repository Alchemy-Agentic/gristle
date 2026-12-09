# Gristle

Graph-based code intelligence for AI agents. Gristle parses repositories into a [FalkorDB](https://www.falkordb.com/) graph database, preserving structural relationships — function calls, imports, inheritance, routes, and data models — so AI agents can query code the way humans think about it.

It traces a request from **HTTP route → handler → function → database model** end-to-end, scores the **blast radius** of a change *before* you make it, and renders any slice of the graph as a **diagram** — all exposed natively over MCP so an agent can call it mid-task.

## Why graphs instead of vectors?

Vector search over chunked code loses structure. "Function A calls function B which inherits from class C" becomes three unrelated text chunks. Gristle keeps these relationships as first-class edges in a graph, enabling queries like:

- **Impact analysis** — "What breaks if I change this function?"
- **Call tracing** — "How does a request flow from the API handler toward the database?"
- **Convention inference** — "What patterns does this project follow?"
- **Visualization** — render a route's full path to the database, or a function's blast radius, as a node-link diagram (`gristle_subgraph` over MCP, or a self-contained HTML file via `gristle viz`).

## Who is Gristle for?

Gristle serves two consumers equally — **AI coding agents** (via MCP) and the **developers driving them**. Three primary beneficiaries:

- **AI coding agents (and the developer driving them) — the headline audience.** An agent can't hold a large repo in context, and vector-chunking destroys the very relationships it needs to reason about a change. Before editing, an agent asks Gristle *"what breaks if I change this?"* (`gristle_impact_score`), *"which tests cover it?"* (`gristle_tests`), and *"how does this route reach the database?"* (`gristle_subgraph`) — turning a confident guess into a grounded edit. Gristle is the only code graph of its kind that's **MCP-native**.
- **Developers onboarding to an unfamiliar codebase.** They need a *map*, not taint analysis. `gristle_conventions` plus a `request_trace` subgraph turn a wall of files into a picture of the request surface — build-free, in seconds.
- **Security / API auditors doing a first-pass structural review.** *Which routes have no auth? What's the middleware chain? Any hardcoded secrets or CVE-laden dependencies?* — surface enumeration across the whole repo (`gristle_security`, `gristle_unauthenticated_routes`, `gristle_dependency_health`). A first-pass structural audit, explicitly **not** a taint/dataflow proof.

**In one line:** Gristle is the connected route→handler→DB code graph that AI agents query over MCP — so the agent knows the blast radius and the request-to-database path *before* it writes a diff. Deeper than ctags/tree-sitter-only tools, lighter and broader than type-resolved indexers, and the only one designed to be *called by an agent* rather than browsed in an IDE.

**Probably not for you if** you need type-exact resolution (use a SCIP/LSIF indexer such as Sourcegraph), dataflow/taint proofs (CodeQL), a language outside Python/TS/JS (+ Vue/Svelte/Astro), or zero infrastructure (Gristle needs FalkorDB running). Its edges are high-coverage navigation aids, not proofs — see the boundary below.

## Scope (and what it isn't)

Gristle is a **fast, build-free, framework-aware *structural* graph** built with tree-sitter — multiple languages in one queryable graph, exposed natively over MCP for agents. That's its niche, and it's worth being clear about the boundary:

- **Call/import resolution is name- and heuristic-based**, not type-resolved. It's high-coverage and great for navigation and architecture, but it can miss or mis-link edges that a type-aware indexer (SCIP/LSIF, Sourcegraph) would get exactly. Edges are best-effort, not proofs. How often they are right is measured rather than assumed: a precision harness checks callers, routes and their auth, imports, test links, dead exports, models, dependencies, and security findings against hand-verified truth sets on every CI run ([evals/README.md](evals/README.md)).
- **It is not a dataflow/taint engine** (CodeQL/Glean). It models structural and framework relationships (calls, routes→handlers, code→model, tests→code, deps), not value-level data flow.
- Coverage is strongest on the supported frameworks below; constructs outside them (and languages without a parser) are simply not represented.

## Supported languages

| Language | Functions | Classes | Imports | Routes | Components | Tests |
|----------|-----------|---------|---------|--------|------------|-------|
| Python | Yes | Yes | Yes | FastAPI, Flask, Django | - | pytest |
| TypeScript | Yes | Yes | Yes | Express, Hono, Fastify, NestJS, Next.js, Supabase edge fns, Cloudflare Workers | React | jest, vitest |
| JavaScript | Yes | Yes | Yes | Express, Hono, Fastify, NestJS, Next.js, Supabase edge fns, Cloudflare Workers | React | jest, vitest |
| Vue / Svelte / Astro | Yes | Yes | Yes | - | - | - |

Vue/Svelte/Astro single-file components are parsed by extracting the embedded
`<script>` block (or Astro `---` frontmatter) and analyzing it with the TypeScript
parser, so the script's functions, classes, imports, and variables become graph
nodes alongside the rest of the codebase.

**Data models** are extracted from Prisma schemas, Drizzle table definitions,
TypeORM entities, SQLAlchemy/Django classes, and Supabase generated types
(`supabase gen types typescript` output) — Supabase repos get every table and
view with columns and FK relationships, and `supabase.from('table')` calls are
linked to the tables they read or write, so route→handler→DB tracing works
without any ORM. Postgres **stored procedures** are covered too: `.sql` migrations
are parsed so a `CREATE FUNCTION` body's table reads/writes link the RPC to its
tables — `route → CALLS_RPC → DBFunction → USES_MODEL → Model` resolves end to end,
so a table written only by a stored procedure is still a visible write target.

**Cloudflare Workers & Pages** facts are extracted per folder from `wrangler.toml`/`.json`/`.jsonc`,
TypeScript `Env` interfaces, `.dev.vars.example` templates, and source code: platform facts
(`gristle_platforms`), Wrangler configs and declared bindings (`gristle_worker_configs`,
`gristle_bindings` — never storing `[vars]` values or reading `.dev.vars`), binding usage
(`gristle_binding_usage`), Worker `main` entry points (`fetch`, `scheduled`, `queue`, `email`,
`tail` via `gristle_worker_entry_points`), declared-vs-referenced secret names
(`gristle_worker_secrets` — names only, never values), Durable Object classes reconciled
against `[[migrations]]` and `main` exports (`gristle_durable_objects`), D1 SQL queries
with interpolation classification, `.bind()` counts, table access, `LIMIT`, and loop facts
(`gristle_d1_queries`), and D1 tables/columns/indexes replayed from SQL migrations in Wrangler's
numeric-then-lexical order (with optional `migrations_pattern` support and case-sensitive `.sql`
matching) linked to D1 bindings and queries (`gristle_d1_tables`). Note on
`WorkerEntryPoint.swallows_errors`: catching an error on a `fetch` handler to return a 4xx/5xx
HTTP response is normal web behavior, so consumers should judge `swallows_errors` only for
`scheduled` and `queue` handlers. Note on `gristle_d1_tables`: Gristle replays one canonical D1
binding per binding name per `WorkerConfig` (preferring top-level `[[d1_databases]]` over
`[env.<name>].d1_databases`), so env-specific `migrations_dir` overrides on
`[env.<name>].d1_databases` are not separately replayed when a top-level binding with the same
name exists; when migration replay is incomplete (`migrations_resolved = false`), unmatched
table names are reported in `unverified_tables` rather than `missing_tables`.

## Quick start

**Prerequisites:** Python 3.11+ and Docker (with Docker Compose). FalkorDB runs in Docker; everything else is pip-installed.

### 1. Install

```bash
pip install gristle          # or: uvx gristle / pipx install gristle
# or: docker run ghcr.io/alchemy-agentic/gristle
```

For development, install from source:

```bash
git clone https://github.com/Alchemy-Agentic/gristle
cd gristle
pip install -e .
```

### 2. Start FalkorDB and check your setup

```bash
docker compose up -d falkordb   # start FalkorDB (exposes localhost:6390)
gristle doctor                  # verify FalkorDB, parsers, and config
```

### 3. Index a repo and explore it — from the terminal

```bash
gristle ingest examples/sample-app --repo-id demo
gristle overview --repo-id demo
gristle explore register --repo-id demo
gristle query "MATCH (f:Function)-[:CALLS]->(g:Function) RETURN f.name, g.name LIMIT 10" --repo-id demo
gristle viz --repo-id demo --view request_trace --out demo.html   # render route→DB as a self-contained HTML diagram
gristle repos                   # list every indexed graph (path, freshness, size)
```

Point `gristle ingest` at your own project to index it. See [examples/](examples/) for a guided walkthrough.

### 4. Wire it into your AI client (MCP)

Run Gristle as a local MCP server (`gristle serve`, or just `gristle`) and add it to your client config — e.g. Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "gristle": {
      "command": "gristle",
      "args": ["serve"],
      "env": {
        "GRISTLE_FALKORDB_HOST": "localhost",
        "GRISTLE_FALKORDB_PORT": "6390"
      }
    }
  }
}
```

> FalkorDB must be running (`docker compose up -d falkordb`) before the first tool call.

Or with the Claude Code CLI: `claude mcp add gristle --env GRISTLE_FALKORDB_PORT=6390 -- gristle serve`.

Then ask your agent to ingest a repo (`gristle_ingest`) and explore the code, trace calls, or run an impact analysis.

### Use as a library

Gristle's pipeline and query engine are usable directly from Python:

```python
from gristle.graph.client import GraphClient
from gristle.ingestion.pipeline import IngestionPipeline
from gristle.parsers.registry import ParserRegistry

graph = GraphClient(host="localhost", port=6390, repo_id="myrepo")
IngestionPipeline(graph, ParserRegistry().build_default()).ingest_repo("/path/to/your/repo")
rows = graph.execute("MATCH (f:Function) RETURN count(f) AS functions").records
print(rows)  # e.g. [{'functions': 1234}]
```

### Remote (HTTP transport)

Run as an HTTP server for shared or cloud deployments:

```bash
GRISTLE_TRANSPORT=streamable-http \
GRISTLE_API_KEY=your-secret-key \
gristle
```

Connect from your MCP client:

```json
{
  "mcpServers": {
    "gristle": {
      "url": "https://your-gristle-host/mcp",
      "headers": {
        "Authorization": "Bearer your-secret-key"
      }
    }
  }
}
```

### Railway

Gristle is production-ready on Railway. Deploy it alongside a FalkorDB instance and set these environment variables:

| Variable | Value |
|----------|-------|
| `GRISTLE_FALKORDB_HOST` | Internal hostname of your FalkorDB service |
| `GRISTLE_FALKORDB_PORT` | `6390` |
| `GRISTLE_FALKORDB_PASSWORD` | Your FalkorDB password (if set) |
| `GRISTLE_API_KEY` | A secret token for auth |

Railway auto-injects `PORT` which Gristle picks up. The transport defaults to `streamable-http` in the Docker image.

## MCP tools

Gristle exposes 48 tools and 2 resources via MCP. See the [Integration Guide](docs/integration-guide.md) for the full reference with examples, workflows, and tips. Outputs are sized for agent context windows: unbounded lists are capped with `<field>_omitted` markers, while counts and scores always reflect the full data.

Key tools: `gristle_ingest`, `gristle_explore`, `gristle_impact`, `gristle_impact_score`, `gristle_change_impact`, `gristle_changeset_impact`, `gristle_trace`, `gristle_subgraph`, `gristle_search`, `gristle_conventions`, `gristle_tests`, `gristle_routes`, `gristle_models`, `gristle_db_functions`, `gristle_config`, `gristle_dead_exports`, `gristle_cycles`, `gristle_data_contract`, `gristle_type_usage`, `gristle_security`, `gristle_unauthenticated_routes`, `gristle_dependency_health`, `gristle_platforms`, `gristle_worker_configs`, `gristle_bindings`, `gristle_binding_usage`, `gristle_worker_entry_points`, `gristle_worker_secrets`, `gristle_durable_objects`, `gristle_d1_queries`, `gristle_d1_tables`. `gristle_subgraph` returns a `{nodes, edges, meta}` subgraph for the `call_hierarchy`, `blast_radius`, `request_trace`, and `component_tree` views — the same data `gristle viz` renders to HTML.

Ingest status (`gristle_ingest`, `gristle_ingest_github`, and `gristle ingest`):
- `success`: all attempted files parsed and built cleanly (`files_unparsed == 0`).
- `partial`: one or more files failed to read, parse, or build (reported in `files_unparsed` and `unparsed_files` with sanitized reasons, never aborting the rest of the repo) while other source files succeeded or only doc files failed. Does not set `error`.
- `failed`: source files were attempted and `files_processed == 0`. MCP ingest tools also set `error` (e.g. `"no files could be parsed (N unparsed)"`) and the CLI `gristle ingest` exits with a nonzero code.

## Development

```bash
pip install -e ".[dev]"
pytest                           # run tests (mock graph, no FalkorDB needed)
ruff check src/ tests/ evals/    # lint
ruff format src/ tests/ evals/   # format
mypy src/                        # type check
python -m evals.precision        # precision harness (needs FalkorDB)
```

Mock tests cannot tell a correct graph from a wrong one. After changing a parser, call
resolution, route handling, or a query, run the precision harness too. When you add a
check, write its expected answer from the source code, never from Gristle's output.

### Docker

Run both FalkorDB and Gristle together:

```bash
docker compose up -d
```

This starts FalkorDB on port 6390 and Gristle on port 8080 with streamable-http transport.

## Documentation

| Document | Audience | Content |
|----------|----------|---------|
| [Integration Guide](docs/integration-guide.md) | AI agents, consuming apps | Graph schema, tool reference, configuration, deployment, workflows |
| [Architecture](ARCHITECTURE.md) | Contributors | Data models, parsers, ingestion pipeline, call resolution, design decisions |
| [Precision harness](evals/README.md) | Contributors, evaluators | How graph answers are scored against hand-verified truth sets, known gaps, adding a check |
| [Changelog](CHANGELOG.md) | Everyone | Version history, what's new, breaking changes |
| [Audience](docs/audience.md) | Product / positioning | Who Gristle benefits most — personas, use cases, and how that drives the parser roadmap |
| [Roadmap](docs/future-improvements.md) | Product planning | Upcoming features, prioritization |

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for setup, testing, and the pull-request checklist. To report a security issue, see [SECURITY.md](SECURITY.md).

## License

Gristle is released under the [MIT License](LICENSE).

Gristle connects to — but does not bundle — [FalkorDB](https://www.falkordb.com/), which is distributed under its own license.
