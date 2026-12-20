# codeRAG — Usage & CLI Reference

> The complete day-to-day workflow and every command, flag, and exit behavior of the
> `coderag` binary. Install first → [INSTALL.md](INSTALL.md).

---

## 1. Command overview

| Command | Purpose |
|---------|---------|
| [`coderag start [dir]`](#coderag-start) | Start Docker + file watcher (background by default) |
| [`coderag logs start`](#coderag-logs) | Stream the background start log |
| [`coderag scan [dir]`](#coderag-scan) | One-time re-index of a supported project (.sln, build.zig, or Python) |
| [`coderag mcp [dir]`](#coderag-mcp) | Start the MCP stdio↔SSE bridge for AI agents |
| [`coderag proxy`](#coderag-proxy-and-ui) | Workspace-owning proxy for LightRAG |
| [`coderag ui`](#coderag-proxy-and-ui) | Serve the current directory's workspace UI and open it in a browser |
| [`coderag ui serve <workspace>`](#coderag-proxy-and-ui) | Serve a browser UI pinned to one workspace (no browser launch) |
| [`coderag graph files/deps/cycles`](#coderag-graph) | File-level derived views of the graph |
| [`coderag query "<text>"`](#coderag-query) | Natural-language question (LLM) |
| [`coderag watch [dir]`](#coderag-watch) | File watcher only (no Docker orchestration) |
| [`coderag webui`](#coderag-webui) | Open the browser UI |
| [`coderag status`](#coderag-status) | Health of API, MCP, workspace |
| [`coderag stop`](#coderag-stop) | `docker compose down` |

Global flags (apply to every command):

| Flag | Meaning |
|------|---------|
| `--quiet` | Suppress informational output; show only errors and results |
| `--version` | Print the build version |
| `--agent-help` | Print a compact CLI guide for AI agents (commands, MCP tools, docs) and exit |

`start`, `scan`, and `mcp` accept `-w, --workspace <name>`. `watch` accepts only
`--workspace <name>` because `-w` means `--workers` there. Workspace selection is
per session in MCP and per process in `coderag ui`; there is no global focus.

`coderag start` reads `~/.coderag/config.json` (override with `CODERAG_CONFIG_FILE`):

```json
{
  "start": {"background": true, "mcp": true},
  "wsl": {"defaultUser": "root", "autoMemoryReclaim": "gradual"},
  "idle": {"lightragStopSeconds": 900}
}
```

Both `start` defaults are `true`. `CODERAG_START_BACKGROUND` and `CODERAG_START_MCP` override the file. Set `background` to `false` to keep the old foreground behavior; set `mcp` to `false` to skip launching the host MCP server.

The optional `wsl` section configures Windows WSL2 settings; empty/missing values
leave `~/.wslconfig` untouched. `CODERAG_WSL_DEFAULT_USER` and
`CODERAG_WSL_AUTO_MEMORY_RECLAIM` override it (also read from the repo `.env`;
precedence: process env > `.env` > `config.json`). On Windows, `coderag start`
merges configured values into `~/.wslconfig` — `[user] default=...` and
`[wsl2] autoMemoryReclaim=...` — preserving unrelated keys and writing a
`~/.wslconfig.bak` backup when the file changes. Run `wsl --shutdown` (then
restart Podman and coderag) for WSL to apply the change. The Windows setup
wizard prompts for these values and writes them to `.env` and `~/.wslconfig`.

`idle.lightragStopSeconds` (default `900` = 15 minutes) controls automatic
shutdown of the LightRAG container: when the workspace proxy has seen no
requests for that long it stops the container (freeing its RAM) and starts it
again on the next MCP/CLI request. The first request after idle takes roughly
3–5 s longer. Set it to `0` to keep the container always running;
`CODERAG_LIGHTRAG_IDLE_STOP_SECONDS` overrides it (also read from repo `.env`).
If the built-in WebUI is enabled the proxy leaves the container running because
direct WebUI traffic on `:9621` bypasses the proxy.

If `<dir>` is omitted, the current directory is used. All paths are resolved to
absolute paths before use.

---

## 2. coderag start

```bash
coderag start ./myproject
coderag start ./myproject -w api
```

1. Ensures Docker services are healthy for the project (starts them if not; the
   workspace is derived from the directory name).
2. Runs an initial git-based sync (changed/deleted files vs `HEAD`).
3. Starts a live watcher in a detached child process by default (stdout/stderr
   appended to `~/.coderag/logs/start.log`; PID stored in `~/.coderag/run/start.pid`).
4. On `Ctrl+C` of the foreground child: stops the watcher; **Docker keeps running**.
5. Follow the background log with `coderag logs start`.

The workspace name is the directory's base name (spaces/tabs → underscores). If
LightRAG is up the CLI hot-swaps via `POST /workspace` without restarting containers
and starts them only if down.

`--foreground` forces foreground mode (no detachment), restoring the old behavior.

## coderag logs

```bash
coderag logs start            # follow ~/.coderag/logs/start.log
coderag logs start --no-follow  # print current contents and exit
```

Streams the log produced by the detached `start` child process. The PID file is
`~/.coderag/run/start.pid`; without it the command returns an error suggesting
you run `coderag start` first.

## 3. coderag scan

```bash
coderag scan ./myproject          # index (creates/updates/deletes what changed)
coderag scan ./myproject --clean  # wipe graph + analyser output, then index
coderag scan ./myproject -w api   # index with explicit workspace name
```

`--clean` / `-c` clears the project's analyser output and calls LightRAG's
`DELETE /documents` before scanning. Use it when entities look stale or you changed
the analyser.

`-w, --workspace` overrides the basename-derived name; if another registered project
already uses that basename the command is rejected until a unique explicit workspace
is chosen; the explicit override is persisted in the host project registry.

What a scan does:

1. Detect the project type and root:
   - `.sln` → C# analyser
   - `build.zig` → Zig analyser (walk up from the changed file)
   - Python sources → Python `ast` analyser
2. Run the matching analyser → `.coderag/analyser_output/*.txt`.
3. Parse format-2 output into entities + relations (including source spans and sidecars).
4. Diff against the current graph (content-derived IDs → re-scans are idempotent).
5. Apply creates/updates/deletes via a single batched import.
6. Print per-language counts, then `Scan complete. Knowledge graph now contains N entities`.

## 4. coderag mcp

```bash
coderag mcp ./myproject
coderag mcp ./myproject -w api
```

The connection point for MCP agents:

1. Launch/reuse the host-side Python MCP on `:9622` (`python -m coderag_mcp.sse_server`); the container MCP service is disabled.
2. Start the file watcher in the background (so the graph stays live).
3. Bridge stdin/stdout (JSON-RPC) ↔ SSE. Blocking; agents control its lifecycle.

`get_source` resolves relative `file_path` values from the source root registered
for the session workspace. Call `init_workspace(workspace, path)` from the agent to
register a new source root, or `set_workspace(workspace)` to switch sessions. No
global focus file is used.

Run it in the foreground of the session your agent launches — opencode, Claude
Desktop, Cursor, etc. run this exact command for you. See [MCP_CLIENTS.md](MCP_CLIENTS.md).

## 5. coderag graph

File-level views, derived on demand from the knowledge graph (no extra storage).

```bash
coderag graph files                          # FILE  NODES  FAN-IN  FAN-OUT
coderag graph deps ./src/Services/OrderService.cs   # references + dependents + entities
coderag graph cycles                         # cycles or "No dependency cycles found."
```

Common flags:

| Flag | Meaning |
|------|---------|
| `-w, --workspace <name>` | Query a specific workspace (default: currently active) |
| `-u, --url <url>` | LightRAG API URL (default `http://localhost:9621`, env `LIGHTRAG_URL`) |

`graph deps` resolves partial file names (substring match) — `coderag graph deps
OrderService.cs` works even from a different directory. Cycles are computed with
Tarjan SCC over the file graph and printed as `A -> B -> A`.

## 6. coderag query

```bash
coderag query "How does order checkout work?"
```

The **only LLM-backed command** — sends the question to LightRAG's `hybrid` mode,
which retrieves graph context and lets Ollama compose an answer. Needs:

- The configured `LLM_MODEL` (default `phi3.5:latest`) served by your Ollama — either
  a local model you pulled, or an Ollama cloud model such as `qwen3-coder:480b-cloud`
  (no download; works out of the box with free tokens). Change models with
  `LLM_MODEL` env var — see [INSTALL.md](INSTALL.md#2-ollama-models).
- Ollama reachable from the Docker container (see [INSTALL.md](INSTALL.md#6-configuration)).

Structured retrieval (entities/relations/chunks/references) is available to
agents via the `query_codebase` MCP tool instead.

## 7. coderag watch

```bash
coderag watch ./myproject                    # watcher only (no Docker orchestration)
coderag watch --debounce 1.0 ./myproject     # 1 s debounce (default 0.5)
coderag watch --workers 8 ./myproject        # 8 workers (default 4)
coderag watch --url http://other:9621 ./x    # different LightRAG instance
coderag watch --workspace api ./myproject    # watcher with explicit workspace
```

| Flag | Default | Env | Meaning |
|------|---------|-----|---------|
| `-d, --debounce` | `0.5` | `DEBOUNCE_SECONDS` | seconds to wait after a file event |
| `-w, --workers` | `4` | `WATCHER_WORKERS` | worker pool size |
| `--workspace <name>` | — | — | override workspace name (long-only; `-w` is `--workers`) |
| `-u, --url` | `http://localhost:9621` | `LIGHTRAG_URL` | LightRAG API base URL |

Use `watch` when you manage Docker yourself and just want the watcher.

## 8. coderag webui

```bash
coderag webui
```

The built-in LightRAG WebUI is optional and **off by default** with
`coderag start`. `coderag webui` starts it on demand (recreating the LightRAG
container with `LIGHTRAG_WEBUI=1` if it is running API-only) and opens
`http://localhost:9621/webui` in your default browser. Set `LIGHTRAG_WEBUI=1`
in the environment or repo `.env` to include the WebUI when `coderag start`
brings services up; without it `coderag start` runs API-only and `coderag
status` shows `WebUI: disabled`.

> **Future feature:** the WebUI is the planned place to configure codeRAG
> settings and monitor the embedding model (device/context, VRAM idle release,
> wake latency, and embedding queue activity). Until then it is optional and
> off by default.

## 9. coderag status

```bash
coderag status
#   codeRAG v1.x
#   LightRAG API:   running
#   MCP SSE:        running
#   Workspace:      myproject
#   WebUI:          disabled        # or http://localhost:9621/webui when enabled
```

## 10. coderag stop

```bash
coderag stop
```

Runs `docker compose down` on the repo's compose file (found via `findComposeFile`).
The graph data in the `rag_data` volume is preserved.

---

## 11. coderag proxy and ui

```bash
coderag proxy --port 9623 --lightrag-url http://127.0.0.1:9621
coderag ui                       # workspace from the current directory + browser
coderag ui --port 9625           # same, on another port
coderag ui serve code-lightrag   # explicit workspace, no browser launch
```

`coderag proxy` owns the LightRAG workspace swap. It serialises requests and applies
the caller's `X-Coderag-Workspace` header before forwarding to LightRAG, so two
sessions never overwrite each other's workspace. `CODERAG_PROXY_URL` points clients
at a non-default proxy address (default `http://127.0.0.1:9623`).

`coderag ui` resolves the workspace for the current directory from the host registry,
starts a small read-only browser UI on `http://127.0.0.1:9624` by default, and opens
that URL in the default browser. `coderag ui serve <workspace>` is the explicit form:
it pins the UI to the workspace named on the command line and does not open a browser.
Both forms send a fixed workspace header on every graph request and reject
`?workspace=` overrides. Use `--host` / `--port` to change the bind address; set
`CODERAG_BROWSER` to override the browser launch command.

---

## 12. Day-to-day workflow

**Setup once:**

```bash
coderag scan ./MySolution
```

**While coding (option A — watcher):**

```bash
coderag start ./MySolution
coderag webui          # optional: start the WebUI and open it in another terminal
```

**While coding (option B — ask your agent):**

```bash
coderag mcp ./MySolution   # launched for you by opencode / Claude Desktop / Cursor
```

**Weekly hygiene:**

```bash
coderag graph cycles                     # find architecture smells
coderag scan ./MySolution --clean        # reconcile the graph after big refactors
```

---

## 13. Direct HTTP API

MCP tools are wrappers over the REST API on `:9621` — scripts can call it directly:

| MCP tool | HTTP call |
|----------|-----------|
| `exists_in_codebase` | `GET /graph/entity/exists?name=NAME` |
| `get_nodes` / `node_details` / `codebase_overview` | `GET /graphs?label=*&max_depth=N&max_nodes=10000` + client-side filter |
| `file_dependencies` / `detect_circular_dependencies` / `dead_code` | `GET /graphs?label=*` → derived client-side |
| `query_codebase` | `POST /query/data` `{"query": "...", "mode": "mix"}` + client-side lexical rerank and `path_filter`/`entity_type` filters |
| `trace_calls` | `GET /graphs?label=*` → derived call-edge BFS (`direction`, `depth`, filters) |
| `attach_note_to_node` | `POST /graph/entity/create` (+ relation) |

Example:

```bash
curl "http://localhost:9621/graph/entity/exists?name=TestApp.OrderService"
```

## 14. Exit codes & logging

- Most commands exit non-zero with an explanatory message on failure (e.g. missing
  directory, no `.sln`, LightRAG start timeout after 120 s).
- `mcp` is long-running and only returns on signal or error; `start` returns immediately in background mode and can be followed with `coderag logs start`.
- Docker startup logs are captured to `<project>/.coderag/docker-logs/` after a
  successful start.

---

Next: **[MCP_CLIENTS.md](MCP_CLIENTS.md)** · **[VS.md](VS.md)** · back to [README](../README.md)
