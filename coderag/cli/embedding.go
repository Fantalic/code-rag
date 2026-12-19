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
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/briandowns/spinner"
	"github.com/coderag/proc"
	"github.com/coderag/settings"
)

// This file launches and health-checks the local llama.cpp embedding server.
// When EMBEDDING_BACKEND is "llamacpp" (the default), codeRAG talks to a
// llama-server process that exposes an OpenAI-compatible /v1/embeddings
// endpoint on localhost. Everything here is about making sure that process is
// running before the pipeline sends it embedding requests.

// embeddingBackend returns which embedding backend the CLI should use.
// It reloads the repo .env first so values written there are visible, then
// accepts "ollama" or "llamacpp"/"llama.cpp" (also the empty default).
// Unknown values warn and fall back to the default llama.cpp backend.
func embeddingBackend() string {
	// Repo .env values are exported only when not already set in the real env.
	loadRepoEnvFile()

	backend := strings.ToLower(strings.TrimSpace(os.Getenv("EMBEDDING_BACKEND")))
	switch backend {
	case "ollama":
		return "ollama"
	case "", "llamacpp", "llama.cpp":
		return "llamacpp"
	default:
		fmt.Fprintf(os.Stderr, "warning: unknown EMBEDDING_BACKEND=%q, defaulting to llamacpp\n", backend)
		return "llamacpp"
	}
}

// embeddingAlias returns the model alias the server publishes under the
// OpenAI-compatible /v1/embeddings API. Defaults to "qwen3-embedding-0.6b".
func embeddingAlias() string {
	if v := strings.TrimSpace(os.Getenv("EMBED_ALIAS")); v != "" {
		return v
	}
	return "qwen3-embedding-0.6b"
}

// embeddingPort returns the TCP port for the llama.cpp embedding server.
// Reads EMBED_PORT, falling back to 1240 when unset or invalid (must be
// 1..65535).
func embeddingPort() int {
	if v := strings.TrimSpace(os.Getenv("EMBED_PORT")); v != "" {
		if p, err := strconv.Atoi(v); err == nil && p >= 1 && p <= 65535 {
			return p
		}
	}
	return 1240
}

// embeddingContext returns the context window size passed to llama-server via
// -c. Reads EMBED_CONTEXT and falls back to 2048 when unset or not a positive
// integer. Embedding requests contain entity/relation descriptions built from
// analyser output, not whole files: the largest input measured in a real
// workspace was ~757 tokens, so 2048 gives roughly 2x headroom without
// reserving multi-gigabyte GPU KV memory.
func embeddingContext() int {
	if v := strings.TrimSpace(os.Getenv("EMBED_CONTEXT")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return 2048
}

// embeddingSleepIdleSeconds returns how many seconds llama-server stays idle
// before unloading the model from VRAM. Reads EMBED_SLEEP_IDLE_SECONDS and
// defaults to 60 seconds. A value of 0 or -1 disables idle sleep. While the
// server sleeps, /health still answers 200 and the next embedding request
// wakes it in about a second.
func embeddingSleepIdleSeconds() int {
	v := strings.TrimSpace(os.Getenv("EMBED_SLEEP_IDLE_SECONDS"))
	if v == "" {
		return 60
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		return 60
	}
	if n <= 0 {
		return 0
	}
	return n
}

// embeddingSleepArgs returns the llama-server flags that release GPU memory
// while the embedding server is idle. Embedding inputs are not reused across
// requests, so the host-side prompt cache is disabled as well.
func embeddingSleepArgs() []string {
	args := []string{"--cache-ram", "0"}
	if secs := embeddingSleepIdleSeconds(); secs > 0 {
		args = append(args, "--sleep-idle-seconds", strconv.Itoa(secs))
	}
	return args
}

// embeddingDeviceArgs returns the llama-server flags that choose the compute
// device. "cpu" disables GPU offload entirely (-ngl 0); anything else is
// treated as a llama.cpp device name such as "CUDA0" and offloads all layers.
func embeddingDeviceArgs() []string {
	device := strings.TrimSpace(os.Getenv("EMBED_DEVICE"))
	if device == "" {
		device = "CUDA0"
	}
	if strings.ToLower(device) == "cpu" {
		return []string{"-ngl", "0"}
	}
	return []string{"--device", device, "-ngl", "99"}
}

// llamaServerBinaryName returns the platform-specific llama-server file name.
func llamaServerBinaryName() string {
	if runtime.GOOS == "windows" {
		return "llama-server.exe"
	}
	return "llama-server"
}

// fileExists reports whether path exists and is not a directory.
func fileExists(path string) bool {
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	return !info.IsDir()
}

// resolveLlamaServer finds the llama-server executable, checking in order:
// the LLAMA_SERVER_EXE override, the codeRAG install dir, the repo's
// vendor/llamacpp folder, the folder next to the running binary, and finally
// PATH. Returns "" when nothing is found so the caller can print a clear
// install hint.
func resolveLlamaServer() string {
	binary := llamaServerBinaryName()

	// 1. Explicit override from the environment, but only if it exists.
	if p := strings.TrimSpace(os.Getenv("LLAMA_SERVER_EXE")); p != "" && fileExists(p) {
		return p
	}

	// 2. Installed location created by `coderag install`.
	candidates := []string{
		filepath.Join(settings.PathLlamaDir(), binary),
	}

	// 3. Checked-in / vendored binary inside the repo, if we can locate the repo.
	if root := repoRoot(); root != "" {
		candidates = append(candidates, filepath.Join(root, "vendor", "llamacpp", binary))
	}

	// 4. Binary shipped next to the running executable.
	if exe, err := os.Executable(); err == nil {
		candidates = append(candidates, filepath.Join(filepath.Dir(exe), "vendor", "llamacpp", binary))
	}

	for _, candidate := range candidates {
		if fileExists(candidate) {
			return candidate
		}
	}

	// 5. Last resort: a llama-server already on PATH.
	for _, name := range []string{"llama-server", binary} {
		if p, err := exec.LookPath(name); err == nil {
			return p
		}
	}
	return ""
}

// resolveEmbeddingModel finds the local GGUF embedding model, checking the
// EMBEDDING_MODEL_PATH override first and then the two common filename
// spellings under the codeRAG models directory. Returns "" when not found.
func resolveEmbeddingModel() string {
	candidates := []string{}
	if p := strings.TrimSpace(os.Getenv("EMBEDDING_MODEL_PATH")); p != "" {
		candidates = append(candidates, p)
	}
	modelsDir := settings.PathModelsDir()
	candidates = append(candidates,
		filepath.Join(modelsDir, "Qwen3-Embedding-0.6B-Q8_0.gguf"),
		filepath.Join(modelsDir, "Qwen3-Embedding-0.6B-q8_0.gguf"),
	)
	for _, candidate := range candidates {
		if fileExists(candidate) {
			return candidate
		}
	}
	return ""
}

// ensureLlamaEmbedding makes sure the local llama.cpp embedding server is
// running and answering /health. It is a no-op for the "ollama" backend.
// If the server is not already healthy it is launched detached, logging to a
// file, and we wait up to 120 seconds for it to come up.
func ensureLlamaEmbedding(ctx context.Context) error {
	// Ollama manages its own server; nothing to launch here.
	if embeddingBackend() == "ollama" {
		return nil
	}

	port := embeddingPort()
	healthURL := fmt.Sprintf("http://127.0.0.1:%d/health", port)

	// Fast path: an existing healthy server needs no work.
	req, err := http.NewRequestWithContext(ctx, "GET", healthURL, nil)
	if err == nil {
		resp, err := http.DefaultClient.Do(req)
		if err == nil && resp.StatusCode < 400 {
			resp.Body.Close()
			if !quietMode {
				log.Printf("llama.cpp embedding server is healthy (port %d)", port)
			}
			return nil
		}
		if resp != nil {
			resp.Body.Close()
		}
	}

	// Not running (or unhealthy) — launch it ourselves.
	exe := resolveLlamaServer()
	if exe == "" {
		return fmt.Errorf("llama.cpp embedding server not found; run 'coderag install' or set LLAMA_SERVER_EXE")
	}

	model := resolveEmbeddingModel()
	if model == "" {
		return fmt.Errorf("embedding model not found; run 'coderag install' or set EMBEDDING_MODEL_PATH")
	}

	if err := settings.EnsureRuntimeDirs(); err != nil {
		return fmt.Errorf("ensure runtime dirs: %w", err)
	}
	logPath := settings.PathLlamaLog()
	logFile, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0644)
	if err != nil {
		return fmt.Errorf("open llama.cpp log: %w", err)
	}

	// llama-server args: model, listen address, embedding mode with last-token
	// pooling (matches Qwen3-Embedding), the public model alias, context size,
	// the chosen compute device, and idle VRAM release settings.
	args := []string{
		"--model", model,
		"--port", strconv.Itoa(port),
		"--host", "0.0.0.0",
		"--embedding",
		"--pooling", "last",
		"--alias", embeddingAlias(),
		"-c", strconv.Itoa(embeddingContext()),
	}
	args = append(args, embeddingDeviceArgs()...)
	args = append(args, embeddingSleepArgs()...)

	cmd := exec.Command(exe, args...)
	cmd.Stdout = logFile
	cmd.Stderr = logFile
	if runtime.GOOS == "windows" {
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x00000008} // DETACHED_PROCESS
	}
	proc.HideWindow(cmd)
	if !quietMode {
		log.Printf("Starting llama.cpp embedding server (log: %s, port %d)", logPath, port)
	}
	if err := cmd.Start(); err != nil {
		logFile.Close()
		return fmt.Errorf("launch llama.cpp embedding server: %w", err)
	}
	// Child owns the handle now.
	logFile.Close()

	// Poll /health every second up to 120 seconds. Starting llama-server and
	// loading a GGUF model can take a while on slower disks or CPUs.
	s := spinner.New(spinner.CharSets[11], 100*time.Millisecond)
	s.Suffix = " Waiting for llama.cpp embedding server to become healthy..."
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
			tail := strings.TrimSpace(tailFile(logPath, 4000))
			if tail != "" {
				return fmt.Errorf("timeout waiting for llama.cpp embedding server at %s (log %s):\n%s", healthURL, logPath, tail)
			}
			return fmt.Errorf("timeout waiting for llama.cpp embedding server at %s (log %s)", healthURL, logPath)
		case <-ticker.C:
			req, _ := http.NewRequestWithContext(ctx, "GET", healthURL, nil)
			resp, err := http.DefaultClient.Do(req)
			if err == nil {
				resp.Body.Close()
				if resp.StatusCode < 400 {
					if !quietMode {
						s.Stop()
						log.Print("llama.cpp embedding server is healthy")
					}
					return nil
				}
			}
		}
	}
}
