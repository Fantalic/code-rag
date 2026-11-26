package settings

import (
	"os"
	"path/filepath"
	"testing"
)

func TestLoadDefaults(t *testing.T) {
	// Point at a missing temp path so the file does not exist.
	t.Setenv("CODERAG_CONFIG_FILE", filepath.Join(t.TempDir(), "nonexistent.json"))

	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !cfg.Start.Background || !cfg.Start.MCP {
		t.Errorf("expected both true, got Background=%v, MCP=%v", cfg.Start.Background, cfg.Start.MCP)
	}
}

func TestLoadFileValues(t *testing.T) {
	dir := t.TempDir()
	configPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(configPath, []byte(`{"start":{"background":false,"mcp":false}}`), 0644); err != nil {
		t.Fatalf("write temp config: %v", err)
	}
	t.Setenv("CODERAG_CONFIG_FILE", configPath)

	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.Start.Background || cfg.Start.MCP {
		t.Errorf("expected both false from file, got Background=%v, MCP=%v", cfg.Start.Background, cfg.Start.MCP)
	}
}

func TestEnvOverrides(t *testing.T) {
	dir := t.TempDir()
	configPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(configPath, []byte(`{"start":{"background":false,"mcp":false}}`), 0644); err != nil {
		t.Fatalf("write temp config: %v", err)
	}
	t.Setenv("CODERAG_CONFIG_FILE", configPath)
	t.Setenv("CODERAG_START_BACKGROUND", "true")
	t.Setenv("CODERAG_START_MCP", "true")

	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !cfg.Start.Background || !cfg.Start.MCP {
		t.Errorf("expected env override to set both true, got Background=%v, MCP=%v", cfg.Start.Background, cfg.Start.MCP)
	}
}
