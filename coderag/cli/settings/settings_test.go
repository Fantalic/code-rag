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

func TestWSLFileValues(t *testing.T) {
	dir := t.TempDir()
	configPath := filepath.Join(dir, "config.json")
	data := `{"wsl":{"defaultUser":"root","autoMemoryReclaim":"gradual"}}`
	if err := os.WriteFile(configPath, []byte(data), 0644); err != nil {
		t.Fatalf("write temp config: %v", err)
	}
	t.Setenv("CODERAG_CONFIG_FILE", configPath)
	t.Setenv("CODERAG_WSL_DEFAULT_USER", "")
	t.Setenv("CODERAG_WSL_AUTO_MEMORY_RECLAIM", "")

	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.WSL.DefaultUser != "root" || cfg.WSL.AutoMemoryReclaim != "gradual" {
		t.Errorf("wsl config = %+v, want root/gradual", cfg.WSL)
	}
}

func TestWSLEnvOverrides(t *testing.T) {
	dir := t.TempDir()
	configPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(configPath, []byte(`{"wsl":{"defaultUser":"root","autoMemoryReclaim":"gradual"}}`), 0644); err != nil {
		t.Fatalf("write temp config: %v", err)
	}
	t.Setenv("CODERAG_CONFIG_FILE", configPath)
	t.Setenv("CODERAG_WSL_DEFAULT_USER", "alice")
	t.Setenv("CODERAG_WSL_AUTO_MEMORY_RECLAIM", "dropcache")

	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.WSL.DefaultUser != "alice" || cfg.WSL.AutoMemoryReclaim != "dropcache" {
		t.Errorf("wsl env override = %+v, want alice/dropcache", cfg.WSL)
	}
}

func TestIdleDefaultsFileAndEnv(t *testing.T) {
	t.Setenv("CODERAG_CONFIG_FILE", filepath.Join(t.TempDir(), "missing.json"))
	t.Setenv("CODERAG_LIGHTRAG_IDLE_STOP_SECONDS", "")
	cfg, err := Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.Idle.LightRAGStopSeconds != 900 {
		t.Fatalf("default idle stop = %d, want 900", cfg.Idle.LightRAGStopSeconds)
	}

	dir := t.TempDir()
	configPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(configPath, []byte(`{"idle":{"lightragStopSeconds":0}}`), 0644); err != nil {
		t.Fatalf("write temp config: %v", err)
	}
	t.Setenv("CODERAG_CONFIG_FILE", configPath)
	cfg, err = Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.Idle.LightRAGStopSeconds != 0 {
		t.Fatalf("file idle stop = %d, want 0", cfg.Idle.LightRAGStopSeconds)
	}

	t.Setenv("CODERAG_LIGHTRAG_IDLE_STOP_SECONDS", "120")
	cfg, err = Load()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.Idle.LightRAGStopSeconds != 120 {
		t.Fatalf("env idle stop = %d, want 120", cfg.Idle.LightRAGStopSeconds)
	}
}
