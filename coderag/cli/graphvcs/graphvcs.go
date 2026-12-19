// Package graphvcs versions a codeRAG graph workspace in a hidden git repo.
//
// Each project gets one repository (<RepoRoot>/<projectID>) that stores
// snapshots of the LightRAG graph as graph/entities.jsonl, graph/relations.jsonl
// and manifest.json. Git branches mirror the source branches, so branching or
// checking out source code can restore the matching graph through the LightRAG
// HTTP API.
package graphvcs

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/coderag/crud"
	"github.com/coderag/proc"
	"github.com/coderag/settings"
)

const (
	// formatVersion is written to manifest.json so future readers can migrate.
	formatVersion = 1
	// importChunk caps how many items go into one /graph/batch-import request.
	importChunk = 300
	// snapshotGraphsPath requests the whole workspace graph in a single call.
	snapshotGraphsPath = "/graphs?label=*&max_depth=3&max_nodes=200000"
)

// Entity is one graph node as stored in graph/entities.jsonl.
type Entity struct {
	Name        string `json:"name"`
	EntityType  string `json:"entity_type"`
	Description string `json:"description"`
	SourceID    string `json:"source_id"`
	FilePath    string `json:"file_path"`
	StartLine   int    `json:"start_line"`
	EndLine     int    `json:"end_line"`
}

// Relation is one graph edge as stored in graph/relations.jsonl.
type Relation struct {
	Source      string  `json:"source"`
	Target      string  `json:"target"`
	Keywords    string  `json:"keywords"`
	Description string  `json:"description"`
	Weight      float64 `json:"weight"`
	SourceID    string  `json:"source_id"`
	FilePath    string  `json:"file_path"`
}

// SourceMeta describes the source working tree a snapshot was exported from.
type SourceMeta struct {
	Branch string
	Commit string
	Dirty  bool
}

// manifest is the content of manifest.json.
type manifest struct {
	Format        int    `json:"format"`
	Workspace     string `json:"workspace"`
	ProjectPath   string `json:"project_path"`
	SourceBranch  string `json:"source_branch"`
	SourceCommit  string `json:"source_commit"`
	Dirty         bool   `json:"dirty"`
	ExportedAt    string `json:"exported_at"`
	EntityCount   int    `json:"entity_count"`
	RelationCount int    `json:"relation_count"`
}

// mu serializes repository operations inside the process. The CLI only runs one
// graphvcs call at a time, so an in-process mutex is enough; no file lock.
var mu sync.Mutex

// RepoRoot returns the directory that holds all per-project graph repositories.
// CODERAG_GRAPH_REPO_ROOT overrides the default ~/.coderag/graphs location.
func RepoRoot() string {
	if root := os.Getenv("CODERAG_GRAPH_REPO_ROOT"); root != "" {
		return root
	}
	return filepath.Join(settings.ConfigDir(), "graphs")
}

// RepoDir returns the git repository directory for one project.
func RepoDir(projectID string) string {
	return filepath.Join(RepoRoot(), projectID)
}

// Sync exports the workspace graph into the project repository on the branch
// taken from src.Branch and commits it when anything changed. It returns
// committed=true only when a new commit was created.
func Sync(ctx context.Context, client *crud.Config, workspace, projectID, projectPath string, src SourceMeta) (committed bool, err error) {
	mu.Lock()
	defer mu.Unlock()

	repoDir := RepoDir(projectID)
	if err := ensureRepo(repoDir); err != nil {
		return false, err
	}
	branch := sanitizeBranch(src.Branch)
	if err := switchBranchForSync(repoDir, branch); err != nil {
		return false, err
	}

	entities, relations, err := fetchSnapshot(ctx, client)
	if err != nil {
		return false, err
	}

	m := manifest{
		Format:        formatVersion,
		Workspace:     workspace,
		ProjectPath:   projectPath,
		SourceBranch:  src.Branch,
		SourceCommit:  src.Commit,
		Dirty:         src.Dirty,
		ExportedAt:    time.Now().UTC().Format(time.RFC3339),
		EntityCount:   len(entities),
		RelationCount: len(relations),
	}
	snap, err := buildSnapshot(entities, relations, m)
	if err != nil {
		return false, err
	}

	// Re-exporting an unchanged graph must not create a commit just because the
	// clock moved, so keep the previous exported_at when the snapshot files and
	// all manifest metadata are otherwise identical.
	if fileMatchesLF(entitiesPath(repoDir), snap.entities) &&
		fileMatchesLF(relationsPath(repoDir), snap.relations) {
		if old, ok := readManifest(repoDir); ok && sameManifestMeta(old, m) {
			m.ExportedAt = old.ExportedAt
			snap, err = buildSnapshot(entities, relations, m)
			if err != nil {
				return false, err
			}
		}
	}
	if err := writeSnapshot(repoDir, snap); err != nil {
		return false, err
	}

	status, err := runGit(repoDir, "status", "--porcelain")
	if err != nil {
		return false, err
	}
	if strings.TrimSpace(status) == "" {
		return false, nil
	}

	if _, err := runGit(repoDir, "add", "-A"); err != nil {
		return false, err
	}
	label := "working-tree"
	if src.Commit != "" {
		label = shortCommit(src.Commit)
	}
	msg := fmt.Sprintf("graph: sync %s (%s)", branch, label)
	if _, err := runGit(repoDir, "commit", "-m", msg); err != nil {
		return false, err
	}
	if src.Commit != "" {
		// Remember which snapshot belongs to this source commit so Checkout can
		// restore it even when the branch has moved on or is not checked out.
		if _, err := runGit(repoDir, "update-ref", "refs/coderag/sources/"+src.Commit, "HEAD"); err != nil {
			return false, err
		}
	}
	return true, nil
}

// Checkout switches the project repository to the branch recorded for the
// requested source branch/commit and imports that snapshot into workspace.
// It returns imported=false without touching LightRAG when the repository has
// no commits or no snapshot exists for the target yet.
func Checkout(ctx context.Context, client *crud.Config, workspace, projectID, targetBranch, targetCommit string) (imported bool, err error) {
	mu.Lock()
	defer mu.Unlock()

	// ctx is accepted for API symmetry; crud.Config calls are not context-aware.
	_ = ctx

	repoDir := RepoDir(projectID)
	if !hasCommits(repoDir) {
		return false, nil
	}
	branch := sanitizeBranch(targetBranch)
	switch {
	case gitOK(repoDir, "show-ref", "--verify", "--quiet", "refs/heads/"+branch):
		if _, err := runGit(repoDir, "checkout", branch); err != nil {
			return false, err
		}
	case targetCommit != "" && gitOK(repoDir, "show-ref", "--verify", "--quiet", "refs/coderag/sources/"+targetCommit):
		if _, err := runGit(repoDir, "checkout", "-B", branch, "refs/coderag/sources/"+targetCommit); err != nil {
			return false, err
		}
	default:
		// No snapshot recorded for the target yet: start a branch at the
		// current HEAD so the caller can scan the source and sync onto it.
		if _, err := runGit(repoDir, "checkout", "-B", branch); err != nil {
			return false, err
		}
		return false, nil
	}

	entities, ok, err := readJSONLFile[Entity](entitiesPath(repoDir))
	if err != nil {
		return false, err
	}
	if !ok {
		return false, nil
	}
	relations, _, err := readJSONLFile[Relation](relationsPath(repoDir))
	if err != nil {
		return false, err
	}
	if err := importSnapshot(client, workspace, entities, relations); err != nil {
		return false, err
	}
	return true, nil
}

// Log returns the commit graph of the project repository for CLI display.
func Log(projectID string, limit int) (string, error) {
	mu.Lock()
	defer mu.Unlock()

	if limit <= 0 {
		limit = 20
	}
	return runGit(RepoDir(projectID), "log", "--graph", "--oneline", "--decorate", "--all", "-n", strconv.Itoa(limit))
}

// sanitizeBranch turns a source branch name into a valid git branch name
// segment. Internal slashes are preserved ("feature/x" stays a hierarchical
// branch); whitespace becomes '-' and an unknown HEAD falls back to "detached".
func sanitizeBranch(name string) string {
	name = strings.TrimSpace(name)
	name = strings.Join(strings.Fields(name), "-")
	name = strings.Trim(name, "/")
	if name == "" || name == "HEAD" {
		return "detached"
	}
	return name
}

// ensureRepo creates the repository on first use and always refreshes the
// local committer identity so commits work regardless of global git config.
func ensureRepo(repoDir string) error {
	if _, err := os.Stat(filepath.Join(repoDir, ".git")); err != nil {
		if !os.IsNotExist(err) {
			return fmt.Errorf("stat repo: %w", err)
		}
		if err := os.MkdirAll(repoDir, 0o755); err != nil {
			return fmt.Errorf("create repo dir: %w", err)
		}
		if _, err := runGit(repoDir, "init"); err != nil {
			return err
		}
	}
	for _, kv := range [][2]string{{"user.name", "coderag"}, {"user.email", "coderag@local"}} {
		if _, err := runGit(repoDir, "config", kv[0], kv[1]); err != nil {
			return err
		}
	}
	return nil
}

// switchBranchForSync puts the repository on branch, creating it when needed.
func switchBranchForSync(repoDir, branch string) error {
	if currentBranch(repoDir) == branch {
		return nil
	}
	if gitOK(repoDir, "show-ref", "--verify", "--quiet", "refs/heads/"+branch) {
		_, err := runGit(repoDir, "checkout", branch)
		return err
	}
	if hasCommits(repoDir) {
		// Branch off the current HEAD; the snapshot written next will be the
		// first commit on the new branch.
		_, err := runGit(repoDir, "checkout", "-B", branch)
		return err
	}
	// Unborn repository: point HEAD at the branch without checking anything out.
	_, err := runGit(repoDir, "symbolic-ref", "HEAD", "refs/heads/"+branch)
	return err
}

// currentBranch returns the checked-out branch name, or "" for an unborn
// branch or detached HEAD.
func currentBranch(repoDir string) string {
	out, err := runGit(repoDir, "rev-parse", "--abbrev-ref", "HEAD")
	if err != nil {
		return ""
	}
	name := strings.TrimSpace(out)
	if name == "HEAD" {
		return ""
	}
	return name
}

// hasCommits reports whether HEAD resolves to a commit.
func hasCommits(repoDir string) bool {
	return gitOK(repoDir, "rev-parse", "--verify", "HEAD")
}

// shortCommit abbreviates a source commit hash for commit messages.
func shortCommit(commit string) string {
	if len(commit) > 7 {
		return commit[:7]
	}
	return commit
}

// fetchSnapshot downloads the full graph from the LightRAG API (through the
// workspace proxy at client.BaseURL) and parses it. It makes a single attempt.
func fetchSnapshot(ctx context.Context, client *crud.Config) ([]Entity, []Relation, error) {
	if client == nil {
		return nil, nil, errors.New("nil crud config")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, client.BaseURL+snapshotGraphsPath, nil)
	if err != nil {
		return nil, nil, fmt.Errorf("export graph: new request: %w", err)
	}
	for k, v := range client.Headers() {
		req.Header.Set(k, v)
	}
	httpClient := client.HTTPClient
	if httpClient == nil {
		httpClient = &http.Client{Timeout: client.Timeout}
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, nil, fmt.Errorf("export graph: %w", err)
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, nil, fmt.Errorf("export graph: read body: %w", err)
	}
	if resp.StatusCode >= 400 {
		return nil, nil, fmt.Errorf("export graph: HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return parseGraph(body)
}

// parseGraph converts the /graphs JSON payload into sorted entities and
// relations. Entries without a name or with a missing endpoint are skipped.
func parseGraph(body []byte) ([]Entity, []Relation, error) {
	var raw struct {
		Nodes []map[string]any `json:"nodes"`
		Edges []map[string]any `json:"edges"`
	}
	if err := json.Unmarshal(body, &raw); err != nil {
		return nil, nil, fmt.Errorf("decode graph: %w", err)
	}

	entities := make([]Entity, 0, len(raw.Nodes))
	for _, node := range raw.Nodes {
		if e, ok := parseEntity(node); ok {
			entities = append(entities, e)
		}
	}
	relations := make([]Relation, 0, len(raw.Edges))
	for _, edge := range raw.Edges {
		if r, ok := parseRelation(edge); ok {
			relations = append(relations, r)
		}
	}

	sort.SliceStable(entities, func(i, j int) bool {
		return entities[i].Name < entities[j].Name
	})
	sort.SliceStable(relations, func(i, j int) bool {
		a, b := relations[i], relations[j]
		if a.Source != b.Source {
			return a.Source < b.Source
		}
		if a.Target != b.Target {
			return a.Target < b.Target
		}
		if a.Keywords != b.Keywords {
			return a.Keywords < b.Keywords
		}
		return a.Description < b.Description
	})
	return entities, relations, nil
}

func parseEntity(node map[string]any) (Entity, bool) {
	props, _ := node["properties"].(map[string]any)
	name := stringField(node, "id")
	if name == "" && props != nil {
		name = stringField(props, "entity_name")
	}
	if name == "" {
		return Entity{}, false
	}
	e := Entity{Name: name}
	if props != nil {
		e.EntityType = stringField(props, "entity_type")
		e.Description = stringField(props, "description")
		e.SourceID = stringField(props, "source_id")
		e.FilePath = stringField(props, "file_path")
		e.StartLine = intField(props, "start_line")
		e.EndLine = intField(props, "end_line")
	}
	return e, true
}

func parseRelation(edge map[string]any) (Relation, bool) {
	props, _ := edge["properties"].(map[string]any)
	// LightRAG swaps top-level source/target lexicographically on read-back,
	// so prefer the original direction stored in properties when present.
	var src, tgt string
	if props != nil {
		src, tgt = stringField(props, "source"), stringField(props, "target")
	}
	if src == "" || tgt == "" {
		src, tgt = stringField(edge, "source"), stringField(edge, "target")
	}
	if src == "" || tgt == "" {
		return Relation{}, false
	}
	r := Relation{Source: src, Target: tgt, Weight: 1.0}
	if props != nil {
		r.Keywords = stringField(props, "keywords")
		r.Description = stringField(props, "description")
		r.SourceID = stringField(props, "source_id")
		r.FilePath = stringField(props, "file_path")
		if w, ok := floatField(props, "weight"); ok && w != 0 {
			r.Weight = w
		}
	}
	return r, true
}

func stringField(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}

func intField(m map[string]any, key string) int {
	switch v := m[key].(type) {
	case float64:
		return int(v)
	case int:
		return v
	case json.Number:
		if n, err := v.Int64(); err == nil {
			return int(n)
		}
	case string:
		n, _ := strconv.Atoi(v)
		return n
	}
	return 0
}

func floatField(m map[string]any, key string) (float64, bool) {
	switch v := m[key].(type) {
	case float64:
		return v, true
	case int:
		return float64(v), true
	case json.Number:
		if f, err := v.Float64(); err == nil {
			return f, true
		}
	}
	return 0, false
}

func entitiesPath(repoDir string) string  { return filepath.Join(repoDir, "graph", "entities.jsonl") }
func relationsPath(repoDir string) string { return filepath.Join(repoDir, "graph", "relations.jsonl") }

// snapshotBytes holds the exact file contents of one snapshot.
type snapshotBytes struct {
	entities  []byte
	relations []byte
	manifest  []byte
}

// buildSnapshot renders all snapshot files in memory with deterministic
// formatting: one compact JSON object per line and an indented manifest.
func buildSnapshot(entities []Entity, relations []Relation, m manifest) (snapshotBytes, error) {
	entityData, err := encodeJSONL(entities)
	if err != nil {
		return snapshotBytes{}, fmt.Errorf("encode entities: %w", err)
	}
	relationData, err := encodeJSONL(relations)
	if err != nil {
		return snapshotBytes{}, fmt.Errorf("encode relations: %w", err)
	}
	manifestData, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return snapshotBytes{}, fmt.Errorf("encode manifest: %w", err)
	}
	return snapshotBytes{
		entities:  entityData,
		relations: relationData,
		manifest:  append(manifestData, '\n'),
	}, nil
}

// encodeJSONL writes one json.Marshal line per item so files are byte-stable
// across runs. An empty slice produces an empty file.
func encodeJSONL[T any](items []T) ([]byte, error) {
	var buf bytes.Buffer
	for _, item := range items {
		line, err := json.Marshal(item)
		if err != nil {
			return nil, err
		}
		buf.Write(line)
		buf.WriteByte('\n')
	}
	return buf.Bytes(), nil
}

func writeSnapshot(repoDir string, snap snapshotBytes) error {
	graphDir := filepath.Join(repoDir, "graph")
	if err := os.MkdirAll(graphDir, 0o755); err != nil {
		return fmt.Errorf("create graph dir: %w", err)
	}
	files := []struct {
		path string
		data []byte
	}{
		{entitiesPath(repoDir), snap.entities},
		{relationsPath(repoDir), snap.relations},
		{filepath.Join(repoDir, "manifest.json"), snap.manifest},
	}
	for _, f := range files {
		if err := os.WriteFile(f.path, f.data, 0o644); err != nil {
			return fmt.Errorf("write %s: %w", f.path, err)
		}
	}
	return nil
}

// fileMatchesLF compares a worktree file with want after normalising CRLF, so
// git's autocrlf checkout conversions do not look like content changes.
func fileMatchesLF(path string, want []byte) bool {
	got, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	got = bytes.ReplaceAll(got, []byte("\r\n"), []byte("\n"))
	return bytes.Equal(got, want)
}

func readManifest(repoDir string) (manifest, bool) {
	data, err := os.ReadFile(filepath.Join(repoDir, "manifest.json"))
	if err != nil {
		return manifest{}, false
	}
	var m manifest
	if err := json.Unmarshal(data, &m); err != nil {
		return manifest{}, false
	}
	return m, true
}

// LastSourceMeta returns the source branch/commit/dirty state recorded in the
// graph snapshot manifest for projectID. ok is false when no snapshot manifest
// exists yet.
func LastSourceMeta(projectID string) (SourceMeta, bool) {
	m, ok := readManifest(RepoDir(projectID))
	if !ok {
		return SourceMeta{}, false
	}
	return SourceMeta{Branch: m.SourceBranch, Commit: m.SourceCommit, Dirty: m.Dirty}, true
}

// sameManifestMeta reports whether two manifests describe the same snapshot,
// ignoring the export timestamp.
func sameManifestMeta(a, b manifest) bool {
	a.ExportedAt, b.ExportedAt = "", ""
	return a == b
}

// readJSONLFile reads and decodes a snapshot file. The second result is false
// when the file does not exist.
func readJSONLFile[T any](path string) ([]T, bool, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, false, nil
		}
		return nil, false, fmt.Errorf("read %s: %w", path, err)
	}
	items, err := decodeJSONL[T](data)
	if err != nil {
		return nil, false, fmt.Errorf("decode %s: %w", path, err)
	}
	return items, true, nil
}

func decodeJSONL[T any](data []byte) ([]T, error) {
	var items []T
	sc := bufio.NewScanner(bytes.NewReader(data))
	// Graph descriptions can be long; allow lines far beyond the 64 KiB default.
	sc.Buffer(make([]byte, 0, 64*1024), 16*1024*1024)
	for sc.Scan() {
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		var item T
		if err := json.Unmarshal(line, &item); err != nil {
			return nil, err
		}
		items = append(items, item)
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	return items, nil
}

// importSnapshot replaces the workspace graph with the given snapshot using
// the workspace proxy. Entities and relations are sent in separate chunks so
// no single request grows too large.
func importSnapshot(client *crud.Config, workspace string, entities []Entity, relations []Relation) error {
	if client == nil {
		return errors.New("nil crud config")
	}
	c := *client
	c.Workspace = workspace
	if err := c.ClearAll(); err != nil {
		return fmt.Errorf("clear workspace: %w", err)
	}
	for start := 0; start < len(entities); start += importChunk {
		end := min(start+importChunk, len(entities))
		items := make([]crud.BatchEntityItem, 0, end-start)
		for _, e := range entities[start:end] {
			items = append(items, crud.BatchEntityItem{
				EntityName: e.Name,
				EntityData: crud.EntityData{
					Description: e.Description,
					EntityType:  e.EntityType,
					SourceID:    e.SourceID,
					FilePath:    e.FilePath,
					StartLine:   e.StartLine,
					EndLine:     e.EndLine,
				},
			})
		}
		if _, err := c.BatchImport(items, nil); err != nil {
			return fmt.Errorf("import entities: %w", err)
		}
	}
	for start := 0; start < len(relations); start += importChunk {
		end := min(start+importChunk, len(relations))
		items := make([]crud.BatchRelationItem, 0, end-start)
		for _, r := range relations[start:end] {
			items = append(items, crud.BatchRelationItem{
				SourceEntity: r.Source,
				TargetEntity: r.Target,
				RelationData: crud.RelationData{
					Description: r.Description,
					Keywords:    r.Keywords,
					Weight:      r.Weight,
					SourceID:    r.SourceID,
					FilePath:    r.FilePath,
				},
			})
		}
		if _, err := c.BatchImport(nil, items); err != nil {
			return fmt.Errorf("import relations: %w", err)
		}
	}
	return nil
}

// runGit runs a git subcommand against repoDir and returns its stdout. Stderr
// is only surfaced when the command fails (git on Windows warns on stderr for
// successful commands too).
func runGit(repoDir string, args ...string) (string, error) {
	cmd := exec.Command("git", append([]string{"-C", repoDir}, args...)...)
	proc.HideWindow(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		return stdout.String(), fmt.Errorf("git %s: %w: %s", strings.Join(args, " "), err, strings.TrimSpace(stderr.String()))
	}
	return stdout.String(), nil
}

// gitOK runs git and only reports whether it exited with status 0.
func gitOK(repoDir string, args ...string) bool {
	cmd := exec.Command("git", append([]string{"-C", repoDir}, args...)...)
	proc.HideWindow(cmd)
	return cmd.Run() == nil
}
