"""Tests for registry workspace mapping via _register_workspace."""

import json
import os

import pytest

from coderag_mcp import server as server_module


def _write_registry(path, projects):
    path.write_text(json.dumps({"projects": projects}), encoding="utf-8")


def _read_registry(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_register_workspace_reuses_project_with_matching_path(tmp_path, monkeypatch):
    registry = tmp_path / "projects.json"
    project_dir = tmp_path / "GAME_never_seen"
    project_dir.mkdir()
    _write_registry(
        registry,
        [
            {
                "id": "0a13d737ac5c",
                "name": "GAME_never_seen",
                "path": str(project_dir),
            }
        ],
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))

    result = server_module._register_workspace("GAME_never_seen", str(project_dir))

    assert result == os.path.abspath(str(project_dir))
    data = _read_registry(registry)
    assert len(data["projects"]) == 1
    assert not any(p.get("id") == "GAME_never_seen" for p in data["projects"])
    assert data["projects"][0]["id"] == "0a13d737ac5c"


def test_register_workspace_updates_workspace_for_matching_path(tmp_path, monkeypatch):
    registry = tmp_path / "projects.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _write_registry(
        registry,
        [{"id": "abc123", "name": "proj", "path": str(project_dir)}],
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))

    result = server_module._register_workspace("alias", str(project_dir))

    assert result == os.path.abspath(str(project_dir))
    data = _read_registry(registry)
    assert len(data["projects"]) == 1
    assert data["projects"][0]["id"] == "abc123"
    assert data["projects"][0]["workspace"] == "alias"


def test_register_workspace_rejects_workspace_used_by_another_project(tmp_path, monkeypatch):
    registry = tmp_path / "projects.json"
    other_dir = tmp_path / "other"
    new_dir = tmp_path / "new"
    other_dir.mkdir()
    new_dir.mkdir()
    _write_registry(
        registry,
        [
            {
                "id": "abc123",
                "name": "other-proj",
                "workspace": "taken",
                "path": str(other_dir),
            }
        ],
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))

    with pytest.raises(ValueError, match=r"workspace 'taken' is already used by project 'other-proj'"):
        server_module._register_workspace("taken", str(new_dir))

    data = _read_registry(registry)
    assert len(data["projects"]) == 1


def test_register_workspace_rejects_workspace_collision_on_existing_path(tmp_path, monkeypatch):
    registry = tmp_path / "projects.json"
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    _write_registry(
        registry,
        [
            {"id": "p1", "name": "first", "workspace": "taken", "path": str(first_dir)},
            {"id": "p2", "name": "second", "path": str(second_dir)},
        ],
    )
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))

    with pytest.raises(ValueError, match=r"workspace 'taken' is already used by project 'first'"):
        server_module._register_workspace("taken", str(second_dir))

    data = _read_registry(registry)
    assert len(data["projects"]) == 2
    assert data["projects"][1].get("workspace") is None


def test_register_workspace_adds_new_workspace(tmp_path, monkeypatch):
    registry = tmp_path / "projects.json"
    new_dir = tmp_path / "fresh"
    new_dir.mkdir()
    monkeypatch.setenv("CODERAG_REGISTRY_FILE", str(registry))

    result = server_module._register_workspace("fresh", str(new_dir))

    assert result == os.path.abspath(str(new_dir))
    data = _read_registry(registry)
    assert len(data["projects"]) == 1
    assert data["projects"][0]["id"] == "fresh"
    assert data["projects"][0]["path"] == os.path.abspath(str(new_dir))
