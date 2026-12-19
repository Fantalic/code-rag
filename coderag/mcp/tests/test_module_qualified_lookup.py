"""Tests for module-qualified entity lookup (e.g. 'puppet.walkPose').

Some analysers (Zig) emit free functions without a module prefix, so agents
address them as '<file stem>.<name>'. These tests cover the shared resolver,
the get_nodes name filter and the exists_in_codebase fallback.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from coderag_mcp import server as server_module
from coderag_mcp.client import (
    GraphResponse,
    LightRAGClient,
    _find_entity_node,
)


def _puppet_node(fp: str = "E:/proj/src/game/puppet.zig") -> dict:
    return {
        "id": "walkPose",
        "properties": {
            "entity_name": "walkPose",
            "entity_type": "FUNCTION",
            "file_path": fp,
        },
    }


def _bunny_node() -> dict:
    return {
        "id": "Bunny.playback",
        "properties": {
            "entity_name": "Bunny.playback",
            "entity_type": "CONST",
            "file_path": "E:/proj/src/game/camp_view.zig",
        },
    }


def _graph(nodes: list[dict]) -> GraphResponse:
    return GraphResponse(nodes=nodes, edges=[])


def test_module_qualified_resolves_free_function():
    g = _graph([_puppet_node(), _bunny_node()])
    assert _find_entity_node(g, "puppet.walkPose") is g.nodes[0]


def test_module_qualified_resolves_qualified_member():
    g = _graph([_puppet_node(), _bunny_node()])
    assert _find_entity_node(g, "camp_view.Bunny.playback") is g.nodes[1]
    # A longer path ending in the same module also resolves.
    assert _find_entity_node(g, "game.camp_view.Bunny.playback") is g.nodes[1]


def test_module_qualified_ambiguous_returns_none():
    other = _puppet_node("E:/proj/src/other/puppet.zig")
    g = _graph([_puppet_node(), other])
    assert _find_entity_node(g, "puppet.walkPose") is None


def test_module_qualified_no_file_path_does_not_match():
    node = {
        "id": "walkPose",
        "properties": {"entity_name": "walkPose", "entity_type": "FUNCTION"},
    }
    g = _graph([node])
    assert _find_entity_node(g, "puppet.walkPose") is None


def test_module_qualified_requires_module_and_name_parts():
    g = _graph([_puppet_node()])
    assert _find_entity_node(g, "walkPose") is g.nodes[0]  # exact match
    assert _find_entity_node(g, "puppet") is None


@pytest.mark.asyncio
async def test_get_nodes_name_filter_matches_module_qualified():
    g = _graph([_puppet_node(), _bunny_node()])
    client = LightRAGClient(base_url="http://fake-qualified-nodes")
    client.get_knowledge_graph = AsyncMock(return_value=g)

    result = await client.get_nodes(name="puppet.walkPose")

    assert result.total == 1
    assert result.entities[0].name == "walkPose"


@pytest.mark.asyncio
async def test_exists_in_codebase_uses_module_qualified_fallback():
    g = _graph([_puppet_node()])
    client = LightRAGClient(base_url="http://fake-qualified-exists")
    client._make_request = AsyncMock(
        return_value={"exists": False, "entity_name": "puppet.walkPose"}
    )
    client.get_knowledge_graph = AsyncMock(return_value=g)
    client.get_scan_status = AsyncMock(return_value={"state": "idle"})

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(
                headers={"x-coderag-workspace": "ws-qualified"},
                query_params={"session_id": "sess-qualified"},
            )
        )
    )
    server_module._graph_cache.clear()
    server_module._freshness_cache.clear()
    try:
        with patch.object(server_module, "_get_lightrag_client", return_value=client):
            result = await server_module.check_entity_exists(ctx, "puppet.walkPose")
    finally:
        server_module._graph_cache.clear()
        server_module._freshness_cache.clear()

    assert result["exists"] is True
    assert result["entity_name"] == "walkPose"


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_name", ["puppet.walkPose", "walkPose"])
async def test_get_entity_details_depth2_relations_module_qualified(lookup_name):
    """Regression: depth<3 incoming/outgoing filtering must compare against
    resolved endpoint names, not the raw caller-provided name."""
    g = GraphResponse(
        nodes=[_puppet_node()],
        edges=[
            {
                "source": "main",
                "target": "walkPose",
                "properties": {
                    "source": "main",
                    "target": "walkPose",
                    "keywords": "calls",
                    "description": "main calls walkPose",
                },
            }
        ],
    )
    client = LightRAGClient(base_url="http://fake-details")
    client.get_knowledge_graph = AsyncMock(return_value=g)

    result = await client.get_entity_details(lookup_name, depth=2)

    assert len(result.relations) == 1
    assert len(result.incoming_relations) == 1
    assert result.incoming_relations[0].source_entity == "main"
    assert len(result.outgoing_relations) == 0
