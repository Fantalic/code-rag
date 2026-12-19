package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"time"

	"github.com/coderag/proc"
)

// podmanInfoOK reports whether Podman answers `podman info` within a short
// timeout (i.e. the daemon/machine is reachable).
func podmanInfoOK(ctx context.Context) bool {
	probeCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	cmd := exec.CommandContext(probeCtx, "podman", "info")
	cmd.Env = os.Environ()
	proc.HideWindow(cmd)
	return cmd.Run() == nil
}

// ensureEngineRunning makes sure the selected container engine is usable. On
// Windows and macOS Podman runs inside a VM ("podman machine"); if that machine
// is stopped (for example after a reboot, sleep/WSL shutdown or because the
// user forgot to start it), start it automatically instead of letting compose
// fail with a bare "exit status 125".
func ensureEngineRunning(ctx context.Context) error {
	if resolveEngine() != "podman" {
		return nil
	}
	if podmanInfoOK(ctx) {
		return nil
	}
	if runtime.GOOS != "windows" && runtime.GOOS != "darwin" {
		// Native Linux Podman has no machine to start; let compose report the
		// engine's own error message.
		return nil
	}

	if !quietMode {
		log.Print("Podman engine is not reachable; starting the Podman machine...")
	}
	startCtx, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(startCtx, "podman", "machine", "start")
	cmd.Env = os.Environ()
	proc.HideWindow(cmd)
	out, err := cmd.CombinedOutput()
	if err != nil {
		msg := strings.TrimSpace(string(out))
		if msg != "" {
			return fmt.Errorf("podman machine start failed: %v: %s", err, msg)
		}
		return fmt.Errorf("podman machine start failed: %w", err)
	}

	deadline := time.Now().Add(30 * time.Second)
	for {
		if podmanInfoOK(ctx) {
			if !quietMode {
				log.Print("Podman machine is running")
			}
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("podman machine start finished but `podman info` still fails")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(500 * time.Millisecond):
		}
	}
}
