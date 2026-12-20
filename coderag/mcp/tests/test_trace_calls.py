"""Tests for the trace_calls caller/callee traversal MCP tool."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from coderag_mcp import server as server_module
from coderag_mcp.client import GraphResponse


def _ctx(workspace: str, session: str) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(
                headers={"x-coderag-workspace": workspace},
                query_params={"session_id": session},
            )
        )
    )


def _write_registry(monkeypatch, tmp_path, workspace: str, root) -> None:
    registry = tmp_path / "projects.json"
    registry.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": workspace,
                        "workspace": workspace,
                        "name": workspace,
                        "path": str(root),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))
    monkeypatch.delenv("CODERAG_SOURCE_ROOT", raising=False)


@pytest.fixture(autouse=True)
def _clear_caches():
    server_module._graph_cache.clear()
    server_module._freshness_cache.clear()
    yield
    server_module._graph_cache.clear()
    server_module._freshness_cache.clear()


class FakeClient:
    """Minimal async client stand-in for trace_calls tests."""

    def __init__(self, base_url: str, graph, status=None):
        self.base_url = base_url
        self._graph = graph
        self._status = status if status is not None else {"state": "idle"}
        self.get_knowledge_graph = AsyncMock(side_effect=self._get_graph)
        self.get_scan_status = AsyncMock(side_effect=self._get_status)

    async def _get_graph(self, label="*", max_depth=3, max_nodes=10000):
        return self._graph

    async def _get_status(self):
        return self._status


def _make_ws(tmp_path, monkeypatch, workspace: str):
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    _write_registry(monkeypatch, tmp_path, workspace, root)
    return root, src


def _write_source(src, name: str):
    path = src / name
    path.write_text(
        f"// {name}\npub fn body() void {{\n    return;\n}}\n",
        encoding="utf-8",
    )
    return path


def _node(name: str, etype: str, path, start: int = 1, end: int = 3) -> dict:
    return {
        "id": name,
        "properties": {
            "entity_type": etype,
            "entity_name": name,
            "description": name,
            "file_path": str(path),
            "start_line": start,
            "end_line": end,
            # Far future so freshly written test files do not look modified.
            "updated_at": 4_000_000_000,
        },
    }


def _edge(src: str, tgt: str, keywords: str = "calls", description: str = "") -> dict:
    return {
        "source": src,
        "target": tgt,
        "properties": {
            "keywords": keywords,
            "description": description or f"{src} {keywords} {tgt}",
            "weight": 1.0,
        },
    }


def _trace_chain(tmp_path, monkeypatch, workspace: str):
    root, src = _make_ws(tmp_path, monkeypatch, workspace)
    files = {
        name: _write_source(src, name)
        for name in (
            "renderer.zig",
            "main.zig",
            "grass.zig",
            "caller_a.zig",
            "helper.zig",
            "related.zig",
        )
    }
    target = "VoxelRenderer.setAlbedoTexture"
    nodes = [
        _node(target, "METHOD", files["renderer.zig"]),
        _node("main", "FUNCTION", files["main.zig"]),
        _node("GrassSandbox.init", "FUNCTION", files["grass.zig"]),
        _node("callerA", "FUNCTION", files["caller_a.zig"]),
        _node("helper", "FUNCTION", files["helper.zig"]),
        _node("related", "FUNCTION", files["related.zig"]),
    ]
    edges = [
        _edge("main", target),
        _edge("GrassSandbox.init", target),
        _edge("callerA", "main"),
        _edge(target, "helper"),
        _edge("related", target, keywords="related", description="semantic noise"),
        _edge(target, "related", keywords="related", description="semantic noise"),
    ]
    return root, files, GraphResponse(nodes=nodes, edges=edges)


@pytest.mark.asyncio
async def test_trace_calls_callers_depth_hops_and_relationships(tmp_path, monkeypatch):
    root, files, graph = _trace_chain(tmp_path, monkeypatch, "ws-trace-callers")
    client = FakeClient("http://fake-trace-callers", graph)
    ctx = _ctx("ws-trace-callers", "sess-trace-callers")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        depth1 = await server_module.trace_calls(
            ctx,
            "VoxelRenderer.setAlbedoTexture",
            direction="callers",
            depth=1,
        )
        depth2 = await server_module.trace_calls(
            ctx,
            "VoxelRenderer.setAlbedoTexture",
            direction="callers",
            depth=2,
        )

    by_name = {e["entity_name"]: e for e in depth1["data"]["entities"]}
    assert set(by_name) == {"GrassSandbox.init", "main"}
    assert by_name["main"]["hop"] == 1
    assert by_name["main"]["direction"] == "caller"
    assert by_name["main"]["file_path"] == str(files["main.zig"])
    assert "1: // main.zig" in by_name["main"]["source_excerpt"]
    assert depth1["metadata"]["caller_count"] == 2
    assert depth1["metadata"]["callee_count"] == 0
    assert depth1["metadata"]["total_entities"] == 2
    assert depth1["metadata"]["total_relationships"] == 2
    assert depth1["freshness"]["stale"] is False
    assert "warning" not in depth1
    rels1 = depth1["data"]["relationships"]
    assert len(rels1) == 2
    assert all(r["hop"] == 1 and r["direction"] == "caller" for r in rels1)
    assert {(r["src_id"], r["tgt_id"]) for r in rels1} == {
        ("main", "VoxelRenderer.setAlbedoTexture"),
        ("GrassSandbox.init", "VoxelRenderer.setAlbedoTexture"),
    }
    assert "related" not in by_name

    by_name2 = {e["entity_name"]: e for e in depth2["data"]["entities"]}
    assert by_name2["main"]["hop"] == 1
    assert by_name2["GrassSandbox.init"]["hop"] == 1
    assert by_name2["callerA"]["hop"] == 2
    assert by_name2["callerA"]["direction"] == "caller"
    assert depth2["metadata"]["caller_count"] == 3
    assert depth2["metadata"]["total_entities"] == 3
    assert depth2["metadata"]["total_relationships"] == 3
    multi_hop = [
        r for r in depth2["data"]["relationships"] if r["src_id"] == "callerA"
    ]
    assert len(multi_hop) == 1
    assert multi_hop[0]["tgt_id"] == "main"
    assert multi_hop[0]["hop"] == 2
    assert multi_hop[0]["direction"] == "caller"


@pytest.mark.asyncio
async def test_trace_calls_callees_and_relation_type_filter(tmp_path, monkeypatch):
    root, files, graph = _trace_chain(tmp_path, monkeypatch, "ws-trace-callees")
    client = FakeClient("http://fake-trace-callees", graph)
    ctx = _ctx("ws-trace-callees", "sess-trace-callees")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        calls = await server_module.trace_calls(
            ctx, "VoxelRenderer.setAlbedoTexture", direction="callees", depth=1
        )
        related = await server_module.trace_calls(
            ctx,
            "VoxelRenderer.setAlbedoTexture",
            direction="callees",
            depth=1,
            relation_type="related",
        )

    entities = calls["data"]["entities"]
    assert [e["entity_name"] for e in entities] == ["helper"]
    assert entities[0]["hop"] == 1
    assert entities[0]["direction"] == "callee"
    assert calls["metadata"]["caller_count"] == 0
    assert calls["metadata"]["callee_count"] == 1
    assert calls["metadata"]["total_entities"] == 1
    rels = calls["data"]["relationships"]
    assert len(rels) == 1
    assert (rels[0]["src_id"], rels[0]["tgt_id"]) == (
        "VoxelRenderer.setAlbedoTexture",
        "helper",
    )
    assert rels[0]["hop"] == 1
    assert rels[0]["direction"] == "callee"

    related_entities = related["data"]["entities"]
    assert [e["entity_name"] for e in related_entities] == ["related"]
    assert related["metadata"]["relation_type"] == "related"


@pytest.mark.asyncio
async def test_trace_calls_both_directions(tmp_path, monkeypatch):
    root, files, graph = _trace_chain(tmp_path, monkeypatch, "ws-trace-both")
    client = FakeClient("http://fake-trace-both", graph)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.trace_calls(
            _ctx("ws-trace-both", "sess-trace-both"),
            "VoxelRenderer.setAlbedoTexture",
            direction="both",
            depth=1,
        )

    entities = result["data"]["entities"]
    assert [e["entity_name"] for e in entities] == [
        "helper",
        "GrassSandbox.init",
        "main",
    ]
    by_name = {e["entity_name"]: e for e in entities}
    assert by_name["helper"]["direction"] == "callee"
    assert by_name["main"]["direction"] == "caller"
    assert result["metadata"]["caller_count"] == 2
    assert result["metadata"]["callee_count"] == 1
    assert result["metadata"]["total_entities"] == 3
    assert result["metadata"]["total_relationships"] == 3
    rel_dirs = [r["direction"] for r in result["data"]["relationships"]]
    assert sorted(rel_dirs) == ["callee", "caller", "caller"]


@pytest.mark.asyncio
async def test_trace_calls_filters_type_and_path(tmp_path, monkeypatch):
    root, src = _make_ws(tmp_path, monkeypatch, "ws-trace-filters")
    main_path = _write_source(src, "main.zig")
    grass_path = _write_source(src, "grass.zig")
    graph = GraphResponse(
        nodes=[
            _node("target", "FUNCTION", main_path),
            _node("main", "FUNCTION", main_path),
            _node("helperConst", "CONST", main_path),
            _node("grass", "FUNCTION", grass_path),
        ],
        edges=[
            _edge("main", "target"),
            _edge("helperConst", "target"),
            _edge("grass", "target"),
        ],
    )
    client = FakeClient("http://fake-trace-filters", graph)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.trace_calls(
            _ctx("ws-trace-filters", "sess-trace-filters"),
            "target",
            direction="callers",
            depth=1,
            path_filter="*main.zig*",
            entity_type="function",
        )

    entities = result["data"]["entities"]
    assert [e["entity_name"] for e in entities] == ["main"]
    assert result["metadata"]["caller_count"] == 1
    assert result["metadata"]["total_entities"] == 1
    assert result["metadata"]["total_relationships"] == 1
    assert result["metadata"]["filters"] == {
        "entity_type": "function",
        "path_filter": "*main.zig*",
    }
    rels = result["data"]["relationships"]
    assert len(rels) == 1
    assert (rels[0]["src_id"], rels[0]["tgt_id"]) == ("main", "target")


@pytest.mark.asyncio
async def test_trace_calls_pagination_and_metadata(tmp_path, monkeypatch):
    root, src = _make_ws(tmp_path, monkeypatch, "ws-trace-pages")
    names = ["alpha", "beta", "gamma"]
    paths = {name: _write_source(src, f"{name}.zig") for name in names}
    graph = GraphResponse(
        nodes=[_node("target", "FUNCTION", paths["alpha"])]
        + [_node(name, "FUNCTION", paths[name]) for name in names],
        edges=[_edge(name, "target") for name in names],
    )
    client = FakeClient("http://fake-trace-pages", graph)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.trace_calls(
            _ctx("ws-trace-pages", "sess-trace-pages"),
            "target",
            direction="callers",
            depth=1,
            page=2,
            per_page=1,
        )

    entities = result["data"]["entities"]
    assert [e["entity_name"] for e in entities] == ["beta"]
    assert "1: // beta.zig" in entities[0]["source_excerpt"]
    pagination = result["pagination"]
    assert pagination["page"] == 2
    assert pagination["per_page"] == 1
    assert pagination["total"] == 3
    assert pagination["total_pages"] == 3
    assert pagination["has_more"] is True
    assert pagination["next_page"] == 3
    assert result["metadata"]["total_relationships"] == 3
    rels = result["data"]["relationships"]
    assert len(rels) == 1
    assert rels[0]["src_id"] == "beta"


@pytest.mark.asyncio
async def test_trace_calls_invalid_direction_and_pagination_return_errors(
    tmp_path, monkeypatch
):
    root, files, graph = _trace_chain(tmp_path, monkeypatch, "ws-trace-errors")
    client = FakeClient("http://fake-trace-errors", graph)
    ctx = _ctx("ws-trace-errors", "sess-trace-errors")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        bad_direction = await server_module.trace_calls(
            ctx, "main", direction="sideways"
        )
        bad_page = await server_module.trace_calls(ctx, "main", page=0)
        bad_per_page = await server_module.trace_calls(ctx, "main", per_page=5000)

    assert bad_direction.get("isError") is True
    assert bad_page.get("isError") is True
    assert bad_per_page.get("isError") is True


@pytest.mark.asyncio
async def test_trace_calls_unknown_target_returns_note_and_freshness(
    tmp_path, monkeypatch
):
    root, src = _make_ws(tmp_path, monkeypatch, "ws-trace-unknown")
    graph = GraphResponse(nodes=[], edges=[])
    client = FakeClient(
        "http://fake-trace-unknown",
        graph,
        status={"state": "scanning", "message": "rescanning"},
    )
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.trace_calls(
            _ctx("ws-trace-unknown", "sess-trace-unknown"), "Ghost"
        )

    assert result["status"] == "success"
    assert result["data"] == {
        "entities": [],
        "relationships": [],
        "chunks": [],
        "references": [],
    }
    metadata = result["metadata"]
    assert metadata["query_mode"] == "trace_calls"
    assert metadata["target"] == "Ghost"
    assert metadata["caller_count"] == 0
    assert metadata["callee_count"] == 0
    assert metadata["total_entities"] == 0
    assert "not found in the graph" in metadata["note"]
    assert "freshness" in metadata["note"]
    assert result["pagination"]["total"] == 0
    assert result["freshness"]["rescan_in_progress"] is True
    assert "rescan in progress: yes" in result["warning"]


@pytest.mark.asyncio
async def test_trace_calls_both_does_not_mix_sibling_callees_at_depth_two(
    tmp_path, monkeypatch
):
    root, src = _make_ws(tmp_path, monkeypatch, "ws-trace-both-depth2")
    names = ["target", "main", "callerA", "helper", "helper2", "sibling"]
    paths = {name: _write_source(src, f"{name}.zig") for name in names}
    graph = GraphResponse(
        nodes=[_node(name, "FUNCTION", paths[name]) for name in names],
        edges=[
            _edge("main", "target"),
            _edge("callerA", "main"),
            _edge("target", "helper"),
            _edge("helper", "helper2"),
            _edge("main", "sibling"),
        ],
    )
    client = FakeClient("http://fake-trace-both-depth2", graph)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.trace_calls(
            _ctx("ws-trace-both-depth2", "sess-trace-both-depth2"),
            "target",
            direction="both",
            depth=2,
        )

    entities = result["data"]["entities"]
    by_name = {e["entity_name"]: e for e in entities}
    assert set(by_name) == {"callerA", "main", "helper", "helper2"}
    assert (by_name["main"]["hop"], by_name["main"]["direction"]) == (1, "caller")
    assert (by_name["callerA"]["hop"], by_name["callerA"]["direction"]) == (
        2,
        "caller",
    )
    assert (by_name["helper"]["hop"], by_name["helper"]["direction"]) == (1, "callee")
    assert (by_name["helper2"]["hop"], by_name["helper2"]["direction"]) == (
        2,
        "callee",
    )
    assert "sibling" not in by_name
    assert result["metadata"]["caller_count"] == 2
    assert result["metadata"]["callee_count"] == 2
    assert result["metadata"]["total_entities"] == 4
    rels = result["data"]["relationships"]
    assert ("main", "sibling") not in {(r["src_id"], r["tgt_id"]) for r in rels}
    assert result["metadata"]["total_relationships"] == 4
