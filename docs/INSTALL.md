# Install & Troubleshooting

> Everything you need to get codeRAG running — prerequisites, automated and manual
> install, offline mode, and a troubleshooting guide. Quick start lives in the
> [README](../README.md).

---

## 1. Prerequisites

| Tool | Min version | Purpose |
|------|-------------|---------|
| **Go** | 1.25+ | Builds the `coderag` CLI + C# analyser (only needed to build) |
| **Docker 24+ or Podman 4+** | | Runs the LightRAG API (`:9621`) and MCP server (`:9622`) |
| **Ollama** (optional) | 0.3+ | Alternative embedding backend (`EMBEDDING_BACKEND=ollama`) + code LLM (runs on the host) |
| **Git** | any | The watcher uses `git diff HEAD` for change detection |

Check what you already have:

```bash
go version        # go1.25.x or newer
docker --version  # or: podman --version
ollama --version  # optional — only for the ollama backend / code LLM
```

> **Embedding server:** the default embedding backend — the host llama.cpp server
> plus `Qwen3-Embedding-0.6B-Q8_0.gguf` — is installed by the setup wizard into
> `~/.coderag` (`~/.coderag/llamacpp` and `~/.coderag/models`), so no manual
> embedding setup is needed unless you choose the `ollama` backend.

> **Windows:** Docker Desktop or Podman Desktop must be installed and running
> (WSL2 backend; for Podman also `podman machine start`). PowerShell 5.1+, cmd
> (via `scripts\setup.cmd`), or Git Bash all work. The C# analyser is a native
> `.exe` — no .NET runtime needed.
>
> **Podman:** `podman compose` needs a compose provider (Podman Desktop ships one;
> otherwise `podman-compose` or `docker-compose` must be installed). Rootless
> podman reaches host services via `host.docker.internal` thanks to the
> `extra_hosts: host-gateway` entry in `docker-compose.yml`. On Windows (Docker
> Desktop, Podman, WSL), the setup wizard offers an inbound Windows Firewall rule
> `coderag llama.cpp embedding server (TCP 1240)` so containers can reach
> `host.docker.internal:1240`; without it, LightRAG fails with `APITimeoutError`
> (see §7).

## 2. Embedding backend and models

### Default: llama.cpp embedding server

codeRAG uses a host **llama.cpp** embedding server by default
(`EMBEDDING_BACKEND=llamacpp`), so Ollama is not required. The setup wizard (there is
no `coderag install` command — the wizard does the installation) downloads the
llama.cpp build b11960 (on Windows: the CUDA 12.4 x64 zip + the cudart zip) into
`~/.coderag/llamacpp` and `Qwen3-Embedding-0.6B-Q8_0.gguf` into `~/.coderag/models`
after you confirm (~1.3 GB).

`coderag start` / `coderag scan` auto-start `llama-server` on `127.0.0.1:1240`
(`--embedding --pooling last`, alias `qwen3-embedding-0.6b`, dim 1024). It launches
detached and polls `/health`; the log is at `~/.coderag/logs/llamacpp.log`. The
server unloads the model from VRAM after 60 idle seconds and wakes automatically
on the next embedding request (~1s); the next start after a full stop takes ~2s.

The LightRAG container is configured with:

```dotenv
EMBEDDING_BINDING=openai
EMBEDDING_BINDING_HOST=http://host.docker.internal:1240/v1
EMBEDDING_BINDING_API_KEY=llama
EMBEDDING_MODEL=qwen3-embedding-0.6b
EMBEDDING_DIM=1024
```

Env knobs: `EMBED_PORT` (`1240`), `EMBED_DEVICE` (`CUDA0`; `cpu` disables GPU),
`EMBED_CONTEXT` (`2048`), `EMBED_SLEEP_IDLE_SECONDS` (`60`; `0`/`-1` disables
idle VRAM release), `EMBED_ALIAS` (`qwen3-embedding-0.6b`),
`LLAMA_SERVER_EXE`, `EMBEDDING_MODEL_PATH` (see §6).

### Ollama backend (optional)

Pick Ollama instead with `EMBEDDING_BACKEND=ollama` in `.env` (the setup wizard also
asks "Embedding backend": `llamacpp` default / `ollama`), together with
`EMBEDDING_BINDING=ollama`,
`EMBEDDING_BINDING_HOST=http://host.docker.internal:11434` and
`EMBEDDING_MODEL=bge-m3:latest`. The optional code LLM below is not part of the
default llamacpp setup.

There are two kinds of models:

- **Local models** — downloaded by `ollama pull`, run on your machine, work offline.
- **Cloud models** — served by Ollama from the cloud; **nothing is downloaded** and
  they work immediately through your local Ollama (small free-token allowance, needs
  internet + an Ollama account).

#### Embeddings (required for the `ollama` backend)

```bash
ollama pull bge-m3:latest   # local, ~1.2 GB
```

`bge-m3` backs every graph read/write — the graph tools don't work without it.

#### Code LLM (optional, for `coderag query` + prose ingestion)

| Model | Kind | Notes |
|-------|------|-------|
| `phi3.5:latest` (default) | local | `ollama pull phi3.5:latest`; offline-friendly |
| `qwen3-coder:480b-cloud` | **cloud** | No pull needed — register it in your Ollama account and it serves from the cloud with free tokens |

The default `LLM_MODEL` in `docker-compose.yml` is `phi3.5:latest` (a real local
model); `qwen3-coder:480b-cloud` is a cloud model, which is why it isn't the default.
Switch with the `LLM_MODEL` env var (see §6).

- If you only index C# and use the deterministic tools, you don't need a code LLM at
  all — the C# analyser never calls one.
- `ollama serve` must be running and reachable at `http://localhost:11434`.

## 3. Automated setup

```bash
git clone https://github.com/Fantalic/code-rag.git
cd code-rag

# Linux / macOS
bash scripts/setup.sh

# Windows (PowerShell)
.\scripts\setup.ps1
```

Both scripts are **interactive wizards** that walk you through:

1. **Container engine** — choose Docker (default) or Podman; the choice is saved
   to `CODERAG_ENGINE` in the repo `.env` and honoured by the `coderag` CLI.
2. **Prerequisite check** for Git, Go, and the chosen engine — anything missing is
   offered for installation; the engine daemon/compose provider is verified.
3. **Embedding backend** — `llamacpp` (default) or `ollama`:
   - `llamacpp`: confirms the ~1.3 GB download, then installs llama.cpp (b11960) and
     `Qwen3-Embedding-0.6B-Q8_0.gguf` into `~/.coderag/llamacpp` and
     `~/.coderag/models`. On Windows the wizard also offers an inbound Windows
     Firewall rule `coderag llama.cpp embedding server (TCP 1240)` (Any profile) so
     containers can reach `host.docker.internal:1240`. No Ollama models are pulled.
   - `ollama`: pick the embedding model (default `bge-m3:latest`; the matching
     `EMBEDDING_DIM` is filled in automatically for known models) and an optional
     code LLM for `coderag query` (`none` by default, since the MCP tools don't need
     one). Models are pulled, and the embedding model is pre-warmed so the first
     scan doesn't hit LightRAG's worker timeout.
4. **Build** — `coderag` CLI + C# analyser into the repo root, then the container
   image via your chosen engine.
5. **PATH** — the repo folder is added so `coderag` works from anywhere.

Every question shows a `[default]`; pressing ENTER accepts it.

### Unattended install (agents / CI / package managers)

For scripted installs the wizard runs without any input, taking defaults for
every question:

```bash
scripts\setup.cmd -CI        # Windows cmd  (aliases: -Yes | -Silent)
.\scripts\setup.ps1 -CI      # Windows PowerShell
bash scripts/setup.sh -y     # Linux / macOS (also: --yes | --silent | --ci)
```

Environment triggers work for all three: `CI=1` or `CODERAG_NONINTERACTIVE=1`
(also auto-enabled when stdin is not a TTY on Linux/macOS).

Behaviour in unattended mode:

- Engine defaults to `docker`, embedding backend to `llamacpp` (llama.cpp +
  `Qwen3-Embedding-0.6B-Q8_0.gguf` download), and no code LLM.
- Missing tools are installed automatically: **Chocolatey** is preferred when
  present (run from an elevated shell), else **winget** (`--disable-interactivity`),
  else official direct downloads. Existing installations are never removed.
- The embedding server/model is installed (llama.cpp by default; with the `ollama`
  backend the model is pulled and pre-warmed); binaries are built into the repo
  root; the image is built with the chosen engine; the repo folder is added to PATH.
- Choices are written to the repo-root `.env` (see below).
- Exit code `0` on success, non-zero on failure — safe to chain in install scripts.

> If `go` still reports an old version after the install step, another Go copy is
> shadowing the new one on your PATH. The wizard warns but never touches existing
> installs -- fix PATH order manually or uninstall the old Go. For scripted runs,
pass `-CI` (Windows) or set `CI=1` / run without a TTY (Linux/macOS) to take all
defaults without prompting.

All choices persist in the repo-root `.env`:

```dotenv
CODERAG_ENGINE=docker          # or podman — read by the coderag CLI
EMBEDDING_BACKEND=llamacpp     # or ollama
EMBEDDING_MODEL=qwen3-embedding-0.6b  # bge-m3:latest with the ollama backend
EMBEDDING_DIM=1024
LLM_MODEL=phi3.5:latest        # only written when a code LLM was chosen
```

When it finishes:

```bash
coderag status
```

If the services show `not running`, run `coderag start .` inside any project once.

> The setup builds both binaries into the repo root — keep them together there
> (`csharp_analyser` next to `coderag`) so scans work from any folder.

## 4. Manual install

### 4.1 Build the CLI

```bash
cd code-rag

# Linux / macOS
go build -C coderag/cli -o coderag .

# Windows
go build -C coderag/cli -o coderag.exe .
```

The binary is self-contained (~20 MB, no runtime dependencies). Put it on your `PATH`
or use it as `./coderag`.

### 4.2 Build the C# analyser (only if you index C#)

```bash
cd coderag/cli/analysers/csharp
go build -o csharp_analyser ./cmd/csharp_analyser/    # add .exe on Windows
```

The analyser is a separate binary. `coderag` finds it by name in the same directory
as itself, so keep `csharp_analyser` next to `coderag` (the setup scripts build both
into the repo root).

### 4.3 Build the Docker image

```bash
docker compose build
```

The image contains LightRAG API + WebUI + the MCP server. The first `coderag start`
also builds it automatically.

### 4.4 Verify

```bash
coderag status
#   LightRAG API:   running    http://localhost:9621
#   MCP SSE:        running    http://localhost:9622
#   Workspace:      -
```

Then index something and check the graph:

```bash
coderag scan ./myproject
coderag graph files
```

## 5. Offline / no-internet mode

Everything runs locally, but the first install needs internet for: Go/Docker/Ollama
downloads, model pulls, and the Docker image build. To run on an air-gapped machine,
prepare once on a connected machine:

```bash
# 1. Pre-build the image and export it
docker compose build
docker save -o coderag-image.tar lightrag-server:latest coderag-mcp:latest

# 2. Pre-pull the LOCAL models (they are cached in ~/.ollama)
ollama pull bge-m3:latest
ollama pull phi3.5:latest       # or any other local LLM you want

# 3. Copy the repo + tar + model cache to the offline machine, then:
docker load -i coderag-image.tar
cp -r ~/.ollama <offline-home>/.ollama    # or use `ollama`'s OLLAMA_MODELS env var
```

> Offline means **local models only** — cloud models (e.g. `qwen3-coder:480b-cloud`)
> can't be used without internet. Set `LLM_MODEL` to the local model you pre-pulled
> (default `phi3.5:latest` already is).

After that, `coderag start` / `coderag scan` never need the network. The setup scripts
re-download nothing once binaries and models are present.

> Note: the compose file uses `restart: unless-stopped` and volume `rag_data` — your
> graph survives container restarts and image rebuilds.

## 6. Configuration

| Variable | Default | When to change |
|----------|---------|----------------|
| `CODERAG_ENGINE` | auto-detect (`docker` → `podman`) | Force the container engine the `coderag` CLI uses for start/stop/logs; set in `.env` by the setup wizard |
| `EMBEDDING_BACKEND` | `llamacpp` | `llamacpp` (default host llama.cpp server) or `ollama` (optional) |
| `LLAMA_SERVER_EXE` | `~/.coderag/llamacpp/llama-server(.exe)` | Override the llama.cpp `llama-server` binary path |
| `EMBEDDING_MODEL_PATH` | `~/.coderag/models/Qwen3-Embedding-0.6B-Q8_0.gguf` | Override the GGUF embedding model path |
| `EMBED_PORT` | `1240` | Port the llama.cpp embedding server listens on (`127.0.0.1:1240`) |
| `EMBED_DEVICE` | `CUDA0` | `cpu` disables GPU offload |
| `EMBED_CONTEXT` | `2048` | llama.cpp context size; entity/relation embedding inputs are small (~750 tokens max), raise only if you embed much longer text |
| `EMBED_SLEEP_IDLE_SECONDS` | `60` | Idle seconds before llama-server unloads the model from VRAM (wakes on next request); `0` or `-1` disables idle sleep |
| `LIGHTRAG_WEBUI` | `0` (via coderag compose) | Built-in LightRAG WebUI is off by default with `coderag start`; set `1` to enable it on start, or run `coderag webui` to start it on demand |
| `CODERAG_WSL_DEFAULT_USER` | unset | Optional Windows WSL2 setting merged into `[user] default` in `~/.wslconfig` by `coderag start` (also settable in `~/.coderag/config.json` `wsl.defaultUser`) |
| `CODERAG_WSL_AUTO_MEMORY_RECLAIM` | unset | Optional Windows WSL2 setting merged into `[wsl2] autoMemoryReclaim` in `~/.wslconfig` (e.g. `gradual`, `dropcache`; requires `wsl --shutdown`; also `wsl.autoMemoryReclaim` in config.json) |
| `CODERAG_LIGHTRAG_IDLE_STOP_SECONDS` | `900` | Idle seconds before the proxy stops the LightRAG container (frees RAM; next request wakes it in ~3–5 s); `0` disables idle shutdown; also `idle.lightragStopSeconds` in config.json |
| `EMBED_ALIAS` | `qwen3-embedding-0.6b` | Model alias LightRAG requests from the server |
| `OLLAMA_HOST` (ollama only) | `http://host.docker.internal:11434` | Linux with host networking → `http://localhost:11434` |
| `LLM_MODEL` | `phi3.5:latest` | Code LLM for `coderag query` / prose ingestion — any local model you pulled, or an Ollama cloud model (e.g. `qwen3-coder:480b-cloud`, free tokens) |
| `EMBEDDING_MODEL` | `qwen3-embedding-0.6b` (llamacpp) / `bge-m3:latest` (ollama) | Keep unless you swap embedding models |
| `EMBEDDING_DIM` | `1024` | Must match the embedding model |
| `LIGHTRAG_URL` | `http://localhost:9621` | Custom LightRAG deployment |
| `DEBOUNCE_SECONDS` | `0.5` | Higher = fewer re-analyses, slower feedback |
| `WATCHER_WORKERS` | `4` | Higher = faster scanning on big machines |

Set them in your shell before running `coderag`, or in a `.env` file at the repo
root. The repo `.env` is read by the CLI (engine selection) and is copied next to
the generated compose file, so compose picks up `OLLAMA_HOST`/embedding/model vars even
when you call `coderag` from a different folder.

### WSL / Taiji_RAG quick start (verified)

When the codeRAG checkout is `/mnt/e/_dev/_Projects/code-lightrag` and the target
project is `/mnt/e/_dev/_Projects/Taiji_RAG`, run from WSL:

```bash
cd /mnt/e/_dev/_Projects/code-lightrag
export CODERAG_COMPOSE_OVERRIDE=/mnt/e/_dev/_Projects/code-lightrag/docker-compose.override.wsl.yml
export WORKSPACE=Taiji_RAG
export WORKSPACE_BIND=/mnt/e/_dev/_Projects/Taiji_RAG
export PYTHON_PATH=python3
export PYTHON_ANALYSER_PATH=/mnt/e/_dev/_Projects/code-lightrag/coderag/cli/analysers/python/python_analyser.py

./coderag/cli/coderag-linux scan /mnt/e/_dev/_Projects/Taiji_RAG
```

`CODERAG_COMPOSE_OVERRIDE` is layered on top of `docker-compose.yml` by the CLI.
`WORKSPACE` must be set on every compose recreate; otherwise LightRAG starts on the
default empty workspace and the graph looks empty. `WORKSPACE_BIND` is both the
container mount and the `SOURCE_ROOT` used by `get_source`.

The default host llama.cpp embedding server on `:1240` (`qwen3-embedding-0.6b`, dim
1024) is auto-managed by `coderag start` / `coderag scan`, so the old `:8081` override
is no longer required for embedding. The server runs with
`--embedding --pooling last -c 2048 --cache-ram 0 --sleep-idle-seconds 60`;
Qwen3 embeddings use the last token, and llama.cpp rejects OpenAI-compatible
requests when pooling is `none`. `--sleep-idle-seconds` frees all GPU memory
when idle while keeping `/health` at 200; the next request reloads the model in
about a second.

## 7. Troubleshooting

### Docker services won't start

- **Docker Desktop not running** → start it, wait for the whale icon, retry.
- **Podman machine not running (Windows/macOS)** → `coderag start` / `coderag mcp`
  auto-start the Podman machine; you can also run `podman machine start` manually.
  If auto-start fails, the error includes the `podman machine start` output.
- **`podman compose` not available** → install Podman Desktop (ships a compose
  provider) or `pip install podman-compose`, then re-run.
- **Ports 9621/9622 in use** → `netstat -ano | findstr 9621`; stop whatever owns them,
  or remap ports in `docker-compose.yml`.
- **Wrong engine picked up** → check `CODERAG_ENGINE` in the repo `.env`
  (`coderag` auto-detects docker first, then podman, when the key is absent).
- **"Workspace mismatch"** → codeRAG restarts the stack with the right `WORKSPACE`
  automatically. If it keeps failing, `coderag stop` then `coderag start <dir>`.

### Ollama unreachable from the container

`coderag query` or prose ingestion times out with an LLM error. Check connectivity:

```bash
sh scripts/dev/diag_ollama.sh
```

- On **Windows/macOS** the container reaches the host via `host.docker.internal`
  (the default). If Docker Desktop's "Host networking" is off, this should still work.
- On **Linux**, containers reach the host via `localhost` only with `network_mode: host`
  or by setting `OLLAMA_HOST=http://localhost:11434` and `extra_hosts`. The simplest fix:

  ```bash
  export OLLAMA_HOST=http://host.docker.internal:11434
  docker run --add-host=host.docker.internal:host-gateway --rm -it curlimages/curl http://host.docker.internal:11434
  ```

  See `scripts/dev/diag_ollama.sh` for the full checks.

### Slow first scan / "worker timeout"

The first embedding of a freshly loaded model can take ~35 s (cold load). LightRAG's
worker timeout is 60 s. With the default `llamacpp` backend, check the embedding
server's health and log:

```bash
curl http://127.0.0.1:1240/health
cat ~/.coderag/logs/llamacpp.log
```

- On **Windows** (Docker Desktop / Podman / WSL), the setup wizard offers an inbound
  Windows Firewall rule `coderag llama.cpp embedding server (TCP 1240)` (Any profile)
  so containers can reach `host.docker.internal:1240`. Without it — or if a
  public-profile block rule exists for the `llama-server` exe — LightRAG fails with
  `APITimeoutError`.
- With the `ollama` backend, wait for the scan to warm up or pre-warm the model:

  ```bash
  curl -X POST http://localhost:11434/api/embeddings \
    -H "Content-Type: application/json" \
    -d '{"model":"bge-m3","input":"warmup"}'
  ```

### `coderag scan` says "no .sln file found"

codeRAG looks for a `.sln` in the given directory and up to 10 levels above it.
Point it at a folder containing (or inside) your solution:

```bash
coderag scan ./MySolution
```

### Entities look wrong / stale

- Re-index from scratch: `coderag scan --clean` (wipes graph + analyser output).
- Multiple projects: each project is a separate workspace. `coderag status` shows the
  active one. Use `coderag graph files --workspace <name>` to target another workspace.

### "MCP not reachable at :9622"

The MCP container takes a moment to become healthy. `coderag mcp` waits up to 60 s.
If it never comes up:

```bash
docker compose logs mcp      # look for a traceback
docker compose ps
```

### Reset everything

```bash
coderag stop                    # docker compose down
docker volume rm coderag_rag_data   # wipe graph data entirely (name may vary)
rm -rf <project>/.coderag       # wipe per-project state
```

---

Next: **[USAGE.md](USAGE.md)** — the full CLI reference · **[MCP_CLIENTS.md](MCP_CLIENTS.md)** — wiring AI agents.
