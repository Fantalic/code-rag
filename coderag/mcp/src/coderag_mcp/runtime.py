"""Runtime state for the codeRAG MCP server: logging, client factory, sessions."""

import logging
import os

from mcp.server.fastmcp import Context, FastMCP

from .client import LightRAGClient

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
    try:
        from . import server as server_module

        factory = getattr(
            server_module, "_get_lightrag_client", _get_lightrag_client
        )
    except Exception:
        factory = _get_lightrag_client
    return factory(workspace=_session_workspace(ctx))
