// Package proxy is a workspace-owning HTTP proxy for LightRAG.
//
// LightRAG has only a global workspace swap endpoint (POST /workspace).
// The proxy serialises swap+forward through a mutex so that each request
// applies the caller's workspace before hitting upstream.
package proxy

import (
	"bytes"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"
)

const HeaderWorkspace = "X-Coderag-Workspace"

// Server forwards requests to a LightRAG instance, applying per-request
// workspace swaps via POST /workspace.
type Server struct {
	lightragURL      string
	client           *http.Client
	mu               sync.Mutex
	currentWorkspace string
}

// NewServer returns a proxy that forwards to lightragURL.
func NewServer(lightragURL string) *Server {
	return &Server{
		lightragURL: strings.TrimSuffix(lightragURL, "/"),
		client: &http.Client{
			Transport: &http.Transport{
				DialContext: (&net.Dialer{
					Timeout:   30 * time.Second,
					KeepAlive: 30 * time.Second,
				}).DialContext,
				TLSClientConfig: &tls.Config{
					// Disable HTTP/2 — httptest.NewServer uses HTTP/1.1 only.
					NextProtos: []string{"http/1.1"},
				},
			},
		},
	}
}

// Handler returns the HTTP handler for the proxy.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(s.handle)
}

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	// /health is served directly by the proxy.
	if r.URL.Path == "/health" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		w.Write([]byte(`{"status":"ok"}`))
		return
	}

	// Lock serialises the workspace swap + forward so LightRAG sees a
	// consistent global workspace per request.
	s.mu.Lock()
	defer s.mu.Unlock()

	// Read the request body once so we can replay it upstream.
	var body []byte
	var err error
	if r.Body != nil {
		body, err = io.ReadAll(r.Body)
		r.Body.Close()
	}
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}

	// Handle the workspace swap endpoint directly.
	if r.URL.Path == "/workspace" && r.Method == http.MethodPost {
		var req struct {
			Workspace string `json:"workspace"`
		}
		if err := json.Unmarshal(body, &req); err != nil {
			http.Error(w, "invalid JSON", http.StatusBadRequest)
			return
		}
		respBody, status, err := s.applyWorkspace(req.Workspace)
		if err != nil {
			http.Error(w, err.Error(), status)
			return
		}
		w.WriteHeader(status)
		w.Write(respBody)
		return
	}

	// Resolve workspace: header takes priority, falls back to current.
	ws := r.Header.Get(HeaderWorkspace)
	if ws == "" {
		ws = s.currentWorkspace
	}
	if ws != "" {
		if err := s.ensureWorkspace(ws); err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
	}

	// Build upstream request: same method, full URI, body.
	upstreamURL := s.lightragURL + r.URL.RequestURI()
	upReq, err := http.NewRequest(r.Method, upstreamURL, io.NopCloser(bytes.NewReader(body)))
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}

	// Copy headers, excluding hop-by-hop / transport headers.
	for key, vals := range r.Header {
		lower := strings.ToLower(key)
		if lower == strings.ToLower(HeaderWorkspace) || lower == "host" || lower == "content-length" {
			continue
		}
		for _, val := range vals {
			upReq.Header.Add(key, val)
		}
	}

	// Forward to upstream.
	resp, err := s.client.Do(upReq)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()

	// Copy status and headers.
	for key, vals := range resp.Header {
		for _, val := range vals {
			w.Header().Add(key, val)
		}
	}
	w.WriteHeader(resp.StatusCode)
	io.Copy(w, resp.Body)
}

// upstreamWorkspace asks LightRAG which workspace is active without changing
// it (GET /workspace is cheap and does not reload the graph).
func (s *Server) upstreamWorkspace() (string, error) {
	resp, err := s.client.Get(s.lightragURL + "/workspace")
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return "", err
	}
	if resp.StatusCode >= 400 {
		return "", fmt.Errorf("workspace query failed: %s", string(body))
	}
	var out struct {
		Workspace string `json:"workspace"`
	}
	if err := json.Unmarshal(body, &out); err != nil {
		return "", err
	}
	return out.Workspace, nil
}

// ensureWorkspace makes sure LightRAG's active workspace matches ws. It first
// checks GET /workspace so repeated requests for the same workspace do not
// trigger POST /workspace (which rebuilds the LightRAG instance and reloads
// the full graph and vector stores every time).
func (s *Server) ensureWorkspace(ws string) error {
	if current, err := s.upstreamWorkspace(); err == nil && current == ws {
		s.currentWorkspace = ws
		return nil
	}
	_, _, err := s.applyWorkspace(ws)
	return err
}

// applyWorkspace POSTs the workspace name to LightRAG's swap endpoint and
// caches it. Must be called while s.mu is held.
func (s *Server) applyWorkspace(ws string) ([]byte, int, error) {
	payload, err := json.Marshal(map[string]string{"workspace": ws})
	if err != nil {
		return nil, http.StatusInternalServerError, err
	}
	resp, err := s.client.Post(s.lightragURL+"/workspace", "application/json", io.NopCloser(bytes.NewReader(payload)))
	if err != nil {
		return nil, http.StatusBadGateway, err
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, resp.StatusCode, err
	}

	if resp.StatusCode >= 400 {
		return body, resp.StatusCode, fmt.Errorf("workspace swap failed: %s", string(body))
	}

	s.currentWorkspace = ws
	return body, resp.StatusCode, nil
}
