package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"

	"github.com/coderag/pipeline"
)

func TestFindZigProjectDirs(t *testing.T) {
	root := t.TempDir()

	// A monorepo with two real build.zig projects plus nested cache/pkg
	// build.zig files that must not be treated as project roots.
	files := []string{
		filepath.Join("core", "zig", "build.zig"),
		filepath.Join("engine", "IsoEngine", "build.zig"),
		filepath.Join("core", "zig", ".zig-cache", "build.zig"),
		filepath.Join("engine", "IsoEngine", "zig-pkg", "build.zig"),
		filepath.Join("core", "zig", "src", "main.zig"),
	}
	for _, f := range files {
		full := filepath.Join(root, f)
		if err := os.MkdirAll(filepath.Dir(full), 0755); err != nil {
			t.Fatalf("mkdir %s: %v", full, err)
		}
		if err := os.WriteFile(full, []byte("// zig project marker\n"), 0644); err != nil {
			t.Fatalf("write %s: %v", full, err)
		}
	}

	want := []string{
		filepath.Join(root, "core", "zig"),
		filepath.Join(root, "engine", "IsoEngine"),
	}
	sort.Strings(want)

	got := findZigProjectDirs(root)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("findZigProjectDirs(%q) = %v, want %v", root, got, want)
	}

	// A directory inside a single project resolves via the walk-up to the
	// enclosing project root instead of walking the tree.
	inside := filepath.Join(root, "core", "zig", "src")
	wantInside := []string{filepath.Join(root, "core", "zig")}
	if gotInside := findZigProjectDirs(inside); !reflect.DeepEqual(gotInside, wantInside) {
		t.Fatalf("findZigProjectDirs(%q) = %v, want %v", inside, gotInside, wantInside)
	}
}

func TestRetagZigCoverage(t *testing.T) {
	in := []pipeline.AnalyserResult{{
		Filename: "_coverage.txt",
		Content:  "# COVERAGE REPORT\nCOVERAGE|.|{\"files\":3,\"skipped\":[],\"scanned_at\":1,\"warnings\":\"-\"}\n",
	}}

	out := retagZigCoverage(in, "core/zig")
	if len(out) != 1 {
		t.Fatalf("retagZigCoverage returned %d results, want 1", len(out))
	}
	if out[0].Filename != in[0].Filename {
		t.Fatalf("Filename = %q, want %q", out[0].Filename, in[0].Filename)
	}

	lines := strings.Split(out[0].Content, "\n")
	if len(lines) != 3 || lines[0] != "# COVERAGE REPORT" || lines[2] != "" {
		t.Fatalf("non-coverage lines changed: %q", out[0].Content)
	}

	parts := strings.SplitN(lines[1], "|", 3)
	if len(parts) != 3 {
		t.Fatalf("coverage line malformed: %q", lines[1])
	}
	if parts[0] != "COVERAGE" || parts[1] != "core/zig" {
		t.Fatalf("coverage key = %q, want COVERAGE|core/zig|", strings.Join(parts[:2], "|"))
	}

	var payload map[string]any
	if err := json.Unmarshal([]byte(parts[2]), &payload); err != nil {
		t.Fatalf("payload not valid JSON: %v (%q)", err, parts[2])
	}
	if payload["project"] != "core/zig" {
		t.Fatalf("payload[project] = %v, want core/zig", payload["project"])
	}
	if payload["files"] != float64(3) {
		t.Fatalf("payload[files] = %v, want 3", payload["files"])
	}
}
