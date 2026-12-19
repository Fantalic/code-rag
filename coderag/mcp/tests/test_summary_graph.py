"""
Tests for codebase_overview(view="summary") full-graph counts.

The summary view must report the full graph's node/edge counts, not only
the depth-1 top-level types. These tests cover both the client-side
tally (`summarize_graph`) and the server-side fetch that feeds it.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from coderag_mcp import server as server_module
from coderag_mcp.client import LightRAGClient
from coderag_mcp.models import GraphResponse, GraphSummaryResponse

CTX = SimpleNamespace(
    request_context=SimpleNamespace(
        request=SimpleNamespace(
            headers={},
            query_params={"session_id": "test-session"},
        )
    )
)


def _full_graph() -> GraphResponse:
    """Small Zig-like graph: top-level STRUCT, member FUNCTION, field CONST."""
    return GraphResponse(
        nodes=[
            {
                "id": "lib.Tile",
                "name": "lib.Tile",
                "properties": {
                    "entity_type": "STRUCT",
                    "entity_name": "lib.Tile",
                    "file_path": "src/tile.zig",
                },
            },
            {
                "id": "lib.Tile.draw",
                "name": "lib.Tile.draw",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "lib.Tile.draw",
                    "file_path": "src/tile.zig",
                },
            },
            {
                "id": "lib.Tile.size",
                "name": "lib.Tile.size",
                "properties": {
                    "entity_type": "CONST",
                    "entity_name": "lib.Tile.size",
                    "file_path": "src/world.zig",
                },
            },
        ],
        edges=[
            {
                "source": "lib.Tile",
                "target": "lib.Tile.draw",
                "properties": {"keywords": "member, defines"},
            },
            {
                "source": "lib.Tile",
                "target": "lib.Tile.size",
                "properties": {"keywords": "member, defines"},
            },
        ],
    )


class TestSummarizeGraph:
    """Client-side full-graph tally."""

    def test_counts_all_node_types_edges_and_files(self):
        client = LightRAGClient()
        summary = client.summarize_graph(_full_graph(), max_depth=3)

        assert summary.total_nodes == 3
        assert summary.total_edges == 2
        assert summary.nodes_by_type == {"CONST": 1, "FUNCTION": 1, "STRUCT": 1}
        assert summary.files_indexed == 2

    def test_all_nodes_overrides_node_counts_while_edges_follow_graph(self):
        """Backward-compatible path: caller passed a depth-filtered graph
        plus the unfiltered node list."""
        client = LightRAGClient()
        full = _full_graph()
        depth1_graph = GraphResponse(nodes=[full.nodes[0]], edges=[])

        summary = client.summarize_graph(
            depth1_graph, max_depth=1, all_nodes=full.nodes
        )

        assert summary.total_nodes == 3
        assert summary.nodes_by_type == {"CONST": 1, "FUNCTION": 1, "STRUCT": 1}
        assert summary.total_edges == 0
        assert summary.files_indexed == 2


class TestSummaryViewFetchesFullGraph:
    """Server-side wrapper: summary always counts the whole graph."""

    @pytest.mark.asyncio
    async def test_summary_view_passes_full_graph_at_depth_three(self):
        full = _full_graph()
        mock_client = MagicMock()
        mock_client.get_knowledge_graph = AsyncMock(return_value=full)
        mock_client.summarize_graph = MagicMock(
            return_value=GraphSummaryResponse(
                max_depth=3,
                total_nodes=3,
                total_edges=2,
                nodes_by_type={"CONST": 1, "FUNCTION": 1, "STRUCT": 1},
                edges_by_keyword={"member, defines": 2},
                files_indexed=2,
            )
        )
        with patch.object(
            server_module, "_get_lightrag_client", return_value=mock_client
        ):
            result = await server_module.get_knowledge_graph(
                CTX, view="summary", max_depth=1
            )

        mock_client.get_knowledge_graph.assert_awaited_once_with(max_depth=3)
        mock_client.summarize_graph.assert_called_once_with(full, max_depth=3)
        assert result["total_nodes"] == 3
        assert result["total_edges"] == 2
        assert result["nodes_by_type"] == {"CONST": 1, "FUNCTION": 1, "STRUCT": 1}
        assert result["pagination"]["total"] == 3
