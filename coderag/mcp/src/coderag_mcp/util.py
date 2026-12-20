"""Shared helpers: node naming, time cutoffs, source reads, serialization, errors."""

import json
import time
from typing import Any, Optional

from .client import LightRAGError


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
