"""Host project registry and source-root resolution helpers."""

import json
import os
import time
from typing import Any, Optional


def _registry_file() -> str:
    configured = os.getenv("CODERAG_REGISTRY_FILE", "").strip()
    return configured or os.path.join(
        os.path.expanduser("~"), ".coderag", "projects.json"
    )


def _read_registry() -> dict:
    try:
        with open(_registry_file(), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, ValueError, TypeError):
        return {}


def _register_workspace(workspace: str, path: str) -> str:
    """Ensure the registry maps `workspace` to `path` without duplicating entries."""
    absolute = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(absolute):
        raise ValueError(f"not a directory: {absolute}")
    data = _read_registry()
    projects = data.setdefault("projects", [])
    if not isinstance(projects, list):
        projects = []
        data["projects"] = projects

    def _normalized_path(entry: dict) -> str:
        raw = (entry or {}).get("path") or ""
        return os.path.normcase(os.path.normpath(raw)) if raw else ""

    def _effective_workspace(entry: dict) -> str:
        return (entry or {}).get("workspace") or (entry or {}).get("name") or ""

    def _assert_workspace_free(candidate_workspace: str, skip=None) -> None:
        for other in projects:
            if other is skip or not isinstance(other, dict):
                continue
            if _effective_workspace(other) == candidate_workspace:
                other_name = other.get("name") or other.get("id") or "?"
                other_path = other.get("path") or "?"
                raise ValueError(
                    f"workspace '{candidate_workspace}' is already used by "
                    f"project '{other_name}' ({other_path})"
                )

    target = os.path.normcase(os.path.normpath(absolute))
    existing = next(
        (p for p in projects if isinstance(p, dict) and _normalized_path(p) == target),
        None,
    )
    if existing is not None:
        # Reuse the project registered for this path instead of adding a
        # duplicate keyed by the workspace name.
        if _effective_workspace(existing) == workspace:
            return absolute
        _assert_workspace_free(workspace, skip=existing)
        existing["workspace"] = workspace
    else:
        _assert_workspace_free(workspace)
        projects.append(
            {
                "id": workspace,
                "name": workspace,
                "path": absolute,
                "workspace": workspace,
                "created_at": int(time.time()),
            }
        )
    os.makedirs(os.path.dirname(_registry_file()), exist_ok=True)
    with open(_registry_file(), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return absolute


def _norm_path(p: str) -> str:
    """Normalize a path for case/separator-insensitive comparisons."""
    return os.path.normcase(os.path.abspath(p))


def _workspace_root(workspace: str) -> Optional[str]:
    """Resolve the source root for `workspace` from env or the host registry."""
    env_root = os.getenv("CODERAG_SOURCE_ROOT", "").strip()
    if env_root and os.path.isdir(env_root):
        return env_root
    try:
        data = _read_registry()
    except (OSError, ValueError, TypeError):
        return None
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, list):
        return None
    for project in projects:
        if not isinstance(project, dict):
            continue
        if (
            (project.get("workspace") or project.get("name")) == workspace
            or project.get("name") == workspace
        ):
            path = project.get("path")
            if isinstance(path, str) and os.path.isdir(path):
                return path
    return None


def _resolve_source_root(workspace: str) -> str:
    """Resolve the session workspace's source root from the host registry.

    Matches the registry entries a normal `coderag scan` writes (id = hash,
    name = workspace) via `_workspace_root`, which also honours
    CODERAG_SOURCE_ROOT. Falls back to the legacy SOURCE_ROOT env var.
    """
    root = _workspace_root(workspace)
    if root:
        return root
    return os.getenv("SOURCE_ROOT", "").strip()
