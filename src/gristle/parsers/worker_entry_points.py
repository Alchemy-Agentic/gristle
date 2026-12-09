"""Pure Cloudflare Worker entry-point extraction and reconciliation from wrangler ``main``.

Extracts ``fetch``, ``scheduled``, ``queue``, ``email``, and ``tail`` handlers from each
``WorkerConfig.main_path`` file using tree-sitter (supporting default-exported handler
objects, wrapper calls such as ``withSentry(opts, { ... })``, local ``const`` objects,
``satisfies``/``as`` expressions, ``WorkerEntrypoint`` classes, and Hono/router delegates).

Inline handlers are synthesized into real ``Function`` nodes before Phase 2 so call
resolution (``CALLS``), binding usage (``USES_BINDING``), impact analysis, and dead-export
detection trace directly through Worker cron/queue/email/fetch entry points.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import tree_sitter_javascript as ts_js
import tree_sitter_typescript as ts_ts
from tree_sitter import Language, Node, Parser

from gristle.models import ParsedFile, ParsedFunction, ParsedWorkerConfig, ParsedWorkerHandler
from gristle.parsers.platforms import normalize_path

if TYPE_CHECKING:
    from gristle.parsers.typescript import TypeScriptParser

WORKER_HANDLER_KINDS: tuple[str, ...] = ("fetch", "scheduled", "queue", "email", "tail")

_JS_EXTENSIONS: frozenset[str] = frozenset({"js", "jsx", "mjs", "cjs"})
_JS_TO_TS_FALLBACKS: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx", ".mts", ".jsx"),
    ".mjs": (".mts", ".ts"),
    ".cjs": (".cts", ".ts"),
}
_EXT_CANDIDATES: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


@dataclass(slots=True)
class ReconciledEntryPoint:
    """One Cloudflare Worker entry-point handler reconciled with its ``WorkerConfig``."""

    id: str
    kind: str  # fetch | scheduled | queue | email | tail
    scope: str
    config_file_path: str
    file_path: str
    handler_name: str
    handler_style: str  # inline | named_ref | router_delegate | class_method
    line: int = 0
    target_function_id: str = ""
    crons: list[str] = field(default_factory=list)
    queues: list[str] = field(default_factory=list)
    has_error_handling: bool = False
    swallows_errors: bool = False
    uses_wait_until: bool = False


@dataclass(slots=True)
class ReconciledWorkerEntryPoints:
    """Entry-point reconciliation result for a single ``WorkerConfig``."""

    worker_config_id: str
    main_file_path: str = ""  # Resolved ingested repo-relative File.path, or "" if missing/unset
    entry_points: list[ReconciledEntryPoint] = field(default_factory=list)
    # Cross-file Function nodes to promote to is_entry_point=True: (func_id, entry_point_reason)
    promoted_functions: list[tuple[str, str]] = field(default_factory=list)


def resolve_main_file(main_path: str, available_paths: set[str] | list[str]) -> str | None:
    """Resolve a wrangler ``main_path`` to an ingested repo-relative file path.

    Handles exact matches, extensionless paths (``src/index`` -> ``src/index.ts``),
    directory index paths, and TypeScript ``.js`` -> ``.ts`` ESM specifiers.
    """
    norm = normalize_path(main_path)
    if not norm:
        return None
    avail = {normalize_path(p): p for p in available_paths}
    if norm in avail:
        return avail[norm]

    for js_ext, ts_alts in _JS_TO_TS_FALLBACKS.items():
        if norm.endswith(js_ext):
            stem = norm[: -len(js_ext)]
            for alt in ts_alts:
                cand = stem + alt
                if cand in avail:
                    return avail[cand]
            break

    for ext in _EXT_CANDIDATES:
        cand = norm + ext
        if cand in avail:
            return avail[cand]
    for ext in _EXT_CANDIDATES:
        cand = f"{norm}/index{ext}"
        if cand in avail:
            return avail[cand]

    return None


def _parse_tree(file_path: str, content: str) -> tuple[Node, bytes]:
    ext = file_path.rsplit(".", 1)[-1].lower() if "." in file_path else ""
    src = content.encode()
    if ext in _JS_EXTENSIONS:
        parser = Parser(Language(ts_js.language()))
    elif ext == "tsx":
        parser = Parser(Language(ts_ts.language_tsx()))
    else:
        parser = Parser(Language(ts_ts.language_typescript()))
    return parser.parse(src).root_node, src


def _find_default_export_node(root: Node, src: bytes, ts_parser: TypeScriptParser) -> tuple[Node | None, int]:
    """Return ``(exported_value_node, line)`` for ``export default ...`` or ``export { x as default }``."""
    for node in root.named_children:
        if node.type != "export_statement":
            continue
        is_default = any(c.type == "default" for c in node.children)
        if is_default:
            decl = node.child_by_field_name("declaration")
            if decl is not None:
                return decl, node.start_point[0] + 1
            val = node.child_by_field_name("value")
            if val is not None:
                return val, node.start_point[0] + 1
            for child in node.named_children:
                if child.type != "comment":
                    return child, node.start_point[0] + 1
        else:
            # Handle `export { worker as default }` (local re-export without `from`).
            if node.child_by_field_name("source") is not None:
                continue
            for child in node.named_children:
                if child.type != "export_clause":
                    continue
                for spec in child.named_children:
                    if spec.type != "export_specifier":
                        continue
                    alias = spec.child_by_field_name("alias")
                    name = spec.child_by_field_name("name")
                    if alias is not None and name is not None and ts_parser._text(alias, src) == "default":
                        return name, spec.start_point[0] + 1
    return None, 0


def _resolve_handler_container(
    val: Node,
    root: Node,
    src: bytes,
    ts_parser: TypeScriptParser,
    depth: int = 0,
) -> Node:
    """Unwrap TS type wrappers, local consts, and wrapper calls to a Worker object/class node."""
    if depth > 4:
        return val
    cur = ts_parser._strip_type_wrapper(val)
    if cur.type in ("object", "class_declaration", "class", "abstract_class_declaration"):
        return cur
    if cur.type == "call_expression":
        args = cur.child_by_field_name("arguments")
        for cand in reversed(args.named_children if args else []):
            resolved = _resolve_handler_container(cand, root, src, ts_parser, depth + 1)
            if resolved.type in ("object", "class_declaration", "class", "abstract_class_declaration"):
                return resolved
        return cur
    if cur.type == "identifier":
        resolved_const = ts_parser._resolve_local_const(root, ts_parser._text(cur, src), src)
        if resolved_const is not None:
            resolved = _resolve_handler_container(resolved_const, root, src, ts_parser, depth + 1)
            if resolved.type in ("object", "class_declaration", "class", "abstract_class_declaration"):
                return resolved
    return cur


def _member_line(obj: Node, kind: str, src: bytes, ts_parser: TypeScriptParser) -> int:
    for member in obj.named_children:
        if member.type == "pair":
            k = member.child_by_field_name("key")
            if k is not None and ts_parser._object_key_text(k, src) == kind:
                return member.start_point[0] + 1
        elif member.type == "method_definition":
            name = member.child_by_field_name("name")
            if name is not None and ts_parser._text(name, src) == kind:
                return member.start_point[0] + 1
        elif member.type == "shorthand_property_identifier" and ts_parser._text(member, src) == kind:
            return member.start_point[0] + 1
    return obj.start_point[0] + 1


def _collect_existing_func_spans(root: Node, parsed: ParsedFile) -> list[tuple[int, int]]:
    """Approximate byte spans for already-parsed functions in *parsed* by matching line spans."""
    target_lines: set[tuple[int, int]] = {(f.start_line, f.end_line) for f in parsed.functions}
    for cls in parsed.classes:
        for m in cls.methods:
            target_lines.add((m.start_line, m.end_line))
    spans: list[tuple[int, int]] = []
    stack: list[Node] = [root]
    while stack:
        cur = stack.pop()
        if cur.type in (
            "function_declaration",
            "generator_function_declaration",
            "lexical_declaration",
            "method_definition",
            "arrow_function",
            "function_expression",
            "function",
        ):
            span = (cur.start_point[0] + 1, cur.end_point[0] + 1)
            if span in target_lines:
                spans.append((cur.start_byte, cur.end_byte))
        children = cur.children
        if children:
            stack.extend(reversed(children))
    return spans


def extract_worker_main_handlers(
    file_path: str,
    content: str,
    parsed: ParsedFile,
) -> list[ParsedWorkerHandler]:
    """Extract Worker entry handlers from a wrangler ``main`` file and enrich *parsed* in place.

    Synthesizes real ``ParsedFunction`` entries for inline handlers (``scheduled``, ``queue``,
    ``email``, ``tail``, and non-delegated inline ``fetch``), promotes locally defined named
    handlers and ``WorkerEntrypoint`` methods to ``is_entry_point=True``, and deduplicates
    ``parsed.binding_uses`` so synthesized handler functions own their own ``USES_BINDING`` edges.
    """
    if parsed.is_test_file:
        return []

    from gristle.parsers.typescript import TypeScriptParser

    ts_parser = TypeScriptParser()
    root, src = _parse_tree(file_path, content)
    ts_parser._dispatch_tables = ts_parser._collect_dispatch_tables(root, src)
    ts_parser._collect_string_bindings(root, src)

    default_node, default_line = _find_default_export_node(root, src, ts_parser)
    if default_node is None:
        return []

    router_names: set[str] = set(ts_parser._detect_router_variables(root, src))
    router_names.update(parsed.router_exports.values())
    for route in parsed.routes:
        if route.router:
            router_names.add(route.router)

    local_funcs_by_name: dict[str, ParsedFunction] = {f.name: f for f in parsed.functions}
    local_classes_by_name = {c.name: c for c in parsed.classes}
    existing_qnames: set[str] = {f.qualified_name for f in parsed.functions}
    for cls in parsed.classes:
        for m in cls.methods:
            existing_qnames.add(m.qualified_name)

    container = _resolve_handler_container(default_node, root, src, ts_parser)
    handlers: list[ParsedWorkerHandler] = []
    synthesized_spans: list[tuple[int, int]] = []

    if container.type == "object":
        for kind in WORKER_HANDLER_KINDS:
            member = ts_parser._object_pair_value(container, kind, src)
            if member is None:
                continue
            line = _member_line(container, kind, src, ts_parser)
            inline_node, named_ref = ts_parser._unwrap_handler(member, src)

            if inline_node is not None:
                # Reuse an already-synthesized serverless route handler for the exact same `fetch` node.
                reused: ParsedFunction | None = None
                if kind == "fetch":
                    istart = inline_node.start_point[0] + 1
                    iend = inline_node.end_point[0] + 1
                    for f in parsed.functions:
                        if f.start_line == istart and f.end_line == iend:
                            reused = f
                            break

                if reused is not None:
                    reused.is_entry_point = True
                    if not reused.entry_point_reason or reused.entry_point_reason == "route_handler":
                        reused.entry_point_reason = "worker_fetch"
                    target_fn = reused
                else:
                    synth_name = kind if f"{file_path}::{kind}" not in existing_qnames else f"default.{kind}"
                    target_fn = ts_parser._synthesize_worker_handler_function(
                        inline_node, src, kind, file_path, name_override=synth_name
                    )
                    parsed.functions.append(target_fn)
                    existing_qnames.add(target_fn.qualified_name)
                    synthesized_spans.append((inline_node.start_byte, inline_node.end_byte))

                handlers.append(
                    ParsedWorkerHandler(
                        kind=kind,
                        handler_name=target_fn.name,
                        handler_style="inline",
                        file_path=file_path,
                        line=line,
                        target_qualified_name=target_fn.qualified_name,
                        has_error_handling=target_fn.has_error_handling,
                        swallows_errors=target_fn.swallows_errors,
                        uses_wait_until=target_fn.uses_wait_until,
                    )
                )
            elif named_ref is not None:
                base_ref = named_ref.split(".", 1)[0]
                is_router_fetch = kind == "fetch" and (
                    named_ref.endswith(".fetch") or base_ref.lower() in router_names or base_ref in router_names
                )
                if is_router_fetch:
                    handlers.append(
                        ParsedWorkerHandler(
                            kind="fetch",
                            handler_name=named_ref,
                            handler_style="router_delegate",
                            file_path=file_path,
                            line=line,
                        )
                    )
                elif named_ref in local_funcs_by_name:
                    fn = local_funcs_by_name[named_ref]
                    fn.is_entry_point = True
                    if not fn.entry_point_reason:
                        fn.entry_point_reason = f"worker_{kind}"
                    handlers.append(
                        ParsedWorkerHandler(
                            kind=kind,
                            handler_name=named_ref,
                            handler_style="named_ref",
                            file_path=file_path,
                            line=line,
                            target_qualified_name=fn.qualified_name,
                            target_ref_name=named_ref,
                            has_error_handling=fn.has_error_handling,
                            swallows_errors=fn.swallows_errors,
                            uses_wait_until=fn.uses_wait_until,
                        )
                    )
                else:
                    # Imported function or member ref: resolve cross-file in WranglerExtractor.
                    handlers.append(
                        ParsedWorkerHandler(
                            kind=kind,
                            handler_name=named_ref,
                            handler_style="named_ref",
                            file_path=file_path,
                            line=line,
                            target_ref_name=named_ref,
                        )
                    )

    elif container.type in ("class_declaration", "class", "abstract_class_declaration"):
        name_node = container.child_by_field_name("name")
        cls_name = ts_parser._text(name_node, src).strip() if name_node else ""
        body = container.child_by_field_name("body")

        if cls_name and cls_name in local_classes_by_name:
            parsed_cls = local_classes_by_name[cls_name]
            methods_by_name = {m.name: m for m in parsed_cls.methods}
            for kind in WORKER_HANDLER_KINDS:
                method = methods_by_name.get(kind)
                if method is None:
                    continue
                method.is_entry_point = True
                if not method.entry_point_reason:
                    method.entry_point_reason = f"worker_{kind}"
                handlers.append(
                    ParsedWorkerHandler(
                        kind=kind,
                        handler_name=f"{cls_name}.{kind}",
                        handler_style="class_method",
                        file_path=file_path,
                        line=method.start_line,
                        target_qualified_name=method.qualified_name,
                        has_error_handling=method.has_error_handling,
                        swallows_errors=method.swallows_errors,
                        uses_wait_until=method.uses_wait_until,
                    )
                )
        elif body is not None:
            # Anonymous `export default class extends WorkerEntrypoint<Env> { ... }`.
            for child in body.named_children:
                if child.type != "method_definition":
                    continue
                mname_node = child.child_by_field_name("name")
                if mname_node is None:
                    continue
                mname = ts_parser._text(mname_node, src).strip()
                if mname not in WORKER_HANDLER_KINDS:
                    continue
                synth_name = f"default.{mname}"
                synth = ts_parser._synthesize_worker_handler_function(
                    child, src, mname, file_path, name_override=synth_name
                )
                parsed.functions.append(synth)
                existing_qnames.add(synth.qualified_name)
                synthesized_spans.append((child.start_byte, child.end_byte))
                handlers.append(
                    ParsedWorkerHandler(
                        kind=mname,
                        handler_name=synth.name,
                        handler_style="class_method",
                        file_path=file_path,
                        line=synth.start_line,
                        target_qualified_name=synth.qualified_name,
                        has_error_handling=synth.has_error_handling,
                        swallows_errors=synth.swallows_errors,
                        uses_wait_until=synth.uses_wait_until,
                    )
                )

    else:
        # Bare router default export: `export default app` (e.g. `const app = new Hono()`).
        unwrapped = ts_parser._strip_type_wrapper(default_node)
        if unwrapped.type == "identifier":
            ident = ts_parser._text(unwrapped, src).strip()
            imported_ident = any(
                ident in imp.imported_names or ident in imp.aliases.values()
                for imp in parsed.imports
                if not imp.is_type_only
            )
            if (
                ident
                and (
                    ident.lower() in router_names
                    or ident in router_names
                    or parsed.router_exports.get("default")
                    or parsed.routes
                    or parsed.router_mounts
                    or imported_ident
                )
                and ident not in local_funcs_by_name
            ):
                handlers.append(
                    ParsedWorkerHandler(
                        kind="fetch",
                        handler_name=ident,
                        handler_style="router_delegate",
                        file_path=file_path,
                        line=default_line,
                    )
                )

    if synthesized_spans:
        all_spans = _collect_existing_func_spans(root, parsed) + synthesized_spans
        parsed.binding_uses = ts_parser._extract_orphan_binding_uses(root, src, all_spans)

    parsed.worker_handlers = handlers
    return handlers


def _resolve_relative_module(from_file: str, module_path: str, available_paths: set[str]) -> str | None:
    if not module_path.startswith("."):
        return None
    norm_from = normalize_path(from_file)
    base_dir = norm_from.rsplit("/", 1)[0] if "/" in norm_from else ""
    joined = posixpath.normpath(f"{base_dir}/{module_path}" if base_dir else module_path).lstrip("/")
    return resolve_main_file(joined, available_paths)


def _resolve_imported_function(
    pf: ParsedFile,
    ref_name: str,
    parsed_by_path: dict[str, ParsedFile],
    available_paths: set[str],
    depth: int = 0,
) -> ParsedFunction | None:
    """Resolve a named handler reference (e.g. ``handleQueue`` or ``cron.handleScheduled``) via imports."""
    if not ref_name or depth > 3:
        return None

    parts = ref_name.split(".", 1)
    root_name = parts[0]
    member_name = parts[1] if len(parts) == 2 else None

    for imp in pf.imports:
        if imp.is_type_only or not imp.is_relative:
            continue
        target_path = _resolve_relative_module(pf.path, imp.module_path, available_paths)
        if not target_path:
            continue
        target_pf = parsed_by_path.get(target_path)
        if target_pf is None:
            continue

        # Namespace import: `import * as cron from './cron.js'` -> `cron.handleScheduled`
        if member_name and imp.aliases.get("*") == root_name:
            found = _find_exported_function(target_pf, member_name, parsed_by_path, available_paths, depth + 1)
            if found is not None:
                return found
            continue

        # Named or aliased import: `import { run as handleCron } from './cron.js'`
        if not member_name:
            for orig in imp.imported_names:
                local_alias = imp.aliases.get(orig, orig)
                if local_alias == root_name:
                    lookup_name = orig
                    found = _find_exported_function(target_pf, lookup_name, parsed_by_path, available_paths, depth + 1)
                    if found is not None:
                        return found
                    # Default import (`import handleQueue from './queue.js'`): fallback to single exported fn
                    exported_fns = [f for f in target_pf.functions if f.is_exported]
                    if len(exported_fns) == 1:
                        return exported_fns[0]
    return None


def _find_exported_function(
    pf: ParsedFile,
    name: str,
    parsed_by_path: dict[str, ParsedFile],
    available_paths: set[str],
    depth: int,
) -> ParsedFunction | None:
    for fn in pf.functions:
        if fn.name == name:
            return fn
    # Follow barrel re-exports (`export { name } from './x'` or `export * from './x'`).
    if depth >= 3:
        return None
    for imp in pf.imports:
        if not imp.is_reexport or not imp.is_relative:
            continue
        target_path = _resolve_relative_module(pf.path, imp.module_path, available_paths)
        if not target_path:
            continue
        target_pf = parsed_by_path.get(target_path)
        if target_pf is None:
            continue
        if imp.is_wildcard:
            found = _find_exported_function(target_pf, name, parsed_by_path, available_paths, depth + 1)
            if found is not None:
                return found
        else:
            for orig in imp.imported_names:
                exported_as = imp.aliases.get(orig, orig)
                if exported_as == name:
                    found = _find_exported_function(target_pf, orig, parsed_by_path, available_paths, depth + 1)
                    if found is not None:
                        return found
    return None


def reconcile_worker_entry_points(
    configs: list[ParsedWorkerConfig],
    parsed_files: list[ParsedFile],
) -> list[ReconciledWorkerEntryPoints]:
    """Reconcile every ``WorkerConfig`` with its resolved ``main`` file and exported handlers."""
    if not configs:
        return []

    parsed_by_path = {normalize_path(pf.path): pf for pf in parsed_files if not pf.is_test_file}
    available_paths = set(parsed_by_path.keys())

    results: list[ReconciledWorkerEntryPoints] = []
    for cfg in configs:
        wc_id = f"worker_config::{cfg.file_path}"
        if cfg.parse_error or not cfg.main_path:
            results.append(ReconciledWorkerEntryPoints(worker_config_id=wc_id))
            continue

        resolved_main = resolve_main_file(cfg.main_path, available_paths)
        if not resolved_main:
            results.append(ReconciledWorkerEntryPoints(worker_config_id=wc_id))
            continue

        main_pf = parsed_by_path[resolved_main]
        entry_points: list[ReconciledEntryPoint] = []
        promoted: list[tuple[str, str]] = []
        seen_ids: set[str] = set()

        for h in main_pf.worker_handlers:
            target_qname = h.target_qualified_name
            has_err = h.has_error_handling
            swallows = h.swallows_errors
            wait_until = h.uses_wait_until

            if not target_qname and h.handler_style == "named_ref" and h.target_ref_name:
                resolved_fn = _resolve_imported_function(main_pf, h.target_ref_name, parsed_by_path, available_paths)
                if resolved_fn is not None:
                    target_qname = resolved_fn.qualified_name
                    has_err = resolved_fn.has_error_handling
                    swallows = resolved_fn.swallows_errors
                    wait_until = resolved_fn.uses_wait_until
                    promoted.append((f"func::{resolved_fn.qualified_name}", f"worker_{h.kind}"))

            ep_id = f"worker_entry::{cfg.file_path}::{h.kind}"
            if ep_id in seen_ids:
                ep_id = f"worker_entry::{cfg.file_path}::{h.kind}::{h.handler_name}"
            seen_ids.add(ep_id)

            entry_points.append(
                ReconciledEntryPoint(
                    id=ep_id,
                    kind=h.kind,
                    scope=cfg.scope,
                    config_file_path=cfg.file_path,
                    file_path=main_pf.path,
                    handler_name=h.handler_name,
                    handler_style=h.handler_style,
                    line=h.line,
                    target_function_id=f"func::{target_qname}" if target_qname else "",
                    crons=list(cfg.crons) if h.kind == "scheduled" else [],
                    queues=list(cfg.queue_consumers) if h.kind == "queue" else [],
                    has_error_handling=has_err,
                    swallows_errors=swallows,
                    uses_wait_until=wait_until,
                )
            )

        results.append(
            ReconciledWorkerEntryPoints(
                worker_config_id=wc_id,
                main_file_path=main_pf.path,
                entry_points=entry_points,
                promoted_functions=promoted,
            )
        )

    return results
