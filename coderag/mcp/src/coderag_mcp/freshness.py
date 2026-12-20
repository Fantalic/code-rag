"""Index freshness reporting and bounded source-excerpt enrichment."""

import os
import re
import time
from typing import Any, Optional

from .workspace import _norm_path, _workspace_root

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
