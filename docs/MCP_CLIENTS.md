# Wiring MCP Clients

> Connect your AI agent to codeRAG's knowledge graph. codeRAG exposes deterministic
> MCP tools over SSE on the host (`:9622`); the `coderag mcp <dir>` command bridges them
> to stdio for desktop agents. Each bridge session is scoped to one workspace.

---

## 1. The transport model

```
Your agent (stdio MCP client)
        │
        ▼
coderag mcp <project-dir>      ← Go binary on the host, stdio↔SSE bridge
        │  (also starts the file watcher in the background)
        ▼  SSE
coderag-mcp (host :9622)       ← FastMCP server, session workspaces
        ▼  HTTP
lightrag-server (Docker :9621) ← the actual knowledge graph
```

`coderag mcp` does three things at once:

1. Ensures Docker services are healthy (starts them if needed).
2. Starts the file watcher in the background, so the graph is always fresh.
3. Bridges stdio JSON-RPC → SSE and back, so any stdio MCP client "just works".
4. Declares the project workspace in the `X-Coderag-Workspace` SSE request header.

---

## 2. Session workspaces

The MCP server keeps workspace state **per SSE session**, not globally. The bridge
sends the workspace with every request, and the server forwards it to LightRAG as
`X-Coderag-Workspace`. Two agents can therefore explore two different projects at
the same time without swapping each other's graph.

- `set_workspace(workspace)` switches only the calling session.
- `init_workspace(workspace, path)` registers a workspace→source-root mapping and
  switches the session; it is needed before `get_source` for a workspace that was
  not opened by `coderag mcp <dir>`.
- No focus file is written by any MCP tool.

For a browser UI pinned to one workspace, run `coderag ui` from that project
directory (it resolves the workspace from the registry and opens the browser), or
`coderag ui serve <workspace>` for an explicit workspace without browser launch
(default `http://127.0.0.1:9624`). The UI has no workspace selector and rejects
`?workspace=` overrides.

---

## 3. opencode

opencode runs a command as an MCP server. In your `opencode.json` (or global config):

```json
{
  "mcpServers": {
    "coderag": {
      "type": "stdio",
      "command": "coderag",
      "args": ["mcp", "C:\\path\\to\\myproject"]
    }
  }
}
```

opencode launches `coderag mcp <dir>`, which starts the services, starts the watcher,
and serves the tools. Restart opencode (or reconnect MCP) after editing the config.

## 4. Claude Desktop

In `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "coderag": {
      "command": "coderag",
      "args": ["mcp", "/path/to/myproject"]
    }
  }
}
```

Restart Claude Desktop. Ask it to call the tools by intent (e.g. "use
`node_details` on `OrderService`"). Claude Desktop connects over stdio, so the
`coderag mcp` bridge is exactly what it needs.

## 5. Cursor

Cursor supports MCP servers from its settings:

1. Open **Cursor Settings → MCP → Add new MCP server**.
2. Type: **command**.
3. Command:

   ```
   coderag mcp C:\path\to\myproject
   ```

Cursor launches the command and lists the tools in the MCP panel. Note: Cursor
works best with a small number of tools — codeRAG's tool set fits comfortably.

## 6. Windsurf

Windsurf also supports command-based MCP servers:

1. **Settings → MCP → Add Server**.
2. Command:

   ```
   coderag mcp C:\path\to\myproject
   ```

If a client needs SSE instead of stdio, point it at `http://localhost:9622` directly —
the Docker MCP server speaks the MCP SSE transport natively. Only use this when the
client runs on the same machine as Docker (it will not reach `:9622` from a remote box
unless you publish the port).

---

## 7. The tools your agent gets

| Tool | Best for |
|------|----------|
| `exists_in_codebase` | cheap existence checks by qualified name |
| `get_nodes` | lists/filters of entities (type, name, file, connection) |
| `node_details` | deep dive on one symbol (details / relations / neighbors) |
| `codebase_overview` | orienting yourself in an unknown repo |
| `file_dependencies` | "what touches this file, and what does it touch?" |
| `detect_circular_dependencies` | architecture smell detection |
| `dead_code` | cleanup candidates (unreferenced + non-exported) |
| `query_codebase` | semantic retrieval (entities/relations/chunks/references) |
| `attach_note_to_node` | leave guidance for future agents |
| `get_notes` | read guidance left by previous agents |
| `set_workspace` | switch this session to another workspace |
| `init_workspace` | register a workspace/source root and switch to it |
| `get_source` | read exact source lines for an indexed entity |
| `index_coverage` | see what the indexer skipped |
| `what_changed` | recent per-file graph changes |

### Agent guidance (paste this into your agent if it won't discover the tools)

> The codebase is indexed as a knowledge graph. Entity names are fully qualified
> (`MyApp.OrderService.PlaceOrder`). For anything about a specific symbol use
> `node_details`; to enumerate symbols use `get_nodes`; for file-level questions use
> `file_dependencies` / `detect_circular_dependencies`. `file_path` filters match
> substrings — pass `OrderService.cs`, not a full path. `dead_code` finds unreferenced
> symbols that are private/internal or not exported. Prefer these deterministic tools
> over reading files directly.

---

## 8. No MCP client? Use the REST API

The MCP tools are thin wrappers over the LightRAG HTTP API on `:9621`. Scripts and
CLIs can call it directly — e.g. `curl http://localhost:9621/graph/entity/exists?name=Foo`.
See **[USAGE.md](USAGE.md#direct-http-api)** for the mapping.

---

Next: **[USAGE.md](USAGE.md)** · **[VS.md](VS.md)** · back to [README](../README.md)
