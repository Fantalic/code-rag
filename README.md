<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=rect&color=0:1a1a2e,100:16213e&height=120&section=header&text=codeRAG&fontSize=60&fontColor=e94560&fontAlignY=55" alt="codeRAG"/>
</p>

<p align="center">
  <i>Real-time codebase knowledge graphs for C#, Zig, and Python — queried by AI agents via MCP.</i>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/status-experimental-e94560?style=flat-square" alt="experimental"/>
  <img src="https://img.shields.io/badge/Go-1.25+-00ADD8?style=flat-square&logo=go&logoColor=white" alt="Go"/>
  <img src="https://img.shields.io/badge/Docker%20%7C%20Podman-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker or Podman"/>
  <a href="https://github.com/Fantalic/code-rag/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-9b59b6?style=flat-square" alt="License"/></a>
</p>

---

## What this is

A proof-of-concept tool that turns a C# solution, Zig project, or Python project into a **live, queryable knowledge graph**.  
Instead of grepping files or reading static docs, AI agents ask the graph directly via MCP.

Built to explore what's possible when deterministic code analysis meets local LLMs — no cloud, no data leaving the machine.

---

## What it does

| Capability | How |
|---|---|
| **Index** | Deterministic analysers for `.sln` (C#), `build.zig` (Zig), and Python (stdlib `ast`) extract entities and relations |
| **Sync** | Live file watcher (`fsnotify` + git polling) keeps the graph current |
| **Query** | 10 MCP tools for agents: existence checks, dependency maps, dead-code detection, circular-dependency analysis |
| **Explore** | Web UI at `localhost:9621` for visual graph navigation |
| **Answer** | Natural-language queries via local Ollama (optional) |

---

## Supported projects

`coderag scan` auto-detects the project type: a `*.sln` uses the Go/C# analyser,
a `build.zig` uses the Zig analyser, and a folder with `*.py` files uses the
Python analyser (Python 3 on `PATH`, or set `PYTHON_PATH`). The Python analyser
uses only the standard library, records exact start/end lines, and emits an
`EXPORTS` section so dead-code and dependency queries work. Markdown files are
not indexed. Details → [`docs/SUPPORTED_FILES.md`](docs/SUPPORTED_FILES.md)

---

## Setup

One command, on either OS:

```bash
git clone https://github.com/Fantalic/code-rag.git && cd code-rag
bash scripts/setup.sh          # Windows (PowerShell): .\scripts\setup.ps1  |  (cmd): scripts\setup.cmd
```

The **interactive wizard** asks you a handful of questions (ENTER accepts the default):

| Question | Default | What happens |
|---|---|---|
| Container engine? | `docker` | Pick `docker` or `podman` — saved to `.env`, honoured by the CLI |
| Install missing tools? | yes | Checks Git, Go, your engine (Ollama only matters for the `ollama` backend / code LLM); offers to install whatever is absent |
| Embedding backend? | `llamacpp` | Default downloads llama.cpp + Qwen3-Embedding-0.6B into `~/.coderag` (~1.3 GB); pick `ollama` to use Ollama instead |
| Embedding model? | `bge-m3:latest` (ollama only) | Asked only for the `ollama` backend — pulled via Ollama; matching dimension auto-detected. Required — powers every graph operation |
| Code LLM? | none | Optional, only for `coderag query` + prose ingestion (`phi3.5:latest`, an Ollama cloud model, or any local model); not part of the default llamacpp setup |

Then it builds both Go binaries into the repo root, builds the container image with your chosen engine, adds `coderag` to your PATH, and installs the embedding server + model (llama.cpp + Qwen3-Embedding-0.6B by default, or pulls the Ollama model) so the first scan is fast.

**Unattended install** (agents, CI, package managers) — no prompts, all defaults, exit code `0` on success:

```bash
scripts\setup.cmd -CI        # Windows cmd  (aliases: -Yes | -Silent)
.\scripts\setup.ps1 -CI      # Windows PowerShell
bash scripts/setup.sh -y     # Linux / macOS (also: CI=1 bash scripts/setup.sh)
```

Setting `CODERAG_NONINTERACTIVE=1` forces unattended mode for all three. On Windows the
wizard installs missing tools via Chocolatey when present (run elevated), else winget,
else direct downloads.

---

## Use it

From **any folder** containing (or below) a C# solution, Zig project, or Python project:

```bash
coderag start .    # spin up services + live watcher
coderag logs start  # follow the background start log
coderag scan .     # index the .sln, build.zig, or .py project found here
coderag webui      # open graph explorer
coderag ui         # UI for this folder + open it in the browser
coderag ui serve myproject  # browser UI pinned to one workspace
coderag mcp .      # bridge for your AI agent (session workspace)
coderag query "How does checkout work?"
```

Requirements: Go 1.25+, Docker 24+ or Podman 4+, Ollama 0.3+ optional for the `ollama` embedding backend / query LLM.  
Full setup & troubleshooting → [`docs/INSTALL.md`](docs/INSTALL.md)

---

## Architecture

```
C# (.sln) / Zig (build.zig) / Python (.py)
      │
      ▼
┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│ Analyzer    │────▶│ LightRAG    │◀────│ Go watcher  │
│ (determin.) │     │ (:9621)     │     │ (live sync) │
└─────────────┘     └──────┬──────┘     └─────────────┘
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
         ┌────────┐   ┌────────┐   ┌───────────┐
         │ Web UI │   │ MCP    │   │ llama.cpp │
         │        │   │ Server │   │ (host)    │
         └────────┘   └────────┘   └───────────┘
```

Deep dive → [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)

---

## Documentation

| File | Topic |
|---|---|
| [`docs/INSTALL.md`](docs/INSTALL.md) | Setup, models, offline mode, troubleshooting |
| [`docs/SUPPORTED_FILES.md`](docs/SUPPORTED_FILES.md) | Supported languages, analysers, and coverage |
| [`docs/USAGE.md`](docs/USAGE.md) | Full CLI reference |
| [`docs/MCP_CLIENTS.md`](docs/MCP_CLIENTS.md) | Wiring into Claude, Cursor, OpenCode, Windsurf |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Components, data flow, design decisions |
| [`docs/SECURITY.md`](docs/SECURITY.md) | Redaction rules |

---

## Tech stack

- **Go** — CLI, C#/Zig analysers, file watcher, MCP bridge
- **Python 3** — stdlib `ast` analyser for Python projects, LightRAG runtime
- **Docker / Podman** — Containerized MCP server + graph backend
- **llama.cpp** — Host embedding server (`llama-server` on `:1240`, Qwen3-Embedding-0.6B, auto-started by `coderag start`/`scan`)
- **Ollama** — Optional: alternative embedding backend (`EMBEDDING_BACKEND=ollama`) + local code LLM

Built on [LightRAG](https://github.com/HKUDS/LightRAG) (MIT) and [MCP](https://modelcontextprotocol.io/) (MIT).

---

## Status

Experimental. Core indexing and MCP tooling work.  
Natural-language querying is functional but rough.  
Feedback welcome — open an issue or reach out.

---

<p align="center">
  <sub>MIT License © <a href="https://github.com/Fantalic">Fantalic</a></sub>
</p>
