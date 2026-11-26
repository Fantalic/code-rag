package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/coderag/registry"
)

func TestUIWorkspaceForDir(t *testing.T) {
	dir := t.TempDir()
	registryFile := filepath.Join(t.TempDir(), "projects.json")
	t.Setenv("CODERAG_REGISTRY_FILE", registryFile)

	if got, want := uiWorkspaceForDir(dir), registry.WorkspaceFromPath(dir); got != want {
		t.Fatalf("new project workspace: got %q, want %q", got, want)
	}

	reg := registry.New(registryFile)
	project := registry.Project{
		ID:        registry.NewID(dir),
		Path:      dir,
		Workspace: "explicit-workspace",
	}
	if _, err := reg.Upsert(project, nil); err != nil {
		t.Fatalf("upsert project: %v", err)
	}
	if got, want := uiWorkspaceForDir(dir), "explicit-workspace"; got != want {
		t.Fatalf("registered project workspace: got %q, want %q", got, want)
	}

	if err := os.WriteFile(registryFile, []byte("{"), 0o600); err != nil {
		t.Fatalf("corrupt registry: %v", err)
	}
	if got, want := uiWorkspaceForDir(dir), registry.WorkspaceFromPath(dir); got != want {
		t.Fatalf("unreadable registry workspace: got %q, want %q", got, want)
	}
}
