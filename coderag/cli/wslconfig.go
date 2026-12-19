package main

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/coderag/settings"
)

// wslConfigPath returns the path of the user's WSL configuration file.
func wslConfigPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".wslconfig"), nil
}

// applyWSLConfig merges configured WSL settings into ~/.wslconfig on Windows.
// Only non-empty values are applied, so an unconfigured wsl section leaves the
// user's global WSL config untouched. Returns true when the file was rewritten.
func applyWSLConfig(cfg settings.WSLSettings) (bool, error) {
	if runtime.GOOS != "windows" {
		return false, nil
	}
	defaultUser := strings.TrimSpace(cfg.DefaultUser)
	autoReclaim := strings.TrimSpace(cfg.AutoMemoryReclaim)
	if defaultUser == "" && autoReclaim == "" {
		return false, nil
	}
	path, err := wslConfigPath()
	if err != nil {
		return false, err
	}
	data, err := os.ReadFile(path)
	if err != nil && !os.IsNotExist(err) {
		return false, err
	}
	updated, changed := mergeWSLConfig(string(data), defaultUser, autoReclaim)
	if !changed {
		return false, nil
	}
	if len(data) > 0 {
		// Best-effort backup so the previous file can be restored by hand.
		_ = os.WriteFile(path+".bak", data, 0644)
	}
	if err := os.WriteFile(path, []byte(updated), 0644); err != nil {
		return false, err
	}
	return true, nil
}

// mergeWSLConfig updates [user] default and [wsl2] autoMemoryReclaim in a
// .wslconfig document while preserving other sections, keys, comments and
// blank lines. Empty values leave the corresponding key untouched.
func mergeWSLConfig(existing, defaultUser, autoMemoryReclaim string) (string, bool) {
	defaultUser = strings.TrimSpace(defaultUser)
	autoMemoryReclaim = strings.TrimSpace(autoMemoryReclaim)
	if defaultUser == "" && autoMemoryReclaim == "" {
		return existing, false
	}

	eol := "\n"
	if strings.Contains(existing, "\r\n") {
		eol = "\r\n"
	}
	var lines []string
	if existing != "" {
		trimmed := strings.TrimSuffix(existing, "\n")
		trimmed = strings.TrimSuffix(trimmed, "\r")
		if trimmed != "" {
			for _, line := range strings.Split(trimmed, "\n") {
				lines = append(lines, strings.TrimSuffix(line, "\r"))
			}
		}
	}

	changed := false

	setKey := func(section, key, value string) {
		if value == "" {
			return
		}
		secStart := -1
		secEnd := len(lines)
		for i, line := range lines {
			t := strings.TrimSpace(line)
			if strings.HasPrefix(t, "[") && strings.HasSuffix(t, "]") {
				if secStart >= 0 {
					secEnd = i
					break
				}
				name := strings.ToLower(strings.TrimSpace(t[1 : len(t)-1]))
				if name == section {
					secStart = i
				}
			}
		}
		if secStart >= 0 {
			// Update an existing key in this section, if present.
			for i := secStart + 1; i < secEnd; i++ {
				t := strings.TrimSpace(lines[i])
				if t == "" || strings.HasPrefix(t, "#") || strings.HasPrefix(t, ";") {
					continue
				}
				k, _, ok := strings.Cut(t, "=")
				if ok && strings.EqualFold(strings.TrimSpace(k), key) {
					newLine := key + "=" + value
					if lines[i] != newLine {
						lines[i] = newLine
						changed = true
					}
					return
				}
			}
			// Insert before the section's trailing blank lines so separators stay intact.
			insert := secEnd
			for insert > secStart+1 && strings.TrimSpace(lines[insert-1]) == "" {
				insert--
			}
			lines = append(lines, "")
			copy(lines[insert+1:], lines[insert:])
			lines[insert] = key + "=" + value
			changed = true
			return
		}
		// Section missing: append it, separated by a blank line when needed.
		if len(lines) > 0 && strings.TrimSpace(lines[len(lines)-1]) != "" {
			lines = append(lines, "")
		}
		lines = append(lines, "["+section+"]", key+"="+value)
		changed = true
	}

	setKey("user", "default", defaultUser)
	setKey("wsl2", "autoMemoryReclaim", autoMemoryReclaim)
	if !changed {
		return existing, false
	}
	return strings.Join(lines, eol) + eol, true
}
