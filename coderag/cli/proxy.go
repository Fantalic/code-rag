package main

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/coderag/proc"
	coderagproxy "github.com/coderag/proxy"
	"github.com/coderag/settings"
	"github.com/urfave/cli/v2"
)

// runContainerCommand runs `<engine> <args...>` (for example podman stop
// lightrag-server) and returns a concise error including command output.
func runContainerCommand(engine string, args ...string) error {
	cmd := exec.Command(engine, args...)
	proc.HideWindow(cmd)
	out, err := cmd.CombinedOutput()
	if err != nil {
		if msg := strings.TrimSpace(string(out)); msg != "" {
			return fmt.Errorf("%s %s: %v: %s", engine, args[0], err, msg)
		}
		return fmt.Errorf("%s %s: %v", engine, args[0], err)
	}
	return nil
}

// proxyCmd runs the workspace-owning LightRAG proxy.
// It is the sole owner of LightRAG workspace switching.
func proxyCmd(c *cli.Context) error {
	port := c.Int("port")
	if port == 0 {
		port = 9623
	}

	lightragURL := c.String("lightrag-url")
	if lightragURL == "" {
		lightragURL = os.Getenv("LIGHTRAG_URL")
	}
	if lightragURL == "" {
		lightragURL = "http://127.0.0.1:9621"
	}
	lightragURL = strings.TrimSuffix(lightragURL, "/")

	// Idle auto-stop: after the configured idle timeout the proxy stops the
	// LightRAG container to free its RAM and starts it again on the next
	// request. 0 disables it.
	loadRepoEnvFile()
	opts := coderagproxy.Options{}
	idleLabel := "disabled"
	if cfg, err := settings.Load(); err != nil {
		log.Printf("warning: load settings for idle stop: %v", err)
	} else if cfg.Idle.LightRAGStopSeconds > 0 {
		idleTimeout := time.Duration(cfg.Idle.LightRAGStopSeconds) * time.Second
		engine := resolveEngine()
		const container = "lightrag-server"
		opts.IdleTimeout = idleTimeout
		opts.StopUpstream = func() error {
			if err := ensureEngineRunning(context.Background()); err != nil {
				return err
			}
			return runContainerCommand(engine, "stop", "-t", "5", container)
		}
		opts.StartUpstream = func() error {
			if err := ensureEngineRunning(context.Background()); err != nil {
				return err
			}
			return runContainerCommand(engine, "start", container)
		}
		idleLabel = idleTimeout.String()
	}

	addr := fmt.Sprintf("127.0.0.1:%d", port)
	srv := &http.Server{
		Addr:    addr,
		Handler: coderagproxy.NewServerWithOptions(lightragURL, opts).Handler(),
	}

	// Start listener in a goroutine.
	go func() {
		log.Printf("coderag proxy listening on %s -> %s (idle stop: %s)", addr, lightragURL, idleLabel)
		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatalf("proxy: %v", err)
		}
	}()

	// Wait for shutdown signal.
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	<-sig

	log.Println("shutting down proxy...")
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	srv.Shutdown(ctx)
	return nil
}
