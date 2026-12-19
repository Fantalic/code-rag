package pipeline

import (
	"path/filepath"
	"testing"
)

func TestPathWithinScope(t *testing.T) {
	// Use t.TempDir so the paths exist and are native to the host OS,
	// keeping the test portable across Windows and Unix.
	root := t.TempDir()
	scope := filepath.Join(root, "core", "zig")
	inside := filepath.Join(scope, "src", "main.zig")
	sibling := filepath.Join(root, "engine", "IsoEngine", "src", "main.zig")

	cases := []struct {
		name  string
		path  string
		scope string
		want  bool
	}{
		{"inside scope subdir", inside, scope, true},
		{"sibling Zig project", sibling, scope, false},
		{"exact scope dir", scope, scope, true},
		{"scope prefix lookalike", filepath.Join(root, "core", "zig2", "main.zig"), scope, false},
		{"empty path", "", scope, false},
		{"empty scope", inside, "", false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := pathWithinScope(tc.path, tc.scope); got != tc.want {
				t.Fatalf("pathWithinScope(%q, %q) = %v, want %v", tc.path, tc.scope, got, tc.want)
			}
		})
	}
}
