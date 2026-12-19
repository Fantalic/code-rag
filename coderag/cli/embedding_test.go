package main

import (
	"reflect"
	"testing"
)

func TestEmbeddingContextDefaultAndOverride(t *testing.T) {
	t.Setenv("EMBED_CONTEXT", "")
	if got := embeddingContext(); got != 2048 {
		t.Fatalf("default context = %d, want 2048", got)
	}

	t.Setenv("EMBED_CONTEXT", "4096")
	if got := embeddingContext(); got != 4096 {
		t.Fatalf("override context = %d, want 4096", got)
	}

	t.Setenv("EMBED_CONTEXT", "not-a-number")
	if got := embeddingContext(); got != 2048 {
		t.Fatalf("invalid context = %d, want default 2048", got)
	}
}

func TestEmbeddingSleepIdleSeconds(t *testing.T) {
	cases := []struct {
		env  string
		want int
	}{
		{"", 60},
		{"120", 120},
		{"0", 0},
		{"-1", 0},
		{"bogus", 60},
	}
	for _, tc := range cases {
		t.Setenv("EMBED_SLEEP_IDLE_SECONDS", tc.env)
		if got := embeddingSleepIdleSeconds(); got != tc.want {
			t.Errorf("EMBED_SLEEP_IDLE_SECONDS=%q -> %d, want %d", tc.env, got, tc.want)
		}
	}
}

func TestEmbeddingSleepArgs(t *testing.T) {
	t.Setenv("EMBED_SLEEP_IDLE_SECONDS", "")
	got := embeddingSleepArgs()
	want := []string{"--cache-ram", "0", "--sleep-idle-seconds", "60"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("default sleep args = %v, want %v", got, want)
	}

	t.Setenv("EMBED_SLEEP_IDLE_SECONDS", "0")
	got = embeddingSleepArgs()
	want = []string{"--cache-ram", "0"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("disabled sleep args = %v, want %v", got, want)
	}
}
