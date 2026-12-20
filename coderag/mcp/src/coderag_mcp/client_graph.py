"""Graph, entity, relation and query methods mixin for LightRAGClient."""

from typing import Any, Optional

from .client_errors import LightRAGValidationError
from .client_helpers import (
    _find_entity_node,
    _graph_language,
    _member_types,
    _node_display_name,
    _top_level_types,
)
from .filegraph import edge_endpoints
from .models import (
    EntityCreateRequest,
    EntityCreateResponse,
    EntityExistsResponse,
    EntityUpdateRequest,
    EntityUpdateResponse,
    GraphPageResponse,
    GraphResponse,
    GraphSummaryResponse,
    InsertResponse,
    InsertTextRequest,
    LabelsResponse,
    QueryDataResponse,
    QueryRequest,
    QueryResponse,
    RelationCreateRequest,
    RelationCreateResponse,
    RelationUpdateRequest,
    RelationUpdateResponse,
)


class LightRAGGraphMixin:
    """Query, knowledge-graph, entity/relation mutation and scan-status methods."""

    # --- Query ---

    async def query_text(
        self, query: str, mode: str = "hybrid", only_need_context: bool = False
    ) -> QueryResponse:
        """Query LightRAG with text."""
        if not query or not query.strip():
            raise LightRAGValidationError("Query cannot be empty")
        valid_modes = ["naive", "local", "global", "hybrid"]
        if mode not in valid_modes:
            raise LightRAGValidationError(
                f"Invalid query mode '{mode}'. Must be one of: {valid_modes}"
            )

        request_data = QueryRequest(
            query=query, mode=mode, only_need_context=only_need_context
        )
        response_data = await self._make_request(
            "POST", "/query", request_data.model_dump(), timeout=600.0
        )
        return QueryResponse(**response_data)

    # --- Knowledge Graph ---

    async def get_knowledge_graph(
        self, label: str = "*", max_depth: int = 3, max_nodes: int = 10000
    ) -> GraphResponse:
        """Retrieve the knowledge graph from LightRAG.

        Args:
            label: Entity label filter
            max_depth: Detail level — 1=types only, 2=+members, 3=all (default)
            max_nodes: Maximum nodes to request from LightRAG; the API default
                of 1000 truncates large projects.
        """
        params = {"label": label, "max_nodes": max_nodes}
        response_data = await self._make_request("GET", "/graphs", params=params)
        result = GraphResponse(**response_data)

        if max_depth >= 3:
            return result

        lang = _graph_language(result.nodes)
        top_level_types = _top_level_types(lang)
        member_types = _member_types(lang)

        if max_depth == 1:
            keep_types = top_level_types
        else:
            keep_types = top_level_types | member_types

        filtered_nodes = []
        for node in result.nodes:
            props = node.get("properties") or {}
            ntype = props.get("entity_type", "")
            if ntype in keep_types:
                filtered_nodes.append(node)

        filtered_edges = []
        if max_depth >= 1:
            filtered_node_names = {
                n.get("id") or n.get("name", "") for n in filtered_nodes
            }
            for edge in result.edges:
                src, tgt = edge_endpoints(edge)
                if src in filtered_node_names and tgt in filtered_node_names:
                    filtered_edges.append(edge)

        result.nodes = filtered_nodes
        result.edges = filtered_edges
        result.is_truncated = len(filtered_nodes) < len(result.nodes)
        return result

    def summarize_graph(
        self,
        graph: GraphResponse,
        max_depth: int,
        all_nodes: Optional[list[dict[str, Any]]] = None,
    ) -> "GraphSummaryResponse":
        """Counts-first view of a graph.

        Lets agents size up the codebase without receiving every node. Counts
        reflect the passed `graph` — pass the full graph for full-graph totals.
        `all_nodes` is only needed when the caller passed a depth-filtered
        `graph`; when provided it supplies the node list counted for
        `nodes_by_type`, `total_nodes`, and `files_indexed`, while edge counts
        still follow the visible nodes of `graph`.
        """
        counted_nodes = all_nodes if all_nodes is not None else graph.nodes
        nodes_by_type: dict[str, int] = {}
        files_indexed: set[str] = set()
        for node in counted_nodes:
            props = node.get("properties") or {}
            ntype = props.get("entity_type") or "UNKNOWN"
            nodes_by_type[ntype] = nodes_by_type.get(ntype, 0) + 1
            fp = node.get("file_path") or props.get("file_path", "")
            if fp:
                files_indexed.add(fp)

        edges_by_keyword: dict[str, int] = {}
        visible = {n.get("id") or n.get("name", "") for n in graph.nodes}
        edge_count = 0
        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            if src not in visible or tgt not in visible:
                continue
            edge_count += 1
            kw = (edge.get("properties", {}).get("keywords") or "").strip()
            key = kw if kw else "untyped"
            edges_by_keyword[key] = edges_by_keyword.get(key, 0) + 1
        # Keep the top keyword buckets so the summary stays small.
        top_keywords = dict(
            sorted(edges_by_keyword.items(), key=lambda kv: -kv[1])[:20]
        )

        return GraphSummaryResponse(
            mode="summary",
            max_depth=max_depth,
            total_nodes=len(counted_nodes),
            total_edges=edge_count,
            nodes_by_type=dict(sorted(nodes_by_type.items())),
            edges_by_keyword=top_keywords,
            files_indexed=len(files_indexed),
            hint=(
                "Use get_nodes(entity_type=..., file_path=..., name=...) to list "
                "entities, node_details(entity_name) to inspect one, "
                "codebase_overview(view='graph', limit=..., offset=...) for a "
                "paginated node slice."
            ),
        )

    def paginate_graph(
        self, graph: GraphResponse, max_depth: int, offset: int = 0, limit: int = 200
    ) -> "GraphPageResponse":
        """Return one page of nodes (and their internal edges) from a
        depth-filtered graph, with true totals and truncation flag."""
        page_nodes = graph.nodes[offset : offset + limit]
        page_ids = {n.get("id") or n.get("name", "") for n in page_nodes}
        page_edges = []
        for e in graph.edges:
            e_src, e_tgt = edge_endpoints(e)
            if e_src in page_ids and e_tgt in page_ids:
                page_edges.append(e)
        return GraphPageResponse(
            mode="graph",
            nodes=page_nodes,
            edges=page_edges,
            total_nodes=len(graph.nodes),
            total_edges=len(graph.edges),
            offset=offset,
            limit=limit,
            truncated=(offset + limit) < len(graph.nodes),
        )

    async def get_graph_labels(
        self,
        node: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> LabelsResponse:
        """Get entity + relation labels in the codebase.

        If `node` is given, restricts to types connected to that member
        (both incoming and outgoing). Otherwise returns all types in the
        codebase. Paginated via `offset`/`limit` for iteration over large
        lists — call again with higher offset to fetch the next page.
        """
        if node is None:
            response_data = await self._make_request("GET", "/graph/label/list")
            if isinstance(response_data, list):
                response_data = {"labels": response_data}
            base = LabelsResponse(**response_data)
        else:
            graph = await self.get_knowledge_graph(label="*")
            entity_types: set[str] = set()
            relation_keywords: set[str] = set()
            for edge in graph.edges:
                src, tgt = edge_endpoints(edge)
                if node not in (src, tgt):
                    continue
                kw = edge.get("properties", {}).get("keywords", "")
                if kw:
                    for piece in (
                        kw.split(",") if isinstance(kw, str) else [str(p) for p in kw]
                    ):
                        piece = piece.strip()
                        if piece:
                            relation_keywords.add(piece)
                for endpoint_node in graph.nodes:
                    end_id = endpoint_node.get("id") or endpoint_node.get("name") or ""
                    end_props = endpoint_node.get("properties") or {}
                    end_name = end_props.get("entity_name") or end_id
                    if end_name in (src, tgt):
                        end_type = end_props.get("entity_type", "")
                        if end_type:
                            entity_types.add(end_type)
            base = LabelsResponse(
                entity_labels=sorted(entity_types),
                relation_labels=sorted(relation_keywords),
                node=node,
            )

        entity_total = len(base.entity_labels)
        relation_total = len(base.relation_labels)
        return LabelsResponse(
            entity_labels=base.entity_labels[offset : offset + limit],
            relation_labels=base.relation_labels[offset : offset + limit],
            node=base.node,
            entity_labels_total=entity_total,
            relation_labels_total=relation_total,
        )

    def find_entity(self, graph: GraphResponse, entity_name: str) -> Optional[dict]:
        """Public resolver: exact entity_name/id match, then unique qualified
        suffix, then unique module-qualified name (e.g. 'puppet.walkPose').
        Shared by exists/get_nodes/node_details/get_source so all tools answer
        identically."""
        return _find_entity_node(graph, entity_name)

    async def check_entity_exists(self, entity_name: str) -> EntityExistsResponse:
        """Check if an entity exists in the knowledge graph.

        Falls back to the shared graph resolver (exact + unique qualified
        suffix + module-qualified name like 'puppet.walkPose') when the
        server-side exact check misses, so `exists` never contradicts
        `node_details`/`get_nodes` for the same name.
        """
        params = {"name": entity_name}
        response_data = await self._make_request(
            "GET", "/graph/entity/exists", params=params
        )
        result = EntityExistsResponse(**response_data)
        if result.exists:
            return result

        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.debug(f"Resolver fallback skipped (graph fetch failed): {e}")
            return result
        node = _find_entity_node(graph, entity_name)
        if node is not None:
            resolved = _node_display_name(node) or node.get("id") or entity_name
            return EntityExistsResponse(
                exists=True,
                entity_name=resolved,
                entity_id=node.get("id"),
            )
        return result

    async def create_entity(
        self, entity_name: str, entity_data: dict[str, Any]
    ) -> EntityCreateResponse:
        """Create a new entity in the knowledge graph."""
        request_data = EntityCreateRequest(
            entity_name=entity_name, entity_data=entity_data
        )
        response_data = await self._make_request(
            "POST", "/graph/entity/create", request_data.model_dump()
        )
        return EntityCreateResponse(**response_data)

    async def create_relation(
        self, source_entity: str, target_entity: str, relation_data: dict[str, Any]
    ) -> RelationCreateResponse:
        """Create a new relation in the knowledge graph."""
        request_data = RelationCreateRequest(
            source_entity=source_entity,
            target_entity=target_entity,
            relation_data=relation_data,
        )
        response_data = await self._make_request(
            "POST", "/graph/relation/create", request_data.model_dump()
        )
        return RelationCreateResponse(**response_data)

    async def update_entity(
        self,
        entity_id: str,
        properties: dict[str, Any],
        entity_name: Optional[str] = None,
    ) -> EntityUpdateResponse:
        """Update an entity in the knowledge graph."""
        if entity_name is None:
            entity_name = entity_id
        request_data = EntityUpdateRequest(
            entity_id=entity_id, entity_name=entity_name, updated_data=properties
        )
        response_data = await self._make_request(
            "POST", "/graph/entity/edit", request_data.model_dump()
        )
        return EntityUpdateResponse(**response_data)

    async def update_relation(
        self, source_id: str, target_id: str, updated_data: dict[str, Any]
    ) -> RelationUpdateResponse:
        """Update a relation in the knowledge graph."""
        request_data = RelationUpdateRequest(
            source_id=source_id, target_id=target_id, updated_data=updated_data
        )
        response_data = await self._make_request(
            "POST", "/graph/relation/edit", request_data.model_dump()
        )
        return RelationUpdateResponse(**response_data)

    async def insert_text(
        self, text: str, title: Optional[str] = None
    ) -> InsertResponse:
        """Insert text content into LightRAG."""
        file_source = f"{title}.txt" if title else "text_input.txt"
        request_data = InsertTextRequest(text=text, file_source=file_source)
        response_data = await self._make_request(
            "POST", "/documents/text", request_data.model_dump()
        )
        return InsertResponse(**response_data)

    async def update_relations(self, path: str) -> list[str]:
        """
        DEPRECATED: Analysis is now handled by the Go watchdog via `coderag scan`.
        This method is kept for potential future use but always returns a deprecation notice.
        Analysis in production should be triggered via `coderag scan <project-dir>` from the host CLI.
        The analyser binary (CSharpAnalyzerTool.exe) runs on the host, not in the MCP Docker container.
        """
        self.logger.warning(
            "update_relations is deprecated. "
            "Use 'coderag scan <project-dir>' from the CLI instead. "
            "Analysis is now handled by the Go watchdog when 'coderag mcp' is running."
        )
        return [
            "DEPRECATED: update_relations is no longer supported.",
            "Use 'coderag scan <project-dir>' to run the C# analyser and populate the knowledge graph.",
            "The watchdog automatically analyzes files when 'coderag mcp <project-dir>' is running.",
        ]

    # --- Phase 22: Enhanced exploration tools ---

    async def query_data(
        self, query: str, mode: str = "mix", only_need_context: bool = False
    ) -> QueryDataResponse:
        """Vector search using /query/data endpoint (LLM-free).

        The raw query is embedded with the server's embedding model and matched
        against ALL vector stores (entities/relationships/chunks — mode "mix").
        Returns entities, relationships, chunks, and references without any LLM
        keyword extraction or generation.
        """
        request_data = QueryRequest(
            query=query, mode=mode, only_need_context=only_need_context
        )
        response_data = await self._make_request(
            "POST", "/query/data", request_data.model_dump()
        )
        return QueryDataResponse(**response_data)

    async def get_scan_status(self) -> dict[str, Any]:
        """Fetch the host scan/refresh status snapshot (`/coderag/status`).

        Best-effort: returns an empty dict when the status endpoint is
        unavailable so callers can fall back to graph-only freshness checks.
        """
        try:
            data = await self._make_request("GET", "/coderag/status")
            return data if isinstance(data, dict) else {}
        except Exception as e:
            self.logger.debug(f"Scan status unavailable: {e}")
            return {}
