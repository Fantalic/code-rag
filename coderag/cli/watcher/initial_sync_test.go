package watcher

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coderag/crud"
	"github.com/coderag/registry"
)

func runGitTest(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func initTempGitRepo(t *testing.T) (repo, firstCommit string) {
	t.Helper()
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git not available")
	}
	repo = t.TempDir()
	runGitTest(t, repo, "init", "-b", "master")
	runGitTest(t, repo, "config", "user.email", "test@example.com")
	runGitTest(t, repo, "config", "user.name", "test")
	writeTempFile(t, repo, "a.py", "print('one')\n")
	runGitTest(t, repo, "add", ".")
	runGitTest(t, repo, "commit", "-m", "one")
	firstCommit = runGitTest(t, repo, "rev-parse", "HEAD")
	return repo, firstCommit
}

func writeSnapshotManifest(t *testing.T, repo, commit string, dirty bool) {
	t.Helper()
	graphsRoot := t.TempDir()
	t.Setenv("CODERAG_GRAPH_REPO_ROOT", graphsRoot)
	abs, err := filepath.Abs(repo)
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(graphsRoot, registry.NewID(abs))
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	manifest := `{"format":1,"workspace":"ws","source_branch":"master","source_commit":"` + commit + `","dirty":` + map[bool]string{true: "true", false: "false"}[dirty] + `}`
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), []byte(manifest), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestInitialSyncProcessesCommittedChangesSinceSnapshot(t *testing.T) {
	repo, firstCommit := initTempGitRepo(t)
	// Commit a change while the watcher is "off": the working tree is clean,
	// HEAD differs from the snapshot manifest, and git diff HEAD is empty.
	writeTempFile(t, repo, "a.py", "print('two')\n")
	runGitTest(t, repo, "add", ".")
	runGitTest(t, repo, "commit", "-m", "two")
	writeSnapshotManifest(t, repo, firstCommit, false)

	w, err := NewWatcher(&Config{
		InputDir:       repo,
		DebounceSecs:   0.01,
		MaxWorkers:     1,
		LightRAGConfig: &crud.Config{Workspace: "ws"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := w.initialSync(); err != nil {
		t.Fatalf("initialSync: %v", err)
	}
	select {
	case ev := <-w.workQueue:
		want := filepath.Join(repo, "a.py")
		if filepath.Clean(ev.Path) != filepath.Clean(want) {
			t.Fatalf("event path = %q, want %q", ev.Path, want)
		}
	default:
		t.Fatal("expected committed change to be queued for processing")
	}
}

func TestInitialSyncSkipsWhenSnapshotMatchesCleanHead(t *testing.T) {
	repo, commit := initTempGitRepo(t)
	writeSnapshotManifest(t, repo, commit, false)

	w, err := NewWatcher(&Config{
		InputDir:       repo,
		DebounceSecs:   0.01,
		MaxWorkers:     1,
		LightRAGConfig: &crud.Config{Workspace: "ws"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := w.initialSync(); err != nil {
		t.Fatalf("initialSync: %v", err)
	}
	select {
	case ev := <-w.workQueue:
		t.Fatalf("unexpected event for clean snapshot: %+v", ev)
	default:
	}
}

func TestInitialSyncProcessesAllWhenManifestMissing(t *testing.T) {
	repo, _ := initTempGitRepo(t)
	// No manifest: graph freshness cannot be proven, so all supported files
	// are queued once to verify the index.
	t.Setenv("CODERAG_GRAPH_REPO_ROOT", t.TempDir())

	w, err := NewWatcher(&Config{
		InputDir:       repo,
		DebounceSecs:   0.01,
		MaxWorkers:     1,
		LightRAGConfig: &crud.Config{Workspace: "ws"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := w.initialSync(); err != nil {
		t.Fatalf("initialSync: %v", err)
	}
	select {
	case ev := <-w.workQueue:
		if filepath.Ext(ev.Path) != ".py" {
			t.Fatalf("unexpected event: %+v", ev)
		}
	default:
		t.Fatal("expected files to be queued when no snapshot manifest exists")
	}
}
