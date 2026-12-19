package main

import "testing"

func TestMergeWSLConfigAddsSections(t *testing.T) {
	got, changed := mergeWSLConfig("", "root", "gradual")
	if !changed {
		t.Fatal("expected change for empty file")
	}
	want := "[user]\ndefault=root\n\n[wsl2]\nautoMemoryReclaim=gradual\n"
	if got != want {
		t.Fatalf("merged config:\n%q\nwant:\n%q", got, want)
	}
}

func TestMergeWSLConfigUpdatesExistingAndPreservesOtherKeys(t *testing.T) {
	existing := "# my wsl settings\r\n[user]\r\ndefault=alice\r\n\r\n[wsl2]\r\nmemory=8GB\r\nautoMemoryReclaim=disabled\r\n"
	got, changed := mergeWSLConfig(existing, "root", "gradual")
	if !changed {
		t.Fatal("expected change")
	}
	want := "# my wsl settings\r\n[user]\r\ndefault=root\r\n\r\n[wsl2]\r\nmemory=8GB\r\nautoMemoryReclaim=gradual\r\n"
	if got != want {
		t.Fatalf("merged config:\n%q\nwant:\n%q", got, want)
	}
}

func TestMergeWSLConfigInsertsMissingKeyIntoSection(t *testing.T) {
	existing := "[wsl2]\nmemory=8GB\n\n[experimental]\nautoMemoryReclaim=gradual\n"
	got, changed := mergeWSLConfig(existing, "", "gradual")
	if !changed {
		t.Fatal("expected change")
	}
	want := "[wsl2]\nmemory=8GB\nautoMemoryReclaim=gradual\n\n[experimental]\nautoMemoryReclaim=gradual\n"
	if got != want {
		t.Fatalf("merged config:\n%q\nwant:\n%q", got, want)
	}
}

func TestMergeWSLConfigLeavesUnsetValuesAlone(t *testing.T) {
	existing := "[user]\ndefault=root\n"
	got, changed := mergeWSLConfig(existing, "", "")
	if changed || got != existing {
		t.Fatalf("expected no change, got changed=%v config=%q", changed, got)
	}
	got, changed = mergeWSLConfig(existing, "", "gradual")
	if !changed {
		t.Fatal("expected change for autoMemoryReclaim")
	}
	want := "[user]\ndefault=root\n\n[wsl2]\nautoMemoryReclaim=gradual\n"
	if got != want {
		t.Fatalf("merged config:\n%q\nwant:\n%q", got, want)
	}
}

func TestMergeWSLConfigIdempotent(t *testing.T) {
	first, changed := mergeWSLConfig("[user]\ndefault=root\n", "root", "gradual")
	if !changed {
		t.Fatal("expected initial change")
	}
	second, changed := mergeWSLConfig(first, "root", "gradual")
	if changed || second != first {
		t.Fatalf("expected no change on second merge, changed=%v config=%q", changed, second)
	}
}
