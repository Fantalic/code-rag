package graphvcs

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/coderag/crud"
)

const testPrefix = "/proxy"

// graphV1 has two nodes out of alphabetical order plus one edge whose top-level
// source/target are swapped (as LightRAG returns them) while properties keep
// the true direction ZetaFunc -> AlphaType.
const graphV1 = `{
  "nodes": [
    {"id": "ZetaFunc", "properties": {"entity_type": "function", "description": "zeta does z", "source_id": "chunk-2", "file_path": "b.go", "start_line": 10, "end_line": 20}},
    {"id": "AlphaType", "properties": {"entity_type": "class", "description": "alpha type", "source_id": "chunk-1", "file_path": "a.go", "start_line": 1, "end_line": 5}}
  ],
  "edges": [
    {"source": "AlphaType", "target": "ZetaFunc", "properties": {"source": "ZetaFunc", "target": "AlphaType", "description": "calls zeta", "keywords": "call, invoke", "weight": 2.5, "source_id": "chunk-2", "file_path": "b.go"}}
  ]
}`

const graphV2 = `{
  "nodes": [
    {"id": "GammaService", "properties": {"entity_type": "service", "description": "gamma", "source_id": "chunk-9", "file_path": "c.go", "start_line": 3, "end_line": 9}}
  ],
  "edges": []
}`

type capturedReq struct {
	Method    string
	Path      string
	RawQuery  string
	Workspace string
	Body      []byte
}

// roundTripFunc lets the tests route HTTP requests straight into an
// http.Handler without opening real sockets.
type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// fakeLightRAG mimics the workspace proxy routes graphvcs calls under testPrefix.
type fakeLightRAG struct {
	mu        sync.Mutex
	graphJSON []byte
	reqs      []capturedReq
	handler   http.Handler
}

func newFakeLightRAG(t *testing.T, graphJSON string) *fakeLightRAG {
	t.Helper()
	f := &fakeLightRAG{graphJSON: []byte(graphJSON)}
	mux := http.NewServeMux()
	ok := `{"status":"ok"}`
	add := func(r *http.Request) {
		var body []byte
		if r.Body != nil {
			body, _ = io.ReadAll(r.Body)
		}
		f.mu.Lock()
		defer f.mu.Unlock()
		f.reqs = append(f.reqs, capturedReq{
			Method:    r.Method,
			Path:      r.URL.Path,
			RawQuery:  r.URL.RawQuery,
			Workspace: r.Header.Get("X-Coderag-Workspace"),
			Body:      body,
		})
	}
	mux.HandleFunc(testPrefix+"/graphs", func(w http.ResponseWriter, r *http.Request) {
		add(r)
		f.mu.Lock()
		data := append([]byte(nil), f.graphJSON...)
		f.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(data)
	})
	mux.HandleFunc(testPrefix+"/documents", func(w http.ResponseWriter, r *http.Request) {
		add(r)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(ok))
	})
	mux.HandleFunc(testPrefix+"/graph", func(w http.ResponseWriter, r *http.Request) {
		add(r)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(ok))
	})
	mux.HandleFunc(testPrefix+"/graph/batch-import", func(w http.ResponseWriter, r *http.Request) {
		add(r)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(ok))
	})
	f.handler = mux
	return f
}

// httpClient routes requests through the fake handler in-process.
func (f *fakeLightRAG) httpClient() *http.Client {
	return &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		rec := httptest.NewRecorder()
		f.handler.ServeHTTP(rec, req)
		resp := rec.Result()
		resp.Request = req
		return resp, nil
	})}
}

func (f *fakeLightRAG) setGraph(graphJSON string) {
	f.mu.Lock()
	f.graphJSON = []byte(graphJSON)
	f.mu.Unlock()
}

func (f *fakeLightRAG) reset() {
	f.mu.Lock()
	f.reqs = nil
	f.mu.Unlock()
}

func (f *fakeLightRAG) captured() []capturedReq {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]capturedReq, len(f.reqs))
	copy(out, f.reqs)
	return out
}

func testClient(f *fakeLightRAG, workspace string) *crud.Config {
	return &crud.Config{BaseURL: "http://lightrag.test" + testPrefix, Workspace: workspace, HTTPClient: f.httpClient()}
}

func gitLine(t *testing.T, repoDir string, args ...string) string {
	t.Helper()
	out, err := runGit(repoDir, args...)
	if err != nil {
		t.Fatalf("git %v: %v", args, err)
	}
	return strings.TrimSpace(out)
}

func readEntitiesFile(t *testing.T, path string) []Entity {
	t.Helper()
	items, ok, err := readJSONLFile[Entity](path)
	if err != nil || !ok {
		t.Fatalf("read entities %s: ok=%v err=%v", path, ok, err)
	}
	return items
}

func readRelationsFile(t *testing.T, path string) []Relation {
	t.Helper()
	items, ok, err := readJSONLFile[Relation](path)
	if err != nil || !ok {
		t.Fatalf("read relations %s: ok=%v err=%v", path, ok, err)
	}
	return items
}

type batchImportPayload struct {
	Entities  []crud.BatchEntityItem   `json:"entities"`
	Relations []crud.BatchRelationItem `json:"relations"`
}

func TestSyncCreatesRepoAndSnapshot(t *testing.T) {
	t.Setenv("CODERAG_GRAPH_REPO_ROOT", t.TempDir())
	fake := newFakeLightRAG(t, graphV1)
	client := testClient(fake, "ws-a")
	commit := "abcdef1234567890abcdef1234567890abcdef12"

	committed, err := Sync(context.Background(), client, "ws-a", "proj1", `E:\src\proj1`, SourceMeta{Branch: "feature/x", Commit: commit, Dirty: true})
	if err != nil {
		t.Fatalf("Sync: %v", err)
	}
	if !committed {
		t.Fatal("first Sync committed = false, want true")
	}

	repoDir := RepoDir("proj1")
	if _, err := os.Stat(filepath.Join(repoDir, ".git")); err != nil {
		t.Fatalf("repo .git missing: %v", err)
	}
	if got := gitLine(t, repoDir, "rev-parse", "--abbrev-ref", "HEAD"); got != "feature/x" {
		t.Fatalf("branch = %q, want feature/x", got)
	}
	if got := gitLine(t, repoDir, "rev-list", "--count", "HEAD"); got != "1" {
		t.Fatalf("commit count = %q, want 1", got)
	}
	if got := gitLine(t, repoDir, "log", "-1", "--format=%s"); got != "graph: sync feature/x (abcdef1)" {
		t.Fatalf("commit message = %q", got)
	}
	if !gitOK(repoDir, "show-ref", "--verify", "--quiet", "refs/coderag/sources/"+commit) {
		t.Fatalf("refs/coderag/sources/%s missing", commit)
	}

	entities := readEntitiesFile(t, entitiesPath(repoDir))
	if len(entities) != 2 {
		t.Fatalf("entities = %+v", entities)
	}
	wantAlpha := Entity{Name: "AlphaType", EntityType: "class", Description: "alpha type", SourceID: "chunk-1", FilePath: "a.go", StartLine: 1, EndLine: 5}
	wantZeta := Entity{Name: "ZetaFunc", EntityType: "function", Description: "zeta does z", SourceID: "chunk-2", FilePath: "b.go", StartLine: 10, EndLine: 20}
	if entities[0] != wantAlpha || entities[1] != wantZeta {
		t.Fatalf("entities not sorted/parsed: %+v", entities)
	}

	relations := readRelationsFile(t, relationsPath(repoDir))
	wantRel := Relation{Source: "ZetaFunc", Target: "AlphaType", Keywords: "call, invoke", Description: "calls zeta", Weight: 2.5, SourceID: "chunk-2", FilePath: "b.go"}
	if len(relations) != 1 || relations[0] != wantRel {
		t.Fatalf("relations = %+v, want [%+v]", relations, wantRel)
	}

	rawManifest, err := os.ReadFile(filepath.Join(repoDir, "manifest.json"))
	if err != nil {
		t.Fatalf("read manifest: %v", err)
	}
	if !strings.Contains(string(rawManifest), "\n  \"format\": 1,") {
		t.Fatalf("manifest not 2-space indented:\n%s", rawManifest)
	}
	var man map[string]any
	if err := json.Unmarshal(rawManifest, &man); err != nil {
		t.Fatalf("manifest json: %v", err)
	}
	if man["format"] != float64(1) || man["workspace"] != "ws-a" || man["project_path"] != `E:\src\proj1` ||
		man["source_branch"] != "feature/x" || man["source_commit"] != commit || man["dirty"] != true ||
		man["entity_count"] != float64(2) || man["relation_count"] != float64(1) {
		t.Fatalf("manifest = %v", man)
	}
	if ts, _ := man["exported_at"].(string); ts == "" {
		t.Fatalf("manifest exported_at missing: %v", man["exported_at"])
	}

	reqs := fake.captured()
	if len(reqs) != 1 {
		t.Fatalf("requests = %d, want 1", len(reqs))
	}
	if reqs[0].Method != http.MethodGet || reqs[0].Path != testPrefix+"/graphs" {
		t.Fatalf("export request = %+v", reqs[0])
	}
	if reqs[0].Workspace != "ws-a" {
		t.Fatalf("workspace header = %q, want ws-a", reqs[0].Workspace)
	}
	for _, part := range []string{"label=", "max_depth=3", "max_nodes=200000"} {
		if !strings.Contains(reqs[0].RawQuery, part) {
			t.Fatalf("export query %q missing %q", reqs[0].RawQuery, part)
		}
	}
}

func TestSyncIdenticalDataMakesNoCommit(t *testing.T) {
	t.Setenv("CODERAG_GRAPH_REPO_ROOT", t.TempDir())
	fake := newFakeLightRAG(t, graphV1)
	client := testClient(fake, "ws-a")
	ctx := context.Background()
	src := SourceMeta{Branch: "main"}

	committed, err := Sync(ctx, client, "ws-a", "proj1", "/src/proj1", src)
	if err != nil || !committed {
		t.Fatalf("first Sync: committed=%v err=%v", committed, err)
	}
	repoDir := RepoDir("proj1")

	// Backdate exported_at in the commit so the test does not depend on the
	// clock staying inside the same second.
	manifestPath := filepath.Join(repoDir, "manifest.json")
	raw, err := os.ReadFile(manifestPath)
	if err != nil {
		t.Fatalf("read manifest: %v", err)
	}
	var m manifest
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatalf("unmarshal manifest: %v", err)
	}
	m.ExportedAt = "2000-01-01T00:00:00Z"
	out, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		t.Fatalf("marshal manifest: %v", err)
	}
	if err := os.WriteFile(manifestPath, append(out, '\n'), 0o644); err != nil {
		t.Fatalf("write manifest: %v", err)
	}
	gitLine(t, repoDir, "add", "-A")
	gitLine(t, repoDir, "commit", "--amend", "--no-edit")

	committed, err = Sync(ctx, client, "ws-a", "proj1", "/src/proj1", src)
	if err != nil {
		t.Fatalf("second Sync: %v", err)
	}
	if committed {
		t.Fatal("second Sync with identical data committed = true, want false")
	}
	if got := gitLine(t, repoDir, "rev-list", "--count", "HEAD"); got != "1" {
		t.Fatalf("commit count after identical Sync = %q, want 1", got)
	}
	if got := gitLine(t, repoDir, "status", "--porcelain"); got != "" {
		t.Fatalf("worktree not clean after identical Sync: %q", got)
	}
	raw, err = os.ReadFile(manifestPath)
	if err != nil {
		t.Fatalf("read manifest: %v", err)
	}
	if !strings.Contains(string(raw), "2000-01-01T00:00:00Z") {
		t.Fatalf("exported_at not preserved:\n%s", raw)
	}

	// Changed graph data must still produce a new commit.
	fake.setGraph(graphV2)
	committed, err = Sync(ctx, client, "ws-a", "proj1", "/src/proj1", src)
	if err != nil || !committed {
		t.Fatalf("third Sync: committed=%v err=%v", committed, err)
	}
	if got := gitLine(t, repoDir, "rev-list", "--count", "HEAD"); got != "2" {
		t.Fatalf("commit count after changed Sync = %q, want 2", got)
	}
	if entities := readEntitiesFile(t, entitiesPath(repoDir)); len(entities) != 1 || entities[0].Name != "GammaService" {
		t.Fatalf("entities after changed Sync = %+v", entities)
	}
}

func TestCheckoutRestoresSnapshotAndImports(t *testing.T) {
	t.Setenv("CODERAG_GRAPH_REPO_ROOT", t.TempDir())
	fake := newFakeLightRAG(t, graphV1)
	client := testClient(fake, "ws-a")
	ctx := context.Background()
	shaMain := "1111111111111111111111111111111111111111"
	shaFeature := "2222222222222222222222222222222222222222"

	if committed, err := Sync(ctx, client, "ws-a", "proj1", "/src/proj1", SourceMeta{Branch: "main", Commit: shaMain}); err != nil || !committed {
		t.Fatalf("Sync main: committed=%v err=%v", committed, err)
	}
	fake.setGraph(graphV2)
	if committed, err := Sync(ctx, client, "ws-a", "proj1", "/src/proj1", SourceMeta{Branch: "feature/x", Commit: shaFeature}); err != nil || !committed {
		t.Fatalf("Sync feature/x: committed=%v err=%v", committed, err)
	}
	repoDir := RepoDir("proj1")

	// Checkout of an existing branch restores its snapshot.
	fake.reset()
	imported, err := Checkout(ctx, client, "ws-target", "proj1", "main", "")
	if err != nil || !imported {
		t.Fatalf("Checkout main: imported=%v err=%v", imported, err)
	}
	if got := gitLine(t, repoDir, "rev-parse", "--abbrev-ref", "HEAD"); got != "main" {
		t.Fatalf("branch after Checkout = %q, want main", got)
	}
	entities := readEntitiesFile(t, entitiesPath(repoDir))
	if len(entities) != 2 || entities[0].Name != "AlphaType" || entities[1].Name != "ZetaFunc" {
		t.Fatalf("entities after Checkout main = %+v", entities)
	}
	relations := readRelationsFile(t, relationsPath(repoDir))
	if len(relations) != 1 || relations[0].Source != "ZetaFunc" || relations[0].Target != "AlphaType" {
		t.Fatalf("relations after Checkout main = %+v", relations)
	}

	reqs := fake.captured()
	if len(reqs) != 4 {
		t.Fatalf("import requests = %d, want 4 (clear docs, clear graph, entities, relations)", len(reqs))
	}
	wantReqs := []struct{ method, path string }{
		{http.MethodDelete, testPrefix + "/documents"},
		{http.MethodDelete, testPrefix + "/graph"},
		{http.MethodPost, testPrefix + "/graph/batch-import"},
		{http.MethodPost, testPrefix + "/graph/batch-import"},
	}
	for i, want := range wantReqs {
		if reqs[i].Method != want.method || reqs[i].Path != want.path {
			t.Fatalf("request %d = %s %s, want %s %s", i, reqs[i].Method, reqs[i].Path, want.method, want.path)
		}
		if reqs[i].Workspace != "ws-target" {
			t.Fatalf("request %d workspace header = %q, want ws-target", i, reqs[i].Workspace)
		}
	}
	var entityBatch batchImportPayload
	if err := json.Unmarshal(reqs[2].Body, &entityBatch); err != nil {
		t.Fatalf("decode entity batch: %v (%s)", err, reqs[2].Body)
	}
	if len(entityBatch.Entities) != 2 || len(entityBatch.Relations) != 0 {
		t.Fatalf("entity batch = %s", reqs[2].Body)
	}
	wantItem := crud.BatchEntityItem{
		EntityName: "AlphaType",
		EntityData: crud.EntityData{Description: "alpha type", EntityType: "class", SourceID: "chunk-1", FilePath: "a.go", StartLine: 1, EndLine: 5},
	}
	if entityBatch.Entities[0] != wantItem {
		t.Fatalf("entity batch item 0 = %+v, want %+v", entityBatch.Entities[0], wantItem)
	}
	var relationBatch batchImportPayload
	if err := json.Unmarshal(reqs[3].Body, &relationBatch); err != nil {
		t.Fatalf("decode relation batch: %v (%s)", err, reqs[3].Body)
	}
	if len(relationBatch.Entities) != 0 || len(relationBatch.Relations) != 1 {
		t.Fatalf("relation batch = %s", reqs[3].Body)
	}
	wantRelItem := crud.BatchRelationItem{
		SourceEntity: "ZetaFunc",
		TargetEntity: "AlphaType",
		RelationData: crud.RelationData{Description: "calls zeta", Keywords: "call, invoke", Weight: 2.5, SourceID: "chunk-2", FilePath: "b.go"},
	}
	if relationBatch.Relations[0] != wantRelItem {
		t.Fatalf("relation batch item 0 = %+v, want %+v", relationBatch.Relations[0], wantRelItem)
	}

	// Checkout of a missing branch with a recorded source commit creates the
	// branch at refs/coderag/sources/<commit> and imports graphV2.
	fake.reset()
	imported, err = Checkout(ctx, client, "ws-target", "proj1", "recovered", shaFeature)
	if err != nil || !imported {
		t.Fatalf("Checkout recovered: imported=%v err=%v", imported, err)
	}
	if got := gitLine(t, repoDir, "rev-parse", "--abbrev-ref", "HEAD"); got != "recovered" {
		t.Fatalf("branch after recovered Checkout = %q, want recovered", got)
	}
	reqs = fake.captured()
	if len(reqs) != 3 {
		t.Fatalf("recovered import requests = %d, want 3 (clear docs, clear graph, entities)", len(reqs))
	}
	if !strings.Contains(string(reqs[2].Body), "GammaService") || strings.Contains(string(reqs[2].Body), "AlphaType") {
		t.Fatalf("recovered entity batch = %s", reqs[2].Body)
	}
	if entities := readEntitiesFile(t, entitiesPath(repoDir)); len(entities) != 1 || entities[0].Name != "GammaService" {
		t.Fatalf("entities after recovered Checkout = %+v", entities)
	}

	// Unknown branch without a recorded commit: branch is created from current
	// HEAD, nothing is imported, and LightRAG is left alone.
	fake.reset()
	imported, err = Checkout(ctx, client, "ws-target", "proj1", "fresh", "")
	if err != nil || imported {
		t.Fatalf("Checkout fresh: imported=%v err=%v", imported, err)
	}
	if got := gitLine(t, repoDir, "rev-parse", "--abbrev-ref", "HEAD"); got != "fresh" {
		t.Fatalf("branch after fresh Checkout = %q, want fresh", got)
	}
	if reqs := fake.captured(); len(reqs) != 0 {
		t.Fatalf("fresh Checkout made %d HTTP requests, want 0", len(reqs))
	}

	// Missing repository: nothing to do.
	imported, err = Checkout(ctx, client, "ws-target", "does-not-exist", "main", "")
	if err != nil || imported {
		t.Fatalf("Checkout missing repo: imported=%v err=%v", imported, err)
	}

	// Log shows the synced commits.
	logOut, err := Log("proj1", 10)
	if err != nil {
		t.Fatalf("Log: %v", err)
	}
	if !strings.Contains(logOut, "graph: sync main (1111111)") || !strings.Contains(logOut, "graph: sync feature/x (2222222)") {
		t.Fatalf("Log output missing commits:\n%s", logOut)
	}
}

func TestImportChunksBatches(t *testing.T) {
	fake := newFakeLightRAG(t, graphV1)
	client := testClient(fake, "ws-a")

	entities := make([]Entity, 650)
	for i := range entities {
		entities[i] = Entity{Name: "E" + strconv.Itoa(i), EntityType: "class"}
	}
	relations := make([]Relation, 301)
	for i := range relations {
		relations[i] = Relation{Source: "S" + strconv.Itoa(i), Target: "T" + strconv.Itoa(i), Weight: 1}
	}
	if err := importSnapshot(client, "ws-chunk", entities, relations); err != nil {
		t.Fatalf("importSnapshot: %v", err)
	}

	reqs := fake.captured()
	// 2 clear calls + 3 entity chunks (300, 300, 50) + 2 relation chunks (300, 1).
	if len(reqs) != 7 {
		t.Fatalf("requests = %d, want 7", len(reqs))
	}
	wantCounts := []struct{ entities, relations int }{{300, 0}, {300, 0}, {50, 0}, {0, 300}, {0, 1}}
	for i, want := range wantCounts {
		var p batchImportPayload
		if err := json.Unmarshal(reqs[i+2].Body, &p); err != nil {
			t.Fatalf("decode batch %d: %v", i, err)
		}
		if len(p.Entities) != want.entities || len(p.Relations) != want.relations {
			t.Fatalf("batch %d has %d entities/%d relations, want %d/%d", i, len(p.Entities), len(p.Relations), want.entities, want.relations)
		}
		if reqs[i+2].Workspace != "ws-chunk" {
			t.Fatalf("batch %d workspace header = %q, want ws-chunk", i, reqs[i+2].Workspace)
		}
	}
}

func TestSanitizeBranch(t *testing.T) {
	cases := map[string]string{
		"":            "detached",
		"HEAD":        "detached",
		"  main  ":    "main",
		"feature/foo": "feature/foo",
		"my feature":  "my-feature",
		"a\tb  c":     "a-b-c",
		"/feature/x/": "feature/x",
	}
	for in, want := range cases {
		if got := sanitizeBranch(in); got != want {
			t.Errorf("sanitizeBranch(%q) = %q, want %q", in, got, want)
		}
	}
}
