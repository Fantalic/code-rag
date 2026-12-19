// Package settings loads the coderag configuration from a JSON file
// and environment variables.
package settings

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
)

// StartSettings holds flags controlling how `coderag start` behaves.
type StartSettings struct {
	Background bool `json:"background"`
	MCP        bool `json:"mcp"`
}

// Config is the top-level configuration shape.
type Config struct {
	Start StartSettings `json:"start"`
}

// Load reads the config from CODERAG_CONFIG_FILE (if set) or ~/.coderag/config.json.
// Missing files return the defaults with no error.
// Environment variables CODERAG_START_BACKGROUND and CODERAG_START_MCP override
// file values when set to a valid boolean string.
func Load() (*Config, error) {
	cfg := &Config{
		Start: StartSettings{Background: true, MCP: true},
	}

	configPath := os.Getenv("CODERAG_CONFIG_FILE")
	if configPath == "" {
		configPath = filepath.Join(ConfigDir(), "config.json")
	}

	data, err := os.ReadFile(configPath)
	if err != nil && !os.IsNotExist(err) {
		return cfg, err
	}

	// When the file exists, unmarshal into the pre-filled defaults so
	// missing keys are preserved.
	if err == nil {
		if err := json.Unmarshal(data, cfg); err != nil {
			return cfg, err
		}
	}

	// Apply env overrides only when the variable is set and parses cleanly.
	if v := os.Getenv("CODERAG_START_BACKGROUND"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			cfg.Start.Background = b
		}
	}
	if v := os.Getenv("CODERAG_START_MCP"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			cfg.Start.MCP = b
		}
	}

	return cfg, nil
}

// ConfigDir returns the application config directory (~/.coderag).
func ConfigDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".coderag")
}

// PathConfig returns the default path to the config file.
func PathConfig() string {
	return filepath.Join(ConfigDir(), "config.json")
}

// PathStartLog returns the path to the background start log.
func PathStartLog() string {
	return filepath.Join(ConfigDir(), "logs", "start.log")
}

// PathMCPLog returns the path to the host MCP server log.
func PathMCPLog() string {
	return filepath.Join(ConfigDir(), "logs", "mcp.log")
}

// PathStartPID returns the path to the background start PID file.
func PathStartPID() string {
	return filepath.Join(ConfigDir(), "run", "start.pid")
}

// PathLlamaLog returns the path to the llama.cpp embedding server log.
func PathLlamaLog() string {
	return filepath.Join(ConfigDir(), "logs", "llamacpp.log")
}

// PathLlamaDir returns the directory where the llama.cpp server is installed.
func PathLlamaDir() string {
	return filepath.Join(ConfigDir(), "llamacpp")
}

// PathModelsDir returns the directory where local embedding models are stored.
func PathModelsDir() string {
	return filepath.Join(ConfigDir(), "models")
}

// EnsureRuntimeDirs creates the log and run directories if they do not exist.
func EnsureRuntimeDirs() error {
	if err := os.MkdirAll(filepath.Join(ConfigDir(), "logs"), 0755); err != nil {
		return err
	}
	return os.MkdirAll(filepath.Join(ConfigDir(), "run"), 0755)
}
