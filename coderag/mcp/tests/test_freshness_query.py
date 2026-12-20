"""Tests for index freshness reporting and query_codebase enrichment."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from coderag_mcp import server as server_module
from coderag_mcp.client import GraphResponse, LightRAGClient
from coderag_mcp.models import EntityExistsResponse, FileDependenciesResponse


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


class FakeClient:
    """Minimal async client stand-in for freshness/query tool tests."""

    def __init__(self, base_url: str, graph, status=None, query_payload=None):
        self.base_url = base_url
        self._graph = graph
        self._status = status if status is not None else {"state": "idle"}
        self._query_payload = query_payload
        self.query_data = AsyncMock(side_effect=self._query_data)
        self.get_knowledge_graph = AsyncMock(side_effect=self._get_graph)
        self.get_scan_status = AsyncMock(side_effect=self._get_status)

    async def _query_data(self, query, mode="mix", only_need_context=False):
        return SimpleNamespace(model_dump=lambda: self._query_payload)

    async def _get_graph(self, label="*", max_depth=3, max_nodes=10000):
        return self._graph

    async def _get_status(self):
        return self._status


@pytest.fixture(autouse=True)
def _clear_caches():
    server_module._graph_cache.clear()
    server_module._freshness_cache.clear()
    yield
    server_module._graph_cache.clear()
    server_module._freshness_cache.clear()


def _stale_workspace(tmp_path):
    """Workspace with an indexed old file a.zig and an unindexed new.zig."""
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True)
    old_mtime = 1_700_000_000.0
    a = src / "a.zig"
    a.write_text("pub fn a() void {}\n", encoding="utf-8")
    os.utime(a, (old_mtime, old_mtime))
    new = src / "new.zig"
    new.write_text("pub fn fresh() void {}\n", encoding="utf-8")
    graph = GraphResponse(
        nodes=[
            {
                "id": "a",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "a",
                    "file_path": str(a),
                    "updated_at": int(old_mtime) + 10,
                },
            }
        ],
        edges=[],
    )
    return root, a, new, graph


@pytest.mark.asyncio
async def test_index_freshness_flags_unindexed_and_scanning(tmp_path, monkeypatch):
    root, a, new, graph = _stale_workspace(tmp_path)
    workspace = "ws-freshness"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-freshness",
        graph=graph,
        status={
            "state": "scanning",
            "stage": "walk",
            "message": "Scanning workspace",
            "updated_at": 123,
        },
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["root"] == str(root)
    assert fresh["indexed_files"] == 1
    assert fresh["unindexed_files"] == ["src/new.zig"]
    assert fresh["unindexed_count"] == 1
    assert fresh["modified_files"] == []
    assert fresh["pending_count"] == 1
    assert fresh["stale"] is True
    assert fresh["rescan_in_progress"] is True
    assert fresh["scan_state"] == "scanning"
    assert fresh["scan_message"] == "Scanning workspace"


@pytest.mark.asyncio
async def test_index_freshness_only_counts_project_roots(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    proj = root / "proj"
    src = proj / "src"
    src.mkdir(parents=True)
    (proj / "build.zig").write_text("// project marker\n", encoding="utf-8")
    old_mtime = 1_700_000_000.0
    os.utime(proj / "build.zig", (old_mtime, old_mtime))
    a = src / "a.zig"
    a.write_text("pub fn a() void {}\n", encoding="utf-8")
    os.utime(a, (old_mtime, old_mtime))
    new = src / "new.zig"
    new.write_text("pub fn fresh() void {}\n", encoding="utf-8")
    notes = root / "notes"
    notes.mkdir()
    (notes / "ignore.py").write_text("print('ignore')\n", encoding="utf-8")
    graph = GraphResponse(
        nodes=[
            {
                "id": "a",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "a",
                    "file_path": str(a),
                    "updated_at": int(old_mtime) + 10,
                },
            },
            {
                "id": "build",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "build",
                    "file_path": str(proj / "build.zig"),
                    "updated_at": int(old_mtime) + 10,
                },
            },
        ],
        edges=[],
    )
    workspace = "ws-project-roots"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-roots", graph=graph, status={"state": "idle"}
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["project_roots"] == ["proj"]
    assert fresh["unindexed_files"] == ["proj/src/new.zig"]
    assert fresh["unindexed_count"] == 1
    assert fresh["indexed_files"] == 2
    assert fresh["stale"] is True


@pytest.mark.asyncio
async def test_index_freshness_flags_modified_since_indexing(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True)
    a = src / "a.zig"
    a.write_text("pub fn a() void {}\n", encoding="utf-8")
    workspace = "ws-modified"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    graph = GraphResponse(
        nodes=[
            {
                "id": "a",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "a",
                    "file_path": str(a),
                    "updated_at": 1_700_000_000,
                },
            }
        ],
        edges=[],
    )
    client = FakeClient(
        base_url="http://fake-modified", graph=graph, status={"state": "idle"}
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["modified_files"] == ["src/a.zig"]
    assert fresh["modified_count"] == 1
    assert fresh["unindexed_files"] == []
    assert fresh["stale"] is True
    assert fresh["rescan_in_progress"] is False


@pytest.mark.asyncio
async def test_index_freshness_orders_pending_newest_first(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True)
    base_mtime = 1_700_000_000.0
    unindexed_names = [f"u{i:02d}.zig" for i in range(6)]
    modified_names = [f"m{i:02d}.zig" for i in range(6)]
    # Alphabetically last, but edited most recently: it must come first.
    newest_name = "zzz_newest.zig"
    all_names = unindexed_names + modified_names + [newest_name]
    for idx, name in enumerate(all_names):
        path = src / name
        path.write_text(f"pub fn f{idx}() void {{}}\n", encoding="utf-8")
        mtime = base_mtime + idx * 10
        os.utime(path, (mtime, mtime))

    nodes = [
        {
            "id": name,
            "properties": {
                "entity_type": "FUNCTION",
                "entity_name": name,
                "file_path": str(src / name),
                # Older than every file mtime, so all modified_* are pending.
                "updated_at": int(base_mtime) - 100,
            },
        }
        for name in modified_names
    ]
    graph = GraphResponse(nodes=nodes, edges=[])
    workspace = "ws-newest-first"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-newest-first", graph=graph, status={"state": "idle"}
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["pending_count"] == 13
    assert fresh["unindexed_files"] == [
        "src/zzz_newest.zig",
        "src/u05.zig",
        "src/u04.zig",
        "src/u03.zig",
        "src/u02.zig",
        "src/u01.zig",
        "src/u00.zig",
    ]
    assert fresh["modified_files"] == [
        "src/m05.zig",
        "src/m04.zig",
        "src/m03.zig",
        "src/m02.zig",
        "src/m01.zig",
        "src/m00.zig",
    ]
    assert fresh["pending_files"] == [
        "src/zzz_newest.zig",
        "src/m05.zig",
        "src/m04.zig",
        "src/m03.zig",
        "src/m02.zig",
        "src/m01.zig",
        "src/m00.zig",
        "src/u05.zig",
        "src/u04.zig",
        "src/u03.zig",
        "src/u02.zig",
        "src/u01.zig",
        "src/u00.zig",
    ]

    warning = server_module._stale_warning(fresh)
    assert "src/zzz_newest.zig" in warning
    assert "13 file(s)" in warning
    assert "rescan in progress: no" in warning
    assert "+3 more" in warning


def _exports_marker_workspace(tmp_path, mtime_marker):
    """Project root with build.zig and src/a.zig; EXPORTS node carries the marker."""
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True)
    build = root / "build.zig"
    build.write_text("// project marker\n", encoding="utf-8")
    a = src / "a.zig"
    a.write_text("pub fn a() void {}\n", encoding="utf-8")
    build_mtime = int(os.path.getmtime(build))
    a_mtime = int(os.path.getmtime(a))
    graph = GraphResponse(
        nodes=[
            {
                "id": "build",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "build",
                    "file_path": str(build),
                    "updated_at": build_mtime + 100,
                },
            },
            {
                "id": "EXPORTS:a.zig",
                "properties": {
                    "entity_type": "EXPORTS",
                    "entity_name": "a.zig",
                    "file_path": str(a),
                    "updated_at": 1000,
                    "description": f"EXPORTS, a.zig [MTIME={mtime_marker(a_mtime)}]",
                },
            },
        ],
        edges=[],
    )
    return root, graph


@pytest.mark.asyncio
async def test_index_freshness_exports_mtime_marker_clears_modified(
    tmp_path, monkeypatch
):
    root, graph = _exports_marker_workspace(tmp_path, lambda mtime: mtime)
    workspace = "ws-exports-marker-current"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-exports-marker-current",
        graph=graph,
        status={"state": "idle"},
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["modified_files"] == []
    assert fresh["stale"] is False


@pytest.mark.asyncio
async def test_index_freshness_exports_mtime_marker_older_flags_modified(
    tmp_path, monkeypatch
):
    root, graph = _exports_marker_workspace(tmp_path, lambda mtime: mtime - 100)
    workspace = "ws-exports-marker-older"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-exports-marker-older",
        graph=graph,
        status={"state": "idle"},
    )

    fresh = await server_module._index_freshness(client, workspace)

    assert fresh["modified_files"] == ["src/a.zig"]
    assert fresh["stale"] is True


@pytest.mark.asyncio
async def test_get_scan_status_success_and_failure():
    client = LightRAGClient(base_url="http://fake-status")
    try:
        client._make_request = AsyncMock(return_value={"state": "idle", "stage": ""})
        assert (await client.get_scan_status())["state"] == "idle"
        client._make_request = AsyncMock(side_effect=RuntimeError("boom"))
        assert await client.get_scan_status() == {}
    finally:
        await client.client.aclose()


@pytest.mark.asyncio
async def test_query_codebase_enriches_entities_filters_relationships(
    tmp_path, monkeypatch
):
    root = tmp_path / "ws"
    src = root / "src"
    src.mkdir(parents=True)
    a = src / "a.zig"
    a.write_text(
        'const std = @import("std");\n'
        "pub fn hello() void {\n"
        "    return;\n"
        "}\n",
        encoding="utf-8",
    )
    mtime = os.path.getmtime(a)
    workspace = "ws-query"
    _write_registry(monkeypatch, tmp_path, workspace, root)

    graph = GraphResponse(
        nodes=[
            {
                "id": "hello",
                "properties": {
                    "entity_type": "FUNCTION",
                    "entity_name": "hello",
                    "file_path": str(a),
                    "start_line": 2,
                    "end_line": 3,
                    "updated_at": int(mtime) + 100,
                },
            }
        ],
        edges=[],
    )
    payload = {
        "status": "success",
        "message": "ok",
        "metadata": {},
        "data": {
            "entities": [
                {
                    "entity_name": "hello",
                    "entity_type": "FUNCTION",
                    "description": "hi",
                },
                {"entity_name": "other", "entity_type": "CLASS", "description": "o"},
            ],
            "relationships": [
                {
                    "src_id": "hello",
                    "tgt_id": "other",
                    "description": "calls",
                    "keywords": "calls",
                    "weight": 0.9,
                },
                {
                    "src_id": "hello",
                    "tgt_id": "Outside",
                    "description": "semantic noise",
                    "keywords": "related",
                    "weight": 0.4,
                },
            ],
            "chunks": [],
            "references": [],
        },
    }
    client = FakeClient(
        base_url="http://fake-query",
        graph=graph,
        status={"state": "idle"},
        query_payload=payload,
    )
    ctx = _ctx(workspace, "sess-query")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(ctx, "hello")

    data = result["data"]
    assert len(data["relationships"]) == 1
    assert data["relationships"][0]["src_id"] == "hello"
    assert data["relationships"][0]["tgt_id"] == "other"
    by_name = {e["entity_name"]: e for e in data["entities"]}
    hello = by_name["hello"]
    assert hello["file_path"] == str(a)
    assert hello["start_line"] == 2
    assert hello["end_line"] == 3
    assert "2: pub fn hello() void {" in hello["source_excerpt"]
    assert "3:     return;" in hello["source_excerpt"]
    assert "source_excerpt" not in by_name["other"]
    assert result["freshness"]["stale"] is False
    assert result["freshness"]["rescan_in_progress"] is False
    assert result["freshness"]["scan_state"] == "idle"
    assert "warning" not in result


def test_enrich_query_entities_context_for_single_line_entity(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    path = src / "config.zig"
    raw = [f"// line {i}" for i in range(1, 61)]
    raw[29] = "const max_health: u32 = 100;"  # line 30
    path.write_text("\n".join(raw) + "\n", encoding="utf-8")

    entities = [
        {"entity_name": "max_health", "entity_type": "CONST"},
    ]
    nodes = {
        "max_health": {
            "properties": {
                "entity_type": "CONST",
                "file_path": str(path),
                "start_line": 30,
                "end_line": 30,
            }
        }
    }

    server_module._enrich_query_entities(entities, nodes, str(tmp_path))

    ent = entities[0]
    excerpt_lines = ent["source_excerpt"].split("\n")
    assert ent["excerpt_start_line"] == 28
    assert ent["excerpt_end_line"] == 38
    assert excerpt_lines[0] == "28: // line 28"
    assert "29: // line 29" in excerpt_lines
    assert "30: const max_health: u32 = 100;" in excerpt_lines
    assert "31: // line 31" in excerpt_lines
    assert excerpt_lines[-1] == "38: // line 38"


def test_enrich_query_entities_excerpt_respects_char_cap(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    path = src / "long.zig"
    raw = [f"line {i:02d} " + "x" * 200 for i in range(1, 40)]
    path.write_text("\n".join(raw) + "\n", encoding="utf-8")

    entities = [
        {"entity_name": "long_const", "entity_type": "CONST"},
    ]
    nodes = {
        "long_const": {
            "properties": {
                "entity_type": "CONST",
                "file_path": str(path),
                "start_line": 10,
                "end_line": 10,
            }
        }
    }

    server_module._enrich_query_entities(entities, nodes, str(tmp_path))

    ent = entities[0]
    excerpt = ent["source_excerpt"]
    excerpt_lines = excerpt.split("\n")
    assert ent["excerpt_start_line"] == 8
    assert len(excerpt) <= 2200
    # The full 8..18 window would exceed the cap, so it must be truncated.
    assert ent["excerpt_end_line"] < 18
    assert ent["excerpt_end_line"] == ent["excerpt_start_line"] + len(excerpt_lines) - 1
    # Every excerpt line number must match the actual file line.
    for entry in excerpt_lines:
        lineno_str, _, text = entry.partition(": ")
        lineno = int(lineno_str)
        assert text == raw[lineno - 1]


@pytest.mark.asyncio
async def test_exists_in_codebase_warns_when_missing_and_stale(tmp_path, monkeypatch):
    root, a, new, graph = _stale_workspace(tmp_path)
    workspace = "ws-exists"
    _write_registry(monkeypatch, tmp_path, workspace, root)

    class ExistsClient(FakeClient):
        async def _check(self, entity_name):
            return EntityExistsResponse(exists=False, entity_name=entity_name)

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.check_entity_exists = AsyncMock(side_effect=self._check)

    client = ExistsClient(
        base_url="http://fake-exists",
        graph=graph,
        status={"state": "scanning", "message": "rescanning"},
    )
    ctx = _ctx(workspace, "sess-exists")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.check_entity_exists(ctx, "Ghost")

    assert result["exists"] is False
    assert result["freshness"]["stale"] is True
    assert result["freshness"]["rescan_in_progress"] is True
    assert "warning" in result
    assert "src/new.zig" in result["warning"]
    assert "rescan in progress: yes" in result["warning"]


@pytest.mark.asyncio
async def test_file_dependencies_not_found_lists_pending_matches(
    tmp_path, monkeypatch
):
    root, a, new, graph = _stale_workspace(tmp_path)
    workspace = "ws-deps"
    _write_registry(monkeypatch, tmp_path, workspace, root)

    class DepsClient(FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.get_file_dependencies = AsyncMock(
                side_effect=lambda file_path: FileDependenciesResponse(
                    file_path=file_path, not_found=True
                )
            )

    client = DepsClient(
        base_url="http://fake-deps",
        graph=graph,
        status={"state": "scanning"},
    )
    ctx = _ctx(workspace, "sess-deps")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.get_file_dependencies(ctx, "src/new.zig")

    assert result["not_found"] is True
    assert result["freshness"]["stale"] is True
    assert "src/new.zig" in result["pending_matching_files"]
    assert "File may not be indexed yet" in result["warning"]


@pytest.mark.asyncio
async def test_index_coverage_includes_freshness(tmp_path, monkeypatch):
    root, a, new, graph = _stale_workspace(tmp_path)
    workspace = "ws-coverage"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-coverage",
        graph=graph,
        status={"state": "idle"},
    )
    ctx = _ctx(workspace, "sess-coverage")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.index_coverage(ctx)

    assert result["freshness"]["stale"] is True
    assert result["freshness"]["unindexed_files"] == ["src/new.zig"]
    assert result["freshness"]["scan_state"] == "idle"


@pytest.mark.asyncio
async def test_get_source_uses_registry_root_without_init_workspace(
    tmp_path, monkeypatch
):
    root = tmp_path / "ws-source"
    src = root / "src"
    src.mkdir(parents=True)
    x = src / "x.zig"
    x.write_text("pub fn x() void {\n    return;\n}\n", encoding="utf-8")
    registry = tmp_path / "projects.json"
    registry.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": "abc123",
                        "name": "GAME_never_seen",
                        "path": str(root),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))
    monkeypatch.delenv("CODERAG_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("SOURCE_ROOT", raising=False)

    graph = GraphResponse(
        nodes=[
            {
                "id": "X",
                "properties": {
                    "entity_name": "X",
                    "entity_type": "FUNCTION",
                    "file_path": str(x),
                    "start_line": 1,
                    "end_line": 2,
                },
            }
        ],
        edges=[],
    )
    client = LightRAGClient(base_url="http://fake-source")
    client.get_knowledge_graph = AsyncMock(return_value=graph)
    ctx = _ctx("GAME_never_seen", "sess-source")
    try:
        with patch.object(server_module, "_get_lightrag_client", return_value=client):
            result = await server_module.get_source(ctx, entity_name="X")
    finally:
        await client.client.aclose()

    assert result["file_path"] == str(x)
    assert result["start_line"] == 1
    assert result["end_line"] == 2
    assert "pub fn x() void {" in result["content"]
    assert "    return;" in result["content"]


@pytest.mark.parametrize(
    "query,target",
    [
        (
            "who calls VoxelRenderer.setAlbedoTexture?",
            "VoxelRenderer.setAlbedoTexture",
        ),
        ("who call Foo.bar.", "Foo.bar"),
        ("callers of Foo.bar", "Foo.bar"),
        ("find callers of Foo.bar", "Foo.bar"),
        ("who references Foo.bar", "Foo.bar"),
        ("how does auth work", ""),
    ],
)
def test_parse_caller_query(query, target):
    assert server_module._parse_caller_query(query) == target


def _caller_graph(tmp_path):
    root = tmp_path / "ws-callers"
    src = root / "src"
    src.mkdir(parents=True)
    files = {}
    for name, text in {
        "renderer.zig": (
            "pub fn setAlbedoTexture(self: *VoxelRenderer, tex: u32) void {\n"
            "    self.albedo = tex;\n"
            "}\n"
        ),
        "main.zig": (
            "pub fn main() !void {\n"
            "    renderer.setAlbedoTexture(3);\n"
            "}\n"
        ),
        "grass.zig": (
            "pub fn init() void {\n"
            "    renderer.setAlbedoTexture(7);\n"
            "}\n"
        ),
    }.items():
        path = src / name
        path.write_text(text, encoding="utf-8")
        files[name] = path
    updated = {name: int(os.path.getmtime(p)) + 100 for name, p in files.items()}
    nodes = [
        {
            "id": "VoxelRenderer.setAlbedoTexture",
            "properties": {
                "entity_type": "METHOD",
                "entity_name": "VoxelRenderer.setAlbedoTexture",
                "file_path": str(files["renderer.zig"]),
                "start_line": 1,
                "end_line": 3,
                "updated_at": updated["renderer.zig"],
            },
        },
        {
            "id": "main",
            "properties": {
                "entity_type": "FUNCTION",
                "entity_name": "main",
                "file_path": str(files["main.zig"]),
                "start_line": 1,
                "end_line": 3,
                "updated_at": updated["main.zig"],
            },
        },
        {
            "id": "GrassSandbox.init",
            "properties": {
                "entity_type": "FUNCTION",
                "entity_name": "GrassSandbox.init",
                "file_path": str(files["grass.zig"]),
                "start_line": 1,
                "end_line": 3,
                "updated_at": updated["grass.zig"],
            },
        },
    ]
    edges = [
        {
            "source": "main",
            "target": "VoxelRenderer.setAlbedoTexture",
            "properties": {
                "keywords": "calls",
                "description": "main calls setAlbedoTexture",
                "weight": 1.0,
                "source_id": "chunk-main",
                "file_path": str(files["main.zig"]),
            },
        },
        {
            "source": "GrassSandbox.init",
            "target": "VoxelRenderer.setAlbedoTexture",
            "properties": {
                "keywords": "calls",
                "description": "GrassSandbox.init calls setAlbedoTexture",
                "weight": 0.8,
                "source_id": "chunk-grass",
                "file_path": str(files["grass.zig"]),
            },
        },
        {
            "source": "GrassSandbox.init",
            "target": "main",
            "properties": {
                "keywords": "related",
                "description": "unrelated semantic noise",
            },
        },
        {
            "source": "main",
            "target": "VoxelRenderer.setAlbedoTexture",
            "properties": {"keywords": "related", "description": "noise"},
        },
    ]
    return root, files, GraphResponse(nodes=nodes, edges=edges)


@pytest.mark.asyncio
async def test_query_codebase_caller_intent_uses_incoming_calls_edges(
    tmp_path, monkeypatch
):
    root, files, graph = _caller_graph(tmp_path)
    workspace = "ws-callers"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-callers", graph=graph, status={"state": "idle"}
    )
    ctx = _ctx(workspace, "sess-callers")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(
            ctx, "who calls VoxelRenderer.setAlbedoTexture?"
        )

    data = result["data"]
    assert result["status"] == "success"
    assert result["metadata"]["query_mode"] == "callers"
    assert result["metadata"]["target"] == "VoxelRenderer.setAlbedoTexture"
    assert result["metadata"]["caller_count"] == 2
    assert "note" not in result["metadata"]
    assert {e["entity_name"] for e in data["entities"]} == {
        "main",
        "GrassSandbox.init",
    }
    by_name = {e["entity_name"]: e for e in data["entities"]}
    assert "1: pub fn main() !void {" in by_name["main"]["source_excerpt"]
    assert "1: pub fn init() void {" in by_name["GrassSandbox.init"]["source_excerpt"]
    assert by_name["main"]["file_path"] == str(files["main.zig"])
    assert by_name["main"]["start_line"] == 1
    assert len(data["relationships"]) == 2
    assert {r["src_id"] for r in data["relationships"]} == {
        "main",
        "GrassSandbox.init",
    }
    assert all(
        r["tgt_id"] == "VoxelRenderer.setAlbedoTexture"
        and r["keywords"] == "calls"
        for r in data["relationships"]
    )
    rel_by_src = {r["src_id"]: r for r in data["relationships"]}
    assert rel_by_src["main"]["source_id"] == "chunk-main"
    assert rel_by_src["main"]["file_path"] == str(files["main.zig"])
    assert rel_by_src["main"]["weight"] == 1.0
    assert data["chunks"] == []
    assert data["references"] == []
    assert result["pagination"]["total"] == 2
    assert result["pagination"]["page"] == 1
    assert result["freshness"]["stale"] is False
    client.query_data.assert_not_awaited()


@pytest.mark.asyncio
async def test_query_codebase_caller_intent_unknown_entity_note(tmp_path, monkeypatch):
    root, files, graph = _caller_graph(tmp_path)
    workspace = "ws-callers-missing"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-callers-missing", graph=graph, status={"state": "idle"}
    )
    ctx = _ctx(workspace, "sess-callers-missing")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(ctx, "who calls Ghost.method")

    assert result["status"] == "success"
    assert result["metadata"]["query_mode"] == "callers"
    assert result["metadata"]["target"] == "Ghost.method"
    assert result["metadata"]["caller_count"] == 0
    assert "not found in the graph" in result["metadata"]["note"]
    assert result["data"] == {
        "entities": [],
        "relationships": [],
        "chunks": [],
        "references": [],
    }
    assert result["pagination"]["total"] == 0
    assert "freshness" in result


@pytest.mark.asyncio
async def test_query_codebase_caller_intent_zero_edges_note(tmp_path, monkeypatch):
    root, files, graph = _caller_graph(tmp_path)
    workspace = "ws-callers-zero"
    _write_registry(monkeypatch, tmp_path, workspace, root)
    client = FakeClient(
        base_url="http://fake-callers-zero", graph=graph, status={"state": "idle"}
    )
    ctx = _ctx(workspace, "sess-callers-zero")
    with patch.object(server_module, "_get_lightrag_client", return_value=client):
        result = await server_module.query_data(ctx, "callers of GrassSandbox.init")

    assert result["status"] == "success"
    assert result["metadata"]["query_mode"] == "callers"
    assert result["metadata"]["caller_count"] == 0
    assert result["metadata"]["note"].startswith(
        "No incoming 'calls' edges recorded for 'GrassSandbox.init'."
    )
    assert result["data"]["entities"] == []
    assert result["data"]["relationships"] == []


@pytest.mark.asyncio
async def test_get_source_resolves_file_when_lines_supplied(tmp_path, monkeypatch):
    """Regression: start_line/end_line supplied without file_path used to skip
    the graph lookup and fail with 'No file_path available'."""
    root = tmp_path / "ws-source"
    src = root / "src"
    src.mkdir(parents=True)
    puppet = src / "puppet.zig"
    puppet.write_text(
        "\n".join(f"// line {i}" for i in range(1, 261)) + "\n", encoding="utf-8"
    )
    registry = tmp_path / "projects.json"
    registry.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": "h",
                        "name": "GAME_never_seen",
                        "path": str(root),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))
    monkeypatch.delenv("CODERAG_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("SOURCE_ROOT", raising=False)

    graph = GraphResponse(
        nodes=[
            {
                "id": "walkPose",
                "properties": {
                    "entity_name": "walkPose",
                    "entity_type": "FUNCTION",
                    "file_path": str(puppet),
                    "start_line": 239,
                    "end_line": 275,
                },
            }
        ],
        edges=[],
    )
    client = LightRAGClient(base_url="http://fake-source-lines")
    client.get_knowledge_graph = AsyncMock(return_value=graph)
    ctx = _ctx("GAME_never_seen", "sess-source-lines")
    try:
        with patch.object(server_module, "_get_lightrag_client", return_value=client):
            result = await server_module.get_source(
                ctx, entity_name="walkPose", start_line=239, end_line=250
            )
    finally:
        await client.client.aclose()

    assert "error" not in result
    assert "error_type" not in result
    assert result["file_path"].endswith("puppet.zig")
    assert result["start_line"] == 239
    assert "// line 239" in result["content"]