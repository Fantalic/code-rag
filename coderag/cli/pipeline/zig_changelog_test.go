package pipeline

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/coderag/diff"
)

func TestCollectChangelogEntries(t *testing.T) {
	fallback := "/proj/src/fallback.zig"
	zigFile := "/proj/src/a.zig"

	oldEntities := map[string]map[string]any{
		"FUNC:Old": {
			"entity_type": "FUNCTION",
			"file_path":   zigFile,
		},
		"EXPORTS:" + zigFile: {
			"entity_type": "EXPORTS",
			"file_path":   zigFile,
		},
	}

	actions := []*diff.EntityAction{
		diff.NewEntityAction(diff.ActionCreate, "FUNC:Zeta", map[string]any{
			"entity_type": "FUNCTION",
			"file_path":   zigFile,
		}),
		diff.NewEntityAction(diff.ActionCreate, "FUNC:Alpha", map[string]any{
			"entity_type": "FUNCTION",
			"file_path":   zigFile,
		}),
		// Metadata entity types are noise and must be skipped.
		diff.NewEntityAction(diff.ActionCreate, "EXPORTS:"+zigFile, map[string]any{
			"entity_type": "EXPORTS",
			"file_path":   zigFile,
		}),
		diff.NewEntityAction(diff.ActionCreate, "NOTE:x", map[string]any{
			"entity_type": "NOTE",
			"file_path":   zigFile,
		}),
		diff.NewEntityAction(diff.ActionCreate, "COVERAGE:all", map[string]any{
			"entity_type": "COVERAGE",
			"file_path":   zigFile,
		}),
		// Missing file_path falls back to the apply filePath.
		diff.NewEntityAction(diff.ActionCreate, "VAR:Fallback", map[string]any{
			"entity_type": "VAR",
		}),
		diff.NewEntityAction(diff.ActionUpdate, "STRUCT:Mid", map[string]any{
			"entity_type": "STRUCT",
			"file_path":   zigFile,
		}),
		diff.NewEntityAction(diff.ActionUpdate, "IMPORT:x", map[string]any{
			"entity_type": "IMPORT",
			"file_path":   zigFile,
		}),
		diff.NewEntityAction(diff.ActionDelete, "FUNC:Old", nil),
		diff.NewEntityAction(diff.ActionDelete, "EXPORTS:"+zigFile, nil),
	}

	entries := collectChangelogEntries(fallback, actions, oldEntities)
	if len(entries) != 2 {
		t.Fatalf("expected 2 file entries, got %d: %+v", len(entries), entries)
	}

	// Entries are returned sorted by file path.
	first := entries[0]
	if first.File != zigFile {
		t.Fatalf("first entry file = %q, want %q", first.File, zigFile)
	}
	if want := []string{"FUNC:Alpha", "FUNC:Zeta"}; !reflect.DeepEqual(first.Added, want) {
		t.Errorf("added = %v, want %v", first.Added, want)
	}
	if want := []string{"FUNC:Old"}; !reflect.DeepEqual(first.Removed, want) {
		t.Errorf("removed = %v, want %v", first.Removed, want)
	}
	if want := []string{"STRUCT:Mid"}; !reflect.DeepEqual(first.Updated, want) {
		t.Errorf("updated = %v, want %v", first.Updated, want)
	}

	second := entries[1]
	if second.File != fallback {
		t.Fatalf("second entry file = %q, want %q", second.File, fallback)
	}
	if want := []string{"VAR:Fallback"}; !reflect.DeepEqual(second.Added, want) {
		t.Errorf("fallback added = %v, want %v", second.Added, want)
	}
	if len(second.Removed) != 0 || len(second.Updated) != 0 {
		t.Errorf("fallback removed/updated should be empty, got %v / %v", second.Removed, second.Updated)
	}

	// JSON description carries file, changed_at and the three symbol lists,
	// with empty lists serialised as [] (never null).
	first.ChangedAt = 1234567890
	desc, err := first.description()
	if err != nil {
		t.Fatalf("description() error: %v", err)
	}
	if strings.Contains(desc, "null") {
		t.Errorf("description must not contain null: %s", desc)
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(desc), &payload); err != nil {
		t.Fatalf("description is not valid JSON: %v (%s)", err, desc)
	}
	if payload["file"] != zigFile {
		t.Errorf("file = %v, want %q", payload["file"], zigFile)
	}
	if payload["changed_at"] != float64(1234567890) {
		t.Errorf("changed_at = %v, want 1234567890", payload["changed_at"])
	}
	if got := payload["added"].([]any); len(got) != 2 || got[0] != "FUNC:Alpha" {
		t.Errorf("added JSON = %v", payload["added"])
	}
	if got := payload["removed"].([]any); len(got) != 1 || got[0] != "FUNC:Old" {
		t.Errorf("removed JSON = %v", payload["removed"])
	}
	if got := payload["updated"].([]any); len(got) != 1 || got[0] != "STRUCT:Mid" {
		t.Errorf("updated JSON = %v", payload["updated"])
	}

	second.ChangedAt = 1234567890
	secondDesc, err := second.description()
	if err != nil {
		t.Fatalf("description() error: %v", err)
	}
	if !strings.Contains(secondDesc, `"removed":[]`) || !strings.Contains(secondDesc, `"updated":[]`) {
		t.Errorf("empty lists should marshal as []: %s", secondDesc)
	}
}

func TestCollectChangelogEntriesMetadataOnly(t *testing.T) {
	actions := []*diff.EntityAction{
		diff.NewEntityAction(diff.ActionCreate, "EXPORTS:/proj/a.zig", map[string]any{
			"entity_type": "EXPORTS",
			"file_path":   "/proj/a.zig",
		}),
		diff.NewEntityAction(diff.ActionCreate, "USING:x", map[string]any{
			"entity_type": "USING",
			"file_path":   "/proj/a.zig",
		}),
	}
	if entries := collectChangelogEntries("/proj/a.zig", actions, nil); len(entries) != 0 {
		t.Fatalf("expected no entries for metadata-only actions, got %+v", entries)
	}
	if entries := collectChangelogEntries("/proj/a.zig", nil, nil); len(entries) != 0 {
		t.Fatalf("expected no entries for no actions, got %+v", entries)
	}
}
