"""Tests for deep AST nesting (issue #16) and per-file ingest failure isolation.

All recursive tree walks in the parsers and ingestion pipeline must handle deeply nested
inputs iteratively (explicit stack / DP) rather than raising ``RecursionError``, and a
failure in one file must never abort a repository ingest.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from gristle.ingestion.pipeline import IngestionPipeline
from gristle.models import ParsedEnvField, ParsedEnvInterface, ParsedFile
from gristle.parsers.binding_uses import resolve_env_fields_for_scope
from gristle.parsers.d1_queries import is_aggregate_only_select
from gristle.parsers.d1_tables import _match_migration_glob
from gristle.parsers.python import PythonParser
from gristle.parsers.registry import ParserRegistry
from gristle.parsers.sfc import SFCParser
from gristle.parsers.supabase import parse_supabase_db_functions
from gristle.parsers.typescript import TypeScriptParser
from gristle.parsers.worker_durable_objects import _extract_export_targets
from gristle.parsers.worker_entry_points import extract_worker_main_handlers

if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Helpers to generate deeply nested source files
# ---------------------------------------------------------------------------


def _make_ts_nested_ifs(depth: int, inner_body: str = "return 1;") -> str:
    header = "export function deeplyNested(x: number, env: any) {\n"
    opens = "".join(f"{'  ' * (i + 1)}if (x > {i}) {{\n" for i in range(depth))
    inner = f"{'  ' * (depth + 1)}{inner_body}\n"
    closes = "".join(f"{'  ' * (depth - i)}}}\n" for i in range(depth))
    return header + opens + inner + closes + "  return 0;\n}\n"


def _make_ts_plus_chain(terms: int, prefix: str = "", suffix: str = "") -> str:
    expr = " + ".join(f"'p{i}'" for i in range(terms))
    if prefix:
        expr = f"{prefix} + {expr}"
    if suffix:
        expr = f"{expr} + {suffix}"
    return f"export function longConcat(env: any) {{\n  const s = {expr};\n  return s;\n}}\n"


def _make_py_nested_ifs(depth: int, inner_body: str = "return 1") -> str:
    lines = ["def deeply_nested(x: int) -> int:"]
    for i in range(depth):
        lines.append(f"{'    ' * (i + 1)}if x > {i}:")
    lines.append(f"{'    ' * (depth + 1)}{inner_body}")
    lines.append("    return 0")
    return "\n".join(lines) + "\n"


def _make_jsx_nested_tree(depth: int) -> str:
    opens = "".join(f"<div data-d={{{i}}}>" for i in range(depth))
    leaf = '<LeafCard onClick={onTap} className="p-4 bg-[#123456]" />'
    closes = "</div>" * depth
    return f"export function DeepPage({{ onTap }}: {{ onTap: () => void }}) {{\n  return ({opens}{leaf}{closes});\n}}\n"


# ---------------------------------------------------------------------------
# 1. Issue #16 direct reproductions (TypeScript, with and without D1 code)
# ---------------------------------------------------------------------------


class TestIssue16Reproductions:
    def test_ts_400_nested_if_blocks_no_d1(self) -> None:
        code = _make_ts_nested_ifs(400, "try { leafCall(); } catch (e) { throw new DeepError(); } return 1;")
        parsed = TypeScriptParser().parse_file("src/deep_if.ts", code)

        assert len(parsed.functions) == 1
        fn = parsed.functions[0]
        assert fn.name == "deeplyNested"
        assert fn.has_error_handling is True
        assert "leafCall" in fn.calls
        assert "DeepError" in fn.raises
        # 1 base + 400 if_statements + 1 catch_clause
        assert fn.complexity >= 402

    def test_ts_400_nested_if_blocks_with_d1(self) -> None:
        code = _make_ts_nested_ifs(
            400,
            "return env.DB.prepare('SELECT id FROM tasks WHERE id = ?').bind(x).first();",
        )
        parsed = TypeScriptParser().parse_file("src/deep_if_d1.ts", code)

        assert len(parsed.functions) == 1
        assert len(parsed.d1_queries) == 1
        q = parsed.d1_queries[0]
        assert q.binding_name == "DB"
        assert q.sql_resolved is True
        assert q.is_injectable is False
        assert q.has_bind is True
        assert q.bind_count == 1
        assert q.tables_read == ["tasks"]

    def test_ts_600_term_plus_chain_no_d1(self) -> None:
        code = _make_ts_plus_chain(600)
        parsed = TypeScriptParser().parse_file("src/deep_plus.ts", code)

        assert len(parsed.functions) == 1
        assert parsed.functions[0].name == "longConcat"

    def test_ts_600_term_plus_chain_with_d1(self) -> None:
        cols = " + ', ' + ".join(f"'c{i}'" for i in range(300))
        code = (
            "export async function bigQuery(env: any) {\n"
            f"  const sql = 'SELECT ' + {cols} + ' FROM tasks WHERE id = ?';\n"
            "  return env.DB.prepare(sql).bind(1).all();\n"
            "}\n"
        )
        parsed = TypeScriptParser().parse_file("src/deep_plus_d1.ts", code)

        assert len(parsed.functions) == 1
        assert len(parsed.d1_queries) == 1
        q = parsed.d1_queries[0]
        assert q.sql_resolved is True
        assert q.is_injectable is False
        assert q.operation == "select"
        assert q.tables_read == ["tasks"]
        assert q.has_bind is True
        assert q.bind_count == 1


# ---------------------------------------------------------------------------
# 2. Additional deep-nesting stress cases (Python, JSX, 5,000-element array, SFC, D1, misc)
# ---------------------------------------------------------------------------


class TestDeepNestingAllParsers:
    def test_python_deeply_nested_ifs_and_plus_chain(self) -> None:
        # 400 nested `if` blocks with try/except + raise at the bottom
        inner = (
            "try:\n"
            + ("    " * 402)
            + "deep_helper()\n"
            + ("    " * 401)
            + "except ValueError:\n"
            + ("    " * 402)
            + "raise RuntimeError('boom')"
        )
        code_if = _make_py_nested_ifs(400, inner)
        parsed_if = PythonParser().parse_file("app/deep_if.py", code_if)

        assert len(parsed_if.functions) == 1
        fn = parsed_if.functions[0]
        assert fn.name == "deeply_nested"
        assert fn.has_error_handling is True
        assert "deep_helper" in fn.calls
        assert "ValueError" in fn.catches
        assert "RuntimeError" in fn.raises
        assert fn.complexity >= 402

        # 600-term `+` chain and deep attribute chain
        plus_expr = " + ".join(f"'s{i}'" for i in range(600))
        attr_chain = ".".join(f"a{i}" for i in range(400))
        code_expr = f"def long_expr():\n    s = {plus_expr}\n    {attr_chain}()\n    return s\n"
        parsed_expr = PythonParser().parse_file("app/deep_expr.py", code_expr)
        assert len(parsed_expr.functions) == 1
        assert attr_chain in parsed_expr.functions[0].calls

    def test_tsx_deeply_nested_jsx_tree(self) -> None:
        code = _make_jsx_nested_tree(550)
        parsed = TypeScriptParser().parse_file("src/DeepPage.tsx", code)

        assert len(parsed.functions) == 1
        fn = parsed.functions[0]
        assert fn.name == "DeepPage"
        assert fn.is_component is True
        assert "LeafCard" in fn.renders
        assert ("onTap", "jsx_callback") in fn.callback_refs
        assert "p-4" in fn.style_class_uses
        assert "#123456" in fn.style_drift.hardcoded_colors

    def test_ts_and_py_5000_element_array_literal(self) -> None:
        elems = ", ".join(str(i) for i in range(5000))
        col_elems = ", ".join(f"'col_{i}'" for i in range(5000))
        ts_code = (
            f"const BIG_DATA = [{elems}];\n"
            f"const BIG_COLS = [{col_elems}];\n"
            "export async function runBulk(api: any, env: any) {\n"
            f"  await api.post('/bulk', [{elems}]);\n"
            "  return env.DB.prepare(`SELECT ${BIG_COLS.join(', ')} FROM items WHERE id = ?`).bind(1).all();\n"
            "}\n"
        )
        parsed_ts = TypeScriptParser().parse_file("src/bulk.ts", ts_code)
        assert len(parsed_ts.functions) == 1
        # API client call with data array must NOT become a server route.
        assert parsed_ts.routes == []
        assert len(parsed_ts.d1_queries) == 1
        q = parsed_ts.d1_queries[0]
        assert q.sql_resolved is True
        assert q.is_injectable is False
        assert q.interpolation_kinds == ["fixed_column_list"]

        py_code = f"BIG_LIST = [{elems}]\n\ndef get_len():\n    return len(BIG_LIST)\n"
        parsed_py = PythonParser().parse_file("app/bulk.py", py_code)
        assert len(parsed_py.functions) == 1
        assert parsed_py.functions[0].name == "get_len"

    def test_sfc_vue_deeply_nested_script(self) -> None:
        script = _make_ts_nested_ifs(400, "return 42;")
        vue_src = f'<template><div>hi</div></template>\n<script lang="ts">\n{script}</script>\n'
        parsed = SFCParser().parse_file("src/Deep.vue", vue_src)
        assert parsed.language == "vue"
        assert len(parsed.functions) == 1
        assert parsed.functions[0].name == "deeplyNested"

    def test_d1_queries_deep_ternary_coalesce_filter_and_aggregates(self) -> None:
        # 500-term `??` chain, 450 nested ternaries, and 450 chained `.filter()` before `.join()`
        coalesce_chain = " ?? ".join(["'a'"] * 500)
        ternary_sql = (
            " ? 'SELECT id FROM t1 WHERE id = ?'\n  : ".join(f"f{i}" for i in range(450))
            + " ? 'SELECT id FROM t1 WHERE id = ?'\n  : 'SELECT id FROM t2 WHERE id = ?'"
        )
        filter_chain = "['id', 'title']" + ".filter(Boolean)" * 450 + ".join(', ')"
        code = (
            "export async function deepD1(env: any, flag: boolean) {\n"
            f"  const dir = {coalesce_chain};\n"
            "  await env.DB.prepare(`SELECT id FROM tasks ORDER BY ${dir}`).all();\n"
            f"  const sql = {ternary_sql};\n"
            "  await env.DB.prepare(sql).bind(1).all();\n"
            f"  await env.DB.prepare(`SELECT ${{{filter_chain}}} FROM tasks`).all();\n"
            "}\n"
        )
        parsed = TypeScriptParser().parse_file("src/deep_d1_exprs.ts", code)
        assert len(parsed.d1_queries) == 3
        assert all(q.sql_resolved for q in parsed.d1_queries)
        assert all(not q.is_injectable for q in parsed.d1_queries)
        assert parsed.d1_queries[2].interpolation_kinds == ["fixed_column_list"]

        # Deeply nested CAST/COALESCE aggregate SQL
        nested_agg = "COUNT(*)"
        for _ in range(450):
            nested_agg = f"COALESCE(CAST({nested_agg} AS INTEGER), 0)"
        assert is_aggregate_only_select(f"SELECT {nested_agg} FROM tasks") is True

    def test_3000_nested_arrows_linear_without_and_with_d1(self) -> None:
        import time

        parser = TypeScriptParser()
        # No D1 calls: D1 extractor skips early without scanning nested closures.
        code_no_d1 = "const f = " + "() => " * 3000 + "1;\n"
        t0 = time.perf_counter()
        pf_no_d1 = parser.parse_file("src/arrows_no_d1.ts", code_no_d1)
        assert time.perf_counter() - t0 < 3.0
        assert pf_no_d1.d1_queries == []

        # With a D1 call at depth 3,000: lazy scope-binding computation stays linear.
        code_with_d1 = (
            "export function run(env: any) { const f = "
            + "() => " * 3000
            + "env.DB.prepare('SELECT id FROM tasks WHERE id = ?').bind(1).first(); return f; }\n"
        )
        t1 = time.perf_counter()
        pf_with_d1 = parser.parse_file("src/arrows_with_d1.ts", code_with_d1)
        assert time.perf_counter() - t1 < 3.0
        assert len(pf_with_d1.d1_queries) == 1
        assert pf_with_d1.d1_queries[0].tables_read == ["tasks"]

    def test_d1_comment_between_dot_and_prepare_is_not_skipped(self) -> None:
        code = (
            "export async function run(env: any, u: string) {\n"
            "  return env.DB./*x*/prepare(`SELECT id FROM tasks WHERE owner = '${u}'`).all();\n"
            "}\n"
        )
        parsed = TypeScriptParser().parse_file("src/commented_d1.ts", code)
        assert len(parsed.d1_queries) == 1
        q = parsed.d1_queries[0]
        assert q.is_injectable is True
        assert q.interpolation_kinds == ["raw_variable"]
        assert q.tables_read == ["tasks"]

    def test_ts_deep_exemption_clauses_types_and_describe_blocks(self) -> None:
        # 450-term `||` exemption condition inside auth middleware
        or_chain = " || ".join(f"req.path === '/p{i}'" for i in range(450))
        # Deeply nested Readonly<Partial<...>> and intersection Env types
        wrapped = "BaseEnv"
        for _ in range(400):
            wrapped = f"Readonly<{wrapped}>"
        inter = " & ".join(f"Part{i}" for i in range(400))
        code = (
            f"type WrappedEnv = {wrapped};\n"
            f"type HugeEnv = {inter};\n"
            "export function authMiddleware(req: any, res: any, next: any) {\n"
            f"  if ({or_chain}) return next();\n"
            "  const auth = req.headers.authorization;\n"
            "  if (!auth) return res.status(401).json({ error: 'no' });\n"
            "  return next();\n"
            "}\n"
        )
        parsed = TypeScriptParser().parse_file("src/auth.ts", code)
        assert len(parsed.functions) == 1
        assert parsed.functions[0].auth_guard is True
        assert len(parsed.functions[0].auth_exemptions) == 450
        assert any(ei.name == "HugeEnv" and len(ei.bases) == 400 for ei in parsed.env_interfaces)

        # Deeply nested describe() blocks in a test file
        opens = "".join(f"describe('d{i}', () => {{\n" for i in range(400))
        closes = "});\n" * 400
        test_code = opens + "it('leaf test', () => { leafHelper(); });\n" + closes
        parsed_test = TypeScriptParser().parse_file("src/deep.test.ts", test_code)
        assert parsed_test.is_test_file is True
        assert len(parsed_test.test_cases) == 401
        assert parsed_test.test_cases[-1].name == "leaf test"
        assert parsed_test.test_cases[-1].parent_describe == "d399"

    def test_secondary_parsers_deep_inputs(self) -> None:
        # 1. binding_uses: 500-level Env interface inheritance chain
        ifaces = [
            ParsedEnvInterface(
                name=f"Env{i}",
                file_path="src/env.ts",
                line=i + 1,
                bases=[f"Env{i + 1}"] if i < 499 else [],
                fields=[ParsedEnvField(name="DB", type_annotation="D1Database", file_path="src/env.ts", line=500)]
                if i == 499
                else [],
                is_env_root=(i == 0),
            )
            for i in range(500)
        ]
        pf = ParsedFile(path="src/env.ts", language="typescript", env_interfaces=ifaces)
        fields, _ = resolve_env_fields_for_scope(".", [pf], {})
        assert "DB" in fields

        # 2. supabase: 450-branch left-nested overload union
        branches = " | ".join(f"{{ arg_{i}: string }}" for i in range(450))
        supa_src = (
            "export type Database = {\n"
            "  public: {\n"
            "    Tables: {};\n"
            "    Functions: {\n"
            f"      my_rpc: {{ Args: | {branches}; Returns: void }};\n"
            "    };\n"
            "  };\n"
            "};\n"
        )
        funcs = parse_supabase_db_functions("src/database.types.ts", supa_src)
        assert len(funcs) == 1
        assert funcs[0].args == ["arg_0"]

        # 3. worker_durable_objects: 500-level nested package.json exports dict
        nested_exports: object = "./dist/index.js"
        for _ in range(500):
            nested_exports = {"import": nested_exports}
        assert _extract_export_targets(nested_exports) == ["./dist/index.js"]

        # 4. d1_tables: deep glob path with 400 segments and `**`
        deep_rel = "/".join(f"d{i}" for i in range(400)) + "/0001_init.sql"
        assert _match_migration_glob(deep_rel, "**/*.sql") is True

        # 5. worker_entry_points: deep nesting in worker main file
        main_src = (
            "export default {\n"
            "  async fetch(req: Request, env: any) {\n"
            + "".join("    if (true) {\n" for _ in range(400))
            + "      return new Response('ok');\n"
            + "".join("    }\n" for _ in range(400))
            + "  }\n"
            "};\n"
        )
        parsed_main = TypeScriptParser().parse_file("src/index.ts", main_src)
        handlers = extract_worker_main_handlers("src/index.ts", main_src, parsed_main)
        assert any(h.kind == "fetch" for h in handlers)

    def test_pipeline_resolve_inherited_method_600_classes(self) -> None:
        graph = MagicMock()
        graph.repo_id = "test"
        pipeline = IngestionPipeline(graph)
        for i in range(600):
            cid = f"class::f.ts::C{i}"
            pipeline._class_bases[cid] = [f"class::f.ts::C{i + 1}"] if i < 599 else []
            pipeline._class_methods[cid] = {"rootMethod": "func::f.ts::C599.rootMethod"} if i == 599 else {}

        assert pipeline._resolve_inherited_method("class::f.ts::C0", "rootMethod") == "func::f.ts::C599.rootMethod"


# ---------------------------------------------------------------------------
# 3. Per-file failure isolation in IngestionPipeline and MCP reporting
# ---------------------------------------------------------------------------


def _make_mock_graph() -> MagicMock:
    graph = MagicMock()
    graph.repo_id = "isolation-test"
    graph.graph_name = "gristle_isolation_test"
    graph.execute.return_value = MagicMock(records=[])
    graph.batch_create_nodes.side_effect = lambda _label, items: len(items)
    graph.batch_create_relationships.side_effect = lambda _rel, items: len(items)
    return graph


class TestPerFileFailureIsolation:
    def test_ingest_repo_isolates_parser_crash_and_reports_unparsed(self, tmp_path: Path) -> None:
        (tmp_path / "good_a.ts").write_text("export function alpha() { return 1; }\n", encoding="utf-8")
        (tmp_path / "bad_runtime.ts").write_text("export function broken1() { return 2; }\n", encoding="utf-8")
        (tmp_path / "bad_recursion.ts").write_text("export function broken2() { return 3; }\n", encoding="utf-8")
        (tmp_path / "good_b.ts").write_text("export function beta() { return 4; }\n", encoding="utf-8")

        registry = ParserRegistry().build_default()
        real_parse = registry.parse_file

        def flaky_parse(file_path: str, content: str) -> ParsedFile | None:
            if file_path.endswith("bad_runtime.ts"):
                raise RuntimeError("simulated parser crash")
            if file_path.endswith("bad_recursion.ts"):
                raise RecursionError("simulated recursion limit")
            return real_parse(file_path, content)

        graph = _make_mock_graph()
        pipeline = IngestionPipeline(graph, registry)

        with patch.object(registry, "parse_file", side_effect=flaky_parse):
            result = pipeline.ingest_repo(str(tmp_path))

        assert result.files_processed == 2
        assert result.files_unparsed == 2
        assert len(result.unparsed_files) == 2
        by_path = {entry["path"]: entry["reason"] for entry in result.unparsed_files}
        assert "bad_runtime.ts" in by_path
        assert "RuntimeError: simulated parser crash" in by_path["bad_runtime.ts"]
        assert "bad_recursion.ts" in by_path
        assert "RecursionError: simulated recursion limit" in by_path["bad_recursion.ts"]
        assert "good_a.ts" in pipeline._parsed_files_by_path
        assert "good_b.ts" in pipeline._parsed_files_by_path
        assert "bad_runtime.ts" not in pipeline._parsed_files_by_path

    def test_ingest_repo_isolates_build_graph_crash_and_cleans_partial_maps(self, tmp_path: Path) -> None:
        (tmp_path / "ok.ts").write_text("export function okFn() { return 1; }\n", encoding="utf-8")
        (tmp_path / "bad_build.ts").write_text("export function badFn() { return 2; }\n", encoding="utf-8")

        graph = _make_mock_graph()
        pipeline = IngestionPipeline(graph, ParserRegistry().build_default())
        real_build_fn = pipeline._build_function

        def flaky_build_fn(file_id, class_id, func, batch) -> None:
            if func.file_path.endswith("bad_build.ts"):
                raise ValueError("corrupted AST metadata")
            real_build_fn(file_id, class_id, func, batch)

        with (
            patch.object(pipeline, "_build_function", side_effect=flaky_build_fn),
            patch.object(pipeline, "_delete_file_nodes", wraps=pipeline._delete_file_nodes) as del_spy,
        ):
            result = pipeline.ingest_repo(str(tmp_path))

        assert result.status == "partial"
        assert result.files_processed == 1
        assert result.files_unparsed == 1
        assert result.unparsed_files == [{"path": "bad_build.ts", "reason": "ValueError: corrupted AST metadata"}]
        assert "ok.ts" in pipeline._parsed_files_by_path
        # Partial nodes deleted and all in-memory maps purged for bad_build.ts.
        del_spy.assert_called_with("bad_build.ts")
        assert "bad_build.ts" not in pipeline._path_to_id
        assert "bad_build.ts" not in pipeline._file_entities
        assert all("bad_build.ts" not in v for v in pipeline._id_map.values())
        assert all("bad_build.ts" not in v for v in pipeline._name_to_id.values())

    def test_update_file_isolates_parser_crash_without_deleting_old_nodes(self, tmp_path: Path) -> None:
        (tmp_path / "app.ts").write_text("export function main() { return 1; }\n", encoding="utf-8")

        registry = ParserRegistry().build_default()
        graph = _make_mock_graph()
        pipeline = IngestionPipeline(graph, registry)
        pipeline.ingest_repo(str(tmp_path))

        with (
            patch.object(registry, "parse_file", side_effect=RuntimeError("boom on edit")),
            patch.object(pipeline, "_delete_file_nodes") as del_spy,
        ):
            upd = pipeline.update_file(str(tmp_path), "app.ts")

        del_spy.assert_not_called()
        assert "app.ts" in pipeline._parsed_files_by_path
        assert upd.files_processed == 0
        assert upd.files_unparsed == 1
        assert upd.status == "failed"
        assert upd.unparsed_files == [{"path": "app.ts", "reason": "RuntimeError: boom on edit", "stale": True}]
        assert any("Parse error app.ts" in e for e in upd.errors)

    def test_unparsed_reasons_and_errors_never_leak_absolute_paths(self, tmp_path: Path) -> None:
        (tmp_path / "ok.ts").write_text("export function ok() { return 1; }\n", encoding="utf-8")
        (tmp_path / "unreadable.ts").write_text("export function a() { return 1; }\n", encoding="utf-8")
        (tmp_path / "bad_parse.ts").write_text("export function b() { return 2; }\n", encoding="utf-8")

        registry = ParserRegistry().build_default()
        real_parse = registry.parse_file
        repo_str = str(tmp_path.resolve())
        repo_posix = repo_str.replace("\\", "/")
        abs_unreadable = str((tmp_path / "unreadable.ts").resolve())
        abs_bad_parse = str((tmp_path / "bad_parse.ts").resolve())

        from gristle.ingestion import pipeline as pipeline_mod

        real_read = pipeline_mod.read_text_file

        def flaky_read(path: str) -> str:
            if path.replace("\\", "/").endswith("unreadable.ts"):
                raise PermissionError(13, "Permission denied", abs_unreadable)
            return real_read(path)

        def flaky_parse(file_path: str, content: str) -> ParsedFile | None:
            if file_path.endswith("bad_parse.ts"):
                raise RuntimeError(
                    f"failed on {abs_bad_parse} and /data/build/app/x.ts and ~/proj/x.ts "
                    f"and file:///C:/x/y.ts and C:\\Users\\bob\\priv.ts " + ("z" * 300)
                )
            return real_parse(file_path, content)

        graph = _make_mock_graph()
        pipeline = IngestionPipeline(graph, registry)

        with (
            patch.object(pipeline_mod, "read_text_file", side_effect=flaky_read),
            patch.object(registry, "parse_file", side_effect=flaky_parse),
            patch.object(
                pipeline,
                "_process_config_files",
                side_effect=RuntimeError(f"config failure at {repo_str}/wrangler.toml"),
            ),
        ):
            result = pipeline.ingest_repo(str(tmp_path))

        assert result.files_processed == 1
        assert result.files_unparsed == 2
        by_path = {e["path"]: e["reason"] for e in result.unparsed_files}
        assert by_path["unreadable.ts"] == "PermissionError: Permission denied"
        assert len(by_path["bad_parse.ts"]) <= 220
        assert "fil<path>" not in by_path["bad_parse.ts"]

        all_texts = [e["reason"] for e in result.unparsed_files] + list(result.errors)
        for text in all_texts:
            assert repo_str not in text, f"Leaked repo_str in: {text}"
            assert repo_posix not in text, f"Leaked repo_posix in: {text}"
            assert "/data/build/app/x.ts" not in text, f"Leaked POSIX host path in: {text}"
            assert "~/proj/x.ts" not in text, f"Leaked home path in: {text}"
            assert "file:///" not in text, f"Leaked file:// URL in: {text}"
            assert "C:\\Users\\bob" not in text, f"Leaked Windows host path in: {text}"

        # Direct check on _sanitize_error_reason for file://, ~/..., and arbitrary /seg/seg paths.
        from gristle.ingestion.pipeline import _sanitize_error_reason

        cleaned = _sanitize_error_reason(
            RuntimeError("bad /data/build/app/x.ts, ~/proj/x.ts, file:///C:/x/y.ts, file:///srv/a/b.ts")
        )
        assert cleaned == "RuntimeError: bad <path>, <path>, <path>, <path>"

    def test_docs_only_repo_with_failed_doc_reports_partial_not_failed(self, tmp_path: Path) -> None:
        from gristle.mcp import server as mcp_server

        (tmp_path / "README.md").write_text("# Broken\n", encoding="utf-8")
        graph = _make_mock_graph()
        registry = ParserRegistry().build_default()

        with (
            patch.object(mcp_server, "GraphClient", return_value=graph),
            patch.object(mcp_server, "_registry", registry),
            patch("gristle.ingestion.pipeline.MarkdownParser.parse", side_effect=RuntimeError("bad md")),
        ):
            payload = asyncio.run(mcp_server.gristle_ingest(str(tmp_path), repo_id="docs-only"))

        assert payload["status"] == "partial"
        assert "error" not in payload
        assert payload["files_processed"] == 0
        assert payload["files_unparsed"] == 1
        assert payload["unparsed_files"] == [{"path": "README.md", "reason": "RuntimeError: bad md"}]

    def test_mcp_gristle_ingest_reports_partial_failed_and_success_statuses(self, tmp_path: Path) -> None:
        from gristle.mcp import server as mcp_server

        (tmp_path / "good.ts").write_text("export function ok() { return 1; }\n", encoding="utf-8")
        (tmp_path / "bad.ts").write_text("export function broken() { return 2; }\n", encoding="utf-8")

        graph = _make_mock_graph()
        registry = ParserRegistry().build_default()
        real_parse = registry.parse_file

        # 1. Partial: 1 good, 1 failed — must NOT set `error`
        def flaky_parse(file_path: str, content: str) -> ParsedFile | None:
            if file_path.endswith("bad.ts"):
                raise RuntimeError("broken file")
            return real_parse(file_path, content)

        with (
            patch.object(mcp_server, "GraphClient", return_value=graph),
            patch.object(mcp_server, "_registry", registry),
            patch.object(registry, "parse_file", side_effect=flaky_parse),
        ):
            partial = asyncio.run(mcp_server.gristle_ingest(str(tmp_path), repo_id="iso-partial"))

        assert partial["status"] == "partial"
        assert "error" not in partial
        assert partial["files_processed"] == 1
        assert partial["files_unparsed"] == 1
        assert partial["unparsed_files"] == [{"path": "bad.ts", "reason": "RuntimeError: broken file"}]

        # 2. Failed: every attempted source file fails (files_processed == 0) — MUST set `error`
        with (
            patch.object(mcp_server, "GraphClient", return_value=graph),
            patch.object(mcp_server, "_registry", registry),
            patch.object(registry, "parse_file", side_effect=RuntimeError("total crash")),
        ):
            failed = asyncio.run(mcp_server.gristle_ingest(str(tmp_path), repo_id="iso-failed"))

        assert failed["status"] == "failed"
        assert failed["error"] == "no files could be parsed (2 unparsed)"
        assert failed["files_processed"] == 0
        assert failed["files_unparsed"] == 2

        # 3. Success: every file succeeds — must NOT set `error`
        with (
            patch.object(mcp_server, "GraphClient", return_value=graph),
            patch.object(mcp_server, "_registry", registry),
        ):
            ok = asyncio.run(mcp_server.gristle_ingest(str(tmp_path), repo_id="iso-ok"))

        assert ok["status"] == "success"
        assert "error" not in ok
        assert ok["files_processed"] == 2
        assert ok["files_unparsed"] == 0

    def test_mcp_gristle_ingest_github_reports_partial_and_failed_statuses(self, tmp_path: Path) -> None:
        from gristle.ingestion.pipeline import IngestionResult
        from gristle.mcp import server as mcp_server

        graph = _make_mock_graph()

        def fake_clone(_clone_url: str, _public_url: str, clone_dir: str, _ref: str | None) -> None:
            from pathlib import Path as _Path

            _Path(clone_dir).mkdir(parents=True, exist_ok=True)

        failed_res = IngestionResult(
            repo_id="gh-fail",
            repo_path=str(tmp_path),
            files_processed=0,
            files_unparsed=2,
            unparsed_files=[{"path": "a.ts", "reason": "RuntimeError: boom"}],
            errors=["Parse error a.ts: RuntimeError: boom"],
        )
        partial_res = IngestionResult(
            repo_id="gh-part",
            repo_path=str(tmp_path),
            files_processed=1,
            files_unparsed=1,
            unparsed_files=[{"path": "b.ts", "reason": "RuntimeError: boom"}],
            errors=["Parse error b.ts: RuntimeError: boom"],
        )

        with (
            patch.object(mcp_server, "_repo_storage_dir", return_value=tmp_path / "clone"),
            patch.object(mcp_server, "_clone_repo", side_effect=fake_clone),
            patch.object(mcp_server, "GraphClient", return_value=graph),
            patch.object(mcp_server, "IngestionPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.ingest_repo.return_value = failed_res
            out_fail = asyncio.run(mcp_server.gristle_ingest_github("owner/repo", repo_id="gh-fail"))
            assert out_fail["status"] == "failed"
            assert out_fail["error"] == "no files could be parsed (2 unparsed)"
            assert out_fail["files_unparsed"] == 2

            pipeline_cls.return_value.ingest_repo.return_value = partial_res
            out_part = asyncio.run(mcp_server.gristle_ingest_github("owner/repo", repo_id="gh-part"))
            assert out_part["status"] == "partial"
            assert "error" not in out_part
            assert out_part["files_unparsed"] == 1

    def test_cli_ingest_exits_nonzero_on_failed_and_zero_on_partial(self, tmp_path: Path) -> None:
        from gristle import cli
        from gristle.ingestion.pipeline import IngestionResult

        graph = _make_mock_graph()
        graph.ping.return_value = True

        failed_res = IngestionResult(
            repo_id="demo",
            repo_path=str(tmp_path),
            files_processed=0,
            files_unparsed=2,
            unparsed_files=[{"path": "a.ts", "reason": "RuntimeError: boom"}],
            errors=["Parse error a.ts: RuntimeError: boom"],
        )
        partial_res = IngestionResult(
            repo_id="demo",
            repo_path=str(tmp_path),
            files_processed=1,
            files_unparsed=1,
            unparsed_files=[{"path": "b.ts", "reason": "RuntimeError: boom"}],
            errors=["Parse error b.ts: RuntimeError: boom"],
        )

        with (
            patch("gristle.cli._build_graph", return_value=graph),
            patch("gristle.ingestion.pipeline.IngestionPipeline") as pipeline_cls,
            patch("gristle.parsers.registry.ParserRegistry"),
        ):
            pipeline_cls.return_value.ingest_repo.return_value = failed_res
            assert cli.main(["ingest", str(tmp_path), "--repo-id", "demo"]) == 1

            pipeline_cls.return_value.ingest_repo.return_value = partial_res
            assert cli.main(["ingest", str(tmp_path), "--repo-id", "demo"]) == 0
