package proxy

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func response(body string) *http.Response {
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     make(http.Header),
		Body:       io.NopCloser(strings.NewReader(body)),
	}
}

func TestProxyAppliesWorkspacePerRequest(t *testing.T) {
	var swaps []string

	s := NewServer("http://light.test")
	s.client = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		if req.URL.Path == "/workspace" && req.Method == http.MethodPost {
			var v struct {
				Workspace string `json:"workspace"`
			}
			if err := json.NewDecoder(req.Body).Decode(&v); err != nil {
				return nil, err
			}
			swaps = append(swaps, v.Workspace)
			return response(`{"ok":true}`), nil
		}
		last := ""
		if len(swaps) > 0 {
			last = swaps[len(swaps)-1]
		}
		return response(`{"workspace":"` + last + `"}`), nil
	})}

	h := s.Handler()
	for _, ws := range []string{"proj-a", "proj-b"} {
		req := httptest.NewRequest(http.MethodGet, "http://proxy.local/graph", nil)
		req.Header.Set(HeaderWorkspace, ws)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d body = %q", rec.Code, rec.Body.String())
		}
		if body := rec.Body.String(); !strings.Contains(body, ws) {
			t.Fatalf("body %q does not contain workspace %q", body, ws)
		}
	}

	if len(swaps) != 2 || swaps[0] != "proj-a" || swaps[1] != "proj-b" {
		t.Fatalf("swaps = %v", swaps)
	}
}

func TestProxyHealth(t *testing.T) {
	h := NewServer("http://127.0.0.1:1").Handler()
	req := httptest.NewRequest(http.MethodGet, "http://proxy.local/health", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d", rec.Code)
	}
}

func TestProxySkipsSwapWhenWorkspaceAlreadyActive(t *testing.T) {
	swaps := 0
	s := NewServer("http://light.test")
	s.client = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		if req.URL.Path == "/workspace" && req.Method == http.MethodPost {
			swaps++
			return response(`{"status":"ok"}`), nil
		}
		if req.URL.Path == "/workspace" && req.Method == http.MethodGet {
			return response(`{"workspace":"proj-a"}`), nil
		}
		return response(`{"ok":true}`), nil
	})}

	req := httptest.NewRequest(http.MethodGet, "http://proxy.local/graph", nil)
	req.Header.Set(HeaderWorkspace, "proj-a")
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d body = %q", rec.Code, rec.Body.String())
	}
	if swaps != 0 {
		t.Fatalf("POST /workspace called %d times for the already-active workspace; want 0", swaps)
	}
}

func TestProxyWakesStoppedUpstream(t *testing.T) {
	var started atomic.Int32
	s := NewServerWithOptions("http://light.test", Options{
		StartUpstream: func() error {
			started.Add(1)
			return nil
		},
	})
	s.client = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		switch {
		case req.URL.Path == "/health":
			return response(`{"status":"ok","webui_enabled":false}`), nil
		case req.URL.Path == "/workspace" && req.Method == http.MethodGet:
			return response(`{"workspace":"proj-a"}`), nil
		default:
			return response(`{"ok":true}`), nil
		}
	})}
	s.stopped.Store(true)

	req := httptest.NewRequest(http.MethodGet, "http://proxy.local/graph", nil)
	req.Header.Set(HeaderWorkspace, "proj-a")
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d body = %q", rec.Code, rec.Body.String())
	}
	if started.Load() != 1 {
		t.Fatalf("startUpstream called %d times, want 1", started.Load())
	}
	if s.stopped.Load() {
		t.Fatal("expected proxy to mark upstream as awake")
	}
}

func TestProxyIdleStopsAndWakes(t *testing.T) {
	var running atomic.Bool
	running.Store(true)
	var stops, starts atomic.Int32
	s := NewServerWithOptions("http://light.test", Options{
		IdleTimeout:       80 * time.Millisecond,
		IdleCheckInterval: 20 * time.Millisecond,
		StopUpstream: func() error {
			stops.Add(1)
			running.Store(false)
			return nil
		},
		StartUpstream: func() error {
			starts.Add(1)
			running.Store(true)
			return nil
		},
	})
	s.client = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		if !running.Load() {
			return nil, fmt.Errorf("connection refused")
		}
		switch {
		case req.URL.Path == "/health":
			return response(`{"status":"ok","webui_enabled":false}`), nil
		case req.URL.Path == "/workspace" && req.Method == http.MethodGet:
			return response(`{"workspace":"proj-a"}`), nil
		default:
			return response(`{"ok":true}`), nil
		}
	})}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && !s.stopped.Load() {
		time.Sleep(10 * time.Millisecond)
	}
	if !s.stopped.Load() {
		t.Fatal("expected idle loop to stop upstream")
	}
	if stops.Load() != 1 {
		t.Fatalf("stopUpstream called %d times, want 1", stops.Load())
	}

	req := httptest.NewRequest(http.MethodGet, "http://proxy.local/graph", nil)
	req.Header.Set(HeaderWorkspace, "proj-a")
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d body = %q", rec.Code, rec.Body.String())
	}
	if starts.Load() != 1 {
		t.Fatalf("startUpstream called %d times, want 1", starts.Load())
	}
	if s.stopped.Load() {
		t.Fatal("expected proxy to mark upstream as awake after request")
	}
}
