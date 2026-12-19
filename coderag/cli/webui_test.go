package main

import "testing"

func TestWebUIRequested(t *testing.T) {
	cases := []struct {
		env  string
		want bool
	}{
		{"", false},
		{"0", false},
		{"false", false},
		{"1", true},
		{"true", true},
		{"YES", true},
		{"on", true},
	}
	for _, tc := range cases {
		t.Setenv("LIGHTRAG_WEBUI", tc.env)
		if got := webuiRequested(); got != tc.want {
			t.Errorf("LIGHTRAG_WEBUI=%q -> %v, want %v", tc.env, got, tc.want)
		}
	}
}
