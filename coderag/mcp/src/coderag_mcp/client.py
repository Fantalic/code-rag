"""
LightRAG API client for MCP server integration.

This is the composition module: it builds `LightRAGClient` from the focused
client mixins (`client_core`, `client_graph`, `client_files`, `client_explore`,
`client_deadcode`) and re-exports the exception hierarchy, helper
functions/constants, models, analysers and file-graph helpers so existing
imports from `coderag_mcp.client` keep working.
"""

import httpx

from .analyser_runner import run_analysis
from .client_core import LightRAGClientCore
from .client_deadcode import LightRAGDeadCodeMixin
from .client_errors import (
    LightRAGAPIError,
    LightRAGAuthError,
    LightRAGConnectionError,
    LightRAGError,
    LightRAGServerError,
    LightRAGTimeoutError,
    LightRAGValidationError,
)
from .client_explore import LightRAGExploreMixin
from .client_files import LightRAGFilesMixin
from .client_graph import LightRAGGraphMixin
from .client_helpers import (
    _CSHARP_MEMBER_TYPES,
    _CSHARP_ONLY_TYPES,
    _CSHARP_TOP_LEVEL_TYPES,
    _LANGUAGE_VOCAB,
    _NON_SYMBOL_TYPES,
    _PYTHON_MEMBER_TYPES,
    _PYTHON_TOP_LEVEL_TYPES,
    _SIG_CS,
    _SIG_ZIG,
    _ZIG_MEMBER_TYPES,
    _ZIG_ONLY_TYPES,
    _ZIG_TOP_LEVEL_TYPES,
    _as_int,
    _extract_entity_name,
    _find_entity_node,
    _find_entity_node_key,
    _graph_language,
    _graph_languages,
    _member_types,
    _module_qualified_match,
    _node_display_name,
    _safe_entity_data,
    _top_level_types,
)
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


class LightRAGClient(
    LightRAGClientCore,
    LightRAGGraphMixin,
    LightRAGFilesMixin,
    LightRAGExploreMixin,
    LightRAGDeadCodeMixin,
):
    """Client for interacting with LightRAG API."""

    pass
