package main

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	coderagproxy "github.com/coderag/proxy"
	"github.com/urfave/cli/v2"
)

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

	addr := fmt.Sprintf("127.0.0.1:%d", port)
	srv := &http.Server{
		Addr:    addr,
		Handler: coderagproxy.NewServer(lightragURL).Handler(),
	}

	// Start listener in a goroutine.
	go func() {
		log.Printf("coderag proxy listening on %s -> %s", addr, lightragURL)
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
