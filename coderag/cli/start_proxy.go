package main

import (
	"context"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"time"

	coderagproxy "github.com/coderag/proxy"
)

const proxyAddr = "127.0.0.1:9623"

// ensureProxy keeps the workspace-scoped LightRAG proxy running. Requests carry
// the workspace per session, so the proxy itself holds no focused project.
func ensureProxy(ctx context.Context) error {
	client := &http.Client{Timeout: 2 * time.Second}
	resp, err := client.Get("http://" + proxyAddr + "/health")
	if err == nil {
		defer resp.Body.Close()
		if resp.StatusCode < 400 {
			if !quietMode {
				log.Print("Workspace proxy is healthy")
			}
			return nil
		}
	}

	lightragURL := os.Getenv("LIGHTRAG_URL")
	if lightragURL == "" {
		lightragURL = "http://127.0.0.1:9621"
	}

	listener, err := net.Listen("tcp", proxyAddr)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", proxyAddr, err)
	}
	server := &http.Server{
		Addr:              proxyAddr,
		Handler:           coderagproxy.NewServer(lightragURL).Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	go func() {
		if err := server.Serve(listener); err != nil && err != http.ErrServerClosed {
			log.Printf("workspace proxy stopped: %v", err)
		}
	}()
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = server.Shutdown(shutdownCtx)
	}()

	if !quietMode {
		log.Printf("Workspace proxy listening on %s", proxyAddr)
	}
	return nil
}
