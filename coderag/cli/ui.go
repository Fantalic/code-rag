package main

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"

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

// uiServeCmd serves a read-only UI pinned to a single workspace. Every graph
// request carries the fixed workspace header through the workspace proxy.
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
	addr := fmt.Sprintf("%s:%d", host, port)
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

	fmt.Printf("codeRAG UI for workspace %q: http://%s\n", workspace, addr)
	return http.ListenAndServe(addr, mux)
}
