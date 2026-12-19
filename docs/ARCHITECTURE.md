# Architecture

> A user-oriented explanation of how codeRAG is put together and why. For API request/
> response details see the repo's private `_dev_docs/API_REFERENCE.md`.

---

## 1. The big picture

```
[Your Code] → [C# analyser (Go)] → [coderag CLI (Go)] → [LightRAG API] → [Knowledge Graph]
                                                              ▲
[Your AI agent] → [MCP client] → [coderag mcp (stdio↔SSE)] → [MCP server (Python)]
```

Two kinds of processes:

**On the host (native Go binary `coderag`):**

- File watching (fsnotify + a 30 s git poll) — needs low latency + direct disk access.
- Spawning the C# analyser subprocess.
- Docker orchestration (`docker compose up/down`, health checks).
- The MCP stdio↔SSE bridge for desktop agents.

**In Docker (long-running Python services):**

- `lightrag-server` — the graph + vector store, the REST API, and the optional
  WebUI (disabled by default; `coderag webui` or `LIGHTRAG_WEBUI=1` enables it).
- `coderag-mcp` — the 10 MCP tools over SSE (opt-in container profile; host-side
  Python MCP on `:9622` is the default).

**llama.cpp** runs on the host as the default embedding server (`llama-server` on
`127.0.0.1:1240`, auto-started by `coderag start` / `coderag scan`) and is reached by
LightRAG over HTTP through the OpenAI-compatible `/v1` API. It uses a 2048-token
context sized for entity/relation embedding inputs and releases its GPU memory
after 60 idle seconds (`--sleep-idle-seconds`), waking automatically on the next
request. **Ollama** is optional — the query LLM, or the embedding backend with
`EMBEDDING_BACKEND=ollama`.

## 2. Data flow: how a `.cs` file becomes graph nodes

```
Save OrderService.cs
  → fsnotify event → debounce 0.5s → MD5 hash check (skip if unchanged)
  → router: .cs → C# analyser
  → csharp_analyser scan --solution X.sln   (whole solution, deterministic)
  → .coderag/analyser_output/*.txt          (pipe-delimited, human-readable)
  → parser → entities + relations
  → security filter (PII/keys → [REDACTED])
  → diff vs current graph (content-derived IDs → idempotent)
  → batched HTTP import into LightRAG       (one save, ~30x faster than per-item)
```

Non-code files (markdown, yaml, txt, …) take a different path: their content is sent
to LightRAG's LLM pipeline (`/documents/text`), which chunks and extracts entities
with Ollama. This is opt-in and only for prose.

## 3. Why the host/Docker split

| Component | Runs on | Because |
|-----------|---------|---------|
| `coderag` CLI | host | fsnotify needs low latency; the analyser spawns subprocesses; the MCP bridge connects host agents |
| LightRAG API | Docker or Podman | long-running service; containerization = isolation + reproducible env |
| MCP server | host | one FastMCP process serves all bridge sessions; workspace state is per session |
| WebUI | Docker or Podman | served by LightRAG's static files |
| llama.cpp embedding server | host | GPU access is simplest without GPU passthrough; auto-started on `:1240` by `coderag start`/`scan` |
| Ollama (optional) | host | Alternative embedding backend (`EMBEDDING_BACKEND=ollama`) + code LLM; GPU access is simplest without GPU passthrough |

By default `coderag start` detaches a child process, stores its PID under
`~/.coderag/run/`, streams output to `~/.coderag/logs/start.log`, and
`start.mcp` controls whether `ensureMCP` launches the host MCP server alongside
the watcher.

The container engine is selected by `CODERAG_ENGINE` (`docker` or `podman`);
`engine.go:resolveEngine` also reads the repo `.env` and auto-detects an installed
engine. Every compose call goes through `engine.go:composeCmd`, so start/stop/logs
work unchanged with either runtime. On Windows, Podman needs a running
`podman machine` and a compose provider; set `PODMAN_COMPOSE_PROVIDER=podman-compose`
to avoid Docker Desktop's compose binary winning provider selection.

`coderag mcp <dir>` sends the project workspace in the `X-Coderag-Workspace` SSE
header. The MCP server stores it by `session_id` and forwards it on every LightRAG
call through the workspace-owning proxy. There is no global focus or workspace file
swap: concurrent sessions stay isolated. `coderag ui serve <workspace>` follows the
same contract in a browser, with no workspace selector.

## 4. Change detection

Signals that keep the graph accurate:

1. **Initial sync (startup)** — git-based: files that differ from `HEAD` (including
   untracked files and files inside git submodules), plus deleted files. Zig files are
   coalesced per project into one debounced `zig-refresh`; the watcher ignores
   `.git`, `.zig-cache`, `zig-pkg`, `zig-out`, `node_modules`, `.coderag`.
2. **fsnotify** — real-time create/write/remove/rename events. Zig events are debounced
   per project (one analyser run + scoped diff under a per-project mutex), and never
   call `DELETE /documents` on deletion (that wipes a whole workspace).
3. **Git branch watcher (350 ms)** — detects source branch/HEAD switches. On switch it
   pauses fsnotify, waits for the checkout to settle, checks out the target branch's
   snapshot from the hidden graph repo, imports it into the active workspace, refreshes
   only the current working tree (Zig project diff), and commits the reconciled state.
   Only the active (checked-out) branch is ever analysed; inactive branches are never
   scanned in the background.

### Versioned graph (graphvcs)

Every successful scan/update commits a canonical snapshot to a hidden per-project git
repo at `~/.coderag/graphs/<project-id>/`:

- `graph/entities.jsonl`, `graph/relations.jsonl` — one sorted record per line
  (metadata only; vectors are rebuilt on import).
- `manifest.json` — format version, workspace, project path, source branch/commit,
  dirty flag, counts, timestamp.
- Graph branches mirror source branches; each commit adds
  `refs/coderag/sources/<source-sha>` so a branch switch can restore the matching graph
  version. Switching to a branch without a graph version forks the branch from the
  current graph HEAD and lets the working-tree diff populate it.

### Changelog and lookups

Every Zig scan/refresh with real symbol changes writes one `CHANGELOG:<file>` entity
(`{file, changed_at, added, removed, updated}`) so `what_changed(hours=...)` reports
recent added/removed/updated symbols. Entity lookup (`exists_in_codebase`,
`node_details`, `get_source`) also accepts unique module-qualified names such as
`puppet.walkPose` (matching `walkPose` in `puppet.zig`); `get_nodes(file_path=...)`
defaults to boundary-aware `file_match="auto"` (`contains`/`exact` still available).

Deletions **cascade**: removing a file queries the graph for entities in that file,
finds every file whose entities referenced them, re-analyses those files, and then
removes the deleted entities + relations from both the graph and the vector store.

## 5. The C# analyser

A standalone Go binary (`csharp_analyser`) driven by `coderag scan`:

- Runs at **solution level** — re-parses the whole `.sln`, and the diff engine decides
  what actually changed (cross-file relations stay consistent).
- Emits pipe-delimited text per source file:
  - `# EXPORTS:` — all public symbols in the file (used for incremental re-analysis).
  - `# MTIME:` — unix file mtime (feeds `dead_code`'s age filter).
  - `CLASS|`, `METHOD|`, `PROPERTY|`, `INTERFACE|`, `STRUCT|`, `ENUM|` lines, each with
    a `[public]`/`[private]`/`[internal]`/`[protected]` visibility suffix.
  - One `EXPORTS` entity per file is also written to the graph, carrying the export
    list + mtime, so the MCP container (which has no access to analyser files) can
    evaluate `dead_code`.

### Why public methods are never flagged as dead code

`FindExportedSymbols` (`coderag/cli/analysers/csharp/index.go`) collects every
class name and method name for a file into its `# EXPORTS:` list. The `dead_code`
tool treats any symbol in EXPORTS as externally reachable, so public methods are
never reported as `not_exported` even when nothing in the graph references them.
This is intentional — a public member may be called by code outside the scanned
workspace, and false cleanup suggestions are worse than missed ones. Properties
are not included in `FindExportedSymbols`, which is why `Order.Customer`,
`Order.Id` and `Order.Total` are reported as `not_exported` on the TestApp fixture.

## 6. The knowledge graph

LightRAG stores two views of the same data:

- **Graph store** — nodes (entities) + edges (relations) with properties.
- **Vector store** — embeddings keyed by content hash, enabling semantic retrieval.

Each entity records `entity_id`, `entity_type`, `description`, `source_id`, and
`file_path`. Relation keywords carry the semantic type (`inheritance, extends`,
`implements, interface`, `calls`, `property, has`, `contains, nested`, …).

Per-project storage: `<project>/.coderag/rag_storage` (auto-detected by walking up
the directory tree; overridable via `WORKSPACE`/`LIGHTRAG_WORKING_DIR`).

## 7. The MCP server

FastMCP over SSE. Each tool:

- is deterministic,
- wraps one HTTP call or a client-side derivation over `GET /graphs`,
- returns `{"tool": ..., "ok": true, "result": ...}` or `{"ok": false, "error": ...}`.

The `query` tool (LLM answer) exists but is deliberately **not registered** — it's
CLI-only (`coderag query`).

## 8. Repository layout

```
code-lightrag/
├── coderag/
│   ├── cli/                      Go CLI + analyser
│   │   ├── main.go               command definitions, Docker orchestration, SSE bridge
│   │   ├── watcher/  diff/  pipeline/  parser/  router/  filter/  graph/  crud/
│   │   └── analysers/csharp/     C# analyser (standalone binary)
│   ├── lightrag/                 LightRAG fork (Python, Docker image source)
│   └── mcp/                      Python MCP server (host process, :9622)
├── scripts/setup.{sh,ps1}        one-shot installers
├── scripts/dev/                  diagnostics + runtime-test.sh smoke test
├── Dockerfile, docker-compose.yml
├── README.md, DOCUMENTATION.md, docs/
└── _dev_docs/                    private working docs (gitignored)
```

## 9. Ports & services

| Service | Port | Notes |
|---------|------|-------|
| LightRAG API + WebUI | 9621 | `GET /health` for liveness; published by Docker/Podman |
| MCP SSE | 9622 | `GET /sse` + `POST /messages/?session_id=…`; host Python server |
| Workspace proxy | 9623 | host Go proxy; applies `X-Coderag-Workspace` before forwarding to LightRAG |
| Workspace UI | 9624 | host Go UI; `coderag ui serve <workspace>` |
| llama.cpp embedding server | 1240 | host, not Docker/Podman; OpenAI-compatible `/v1/embeddings` |
| Ollama (optional) | 11434 | host, not Docker/Podman; only for `EMBEDDING_BACKEND=ollama` / code LLM |

---

Back to [README](../README.md) · [DOCUMENTATION.md](../DOCUMENTATION.md)
