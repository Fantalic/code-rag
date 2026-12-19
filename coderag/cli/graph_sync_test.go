package main

import (
	"path/filepath"
	"testing"

	"github.com/coderag/registry"
)

func TestGraphProjectID(t *testing.T) {
	dir := t.TempDir()
	abs, err := filepath.Abs(dir)
	if err != nil {
		t.Fatalf("abs: %v", err)
	}
	if got, want := graphProjectID(dir), registry.NewID(abs); got != want {
		t.Fatalf("graphProjectID(%q) = %q, want %q", dir, got, want)
	}
}
