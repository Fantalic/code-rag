"""Codebase query tool: vector search with hybrid lexical ranking and filters."""

from typing import Any

from mcp.server.fastmcp import Context

from .callgraph import _parse_caller_query, _query_callers
from .client import LightRAGError
from .freshness import (
    _cached_graph,
    _enrich_query_entities,
    _index_freshness,
    _stale_warning,
)
from .pagination import normalize_page_args, paginate
from .query_ranking import (
    _apply_entity_filters,
    _entity_names,
    _filter_values,
    _rank_and_filter_entities,
)
from .runtime import _client_for, _session_workspace, mcp_server
from .util import _error, _node_name, _serialize
from .workspace import _workspace_root


@mcp_server.tool(name="query_codebase")
async def query_data(
    ctx: Context,
    query: str,
    page: int = 1,
    per_page: int = 100,
    path_filter: str = "",
    entity_type: str = "",
) -> dict:
    """Semantic vector search over the codebase — no LLM involved: the query is embedded with the configured embedding model and matched against entity/relationship vector stores, then hybrid lexical reranked (exact identifiers boosted, generic names like `name`/`value` demoted unless queried; exact graph identifiers are recovered even when vector search missed them). Returns matching entities (with `file_path`, `start_line`/`end_line`, expanded `source_excerpt` context around the symbol and `excerpt_start_line`/`excerpt_end_line` when known) and relationships filtered to edges between the returned entities; optional `path_filter` (substring, or glob when it contains `*?[`) and `entity_type` (comma-separated, case-insensitive) filter entities before pagination; ranking/filters are reported in `metadata`. Freshness info (files not yet indexed / modified since indexing and whether a rescan is in progress) is attached with a `warning` when stale. Caller-intent queries ("who calls X", "callers of X", "who references X") bypass vector search and answer directly from the graph's incoming `calls` edges. Note: text-chunk hits only exist for prose documents ingested via LLM ingestion — indexed source files live in the graph, not the chunk store; use get_source(entity_name) for exact code lines. See `coderag --agent-help`.

    Pagination: ``page`` (1-based, default 1) and ``per_page`` (default 100,
    max 1000) bound all four result lists.  The ``pagination`` metadata
    describes the ``entities`` list.
    """
    client = _client_for(ctx)
    caller_target = _parse_caller_query(query)
    if caller_target:
        try:
            return await _query_callers(ctx, client, caller_target, page, per_page)
        except LightRAGError as e:
            return _error("query_data", e)
        except Exception as e:
            return _error("query_data", e)
    try:
        result = await client.query_data(query)
        data = _serialize(result)
        try:
            page, per_page = normalize_page_args(page, per_page)
        except ValueError as exc:
            return _error("query_data", exc)

        inner = data.get("data", {})
        if not isinstance(inner, dict):
            inner = {}

        applied_filters: dict[str, str] = {}
        if str(entity_type or "").strip():
            applied_filters["entity_type"] = str(entity_type).strip()
        if str(path_filter or "").strip():
            applied_filters["path_filter"] = str(path_filter).strip()
        if applied_filters:
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                data["metadata"] = metadata
            metadata["filters"] = applied_filters

        ws = _session_workspace(ctx)
        root = _workspace_root(ws)
        graph = None
        try:
            graph = await _cached_graph(client, ws)
        except Exception:
            graph = None

        # Build a name -> graph node lookup for spans, file paths and filters.
        nodes_by_name: dict[str, dict[str, Any]] = {}
        graph_node_list: list[dict[str, Any]] = []
        if graph is not None:
            graph_nodes = getattr(graph, "nodes", None)
            if graph_nodes is None and isinstance(graph, dict):
                graph_nodes = graph.get("nodes")
            for node in graph_nodes or []:
                if not isinstance(node, dict):
                    continue
                graph_node_list.append(node)
                props = node.get("properties") or {}
                for key in (
                    node.get("id"),
                    _node_name(node),
                    props.get("entity_name"),
                    props.get("entity_id"),
                ):
                    if key and str(key) not in nodes_by_name:
                        nodes_by_name[str(key)] = node

        entities_raw = inner.get("entities")
        entities_filtered = False
        if graph is not None and isinstance(entities_raw, list):
            # Hybrid ranking: payload order supplies the semantic base score,
            # lexical matches rerank, and strong graph-only matches are added.
            entities = _rank_and_filter_entities(
                query,
                entities_raw,
                graph_node_list,
                nodes_by_name,
                entity_type=entity_type,
                path_filter=path_filter,
            )
            inner["entities"] = entities
            entities_raw = entities
            entities_filtered = True
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                data["metadata"] = metadata
            metadata["ranking"] = "lexical-boosted"
        elif isinstance(entities_raw, list) and (
            _filter_values(entity_type) or str(path_filter or "").strip()
        ):
            entities = _apply_entity_filters(
                entities_raw, nodes_by_name, entity_type, path_filter
            )
            inner["entities"] = entities
            entities_raw = entities
            entities_filtered = True

        # Only filter relationships when the graph is reachable (or explicit
        # filters narrowed the entity set); otherwise return the raw query
        # payload rather than guessing which relationships are noise.
        if graph is not None or entities_filtered:
            if isinstance(entities_raw, list):
                returned_names: set[str] = set()
                for ent in entities_raw:
                    if not isinstance(ent, dict):
                        continue
                    returned_names.update(_entity_names(ent))
                relationships_raw = inner.get("relationships")
                if isinstance(relationships_raw, list):
                    filtered_rels = []
                    for rel in relationships_raw:
                        if not isinstance(rel, dict):
                            continue
                        src = (
                            rel.get("src_id")
                            or rel.get("source")
                            or rel.get("source_entity")
                        )
                        tgt = (
                            rel.get("tgt_id")
                            or rel.get("target")
                            or rel.get("target_entity")
                        )
                        if src in returned_names and tgt in returned_names:
                            filtered_rels.append(rel)
                    inner["relationships"] = filtered_rels

        # Capture pre-pagination entity count for metadata.
        entities_list = inner.get("entities", [])
        total = len(entities_list) if isinstance(entities_list, list) else 0

        # Slice every list-valued key in the inner data dict.
        for key in ("entities", "relationships", "chunks", "references"):
            if key in inner and isinstance(inner[key], list):
                inner[key], _ = paginate(inner[key], page, per_page)

        # Enrich the paged entities with graph spans and bounded code excerpts.
        if isinstance(inner.get("entities"), list):
            _enrich_query_entities(inner["entities"], nodes_by_name, root)

        data["pagination"] = {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, (total + per_page - 1) // per_page),
            "has_more": page < max(1, (total + per_page - 1) // per_page),
            "next_page": (
                page + 1 if page < max(1, (total + per_page - 1) // per_page) else None
            ),
        }
        fresh = await _index_freshness(client, ws)
        data["freshness"] = fresh
        if fresh.get("stale") or fresh.get("rescan_in_progress"):
            data["warning"] = _stale_warning(fresh)
        return data
    except LightRAGError as e:
        return _error("query_data", e)
    except Exception as e:
        return _error("query_data", e)
