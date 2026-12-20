"""
MCP server for LightRAG integration — curated tools for AI agent codebase exploration.

The `query` tool (LLM-backed natural-language answer) is kept as a Python function
but is NOT registered with FastMCP — it is reserved for the `coderag` CLI.
All other tools are deterministic (graph walks or LLM-free embedding-based
/query/data search) and stay exposed to AI agents. Tool count is logged at
startup from `mcp_server.list_tools()`.
"""

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Optional

from dotenv import load_dotenv

from mcp.server.fastmcp import Context, FastMCP

from .client import LightRAGAPIError, LightRAGClient, LightRAGError
from .filegraph import edge_endpoints
from .models import AddNoteResponse
from .pagination import MAX_PER_PAGE, normalize_page_args, paginate

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)


def _get_lightrag_url() -> str:
    return os.getenv(
        "LIGHTRAG_URL", os.getenv("LIGHTRAG_BASE_URL", "http://localhost:9621")
    )


def _get_lightrag_client(workspace: str = "") -> LightRAGClient:
    base_url = _get_lightrag_url()
    api_key = os.getenv("LIGHTRAG_API_KEY", None)
    timeout = float(os.getenv("LIGHTRAG_TIMEOUT", "30.0"))
    return LightRAGClient(
        base_url=base_url, api_key=api_key, timeout=timeout, workspace=workspace
    )


mcp_server = FastMCP(
    name="coderag-mcp",
    instructions="LightRAG knowledge graph MCP server for codebase exploration.",
)

# Workspace is session state: each SSE session starts with the bridge's
# workspace and may switch it with set_workspace/init_workspace. A global focus
# file is never written or read.
_session_workspaces: dict[str, str] = {}


def _session_key(ctx: Context) -> str:
    request = ctx.request_context.request
    query = getattr(request, "query_params", {}) or {}
    return str(query.get("session_id") or "default")


def _session_workspace(ctx: Context) -> str:
    """Return the workspace for this session, initialized from the request header."""
    key = _session_key(ctx)
    request = ctx.request_context.request
    headers = getattr(request, "headers", {}) or {}
    offered = str(headers.get("x-coderag-workspace") or "").strip()
    if offered:
        _session_workspaces[key] = offered
    return _session_workspaces.get(key, "")


def _client_for(ctx: Context) -> LightRAGClient:
    return _get_lightrag_client(workspace=_session_workspace(ctx))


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


# --- Index freshness ---------------------------------------------------------
# Agents must be told when the index is stale or a scan/refresh is running,
# and WHICH source files are not reflected in the graph yet (new files not
# indexed, or files modified after their last indexed update).

_SKIP_DIRS = {".git", ".zig-cache", "zig-pkg", "zig-out", "node_modules", ".coderag"}
_SOURCE_EXTS = {".zig", ".cs", ".py"}
_SKIP_EXCERPT_TYPES = {"EXPORTS", "COVERAGE", "IMPORT", "CHANGELOG", "NOTE"}
# Watch-mode refreshes stamp the file mtime into the EXPORTS description;
# LightRAG's node `updated_at` may stay at the older scan time, so this marker
# is the authoritative "last indexed" timestamp for refreshed files.
_EXPORTS_MTIME_RE = re.compile(r"\[MTIME=(\d+)\]")

# Directories never descended into when looking for project roots or source
# files: shared VCS/cache dirs plus common build outputs and virtualenvs.
_PROJECT_SCAN_SKIP_DIRS = _SKIP_DIRS | {
    ".godot",
    "obj",
    "bin",
    ".venv",
    "venv",
    # Archived/retired projects are intentionally not indexed.
    "archive",
    "archives",
}
_PROJECT_MARKER_FILES = {"build.zig", "pyproject.toml"}


def _is_project_root(files: list[str]) -> bool:
    """True when a directory directly holds a project marker file."""
    for fname in files:
        if fname in _PROJECT_MARKER_FILES or fname.lower().endswith(".sln"):
            return True
    return False


def _discover_project_roots(root: str) -> list[str]:
    """Find project root directories under `root`.

    A directory holding `build.zig`, `pyproject.toml` or any `*.sln` file is a
    project root; its subtree is not searched further so caches, packages and
    nested build outputs inside a project are not mistaken for separate
    projects. Only files inside discovered project roots count toward index
    freshness — intentionally unindexed trees outside any project (notes,
    archives, prototypes) are ignored.
    """
    found: list[str] = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _PROJECT_SCAN_SKIP_DIRS]
        if _is_project_root(files):
            found.append(dirpath)
            dirs[:] = []
    return sorted(set(found))


def _collect_source_files(
    root: str, project_roots: list[str]
) -> list[tuple[str, str]]:
    """Return (absolute, root-relative) source files for freshness checks.

    When project roots were discovered, only their source files are walked;
    otherwise fall back to walking `root` itself so markerless repos still
    get freshness reporting.
    """
    if project_roots:
        walks = [(base, _PROJECT_SCAN_SKIP_DIRS) for base in project_roots]
    else:
        walks = [(root, _SKIP_DIRS)]
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base, skip in walks:
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip]
            for fname in files:
                if os.path.splitext(fname)[1].lower() not in _SOURCE_EXTS:
                    continue
                full = os.path.join(dirpath, fname)
                norm = _norm_path(full)
                if norm in seen:
                    continue
                seen.add(norm)
                rel = os.path.relpath(full, root).replace("\\", "/")
                candidates.append((full, rel))
    return candidates

_GRAPH_CACHE_TTL = 2.0
_graph_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_FRESHNESS_CACHE_TTL = 0.0
_freshness_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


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


async def _cached_graph(client: Any, workspace: str) -> Any:
    """Fetch the full graph, cached briefly per (base_url, workspace)."""
    key = (str(getattr(client, "base_url", "") or ""), workspace or "")
    now = time.monotonic()
    cached = _graph_cache.get(key)
    if cached is not None and now - cached[0] < _GRAPH_CACHE_TTL:
        return cached[1]
    graph = await client.get_knowledge_graph(label="*")
    _graph_cache[key] = (time.monotonic(), graph)
    return graph


async def _index_freshness(
    client: Any, workspace: str, graph: Any = None
) -> dict[str, Any]:
    """Compare the indexed graph with the source tree to report staleness.

    Reports files not yet in the graph and files modified after their indexed
    update, plus the host scan state (`/coderag/status`). Callers that already
    hold the full graph may pass it via `graph` to avoid a second fetch.
    Never raises: on failure it returns a best-effort dict carrying an `error`.
    """
    ws = workspace or ""
    key = (str(getattr(client, "base_url", "") or ""), ws)
    now = time.monotonic()
    cached = _freshness_cache.get(key)
    if cached is not None and now - cached[0] < _FRESHNESS_CACHE_TTL:
        return cached[1]

    root: Optional[str] = None
    project_roots: list[str] = []
    project_labels: list[str] = []
    try:
        root = _workspace_root(ws)
        project_roots = _discover_project_roots(root) if root else []
        if root:
            project_labels = [
                os.path.relpath(p, root).replace("\\", "/") for p in project_roots
            ][:20]
        status: dict[str, Any] = {}
        try:
            raw_status = await client.get_scan_status()
            if isinstance(raw_status, dict):
                status = raw_status
        except Exception:
            status = {}
        state = str(status.get("state") or "unknown")
        in_progress = state.lower() == "scanning"

        try:
            if graph is None:
                graph = await _cached_graph(client, ws)
            nodes = getattr(graph, "nodes", None)
            if nodes is None and isinstance(graph, dict):
                nodes = graph.get("nodes")
            file_updated: dict[str, float] = {}
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                props = node.get("properties") or {}
                fp = props.get("file_path") or node.get("file_path") or ""
                if not fp:
                    continue
                norm = _norm_path(str(fp))
                raw_u = props.get("updated_at") or props.get("created_at") or 0
                try:
                    updated = float(raw_u)
                except (TypeError, ValueError):
                    updated = 0.0
                etype = str(props.get("entity_type") or "").upper()
                if etype == "EXPORTS":
                    desc = props.get("description") or node.get("description") or ""
                    match = _EXPORTS_MTIME_RE.search(str(desc))
                    if match:
                        try:
                            updated = max(updated, float(match.group(1)))
                        except (TypeError, ValueError):
                            pass
                if norm not in file_updated or updated > file_updated[norm]:
                    file_updated[norm] = updated
        except Exception as exc:
            result = {
                "workspace": ws,
                "root": root,
                "indexed_files": 0,
                "unindexed_files": [],
                "modified_files": [],
                "pending_files": [],
                "unindexed_count": 0,
                "modified_count": 0,
                "pending_count": 0,
                "stale": in_progress,
                "rescan_in_progress": in_progress,
                "scan_state": state,
                "scan_stage": status.get("stage") or "",
                "scan_message": status.get("message") or "",
                "scan_detail": status.get("detail") or "",
                "scan_updated_at": status.get("updated_at") or 0,
                "project_roots": project_labels,
                "error": str(exc),
            }
            _freshness_cache[key] = (time.monotonic(), result)
            return result

        # Keep (mtime, rel) pairs so callers see the most recently edited
        # files first; tie-break on the relative path for stable ordering.
        unindexed: list[tuple[float, str]] = []
        modified: list[tuple[float, str]] = []
        if root:
            for full, rel in _collect_source_files(root, project_roots):
                norm = _norm_path(full)
                try:
                    mtime = os.path.getmtime(full)
                except OSError:
                    # Unreadable stat: never crash freshness reporting.
                    mtime = 0.0
                if norm not in file_updated:
                    unindexed.append((mtime, rel))
                elif mtime > file_updated[norm] + 3.0:
                    modified.append((mtime, rel))

        def _newest_first(items: list[tuple[float, str]]) -> list[str]:
            return [rel for _mtime, rel in sorted(items, key=lambda i: (-i[0], i[1]))]

        unindexed_paths = _newest_first(unindexed)
        modified_paths = _newest_first(modified)
        pending_paths: list[str] = []
        for rel in _newest_first(unindexed + modified):
            if rel not in pending_paths:
                pending_paths.append(rel)

        result = {
            "workspace": ws,
            "root": root,
            "project_roots": project_labels,
            "indexed_files": len(file_updated),
            "unindexed_files": unindexed_paths[:50],
            "modified_files": modified_paths[:50],
            "pending_files": pending_paths[:50],
            "unindexed_count": len(unindexed),
            "modified_count": len(modified),
            "pending_count": len(unindexed) + len(modified),
            "stale": bool(unindexed or modified),
            "rescan_in_progress": in_progress,
            "scan_state": state,
            "scan_stage": status.get("stage") or "",
            "scan_message": status.get("message") or "",
            "scan_detail": status.get("detail") or "",
            "scan_updated_at": status.get("updated_at") or 0,
        }
        _freshness_cache[key] = (time.monotonic(), result)
        return result
    except Exception as exc:
        return {
            "workspace": ws,
            "root": root,
            "indexed_files": 0,
            "unindexed_files": [],
            "modified_files": [],
            "pending_files": [],
            "unindexed_count": 0,
            "modified_count": 0,
            "pending_count": 0,
            "stale": False,
            "rescan_in_progress": False,
            "scan_state": "unknown",
            "scan_stage": "",
            "scan_message": "",
            "scan_detail": "",
            "scan_updated_at": 0,
            "project_roots": project_labels,
            "error": str(exc),
        }


def _stale_warning(fresh: dict[str, Any]) -> str:
    """Concise agent-facing warning when the index is stale or mid-rescan."""
    unindexed = list(fresh.get("unindexed_files") or [])
    modified = list(fresh.get("modified_files") or [])
    pending = list(fresh.get("pending_files") or (unindexed + modified))
    pending_count = int(fresh.get("pending_count") or len(pending))
    rescan = "yes" if fresh.get("rescan_in_progress") else "no"
    if pending_count:
        shown = pending[:10]
        names = ", ".join(shown)
        if pending_count > len(shown):
            names += f", ... (+{pending_count - len(shown)} more)"
        return (
            f"Index may be stale: {pending_count} file(s) not yet indexed or "
            f"modified since indexing ({names}), rescan in progress: {rescan}. "
            "Wait for the rescan or run `coderag scan` before concluding "
            "something is absent."
        )
    return (
        "Index refresh is currently in progress "
        f"(state={fresh.get('scan_state', 'scanning')}, rescan in progress: "
        f"{rescan}). Wait for the rescan or run `coderag scan` before "
        "concluding something is absent."
    )


def _read_file_lines_cached(path: str, cache: dict[str, list[str]]) -> list[str]:
    """Read a file's lines once per call; missing/unreadable files yield []."""
    if path in cache:
        return cache[path]
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    cache[path] = lines
    return lines


def _enrich_query_entities(
    entities: list[Any],
    nodes_by_name: dict[str, dict[str, Any]],
    root: Optional[str],
) -> None:
    """Attach graph spans, file paths and a bounded source excerpt per entity."""
    file_lines: dict[str, list[str]] = {}
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        name = ent.get("entity_name") or ent.get("name") or ent.get("id") or ""
        node = nodes_by_name.get(str(name)) if name else None
        props = (node or {}).get("properties") or {}
        fp = ent.get("file_path") or props.get("file_path") or ""
        if fp:
            ent["file_path"] = fp
        try:
            sl = int(props.get("start_line") or 0)
        except (TypeError, ValueError):
            sl = 0
        try:
            el = int(props.get("end_line") or 0)
        except (TypeError, ValueError):
            el = 0
        if sl > 0:
            ent["start_line"] = sl
        if el > 0:
            ent["end_line"] = el
        etype = str(
            ent.get("type")
            or ent.get("entity_type")
            or props.get("entity_type")
            or ""
        ).upper()
        if not fp or sl <= 0 or etype in _SKIP_EXCERPT_TYPES:
            continue
        path = str(fp)
        if not os.path.isfile(path) and root:
            candidate = os.path.join(root, path)
            if os.path.isfile(candidate):
                path = candidate
        lines = _read_file_lines_cached(path, file_lines)
        if not lines:
            continue
        # Show a little context around the entity: 2 lines before and at least
        # 8 lines after, bounded by the file and a total window of 32 lines.
        ctx_start = max(1, sl - 2)
        ctx_end = min(len(lines), max(el, sl) + 8, sl + 32)
        if ctx_start > len(lines) or ctx_end < ctx_start:
            continue
        excerpt_lines: list[str] = []
        total_chars = 0
        for lineno in range(ctx_start, ctx_end + 1):
            line = f"{lineno}: {lines[lineno - 1].rstrip()}"
            if excerpt_lines and total_chars + len(line) + 1 > 2200:
                break
            excerpt_lines.append(line)
            total_chars += len(line) + 1
        if excerpt_lines:
            ent["source_excerpt"] = "\n".join(excerpt_lines)
            ent["excerpt_start_line"] = ctx_start
            ent["excerpt_end_line"] = ctx_start + len(excerpt_lines) - 1


@mcp_server.tool(name="set_workspace")
async def set_workspace(workspace: str, ctx: Context) -> dict:
    """Switch this session's graph workspace. The workspace is sent as a header on every LightRAG request and does not affect other sessions. See `coderag --agent-help`."""
    workspace = workspace.strip()
    if not workspace:
        return _error("set_workspace", ValueError("workspace must not be empty"))
    _session_workspaces[_session_key(ctx)] = workspace
    return {"workspace": workspace, "session": _session_key(ctx)}


@mcp_server.tool(name="init_workspace")
async def init_workspace(workspace: str, path: str, ctx: Context) -> dict:
    """Register a workspace→source-root mapping and switch this session to it. Does not change any global focus. See `coderag --agent-help`."""
    workspace = workspace.strip()
    if not workspace:
        return _error("init_workspace", ValueError("workspace must not be empty"))
    try:
        root = _register_workspace(workspace, path)
    except (OSError, ValueError) as exc:
        return _error("init_workspace", exc)
    _session_workspaces[_session_key(ctx)] = workspace
    return {
        "workspace": workspace,
        "source_root": root,
        "session": _session_key(ctx),
    }


# @mcp_server.tool()  # CLI-only: not registered with FastMCP.
async def query(
    query: str,
    mode: str = "hybrid",
    only_need_context: bool = False,
) -> dict:
    raise NotImplementedError(
        "The 'query' natural-language tool is not exposed via MCP. "
        "Use the `coderag` CLI directly."
    )


# @mcp_server.tool()  # Dropped from MCP: redundant with query_codebase.
async def get_related_files(
    query: str,
    mode: str = "hybrid",
    limit: int = 10,
) -> dict:
    raise NotImplementedError(
        "The 'get_related_files' tool was dropped from MCP. "
        "Use query_codebase and read its 'references' field, or a direct file tool."
    )


@mcp_server.tool(name="file_dependencies")
async def get_file_dependencies(
    ctx: Context, file_path: str, page: int = 1, per_page: int = 100
) -> dict:
    """Files that depend on or are depended on by a given file, e.g. "src/Services/OrderService.cs". Includes `freshness` (files not yet indexed / modified since indexing, scan state); when the file is missing and the index is stale, a `warning` and `pending_matching_files` are included. See `coderag --agent-help`.

    Args:
        file_path: Source file path to query.
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.get_file_dependencies(file_path)
    except LightRAGError as e:
        return _error("get_file_dependencies", e)
    except Exception as e:
        return _error("get_file_dependencies", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_file_dependencies", exc)

    data["references"] = data["references"][(page - 1) * per_page : page * per_page]
    data["dependents"] = data["dependents"][(page - 1) * per_page : page * per_page]
    page_items, meta = paginate(data["entities"], page, per_page)
    data["entities"] = page_items
    data["pagination"] = meta
    fresh = await _index_freshness(client, _session_workspace(ctx))
    data["freshness"] = fresh
    if data.get("not_found") and (
        fresh.get("stale") or fresh.get("rescan_in_progress")
    ):
        base = os.path.basename(file_path).lower()
        pending = list(fresh.get("unindexed_files") or []) + list(
            fresh.get("modified_files") or []
        )
        matches = [
            p
            for p in pending
            if base and (p.lower().endswith(base) or base in p.lower())
        ]
        data["pending_matching_files"] = matches
        if matches:
            data["warning"] = (
                "File may not be indexed yet; pending file(s) match: "
                f"{', '.join(matches[:8])}. " + _stale_warning(fresh)
            )
        else:
            data["warning"] = _stale_warning(fresh)
    return data


@mcp_server.tool(name="detect_circular_dependencies")
async def file_dependency_cycles(
    ctx: Context, page: int = 1, per_page: int = 100
) -> dict:
    """Detect circular dependencies in the codebase. See `coderag --agent-help`.

    Args:
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.file_dependency_cycles()
    except LightRAGError as e:
        return _error("file_dependency_cycles", e)
    except Exception as e:
        return _error("file_dependency_cycles", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("file_dependency_cycles", exc)

    count = data["count"]
    page_items, meta = paginate(data["cycles"], page, per_page)
    data["cycles"] = page_items
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def get_file_stats() -> dict:
    """Not exposed as MCP tool. A dedicated `dead_code` tool is planned; see TASK_dead_code_identifier.md."""
    raise NotImplementedError(
        "get_file_stats is not exposed. A dead_code tool is planned for the future."
    )


@mcp_server.tool(name="exists_in_codebase")
async def check_entity_exists(ctx: Context, entity_name: str) -> dict:
    """True if a class, method, interface, property, namespace, or enum is in the codebase by qualified name (e.g. "MyApp.OrderService.PlaceOrder"), or module-qualified name for languages whose analyser emits unqualified members (e.g. "puppet.walkPose" for `walkPose` in `puppet.zig`). Includes `freshness`; adds a `warning` when the entity is missing and the index is stale or a rescan is in progress. See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        result = await client.check_entity_exists(entity_name)
        data = _serialize(result)
        fresh = await _index_freshness(client, _session_workspace(ctx))
        data["freshness"] = fresh
        if not data.get("exists") and (
            fresh.get("stale") or fresh.get("rescan_in_progress")
        ):
            data["warning"] = _stale_warning(fresh)
        return data
    except LightRAGError as e:
        return _error("check_entity_exists", e)
    except Exception as e:
        return _error("check_entity_exists", e)


@mcp_server.tool(name="codebase_overview")
async def get_knowledge_graph(
    ctx: Context,
    max_depth: int = 1,
    view: str = "summary",
    limit: int = 200,
    offset: int = 0,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Overview of the codebase graph. `view="summary"` (default) always reports full-graph counts (total nodes/edges, nodes by type, edges by keyword, files indexed) plus `freshness` (files not yet indexed / modified since indexing and scan state) — start here to size up the codebase. `view="graph"` returns one page of nodes+edges. `max_depth` only affects `view="graph"` (1=top-level types, 2=+members, 3=all); summary always counts the full graph. See `coderag --agent-help`.

    `page`/`per_page` (1-based, default 100) provide uniform pagination.
    Legacy `limit`/`offset` are still accepted: if either differs from its
    default (limit!=200 or offset!=0) the legacy args are authoritative and
    override page/per_page; otherwise offset/limit are derived from page/per_page.
    Summary view has no items to slice; pagination metadata is still reported.
    """
    # Output guard: the full unpaginated dump exceeded 227 KB on a mid-size
    # monorepo and burned agent context; summary-first + pagination keeps
    # responses proportional to what was asked.
    view_norm = (view or "summary").lower()
    if view_norm not in ("summary", "graph"):
        return _error(
            "get_knowledge_graph",
            ValueError(f"Invalid view '{view}'. Must be 'summary' or 'graph'"),
        )
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_knowledge_graph", exc)
    depth = max(1, min(max_depth, 3))

    # Resolve effective legacy limit/offset.
    explicit_legacy = limit != 200 or offset != 0
    if explicit_legacy:
        per_page = min(limit, MAX_PER_PAGE)
        page = max(1, offset // limit + 1) if limit >= 1 else 1
    else:
        offset = (page - 1) * per_page
        limit = per_page

    limit = max(1, min(limit, 1000))
    offset = max(0, offset)

    client = _client_for(ctx)
    try:
        if view_norm == "summary":
            # Summary is a coverage view: always count the full graph, not the
            # depth-filtered slice (which hides functions/fields/relations).
            full = await client.get_knowledge_graph(max_depth=3)
            summary = client.summarize_graph(full, max_depth=3)
            data = _serialize(summary)
            _, meta = paginate(range(data["total_nodes"]), page, per_page)
            data["pagination"] = meta
            data["freshness"] = await _index_freshness(
                client, _session_workspace(ctx), graph=full
            )
            return data
        graph = await client.get_knowledge_graph(max_depth=depth)
        result = client.paginate_graph(
            graph, max_depth=depth, offset=offset, limit=limit
        )
        data = _serialize(result)
        _, meta = paginate(range(data["total_nodes"]), page, per_page)
        data["pagination"] = meta
        return data
    except LightRAGError as e:
        return _error("get_knowledge_graph", e)
    except Exception as e:
        return _error("get_knowledge_graph", e)


# @mcp_server.tool()
async def get_graph_labels(
    node: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Not exposed as MCP tool. Entity/relation type info is available via `get_nodes` and `node_details(view='neighbors'|'relations')`."""
    raise NotImplementedError(
        "codebase_types is not exposed. Use get_nodes(entity_type='class') for a list of "
        "entities of a given type, or node_details(view='neighbors'|'relations') "
        "for type information about a specific node's connections."
    )


@mcp_server.tool(name="attach_note_to_node")
async def add_note_to_entity(ctx: Context, entity_name: str, note_text: str) -> dict:
    """Attach a free-text note to a node to record guidance, observations, or context for future agents. See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        result = await _handle_add_note(client, entity_name, note_text)
        return _serialize(result)
    except LightRAGError as e:
        return _error("add_note_to_entity", e)
    except Exception as e:
        return _error("add_note_to_entity", e)


@mcp_server.tool(name="get_notes")
async def get_notes_for_node(ctx: Context, node_name: str) -> dict:
    """Return all notes attached to a node (most recent first). See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        notes = await _list_notes_for_node(client, node_name)
        return {"node": node_name, "notes": notes, "total": len(notes)}
    except LightRAGError as e:
        return _error("get_notes", e)
    except Exception as e:
        return _error("get_notes", e)


# Thin aliases with agent-friendly names; they call the same handlers.
@mcp_server.tool(name="add_note")
async def add_note_alias(ctx: Context, entity_name: str, note_text: str) -> dict:
    """Alias of attach_note_to_node. See `coderag --agent-help`."""
    return await add_note_to_entity(ctx, entity_name, note_text)


@mcp_server.tool(name="list_notes")
async def list_notes_alias(ctx: Context, entity_name: str) -> dict:
    """Alias of get_notes. See `coderag --agent-help`."""
    return await get_notes_for_node(ctx, entity_name)


# --- Caller-intent fast path -------------------------------------------------
# "who calls X" / "callers of X" are answered directly from the graph's
# incoming `calls` edges instead of noisy vector search.

_CALLER_INTENT_RE = re.compile(
    r"^(?:who\s+calls?|callers?\s+(?:of|for)|find\s+callers?\s+(?:of|for)?|"
    r"who\s+references?)\s+([A-Za-z_][A-Za-z0-9_.:]*)",
    re.IGNORECASE,
)

_CALLERS_NOT_FOUND_NOTE = (
    "Entity '{target}' not found in the graph; the index may be stale "
    "(see freshness)."
)
_CALLERS_NONE_NOTE = (
    "No incoming 'calls' edges recorded for '{target}'. Zig call resolution "
    "is conservative (untyped/dynamic receivers are dropped); try "
    "file_dependencies or query_codebase with the file path."
)


def _parse_caller_query(query: str) -> str:
    """Return the target entity for a caller-intent query, else ""."""
    match = _CALLER_INTENT_RE.match((query or "").strip())
    if not match:
        return ""
    return match.group(1).rstrip("?.:,;")


def _caller_graph_nodes(graph: Any) -> list[dict[str, Any]]:
    nodes = getattr(graph, "nodes", None)
    if nodes is None and isinstance(graph, dict):
        nodes = graph.get("nodes")
    return [n for n in (nodes or []) if isinstance(n, dict)]


def _caller_graph_edges(graph: Any) -> list[dict[str, Any]]:
    edges = getattr(graph, "edges", None)
    if edges is None and isinstance(graph, dict):
        edges = graph.get("edges")
    return [e for e in (edges or []) if isinstance(e, dict)]


def _node_lookup_keys(node: dict[str, Any]) -> set[str]:
    """Every id/name key a graph node can be referenced by."""
    props = node.get("properties") or {}
    keys = {
        node.get("id"),
        node.get("name"),
        _node_name(node),
        props.get("entity_name"),
        props.get("entity_id"),
    }
    return {str(k) for k in keys if k}


def _resolve_caller_target(
    nodes: list[dict[str, Any]], target: str
) -> Optional[dict[str, Any]]:
    """Resolve an exact name/id, else a unique qualified-suffix match."""
    wanted = target.strip().lower()
    if not wanted:
        return None
    suffix = "." + wanted
    suffix_matches: list[dict[str, Any]] = []
    for node in nodes:
        keys = {k.lower() for k in _node_lookup_keys(node)}
        if wanted in keys:
            return node
        if any(k.endswith(suffix) for k in keys):
            suffix_matches.append(node)
    distinct: dict[tuple[str, str], dict[str, Any]] = {}
    for node in suffix_matches:
        distinct[(str(node.get("id") or ""), str(_node_name(node) or ""))] = node
    if len(distinct) == 1:
        return next(iter(distinct.values()))
    return None


def _is_call_edge(edge: dict[str, Any]) -> bool:
    props = edge.get("properties") or {}
    kw = str(props.get("keywords") or edge.get("keywords") or "").lower()
    desc = str(props.get("description") or edge.get("description") or "").lower()
    return "calls" in kw or " calls " in desc


def _collect_callers(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    target_node: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build caller entities + relationships from incoming `calls` edges."""
    target_keys = {k.lower() for k in _node_lookup_keys(target_node)}
    nodes_by_key: dict[str, dict[str, Any]] = {}
    for node in nodes:
        for key in _node_lookup_keys(node):
            nodes_by_key.setdefault(key.lower(), node)

    entities: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    seen_callers: set[str] = set()
    for edge in edges:
        if not _is_call_edge(edge):
            continue
        src, tgt = edge_endpoints(edge)
        if str(tgt).lower() not in target_keys:
            continue
        caller_id = str(src)
        if not caller_id:
            continue
        caller_node = nodes_by_key.get(caller_id.lower())
        props = (caller_node or {}).get("properties") or {}
        caller_name = str(
            (caller_node or {}).get("id")
            or _node_name(caller_node or {})
            or caller_id
        )
        edge_props = edge.get("properties") or {}
        if caller_name not in seen_callers:
            seen_callers.add(caller_name)
            entities.append(
                {
                    "entity_name": caller_name,
                    "entity_type": props.get("entity_type", ""),
                    "description": props.get("description", ""),
                    "source_id": props.get("source_id", ""),
                    "file_path": (
                        props.get("file_path")
                        or (caller_node or {}).get("file_path", "")
                    ),
                    "created_at": (
                        props.get("updated_at") or props.get("created_at") or ""
                    ),
                    "start_line": props.get("start_line", 0),
                    "end_line": props.get("end_line", 0),
                }
            )
        relationships.append(
            {
                "src_id": caller_id,
                "tgt_id": str(tgt),
                "description": edge_props.get("description")
                or edge.get("description", ""),
                "keywords": edge_props.get("keywords")
                or edge.get("keywords", ""),
                "weight": edge_props.get("weight", edge.get("weight", 0)),
                "source_id": edge_props.get("source_id")
                or edge.get("source_id", ""),
                "file_path": edge_props.get("file_path")
                or edge.get("file_path", ""),
            }
        )
    return entities, relationships


async def _query_callers(
    ctx: Context, client: Any, target: str, page: int, per_page: int
) -> dict:
    """Answer a caller-intent query from the graph's incoming `calls` edges."""
    page, per_page = normalize_page_args(page, per_page)
    ws = _session_workspace(ctx)
    graph = await _cached_graph(client, ws)
    root = _workspace_root(ws)
    nodes = _caller_graph_nodes(graph)
    edges = _caller_graph_edges(graph)

    nodes_by_name: dict[str, dict[str, Any]] = {}
    for node in nodes:
        for key in _node_lookup_keys(node):
            nodes_by_name.setdefault(key, node)

    target_node = _resolve_caller_target(nodes, target)
    metadata: dict[str, Any] = {
        "query_mode": "callers",
        "target": target,
        "caller_count": 0,
    }
    entities: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    if target_node is None:
        metadata["note"] = _CALLERS_NOT_FOUND_NOTE.format(target=target)
    else:
        entities, relationships = _collect_callers(nodes, edges, target_node)
        metadata["caller_count"] = len(entities)
        if not entities:
            metadata["note"] = _CALLERS_NONE_NOTE.format(target=target)

    total = len(entities)
    page_entities, pagination = paginate(entities, page, per_page)
    start = (page - 1) * per_page
    page_rels = relationships[start : start + per_page]
    _enrich_query_entities(page_entities, nodes_by_name, root)

    inner = {
        "entities": page_entities,
        "relationships": page_rels,
        "chunks": [],
        "references": [],
    }
    data: dict[str, Any] = {
        "status": "success",
        "message": "Query processed successfully",
        "data": inner,
        "metadata": metadata,
        "pagination": pagination,
    }
    fresh = await _index_freshness(client, ws, graph=graph)
    data["freshness"] = fresh
    if fresh.get("stale") or fresh.get("rescan_in_progress"):
        data["warning"] = _stale_warning(fresh)
    return data


# --- Hybrid lexical ranking and filters for query_codebase -------------------

# Bare identifiers that carry little meaning on their own; demoted unless the
# user's query explicitly asks for that word.
_GENERIC_ENTITY_NAMES = frozenset(
    {
        "name", "names", "value", "values", "id", "ids", "slots", "slot",
        "data", "item", "items", "type", "types", "key", "keys", "index",
        "count", "size", "state", "status", "result", "results", "args", "arg",
        "x", "y", "z", "w", "row", "col", "path", "file", "text", "label",
        "desc", "description", "flags", "enabled", "active", "visible",
        "color", "colour", "time", "speed", "pos", "position", "min", "max",
        "width", "height", "len", "length", "info", "config", "options",
        "list", "map", "set", "node", "root", "parent", "child", "children",
        "source", "target", "src", "dst", "current", "total", "next", "prev",
        "self", "this", "other",
    }
)

# Common English/query filler words ignored when matching query terms.
_QUERY_STOPWORDS = frozenset(
    {
        "a", "an", "the", "of", "to", "in", "on", "at", "by", "for", "from",
        "with", "and", "or", "not", "is", "are", "was", "were", "be", "been",
        "do", "does", "did", "how", "what", "where", "when", "which", "who",
        "why", "can", "could", "should", "would", "will", "find", "show",
        "list", "get", "code", "use", "used", "uses", "into", "about", "all",
        "any", "this", "that", "these", "those", "it", "its",
    }
)

_QUERY_TOKEN_RE = re.compile(r"[a-z_][a-z0-9_./]*|\d+")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"[a-z0-9][A-Z]")

_LEXICAL_WEIGHT_EXACT = 2.0
_LEXICAL_WEIGHT = 0.8
_LEXICAL_STRONG_THRESHOLD = 2.5
_LEXICAL_MAX_ADDED = 100

# Metadata-only entity types that match by filename/path but are not real
# code symbols; penalized/deprioritized unless the query names the type.
_SYNTHETIC_ENTITY_TYPES = frozenset({"CHANGELOG", "EXPORTS", "COVERAGE", "IMPORT"})
_SYNTHETIC_PENALTY = 5.0


def _query_terms(query: str) -> list[str]:
    """Lowercased query terms, dropping common English/query filler words."""
    terms: list[str] = []
    for match in _QUERY_TOKEN_RE.findall((query or "").lower()):
        term = match.strip("._/")
        if not term or term in _QUERY_STOPWORDS or term in terms:
            continue
        terms.append(term)
    return terms


def _is_exact_identifier_query(query: str) -> bool:
    """True for a single identifier-like token (foo_bar, A.B, FooBar, ALLCAPS)."""
    q = (query or "").strip()
    if not q or any(ch.isspace() for ch in q):
        return False
    if any(ch in q for ch in "_./"):
        return True
    if _CAMEL_BOUNDARY_RE.search(q):
        return True
    return len(q) >= 3 and q.isupper() and any(ch.isalpha() for ch in q)


def _identifier_parts(text: str) -> list[str]:
    """Lowercase comparison parts from an identifier (_, ., /, camelCase)."""
    parts: list[str] = []
    for chunk in re.split(r"[^A-Za-z0-9]+", text or ""):
        for part in _CAMEL_SPLIT_RE.split(chunk):
            if part:
                parts.append(part.lower())
    return parts


def _bare_entity_name(name: str) -> str:
    """Last segment of an entity name/id (after '.', '/', or synthetic ':')."""
    text = str(name or "").strip()
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    for sep in ("/", "."):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    return text.strip().lower()


def _lexical_score(
    query: str, name: str, file_path: str = "", description: str = ""
) -> float:
    """Lexical match score between the query and an entity's textual fields."""
    q = (query or "").strip().lower()
    if not q:
        return 0.0
    name_l = str(name or "").lower()
    bare = _bare_entity_name(name)
    path_l = str(file_path or "").replace("\\", "/").lower()
    desc_l = str(description or "").lower()
    score = 0.0
    if q == name_l or q == bare:
        score += 12.0
    if q in name_l:
        score += 6.0
    if path_l and q in path_l:
        score += 4.0
    if desc_l and q in desc_l:
        score += 1.0
    terms = _query_terms(query)
    parts = set(_identifier_parts(name))
    for term in terms:
        if term == name_l or term == bare:
            score += 6.0
        if term in parts:
            score += 3.0
        if term in name_l:
            score += 2.5
        if path_l and term in path_l:
            score += 1.5
        if desc_l and term in desc_l:
            score += 0.4
    if bare in _GENERIC_ENTITY_NAMES and bare not in terms:
        score -= 4.0
    return score


def _entity_names(ent: dict[str, Any]) -> set[str]:
    """Every identifier a payload entity can be referenced by."""
    return {
        str(ent.get(key))
        for key in ("entity_name", "name", "id")
        if ent.get(key)
    }


def _entity_props(
    ent: dict[str, Any], nodes_by_name: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Graph node properties for a payload entity when the graph knows it."""
    name = ent.get("entity_name") or ent.get("name") or ent.get("id") or ""
    node = nodes_by_name.get(str(name)) if name else None
    if node is None:
        return {}
    return node.get("properties") or {}


def _entity_type_upper(
    ent: dict[str, Any], props: dict[str, Any]
) -> str:
    """Entity type from the payload or graph node props, uppercased."""
    return str(
        ent.get("entity_type")
        or ent.get("type")
        or props.get("entity_type")
        or ""
    ).strip().upper()


def _filter_values(entity_type: str) -> set[str]:
    """Parse the comma-separated `entity_type` filter into lowercase values."""
    return {
        part.strip().lower()
        for part in (entity_type or "").split(",")
        if part.strip()
    }


def _passes_filters(
    ent: dict[str, Any],
    props: dict[str, Any],
    type_filters: set[str],
    path_filter: str,
) -> bool:
    """True when an entity matches the optional type and path filters."""
    if type_filters:
        etype = str(
            ent.get("entity_type")
            or ent.get("type")
            or props.get("entity_type")
            or ""
        ).strip().lower()
        if etype not in type_filters:
            return False
    pattern = str(path_filter or "").strip().replace("\\", "/").lower()
    if pattern:
        path = str(ent.get("file_path") or props.get("file_path") or "")
        path_norm = path.replace("\\", "/").lower()
        if not path_norm:
            return False
        if any(ch in pattern for ch in "*?["):
            if not fnmatch.fnmatchcase(path_norm, pattern):
                return False
        elif pattern not in path_norm:
            return False
    return True


def _apply_entity_filters(
    entities: list[Any],
    nodes_by_name: dict[str, dict[str, Any]],
    entity_type: str,
    path_filter: str,
) -> list[Any]:
    """Filter payload entities by type/path without ranking (graph unreachable)."""
    type_filters = _filter_values(entity_type)
    if not type_filters and not str(path_filter or "").strip():
        return entities
    kept: list[Any] = []
    for ent in entities:
        if not isinstance(ent, dict):
            kept.append(ent)
            continue
        props = _entity_props(ent, nodes_by_name)
        if _passes_filters(ent, props, type_filters, path_filter):
            kept.append(ent)
    return kept


def _node_candidate_entity(node: dict[str, Any]) -> dict[str, Any]:
    """Payload-like entity dict built from a graph node."""
    props = node.get("properties") or {}
    return {
        "entity_name": _node_name(node),
        "entity_type": props.get("entity_type") or "",
        "description": props.get("description") or "",
        "source_id": props.get("source_id") or "",
        "file_path": props.get("file_path") or node.get("file_path") or "",
    }


def _rank_and_filter_entities(
    query: str,
    entities: list[Any],
    graph_nodes: list[dict[str, Any]],
    nodes_by_name: dict[str, dict[str, Any]],
    entity_type: str = "",
    path_filter: str = "",
) -> list[Any]:
    """Hybrid semantic+lexical sort with strong graph-only candidate recovery.

    Payload entities keep a semantic base score from their vector rank and are
    never dropped except by explicit filters. Graph-only nodes with a strong
    name/path lexical match are added (capped) so exact identifiers are found
    even when vector search missed them.
    """
    type_filters = _filter_values(entity_type)
    raw_count = max(len(entities), 1)
    weight = _LEXICAL_WEIGHT_EXACT if _is_exact_identifier_query(query) else _LEXICAL_WEIGHT
    query_terms = set(_query_terms(query))

    existing_names: set[str] = set()
    for ent in entities:
        if isinstance(ent, dict):
            existing_names.update(n.lower() for n in _entity_names(ent))

    # (combined_score, original_index, lower_name, entity)
    records: list[tuple[float, int, str, Any]] = []
    for idx, ent in enumerate(entities):
        base = 1.0 - (idx / raw_count) * 0.8
        if not isinstance(ent, dict):
            records.append((base, idx, "", ent))
            continue
        props = _entity_props(ent, nodes_by_name)
        if not _passes_filters(ent, props, type_filters, path_filter):
            continue
        name = str(ent.get("entity_name") or ent.get("name") or ent.get("id") or "")
        etype = _entity_type_upper(ent, props)
        if etype in _SYNTHETIC_ENTITY_TYPES and etype.lower() not in query_terms:
            # Keep synthetic metadata entities in results, but ignore their
            # filename-heavy lexical matches so real symbols always rank above
            # them unless the user explicitly asked for that metadata type.
            score = base - _SYNTHETIC_PENALTY
        else:
            file_path = str(ent.get("file_path") or props.get("file_path") or "")
            description = str(
                ent.get("description") or props.get("description") or ""
            )
            lexical = _lexical_score(query, name, file_path, description)
            score = base + weight * lexical
        records.append((score, idx, name.lower(), ent))

    added: list[tuple[float, dict[str, Any]]] = []
    for node in graph_nodes:
        if not isinstance(node, dict):
            continue
        candidate = _node_candidate_entity(node)
        name = str(candidate.get("entity_name") or "")
        if not name or name.lower() in existing_names:
            continue
        props = node.get("properties") or {}
        if not _passes_filters(candidate, props, type_filters, path_filter):
            continue
        etype = _entity_type_upper(candidate, props)
        if etype in _SYNTHETIC_ENTITY_TYPES and etype.lower() not in query_terms:
            # Never recover synthetic metadata as a graph-only candidate.
            continue
        file_path = candidate.get("file_path", "")
        description = candidate.get("description", "")
        lexical = _lexical_score(query, name, file_path, description)
        # Description-only matches must not pull in unrelated graph nodes.
        name_path_score = _lexical_score(query, name, file_path, "")
        threshold = (
            1.0 if str(path_filter or "").strip() else _LEXICAL_STRONG_THRESHOLD
        )
        if name_path_score < threshold or lexical < threshold:
            continue
        existing_names.add(name.lower())
        added.append((lexical, candidate))

    added.sort(
        key=lambda item: (-item[0], str(item[1].get("entity_name", "")).lower())
    )
    for offset, (lexical, candidate) in enumerate(added[:_LEXICAL_MAX_ADDED]):
        records.append(
            (
                weight * lexical,
                len(entities) + offset,
                str(candidate.get("entity_name", "")).lower(),
                candidate,
            )
        )

    records.sort(key=lambda rec: (-rec[0], rec[1], rec[2]))
    return [rec[3] for rec in records]


@mcp_server.tool(name="query_codebase")
async def query_data(
    ctx: Context,
    query: str,
    page: int = 1,
    per_page: int = 100,
    path_filter: str = "",
    entity_type: str = "",
) -> dict:
    """Semantic vector search over the codebase — no LLM involved: the query is embedded with the configured embedding model and matched against entity/relationship vector stores, then hybrid lexical reranked (exact identifiers boosted, generic names like `name`/`value` demoted unless queried; exact graph identifiers are recovered even when vector search missed them). Returns matching entities (with `file_path`, `start_line`/`end_line`, expanded `source_excerpt` context around the symbol and `excerpt_start_line`/`excerpt_end_line` when known) and relationships filtered to edges between the returned entities; optional `path_filter` (substring, or glob when it contains `*?[`) and `entity_type` (comma-separated, case-insensitive) filter entities before pagination; ranking/filters are reported in `metadata`. Freshness info (files not yet indexed / modified since indexing and whether a rescan is in progress) is attached with a `warning` when stale. Caller-intent queries ("who calls X", "callers of X", "who references X") bypass vector search and answer directly from the graph's incoming `calls` edges. Note: text-chunk hits only exist for prose documents ingested via LLM ingestion — indexed source files live in the graph, not the chunk store; use get_source(entity_name) for exact code lines. See `coderag --agent-help`.

    Pagination: ``page`` (1-based, default 1) and ``per_page`` (default 100,
    max 1000) bound all four result lists.  The ``pagination`` metadata
    describes the ``entities`` list.
    """
    client = _client_for(ctx)
    caller_target = _parse_caller_query(query)
    if caller_target:
        try:
            return await _query_callers(ctx, client, caller_target, page, per_page)
        except LightRAGError as e:
            return _error("query_data", e)
        except Exception as e:
            return _error("query_data", e)
    try:
        result = await client.query_data(query)
        data = _serialize(result)
        try:
            page, per_page = normalize_page_args(page, per_page)
        except ValueError as exc:
            return _error("query_data", exc)

        inner = data.get("data", {})
        if not isinstance(inner, dict):
            inner = {}

        applied_filters: dict[str, str] = {}
        if str(entity_type or "").strip():
            applied_filters["entity_type"] = str(entity_type).strip()
        if str(path_filter or "").strip():
            applied_filters["path_filter"] = str(path_filter).strip()
        if applied_filters:
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                data["metadata"] = metadata
            metadata["filters"] = applied_filters

        ws = _session_workspace(ctx)
        root = _workspace_root(ws)
        graph = None
        try:
            graph = await _cached_graph(client, ws)
        except Exception:
            graph = None

        # Build a name -> graph node lookup for spans, file paths and filters.
        nodes_by_name: dict[str, dict[str, Any]] = {}
        graph_node_list: list[dict[str, Any]] = []
        if graph is not None:
            graph_nodes = getattr(graph, "nodes", None)
            if graph_nodes is None and isinstance(graph, dict):
                graph_nodes = graph.get("nodes")
            for node in graph_nodes or []:
                if not isinstance(node, dict):
                    continue
                graph_node_list.append(node)
                props = node.get("properties") or {}
                for key in (
                    node.get("id"),
                    _node_name(node),
                    props.get("entity_name"),
                    props.get("entity_id"),
                ):
                    if key and str(key) not in nodes_by_name:
                        nodes_by_name[str(key)] = node

        entities_raw = inner.get("entities")
        entities_filtered = False
        if graph is not None and isinstance(entities_raw, list):
            # Hybrid ranking: payload order supplies the semantic base score,
            # lexical matches rerank, and strong graph-only matches are added.
            entities = _rank_and_filter_entities(
                query,
                entities_raw,
                graph_node_list,
                nodes_by_name,
                entity_type=entity_type,
                path_filter=path_filter,
            )
            inner["entities"] = entities
            entities_raw = entities
            entities_filtered = True
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                data["metadata"] = metadata
            metadata["ranking"] = "lexical-boosted"
        elif isinstance(entities_raw, list) and (
            _filter_values(entity_type) or str(path_filter or "").strip()
        ):
            entities = _apply_entity_filters(
                entities_raw, nodes_by_name, entity_type, path_filter
            )
            inner["entities"] = entities
            entities_raw = entities
            entities_filtered = True

        # Only filter relationships when the graph is reachable (or explicit
        # filters narrowed the entity set); otherwise return the raw query
        # payload rather than guessing which relationships are noise.
        if graph is not None or entities_filtered:
            if isinstance(entities_raw, list):
                returned_names: set[str] = set()
                for ent in entities_raw:
                    if not isinstance(ent, dict):
                        continue
                    returned_names.update(_entity_names(ent))
                relationships_raw = inner.get("relationships")
                if isinstance(relationships_raw, list):
                    filtered_rels = []
                    for rel in relationships_raw:
                        if not isinstance(rel, dict):
                            continue
                        src = (
                            rel.get("src_id")
                            or rel.get("source")
                            or rel.get("source_entity")
                        )
                        tgt = (
                            rel.get("tgt_id")
                            or rel.get("target")
                            or rel.get("target_entity")
                        )
                        if src in returned_names and tgt in returned_names:
                            filtered_rels.append(rel)
                    inner["relationships"] = filtered_rels

        # Capture pre-pagination entity count for metadata.
        entities_list = inner.get("entities", [])
        total = len(entities_list) if isinstance(entities_list, list) else 0

        # Slice every list-valued key in the inner data dict.
        for key in ("entities", "relationships", "chunks", "references"):
            if key in inner and isinstance(inner[key], list):
                inner[key], _ = paginate(inner[key], page, per_page)

        # Enrich the paged entities with graph spans and bounded code excerpts.
        if isinstance(inner.get("entities"), list):
            _enrich_query_entities(inner["entities"], nodes_by_name, root)

        data["pagination"] = {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, (total + per_page - 1) // per_page),
            "has_more": page < max(1, (total + per_page - 1) // per_page),
            "next_page": (
                page + 1 if page < max(1, (total + per_page - 1) // per_page) else None
            ),
        }
        fresh = await _index_freshness(client, ws)
        data["freshness"] = fresh
        if fresh.get("stale") or fresh.get("rescan_in_progress"):
            data["warning"] = _stale_warning(fresh)
        return data
    except LightRAGError as e:
        return _error("query_data", e)
    except Exception as e:
        return _error("query_data", e)


_TRACE_DIRECTIONS = {
    "callers": "callers",
    "caller": "callers",
    "incoming": "callers",
    "up": "callers",
    "reverse": "callers",
    "callees": "callees",
    "callee": "callees",
    "outgoing": "callees",
    "down": "callees",
    "forward": "callees",
    "both": "both",
    "all": "both",
}


def _trace_edge_matches(edge: dict[str, Any], relation_type: str) -> bool:
    """True when an edge matches the trace_calls relation type filter."""
    wanted = str(relation_type or "").strip().lower()
    if wanted in ("", "calls", "call"):
        return _is_call_edge(edge)
    if wanted in ("any", "*"):
        return True
    props = edge.get("properties") or {}
    haystack = " ".join(
        str(value)
        for value in (
            props.get("keywords"),
            props.get("description"),
            edge.get("keywords"),
            edge.get("description"),
        )
        if value
    ).lower()
    return wanted in haystack


def _trace_node_key(node: dict[str, Any]) -> str:
    """Canonical lowercase key for a graph node (id preferred, else name)."""
    return str(node.get("id") or _node_name(node) or "").lower()


def _trace_entity(node: dict[str, Any], hop: int, direction: str) -> dict[str, Any]:
    """Neighbor entity dict for trace_calls, mirroring _collect_callers."""
    props = node.get("properties") or {}
    return {
        "entity_name": str(node.get("id") or _node_name(node) or ""),
        "entity_type": props.get("entity_type", ""),
        "description": props.get("description", ""),
        "source_id": props.get("source_id", ""),
        "file_path": props.get("file_path") or node.get("file_path", ""),
        "created_at": props.get("updated_at") or props.get("created_at") or "",
        "start_line": props.get("start_line", 0),
        "end_line": props.get("end_line", 0),
        "hop": hop,
        "direction": direction,
    }


@mcp_server.tool(name="trace_calls")
async def trace_calls(
    ctx: Context,
    entity_name: str,
    direction: str = "both",
    depth: int = 2,
    relation_type: str = "calls",
    path_filter: str = "",
    entity_type: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Traverse call edges from a symbol: `direction` is "callers" (incoming calls), "callees" (outgoing calls), or "both" (default), up to `depth` hops (default 2, clamped 1..5). `relation_type` defaults to "calls" (use "any"/"*" for all edge types, or a keyword substring like "contains"). Optional `path_filter` (normalized substring, or glob when it contains `*?[`) and `entity_type` (comma-separated, case-insensitive) filter returned neighbor symbols. Entities include `hop`, `direction`, `file_path`, spans and source excerpts; results are paginated via page/per_page (default 100, max 1000), with freshness and a stale-index `warning` attached. Related tools: query_codebase (caller-intent shortcut) and node_details (inspect a symbol's details/neighbors). See `coderag --agent-help`."""
    norm_dir = _TRACE_DIRECTIONS.get(str(direction or "").strip().lower())
    if norm_dir is None:
        return _error(
            "trace_calls",
            ValueError(
                f"invalid direction '{direction}'; use callers, callees, or both"
            ),
        )
    try:
        depth = max(1, min(int(depth), 5))
    except (TypeError, ValueError):
        depth = 2
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("trace_calls", exc)

    client = _client_for(ctx)
    try:
        ws = _session_workspace(ctx)
        graph = await _cached_graph(client, ws)
        nodes = _caller_graph_nodes(graph)
        edges = _caller_graph_edges(graph)
        root = _workspace_root(ws)

        nodes_by_name: dict[str, dict[str, Any]] = {}
        nodes_by_key: dict[str, dict[str, Any]] = {}
        for node in nodes:
            for key in _node_lookup_keys(node):
                nodes_by_name.setdefault(str(key), node)
                nodes_by_key.setdefault(str(key).lower(), node)

        metadata: dict[str, Any] = {
            "query_mode": "trace_calls",
            "target": entity_name,
            "direction": norm_dir,
            "depth": depth,
            "relation_type": relation_type,
            "caller_count": 0,
            "callee_count": 0,
            "total_entities": 0,
            "total_relationships": 0,
        }
        applied_filters: dict[str, str] = {}
        if str(entity_type or "").strip():
            applied_filters["entity_type"] = str(entity_type).strip()
        if str(path_filter or "").strip():
            applied_filters["path_filter"] = str(path_filter).strip()
        if applied_filters:
            metadata["filters"] = applied_filters

        entities_all: list[dict[str, Any]] = []
        relationships_all: list[dict[str, Any]] = []
        target_node = _resolve_caller_target(nodes, entity_name)
        if target_node is None:
            metadata["note"] = (
                f"Entity '{entity_name}' not found in the graph; the index may "
                "be stale (see freshness)."
            )
        else:
            # Traversal entries: (neighbor_node, raw_src, raw_tgt, edge).
            incoming: dict[
                str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
            ] = {}
            outgoing: dict[
                str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
            ] = {}
            for edge in edges:
                if not _trace_edge_matches(edge, relation_type):
                    continue
                src_raw, tgt_raw = edge_endpoints(edge)
                src_node = nodes_by_key.get(str(src_raw).lower())
                tgt_node = nodes_by_key.get(str(tgt_raw).lower())
                if src_node is None or tgt_node is None:
                    continue
                incoming.setdefault(_trace_node_key(tgt_node), []).append(
                    (src_node, str(src_raw), str(tgt_raw), edge)
                )
                outgoing.setdefault(_trace_node_key(src_node), []).append(
                    (tgt_node, str(src_raw), str(tgt_raw), edge)
                )

            target_key = _trace_node_key(target_node)

            def _traverse_branch(
                direction_tag: str,
                adjacency: dict[
                    str, list[tuple[dict[str, Any], str, str, dict[str, Any]]]
                ],
            ) -> tuple[
                list[tuple[int, str, dict[str, Any]]],
                list[tuple[dict[str, Any], str]],
            ]:
                """Single-direction BFS from the target through `adjacency`.

                Callers use only incoming edges and callees only outgoing edges,
                so the two branches never mix when direction is "both".
                """
                visited: set[str] = {
                    str(key).lower() for key in _node_lookup_keys(target_node)
                }
                visited.add(target_key)
                frontier: list[tuple[str, dict[str, Any]]] = [
                    (target_key, target_node)
                ]
                branch_neighbors: list[tuple[int, str, dict[str, Any]]] = []
                branch_rels: list[tuple[dict[str, Any], str]] = []
                branch_seen: set[tuple[str, str, str]] = set()
                for hop in range(1, depth + 1):
                    if not frontier:
                        break
                    next_frontier: list[tuple[str, dict[str, Any]]] = []
                    for cur_key, _cur_node in frontier:
                        for entry in adjacency.get(cur_key, []):
                            neighbor_node, src_raw, tgt_raw, edge = entry
                            neighbor_key = _trace_node_key(neighbor_node)
                            edge_props = edge.get("properties") or {}
                            keywords = edge_props.get("keywords") or edge.get(
                                "keywords", ""
                            )
                            rel = {
                                "src_id": src_raw,
                                "tgt_id": tgt_raw,
                                "description": edge_props.get("description")
                                or edge.get("description", ""),
                                "keywords": keywords,
                                "weight": edge_props.get(
                                    "weight", edge.get("weight", 0)
                                ),
                                "source_id": edge_props.get("source_id")
                                or edge.get("source_id", ""),
                                "file_path": edge_props.get("file_path")
                                or edge.get("file_path", ""),
                                "hop": hop,
                                "direction": direction_tag,
                            }
                            rel_key = (src_raw, tgt_raw, str(keywords))
                            if rel_key not in branch_seen:
                                branch_seen.add(rel_key)
                                branch_rels.append((rel, neighbor_key))
                            if neighbor_key in visited:
                                continue
                            visited.add(neighbor_key)
                            visited.update(
                                str(key).lower()
                                for key in _node_lookup_keys(neighbor_node)
                            )
                            branch_neighbors.append(
                                (hop, direction_tag, neighbor_node)
                            )
                            next_frontier.append((neighbor_key, neighbor_node))
                    frontier = next_frontier
                return branch_neighbors, branch_rels

            branches: list[
                tuple[
                    str,
                    dict[
                        str,
                        list[tuple[dict[str, Any], str, str, dict[str, Any]]],
                    ],
                ]
            ] = []
            if norm_dir in ("callers", "both"):
                branches.append(("caller", incoming))
            if norm_dir in ("callees", "both"):
                branches.append(("callee", outgoing))

            # Union the directional branches; an entity found by both keeps
            # its lower hop (caller branch wins ties).
            neighbor_by_key: dict[str, tuple[int, str, dict[str, Any]]] = {}
            rel_records: list[tuple[dict[str, Any], str]] = []
            rel_seen: set[tuple[str, str, str]] = set()
            for direction_tag, adjacency in branches:
                branch_neighbors, branch_rels = _traverse_branch(
                    direction_tag, adjacency
                )
                for rel, neighbor_key in branch_rels:
                    rel_key = (
                        rel["src_id"],
                        rel["tgt_id"],
                        str(rel["keywords"]),
                    )
                    if rel_key not in rel_seen:
                        rel_seen.add(rel_key)
                        rel_records.append((rel, neighbor_key))
                for hop, dir_tag, node in branch_neighbors:
                    node_key = _trace_node_key(node)
                    existing = neighbor_by_key.get(node_key)
                    if existing is None or hop < existing[0] or (
                        hop == existing[0]
                        and dir_tag == "caller"
                        and existing[1] != "caller"
                    ):
                        neighbor_by_key[node_key] = (hop, dir_tag, node)
            neighbors = list(neighbor_by_key.values())

            type_filters = _filter_values(entity_type)
            kept: list[tuple[int, str, dict[str, Any], str]] = []
            for hop, direction_tag, node in neighbors:
                candidate = _trace_entity(node, hop, direction_tag)
                props = node.get("properties") or {}
                if not _passes_filters(candidate, props, type_filters, path_filter):
                    continue
                kept.append((hop, direction_tag, candidate, _trace_node_key(node)))
            kept.sort(
                key=lambda item: (
                    item[0],
                    item[1],
                    str(item[2].get("entity_name", "")).lower(),
                )
            )
            entities_all = [item[2] for item in kept]
            kept_keys = {item[3] for item in kept}
            for rel, neighbor_key in rel_records:
                if neighbor_key in kept_keys:
                    relationships_all.append(rel)

        metadata["caller_count"] = sum(
            1 for ent in entities_all if ent.get("direction") == "caller"
        )
        metadata["callee_count"] = sum(
            1 for ent in entities_all if ent.get("direction") == "callee"
        )
        metadata["total_entities"] = len(entities_all)
        metadata["total_relationships"] = len(relationships_all)

        page_entities, pagination = paginate(entities_all, page, per_page)
        rel_start = (page - 1) * per_page
        page_rels = relationships_all[rel_start : rel_start + per_page]
        _enrich_query_entities(page_entities, nodes_by_name, root)

        fresh = await _index_freshness(client, ws, graph=graph)
        result: dict[str, Any] = {
            "status": "success",
            "message": "Query processed successfully",
            "data": {
                "entities": page_entities,
                "relationships": page_rels,
                "chunks": [],
                "references": [],
            },
            "metadata": metadata,
            "pagination": pagination,
            "freshness": fresh,
        }
        if fresh.get("stale") or fresh.get("rescan_in_progress"):
            result["warning"] = _stale_warning(fresh)
        return result
    except LightRAGError as e:
        return _error("trace_calls", e)
    except Exception as e:
        return _error("trace_calls", e)


@mcp_server.tool(name="index_coverage")
async def index_coverage(ctx: Context) -> dict:
    """Disclose what the indexer did and did NOT index: per-project file counts, skipped files with reasons, and scan timestamps — so silent coverage gaps become visible. Also reports `freshness`: files not yet indexed or modified since indexing, plus whether a scan/refresh is currently in progress. Requires a scan with COVERAGE reporting (coderag >= current). See `coderag --agent-help`."""
    client = _client_for(ctx)
    try:
        graph = await client.get_knowledge_graph(label="*")
    except LightRAGError as e:
        return _error("index_coverage", e)
    except Exception as e:
        return _error("index_coverage", e)

    projects: list[dict[str, Any]] = []
    for node in graph.nodes:
        props = node.get("properties") or {}
        if (props.get("entity_type") or "").upper() != "COVERAGE":
            continue
        raw = props.get("description") or ""
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"project": _node_name(node), "parse_error": raw[:200]}
        # Surface the scan timestamp in readable form alongside the raw
        # epoch value so freshness is obvious without a conversion.
        if isinstance(payload, dict) and payload.get("scanned_at"):
            try:
                payload["scanned_at_utc"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(payload["scanned_at"]))
                )
            except (TypeError, ValueError, OSError):
                pass
        projects.append(payload)
    projects.sort(key=lambda p: str(p.get("project", "")))
    total_skipped = sum(len(p.get("skipped") or []) for p in projects)
    return {
        "projects": projects,
        "project_count": len(projects),
        "total_files_skipped": total_skipped,
        "freshness": await _index_freshness(client, _session_workspace(ctx)),
        "hint": (
            "No COVERAGE records found means the last scan predates coverage "
            "reporting — re-run 'coderag scan' to populate."
            if not projects
            else "Files listed under 'skipped' are NOT in the graph; "
            "'scanned_at_utc' is when the last scan that produced these "
            "records ran."
        ),
    }


@mcp_server.tool(name="what_changed")
async def what_changed(
    ctx: Context,
    hours: float = 24.0,
    since: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """List recent index changes (added/removed/updated symbols per file) from CHANGELOG records written by watch-mode re-scans. `hours` windows back from now; `since` (ISO like 2026-08-23T10:00:00Z or epoch seconds) overrides `hours` when given. See `coderag --agent-help`.

    Args:
        hours: Hours back from now (default 24).
        since: ISO timestamp or epoch seconds to override `hours`.
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        graph = await client.get_knowledge_graph(label="*")
    except LightRAGError as e:
        return _error("what_changed", e)
    except Exception as e:
        return _error("what_changed", e)

    cutoff = _resolve_cutoff(hours=hours, since=since)
    changes: list[dict[str, Any]] = []
    for node in graph.nodes:
        props = node.get("properties") or {}
        if (props.get("entity_type") or "").upper() != "CHANGELOG":
            continue
        entry_ts = _entry_timestamp(props.get("description") or "")
        if cutoff is not None and entry_ts is not None and entry_ts < cutoff:
            continue
        fp = node.get("file_path") or props.get("file_path", "")
        try:
            payload = json.loads(props.get("description") or "{}")
        except json.JSONDecodeError:
            payload = {"parse_error": (props.get("description") or "")[:200]}
        changes.append(
            {"file_path": fp, "changed_at": payload.get("changed_at"), **payload}
        )
    changes.sort(key=lambda c: str(c.get("changed_at") or ""), reverse=True)
    total = len(changes)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("what_changed", exc)

    page_items, meta = paginate(changes, page, per_page)
    return {
        "changes": page_items,
        "total": total,
        "cutoff": since if since else (f"now-{hours}h" if cutoff else None),
        "hint": (
            "No CHANGELOG records yet — they are written by watch-mode "
            "(coderag mcp) re-scans after this feature shipped."
            if not changes
            else ""
        ),
        "pagination": meta,
    }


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


@mcp_server.tool(name="get_source")
async def get_source(
    ctx: Context,
    entity_name: str = "",
    file_path: str = "",
    start_line: int = 0,
    end_line: int = 0,
    max_lines: int = 120,
) -> dict:
    """Read exact source lines for an entity using its indexed span — turns a graph hit into a surgical read without leaving coderag. `entity_name` resolves exactly first, then by unique qualified suffix or module-qualified name (e.g. "puppet.walkPose", "camp_view.Bunny.playback"). The source root follows this session's workspace; SOURCE_ROOT is a fallback. See `coderag --agent-help`."""
    root = _resolve_source_root(_session_workspace(ctx))
    if not root:
        return _error(
            "get_source",
            RuntimeError(
                f"No source root available for workspace "
                f"'{_session_workspace(ctx)}'. Register it with "
                "init_workspace(workspace, path) or set SOURCE_ROOT."
            ),
        )
    client = _client_for(ctx)
    try:
        # Resolve the entity's file (and any missing span) whenever the caller
        # didn't supply a complete file_path + line range. Passing entity_name
        # together with start_line/end_line used to skip the lookup and fail
        # with "No file_path available".
        if entity_name and (not file_path or not (start_line and end_line)):
            graph = await client.get_knowledge_graph(label="*")
            node = client.find_entity(graph, entity_name)
            if node is None:
                if not file_path:
                    return _error(
                        "get_source", LookupError(f"Entity '{entity_name}' not found")
                    )
            else:
                props = node.get("properties") or {}
                if not file_path:
                    file_path = (
                        node.get("file_path") or props.get("file_path") or file_path
                    )
                if not start_line:
                    start_line = int(props.get("start_line") or 0)
                if not end_line:
                    end_line = int(props.get("end_line") or 0)
    except LightRAGError as e:
        return _error("get_source", e)
    except Exception as e:
        return _error("get_source", e)

    if not file_path:
        return _error("get_source", ValueError("No file_path available"))

    try:
        snippet = _read_source_lines(root, file_path, start_line, end_line, max_lines)
    except (OSError, ValueError) as e:
        return _error("get_source", e)
    return {
        "file_path": file_path,
        "start_line": snippet["start"],
        "end_line": snippet["end"],
        "total_lines_in_file": snippet["total"],
        "truncated": snippet["truncated"],
        "content": snippet["content"],
    }


# @mcp_server.tool()
async def get_entity_neighbors(entity_name: str) -> dict:
    """Not exposed as MCP tool. 1-hop neighbors are available via `node_details(view="neighbors")`."""
    raise NotImplementedError(
        "node_neighbors is not exposed. Use node_details(entity_name, view='neighbors')."
    )


@mcp_server.tool(name="node_details")
async def get_node_details(
    ctx: Context,
    entity_name: str,
    view: str = "details",
    relation_type: str = "",
    depth: int = 2,
    limit: int = 50,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Unified node lookup with per-view response shapes: "details" (default; entity + incoming/outgoing relations, depth-filtered via structural keywords), "relations" (only edges touching the node, optional `relation_type` filter), "neighbors" (1-hop neighbor entities + connecting edges, capped by `limit`, totals + `truncated` flag included). Names resolve exactly first, then unique qualified suffix (e.g. "Snake.Tile" finds "Ns.Snake.Tile"), then unique module-qualified name (e.g. "puppet.walkPose" finds `walkPose` in `puppet.zig`). See `coderag --agent-help`.

    Pagination: ``page`` (1-based, default 1) and ``per_page`` (default 100,
    max 1000) apply to all list-valued keys.  The legacy ``limit`` parameter
    is authoritative when explicitly set (not the default 50): it overrides
    ``per_page``, forces page 1, and retains the old 200-item cap.  The
    ``pagination`` metadata describes the primary list chosen from
    ``neighbors``, ``relations``, ``incoming_relations``, ``outgoing_relations``.
    """
    # Validate pagination args; the legacy branch is handled after.
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_node_details", exc)

    # Resolve client-side limit.
    if limit != 50:
        # Explicit legacy cap — authoritative, overrides pagination.
        per_page = min(limit, MAX_PER_PAGE)
        page = 1
        client_limit = max(1, min(limit, 200))
    elif view == "neighbors":
        # Page 2+ needs enough data from the client to slice.
        client_limit = min(page * per_page, MAX_PER_PAGE)
    else:
        client_limit = per_page

    client = _client_for(ctx)
    try:
        result = await client.get_node_details(
            entity_name=entity_name,
            view=view,
            relation_type=relation_type,
            depth=depth,
            limit=client_limit,
        )
        data = _serialize(result)
    except LightRAGError as exc:
        return _error("get_node_details", exc)
    except Exception as exc:
        return _error("get_node_details", exc)

    # Paginate all list-valued keys present in the response.
    # Priority for primary list: neighbors > relations > incoming > outgoing.
    list_keys = ("neighbors", "relations", "incoming_relations", "outgoing_relations")

    # Capture the pre-pagination length of the primary list.
    primary_length = 0
    for key in list_keys:
        if key in data:
            primary_length = len(data[key])
            break

    for key in list_keys:
        if key in data and isinstance(data[key], list):
            data[key], _ = paginate(data[key], page, per_page)

    # Build pagination metadata from the primary list, preserving its
    # pre-pagination total length.
    primary = None
    for key in list_keys:
        if key in data:
            primary = data[key]
            break
    if primary is None:
        primary = []
    _, meta = paginate(primary, page, per_page)
    meta["total"] = primary_length
    meta["total_pages"] = max(1, (primary_length + per_page - 1) // per_page)
    meta["has_more"] = page < meta["total_pages"]
    meta["next_page"] = page + 1 if meta["has_more"] else None
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def list_entities_by_type(
    entity_type: str,
    node: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Not exposed as MCP tool. Superseded by `get_nodes` (filter by anything)."""
    raise NotImplementedError(
        "nodes_by_type is not exposed. Use get_nodes(entity_type='class', "
        "connected_to='Foo.Bar') instead — get_nodes combines type/name/file/connection filters."
    )


@mcp_server.tool(name="get_nodes")
async def get_nodes(
    ctx: Context,
    entity_type: str = "",
    name: str = "",
    file_path: str = "",
    connected_to: str = "",
    file_match: str = "auto",
    limit: int = 100,
    offset: int = 0,
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Filter nodes by any combination of:
    `entity_type` (stored type name; omit to include all types — exact values depend on the analyser and a graph may span multiple languages),
    `name` (substring, or module-qualified name like `puppet.walkPose`),
    `file_path` (+ `file_match`: "auto" default = exact path or path-boundary suffix so "main.zig" matches "src/main.zig" but not "src/bake_main.zig"; "contains" for substring matching; "exact" for normalized full-path equality),
    `connected_to` (only nodes touching this one).
    Empty/omitted filters are no-ops; all filters AND-combine. Paginated via `limit`/`offset` (legacy) or `page`/`per_page` (1-based, default 100). If either legacy arg differs from its default (limit!=100 or offset!=0) it is authoritative and overrides page/per_page; otherwise offset/limit are derived from page/per_page. Entities include `start_line`/`end_line` source spans when known. See `coderag --agent-help`.
    """
    client = _client_for(ctx)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("get_nodes", exc)

    # Resolve effective legacy limit/offset.
    explicit_legacy = limit != 100 or offset != 0
    if explicit_legacy:
        per_page = min(limit, MAX_PER_PAGE)
        page = max(1, offset // limit + 1) if limit >= 1 else 1
    else:
        offset = (page - 1) * per_page
        limit = per_page

    result = await client.get_nodes(
        entity_type=entity_type,
        name=name,
        file_path=file_path,
        connected_to=connected_to,
        file_match=file_match,
        limit=limit,
        offset=offset,
    )
    data = _serialize(result)
    _, meta = paginate(range(data["total"]), page, per_page)
    data["pagination"] = meta
    return data


@mcp_server.tool(name="dead_code")
async def find_dead_code(
    ctx: Context,
    min_age_days: int = 0,
    entity_type: str = "",
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """Find symbols that are unreferenced and not exported from their file; useful for cleanup suggestions. `min_age_days` filters by file modification time (0 = all). `entity_type` restricts by the stored entity type (case-insensitive, omit for all types — exact values depend on the analyser). See `coderag --agent-help`.

    Args:
        min_age_days: File age filter (default 0 = all).
        entity_type: Entity type filter (default = all types).
        page: 1-based page number (default 1).
        per_page: Items per page, 1-1000 (default 100).
    """
    client = _client_for(ctx)
    try:
        result = await client.find_dead_code(
            min_age_days=min_age_days,
            entity_type=entity_type,
        )
    except LightRAGError as e:
        return _error("find_dead_code", e)
    except Exception as e:
        return _error("find_dead_code", e)

    data = _serialize(result)
    try:
        page, per_page = normalize_page_args(page, per_page)
    except ValueError as exc:
        return _error("find_dead_code", exc)

    total = data["total"]
    page_items, meta = paginate(data["entities"], page, per_page)
    data["entities"] = page_items
    data["pagination"] = meta
    return data


# @mcp_server.tool()
async def get_entities_in_file(file_path: str) -> dict:
    """Not exposed as MCP tool. Superseded by `get_nodes(file_path=...)` which uses substring matching (more robust on Windows paths)."""
    raise NotImplementedError(
        "nodes_in_file is not exposed. Use get_nodes(file_path='OrderService.cs') instead."
    )


# @mcp_server.tool()
async def search_entities(
    pattern: str, entity_type: str = None, limit: int = 50
) -> dict:
    """Not exposed as MCP tool yet — usefulness is TBD (use query_codebase or get_nodes instead)."""
    raise NotImplementedError(
        "search_entities is not exposed as an MCP tool. "
        "Use query_codebase or nodes_by_type instead."
    )


async def _handle_add_note(
    client: LightRAGClient, entity_name: str, note_text: str
) -> AddNoteResponse:
    exists_resp = await client.check_entity_exists(entity_name)
    if not exists_resp.exists:
        return AddNoteResponse(
            status="error",
            entity_name=entity_name,
            message=f"Entity '{entity_name}' not found in the knowledge graph",
        )

    ts_ms = int(time.time() * 1000)
    ts_hash = hashlib.sha256(f"{entity_name}:{ts_ms}:{note_text}".encode()).hexdigest()[
        :6
    ]
    iso_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_ms / 1000.0))
    note_entity_name = f"note:{ts_ms}:{ts_hash}"

    entity_data = {
        "description": f"[agent annotation @ {iso_ts}] {note_text}",
        "entity_type": "NOTE",
        "keywords": ["note", "annotation", "agent"],
        "source_id": "coderag-mcp",
    }
    create_resp = await client.create_entity(note_entity_name, entity_data)
    if create_resp.status != "success" and "success" not in create_resp.message.lower():
        return AddNoteResponse(
            status="error",
            entity_name=entity_name,
            message=f"Failed to create note entity: {create_resp.message}",
        )

    relation_data = {
        "description": f"Annotation attached at {iso_ts}",
        "keywords": "has_note,annotation",
        "weight": 1.0,
    }
    relation_resp = await client.create_relation(
        entity_name, note_entity_name, relation_data
    )

    return AddNoteResponse(
        status="success",
        entity_name=entity_name,
        note_entity_name=note_entity_name,
        note_text=note_text,
        relationship_created=relation_resp.created,
        message="Note entity created and linked via HAS_NOTE relationship",
    )


async def _list_notes_for_node(
    client: LightRAGClient, node_name: str
) -> list[dict[str, Any]]:
    """Walk the graph for HAS_NOTE edges pointing to `node_name`.

    Returns NOTE entities sorted newest-first by their sortable name prefix
    (note:{timestamp_ms}:...).
    """
    graph = await client.get_knowledge_graph(label="*")
    note_names: set[str] = set()
    for edge in graph.edges:
        src = edge.get("source") or edge.get("src_id") or ""
        tgt = edge.get("target") or edge.get("tgt_id") or ""
        kw = str(edge.get("properties", {}).get("keywords", "")).lower()
        if "has_note" not in kw:
            continue
        # attach_note_to_node creates  annotated --HAS_NOTE--> note ;
        # accept the reverse direction too so legacy/other writers still list.
        if tgt == node_name:
            note_names.add(src)
        elif src == node_name:
            note_names.add(tgt)

    notes: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for n in graph.nodes:
        props = n.get("properties") or {}
        name = props.get("entity_name") or n.get("id") or n.get("name") or ""
        if name in note_names:
            by_name[name] = {
                "note_entity_name": name,
                "description": props.get("description", ""),
                "created_at": _extract_iso_timestamp(
                    name, props.get("description", "")
                ),
            }
    for name in sorted(note_names, reverse=True):
        if name in by_name:
            notes.append(by_name[name])
    return notes


def _extract_iso_timestamp(note_name: str, description: str) -> str:
    """Best-effort ISO timestamp from note name (preferred) or description."""
    try:
        if note_name.startswith("note:"):
            parts = note_name.split(":")
            if len(parts) >= 2:
                ts_ms = int(parts[1])
                return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_ms / 1000.0))
    except (ValueError, IndexError):
        pass
    if "[agent annotation @ " in description:
        try:
            return description.split("[agent annotation @ ", 1)[1].split("]", 1)[0]
        except IndexError:
            pass
    return ""


# @mcp_server.tool()
async def get_relation_detail(entity_name: str, relation_type: str = "") -> dict:
    """Not exposed as MCP tool. Relations are available via `node_details(view="relations")`."""
    raise NotImplementedError(
        "node_relations is not exposed. Use node_details(entity_name, view='relations', "
        "relation_type='...') for relations involving a node."
    )


# @mcp_server.tool()
async def find_related_files(entity_or_file: str) -> dict:
    """Not exposed as MCP tool. Use `get_nodes(connected_to=...)` for entities touching X, then group by `file_path` to derive the related-files view."""
    raise NotImplementedError(
        "find_related_files is not exposed. Use get_nodes(connected_to='X') and group by "
        "file_path to find files related to X."
    )


# @mcp_server.tool()
async def get_interface_methods(interface_name: str) -> dict:
    """Not exposed as MCP tool. Interface method info is available via `node_details(view='details'|'neighbors')`."""
    raise NotImplementedError(
        "get_interface_methods is not exposed. Use node_details(view='details'|'neighbors') "
        "to inspect interface members and implementing classes."
    )


def _node_name(node: dict[str, Any]) -> str:
    """Display name of a graph node (entity_name > name > id)."""
    props = node.get("properties") or {}
    return props.get("entity_name") or node.get("name") or node.get("id") or ""


def _resolve_cutoff(hours: float, since: str) -> Optional[float]:
    """Epoch-seconds cutoff from an explicit `since` or an `hours` window."""
    since = (since or "").strip()
    if since:
        # Epoch seconds first, then ISO-8601.
        try:
            return float(since)
        except ValueError:
            pass
        try:
            from datetime import datetime, timezone

            iso = since.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            raise ValueError(
                f"Invalid since '{since}'. Use epoch seconds or ISO-8601 "
                "(e.g. 2026-08-23T10:00:00Z)"
            )
    if hours and hours > 0:
        return time.time() - hours * 3600.0
    return None


def _entry_timestamp(description: str) -> Optional[float]:
    """Extract 'changed_at' epoch seconds from a CHANGELOG JSON description."""
    try:
        payload = json.loads(description)
    except json.JSONDecodeError:
        return None
    raw = payload.get("changed_at")
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _read_source_lines(
    root: str,
    file_path: str,
    start_line: int,
    end_line: int,
    max_lines: int,
) -> dict[str, Any]:
    """Read a line range from a workspace file, guarded against path escape.

    Line numbers are 1-based inclusive; when no span is given the head of the
    file (up to max_lines) is returned so callers always get bounded output.
    """
    from pathlib import Path, PurePosixPath, PureWindowsPath

    root_path = Path(root).resolve()
    candidate = (
        PureWindowsPath(file_path) if "\\" in file_path else PurePosixPath(file_path)
    )
    full = (root_path / str(candidate)).resolve()
    if root_path != full and root_path not in full.parents:
        raise ValueError(f"Refusing to read outside SOURCE_ROOT: {file_path}")
    if not full.is_file():
        raise FileNotFoundError(f"'{file_path}' not found under SOURCE_ROOT='{root}'")

    text = full.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)

    lo = max(1, int(start_line or 1))
    hi = min(total, int(end_line) if end_line else total)
    hi = min(hi, lo + max_lines - 1)
    truncated = (
        (int(end_line or total)) > hi
        or total > max_lines
        and (int(start_line or 1) == 1 and int(end_line or 0) == 0)
    )
    content = "\n".join(lines[lo - 1 : hi])
    return {
        "start": lo,
        "end": hi,
        "total": total,
        "truncated": truncated or hi < min(total, int(end_line or total)),
        "content": content,
    }


def _serialize(result: Any) -> dict:
    if hasattr(result, "model_dump"):
        return result.model_dump()
    if hasattr(result, "dict"):
        return result.dict()
    if isinstance(result, (list, tuple)):
        return {"results": list(result)}
    return {"result": str(result)}


def _error(tool_name: str, error: Exception) -> dict:
    details = {
        "tool": tool_name,
        "error_type": type(error).__name__,
        "message": str(error),
    }
    if isinstance(error, LightRAGError):
        details["status_code"] = str(error.status_code) if error.status_code else "N/A"
    return {
        "content": [{"type": "text", "text": json.dumps(details, indent=2)}],
        "isError": True,
    }


async def main() -> None:
    load_dotenv()
    tool_names = sorted(t.name for t in await mcp_server.list_tools())
    logger.info(
        f"Starting LightRAG MCP server ({len(tool_names)} tools), "
        f"LightRAG URL: {_get_lightrag_url()}"
    )
    logger.debug(f"Registered tools: {tool_names}")

    try:
        await mcp_server.run_stdio_async()
    except KeyboardInterrupt:
        logger.info("Server shutdown requested")
    finally:
        logger.info("LightRAG MCP server shut down")


if __name__ == "__main__":
    asyncio.run(main())
