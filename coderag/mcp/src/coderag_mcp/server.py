"""
MCP server for LightRAG integration — curated tools for AI agent codebase exploration.

This module is the composition and entry-point layer: focused submodules
(`runtime`, `workspace`, `util`, `freshness`, `query_ranking`, `notes`,
`callgraph`, `query_tools`) hold the shared helpers and query tools, and this
module re-exports them so existing imports from `coderag_mcp.server` keep
working. Importing them here also runs their `@mcp_server.tool` decorators
against the shared FastMCP instance. The remaining graph-walk tools are
defined in this file.

The `query` tool (LLM-backed natural-language answer) is kept as a Python function
but is NOT registered with FastMCP — it is reserved for the `coderag` CLI.
All other tools are deterministic (graph walks or LLM-free embedding-based
/query/data search) and stay exposed to AI agents. Tool count is logged at
startup from `mcp_server.list_tools()`.
"""

import asyncio
import json
import os
import time
from typing import Any

from dotenv import load_dotenv

from mcp.server.fastmcp import Context

from .client import LightRAGError
from .pagination import MAX_PER_PAGE, normalize_page_args, paginate
from .runtime import (
    _client_for,
    _get_lightrag_client,
    _get_lightrag_url,
    _session_key,
    _session_workspace,
    _session_workspaces,
    logger,
    mcp_server,
)
from .workspace import (
    _norm_path,
    _read_registry,
    _register_workspace,
    _registry_file,
    _resolve_source_root,
    _workspace_root,
)
from .util import (
    _entry_timestamp,
    _error,
    _node_name,
    _read_source_lines,
    _resolve_cutoff,
    _serialize,
)
from .freshness import (
    _EXPORTS_MTIME_RE,
    _FRESHNESS_CACHE_TTL,
    _GRAPH_CACHE_TTL,
    _PROJECT_MARKER_FILES,
    _PROJECT_SCAN_SKIP_DIRS,
    _SKIP_DIRS,
    _SKIP_EXCERPT_TYPES,
    _SOURCE_EXTS,
    _cached_graph,
    _collect_source_files,
    _discover_project_roots,
    _enrich_query_entities,
    _freshness_cache,
    _graph_cache,
    _index_freshness,
    _is_project_root,
    _read_file_lines_cached,
    _stale_warning,
)
from .query_ranking import (
    _CAMEL_BOUNDARY_RE,
    _CAMEL_SPLIT_RE,
    _GENERIC_ENTITY_NAMES,
    _LEXICAL_MAX_ADDED,
    _LEXICAL_STRONG_THRESHOLD,
    _LEXICAL_WEIGHT,
    _LEXICAL_WEIGHT_EXACT,
    _QUERY_STOPWORDS,
    _QUERY_TOKEN_RE,
    _SYNTHETIC_ENTITY_TYPES,
    _SYNTHETIC_PENALTY,
    _apply_entity_filters,
    _bare_entity_name,
    _entity_names,
    _entity_props,
    _entity_type_upper,
    _filter_values,
    _identifier_parts,
    _is_exact_identifier_query,
    _lexical_score,
    _node_candidate_entity,
    _passes_filters,
    _query_terms,
    _rank_and_filter_entities,
)
from .notes import (
    _extract_iso_timestamp,
    _handle_add_note,
    _list_notes_for_node,
)
from .callgraph import (
    _CALLER_INTENT_RE,
    _CALLERS_NONE_NOTE,
    _CALLERS_NOT_FOUND_NOTE,
    _TRACE_DIRECTIONS,
    _caller_graph_edges,
    _caller_graph_nodes,
    _collect_callers,
    _is_call_edge,
    _node_lookup_keys,
    _parse_caller_query,
    _query_callers,
    _resolve_caller_target,
    _trace_edge_matches,
    _trace_entity,
    _trace_node_key,
    trace_calls,
)
from .query_tools import query_data


@mcp_server.tool(name="set_workspace")
async def set_workspace(workspace: str, ctx: Context) -> dict:
    """Switch this session's graph workspace. The workspace is sent as a header on every LightRAG request and does not affect other sessions. See `coderag --agent-help`."""
    workspace = workspace.strip()
    if not workspace:
        return _error("set_workspace", ValueError("workspace must not be empty"))
    _session_workspaces[_session_key(ctx)] = workspace
    return {"workspace": workspace, "session": _session_key(ctx)}


@mcp_server.tool(name="init_workspace")
async def init_workspace(workspace: str, path: str, ctx: Context) -> dict:
    """Register a workspace→source-root mapping and switch this session to it. Does not change any global focus. See `coderag --agent-help`."""
    workspace = workspace.strip()
    if not workspace:
        return _error("init_workspace", ValueError("workspace must not be empty"))
    try:
        root = _register_workspace(workspace, path)
    except (OSError, ValueError) as exc:
        return _error("init_workspace", exc)
    _session_workspaces[_session_key(ctx)] = workspace
    return {
        "workspace": workspace,
        "source_root": root,
        "session": _session_key(ctx),
    }


# @mcp_server.tool()  # CLI-only: not registered with FastMCP.
async def query(
    query: str,
    mode: str = "hybrid",
    only_need_context: bool = False,
) -> dict:
    raise NotImplementedError(
        "The 'query' natural-language tool is not exposed via MCP. "
        "Use the `coderag` CLI directly."
    )


# @mcp_server.tool()  # Dropped from MCP: redundant with query_codebase.
async def get_related_files(
    query: str,
    mode: str = "hybrid",
    limit: int = 10,
) -> dict:
    raise NotImplementedError(
        "The 'get_related_files' tool was dropped from MCP. "
        "Use query_codebase and read its 'references' field, or a direct file tool."
    )


@mcp_server.tool(name="file_dependencies")
async def get_file_dependencies(
    ctx: Context, file_path: str, page: int = 1, per_page: int = 100
) -> dict:
    """Files that depend on or are depended on by a given file, e.g. "src/Services/OrderService.cs". Includes `freshness` (files not yet indexed / modified since indexing, scan state); when the file is missing and the index is stale, a `warning` and `pending_matching_files` are included. See `coderag --agent-help`.

    Args:
        file_path: Source file path to query.
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.get_file_dependencies(file_path)
    except LightRAGError as e:
        return _error("get_file_dependencies", e)
    except Exception as e:
        return _error("get_file_dependencies", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_file_dependencies", exc)

    data["references"] = data["references"][(page - 1) * per_page : page * per_page]
    data["dependents"] = data["dependents"][(page - 1) * per_page : page * per_page]
    page_items, meta = paginate(data["entities"], page, per_page)
    data["entities"] = page_items
    data["pagination"] = meta
    fresh = await _index_freshness(client, _session_workspace(ctx))
    data["freshness"] = fresh
    if data.get("not_found") and (
        fresh.get("stale") or fresh.get("rescan_in_progress")
    ):
        base = os.path.basename(file_path).lower()
        pending = list(fresh.get("unindexed_files") or []) + list(
            fresh.get("modified_files") or []
        )
        matches = [
            p
            for p in pending
            if base and (p.lower().endswith(base) or base in p.lower())
        ]
        data["pending_matching_files"] = matches
        if matches:
            data["warning"] = (
                "File may not be indexed yet; pending file(s) match: "
                f"{', '.join(matches[:8])}. " + _stale_warning(fresh)
            )
        else:
            data["warning"] = _stale_warning(fresh)
    return data


@mcp_server.tool(name="detect_circular_dependencies")
async def file_dependency_cycles(
    ctx: Context, page: int = 1, per_page: int = 100
) -> dict:
    """Detect circular dependencies in the codebase. See `coderag --agent-help`.

    Args:
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.file_dependency_cycles()
    except LightRAGError as e:
        return _error("file_dependency_cycles", e)
    except Exception as e:
        return _error("file_dependency_cycles", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("file_dependency_cycles", exc)

    count = data["count"]
    page_items, meta = paginate(data["cycles"], page, per_page)
    data["cycles"] = page_items
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def get_file_stats() -> dict:
    """Not exposed as MCP tool. A dedicated `dead_code` tool is planned; see TASK_dead_code_identifier.md."""
    raise NotImplementedError(
        "get_file_stats is not exposed. A dead_code tool is planned for the future."
    )


@mcp_server.tool(name="exists_in_codebase")
async def check_entity_exists(ctx: Context, entity_name: str) -> dict:
    """True if a class, method, interface, property, namespace, or enum is in the codebase by qualified name (e.g. "MyApp.OrderService.PlaceOrder"), or module-qualified name for languages whose analyser emits unqualified members (e.g. "puppet.walkPose" for `walkPose` in `puppet.zig`). Includes `freshness`; adds a `warning` when the entity is missing and the index is stale or a rescan is in progress. See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        result = await client.check_entity_exists(entity_name)
        data = _serialize(result)
        fresh = await _index_freshness(client, _session_workspace(ctx))
        data["freshness"] = fresh
        if not data.get("exists") and (
            fresh.get("stale") or fresh.get("rescan_in_progress")
        ):
            data["warning"] = _stale_warning(fresh)
        return data
    except LightRAGError as e:
        return _error("check_entity_exists", e)
    except Exception as e:
        return _error("check_entity_exists", e)


@mcp_server.tool(name="codebase_overview")
async def get_knowledge_graph(
    ctx: Context,
    max_depth: int = 1,
    view: str = "summary",
    limit: int = 200,
    offset: int = 0,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Overview of the codebase graph. `view="summary"` (default) always reports full-graph counts (total nodes/edges, nodes by type, edges by keyword, files indexed) plus `freshness` (files not yet indexed / modified since indexing and scan state) — start here to size up the codebase. `view="graph"` returns one page of nodes+edges. `max_depth` only affects `view="graph"` (1=top-level types, 2=+members, 3=all); summary always counts the full graph. See `coderag --agent-help`.

    `page`/`per_page` (1-based, default 100) provide uniform pagination.
    Legacy `limit`/`offset` are still accepted: if either differs from its
    default (limit!=200 or offset!=0) the legacy args are authoritative and
    override page/per_page; otherwise offset/limit are derived from page/per_page.
    Summary view has no items to slice; pagination metadata is still reported.
    """
    # Output guard: the full unpaginated dump exceeded 227 KB on a mid-size
    # monorepo and burned agent context; summary-first + pagination keeps
    # responses proportional to what was asked.
    view_norm = (view or "summary").lower()
    if view_norm not in ("summary", "graph"):
        return _error(
            "get_knowledge_graph",
            ValueError(f"Invalid view '{view}'. Must be 'summary' or 'graph'"),
        )
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_knowledge_graph", exc)
    depth = max(1, min(max_depth, 3))

    # Resolve effective legacy limit/offset.
    explicit_legacy = limit != 200 or offset != 0
    if explicit_legacy:
        per_page = min(limit, MAX_PER_PAGE)
        page = max(1, offset // limit + 1) if limit >= 1 else 1
    else:
        offset = (page - 1) * per_page
        limit = per_page

    limit = max(1, min(limit, 1000))
    offset = max(0, offset)

    client = _client_for(ctx)
    try:
        if view_norm == "summary":
            # Summary is a coverage view: always count the full graph, not the
            # depth-filtered slice (which hides functions/fields/relations).
            full = await client.get_knowledge_graph(max_depth=3)
            summary = client.summarize_graph(full, max_depth=3)
            data = _serialize(summary)
            _, meta = paginate(range(data["total_nodes"]), page, per_page)
            data["pagination"] = meta
            data["freshness"] = await _index_freshness(
                client, _session_workspace(ctx), graph=full
            )
            return data
        graph = await client.get_knowledge_graph(max_depth=depth)
        result = client.paginate_graph(
            graph, max_depth=depth, offset=offset, limit=limit
        )
        data = _serialize(result)
        _, meta = paginate(range(data["total_nodes"]), page, per_page)
        data["pagination"] = meta
        return data
    except LightRAGError as e:
        return _error("get_knowledge_graph", e)
    except Exception as e:
        return _error("get_knowledge_graph", e)


# @mcp_server.tool()
async def get_graph_labels(
    node: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Not exposed as MCP tool. Entity/relation type info is available via `get_nodes` and `node_details(view='neighbors'|'relations')`."""
    raise NotImplementedError(
        "codebase_types is not exposed. Use get_nodes(entity_type='class') for a list of "
        "entities of a given type, or node_details(view='neighbors'|'relations') "
        "for type information about a specific node's connections."
    )


@mcp_server.tool(name="attach_note_to_node")
async def add_note_to_entity(ctx: Context, entity_name: str, note_text: str) -> dict:
    """Attach a free-text note to a node to record guidance, observations, or context for future agents. See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        result = await _handle_add_note(client, entity_name, note_text)
        return _serialize(result)
    except LightRAGError as e:
        return _error("add_note_to_entity", e)
    except Exception as e:
        return _error("add_note_to_entity", e)


@mcp_server.tool(name="get_notes")
async def get_notes_for_node(ctx: Context, node_name: str) -> dict:
    """Return all notes attached to a node (most recent first). See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        notes = await _list_notes_for_node(client, node_name)
        return {"node": node_name, "notes": notes, "total": len(notes)}
    except LightRAGError as e:
        return _error("get_notes", e)
    except Exception as e:
        return _error("get_notes", e)


# Thin aliases with agent-friendly names; they call the same handlers.
@mcp_server.tool(name="add_note")
async def add_note_alias(ctx: Context, entity_name: str, note_text: str) -> dict:
    """Alias of attach_note_to_node. See `coderag --agent-help`."""
    return await add_note_to_entity(ctx, entity_name, note_text)


@mcp_server.tool(name="list_notes")
async def list_notes_alias(ctx: Context, entity_name: str) -> dict:
    """Alias of get_notes. See `coderag --agent-help`."""
    return await get_notes_for_node(ctx, entity_name)


@mcp_server.tool(name="index_coverage")
async def index_coverage(ctx: Context) -> dict:
    """Disclose what the indexer did and did NOT index: per-project file counts, skipped files with reasons, and scan timestamps — so silent coverage gaps become visible. Also reports `freshness`: files not yet indexed or modified since indexing, plus whether a scan/refresh is currently in progress. Requires a scan with COVERAGE reporting (coderag >= current). See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        graph = await client.get_knowledge_graph(label="*")
    except LightRAGError as e:
        return _error("index_coverage", e)
    except Exception as e:
        return _error("index_coverage", e)

    projects: list[dict[str, Any]] = []
    for node in graph.nodes:
        props = node.get("properties") or {}
        if (props.get("entity_type") or "").upper() != "COVERAGE":
            continue
        raw = props.get("description") or ""
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"project": _node_name(node), "parse_error": raw[:200]}
        # Surface the scan timestamp in readable form alongside the raw
        # epoch value so freshness is obvious without a conversion.
        if isinstance(payload, dict) and payload.get("scanned_at"):
            try:
                payload["scanned_at_utc"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(payload["scanned_at"]))
                )
            except (TypeError, ValueError, OSError):
                pass
        projects.append(payload)
    projects.sort(key=lambda p: str(p.get("project", "")))
    total_skipped = sum(len(p.get("skipped") or []) for p in projects)
    return {
        "projects": projects,
        "project_count": len(projects),
        "total_files_skipped": total_skipped,
        "freshness": await _index_freshness(client, _session_workspace(ctx)),
        "hint": (
            "No COVERAGE records found means the last scan predates coverage "
            "reporting — re-run 'coderag scan' to populate."
            if not projects
            else "Files listed under 'skipped' are NOT in the graph; "
            "'scanned_at_utc' is when the last scan that produced these "
            "records ran."
        ),
    }


@mcp_server.tool(name="what_changed")
async def what_changed(
    ctx: Context,
    hours: float = 24.0,
    since: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """List recent index changes (added/removed/updated symbols per file) from CHANGELOG records written by watch-mode re-scans. `hours` windows back from now; `since` (ISO like 2026-08-23T10:00:00Z or epoch seconds) overrides `hours` when given. See `coderag --agent-help`.

    Args:
        hours: Hours back from now (default 24).
        since: ISO timestamp or epoch seconds to override `hours`.
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        graph = await client.get_knowledge_graph(label="*")
    except LightRAGError as e:
        return _error("what_changed", e)
    except Exception as e:
        return _error("what_changed", e)

    cutoff = _resolve_cutoff(hours=hours, since=since)
    changes: list[dict[str, Any]] = []
    for node in graph.nodes:
        props = node.get("properties") or {}
        if (props.get("entity_type") or "").upper() != "CHANGELOG":
            continue
        entry_ts = _entry_timestamp(props.get("description") or "")
        if cutoff is not None and entry_ts is not None and entry_ts < cutoff:
            continue
        fp = node.get("file_path") or props.get("file_path", "")
        try:
            payload = json.loads(props.get("description") or "{}")
        except json.JSONDecodeError:
            payload = {"parse_error": (props.get("description") or "")[:200]}
        changes.append(
            {"file_path": fp, "changed_at": payload.get("changed_at"), **payload}
        )
    changes.sort(key=lambda c: str(c.get("changed_at") or ""), reverse=True)
    total = len(changes)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("what_changed", exc)

    page_items, meta = paginate(changes, page, per_page)
    return {
        "changes": page_items,
        "total": total,
        "cutoff": since if since else (f"now-{hours}h" if cutoff else None),
        "hint": (
            "No CHANGELOG records yet — they are written by watch-mode "
            "(coderag mcp) re-scans after this feature shipped."
            if not changes
            else ""
        ),
        "pagination": meta,
    }


@mcp_server.tool(name="get_source")
async def get_source(
    ctx: Context,
    entity_name: str = "",
    file_path: str = "",
    start_line: int = 0,
    end_line: int = 0,
    max_lines: int = 120,
) -> dict:
    """Read exact source lines for an entity using its indexed span — turns a graph hit into a surgical read without leaving coderag. `entity_name` resolves exactly first, then by unique qualified suffix or module-qualified name (e.g. "puppet.walkPose", "camp_view.Bunny.playback"). The source root follows this session's workspace; SOURCE_ROOT is a fallback. See `coderag --agent-help`."""
    root = _resolve_source_root(_session_workspace(ctx))
    if not root:
        return _error(
            "get_source",
            RuntimeError(
                f"No source root available for workspace "
                f"'{_session_workspace(ctx)}'. Register it with "
                "init_workspace(workspace, path) or set SOURCE_ROOT."
            ),
        )
    client = _client_for(ctx)
    try:
        # Resolve the entity's file (and any missing span) whenever the caller
        # didn't supply a complete file_path + line range. Passing entity_name
        # together with start_line/end_line used to skip the lookup and fail
        # with "No file_path available".
        if entity_name and (not file_path or not (start_line and end_line)):
            graph = await client.get_knowledge_graph(label="*")
            node = client.find_entity(graph, entity_name)
            if node is None:
                if not file_path:
                    return _error(
                        "get_source", LookupError(f"Entity '{entity_name}' not found")
                    )
            else:
                props = node.get("properties") or {}
                if not file_path:
                    file_path = (
                        node.get("file_path") or props.get("file_path") or file_path
                    )
                if not start_line:
                    start_line = int(props.get("start_line") or 0)
                if not end_line:
                    end_line = int(props.get("end_line") or 0)
    except LightRAGError as e:
        return _error("get_source", e)
    except Exception as e:
        return _error("get_source", e)

    if not file_path:
        return _error("get_source", ValueError("No file_path available"))

    try:
        snippet = _read_source_lines(root, file_path, start_line, end_line, max_lines)
    except (OSError, ValueError) as e:
        return _error("get_source", e)
    return {
        "file_path": file_path,
        "start_line": snippet["start"],
        "end_line": snippet["end"],
        "total_lines_in_file": snippet["total"],
        "truncated": snippet["truncated"],
        "content": snippet["content"],
    }


# @mcp_server.tool()
async def get_entity_neighbors(entity_name: str) -> dict:
    """Not exposed as MCP tool. 1-hop neighbors are available via `node_details(view="neighbors")`."""
    raise NotImplementedError(
        "node_neighbors is not exposed. Use node_details(entity_name, view='neighbors')."
    )


@mcp_server.tool(name="node_details")
async def get_node_details(
    ctx: Context,
    entity_name: str,
    view: str = "details",
    relation_type: str = "",
    depth: int = 2,
    limit: int = 50,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Unified node lookup with per-view response shapes: "details" (default; entity + incoming/outgoing relations, depth-filtered via structural keywords), "relations" (only edges touching the node, optional `relation_type` filter), "neighbors" (1-hop neighbor entities + connecting edges, capped by `limit`, totals + `truncated` flag included). Names resolve exactly first, then unique qualified suffix (e.g. "Snake.Tile" finds "Ns.Snake.Tile"), then unique module-qualified name (e.g. "puppet.walkPose" finds `walkPose` in `puppet.zig`). See `coderag --agent-help`.

    Pagination: ``page`` (1-based, default 1) and ``per_page`` (default 100,
    max 1000) apply to all list-valued keys.  The legacy ``limit`` parameter
    is authoritative when explicitly set (not the default 50): it overrides
    ``per_page``, forces page 1, and retains the old 200-item cap.  The
    ``pagination`` metadata describes the primary list chosen from
    ``neighbors``, ``relations``, ``incoming_relations``, ``outgoing_relations``.
    """
    # Validate pagination args; the legacy branch is handled after.
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_node_details", exc)

    # Resolve client-side limit.
    if limit != 50:
        # Explicit legacy cap — authoritative, overrides pagination.
        per_page = min(limit, MAX_PER_PAGE)
        page = 1
        client_limit = max(1, min(limit, 200))
    elif view == "neighbors":
        # Page 2+ needs enough data from the client to slice.
        client_limit = min(page * per_page, MAX_PER_PAGE)
    else:
        client_limit = per_page

    client = _client_for(ctx)
    try:
        result = await client.get_node_details(
            entity_name=entity_name,
            view=view,
            relation_type=relation_type,
            depth=depth,
            limit=client_limit,
        )
        data = _serialize(result)
    except LightRAGError as exc:
        return _error("get_node_details", exc)
    except Exception as exc:
        return _error("get_node_details", exc)

    # Paginate all list-valued keys present in the response.
    # Priority for primary list: neighbors > relations > incoming > outgoing.
    list_keys = ("neighbors", "relations", "incoming_relations", "outgoing_relations")

    # Capture the pre-pagination length of the primary list.
    primary_length = 0
    for key in list_keys:
        if key in data:
            primary_length = len(data[key])
            break

    for key in list_keys:
        if key in data and isinstance(data[key], list):
            data[key], _ = paginate(data[key], page, per_page)

    # Build pagination metadata from the primary list, preserving its
    # pre-pagination total length.
    primary = None
    for key in list_keys:
        if key in data:
            primary = data[key]
            break
    if primary is None:
        primary = []
    _, meta = paginate(primary, page, per_page)
    meta["total"] = primary_length
    meta["total_pages"] = max(1, (primary_length + per_page - 1) // per_page)
    meta["has_more"] = page < meta["total_pages"]
    meta["next_page"] = page + 1 if meta["has_more"] else None
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def list_entities_by_type(
    entity_type: str,
    node: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Not exposed as MCP tool. Superseded by `get_nodes` (filter by anything)."""
    raise NotImplementedError(
        "nodes_by_type is not exposed. Use get_nodes(entity_type='class', "
        "connected_to='Foo.Bar') instead — get_nodes combines type/name/file/connection filters."
    )


@mcp_server.tool(name="get_nodes")
async def get_nodes(
    ctx: Context,
    entity_type: str = "",
    name: str = "",
    file_path: str = "",
    connected_to: str = "",
    file_match: str = "auto",
    limit: int = 100,
    offset: int = 0,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Filter nodes by any combination of:
    `entity_type` (stored type name; omit to include all types — exact values depend on the analyser and a graph may span multiple languages),
    `name` (substring, or module-qualified name like `puppet.walkPose`),
    `file_path` (+ `file_match`: "auto" default = exact path or path-boundary suffix so "main.zig" matches "src/main.zig" but not "src/bake_main.zig"; "contains" for substring matching; "exact" for normalized full-path equality),
    `connected_to` (only nodes touching this one).
    Empty/omitted filters are no-ops; all filters AND-combine. Paginated via `limit`/`offset` (legacy) or `page`/`per_page` (1-based, default 100). If either legacy arg differs from its default (limit!=100 or offset!=0) it is authoritative and overrides page/per_page; otherwise offset/limit are derived from page/per_page. Entities include `start_line`/`end_line` source spans when known. See `coderag --agent-help`.
    """
    client = _client_for(ctx)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_nodes", exc)

    # Resolve effective legacy limit/offset.
    explicit_legacy = limit != 100 or offset != 0
    if explicit_legacy:
        per_page = min(limit, MAX_PER_PAGE)
        page = max(1, offset // limit + 1) if limit >= 1 else 1
    else:
        offset = (page - 1) * per_page
        limit = per_page

    result = await client.get_nodes(
        entity_type=entity_type,
        name=name,
        file_path=file_path,
        connected_to=connected_to,
        file_match=file_match,
        limit=limit,
        offset=offset,
    )
    data = _serialize(result)
    _, meta = paginate(range(data["total"]), page, per_page)
    data["pagination"] = meta
    return data


@mcp_server.tool(name="dead_code")
async def find_dead_code(
    ctx: Context,
    min_age_days: int = 0,
    entity_type: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Find symbols that are unreferenced and not exported from their file; useful for cleanup suggestions. `min_age_days` filters by file modification time (0 = all). `entity_type` restricts by the stored entity type (case-insensitive, omit for all types — exact values depend on the analyser). See `coderag --agent-help`.

    Args:
        min_age_days: File age filter (default 0 = all).
        entity_type: Entity type filter (default = all types).
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.find_dead_code(
            min_age_days=min_age_days,
            entity_type=entity_type,
        )
    except LightRAGError as e:
        return _error("find_dead_code", e)
    except Exception as e:
        return _error("find_dead_code", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("find_dead_code", exc)

    total = data["total"]
    page_items, meta = paginate(data["entities"], page, per_page)
    data["entities"] = page_items
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def get_entities_in_file(file_path: str) -> dict:
    """Not exposed as MCP tool. Superseded by `get_nodes(file_path=...)` which uses substring matching (more robust on Windows paths)."""
    raise NotImplementedError(
        "nodes_in_file is not exposed. Use get_nodes(file_path='OrderService.cs') instead."
    )


# @mcp_server.tool()
async def search_entities(
    pattern: str, entity_type: str = None, limit: int = 50
) -> dict:
    """Not exposed as MCP tool yet — usefulness is TBD (use query_codebase or get_nodes instead)."""
    raise NotImplementedError(
        "search_entities is not exposed as an MCP tool. "
        "Use query_codebase or nodes_by_type instead."
    )


# @mcp_server.tool()
async def get_relation_detail(entity_name: str, relation_type: str = "") -> dict:
    """Not exposed as MCP tool. Relations are available via `node_details(view="relations")`."""
    raise NotImplementedError(
        "node_relations is not exposed. Use node_details(entity_name, view='relations', "
        "relation_type='...') for relations involving a node."
    )


# @mcp_server.tool()
async def find_related_files(entity_or_file: str) -> dict:
    """Not exposed as MCP tool. Use `get_nodes(connected_to=...)` for entities touching X, then group by `file_path` to derive the related-files view."""
    raise NotImplementedError(
        "find_related_files is not exposed. Use get_nodes(connected_to='X') and group by "
        "file_path to find files related to X."
    )


# @mcp_server.tool()
async def get_interface_methods(interface_name: str) -> dict:
    """Not exposed as MCP tool. Interface method info is available via `node_details(view='details'|'neighbors')`."""
    raise NotImplementedError(
        "get_interface_methods is not exposed. Use node_details(view='details'|'neighbors') "
        "to inspect interface members and implementing classes."
    )


async def main() -> None:
    load_dotenv()
    tool_names = sorted(t.name for t in await mcp_server.list_tools())
    logger.info(
        f"Starting LightRAG MCP server ({len(tool_names)} tools), "
        f"LightRAG URL: {_get_lightrag_url()}"
    )
    logger.debug(f"Registered tools: {tool_names}")

    try:
        await mcp_server.run_stdio_async()
    except KeyboardInterrupt:
        logger.info("Server shutdown requested")
    finally:
        logger.info("LightRAG MCP server shut down")


if __name__ == "__main__":
    asyncio.run(main())
