"""Tests for hybrid lexical ranking and filters in query_codebase."""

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
    """Minimal async client stand-in returning a fixed graph and payload."""

    def __init__(self, base_url: str, graph, payload: dict):
        self.base_url = base_url
        self._graph = graph
        self._payload = payload
        self.query_data = AsyncMock(side_effect=self._query_data)
        self.get_knowledge_graph = AsyncMock(side_effect=self._get_graph)
        self.get_scan_status = AsyncMock(return_value={"state": "idle"})

    async def _query_data(self, query, mode="mix", only_need_context=False):
        return SimpleNamespace(model_dump=lambda: self._payload)

    async def _get_graph(self, label="*", max_depth=3, max_nodes=10000):
        return self._graph


def _setup_workspace(tmp_path, monkeypatch, workspace: str):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True, exist_ok=True)
    _write_registry(monkeypatch, tmp_path, workspace, root)
    return root


def _node(name: str, etype: str, path) -> dict:
    return {
        "id": name,
        "properties": {
            "entity_name": name,
            "entity_type": etype,
            "file_path": str(path),
            "description": "",
            "updated_at": 1_700_000_000,
        },
    }


def _payload(entities: list, relationships: list) -> dict:
    return {
        "status": "success",
        "message": "ok",
        "metadata": {},
        "data": {
            "entities": entities,
            "relationships": relationships,
            "chunks": [],
            "references": [],
        },
    }


@pytest.mark.asyncio
async def test_query_codebase_exact_identifier_outranks_generic_names(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-rank")
    target = root / "src" / "ground_bevel.zig"
    config = root / "src" / "config.zig"
    graph = GraphResponse(
        nodes=[
            _node("NAME", "CONST", config),
            _node("slots", "CONST", config),
            _node("ground_bevel", "FUNCTION", target),
        ],
        edges=[],
    )
    payload = _payload(
        entities=[
            {"entity_name": "NAME", "entity_type": "CONST", "description": "name"},
            {"entity_name": "slots", "entity_type": "CONST", "description": "slots"},
            {
                "entity_name": "ground_bevel",
                "entity_type": "FUNCTION",
                "description": "ground bevel generator",
            },
        ],
        relationships=[],
    )
    payload["metadata"] = {"query_mode": "mix"}
    client = FakeClient("http://fake-rank", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-rank", "sess-rank"), "ground_bevel"
        )

    entities = result["data"]["entities"]
    names = [e["entity_name"] for e in entities]
    assert names == ["ground_bevel", "NAME", "slots"]
    assert result["metadata"]["ranking"] == "lexical-boosted"
    assert result["metadata"]["query_mode"] == "mix"
    assert result["pagination"]["total"] == 3


@pytest.mark.asyncio
async def test_query_codebase_recovers_exact_identifier_from_graph_only(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-recover")
    target = root / "src" / "ground_bevel.zig"
    renderer = root / "src" / "renderer.zig"
    graph = GraphResponse(
        nodes=[
            _node("ground_bevel", "FUNCTION", target),
            _node("renderer", "FUNCTION", renderer),
        ],
        edges=[],
    )
    payload = _payload(
        entities=[
            {
                "entity_name": "renderer",
                "entity_type": "FUNCTION",
                "description": "renderer",
            }
        ],
        relationships=[],
    )
    client = FakeClient("http://fake-recover", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-recover", "sess-recover"), "ground_bevel"
        )

    entities = result["data"]["entities"]
    names = [e["entity_name"] for e in entities]
    assert names[0] == "ground_bevel"
    assert "renderer" in names
    recovered = entities[0]
    assert recovered["entity_type"] == "FUNCTION"
    assert recovered["file_path"] == str(target)
    assert result["pagination"]["total"] == 2


@pytest.mark.asyncio
async def test_query_codebase_filters_by_type_and_path_before_pagination(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-filters")
    bevel = root / "src" / "ground_bevel.zig"
    renderer = root / "src" / "renderer.zig"
    graph = GraphResponse(
        nodes=[
            _node("ground_bevel", "FUNCTION", bevel),
            _node("ground_bevel_impl", "FUNCTION", bevel),
            _node("NAME", "CONST", bevel),
            _node("renderer_init", "FUNCTION", renderer),
        ],
        edges=[],
    )
    payload = _payload(
        entities=[
            {
                "entity_name": "renderer_init",
                "entity_type": "FUNCTION",
                "description": "init",
            },
            {"entity_name": "NAME", "entity_type": "CONST", "description": "name"},
            {
                "entity_name": "ground_bevel",
                "entity_type": "FUNCTION",
                "description": "bevel",
            },
            {
                "entity_name": "ground_bevel_impl",
                "entity_type": "FUNCTION",
                "description": "impl",
            },
        ],
        relationships=[
            {
                "src_id": "ground_bevel",
                "tgt_id": "ground_bevel_impl",
                "description": "kept",
                "keywords": "calls",
                "weight": 1.0,
            },
            {
                "src_id": "ground_bevel",
                "tgt_id": "renderer_init",
                "description": "dropped target",
                "keywords": "calls",
                "weight": 1.0,
            },
            {
                "src_id": "NAME",
                "tgt_id": "ground_bevel",
                "description": "dropped source",
                "keywords": "calls",
                "weight": 1.0,
            },
        ],
    )
    client = FakeClient("http://fake-filters", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-filters", "sess-filters"),
            "ground_bevel",
            per_page=1,
            path_filter="*ground_bevel*",
            entity_type="FUNCTION",
        )

    assert result["pagination"]["total"] == 2
    assert result["pagination"]["total_pages"] == 2
    entities = result["data"]["entities"]
    assert len(entities) == 1
    assert entities[0]["entity_name"] == "ground_bevel"
    rels = result["data"]["relationships"]
    assert len(rels) == 1
    assert (rels[0]["src_id"], rels[0]["tgt_id"]) == (
        "ground_bevel",
        "ground_bevel_impl",
    )
    assert result["metadata"]["filters"] == {
        "entity_type": "FUNCTION",
        "path_filter": "*ground_bevel*",
    }


@pytest.mark.asyncio
async def test_query_codebase_filters_entities_when_graph_unavailable(
    tmp_path, monkeypatch
):
    _setup_workspace(tmp_path, monkeypatch, "ws-nograph")
    payload = _payload(
        entities=[
            {"entity_name": "a", "type": "FUNCTION", "file_path": "src/a.zig"},
            {"entity_name": "b", "type": "CONST", "file_path": "src/b.zig"},
        ],
        relationships=[],
    )
    client = FakeClient("http://fake-nograph", None, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-nograph", "sess-nograph"),
            "search",
            entity_type="function",
            path_filter="src/a",
        )

    entities = result["data"]["entities"]
    assert [e["entity_name"] for e in entities] == ["a"]
    assert result["pagination"]["total"] == 1
    assert result["metadata"]["filters"] == {
        "entity_type": "function",
        "path_filter": "src/a",
    }


@pytest.mark.asyncio
async def test_query_codebase_real_symbols_rank_ahead_of_synthetic_metadata(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-synthetic")
    bevel = root / "src" / "ground_bevel.zig"
    graph = GraphResponse(
        nodes=[
            _node("IMPORT:ground_bevel.zig", "IMPORT", bevel),
            _node("CHANGELOG:src/ground_bevel.zig", "CHANGELOG", bevel),
            _node("EXPORTS:ground_bevel.zig", "EXPORTS", bevel),
            _node("ground_bevel", "FUNCTION", bevel),
            _node("ground_bevel_slots", "CONST", bevel),
            # Graph-only synthetic node that must not be recovered.
            _node("EXPORTS:ground_bevel", "EXPORTS", bevel),
        ],
        edges=[],
    )
    payload = _payload(
        entities=[
            {
                "entity_name": "IMPORT:ground_bevel.zig",
                "entity_type": "IMPORT",
                "description": "imports",
            },
            {
                "entity_name": "CHANGELOG:src/ground_bevel.zig",
                "entity_type": "CHANGELOG",
                "description": "changed",
            },
            {
                "entity_name": "EXPORTS:ground_bevel.zig",
                "entity_type": "EXPORTS",
                "description": "exports",
            },
            {
                "entity_name": "ground_bevel",
                "entity_type": "FUNCTION",
                "description": "ground bevel",
            },
            {
                "entity_name": "ground_bevel_slots",
                "entity_type": "CONST",
                "description": "slots",
            },
        ],
        relationships=[],
    )
    client = FakeClient("http://fake-synthetic", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-synthetic", "sess-synthetic"), "ground_bevel"
        )

    names = [e["entity_name"] for e in result["data"]["entities"]]
    assert names[0] == "ground_bevel"
    assert names.index("ground_bevel_slots") < names.index("IMPORT:ground_bevel.zig")
    assert names.index("ground_bevel_slots") < names.index(
        "CHANGELOG:src/ground_bevel.zig"
    )
    assert names.index("ground_bevel_slots") < names.index("EXPORTS:ground_bevel.zig")
    # Synthetic payload entities stay in the result set (not dropped).
    assert {
        "IMPORT:ground_bevel.zig",
        "CHANGELOG:src/ground_bevel.zig",
        "EXPORTS:ground_bevel.zig",
    }.issubset(set(names))
    assert "EXPORTS:ground_bevel" not in names
    assert result["metadata"]["ranking"] == "lexical-boosted"
    assert result["pagination"]["total"] == 5


@pytest.mark.asyncio
async def test_query_codebase_synthetic_metadata_never_outranks_path_only_real_symbols(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-synthetic-path")
    bevel = root / "src" / "ground_bevel.zig"
    graph = GraphResponse(
        nodes=[
            _node("import:ground_bevel.zig", "IMPORT", bevel),
            _node("CHANGELOG:src/ground_bevel.zig", "CHANGELOG", bevel),
            _node("import:game/ground_bevel.zig", "IMPORT", bevel),
            _node("amount", "FUNCTION", bevel),
            _node("isGround", "CONST", bevel),
        ],
        edges=[],
    )
    payload = _payload(
        entities=[
            {
                "entity_name": "import:ground_bevel.zig",
                "entity_type": "IMPORT",
                "description": "imports",
            },
            {
                "entity_name": "CHANGELOG:src/ground_bevel.zig",
                "entity_type": "CHANGELOG",
                "description": "changed",
            },
            {
                "entity_name": "import:game/ground_bevel.zig",
                "entity_type": "IMPORT",
                "description": "imports",
            },
            {"entity_name": "amount", "entity_type": "FUNCTION", "description": "amount"},
            {"entity_name": "isGround", "entity_type": "CONST", "description": "is ground"},
        ],
        relationships=[],
    )
    client = FakeClient("http://fake-synthetic-path", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-synthetic-path", "sess-synthetic-path"), "ground_bevel"
        )

    names = [e["entity_name"] for e in result["data"]["entities"]]
    real = {"amount", "isGround"}
    synthetic = {
        "import:ground_bevel.zig",
        "CHANGELOG:src/ground_bevel.zig",
        "import:game/ground_bevel.zig",
    }
    assert real.issubset(set(names))
    assert synthetic.issubset(set(names))
    # Real symbols match only via the file path, yet must all rank ahead of
    # synthetic metadata whose names contain the query string.
    assert max(names.index(n) for n in real) < min(names.index(n) for n in synthetic)
    assert result["pagination"]["total"] == 5


@pytest.mark.asyncio
async def test_query_codebase_path_filter_lowers_graph_only_lexical_threshold(
    tmp_path, monkeypatch
):
    root = _setup_workspace(tmp_path, monkeypatch, "ws-path-threshold")
    bevel = root / "src" / "ground_bevel.zig"
    other = root / "src" / "renderer.zig"
    graph = GraphResponse(
        nodes=[
            _node("ground_bevel", "FUNCTION", bevel),
            _node("ground_bevel_const", "CONST", bevel),
            _node("renderer", "FUNCTION", other),
        ],
        edges=[],
    )
    payload = _payload(entities=[], relationships=[])
    client = FakeClient("http://fake-path-threshold", graph, payload)
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            _ctx("ws-path-threshold", "sess-path-threshold"),
            "bevel geometry",
            path_filter="*ground_bevel*",
            entity_type="FUNCTION",
        )

    entities = result["data"]["entities"]
    assert [e["entity_name"] for e in entities] == ["ground_bevel"]
    assert result["pagination"]["total"] == 1
    assert result["metadata"]["filters"] == {
        "path_filter": "*ground_bevel*",
        "entity_type": "FUNCTION",
    }
