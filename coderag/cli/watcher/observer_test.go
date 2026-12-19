package watcher

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/coderag/crud"
)

func TestFindAffectedFilesFromData(t *testing.T) {
	t.Run("identifies files that reference deleted entities", func(t *testing.T) {
		relations := []crud.RelationEdge{
			{Source: "DeletedClass", Target: "UserService", Keywords: "depends_on", SourceID: "/repo/DeletedClass.cs", FilePath: "/repo/DeletedClass.cs"},
			{Source: "MyClass", Target: "DeletedClass", Keywords: "calls", SourceID: "/repo/DeletedClass.cs", FilePath: "/repo/DeletedClass.cs"},
			{Source: "MyClass", Target: "UserService", Keywords: "depends_on", SourceID: "/repo/UserService.cs", FilePath: "/repo/UserService.cs"},
		}
		entityMap := map[string]string{
			"UserService":  "/repo/UserService.cs",
			"MyClass":      "/repo/MyClass.cs",
			"DeletedClass": "/repo/DeletedClass.cs",
		}

		affected := findAffectedFilesFromData(relations, entityMap, []string{"DeletedClass"}, "/repo/DeletedClass.cs")

		expected := map[string]bool{"/repo/UserService.cs": true, "/repo/MyClass.cs": true}
		if len(affected) != 2 {
			t.Fatalf("expected 2 affected files, got %d: %v", len(affected), affected)
		}
		for _, fp := range affected {
			if !expected[fp] {
				t.Errorf("unexpected affected file: %s", fp)
			}
		}
	})

	t.Run("returns empty when no relations reference deleted entities", func(t *testing.T) {
		relations := []crud.RelationEdge{
			{Source: "SomeClass", Target: "OtherClass", Keywords: "depends_on", SourceID: "/repo/SomeClass.cs", FilePath: "/repo/SomeClass.cs"},
		}
		entityMap := map[string]string{
			"IsolatedClass": "/repo/IsolatedClass.cs",
			"SomeClass":     "/repo/SomeClass.cs",
			"OtherClass":    "/repo/OtherClass.cs",
		}

		affected := findAffectedFilesFromData(relations, entityMap, []string{"IsolatedClass"}, "/repo/IsolatedClass.cs")

		if len(affected) != 0 {
			t.Errorf("expected 0 affected files, got %d: %v", len(affected), affected)
		}
	})

	t.Run("adds entity-map fallback when relation source_id is wrong", func(t *testing.T) {
		// Simulate relation stored with wrong source_id (before parser fix)
		relations := []crud.RelationEdge{
			{Source: "DeletedClass", Target: "UserService", Keywords: "depends_on", SourceID: "/repo/WrongFile.cs"},
		}
		entityMap := map[string]string{
			"UserService":  "/repo/UserService.cs",
			"DeletedClass": "/repo/DeletedClass.cs",
		}

		affected := findAffectedFilesFromData(relations, entityMap, []string{"DeletedClass"}, "/repo/DeletedClass.cs")

		// Both the wrong source_id and the correct entity-based path are returned
		if len(affected) != 2 {
			t.Fatalf("expected 2 affected files (source_id + entity fallback), got %d: %v", len(affected), affected)
		}
		hasCorrect := false
		for _, fp := range affected {
			if fp == "/repo/UserService.cs" {
				hasCorrect = true
			}
		}
		if !hasCorrect {
			t.Errorf("entity fallback /repo/UserService.cs not found in results: %v", affected)
		}
	})

	t.Run("excludes the deleted file path", func(t *testing.T) {
		relations := []crud.RelationEdge{
			{Source: "DeletedClass", Target: "UserService", Keywords: "depends_on", SourceID: "/repo/DeletedClass.cs"},
		}
		entityMap := map[string]string{
			"UserService":  "/repo/UserService.cs",
			"DeletedClass": "/repo/DeletedClass.cs",
		}

		affected := findAffectedFilesFromData(relations, entityMap, []string{"DeletedClass"}, "/repo/DeletedClass.cs")

		for _, fp := range affected {
			if fp == "/repo/DeletedClass.cs" {
				t.Errorf("excluded file path %q still in result", fp)
			}
		}
	})

	t.Run("both source_id and entity path added to set", func(t *testing.T) {
		// Both paths are additive — function doesn't "prefer" one over the other
		relations := []crud.RelationEdge{
			{Source: "DeletedClass", Target: "UserService", Keywords: "depends_on", SourceID: "/repo/UserService.cs"},
		}
		entityMap := map[string]string{
			"UserService":  "/repo/WrongEntityPath.cs",
			"DeletedClass": "/repo/DeletedClass.cs",
		}

		affected := findAffectedFilesFromData(relations, entityMap, []string{"DeletedClass"}, "/repo/DeletedClass.cs")

		if len(affected) != 2 {
			t.Fatalf("expected 2 (source_id + entity path), got %d: %v", len(affected), affected)
		}
	})
}

func writeTempFile(t *testing.T, root, rel string, content string) {
	t.Helper()
	full := filepath.Join(root, filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
		t.Fatalf("mkdir for %s: %v", rel, err)
	}
	if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
		t.Fatalf("write %s: %v", rel, err)
	}
}

func TestCollectSupportedFiles(t *testing.T) {
	tmp := t.TempDir()
	for _, rel := range []string{
		"src/a.zig",
		".zig-cache/foo.zig",
		"zig-pkg/bar.zig",
		"node_modules/x.zig",
		"other.md",
	} {
		writeTempFile(t, tmp, rel, "// test")
	}

	w, err := NewWatcher(&Config{InputDir: tmp})
	if err != nil {
		t.Fatalf("NewWatcher: %v", err)
	}
	files, err := w.collectSupportedFiles()
	if err != nil {
		t.Fatalf("collectSupportedFiles: %v", err)
	}
	want := filepath.Join(tmp, "src", "a.zig")
	if len(files) != 1 || filepath.Clean(files[0]) != want {
		t.Fatalf("expected only %s, got %v", want, files)
	}
}

func TestFindZigProjectRootForFile(t *testing.T) {
	tmp := t.TempDir()
	writeTempFile(t, tmp, "project/build.zig", "// build")
	writeTempFile(t, tmp, "project/src/main.zig", "// main")
	writeTempFile(t, tmp, "other/deep/loose.zig", "// loose")

	gotProject := findZigProjectRootForFile(filepath.Join(tmp, "project", "src", "main.zig"))
	if filepath.Clean(gotProject) != filepath.Clean(filepath.Join(tmp, "project")) {
		t.Fatalf("project root = %q, want %q", gotProject, filepath.Join(tmp, "project"))
	}

	loosePath := filepath.Join(tmp, "other", "deep", "loose.zig")
	gotFallback := findZigProjectRootForFile(loosePath)
	if filepath.Clean(gotFallback) != filepath.Clean(filepath.Dir(loosePath)) {
		t.Fatalf("fallback root = %q, want %q", gotFallback, filepath.Dir(loosePath))
	}
}

func TestScheduleZigProjectRefreshCoalesces(t *testing.T) {
	tmp := t.TempDir()
	w, err := NewWatcher(&Config{InputDir: tmp})
	if err != nil {
		t.Fatalf("NewWatcher: %v", err)
	}
	proj := filepath.Join(tmp, "app")

	// Two rapid schedules for the same project must yield one refresh event.
	w.scheduleZigProjectRefresh(proj)
	w.scheduleZigProjectRefresh(proj)

	select {
	case ev := <-w.workQueue:
		if ev.Path != proj || ev.ChangeType != "zig-refresh" {
			t.Fatalf("unexpected event: %+v", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("no zig-refresh event enqueued")
	}

	select {
	case ev := <-w.workQueue:
		t.Fatalf("unexpected extra event: %+v", ev)
	case <-time.After(100 * time.Millisecond):
	}
}

func TestCollectSubmoduleDirs(t *testing.T) {
	tmp := t.TempDir()
	// Real submodules use a .git file; standalone clones use a .git directory.
	writeTempFile(t, tmp, "engine/IsoEngine/.git", "gitdir: ../../.git/modules/IsoEngine")
	writeTempFile(t, tmp, "engine/Other/.git/HEAD", "ref: refs/heads/main")
	writeTempFile(t, tmp, "node_modules/dep/.git/HEAD", "ref: refs/heads/main")
	writeTempFile(t, tmp, ".zig-cache/x/.git/HEAD", "ref: refs/heads/main")

	subs := collectSubmoduleDirs(tmp)
	got := make(map[string]bool)
	for _, sub := range subs {
		rel, err := filepath.Rel(tmp, sub)
		if err != nil {
			t.Fatalf("rel %s: %v", sub, err)
		}
		got[filepath.ToSlash(rel)] = true
	}
	want := map[string]bool{"engine/IsoEngine": true, "engine/Other": true}
	if len(got) != len(want) || !got["engine/IsoEngine"] || !got["engine/Other"] {
		t.Fatalf("expected submodules %v, got %v", want, got)
	}
}

func TestResyncFilesystemEnqueuesChangedFiles(t *testing.T) {
	dir := t.TempDir()
	changed := filepath.Join(dir, "changed.cs")
	created := filepath.Join(dir, "created.cs")
	same := filepath.Join(dir, "same.cs")
	for _, p := range []string{changed, created, same} {
		if err := os.WriteFile(p, []byte("class X {}"), 0644); err != nil {
			t.Fatal(err)
		}
	}
	w, err := NewWatcher(&Config{InputDir: dir, UseGit: false, LightRAGConfig: &crud.Config{}})
	if err != nil {
		t.Fatal(err)
	}
	sameHash, err := fileHash(same)
	if err != nil {
		t.Fatal(err)
	}
	w.fileHashes[changed] = "stale-hash"
	w.fileHashes[same] = sameHash

	w.resyncFilesystem()

	got := make(map[string]string)
drain:
	for {
		select {
		case ev := <-w.workQueue:
			got[ev.Path] = ev.ChangeType
		default:
			break drain
		}
	}
	if got[changed] != "modified" {
		t.Errorf("changed.cs: got %q want modified", got[changed])
	}
	if got[created] != "created" {
		t.Errorf("created.cs: got %q want created", got[created])
	}
	if _, ok := got[same]; ok {
		t.Errorf("same.cs should not be enqueued, got %q", got[same])
	}
	if len(got) != 2 {
		t.Errorf("expected exactly 2 events, got %v", got)
	}
}
