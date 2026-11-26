package main

import (
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"

	"github.com/coderag/proc"
	"github.com/coderag/registry"
	"github.com/urfave/cli/v2"
)

const uiIndex = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>codeRAG workspace</title>
<style>
body { font-family: system-ui, sans-serif; margin: 2rem; color: #222; }
h1 { font-size: 1.4rem; }
code, pre { background: #f4f4f4; padding: .2rem .4rem; }
#graph { white-space: pre-wrap; max-height: 60vh; overflow: auto; border: 1px solid #ddd; padding: 1rem; }
</style>
</head>
<body>
<h1>codeRAG: <span id="workspace">…</span></h1>
<p>This UI is bound to one workspace. There is no workspace switcher.</p>
<button id="refresh">Refresh graph summary</button>
<pre id="graph">Loading…</pre>
<script>
async function loadMeta() {
  const res = await fetch('/api/meta');
  const meta = await res.json();
  document.getElementById('workspace').textContent = meta.workspace;
}
async function loadGraph() {
  const out = document.getElementById('graph');
  out.textContent = 'Loading…';
  const res = await fetch('/api/graphs');
  const text = await res.text();
  try {
    const data = JSON.parse(text);
    out.textContent = JSON.stringify({
      nodes: (data.nodes || []).length,
      edges: (data.edges || []).length,
      sample: (data.nodes || []).slice(0, 20)
    }, null, 2);
  } catch (e) {
    out.textContent = text;
  }
}
document.getElementById('refresh').addEventListener('click', loadGraph);
loadMeta();
loadGraph();
</script>
</body>
</html>
`

func uiProxyURL() string {
	if configured := strings.TrimSpace(os.Getenv("CODERAG_PROXY_URL")); configured != "" {
		return strings.TrimSuffix(configured, "/")
	}
	return "http://127.0.0.1:9623"
}

// uiWorkspaceForDir resolves the same workspace that coderag mcp would use for
// this directory, without writing focus or swapping the LightRAG workspace.
func uiWorkspaceForDir(dir string) string {
	abs, err := filepath.Abs(dir)
	if err != nil {
		abs = dir
	}
	reg := registry.New(registry.DefaultPath())
	if p, ok := reg.FindByPath(abs); ok {
		if ws := reg.EffectiveWorkspace(p); ws != "" {
			return ws
		}
	}
	return registry.WorkspaceFromPath(abs)
}

// uiCmd is the default coderag ui action. It serves the current directory's
// workspace and opens it in the default browser.
func uiCmd(c *cli.Context) error {
	cwd, err := os.Getwd()
	if err != nil {
		return fmt.Errorf("resolve working directory: %w", err)
	}
	return serveUI(uiWorkspaceForDir(cwd), c.String("host"), c.Int("port"), true)
}

// uiServeCmd serves a read-only UI pinned to an explicitly named workspace.
func uiServeCmd(c *cli.Context) error {
	// urfave/cli stops parsing flags at the first positional argument, so
	// read --host/--port from the raw argv before resolving the workspace.
	host := c.String("host")
	if host == "" {
		host = "127.0.0.1"
	}
	port := c.Int("port")
	if port <= 0 {
		port = 9624
	}
	workspace := ""
	for i := 1; i < len(os.Args); i++ {
		arg := os.Args[i]
		switch {
		case arg == "--host" && i+1 < len(os.Args):
			host = os.Args[i+1]
			i++
		case strings.HasPrefix(arg, "--host="):
			host = strings.TrimPrefix(arg, "--host=")
		case arg == "--port" && i+1 < len(os.Args):
			if parsed, err := strconv.Atoi(os.Args[i+1]); err == nil {
				port = parsed
			}
			i++
		case strings.HasPrefix(arg, "--port="):
			if parsed, err := strconv.Atoi(strings.TrimPrefix(arg, "--port=")); err == nil {
				port = parsed
			}
		case arg == "ui" || arg == "serve" || strings.HasPrefix(arg, "-"):
			continue
		case workspace == "":
			workspace = arg
		}
	}
	if workspace == "" {
		return fmt.Errorf("usage: coderag ui serve <workspace>")
	}
	return serveUI(workspace, host, port, false)
}

// serveUI binds first so the browser always gets a listening URL.
func serveUI(workspace, host string, port int, withBrowser bool) error {
	if strings.TrimSpace(workspace) == "" {
		return fmt.Errorf("workspace cannot be empty")
	}
	if host == "" {
		host = "127.0.0.1"
	}
	if port <= 0 {
		port = 9624
	}
	addr := fmt.Sprintf("%s:%d", host, port)
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", addr, err)
	}
	browserHost := host
	if host == "0.0.0.0" || host == "::" {
		browserHost = "127.0.0.1"
	}
	url := fmt.Sprintf("http://%s:%d", browserHost, port)
	fmt.Printf("codeRAG UI for workspace %q: %s\n", workspace, url)
	if withBrowser {
		openInBrowser(url)
	}
	return http.Serve(listener, uiHandler(workspace))
}

// uiHandler pins every graph request to the workspace chosen at startup.
func uiHandler(workspace string) http.Handler {
	proxyURL := uiProxyURL()
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		fmt.Fprint(w, uiIndex)
	})
	mux.HandleFunc("/api/meta", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"workspace":%q}`, workspace)
	})
	mux.HandleFunc("/api/graphs", func(w http.ResponseWriter, r *http.Request) {
		// A workspace query argument is ignored: the UI can only show the
		// workspace it was started with.
		if r.URL.Query().Has("workspace") {
			http.Error(w, "workspace is fixed for this UI", http.StatusForbidden)
			return
		}
		target := proxyURL + "/graphs?label=*&max_nodes=500"
		req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, target, nil)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
		req.Header.Set("X-Coderag-Workspace", workspace)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
		defer resp.Body.Close()
		for key, vals := range resp.Header {
			for _, val := range vals {
				w.Header().Add(key, val)
			}
		}
		w.WriteHeader(resp.StatusCode)
		io.Copy(w, resp.Body)
	})
	return mux
}

// openInBrowser launches the system browser. CODERAG_BROWSER overrides the
// command, which is useful for launchers that need a custom handler.
func openInBrowser(url string) {
	custom := strings.Fields(strings.TrimSpace(os.Getenv("CODERAG_BROWSER")))
	var cmd *exec.Cmd
	if len(custom) > 0 {
		cmd = exec.Command(custom[0], append(custom[1:], url)...)
	} else {
		switch runtime.GOOS {
		case "windows":
			cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
		case "darwin":
			cmd = exec.Command("open", url)
		default:
			cmd = exec.Command("xdg-open", url)
		}
	}
	proc.HideWindow(cmd)
	if err := cmd.Start(); err != nil {
		fmt.Fprintf(os.Stderr, "could not open browser: %v\n", err)
		return
	}
	go cmd.Wait()
}
