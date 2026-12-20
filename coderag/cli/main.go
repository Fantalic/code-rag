package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"text/tabwriter"
	"time"

	"github.com/briandowns/spinner"
	"github.com/coderag/crud"
	"github.com/coderag/graph"
	"github.com/coderag/proc"
	"github.com/coderag/registry"
	"github.com/coderag/settings"
	"github.com/coderag/status"
	"github.com/coderag/watcher"
	"github.com/urfave/cli/v2"
)

var Version = "dev"
var quietMode = false

const agentHelpText = `codeRAG - agent quick reference (full docs: docs/USAGE.md)

INITIALIZE / INDEX A PROJECT FOLDER (there is no init command):
  coderag scan <dir>           auto-detect *.sln / build.zig / Python, index changes
  coderag scan <dir> --clean   wipe graph + analyser output, then re-index
  coderag start <dir>          Docker services + live file watcher

QUERY / EXPLORE FROM THE CLI:
  coderag graph files|deps|cycles    derived file-level graph views
  coderag query "<text>"            LLM answer (needs Ollama)
  coderag status                    service + workspace health
  coderag proxy                     workspace-owning LightRAG proxy (:9623)
  coderag ui                        UI for cwd + open browser (:9624)
  coderag ui serve <workspace>      browser UI pinned to one workspace (:9624)

MCP TOOLS (preferred for agents): get_nodes, node_details, trace_calls,
file_dependencies, dead_code, detect_circular_dependencies, codebase_overview,
get_source, query_codebase, index_coverage, what_changed. All list tools accept
page/per_page (default 100). query_codebase accepts optional path_filter and
entity_type filters; trace_calls traverses callers/callees up to depth 5.
Each tool description refers back here.
Workspaces are per MCP session: call set_workspace(workspace) to switch this
session, or init_workspace(workspace, path) to register a source root.

HELP: coderag --help ; coderag help <command>
DOCS: docs/USAGE.md (CLI), docs/SUPPORTED_FILES.md (languages), docs/INSTALL.md (setup).`

func main() {
	app := &cli.App{
		Name:    "coderag",
		Usage:   "codeRAG — knowledge graph for codebases",
		Version: Version,
		Flags: []cli.Flag{
			&cli.BoolFlag{
				Name:  "quiet",
				Usage: "Suppress informational output, show only errors and results",
			},
			&cli.BoolFlag{
				Name:  "agent-help",
				Usage: "Print a compact agent guide, then exit",
			},
		},
		Before: func(c *cli.Context) error {
			quietMode = c.Bool("quiet")
			if c.Bool("agent-help") {
				fmt.Print(agentHelpText)
				return cli.Exit("", 0)
			}
			return nil
		},
		Commands: []*cli.Command{
			{
				Name:   "start",
				Usage:  "Start Docker services + file watcher",
				Action: startCmd,
				Args:   false,
				Flags: []cli.Flag{
					&cli.StringFlag{
						Name:    "workspace",
						Aliases: []string{"w"},
						Usage:   "Workspace name (default: project folder basename)",
					},
					&cli.BoolFlag{
						Name:   "foreground",
						Hidden: true,
						Usage:  "Run in foreground (used by detached start)",
					},
				},
			},
			{
				Name:   "logs",
				Usage:  "Stream logs from background processes",
				Action: logsCmd,
				Args:   true,
				Flags: []cli.Flag{
					&cli.BoolFlag{Name: "no-follow", Usage: "Print current contents and exit"},
				},
			},
			{
				Name:   "ui",
				Usage:  "Serve the current directory's workspace UI and open it in a browser",
				Action: uiCmd,
				Flags: []cli.Flag{
					&cli.StringFlag{Name: "host", Value: "127.0.0.1", Usage: "UI listen host"},
					&cli.IntFlag{Name: "port", Value: 9624, Usage: "UI listen port"},
				},
				Subcommands: []*cli.Command{
					{
						Name:   "serve",
						Usage:  "Serve a UI bound to one workspace",
						Action: uiServeCmd,
						Args:   true,
						Flags: []cli.Flag{
							&cli.StringFlag{Name: "host", Value: "127.0.0.1", Usage: "UI listen host"},
							&cli.IntFlag{Name: "port", Value: 9624, Usage: "UI listen port"},
						},
					},
				},
			},
			{
				Name:   "proxy",
				Usage:  "Run the workspace-owning LightRAG proxy",
				Action: proxyCmd,
				Flags: []cli.Flag{
					&cli.IntFlag{Name: "port", Value: 9623, Usage: "Proxy listen port"},
					&cli.StringFlag{Name: "lightrag-url", Usage: "LightRAG base URL (default LIGHTRAG_URL or http://127.0.0.1:9621)"},
				},
			},
			{
				Name:   "mcp",
				Usage:  "Start MCP stdio↔SSE bridge for a project directory",
				Action: mcpCmd,
				Args:   true,
				Flags: []cli.Flag{
					&cli.StringFlag{
						Name:    "workspace",
						Aliases: []string{"w"},
						Usage:   "Workspace name (default: project folder basename)",
					},
				},
			},
			{
				Name:   "scan",
				Usage:  "Index a project (*.sln, build.zig, or Python) into the knowledge graph",
				Action: scanCmd,
				Args:   true,
				Flags: []cli.Flag{
					&cli.BoolFlag{
						Name:    "clean",
						Aliases: []string{"c"},
						Usage:   "Clear all existing data in LightRAG before scanning",
					},
					&cli.StringFlag{
						Name:    "workspace",
						Aliases: []string{"w"},
						Usage:   "Workspace name (default: project folder basename)",
					},
				},
			},
			{
				Name:   "webui",
				Usage:  "Start the optional LightRAG WebUI and open it in browser",
				Action: webuiCmd,
			},
			{
				Name:   "watch",
				Usage:  "Start file watcher only",
				Action: watchCmd,
				Args:   true,
				Flags: []cli.Flag{
					&cli.StringFlag{
						Name:    "url",
						Aliases: []string{"u"},
						Usage:   "LightRAG API URL",
						EnvVars: []string{"LIGHTRAG_URL"},
						Value:   "http://localhost:9621",
					},
					&cli.StringFlag{
						Name:    "debounce",
						Aliases: []string{"d"},
						Usage:   "Debounce delay in seconds",
						EnvVars: []string{"DEBOUNCE_SECONDS"},
						Value:   "0.5",
					},
					&cli.StringFlag{
						Name:    "workers",
						Aliases: []string{"w"},
						Usage:   "Number of worker threads",
						EnvVars: []string{"WATCHER_WORKERS"},
						Value:   "4",
					},
					&cli.StringFlag{
						Name:  "workspace",
						Usage: "Workspace name (default: project folder basename)",
					},
				},
			},
			{
				Name:   "status",
				Usage:  "Show running services status",
				Action: statusCmd,
			},
			{
				Name:   "stop",
				Usage:  "Stop all running services",
				Action: stopCmd,
			},
			{
				Name:   "query",
				Usage:  "Query the knowledge graph",
				Action: queryCmd,
				Args:   true,
			},
			{
				Name:  "graph",
				Usage: "Derived file-level views of the knowledge graph",
				Subcommands: []*cli.Command{
					{
						Name:   "files",
						Usage:  "Per-file stats table (nodes, fan-in, fan-out)",
						Action: graphFilesCmd,
						Flags:  graphFlags(),
					},
					{
						Name:   "deps",
						Usage:  "Show file dependencies (refs + dependents)",
						Action: graphDepsCmd,
						Args:   true,
						Flags:  graphFlags(),
					},
					{
						Name:   "cycles",
						Usage:  "Detect dependency cycles between files",
						Action: graphCyclesCmd,
						Flags:  graphFlags(),
					},
				},
			},
			{
				Name:  "projects",
				Usage: "Manage the host-CLI project registry (list, forget)",
				Subcommands: []*cli.Command{
					{
						Name:   "list",
						Usage:  "List every project the CLI has ever scanned or watched",
						Action: projectsListCmd,
					},
					{
						Name:   "forget",
						Usage:  "Remove a project from the registry",
						Action: projectsForgetCmd,
						Args:   true,
					},
				},
			},
		},
	}
	if err := app.Run(os.Args); err != nil {
		log.Fatal(err)
	}
}

func ensureMCP(ctx context.Context, workspace string) error {
	// The host MCP is shared. Session workspaces travel in the SSE request header,
	// so this launcher only needs to know that a server is listening.
	_ = workspace

	// Fast path: if localhost:9622/health returns status < 400, MCP is already healthy.
	req, err := http.NewRequestWithContext(ctx, "GET", "http://127.0.0.1:9622/health", nil)
	if err != nil {
		return err
	}
	resp, err := http.DefaultClient.Do(req)
	if err == nil && resp.StatusCode < 400 {
		resp.Body.Close()
		if !quietMode {
			log.Print("MCP is healthy")
		}
		return nil
	}
	if resp != nil {
		resp.Body.Close()
	}

	// MCP not reachable — launch the host-side Python MCP server detached.
	// It serves all sessions and must go through the workspace proxy (:9623) so
	// the X-Coderag-Workspace session header is applied.
	if err := settings.EnsureRuntimeDirs(); err != nil {
		return fmt.Errorf("ensure runtime dirs: %w", err)
	}
	logPath := settings.PathMCPLog()
	logFile, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0644)
	if err != nil {
		return fmt.Errorf("open mcp log: %w", err)
	}

	interp := os.Getenv("PYTHON_PATH")
	if interp == "" {
		interp = "python"
	}
	cmd := exec.Command(interp, "-m", "coderag_mcp.sse_server")
	cmd.Env = append(os.Environ(),
		"LIGHTRAG_URL=http://127.0.0.1:9623",
		"MCP_HOST=127.0.0.1",
		"MCP_PORT=9622",
	)
	cmd.Stdout = logFile
	cmd.Stderr = logFile
	if runtime.GOOS == "windows" {
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x00000008} // DETACHED_PROCESS
	}
	proc.HideWindow(cmd)
	if !quietMode {
		log.Printf("Starting host MCP SSE (log: %s)", logPath)
	}
	if err := cmd.Start(); err != nil {
		logFile.Close()
		return fmt.Errorf("launch host MCP: %w", err)
	}
	// Child owns the handle now.
	logFile.Close()

	// Poll localhost:9622/health until healthy or timeout (60 s).
	s := spinner.New(spinner.CharSets[11], 100*time.Millisecond)
	s.Suffix = " Waiting for host MCP SSE to become healthy..."
	s.Writer = os.Stderr
	if !quietMode {
		s.Start()
	}

	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()
	timeout := time.After(60 * time.Second)

	for {
		select {
		case <-timeout:
			if !quietMode {
				s.Stop()
			}
			tail := strings.TrimSpace(tailFile(logPath, 4000))
			if tail != "" {
				return fmt.Errorf("timeout waiting for host MCP at http://127.0.0.1:9622/health (log %s):\n%s", logPath, tail)
			}
			return fmt.Errorf("timeout waiting for host MCP at http://127.0.0.1:9622/health (log %s)", logPath)
		case <-ticker.C:
			req, _ := http.NewRequestWithContext(ctx, "GET", "http://127.0.0.1:9622/health", nil)
			resp, err := http.DefaultClient.Do(req)
			if err == nil {
				resp.Body.Close()
				if resp.StatusCode < 400 {
					if !quietMode {
						s.Stop()
						log.Print("host MCP SSE is healthy")
					}
					return nil
				}
			}
		}
	}
}

func tailFile(path string, maxBytes int64) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return ""
	}
	size := st.Size()
	if size > maxBytes {
		if _, err := f.Seek(size-maxBytes, io.SeekStart); err != nil {
			return ""
		}
	}
	b, err := io.ReadAll(f)
	if err != nil {
		return ""
	}
	return string(b)
}

// lightRAGWorkspace returns the workspace reported by a healthy LightRAG
// server and whether the server responded successfully at all.
// webuiRequested reports whether the built-in LightRAG WebUI should be enabled
// when `coderag start` brings services up. It is off by default; set
// LIGHTRAG_WEBUI=1/true/yes/on (environment or repo .env) to turn it on.
func webuiRequested() bool {
	loadRepoEnvFile()
	switch strings.ToLower(strings.TrimSpace(os.Getenv("LIGHTRAG_WEBUI"))) {
	case "1", "true", "yes", "on":
		return true
	}
	return false
}

// lightRAGHealth probes LightRAG's /health and returns the active workspace,
// whether the built-in WebUI is enabled, and whether the server is reachable.
func lightRAGHealth(ctx context.Context) (workspace string, webui bool, healthy bool) {
	req, err := http.NewRequestWithContext(ctx, "GET", "http://localhost:9621/health", nil)
	if err != nil {
		return "", false, false
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", false, false
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return "", false, false
	}
	var health struct {
		WebUIEnabled bool `json:"webui_enabled"`
		Configuration struct {
			Workspace string `json:"workspace"`
		} `json:"configuration"`
	}
	if json.NewDecoder(resp.Body).Decode(&health) != nil {
		return "", false, false
	}
	return health.Configuration.Workspace, health.WebUIEnabled, true
}

// lightRAGWorkspace keeps the older two-value probe used by callers that only
// need to know whether the server is healthy.
func lightRAGWorkspace(ctx context.Context) (string, bool) {
	ws, _, ok := lightRAGHealth(ctx)
	return ws, ok
}

func ensureLightRAG(ctx context.Context, workspace string) error {
	return ensureLightRAGMode(ctx, workspace, webuiRequested(), false)
}

// ensureLightRAGMode ensures the embedding server, workspace proxy and
// LightRAG container are running. wantWebUI selects the WebUI mode when the
// container is started; enforceWebUI recreates a healthy container whose mode
// differs (used by `coderag start` and `coderag webui`). Other callers such as
// `coderag mcp` leave a healthy container alone.
func ensureLightRAGMode(ctx context.Context, workspace string, wantWebUI, enforceWebUI bool) error {
	// Keep the embedding endpoint alive even if LightRAG is already running;
	// scans/query fail with worker timeouts when the embedder is down.
	if err := ensureLlamaEmbedding(ctx); err != nil {
		return fmt.Errorf("ensure llama.cpp embedding server: %w", err)
	}
	// The workspace proxy must be up before any workspace-scoped call.
	if err := ensureProxy(ctx); err != nil {
		return fmt.Errorf("ensure workspace proxy: %w", err)
	}

	active, currentWebUI, healthy := lightRAGHealth(ctx)
	if healthy && (!enforceWebUI || currentWebUI == wantWebUI) {
		if !quietMode {
			log.Printf("LightRAG is healthy (workspace: '%s')", active)
		}
		return nil
	}
	if healthy && enforceWebUI && currentWebUI != wantWebUI {
		if !quietMode {
			if wantWebUI {
				log.Printf("Restarting LightRAG to enable the WebUI...")
			} else {
				log.Printf("Restarting LightRAG to disable the WebUI...")
			}
		}
	}

	// Server is not reachable (or needs a WebUI mode change): start/recreate
	// the containers, then wait for health.
	composeFile := findComposeFile()
	if composeFile == "" {
		return fmt.Errorf("docker-compose.yml not found; run coderag from the codeRAG repo root or set CODERAG_COMPOSE=<path>")
	}
	if err := ensureEngineRunning(ctx); err != nil {
		return fmt.Errorf("container engine not ready: %w", err)
	}

	if !quietMode {
		log.Printf("Starting Docker services with workspace '%s'...", workspace)
	}

	webuiEnv := "LIGHTRAG_WEBUI=0"
	if wantWebUI {
		webuiEnv = "LIGHTRAG_WEBUI=1"
	}
	upCmd := composeCmd(ctx, "-f", composeFile, "up", "-d")
	upCmd.Env = append(os.Environ(), append([]string{"WORKSPACE=" + workspace, webuiEnv}, embeddingComposeEnv()...)...)
	var composeOut bytes.Buffer
	upCmd.Stdout = &composeOut
	upCmd.Stderr = &composeOut
	if err := upCmd.Run(); err != nil {
		if msg := strings.TrimSpace(composeOut.String()); msg != "" {
			return fmt.Errorf("docker compose failed: %w: %s", err, msg)
		}
		return fmt.Errorf("docker compose failed: %w", err)
	}

	s := spinner.New(spinner.CharSets[11], 100*time.Millisecond)
	s.Suffix = " Waiting for LightRAG to become healthy..."
	s.Writer = os.Stderr
	if !quietMode {
		s.Start()
	}

	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()
	timeout := time.After(120 * time.Second)

	for {
		select {
		case <-timeout:
			if !quietMode {
				s.Stop()
			}
			return fmt.Errorf("timeout waiting for LightRAG at http://localhost:9621/health")
		case <-ticker.C:
			if _, webui, ok := lightRAGHealth(ctx); ok && webui == wantWebUI {
				if !quietMode {
					s.Stop()
					log.Print("LightRAG is healthy")
				}
				coderagDir := filepath.Join(filepath.Dir(composeFile), ".coderag")
				_ = captureDockerLogs(filepath.Join(coderagDir, "docker-logs"))
				return nil
			}
		}
	}
}

// embeddingComposeEnv returns the environment compose needs to bind LightRAG
// to the selected embedding backend: llama.cpp's OpenAI-compatible endpoint
// by default, or Ollama when EMBEDDING_BACKEND=ollama.
func embeddingComposeEnv() []string {
	if embeddingBackend() == "ollama" {
		host := os.Getenv("OLLAMA_HOST")
		if host == "" {
			host = "http://host.docker.internal:11434"
		}
		model := os.Getenv("EMBEDDING_MODEL")
		if model == "" {
			model = "bge-m3:latest"
		}
		dim := os.Getenv("EMBEDDING_DIM")
		if dim == "" {
			dim = "1024"
		}
		return []string{
			"EMBEDDING_BINDING=ollama",
			"EMBEDDING_BINDING_HOST=" + host,
			"EMBEDDING_MODEL=" + model,
			"EMBEDDING_DIM=" + dim,
		}
	}
	return []string{
		"EMBEDDING_BINDING=openai",
		fmt.Sprintf("EMBEDDING_BINDING_HOST=http://host.docker.internal:%d/v1", embeddingPort()),
		"EMBEDDING_BINDING_API_KEY=llama",
		"EMBEDDING_MODEL=" + embeddingAlias(),
		"EMBEDDING_DIM=1024",
	}
}

func findComposeFile() string {
	if p := os.Getenv("CODERAG_COMPOSE"); p != "" {
		if _, err := os.Stat(p); err == nil {
			abs, _ := filepath.Abs(p)
			return abs
		}
	}

	find := func(c string) string {
		if c == "" {
			return ""
		}
		abs, err := filepath.Abs(c)
		if err != nil {
			return ""
		}
		if _, err := os.Stat(abs); err == nil {
			return abs
		}
		return ""
	}

	if f := find("docker-compose.yml"); f != "" {
		return f
	}
	if f := find("../docker-compose.yml"); f != "" {
		return f
	}
	if exe, err := os.Executable(); err == nil {
		if f := find(filepath.Join(filepath.Dir(exe), "docker-compose.yml")); f != "" {
			return f
		}
	}

	walkUp := func(start string) string {
		for d := start; ; d = filepath.Dir(d) {
			if f := find(filepath.Join(d, "docker-compose.yml")); f != "" {
				return f
			}
			if filepath.Dir(d) == d {
				break
			}
		}
		return ""
	}
	if wd, err := os.Getwd(); err == nil {
		if f := walkUp(wd); f != "" {
			return f
		}
	}
	if exe, err := os.Executable(); err == nil {
		if f := walkUp(filepath.Dir(exe)); f != "" {
			return f
		}
	}

	return materializeComposeFile()
}

// materializeComposeFile writes the embedded docker-compose.yml into a
// per-user cache directory so coderag works from any working directory.
func materializeComposeFile() string {
	dir := userCacheDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return ""
	}
	content := string(embeddedCompose)
	if repo := repoRoot(); repo != "" {
		content = strings.ReplaceAll(content, "context: .", "context: "+repo)
		content = strings.ReplaceAll(content, "./rag_input", filepath.Join(repo, "rag_input"))
	}
	dst := filepath.Join(dir, "docker-compose.yml")
	if cur, err := os.ReadFile(dst); err == nil && string(cur) == content {
		syncRepoEnvFile(dir)
		return dst
	}
	if err := os.WriteFile(dst, []byte(content), 0o644); err != nil {
		return ""
	}
	syncRepoEnvFile(dir)
	return dst
}

// syncRepoEnvFile copies the repo-root .env next to the cached compose file so
// ${VAR} substitution in docker-compose.yml keeps working when coderag runs
// from any folder (compose reads .env from the project directory).
func syncRepoEnvFile(composeDir string) {
	root := repoRoot()
	if root == "" {
		return
	}
	data, err := os.ReadFile(filepath.Join(root, ".env"))
	if err != nil {
		return // no repo .env; nothing to sync
	}
	dst := filepath.Join(composeDir, ".env")
	if cur, err := os.ReadFile(dst); err == nil && string(cur) == string(data) {
		return
	}
	_ = os.WriteFile(dst, data, 0o644)
}

func userCacheDir() string {
	if d, err := os.UserCacheDir(); err == nil {
		return filepath.Join(d, "coderag")
	}
	return filepath.Join(os.TempDir(), "coderag")
}

// repoRoot locates the codeRAG repository (containing the Dockerfile and
// coderag/lightrag) by walking up from the working directory and the
// executable directory.
func repoRoot() string {
	roots := []string{}
	if wd, err := os.Getwd(); err == nil {
		roots = append(roots, wd)
	}
	if exe, err := os.Executable(); err == nil {
		roots = append(roots, filepath.Dir(exe))
	}
	for _, start := range roots {
		for d := start; ; d = filepath.Dir(d) {
			if _, err := os.Stat(filepath.Join(d, "Dockerfile")); err == nil {
				if _, err := os.Stat(filepath.Join(d, "coderag", "lightrag")); err == nil {
					return d
				}
			}
			if filepath.Dir(d) == d {
				break
			}
		}
	}
	return ""
}

func inputDirOrDefault(c *cli.Context) string {
	inputDir := c.Args().First()
	if inputDir == "" {
		var err error
		inputDir, err = os.Getwd()
		if err != nil {
			log.Fatalf("get current directory: %v", err)
		}
	}
	abs, err := filepath.Abs(inputDir)
	if err == nil {
		inputDir = abs
	}
	return inputDir
}

// startDetached spawns a detached child process to run the foreground
// `start` command, writing its output to the background log and writing
// the child PID to the PID file.
func startDetached(inputDir, workspace string) error {
	if err := settings.EnsureRuntimeDirs(); err != nil {
		return fmt.Errorf("ensure runtime dirs: %w", err)
	}

	absDir, err := filepath.Abs(inputDir)
	if err != nil {
		return fmt.Errorf("resolve absolute path: %w", err)
	}

	logFile, err := os.OpenFile(settings.PathStartLog(), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
	if err != nil {
		return fmt.Errorf("open start log: %w", err)
	}

	exe, err := os.Executable()
	if err != nil {
		logFile.Close()
		return fmt.Errorf("find executable: %w", err)
	}

	// Flags must precede the positional directory so urfave/cli parses --foreground.
	args := []string{"start", "--foreground", absDir}
	if workspace != "" {
		args = append(args, "--workspace", workspace)
	}

	cmd := exec.Command(exe, args...)
	cmd.Dir = absDir
	cmd.Stdin = nil
	cmd.Stdout = logFile
	cmd.Stderr = logFile
	configureDetach(cmd)

	if err := cmd.Start(); err != nil {
		logFile.Close()
		return fmt.Errorf("start detached process: %w", err)
	}

	// Write PID file in the parent; child keeps the log open.
	if err := os.WriteFile(settings.PathStartPID(), []byte(strconv.Itoa(cmd.Process.Pid)), 0644); err != nil {
		logFile.Close()
		return fmt.Errorf("write PID file: %w", err)
	}

	if !quietMode {
		log.Printf("started in background (PID %d); follow with coderag logs start", cmd.Process.Pid)
	}
	return nil
}

func startCmd(c *cli.Context) error {
	// Load repo .env first so CODERAG_WSL_* there override config.json.
	loadRepoEnvFile()
	cfg, err := settings.Load()
	if err != nil {
		return fmt.Errorf("load settings: %w", err)
	}

	inputDir := inputDirOrDefault(c)
	if _, err := os.Stat(inputDir); err != nil {
		return fmt.Errorf("directory not found: %s", inputDir)
	}

	// Background mode: detach a child process and return immediately.
	if cfg.Start.Background && !c.Bool("foreground") {
		return startDetached(inputDir, c.String("workspace"))
	}

	// Optional WSL settings: only configured values are merged into
	// ~/.wslconfig on Windows (empty values leave the file untouched).
	if changed, err := applyWSLConfig(cfg.WSL); err != nil {
		log.Printf("warning: could not update ~/.wslconfig: %v", err)
	} else if changed && !quietMode {
		log.Printf("Updated ~/.wslconfig from coderag config (run 'wsl --shutdown' to apply)")
	}

	// `start` only brings up shared services. Projects are selected per session.
	ws := c.String("workspace")
	if ws == "" {
		ws = "coderag"
	}
	ctx := context.Background()
	if err := ensureLightRAGMode(ctx, ws, webuiRequested(), true); err != nil {
		return fmt.Errorf("failed to start LightRAG: %w", err)
	}
	if err := ensureProxy(ctx); err != nil {
		return fmt.Errorf("failed to start workspace proxy: %w", err)
	}
	if cfg.Start.MCP {
		if err := ensureMCP(ctx, ws); err != nil {
			return fmt.Errorf("failed to start MCP: %w", err)
		}
	}

	if !quietMode {
		log.Printf("Services ready (bootstrap workspace: '%s')", ws)
		log.Printf("Workspace proxy: http://%s", proxyAddr)
		if webuiRequested() {
			log.Printf("WebUI: http://localhost:9621/webui")
		} else {
			log.Printf("WebUI: disabled (run 'coderag webui' or set LIGHTRAG_WEBUI=1)")
		}
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	<-sigCh
	if !quietMode {
		log.Print("Shutting down...")
	}
	return nil
}

func webuiCmd(c *cli.Context) error {
	// Start the optional LightRAG WebUI on demand: this enables the WebUI
	// (recreating the LightRAG container if it was running API-only) and then
	// opens the browser.
	if err := ensureLightRAGMode(context.Background(), "coderag", true, true); err != nil {
		return fmt.Errorf("start WebUI: %w", err)
	}
	url := "http://localhost:9621/webui"
	log.Printf("Opening %s in browser...", url)
	return openBrowser(url)
}

func openBrowser(url string) error {
	switch runtime.GOOS {
	case "linux":
		return exec.Command("xdg-open", url).Start()
	case "darwin":
		return exec.Command("open", url).Start()
	case "windows":
		cmd := exec.Command("cmd", "/c", "start", url)
		proc.HideWindow(cmd)
		return cmd.Start()
	default:
		return fmt.Errorf("unsupported platform: %s", runtime.GOOS)
	}
}

func watchCmd(c *cli.Context) error {
	inputDir := inputDirOrDefault(c)
	if _, err := os.Stat(inputDir); err != nil {
		return fmt.Errorf("directory not found: %s", inputDir)
	}

	// Workspace-scoped requests must go through the workspace proxy so the
	// X-Coderag-Workspace header is applied. The legacy --url flag stays defined
	// for compatibility but is no longer used as the watcher base URL.
	if err := ensureProxy(context.Background()); err != nil {
		return err
	}

	debounce, _ := strconv.ParseFloat(c.String("debounce"), 64)
	if debounce <= 0 {
		debounce = 0.5
	}

	workers, _ := strconv.Atoi(c.String("workers"))
	if workers <= 0 {
		workers = 4
	}

	cfg := &watcher.Config{
		InputDir:     inputDir,
		DebounceSecs: debounce,
		MaxWorkers:   workers,
		// fsnotify detects untracked new files and submodule changes at once;
		// git polling only sees tracked files in the parent repo.
		UseGit: false,
		LightRAGConfig: &crud.Config{
			BaseURL: "http://127.0.0.1:9623",
			Timeout: 30 * time.Second,
		},
	}

	// Status reporter for the whole watch session (WebUI Scan tab live view)
	rep := status.New("http://127.0.0.1:9623")
	defer rep.Close()
	restoreRep := status.SetDefault(rep)
	defer restoreRep()
	rep.Stage("watch", "watch session started: %s", inputDir)
	wsName, err := resolveWorkspace(c, inputDir)
	if err != nil {
		return err
	}
	pushProjectStart(inputDir, wsName, "csharp", "http://127.0.0.1:9623")

	// Scope watcher requests to this workspace without changing global state.
	cfg.LightRAGConfig.Workspace = wsName

	// Branch-switch coordination: the branch watcher pauses event processing
	// while it imports the target branch's graph and refreshes the tree.
	var paused atomic.Bool
	done := make(chan struct{})
	cfg.IsPaused = paused.Load
	cfg.OnSynced = func() { syncGraphSnapshot(inputDir, wsName) }

	w, err := watcher.NewWatcher(cfg)
	if err != nil {
		return fmt.Errorf("create watcher: %w", err)
	}
	if err := w.Start(); err != nil {
		return fmt.Errorf("start watcher: %w", err)
	}
	go watchGitBranchChanges(done, inputDir, wsName, &paused)

	if !quietMode {
		log.Printf("Watching %s (press Ctrl+C to stop)", inputDir)
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	<-sigCh
	if !quietMode {
		log.Print("Shutting down...")
	}

	w.Stop()
	close(done)
	return nil
}

func statusCmd(c *cli.Context) error {
	client := crud.NewConfig()
	lightragStatus := "not running"
	workspace := "-"
	webuiStatus := "not running"

	req, err := http.NewRequest("GET", client.BaseURL+"/health", nil)
	if err == nil {
		for k, v := range client.Headers() {
			req.Header.Set(k, v)
		}
		resp, err := http.DefaultClient.Do(req)
		if err == nil {
			defer resp.Body.Close()
			if resp.StatusCode < 400 {
				var health struct {
					LightRAGStopped bool `json:"lightrag_stopped"`
					WebUIEnabled    bool `json:"webui_enabled"`
					Configuration   struct {
						Workspace string `json:"workspace"`
					} `json:"configuration"`
				}
				if json.NewDecoder(resp.Body).Decode(&health) == nil {
					workspace = health.Configuration.Workspace
					if health.WebUIEnabled {
						webuiStatus = "http://localhost:9621/webui"
					} else {
						webuiStatus = "disabled"
					}
					if health.LightRAGStopped {
						lightragStatus = "idle-stopped (wakes on demand)"
					} else {
						lightragStatus = "running"
					}
				} else {
					lightragStatus = "running"
				}
			} else {
				lightragStatus = fmt.Sprintf("error (HTTP %d)", resp.StatusCode)
			}
		}
	}

	mcpStatus := "not running"
	mcpResp, err := http.Get("http://127.0.0.1:9622/health")
	if err == nil {
		mcpResp.Body.Close()
		if mcpResp.StatusCode < 400 {
			mcpStatus = "running"
		}
	}

	fmt.Printf("\n  codeRAG v%s\n\n", Version)
	fmt.Printf("  %-20s %s\n", "LightRAG API:", lightragStatus)
	fmt.Printf("  %-20s %s\n", "MCP SSE:", mcpStatus)
	fmt.Printf("  %-20s %s\n", "Workspace:", workspace)
	fmt.Printf("  %-20s %s\n", "WebUI:", webuiStatus)

	return nil
}

func stopCmd(c *cli.Context) error {
	composeFile := findComposeFile()
	if composeFile == "" {
		return fmt.Errorf("docker-compose.yml not found; run coderag from the codeRAG repo root or set CODERAG_COMPOSE=<path>")
	}
	cmd := composeCmd(context.Background(), "-f", composeFile, "down")
	cmd.Stdout = nil
	cmd.Stderr = nil
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("docker compose down failed: %w", err)
	}
	if !quietMode {
		log.Print("All services stopped")
	}
	return nil
}

func queryCmd(c *cli.Context) error {
	queryText := c.Args().First()
	if queryText == "" {
		return fmt.Errorf("usage: coderag query \"<text>\"")
	}

	client := crud.NewConfig()
	result, err := client.Query(queryText)
	if err != nil {
		return fmt.Errorf("query failed: %w", err)
	}

	fmt.Printf("%v\n", result)
	return nil
}

func graphFlags() []cli.Flag {
	return []cli.Flag{
		&cli.StringFlag{
			Name:    "workspace",
			Aliases: []string{"w"},
			Usage:   "LightRAG workspace to query (default: currently active)",
			Value:   "",
		},
		&cli.StringFlag{
			Name:    "url",
			Aliases: []string{"u"},
			Usage:   "LightRAG API URL",
			EnvVars: []string{"LIGHTRAG_URL"},
			Value:   "http://localhost:9621",
		},
	}
}

func loadFileGraph(c *cli.Context) (*graph.FileGraph, error) {
	client := &crud.Config{BaseURL: c.String("url")}
	if ws := c.String("workspace"); ws != "" {
		client.Workspace = ws
	}
	snap, err := client.GetGraphSnapshot()
	if err != nil {
		return nil, fmt.Errorf("fetch graph: %w", err)
	}
	return graph.Build(snap.Nodes, snap.Edges), nil
}

func graphFilesCmd(c *cli.Context) error {
	g, err := loadFileGraph(c)
	if err != nil {
		return err
	}

	w := tabwriter.NewWriter(os.Stdout, 0, 4, 2, ' ', 0)
	fmt.Fprintln(w, "FILE\tNODES\tFAN-IN\tFAN-OUT")
	for _, s := range g.Stats() {
		fmt.Fprintf(w, "%s\t%d\t%d\t%d\n", s.FilePath, s.Nodes, s.FanIn, s.FanOut)
	}
	w.Flush()
	return nil
}

func graphDepsCmd(c *cli.Context) error {
	arg := c.Args().First()
	if arg == "" {
		return fmt.Errorf("usage: coderag graph deps <file>")
	}

	g, err := loadFileGraph(c)
	if err != nil {
		return err
	}

	file, ok := g.ResolveFile(arg)
	if !ok {
		return fmt.Errorf("no file in the graph matches %q", arg)
	}

	fmt.Printf("File: %s\n", file)

	refs := g.Refs(file)
	if len(refs) == 0 {
		fmt.Println("References: (none)")
	} else {
		fmt.Printf("References (%d):\n", len(refs))
		for _, r := range refs {
			fmt.Printf("  %s\n", r)
		}
	}

	deps := g.Dependents(file)
	if len(deps) == 0 {
		fmt.Println("Dependents: (none)")
	} else {
		fmt.Printf("Dependents (%d):\n", len(deps))
		for _, d := range deps {
			fmt.Printf("  %s\n", d)
		}
	}

	entities := g.Entities(file)
	if len(entities) > 0 {
		fmt.Printf("Entities (%d):\n", len(entities))
		for _, e := range entities {
			fmt.Printf("  %s\n", e)
		}
	}
	return nil
}

func graphCyclesCmd(c *cli.Context) error {
	g, err := loadFileGraph(c)
	if err != nil {
		return err
	}

	cycles := g.Cycles()
	if len(cycles) == 0 {
		fmt.Println("No dependency cycles found.")
		return nil
	}
	fmt.Printf("Dependency cycles found (%d):\n", len(cycles))
	for i, cyc := range cycles {
		fmt.Printf("  Cycle %d: %s\n", i+1, strings.Join(cyc, " -> "))
	}
	return nil
}

func mcpCmd(c *cli.Context) error {
	inputDir := inputDirOrDefault(c)
	if _, err := os.Stat(inputDir); err != nil {
		return fmt.Errorf("directory not found: %s", inputDir)
	}

	ws, err := resolveWorkspace(c, inputDir)
	if err != nil {
		return err
	}
	ctx := context.Background()
	// A new agent session starts here: make sure LightRAG and the embedding
	// server are up before the MCP bridge connects clients.
	if err := ensureLightRAG(ctx, ws); err != nil {
		return fmt.Errorf("failed to ensure LightRAG: %w", err)
	}
	if err := ensureMCP(ctx, ws); err != nil {
		return fmt.Errorf("failed to ensure MCP services: %w", err)
	}

	// Progress reporter for the watchdog's background graph updates (the
	// MCP bridge blocks here until the session ends, so the reporter and
	// status.Default stay live for the whole watchdog lifetime).
	rep := status.New("http://127.0.0.1:9623")
	restoreRep := status.SetDefault(rep)
	defer restoreRep()
	defer rep.Close()

	go startWatchdogBackground(inputDir, ws)

	log.Print("Connecting to MCP SSE bridge...")
	return runSSEBridge(ctx, ws)
}

func startWatchdogBackground(inputDir, workspace string) {
	// Branch-switch coordination: the branch watcher pauses event processing
	// while it imports the target branch's graph and refreshes the tree.
	var paused atomic.Bool
	cfg := &watcher.Config{
		InputDir:     inputDir,
		DebounceSecs: 0.5,
		MaxWorkers:   4,
		// fsnotify detects untracked new files and submodule changes at once;
		// git polling only sees tracked files in the parent repo.
		UseGit:         false,
		LightRAGConfig: crud.NewConfig(),
		IsPaused:       paused.Load,
		OnSynced:       func() { syncGraphSnapshot(inputDir, workspace) },
	}
	cfg.LightRAGConfig.Workspace = workspace

	w, err := watcher.NewWatcher(cfg)
	if err != nil {
		log.Printf("Watchdog: failed to create watcher: %v", err)
		return
	}

	log.Printf("Watchdog: started, watching %s", inputDir)

	if err := w.Start(); err != nil {
		log.Printf("Watchdog: stopped with error: %v", err)
		return
	}
	go watchGitBranchChanges(nil, inputDir, workspace, &paused)
	log.Printf("Watchdog: stopped")
}

func projectName(inputDir string) string {
	return registry.WorkspaceFromPath(inputDir)
}

// resolveWorkspace determines the workspace name for a project directory.
// It resolves explicit --workspace overrides, rejects workspace collisions,
// and persists project metadata without changing any global focus.
func resolveWorkspace(c *cli.Context, inputDir string) (string, error) {
	abs, err := filepath.Abs(inputDir)
	if err != nil {
		return "", fmt.Errorf("resolve path: %w", err)
	}
	reg := registry.New(registry.DefaultPath())
	id := registry.NewID(abs)
	p, found := reg.Get(id)
	if !found {
		p = registry.Project{ID: id, Path: abs, Name: registry.WorkspaceFromPath(abs)}
	}
	explicit := strings.TrimSpace(c.String("workspace"))
	if explicit != "" {
		p.Workspace = explicit
	}
	ws := reg.EffectiveWorkspace(p)

	// Reject a collision before any stub or override is persisted.
	if conflicts := reg.WorkspaceCollisions(ws, id); len(conflicts) > 0 {
		return "", fmt.Errorf(
			"workspace %q is already used by project %q (%s); choose a unique --workspace",
			ws, conflicts[0].Name, conflicts[0].Path,
		)
	}

	if !found {
		if _, err := reg.Upsert(p, nil); err != nil {
			return "", fmt.Errorf("persist project: %w", err)
		}
	} else if explicit != "" {
		if err := reg.SetWorkspace(id, explicit); err != nil {
			return "", fmt.Errorf("set workspace: %w", err)
		}
	}
	return ws, nil
}

func captureDockerLogs(logsDir string) error {
	if err := os.MkdirAll(logsDir, 0755); err != nil {
		return fmt.Errorf("create logs dir: %w", err)
	}
	composeFile := findComposeFile()
	if composeFile == "" {
		return fmt.Errorf("docker-compose.yml not found; run coderag from the codeRAG repo root or set CODERAG_COMPOSE=<path>")
	}
	cmd := composeCmd(context.Background(), "-f", composeFile, "logs", "--no-color", "--timestamps")
	out, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("docker logs: %w", err)
	}
	logFile := filepath.Join(logsDir, fmt.Sprintf("docker_%s.log", time.Now().Format("20060102_150405")))
	if err := os.WriteFile(logFile, out, 0644); err != nil {
		return fmt.Errorf("write log file: %w", err)
	}
	log.Printf("Docker logs saved to %s", logFile)
	return nil
}
