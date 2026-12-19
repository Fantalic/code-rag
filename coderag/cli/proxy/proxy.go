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
	"log"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const HeaderWorkspace = "X-Coderag-Workspace"

// Options configures optional idle shutdown and on-demand wakeup of the
// upstream LightRAG container. IdleTimeout <= 0 disables idle shutdown.
type Options struct {
	IdleTimeout       time.Duration
	IdleCheckInterval time.Duration
	WakeTimeout       time.Duration
	StopUpstream      func() error
	StartUpstream     func() error
}

// Server forwards requests to a LightRAG instance, applying per-request
// workspace swaps via POST /workspace.
type Server struct {
	lightragURL      string
	client           *http.Client
	mu               sync.Mutex
	currentWorkspace string

	idleTimeout       time.Duration
	idleCheckInterval time.Duration
	wakeTimeout       time.Duration
	stopUpstream      func() error
	startUpstream     func() error
	lastActivity      atomic.Int64
	stopped           atomic.Bool
}

// NewServer returns a proxy that forwards to lightragURL.
func NewServer(lightragURL string) *Server {
	return NewServerWithOptions(lightragURL, Options{})
}

// NewServerWithOptions returns a proxy with optional idle shutdown/wakeup hooks.
func NewServerWithOptions(lightragURL string, opts Options) *Server {
	s := &Server{
		lightragURL:       strings.TrimSuffix(lightragURL, "/"),
		idleTimeout:       opts.IdleTimeout,
		idleCheckInterval: opts.IdleCheckInterval,
		wakeTimeout:       opts.WakeTimeout,
		stopUpstream:      opts.StopUpstream,
		startUpstream:     opts.StartUpstream,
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
	if s.wakeTimeout <= 0 {
		s.wakeTimeout = 30 * time.Second
	}
	s.lastActivity.Store(time.Now().UnixNano())
	if s.idleTimeout > 0 && s.stopUpstream != nil && s.startUpstream != nil {
		if s.idleCheckInterval <= 0 {
			s.idleCheckInterval = s.idleTimeout / 4
			if s.idleCheckInterval > 30*time.Second {
				s.idleCheckInterval = 30 * time.Second
			}
			if s.idleCheckInterval < 250*time.Millisecond {
				s.idleCheckInterval = 250 * time.Millisecond
			}
		}
		go s.idleLoop()
	}
	return s
}

// touch records activity so the idle timer starts after the last request.
func (s *Server) touch() {
	s.lastActivity.Store(time.Now().UnixNano())
}

// Handler returns the HTTP handler for the proxy.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(s.handle)
}

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	// /health is served directly by the proxy and never wakes the container.
	if r.URL.Path == "/health" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		if s.stopped.Load() {
			w.Write([]byte(`{"status":"ok","lightrag_stopped":true}`))
		} else {
			w.Write([]byte(`{"status":"ok","lightrag_stopped":false}`))
		}
		return
	}

	// Lock serialises the workspace swap + forward so LightRAG sees a
	// consistent global workspace per request.
	s.mu.Lock()
	defer s.mu.Unlock()
	defer s.touch()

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

	// Wake an idle-stopped LightRAG container before any upstream call.
	if err := s.ensureUpstreamLocked(); err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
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

	// Forward to upstream. If the container was stopped/restarted outside the
	// proxy (for example after a Podman machine restart), try to wake it once.
	resp, err := s.client.Do(upReq)
	if err != nil && s.startUpstream != nil {
		if wakeErr := s.wakeUpstreamLocked(); wakeErr == nil {
			if retryReq, rerr := http.NewRequest(r.Method, upstreamURL, io.NopCloser(bytes.NewReader(body))); rerr == nil {
				for key, vals := range upReq.Header {
					for _, val := range vals {
						retryReq.Header.Add(key, val)
					}
				}
				resp, err = s.client.Do(retryReq)
			}
		}
	}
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
// the full graph and vector stores every time). If upstream is unreachable it
// tries one wakeup (idle-stopped container) and retries.
func (s *Server) ensureWorkspace(ws string) error {
	current, err := s.upstreamWorkspace()
	if err != nil && s.startUpstream != nil {
		if wakeErr := s.wakeUpstreamLocked(); wakeErr == nil {
			current, err = s.upstreamWorkspace()
		}
	}
	if err == nil && current == ws {
		s.currentWorkspace = ws
		return nil
	}
	_, _, err = s.applyWorkspace(ws)
	if err != nil && s.startUpstream != nil {
		if wakeErr := s.wakeUpstreamLocked(); wakeErr == nil {
			_, _, err = s.applyWorkspace(ws)
		}
	}
	return err
}

// upstreamHealth probes LightRAG /health and reports whether it is reachable
// and whether the built-in WebUI is enabled.
func (s *Server) upstreamHealth() (healthy, webuiEnabled bool) {
	resp, err := s.client.Get(s.lightragURL + "/health")
	if err != nil {
		return false, false
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return false, false
	}
	var h struct {
		WebUIEnabled bool `json:"webui_enabled"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&h)
	return true, h.WebUIEnabled
}

// ensureUpstreamLocked wakes the container if the proxy previously stopped it.
// Must be called while s.mu is held.
func (s *Server) ensureUpstreamLocked() error {
	if !s.stopped.Load() {
		return nil
	}
	return s.wakeUpstreamLocked()
}

// wakeUpstreamLocked starts the upstream container and waits for /health.
// Must be called while s.mu is held.
func (s *Server) wakeUpstreamLocked() error {
	if s.startUpstream == nil {
		return nil
	}
	start := time.Now()
	log.Printf("Waking LightRAG container...")
	if err := s.startUpstream(); err != nil {
		return fmt.Errorf("start LightRAG: %w", err)
	}
	deadline := time.Now().Add(s.wakeTimeout)
	healthURL := s.lightragURL + "/health"
	for {
		resp, err := s.client.Get(healthURL)
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode < 400 {
				s.stopped.Store(false)
				log.Printf("LightRAG is awake (%.1fs)", time.Since(start).Seconds())
				return nil
			}
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("timeout waiting for LightRAG to wake (%s)", healthURL)
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// idleLoop stops the LightRAG container after idleTimeout without requests.
// The next proxy request wakes it automatically via startUpstream.
func (s *Server) idleLoop() {
	ticker := time.NewTicker(s.idleCheckInterval)
	defer ticker.Stop()
	for range ticker.C {
		s.mu.Lock()
		idleFor := time.Since(time.Unix(0, s.lastActivity.Load()))
		if s.stopped.Load() || idleFor < s.idleTimeout {
			s.mu.Unlock()
			continue
		}
		// The built-in WebUI talks to LightRAG directly on :9621, so proxy
		// idle tracking cannot see its traffic. Keep the container up when
		// the WebUI is enabled.
		if _, webui := s.upstreamHealth(); webui {
			s.mu.Unlock()
			continue
		}
		if err := s.stopUpstream(); err != nil {
			healthy, _ := s.upstreamHealth()
			if !healthy {
				s.stopped.Store(true)
			} else {
				log.Printf("idle stop failed: %v", err)
			}
		} else {
			s.stopped.Store(true)
			log.Printf("LightRAG stopped after %s idle", s.idleTimeout)
		}
		s.mu.Unlock()
	}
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
