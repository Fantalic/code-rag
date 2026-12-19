package main

// Graph versioning glue: snapshots the LightRAG graph into graphvcs after
// updates and follows git branch switches. Only the checked-out working tree
// is ever analysed; inactive branches are never scanned.

import (
	"context"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"

	"github.com/coderag/crud"
	"github.com/coderag/graphvcs"
	"github.com/coderag/pipeline"
	"github.com/coderag/proc"
	"github.com/coderag/registry"
)

// graphProjectID returns the stable graphvcs repository id for a project dir.
func graphProjectID(inputDir string) string {
	abs, err := filepath.Abs(inputDir)
	if err != nil {
		abs = inputDir
	}
	return registry.NewID(abs)
}

// gitIn runs a git subcommand with inputDir as the working directory and
// returns its stdout.
func gitIn(inputDir string, args ...string) ([]byte, error) {
	cmd := exec.Command("git", args...)
	proc.HideWindow(cmd)
	cmd.Dir = inputDir
	return cmd.Output()
}

// sourceMeta reads the git branch, HEAD commit and dirty state of inputDir.
// Missing values are left empty when git fails (e.g. not a git repository).
func sourceMeta(inputDir string) graphvcs.SourceMeta {
	var meta graphvcs.SourceMeta
	if out, err := gitIn(inputDir, "rev-parse", "--abbrev-ref", "HEAD"); err == nil {
		meta.Branch = strings.TrimSpace(string(out))
	}
	if out, err := gitIn(inputDir, "rev-parse", "HEAD"); err == nil {
		meta.Commit = strings.TrimSpace(string(out))
	}
	if out, err := gitIn(inputDir, "status", "--porcelain"); err == nil {
		meta.Dirty = strings.TrimSpace(string(out)) != ""
	}
	return meta
}

// syncGraphSnapshot exports the workspace graph into the graphvcs repository
// and commits it when it changed. Best-effort: failures are only logged.
func syncGraphSnapshot(inputDir, workspace string) {
	client := crud.NewConfig()
	client.Workspace = workspace
	if _, err := graphvcs.Sync(context.Background(), client, workspace, graphProjectID(inputDir), inputDir, sourceMeta(inputDir)); err != nil {
		log.Printf("Graph version sync failed: %v", err)
	}
}

// refreshZigProjects re-analyses every Zig project root under inputDir and
// applies the scoped diff to the workspace graph.
func refreshZigProjects(inputDir, workspace string) {
	client := crud.NewConfig()
	client.Workspace = workspace
	for _, root := range findZigProjectDirs(inputDir) {
		if err := pipeline.RefreshZigProject(root, client); err != nil {
			log.Printf("Zig refresh failed for %s: %v", root, err)
		}
	}
}

// indexLockFree reports whether the source repo has no .git/index.lock, i.e.
// no git operation is currently mutating the working tree.
func indexLockFree(inputDir string) bool {
	_, err := os.Stat(filepath.Join(inputDir, ".git", "index.lock"))
	return os.IsNotExist(err)
}

// waitForBranchSettle waits until the working tree has settled on a branch
// after a switch: the same branch and commit seen on two reads at least 400ms
// apart, with no .git/index.lock present. It gives up after ~15s and returns
// the latest reading so the caller can proceed anyway. ok is false only when
// done closes while waiting.
func waitForBranchSettle(done <-chan struct{}, inputDir string, initial graphvcs.SourceMeta) (graphvcs.SourceMeta, bool) {
	candidate := initial
	candidateAt := time.Now()
	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()

	for i := 0; i < 60; i++ {
		select {
		case <-done:
			return candidate, false
		case <-ticker.C:
		}
		latest := sourceMeta(inputDir)
		if latest.Branch == "" || latest.Commit == "" {
			continue
		}
		if latest.Branch != candidate.Branch || latest.Commit != candidate.Commit {
			candidate = latest
			candidateAt = time.Now()
			continue
		}
		if !indexLockFree(inputDir) {
			continue
		}
		if time.Since(candidateAt) >= 400*time.Millisecond {
			return latest, true
		}
	}
	return sourceMeta(inputDir), true
}

// watchGitBranchChanges polls the source repository and reconciles the graph
// when the user switches branches. On a switch it imports the stored graph for
// the target branch, refreshes only the checked-out working tree, then commits
// the reconciled snapshot. The paused flag drops watcher events while this
// runs; the watcher owner refreshes the whole Zig tree afterwards.
// A nil done channel disables cancellation (used by the process-lifetime
// watchdog).
func watchGitBranchChanges(done <-chan struct{}, inputDir, workspace string, paused *atomic.Bool) {
	ticker := time.NewTicker(350 * time.Millisecond)
	defer ticker.Stop()

	var lastBranch, lastCommit string
	initialized := false

	for {
		select {
		case <-done:
			return
		case <-ticker.C:
			meta := sourceMeta(inputDir)
			if meta.Branch == "" || meta.Commit == "" {
				continue // not a git repo (yet)
			}
			if !initialized {
				lastBranch, lastCommit = meta.Branch, meta.Commit
				initialized = true
				continue
			}
			// Branch switch, or detached-HEAD switch (branch stays "HEAD" but
			// the commit moves). Same-branch commits/edits are left to the
			// normal fsnotify watcher.
			branchChanged := meta.Branch != lastBranch
			detachedMoved := meta.Branch == "HEAD" && meta.Commit != lastCommit
			if !branchChanged && !detachedMoved {
				continue
			}

			oldBranch := lastBranch
			paused.Store(true)
			func() {
				defer paused.Store(false)

				settled, ok := waitForBranchSettle(done, inputDir, meta)
				if !ok {
					return
				}
				if settled.Branch == "" || settled.Commit == "" {
					return
				}

				client := crud.NewConfig()
				client.Workspace = workspace
				imported, err := graphvcs.Checkout(context.Background(), client, workspace,
					graphProjectID(inputDir), settled.Branch, settled.Commit)
				if err != nil {
					log.Printf("Graph checkout failed for %s: %v", settled.Branch, err)
				}
				log.Printf("Graph branch switch: %s -> %s (imported stored graph: %t)",
					oldBranch, settled.Branch, imported)

				// Only the active working tree is refreshed and snapshotted.
				refreshZigProjects(inputDir, workspace)
				syncGraphSnapshot(inputDir, workspace)

				lastBranch, lastCommit = settled.Branch, settled.Commit
			}()
		}
	}
}
