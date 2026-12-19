"""
LightRAG API client for MCP server integration.
"""

import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Optional

import httpx

from .analyser_runner import run_analysis
from .filegraph import build_file_graph, edge_endpoints
from .models import (
    DeadCodeEntity,
    DeadCodeResponse,
    DocumentInfo,
    EntityCreateRequest,
    EntityCreateResponse,
    EntityDetailsResponse,
    EntityExistsResponse,
    EntityInfo,
    EntityNeighborsResponse,
    EntityUpdateRequest,
    EntityUpdateResponse,
    FileCyclesResponse,
    FileDependenciesResponse,
    FileStatInfo,
    FileStatsResponse,
    GetEntitiesInFileResponse,
    GetNodesResponse,
    GraphPageResponse,
    GraphResponse,
    GraphSummaryResponse,
    InsertResponse,
    InsertTextRequest,
    InterfaceMethodInfo,
    InterfaceMethodsResponse,
    LabelsResponse,
    ListEntitiesResponse,
    QueryDataResponse,
    QueryRequest,
    QueryResponse,
    RelatedFileInfo,
    RelatedFilesResponse,
    RelationCreateRequest,
    RelationCreateResponse,
    RelationDetailResponse,
    RelationInfo,
    RelationUpdateRequest,
    RelationUpdateResponse,
    SearchEntitiesResponse,
)


def _extract_entity_name(node: dict[str, Any], fallback: str) -> str:
    """Extract entity name from node with fallback chain."""
    name = (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
    )
    if not name:
        name = fallback
    return name


def _safe_entity_data(node: dict[str, Any], fallback_name: str) -> dict[str, Any]:
    """Build entity_data dict for EntityInfo construction with safe name extraction."""
    node_id = node.get("id") or node.get("name") or ""
    name = (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
    )
    if not name:
        name = fallback_name
    props = node.get("properties") or {}
    return {
        "id": node_id,
        "name": name,
        "type": props.get("entity_type"),
        "properties": props,
        # Source span / canonicality are stored as graph properties; lift the
        # known ones to first-class fields so agents get them without digging.
        "start_line": _as_int(props.get("start_line")),
        "end_line": _as_int(props.get("end_line")),
        "canonical": props.get("canonical") if "canonical" in props else None,
    }


def _as_int(value: Any) -> Optional[int]:
    """Best-effort int conversion for graph property values (None on failure)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_display_name(node: dict[str, Any]) -> str:
    """Canonical display name of a graph node (entity_name > name > id)."""
    return (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
        or ""
    )


def _module_qualified_match(node: dict[str, Any], wanted: str) -> bool:
    """True if `wanted` names `node` using its file module as a prefix.

    Analysers for some languages (e.g. Zig) emit free functions unqualified,
    so the node id is just `walkPose` even though the file is `puppet.zig`.
    We accept `puppet.walkPose` when the module component equals the file
    stem and the remainder matches the node name (exactly or as a suffix,
    which also covers `camp_view.Bunny.playback` and
    `game.camp_view.Bunny.playback`).
    """
    parts = [p for p in (wanted or "").split(".") if p]
    if len(parts) < 2:
        return False
    props = node.get("properties") or {}
    fp = node.get("file_path") or props.get("file_path", "")
    if not fp:
        return False
    stem = os.path.splitext(os.path.basename(str(fp).replace("\\", "/")))[0].lower()
    node_id = (node.get("id") or node.get("name") or "").lower()
    display = _node_display_name(node).lower()
    names = {
        str(v).lower()
        for v in (node_id, display, props.get("entity_name"), props.get("entity_id"))
        if v
    }
    for i in range(1, len(parts)):
        mod = parts[i - 1].lower()
        rest = ".".join(parts[i:]).lower()
        if stem != mod:
            continue
        if any(n == rest or n.endswith("." + rest) for n in names):
            return True
    return False


def _find_entity_node(graph: GraphResponse, entity_name: str) -> Optional[dict]:
    """Single source of truth for entity lookup across tools.

    Resolution order:
      1. exact match on node id or entity_name,
      2. unique qualified-suffix match (e.g. 'Snake.Tile' -> 'Ns.Snake.Tile'),
      3. unique module-qualified match (e.g. 'puppet.walkPose' -> node
         'walkPose' defined in 'puppet.zig'; 'camp_view.Bunny.playback' ->
         'Bunny.playback' in 'camp_view.zig').
    Returns the raw node dict or None. All user-facing lookups should go
    through this so `exists`, `get_nodes`, and `node_details` agree.
    """
    wanted = (entity_name or "").strip()
    if not wanted:
        return None
    suffix = "." + wanted
    suffix_matches: list[dict] = []
    for node in graph.nodes:
        node_id = node.get("id") or node.get("name") or ""
        display = _node_display_name(node)
        if wanted in (node_id, display):
            return node
        if node_id.endswith(suffix) or display.endswith(suffix):
            suffix_matches.append(node)
    # Only accept an ambiguous-suffix match when it is unambiguous.
    distinct = {(_find_entity_node_key(n)) for n in suffix_matches}
    if len(distinct) == 1:
        return suffix_matches[0]
    # Fallback: module-qualified names (module component == file stem).
    qualified_matches = [
        n for n in graph.nodes if _module_qualified_match(n, wanted)
    ]
    distinct_qualified = {(_find_entity_node_key(n)) for n in qualified_matches}
    if len(distinct_qualified) == 1:
        return qualified_matches[0]
    return None


def _find_entity_node_key(node: dict[str, Any]) -> str:
    """Dedup key for suffix-match candidates (file_path + name)."""
    props = node.get("properties") or {}
    fp = node.get("file_path") or props.get("file_path", "")
    return f"{fp}|{_node_display_name(node)}"


# Signature entity types used to infer a language from older nodes without file paths.

_ZIG_ONLY_TYPES = frozenset(
    {
        "FUNCTION",
        "CONST",
        "VAR",
        "ERROR_SET",
        "UNION",
        "OPAQUE",
        "ENUM_MEMBER",
        "EXPORTS",
        "IMPORT",
        "TEST",
    }
)
_CSHARP_ONLY_TYPES = frozenset(
    {"CLASS", "NAMESPACE", "METHOD", "PROPERTY", "INTERFACE"}
)

# Entity types that are not code symbols — metadata emitted alongside the
# real entities. `dead_code` ignores them so COVERAGE reports, imports,
# test declarations, and agent notes don't show up as "dead symbols".
_NON_SYMBOL_TYPES = frozenset(
    {"EXPORTS", "COVERAGE", "CHANGELOG", "IMPORT", "USING", "TEST", "NOTE"}
)


# Language-aware depth vocabularies. Each language maps to a pair of
# frozensets: (top-level container types, member types). The C#
# analyser and the Zig analyser store different `entity_type` strings
# for the same concept, so depth filtering and type documentation
# must be language-aware.

_ZIG_TOP_LEVEL_TYPES = frozenset(
    {
        "STRUCT",
        "ENUM",
        "UNION",
        "OPAQUE",
        "ERROR_SET",
    }
)
_ZIG_MEMBER_TYPES = frozenset(
    {
        "FUNCTION",
        "CONST",
        "VAR",
        "ENUM_MEMBER",
    }
)
_CSHARP_TOP_LEVEL_TYPES = frozenset(
    {
        "CLASS",
        "INTERFACE",
        "STRUCT",
        "ENUM",
        "NAMESPACE",
    }
)
_CSHARP_MEMBER_TYPES = frozenset(
    {
        "METHOD",
        "PROPERTY",
    }
)
_PYTHON_TOP_LEVEL_TYPES = frozenset({"CLASS"})
_PYTHON_MEMBER_TYPES = frozenset({"FUNCTION", "METHOD", "PROPERTY", "CONST", "VAR"})

# Mapping: language name → (top-level types, member types).
_LANGUAGE_VOCAB: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "zig": (_ZIG_TOP_LEVEL_TYPES, _ZIG_MEMBER_TYPES),
    "csharp": (_CSHARP_TOP_LEVEL_TYPES, _CSHARP_MEMBER_TYPES),
    "python": (_PYTHON_TOP_LEVEL_TYPES, _PYTHON_MEMBER_TYPES),
}


def _graph_languages(nodes: list[dict[str, Any]]) -> set[str]:
    """Detect every language present in the graph nodes.

    Uses node ``file_path`` (node-level or ``properties.file_path``,
    case-insensitive): ``.py`` → ``"python"``, ``.zig`` → ``"zig"``,
    ``.cs`` → ``"csharp"``. Also keeps the signature-count fallback
    for older nodes without useful paths (zig count > 0 adds
    ``"zig"``, csharp count > 0 adds ``"csharp"``). If nothing is
    detected, returns ``{"csharp"}`` to preserve the old fallback.
    """
    langs: set[str] = set()
    # Extension-based detection.
    for node in nodes:
        fp = (
            node.get("file_path") or (node.get("properties") or {}).get("file_path", "")
        ).lower()
        if fp.endswith(".py"):
            langs.add("python")
        elif fp.endswith(".zig"):
            langs.add("zig")
        elif fp.endswith(".cs"):
            langs.add("csharp")
    # Signature-count fallback for older nodes without useful paths.
    # Only count actual code-symbol types — EXPORTS, IMPORT, TEST,
    # etc. are metadata and should not influence language detection.
    _SIG_ZIG = _ZIG_ONLY_TYPES - _NON_SYMBOL_TYPES
    _SIG_CS = _CSHARP_ONLY_TYPES - _NON_SYMBOL_TYPES
    zig = 0
    csharp = 0
    for node in nodes:
        ntype = ((node.get("properties") or {}).get("entity_type") or "").upper()
        if ntype in _SIG_ZIG:
            zig += 1
        elif ntype in _SIG_CS:
            csharp += 1
    if zig > 0:
        langs.add("zig")
    if csharp > 0:
        langs.add("csharp")
    return langs if langs else {"csharp"}


def _graph_language(nodes: list[dict[str, Any]]) -> str:
    """Return the single dominant language of the graph.

    Uses ``_graph_languages`` and applies deterministic priority:
    python > zig > csharp. Deprecated for callers that need all
    languages — use ``_graph_languages`` instead.
    """
    langs = _graph_languages(nodes)
    if "python" in langs:
        return "python"
    if "zig" in langs:
        return "zig"
    return "csharp"


def _top_level_types(lang: str | set[str]) -> set[str]:
    """Container/type entities for a given language (depth-1 view).

    Accepts a single language string or a set of languages. When a
    set is provided the returned set is the union of all vocabulary
    top-level types for every language in the set. Falls back to the
    C# vocabulary when no known language is present.
    """
    if isinstance(lang, str):
        lang = {lang}
    result: set[str] = set()
    for l in lang:
        entry = _LANGUAGE_VOCAB.get(l)
        if entry:
            result.update(entry[0])
    return result or set(_CSHARP_TOP_LEVEL_TYPES)


def _member_types(lang: str | set[str]) -> set[str]:
    """Member entities for a given language (added at depth-2).

    Accepts a single language string or a set of languages. When a
    set is provided the returned set is the union of all vocabulary
    member types for every language in the set. Falls back to the
    C# vocabulary when no known language is present.
    """
    if isinstance(lang, str):
        lang = {lang}
    result: set[str] = set()
    for l in lang:
        entry = _LANGUAGE_VOCAB.get(l)
        if entry:
            result.update(entry[1])
    return result or set(_CSHARP_MEMBER_TYPES)


# Custom Exception Hierarchy
class LightRAGError(Exception):
    """Base exception for LightRAG client errors."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response_data: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_data = response_data or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.__class__.__name__,
            "message": self.message,
            "status_code": self.status_code,
            "response_data": self.response_data,
        }


class LightRAGConnectionError(LightRAGError):
    pass


class LightRAGAuthError(LightRAGError):
    pass


class LightRAGValidationError(LightRAGError):
    pass


class LightRAGAPIError(LightRAGError):
    pass


class LightRAGTimeoutError(LightRAGError):
    pass


class LightRAGServerError(LightRAGError):
    pass


class LightRAGClient:
    """Client for interacting with LightRAG API."""

    def __init__(
        self,
        base_url: str = "http://localhost:9621",
        api_key: Optional[str] = None,
        timeout: float = 30.0,
        workspace: Optional[str] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.workspace = (workspace or "").strip()
        self.logger = logging.getLogger(__name__)

        headers = {}
        if api_key:
            headers["X-API-Key"] = api_key
        if self.workspace:
            headers["X-Coderag-Workspace"] = self.workspace

        self.client = httpx.AsyncClient(timeout=timeout, headers=headers)
        self.logger.info(
            f"Initialized LightRAG client with base_url: {self.base_url}, "
            f"workspace: {self.workspace or '(default)'}"
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.client.aclose()

    def _map_http_error(
        self,
        status_code: int,
        response_text: str,
        response_data: Optional[dict[str, Any]] = None,
    ) -> LightRAGError:
        error_message = f"HTTP {status_code}: {response_text}"
        parsed_data = response_data or {}
        if response_text:
            try:
                parsed_data = json.loads(response_text)
                if isinstance(parsed_data, dict) and "detail" in parsed_data:
                    error_message = f"HTTP {status_code}: {parsed_data['detail']}"
                elif isinstance(parsed_data, dict) and "message" in parsed_data:
                    error_message = f"HTTP {status_code}: {parsed_data['message']}"
            except json.JSONDecodeError:
                pass

        if status_code == 400:
            return LightRAGValidationError(
                f"Bad Request: {error_message}", status_code, parsed_data
            )
        elif status_code in (401, 403):
            return LightRAGAuthError(
                f"Unauthorized: {error_message}", status_code, parsed_data
            )
        elif status_code == 404:
            return LightRAGAPIError(
                f"Not Found: {error_message}", status_code, parsed_data
            )
        elif status_code == 408:
            return LightRAGTimeoutError(
                f"Request Timeout: {error_message}", status_code, parsed_data
            )
        elif status_code == 422:
            return LightRAGValidationError(
                f"Validation Error: {error_message}", status_code, parsed_data
            )
        elif status_code == 429:
            return LightRAGAPIError(
                f"Rate Limited: {error_message}", status_code, parsed_data
            )
        elif 500 <= status_code < 600:
            return LightRAGServerError(
                f"Server Error: {error_message}", status_code, parsed_data
            )
        else:
            return LightRAGAPIError(error_message, status_code, parsed_data)

    async def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        self.logger.debug(f"Making {method} request to {url}")

        effective_timeout = timeout if timeout is not None else self.timeout

        try:
            if method.upper() == "GET":
                response = await self.client.get(url, params=params)
            elif method.upper() == "POST":
                if files:
                    response = await self.client.post(url, data=data, files=files)
                else:
                    response = await self.client.post(url, json=data)
            elif method.upper() == "DELETE":
                response = await self.client.request("DELETE", url, json=data or {})
            else:
                raise LightRAGError(f"Unsupported HTTP method: {method}")

            response.raise_for_status()
            return response.json()

        except httpx.HTTPStatusError as e:
            raise self._map_http_error(e.response.status_code, e.response.text)
        except httpx.ConnectError as e:
            raise LightRAGConnectionError(f"Connection failed to {url}: {str(e)}")
        except httpx.TimeoutException as e:
            raise LightRAGTimeoutError(f"Request timeout for {method} {url}: {str(e)}")
        except httpx.RequestError as e:
            raise LightRAGConnectionError(
                f"Request failed for {method} {url}: {str(e)}"
            )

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

    # --- Related Files ---

    async def get_related_files(
        self, query: str, mode: str = "mix", limit: int = 10
    ) -> RelatedFilesResponse:
        """Get files related to a query or keywords.

        Uses /query/data endpoint which returns structured results with
        entities, relationships, chunks, and references (file paths).
        """
        request_data = QueryRequest(query=query, mode=mode, only_need_context=True)
        response_data = await self._make_request(
            "POST", "/query/data", request_data.model_dump()
        )
        result = QueryDataResponse(**response_data)

        files: list[RelatedFileInfo] = []
        seen_paths: set[str] = set()

        data = result.data
        if isinstance(data, dict):
            for entity in data.get("entities", []):
                props = entity.get("properties") or {}
                fp = entity.get("file_path") or props.get("file_path")
                desc = entity.get("description") or props.get("description", "")
                if fp and fp not in seen_paths:
                    seen_paths.add(fp)
                    files.append(
                        RelatedFileInfo(
                            file_path=fp,
                            snippet=desc,
                        )
                    )
                    if len(files) >= limit:
                        break

            if len(files) < limit:
                for ref in data.get("references", []):
                    fp = ref.get("file_path")
                    if fp and fp not in seen_paths:
                        seen_paths.add(fp)
                        files.append(
                            RelatedFileInfo(
                                file_path=fp,
                                chunk_id=ref.get("chunk_id"),
                            )
                        )
                        if len(files) >= limit:
                            break

        return RelatedFilesResponse(
            related_files=[
                DocumentInfo(
                    id=f.file_path,
                    title=f.file_path.split("/")[-1].split("\\")[-1],
                    snippet=f.snippet or "",
                )
                for f in files
            ],
            query=query,
            total_found=len(files),
        )

    # --- Derived file-level views ---

    async def get_file_dependencies(self, file_path: str) -> FileDependenciesResponse:
        """Return files this file references and files that depend on it.

        Derived on demand from the knowledge graph; no file nodes are stored.
        """
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        resolved = fg.resolve_file(file_path)
        if resolved is None:
            return FileDependenciesResponse(file_path=file_path, not_found=True)
        return FileDependenciesResponse(
            file_path=resolved,
            references=fg.references(resolved),
            dependents=fg.dependents(resolved),
            entities=fg.entities(resolved),
            not_found=False,
        )

    async def file_dependency_cycles(self) -> FileCyclesResponse:
        """Return dependency cycles between files (Tarjan SCC)."""
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        cycles = fg.cycles()
        return FileCyclesResponse(cycles=cycles, count=len(cycles))

    async def get_file_stats(self) -> FileStatsResponse:
        """Return per-file stats (nodes, fan-in, fan-out)."""
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        files = [
            FileStatInfo(
                file_path=f["file_path"],
                nodes=f["nodes"],
                fan_in=f["fan_in"],
                fan_out=f["fan_out"],
            )
            for f in fg.stats()
        ]
        return FileStatsResponse(files=files, total_files=len(files))

    # --- C# Analyser (keep for project analysis) ---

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

    async def get_entity_neighbors(
        self, entity_name: str, limit: int = 50
    ) -> EntityNeighborsResponse:
        """Get entities directly connected to an entity (1-hop), capped by `limit`.

        Hub nodes (e.g. a base class every game references) previously returned
        their entire neighborhood unbounded; totals always reflect the true
        counts and `truncated` signals when the cap engaged.
        """
        graph = await self.get_knowledge_graph(label="*")
        node = _find_entity_node(graph, entity_name)
        if node is None:
            raise LightRAGAPIError(f"Entity '{entity_name}' not found")

        # Edges may reference either the raw node id or its display name.
        endpoint_names = {
            n for n in {node.get("id") or "", _node_display_name(node)} if n
        }

        nodes_by_id: dict[str, dict] = {}
        for n in graph.nodes:
            for key in {n.get("id") or "", _node_display_name(n)}:
                if key:
                    nodes_by_id[key] = n

        neighbors: list[EntityInfo] = []
        seen_neighbor_keys: set[str] = set()
        incoming: list[RelationInfo] = []
        outgoing: list[RelationInfo] = []
        total_incoming = 0
        total_outgoing = 0

        def _build_neighbor(target_key: str) -> None:
            """Append the neighbor node for an edge endpoint, deduped."""
            neighbor = nodes_by_id.get(target_key)
            if neighbor is None:
                return
            key = _find_entity_node_key(neighbor)
            if key in seen_neighbor_keys:
                return
            seen_neighbor_keys.add(key)
            fallback = f"neighbor_{target_key}" if target_key else "neighbor_unknown"
            data = _safe_entity_data(neighbor, fallback)
            try:
                neighbors.append(EntityInfo(**data))
            except Exception:
                data["name"] = fallback
                neighbors.append(EntityInfo(**data))

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            is_source = src in endpoint_names
            is_target = tgt in endpoint_names
            if not (is_source or is_target):
                continue

            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": edge.get("type", ""),
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            rel = RelationInfo(**rel_data)

            if is_source:
                total_outgoing += 1
                if len(outgoing) < limit:
                    outgoing.append(rel)
                    _build_neighbor(tgt)
            if is_target:
                total_incoming += 1
                if len(incoming) < limit:
                    incoming.append(rel)
                    _build_neighbor(src)

        truncated = (
            total_incoming > len(incoming) or total_outgoing > len(outgoing) or False
        )
        return EntityNeighborsResponse(
            entity_name=_node_display_name(node) or entity_name,
            neighbors=neighbors,
            incoming_relations=incoming,
            outgoing_relations=outgoing,
            total_neighbors=len(seen_neighbor_keys),
            total_incoming=total_incoming,
            total_outgoing=total_outgoing,
            truncated=truncated,
            limit=limit,
        )

    async def get_entity_details(
        self, entity_name: str, depth: int = 3
    ) -> EntityDetailsResponse:
        """Get full details of an entity including its relations.

        Args:
            entity_name: Name of the entity
            depth: Detail level — 1=entity only, 2=structural, 3=full (default)
        """
        graph = await self.get_knowledge_graph(label="*")
        node = _find_entity_node(graph, entity_name)
        if node is None:
            raise LightRAGAPIError(f"Entity '{entity_name}' not found")

        entity_data = _safe_entity_data(node, entity_name)
        try:
            entity_info = EntityInfo(**entity_data)
        except Exception:
            entity_data["name"] = entity_name
            entity_info = EntityInfo(**entity_data)

        # Edges may reference either the raw node id or its display name.
        resolved_name = _node_display_name(node) or entity_name
        endpoint_names = {n for n in {node.get("id") or "", resolved_name} if n}

        incoming: list[RelationInfo] = []
        outgoing: list[RelationInfo] = []
        all_relations: list[RelationInfo] = []

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            is_source = src in endpoint_names
            is_target = tgt in endpoint_names
            if not (is_source or is_target):
                continue

            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": edge.get("type", ""),
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            rel = RelationInfo(**rel_data)

            all_relations.append(rel)
            if is_target:
                incoming.append(rel)
            if is_source:
                outgoing.append(rel)

        # Filter by depth
        if depth < 3:
            structural_kw = {
                "calls",
                "contains",
                "defines",
                "has",
                "nested",
                "method",
                "property",
            }
            all_relations = [
                r
                for r in all_relations
                if structural_kw
                & set(
                    kw.strip()
                    for kw in r.properties.get("keywords", "").split(",")
                    if kw.strip()
                )
            ]
            # Compare against the resolved endpoint names, not the raw
            # caller-provided string: module-qualified lookups (e.g.
            # "puppet.walkPose") resolve to the node's real id/display name.
            incoming = [r for r in all_relations if r.target_entity in endpoint_names]
            outgoing = [r for r in all_relations if r.source_entity in endpoint_names]

        if depth == 1:
            all_relations = []
            incoming = []
            outgoing = []

        return EntityDetailsResponse(
            entity=entity_info,
            relations=all_relations,
            incoming_relations=incoming,
            outgoing_relations=outgoing,
        )

    async def list_entities_by_type(
        self,
        entity_type: str,
        node: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> ListEntitiesResponse:
        """List entities of a specific type with pagination and optional node filter."""
        graph = await self.get_knowledge_graph(label="*")

        connected_names: Optional[set[str]] = None
        if node:
            connected_names = set()
            for edge in graph.edges:
                src, tgt = edge_endpoints(edge)
                if src == node:
                    connected_names.add(tgt)
                elif tgt == node:
                    connected_names.add(src)

        entities: list[EntityInfo] = []
        for n in graph.nodes:
            node_type = n.get("properties", {}).get("entity_type", "")
            if node_type.lower() != entity_type.lower():
                continue
            if connected_names is not None:
                node_id = n.get("id") or n.get("name") or ""
                props = n.get("properties") or {}
                candidate_names = {
                    node_id,
                    props.get("entity_name", ""),
                    props.get("name", ""),
                }
                if not (candidate_names & connected_names):
                    continue
            node_id = n.get("id") or n.get("name") or ""
            fallback_name = (
                f"{entity_type.lower()}_{node_id}"
                if node_id
                else f"entity_{hashlib.md5(str(n).encode()).hexdigest()[:8]}"
            )
            entity_data = _safe_entity_data(n, fallback_name)
            try:
                entities.append(EntityInfo(**entity_data))
            except Exception:
                entity_data["name"] = fallback_name
                entities.append(EntityInfo(**entity_data))

        total = len(entities)
        paginated = entities[offset : offset + limit]

        return ListEntitiesResponse(
            entity_type=entity_type,
            node=node,
            entities=paginated,
            total=total,
            returned=len(paginated),
        )

    async def get_nodes(
        self,
        entity_type: str = "",
        name: str = "",
        file_path: str = "",
        connected_to: str = "",
        file_match: str = "auto",
        limit: int = 100,
        offset: int = 0,
    ) -> GetNodesResponse:
        """Filter entities by any combination of: entity_type, name (substring
        or module-qualified name like 'puppet.walkPose'), file_path,
        connected_to (graph connection). Empty/omitted filters are no-ops.
        All filters AND-combine. Paginated via offset/limit.

        `file_match` controls how `file_path` compares (case- and
        separator-insensitive): "auto" (default — exact path or path-boundary
        suffix, so "main.zig" matches "src/main.zig" but never
        "src/bake_main.zig"), "contains" (substring) or "exact" (normalized
        full-path equality — avoids Snake matching Snake1/Snake2-style false
        positives).
        """
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for get_nodes: {e}")
            return GetNodesResponse(
                entities=[],
                total=0,
                returned=0,
                filters={
                    k: v
                    for k, v in {
                        "entity_type": entity_type,
                        "name": name,
                        "file_path": file_path,
                        "file_match": (file_match or "auto") if file_path else "",
                        "connected_to": connected_to,
                    }.items()
                    if v
                },
            )

        etype_lower = entity_type.strip().lower()
        name_lower = name.strip().lower()
        fpath_lower = file_path.strip().lower().replace("\\", "/")
        match_mode = (file_match or "auto").strip().lower()
        if match_mode not in ("auto", "contains", "exact"):
            raise LightRAGValidationError(
                f"Invalid file_match '{file_match}'. Must be 'auto', 'contains' or 'exact'"
            )
        conn = connected_to.strip()

        connected_names: Optional[set[str]] = None
        if conn:
            connected_names = set()
            for edge in graph.edges:
                src, tgt = edge_endpoints(edge)
                if src == conn:
                    connected_names.add(tgt)
                elif tgt == conn:
                    connected_names.add(src)

        entities: list[EntityInfo] = []
        for n in graph.nodes:
            props = n.get("properties") or {}
            node_id = n.get("id") or n.get("name") or ""
            entity_name = props.get("entity_name") or n.get("name") or node_id or ""
            node_type = props.get("entity_type", "")
            node_fp = n.get("file_path") or props.get("file_path", "")
            node_fp_clean = node_fp.lower().replace("\\", "/") if node_fp else ""

            if etype_lower and node_type.lower() != etype_lower:
                continue
            if (
                name_lower
                and name_lower not in entity_name.lower()
                and not _module_qualified_match(n, name)
            ):
                continue
            if fpath_lower:
                if match_mode == "exact":
                    if node_fp_clean != fpath_lower:
                        continue
                elif match_mode == "contains":
                    if fpath_lower not in node_fp_clean:
                        continue
                else:  # auto: exact path or path-boundary suffix
                    node_norm = node_fp_clean
                    while node_norm.startswith("./"):
                        node_norm = node_norm[2:]
                    query_norm = fpath_lower
                    while query_norm.startswith("./"):
                        query_norm = query_norm[2:]
                    if not (
                        node_norm == query_norm
                        or node_norm.endswith("/" + query_norm)
                    ):
                        continue
            if connected_names is not None:
                candidates = {node_id, entity_name, props.get("name", "")}
                if not (candidates & connected_names):
                    continue

            fallback_name = (
                entity_name
                or f"entity_{node_id or hashlib.md5(str(n).encode()).hexdigest()[:8]}"
            )
            entity_data = _safe_entity_data(n, fallback_name)
            try:
                entities.append(EntityInfo(**entity_data))
            except Exception:
                entity_data["name"] = fallback_name
                entities.append(EntityInfo(**entity_data))

        total = len(entities)
        paginated = entities[offset : offset + limit]
        return GetNodesResponse(
            entities=paginated,
            total=total,
            returned=len(paginated),
            filters={
                k: v
                for k, v in {
                    "entity_type": entity_type,
                    "name": name,
                    "file_path": file_path,
                    "file_match": match_mode if file_path else "",
                    "connected_to": connected_to,
                }.items()
                if v
            },
        )

    async def get_entities_in_file(self, file_path: str) -> GetEntitiesInFileResponse:
        """Get all entities from a specific file path."""
        entities: list[EntityInfo] = []
        fp_lower = file_path.lower().replace("\\", "/")

        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for file entities: {e}")
            return GetEntitiesInFileResponse(
                file_path=file_path,
                entities=[],
                total=0,
            )

        for node in graph.nodes:
            props = node.get("properties") or {}
            node_fp = node.get("file_path") or props.get("file_path", "")
            if node_fp:
                node_fp_clean = node_fp.lower().replace("\\", "/")
                if node_fp_clean == fp_lower:
                    node_id = node.get("id") or node.get("name") or ""
                    fallback_name = (
                        f"entity_{node_id}"
                        if node_id
                        else f"file_entity_{hashlib.md5(str(node).encode()).hexdigest()[:8]}"
                    )
                    entity_data = _safe_entity_data(node, fallback_name)
                    try:
                        entities.append(EntityInfo(**entity_data))
                    except Exception:
                        entity_data["name"] = fallback_name
                        entities.append(EntityInfo(**entity_data))

        return GetEntitiesInFileResponse(
            file_path=file_path,
            entities=entities,
            total=len(entities),
        )

    async def search_entities(
        self, pattern: str, entity_type: Optional[str] = None, limit: int = 50
    ) -> SearchEntitiesResponse:
        """Search entities by regex pattern on names and descriptions."""
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error:
            raise LightRAGValidationError(f"Invalid regex pattern: {pattern}")

        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for search: {e}")
            return SearchEntitiesResponse(
                pattern=pattern,
                matches=[],
                total=0,
            )

        matches: list[EntityInfo] = []
        for node in graph.nodes:
            node_id = node.get("id") or node.get("name") or ""
            node_name = (
                node.get("properties", {}).get("entity_name")
                or node.get("name")
                or node_id
            )
            desc = node.get("properties", {}).get("description", "")

            if compiled.search(node_name) or compiled.search(desc):
                if entity_type:
                    node_type = node.get("properties", {}).get("entity_type", "")
                    if node_type.lower() != entity_type.lower():
                        continue
                fallback_name = (
                    node_name
                    if node_name
                    else f"search_{hashlib.md5(str(node).encode()).hexdigest()[:8]}"
                )
                entity_data = _safe_entity_data(node, fallback_name)
                try:
                    matches.append(EntityInfo(**entity_data))
                except Exception:
                    entity_data["name"] = fallback_name
                    matches.append(EntityInfo(**entity_data))
                if len(matches) >= limit:
                    break

        return SearchEntitiesResponse(
            pattern=pattern,
            matches=matches,
            total=len(matches),
        )

    async def get_relation_detail(
        self, entity_name: str, relation_type: str = ""
    ) -> RelationDetailResponse:
        """Get relations for an entity. If relation_type is omitted, all relations are returned."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for relation detail: {e}")
            return RelationDetailResponse(
                entity_name=entity_name,
                relation_type=relation_type or "*",
                relations=[],
                total=0,
            )

        relations: list[RelationInfo] = []
        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            kw = edge.get("properties", {}).get("keywords", "")
            if src != entity_name and tgt != entity_name:
                continue
            if relation_type and relation_type.lower() not in kw.lower():
                continue
            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": kw,
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            try:
                relations.append(RelationInfo(**rel_data))
            except Exception:
                pass

        return RelationDetailResponse(
            entity_name=entity_name,
            relation_type=relation_type,
            relations=relations,
            total=len(relations),
        )

    async def get_node_details(
        self,
        entity_name: str,
        view: str = "details",
        relation_type: str = "",
        depth: int = 2,
        limit: int = 50,
    ):
        """Unified node lookup. `view` selects the response shape:
        - "details"   : entity + incoming + outgoing relations (depth-filtered)
        - "relations" : relations involving the node (optionally filtered)
        - "neighbors" : 1-hop neighbor entities + connecting relations
                        (capped by `limit`; totals stay true, truncated flag set)
        """
        view_norm = (view or "details").lower()
        if view_norm == "relations":
            return await self.get_relation_detail(
                entity_name=entity_name, relation_type=relation_type
            )
        if view_norm == "neighbors":
            return await self.get_entity_neighbors(entity_name=entity_name, limit=limit)
        return await self.get_entity_details(entity_name=entity_name, depth=depth)

    async def find_related_files(self, entity_or_file: str) -> RelatedFilesResponse:
        """Find all files related to an entity or file path."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for related files: {e}")
            return RelatedFilesResponse(
                query=entity_or_file, files=[], entities_per_file={}, total_files=0
            )

        related_files: dict[str, set[str]] = {}
        query_lower = entity_or_file.lower().replace("\\", "/")

        for node in graph.nodes:
            props = node.get("properties") or {}
            file_path = props.get("file_path", "")
            if not file_path:
                continue
            file_lower = file_path.lower().replace("\\", "/")

            match = False
            # Match by exact file path
            if file_lower == query_lower:
                match = True
            # Match by entity name
            node_name = props.get("entity_name") or node.get("id") or ""
            if query_lower in node_name.lower() or node_name.lower() == query_lower:
                match = True

            if match:
                related_files.setdefault(file_path, set()).add(node_name)

        # Also check edges: find entities connected to the query entity/file
        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            props = edge.get("properties") or {}
            src_fp = props.get("file_path", "")
            tgt_fp = props.get("file_path", "")

            for candidate in [src, tgt, src_fp, tgt_fp]:
                cand_lower = candidate.lower().replace("\\", "/")
                if query_lower in cand_lower or cand_lower == query_lower:
                    for node in graph.nodes:
                        n_props = node.get("properties") or {}
                        n_fp = n_props.get("file_path", "")
                        if n_fp:
                            n_fp_lower = n_fp.lower().replace("\\", "/")
                            if n_fp_lower not in {
                                f.lower().replace("\\", "/") for f in related_files
                            }:
                                n_name = (
                                    n_props.get("entity_name") or node.get("id") or ""
                                )
                                related_files.setdefault(n_fp, set()).add(n_name)

        files_list = sorted(related_files.keys())
        entities_per_file = {
            f: sorted(list(entities)) for f, entities in related_files.items()
        }

        return RelatedFilesResponse(
            query=entity_or_file,
            files=files_list,
            entities_per_file=entities_per_file,
            total_files=len(files_list),
        )

    async def get_interface_methods(
        self, interface_name: str
    ) -> InterfaceMethodsResponse:
        """Get methods declared by an interface and classes that implement it."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for interface methods: {e}")
            return InterfaceMethodsResponse(
                interface_name=interface_name,
                methods=[],
                implementing_classes=[],
            )

        methods: list[InterfaceMethodInfo] = []
        implementing_classes: list[str] = []

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            kw = edge.get("properties", {}).get("keywords", "")

            # Interface declares method: interface -> method (via defines)
            if src == interface_name and kw == "defines,method":
                methods.append(
                    InterfaceMethodInfo(
                        method_name=tgt,
                        description=edge.get("properties", {}).get("description", ""),
                    )
                )

            # Class implements interface: class --implements--> interface
            if tgt == interface_name and kw == "implements":
                implementing_classes.append(src)

        return InterfaceMethodsResponse(
            interface_name=interface_name,
            methods=methods,
            implementing_classes=implementing_classes,
        )

    _VIS_SUFFIX_RE = re.compile(
        r"\[(public|private|internal|protected|protected internal|pub)\]\s*$"
    )

    async def find_dead_code(
        self,
        min_age_days: int = 0,
        entity_type: str = "",
    ) -> DeadCodeResponse:
        """Find entities that are unreferenced and not exported.

        An entity is dead when ALL of:
          - it has zero incoming relations,
          - AND (its visibility is `private` or `internal`,
                 OR it is public but not in its file's # EXPORTS list),
          - AND it is not an extension method, abstract method,
            or interface member.

        Extension methods are detected by a `this ` modifier before
        the first parameter type in the description (e.g.
        ``... -> RETURNS -> int [public]`` for a regular method vs.
        ``this string s, int times`` for an extension method).

        For Zig graphs only functions are checked (structs, fields and
        constants are referenced in type positions that are not tracked
        as call edges) and test files (`*_test.zig`, `/tests/` paths)
        are skipped because calls inside test blocks are not emitted.

        Args:
            min_age_days: 0 = include all files; >0 = require file mtime
                older than `now - min_age_days*86400`. Files without a
                known mtime are excluded when this filter is active.
            entity_type: optional filter (case-insensitive). Empty =
                all types. Matches LightRAG's `entity_type` property.

        Returns:
            DeadCodeResponse with one row per dead candidate, sorted by
            file_path then name.
        """
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for find_dead_code: {e}")
            return DeadCodeResponse(
                entities=[],
                total=0,
                filters={
                    "min_age_days": min_age_days,
                    "entity_type": entity_type,
                },
            )

        etype_filter = entity_type.strip().lower()
        lang = _graph_language(graph.nodes)
        langs = _graph_languages(graph.nodes)

        # Build per-file EXPORTS map and per-file mtime map from the
        # EXPORTS metadata entities emitted by the C#/Zig walker.
        exports_by_file: dict[str, set[str]] = {}
        mtime_by_file: dict[str, int] = {}
        for n in graph.nodes:
            props = n.get("properties") or {}
            node_type = (props.get("entity_type") or "").upper()
            if node_type != "EXPORTS":
                continue
            fp_raw = n.get("file_path") or props.get("file_path", "")
            fp = fp_raw.lower().replace("\\", "/") if fp_raw else ""
            if not fp:
                continue
            desc = props.get("description") or n.get("description") or ""
            # Split the export list and strip the [MTIME=...] tail that
            # is glued onto the last name BEFORE filtering, so a file
            # whose only export is that last entry doesn't lose it.
            exports = set()
            for name in desc.split(","):
                name = re.sub(r"\s*\[MTIME=\d+\]\s*$", "", name).strip()
                if name:
                    exports.add(name)
            exports_by_file[fp] = exports
            m = re.search(r"\[MTIME=(\d+)\]", desc)
            if m:
                try:
                    mtime_by_file[fp] = int(m.group(1))
                except ValueError:
                    pass

        # Incoming-edge count per entity (only "real" usages, not
        # structural definitions). Structural relations like
        # "method, defines" (class -> method) and "property, has"
        # (class -> property) are ownership, not usage; they should
        # not count as "the method is used". Similarly "contains,
        # nested", "inheritance, extends", "implements, interface",
        # "has_note, annotation", and "depends_on, references" are
        # structural. Only edges whose keywords contain "calls" or
        # similar real-use signals count as a usage.
        structural_keywords = (
            "method, defines",
            "property, has",
            "contains, nested",
            "inheritance, extends",
            "implements, interface",
            "has_note, annotation",
            "depends_on, references",
        )
        incoming: dict[str, int] = {}
        for edge in graph.edges:
            _, tgt = edge_endpoints(edge)
            if not tgt:
                continue
            kw = (edge.get("properties") or {}).get("keywords") or ""
            if kw in structural_keywords:
                continue
            incoming[tgt] = incoming.get(tgt, 0) + 1

        now = int(time.time())
        # Build a set of names that are INTERFACE declarations so we
        # can skip methods/properties declared inside them (they're
        # required to be implemented, not dead).
        interface_names: set[str] = set()
        for n in graph.nodes:
            if (n.get("properties") or {}).get(
                "entity_type", ""
            ).upper() == "INTERFACE":
                nm = (
                    (n.get("properties") or {}).get("entity_name")
                    or n.get("name")
                    or n.get("id")
                    or ""
                )
                if nm:
                    interface_names.add(nm)

        candidates: list[DeadCodeEntity] = []
        for n in graph.nodes:
            props = n.get("properties") or {}
            node_type = props.get("entity_type") or ""
            if node_type.upper() in _NON_SYMBOL_TYPES:
                continue
            if etype_filter and node_type.lower() != etype_filter:
                continue

            node_id = n.get("id") or n.get("name") or ""
            entity_name = props.get("entity_name") or n.get("name") or node_id or ""
            if not entity_name:
                continue

            fp_raw = n.get("file_path") or props.get("file_path", "")
            fp = fp_raw.lower().replace("\\", "/") if fp_raw else ""
            if not fp:
                continue

            if lang == "zig":
                # Only callable symbols are candidates: struct fields,
                # types and constants are used in type/ownership
                # positions that are not recorded as `calls` edges, so
                # flagging them is pure noise.
                if node_type.upper() != "FUNCTION":
                    continue
                # Calls inside `test "..."` blocks are intentionally not
                # emitted, so test-only helpers would always look dead.
                if fp.endswith("_test.zig") or "/tests/" in fp:
                    continue

            description = props.get("description") or ""

            vis_match = self._VIS_SUFFIX_RE.search(description)
            visibility = vis_match.group(1) if vis_match else ""
            if lang == "zig":
                # Zig public-ness is the `pub` keyword only; a symbol
                # without a `[pub]` suffix is private by construction.
                visibility = "public" if visibility == "pub" else "private"
            elif lang == "python":
                # Python: no visibility marker means private.
                if not visibility:
                    visibility = "private"
            elif not visibility:
                # Unknown visibility -> exclude (safer than guessing).
                continue

            # Strip the [vis] suffix before further regex checks so
            # they don't accidentally match the bracket text.
            description_clean = self._VIS_SUFFIX_RE.sub("", description).strip()

            # Skip interface members — they're required to be implemented.
            if node_type.upper() == "INTERFACE":
                continue
            # Skip methods/properties whose parent entity is an
            # interface (they must be implemented by something).
            if "." in entity_name:
                parent_name = entity_name.rsplit(".", 1)[0]
                if parent_name in interface_names:
                    continue
            # Skip abstract methods — they must be overridden.
            if "abstract" in description_clean.lower():
                continue
            # Skip extension methods (heuristic: "this " appears right
            # after the method name in the description).
            if self._is_extension_method(entity_name, description_clean):
                continue

            # Incoming-edge count.
            if incoming.get(entity_name, 0) > 0:
                continue

            # EXPORTS check.
            in_exports = entity_name in exports_by_file.get(fp, set())
            exports_list = exports_by_file.get(fp, set())
            # Also try the unqualified name for methods/properties:
            # an entry like "TestApp.OrderService.PlaceOrder" should
            # match the file's export "TestApp.OrderService.PlaceOrder".
            if not in_exports and "." in entity_name:
                short = entity_name.rsplit(".", 1)[-1]
                if short in exports_list:
                    in_exports = True
            # Python: a qualified method like "MyClass.process" is
            # exported when its parent class "MyClass" is in EXPORTS.
            if (
                not in_exports
                and "python" in langs
                and "." in entity_name
                and entity_name.rsplit(".", 1)[0] in exports_list
            ):
                in_exports = True

            is_private_or_internal = visibility in {"private", "internal"}
            is_public_unexported = visibility == "public" and not in_exports
            if not (is_private_or_internal or is_public_unexported):
                continue

            # Age filter (mtime is per file).
            if min_age_days > 0:
                mtime = mtime_by_file.get(fp, 0)
                if mtime == 0:
                    continue
                if (now - mtime) < min_age_days * 86400:
                    continue

            if is_private_or_internal:
                reason = visibility
            else:
                reason = "not_exported"

            line_no = 0
            try:
                line_no = int(props.get("start_line") or props.get("line_no") or 0)
            except (TypeError, ValueError):
                line_no = 0

            candidates.append(
                DeadCodeEntity(
                    name=entity_name,
                    type=node_type,
                    file_path=fp_raw,
                    line_no=line_no,
                    visibility=visibility,
                    reason=reason,
                    in_exports=in_exports,
                )
            )

        candidates.sort(key=lambda e: (e.file_path, e.name))
        return DeadCodeResponse(
            entities=candidates,
            total=len(candidates),
            filters={
                "min_age_days": min_age_days,
                "entity_type": entity_type,
            },
        )

    @staticmethod
    def _is_extension_method(entity_name: str, description: str) -> bool:
        """Return True if the method's description starts with
        `<receiver> this <Type>` pattern (i.e. it's an extension method).

        The walker's descriptions for extension methods look like
        ``TestApp.X.ExtendTo(this string s, int times) -> RETURNS -> int``.
        """
        # After the method name and `(`, the first parameter for an
        # extension method starts with "this ".
        if "this " not in description:
            return False
        # Quick guard: "this " must appear within the parameter list,
        # not in arbitrary prose. The walker always emits the method
        # name followed by an opening paren.
        idx = description.find(entity_name.rsplit(".", 1)[-1])
        if idx < 0:
            return False
        paren = description.find("(", idx)
        if paren < 0:
            return False
        closing = description.find(")", paren)
        if closing < 0:
            return False
        param_block = description[paren + 1 : closing]
        stripped = param_block.lstrip()
        return stripped.startswith("this ")
