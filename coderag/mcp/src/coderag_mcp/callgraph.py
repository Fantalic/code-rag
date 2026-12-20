"""Caller-intent queries and trace_calls traversal over graph call edges."""

import re
from typing import Any, Optional

from mcp.server.fastmcp import Context

from .client import LightRAGError
from .filegraph import edge_endpoints
from .freshness import (
    _cached_graph,
    _enrich_query_entities,
    _index_freshness,
    _stale_warning,
)
from .pagination import normalize_page_args, paginate
from .query_ranking import _filter_values, _passes_filters
from .runtime import _client_for, _session_workspace, mcp_server
from .util import _error, _node_name
from .workspace import _workspace_root

# --- Caller-intent fast path -------------------------------------------------
# "who calls X" / "callers of X" are answered directly from the graph's
# incoming `calls` edges instead of noisy vector search.

_CALLER_INTENT_RE = re.compile(
    r"^(?:who\s+calls?|callers?\s+(?:of|for)|find\s+callers?\s+(?:of|for)?|"
    r"who\s+references?)\s+([A-Za-z_][A-Za-z0-9_.:]*)",
    re.IGNORECASE,
)

_CALLERS_NOT_FOUND_NOTE = (
    "Entity '{target}' not found in the graph; the index may be stale "
    "(see freshness)."
)
_CALLERS_NONE_NOTE = (
    "No incoming 'calls' edges recorded for '{target}'. Zig call resolution "
    "is conservative (untyped/dynamic receivers are dropped); try "
    "file_dependencies or query_codebase with the file path."
)


def _parse_caller_query(query: str) -> str:
    """Return the target entity for a caller-intent query, else ""."""
    match = _CALLER_INTENT_RE.match((query or "").strip())
    if not match:
        return ""
    return match.group(1).rstrip("?.:,;")


def _caller_graph_nodes(graph: Any) -> list[dict[str, Any]]:
    nodes = getattr(graph, "nodes", None)
    if nodes is None and isinstance(graph, dict):
        nodes = graph.get("nodes")
    return [n for n in (nodes or []) if isinstance(n, dict)]


def _caller_graph_edges(graph: Any) -> list[dict[str, Any]]:
    edges = getattr(graph, "edges", None)
    if edges is None and isinstance(graph, dict):
        edges = graph.get("edges")
    return [e for e in (edges or []) if isinstance(e, dict)]


def _node_lookup_keys(node: dict[str, Any]) -> set[str]:
    """Every id/name key a graph node can be referenced by."""
    props = node.get("properties") or {}
    keys = {
        node.get("id"),
        node.get("name"),
        _node_name(node),
        props.get("entity_name"),
        props.get("entity_id"),
    }
    return {str(k) for k in keys if k}


def _resolve_caller_target(
    nodes: list[dict[str, Any]], target: str
) -> Optional[dict[str, Any]]:
    """Resolve an exact name/id, else a unique qualified-suffix match."""
    wanted = target.strip().lower()
    if not wanted:
        return None
    suffix = "." + wanted
    suffix_matches: list[dict[str, Any]] = []
    for node in nodes:
        keys = {k.lower() for k in _node_lookup_keys(node)}
        if wanted in keys:
            return node
        if any(k.endswith(suffix) for k in keys):
            suffix_matches.append(node)
    distinct: dict[tuple[str, str], dict[str, Any]] = {}
    for node in suffix_matches:
        distinct[(str(node.get("id") or ""), str(_node_name(node) or ""))] = node
    if len(distinct) == 1:
        return next(iter(distinct.values()))
    return None


def _is_call_edge(edge: dict[str, Any]) -> bool:
    props = edge.get("properties") or {}
    kw = str(props.get("keywords") or edge.get("keywords") or "").lower()
    desc = str(props.get("description") or edge.get("description") or "").lower()
    return "calls" in kw or " calls " in desc


def _collect_callers(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    target_node: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build caller entities + relationships from incoming `calls` edges."""
    target_keys = {k.lower() for k in _node_lookup_keys(target_node)}
    nodes_by_key: dict[str, dict[str, Any]] = {}
    for node in nodes:
        for key in _node_lookup_keys(node):
            nodes_by_key.setdefault(key.lower(), node)

    entities: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    seen_callers: set[str] = set()
    for edge in edges:
        if not _is_call_edge(edge):
            continue
        src, tgt = edge_endpoints(edge)
        if str(tgt).lower() not in target_keys:
            continue
        caller_id = str(src)
        if not caller_id:
            continue
        caller_node = nodes_by_key.get(caller_id.lower())
        props = (caller_node or {}).get("properties") or {}
        caller_name = str(
            (caller_node or {}).get("id")
            or _node_name(caller_node or {})
            or caller_id
        )
        edge_props = edge.get("properties") or {}
        if caller_name not in seen_callers:
            seen_callers.add(caller_name)
            entities.append(
                {
                    "entity_name": caller_name,
                    "entity_type": props.get("entity_type", ""),
                    "description": props.get("description", ""),
                    "source_id": props.get("source_id", ""),
                    "file_path": (
                        props.get("file_path")
                        or (caller_node or {}).get("file_path", "")
                    ),
                    "created_at": (
                        props.get("updated_at") or props.get("created_at") or ""
                    ),
                    "start_line": props.get("start_line", 0),
                    "end_line": props.get("end_line", 0),
                }
            )
        relationships.append(
            {
                "src_id": caller_id,
                "tgt_id": str(tgt),
                "description": edge_props.get("description")
                or edge.get("description", ""),
                "keywords": edge_props.get("keywords")
                or edge.get("keywords", ""),
                "weight": edge_props.get("weight", edge.get("weight", 0)),
                "source_id": edge_props.get("source_id")
                or edge.get("source_id", ""),
                "file_path": edge_props.get("file_path")
                or edge.get("file_path", ""),
            }
        )
    return entities, relationships


async def _query_callers(
    ctx: Context, client: Any, target: str, page: int, per_page: int
) -> dict:
    """Answer a caller-intent query from the graph's incoming `calls` edges."""
    page, per_page = normalize_page_args(page, per_page)
    ws = _session_workspace(ctx)
    graph = await _cached_graph(client, ws)
    root = _workspace_root(ws)
    nodes = _caller_graph_nodes(graph)
    edges = _caller_graph_edges(graph)

    nodes_by_name: dict[str, dict[str, Any]] = {}
    for node in nodes:
        for key in _node_lookup_keys(node):
            nodes_by_name.setdefault(key, node)

    target_node = _resolve_caller_target(nodes, target)
    metadata: dict[str, Any] = {
        "query_mode": "callers",
        "target": target,
        "caller_count": 0,
    }
    entities: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    if target_node is None:
        metadata["note"] = _CALLERS_NOT_FOUND_NOTE.format(target=target)
    else:
        entities, relationships = _collect_callers(nodes, edges, target_node)
        metadata["caller_count"] = len(entities)
        if not entities:
            metadata["note"] = _CALLERS_NONE_NOTE.format(target=target)

    total = len(entities)
    page_entities, pagination = paginate(entities, page, per_page)
    start = (page - 1) * per_page
    page_rels = relationships[start : start + per_page]
    _enrich_query_entities(page_entities, nodes_by_name, root)

    inner = {
        "entities": page_entities,
        "relationships": page_rels,
        "chunks": [],
        "references": [],
    }
    data: dict[str, Any] = {
        "status": "success",
        "message": "Query processed successfully",
        "data": inner,
        "metadata": metadata,
        "pagination": pagination,
    }
    fresh = await _index_freshness(client, ws, graph=graph)
    data["freshness"] = fresh
    if fresh.get("stale") or fresh.get("rescan_in_progress"):
        data["warning"] = _stale_warning(fresh)
    return data


_TRACE_DIRECTIONS = {
    "callers": "callers",
    "caller": "callers",
    "incoming": "callers",
    "up": "callers",
    "reverse": "callers",
    "callees": "callees",
    "callee": "callees",
    "outgoing": "callees",
    "down": "callees",
    "forward": "callees",
    "both": "both",
    "all": "both",
}


def _trace_edge_matches(edge: dict[str, Any], relation_type: str) -> bool:
    """True when an edge matches the trace_calls relation type filter."""
    wanted = str(relation_type or "").strip().lower()
    if wanted in ("", "calls", "call"):
        return _is_call_edge(edge)
    if wanted in ("any", "*"):
        return True
    props = edge.get("properties") or {}
    haystack = " ".join(
        str(value)
        for value in (
            props.get("keywords"),
            props.get("description"),
            edge.get("keywords"),
            edge.get("description"),
        )
        if value
    ).lower()
    return wanted in haystack


def _trace_node_key(node: dict[str, Any]) -> str:
    """Canonical lowercase key for a graph node (id preferred, else name)."""
    return str(node.get("id") or _node_name(node) or "").lower()


def _trace_entity(node: dict[str, Any], hop: int, direction: str) -> dict[str, Any]:
    """Neighbor entity dict for trace_calls, mirroring _collect_callers."""
    props = node.get("properties") or {}
    return {
        "entity_name": str(node.get("id") or _node_name(node) or ""),
        "entity_type": props.get("entity_type", ""),
        "description": props.get("description", ""),
        "source_id": props.get("source_id", ""),
        "file_path": props.get("file_path") or node.get("file_path", ""),
        "created_at": props.get("updated_at") or props.get("created_at") or "",
        "start_line": props.get("start_line", 0),
        "end_line": props.get("end_line", 0),
        "hop": hop,
        "direction": direction,
    }


@mcp_server.tool(name="trace_calls")
async def trace_calls(
    ctx: Context,
    entity_name: str,
    direction: str = "both",
    depth: int = 2,
    relation_type: str = "calls",
    path_filter: str = "",
    entity_type: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Traverse call edges from a symbol: `direction` is "callers" (incoming calls), "callees" (outgoing calls), or "both" (default), up to `depth` hops (default 2, clamped 1..5). `relation_type` defaults to "calls" (use "any"/"*" for all edge types, or a keyword substring like "contains"). Optional `path_filter` (normalized substring, or glob when it contains `*?[`) and `entity_type` (comma-separated, case-insensitive) filter returned neighbor symbols. Entities include `hop`, `direction`, `file_path`, spans and source excerpts; results are paginated via page/per_page (default 100, max 1000), with freshness and a stale-index `warning` attached. Related tools: query_codebase (caller-intent shortcut) and node_details (inspect a symbol's details/neighbors). See `coderag --agent-help`."""
    norm_dir = _TRACE_DIRECTIONS.get(str(direction or "").strip().lower())
    if norm_dir is None:
        return _error(
            "trace_calls",
            ValueError(
                f"invalid direction '{direction}'; use callers, callees, or both"
            ),
        )
    try:
        depth = max(1, min(int(depth), 5))
    except (TypeError, ValueError):
        depth = 2
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("trace_calls", exc)

    client = _client_for(ctx)
    try:
        ws = _session_workspace(ctx)
        graph = await _cached_graph(client, ws)
        nodes = _caller_graph_nodes(graph)
        edges = _caller_graph_edges(graph)
        root = _workspace_root(ws)

        nodes_by_name: dict[str, dict[str, Any]] = {}
        nodes_by_key: dict[str, dict[str, Any]] = {}
        for node in nodes:
            for key in _node_lookup_keys(node):
                nodes_by_name.setdefault(str(key), node)
                nodes_by_key.setdefault(str(key).lower(), node)

        metadata: dict[str, Any] = {
            "query_mode": "trace_calls",
            "target": entity_name,
            "direction": norm_dir,
            "depth": depth,
            "relation_type": relation_type,
            "caller_count": 0,
            "callee_count": 0,
            "total_entities": 0,
            "total_relationships": 0,
        }
        applied_filters: dict[str, str] = {}
        if str(entity_type or "").strip():
            applied_filters["entity_type"] = str(entity_type).strip()
        if str(path_filter or "").strip():
            applied_filters["path_filter"] = str(path_filter).strip()
        if applied_filters:
            metadata["filters"] = applied_filters

        entities_all: list[dict[str, Any]] = []
        relationships_all: list[dict[str, Any]] = []
        target_node = _resolve_caller_target(nodes, entity_name)
        if target_node is None:
            metadata["note"] = (
                f"Entity '{entity_name}' not found in the graph; the index may "
                "be stale (see freshness)."
            )
        else:
            # Traversal entries: (neighbor_node, raw_src, raw_tgt, edge).
            incoming: dict[
                str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
            ] = {}
            outgoing: dict[
                str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
            ] = {}
            for edge in edges:
                if not _trace_edge_matches(edge, relation_type):
                    continue
                src_raw, tgt_raw = edge_endpoints(edge)
                src_node = nodes_by_key.get(str(src_raw).lower())
                tgt_node = nodes_by_key.get(str(tgt_raw).lower())
                if src_node is None or tgt_node is None:
                    continue
                incoming.setdefault(_trace_node_key(tgt_node), []).append(
                    (src_node, str(src_raw), str(tgt_raw), edge)
                )
                outgoing.setdefault(_trace_node_key(src_node), []).append(
                    (tgt_node, str(src_raw), str(tgt_raw), edge)
                )

            target_key = _trace_node_key(target_node)

            def _traverse_branch(
                direction_tag: str,
                adjacency: dict[
                    str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
                ],
            ) -> tuple[
                list[tuple[int, str, dict[str, Any]]],
                list[tuple[dict[str, Any], str]],
            ]:
                """Single-direction BFS from the target through `adjacency`.

                Callers use only incoming edges and callees only outgoing edges,
                so the two branches never mix when direction is "both".
                """
                visited: set[str] = {
                    str(key).lower() for key in _node_lookup_keys(target_node)
                }
                visited.add(target_key)
                frontier: list[tuple[str, dict[str, Any]]] = [
                    (target_key, target_node)
                ]
                branch_neighbors: list[tuple[int, str, dict[str, Any]]] = []
                branch_rels: list[tuple[dict[str, Any], str]] = []
                branch_seen: set[tuple[str, str, str]] = set()
                for hop in range(1, depth + 1):
                    if not frontier:
                        break
                    next_frontier: list[tuple[str, dict[str, Any]]] = []
                    for cur_key, _cur_node in frontier:
                        for entry in adjacency.get(cur_key, []):
                            neighbor_node, src_raw, tgt_raw, edge = entry
                            neighbor_key = _trace_node_key(neighbor_node)
                            edge_props = edge.get("properties") or {}
                            keywords = edge_props.get("keywords") or edge.get(
                                "keywords", ""
                            )
                            rel = {
                                "src_id": src_raw,
                                "tgt_id": tgt_raw,
                                "description": edge_props.get("description")
                                or edge.get("description", ""),
                                "keywords": keywords,
                                "weight": edge_props.get(
                                    "weight", edge.get("weight", 0)
                                ),
                                "source_id": edge_props.get("source_id")
                                or edge.get("source_id", ""),
                                "file_path": edge_props.get("file_path")
                                or edge.get("file_path", ""),
                                "hop": hop,
                                "direction": direction_tag,
                            }
                            rel_key = (src_raw, tgt_raw, str(keywords))
                            if rel_key not in branch_seen:
                                branch_seen.add(rel_key)
                                branch_rels.append((rel, neighbor_key))
                            if neighbor_key in visited:
                                continue
                            visited.add(neighbor_key)
                            visited.update(
                                str(key).lower()
                                for key in _node_lookup_keys(neighbor_node)
                            )
                            branch_neighbors.append(
                                (hop, direction_tag, neighbor_node)
                            )
                            next_frontier.append((neighbor_key, neighbor_node))
                    frontier = next_frontier
                return branch_neighbors, branch_rels

            branches: list[
                tuple[
                    str,
                    dict[
                        str,
                        list[tuple[dict[str, Any], str, str, dict[str, Any]]],
                    ],
                ]
            ] = []
            if norm_dir in ("callers", "both"):
                branches.append(("caller", incoming))
            if norm_dir in ("callees", "both"):
                branches.append(("callee", outgoing))

            # Union the directional branches; an entity found by both keeps
            # its lower hop (caller branch wins ties).
            neighbor_by_key: dict[str, tuple[int, str, dict[str, Any]]] = {}
            rel_records: list[tuple[dict[str, Any], str]] = []
            rel_seen: set[tuple[str, str, str]] = set()
            for direction_tag, adjacency in branches:
                branch_neighbors, branch_rels = _traverse_branch(
                    direction_tag, adjacency
                )
                for rel, neighbor_key in branch_rels:
                    rel_key = (
                        rel["src_id"],
                        rel["tgt_id"],
                        str(rel["keywords"]),
                    )
                    if rel_key not in rel_seen:
                        rel_seen.add(rel_key)
                        rel_records.append((rel, neighbor_key))
                for hop, dir_tag, node in branch_neighbors:
                    node_key = _trace_node_key(node)
                    existing = neighbor_by_key.get(node_key)
                    if existing is None or hop < existing[0] or (
                        hop == existing[0]
                        and dir_tag == "caller"
                        and existing[1] != "caller"
                    ):
                        neighbor_by_key[node_key] = (hop, dir_tag, node)
            neighbors = list(neighbor_by_key.values())

            type_filters = _filter_values(entity_type)
            kept: list[tuple[int, str, dict[str, Any], str]] = []
            for hop, direction_tag, node in neighbors:
                candidate = _trace_entity(node, hop, direction_tag)
                props = node.get("properties") or {}
                if not _passes_filters(candidate, props, type_filters, path_filter):
                    continue
                kept.append((hop, direction_tag, candidate, _trace_node_key(node)))
            kept.sort(
                key=lambda item: (
                    item[0],
                    item[1],
                    str(item[2].get("entity_name", "")).lower(),
                )
            )
            entities_all = [item[2] for item in kept]
            kept_keys = {item[3] for item in kept}
            for rel, neighbor_key in rel_records:
                if neighbor_key in kept_keys:
                    relationships_all.append(rel)

        metadata["caller_count"] = sum(
            1 for ent in entities_all if ent.get("direction") == "caller"
        )
        metadata["callee_count"] = sum(
            1 for ent in entities_all if ent.get("direction") == "callee"
        )
        metadata["total_entities"] = len(entities_all)
        metadata["total_relationships"] = len(relationships_all)

        page_entities, pagination = paginate(entities_all, page, per_page)
        rel_start = (page - 1) * per_page
        page_rels = relationships_all[rel_start : rel_start + per_page]
        _enrich_query_entities(page_entities, nodes_by_name, root)

        fresh = await _index_freshness(client, ws, graph=graph)
        result: dict[str, Any] = {
            "status": "success",
            "message": "Query processed successfully",
            "data": {
                "entities": page_entities,
                "relationships": page_rels,
                "chunks": [],
                "references": [],
            },
            "metadata": metadata,
            "pagination": pagination,
            "freshness": fresh,
        }
        if fresh.get("stale") or fresh.get("rescan_in_progress"):
            result["warning"] = _stale_warning(fresh)
        return result
    except LightRAGError as e:
        return _error("trace_calls", e)
    except Exception as e:
        return _error("trace_calls", e)
