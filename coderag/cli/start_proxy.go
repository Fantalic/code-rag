package main

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/coderag/proc"
	"github.com/coderag/settings"
)

const proxyAddr = "127.0.0.1:9623"

// ensureProxy keeps the workspace-scoped LightRAG proxy running as a detached
// service. Requests carry the workspace per session, so the proxy itself holds
// no focused project; it must be up before any workspace-scoped call so
// LightRAG is never contacted directly with the wrong active workspace.
func ensureProxy(ctx context.Context) error {
	healthURL := "http://" + proxyAddr + "/health"
	client := &http.Client{Timeout: 2 * time.Second}

	// Fast path: proxy already healthy.
	if req, err := http.NewRequestWithContext(ctx, "GET", healthURL, nil); err == nil {
		if resp, err := client.Do(req); err == nil {
			resp.Body.Close()
			if resp.StatusCode < 400 {
				if !quietMode {
					log.Print("Workspace proxy is healthy")
				}
				return nil
			}
		}
	}

	// Not reachable: launch the `proxy` subcommand detached, like the MCP server.
	if err := settings.EnsureRuntimeDirs(); err != nil {
		return fmt.Errorf("ensure runtime dirs: %w", err)
	}
	logPath := filepath.Join(settings.ConfigDir(), "logs", "proxy.log")
	logFile, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0644)
	if err != nil {
		return fmt.Errorf("open proxy log: %w", err)
	}

	exe, err := os.Executable()
	if err != nil {
		logFile.Close()
		return fmt.Errorf("locate executable: %w", err)
	}
	cmd := exec.Command(exe, "proxy")
	cmd.Stdout = logFile
	cmd.Stderr = logFile
	if runtime.GOOS == "windows" {
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x00000008} // DETACHED_PROCESS
	}
	proc.HideWindow(cmd)
	if err := cmd.Start(); err != nil {
		logFile.Close()
		return fmt.Errorf("launch workspace proxy (log %s): %w", logPath, err)
	}
	// Child owns the handle now.
	logFile.Close()

	// Poll until healthy or timeout (15 s).
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(500 * time.Millisecond)
		req, err := http.NewRequestWithContext(ctx, "GET", healthURL, nil)
		if err != nil {
			continue
		}
		resp, err := client.Do(req)
		if err != nil {
			continue
		}
		resp.Body.Close()
		if resp.StatusCode < 400 {
			if !quietMode {
				log.Printf("Workspace proxy listening on %s", proxyAddr)
			}
			return nil
		}
	}

	tail := strings.TrimSpace(tailFile(logPath, 4000))
	if tail != "" {
		return fmt.Errorf("timeout waiting for workspace proxy at %s (log %s):\n%s", healthURL, logPath, tail)
	}
	return fmt.Errorf("timeout waiting for workspace proxy at %s (log %s)", healthURL, logPath)
}
