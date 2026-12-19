package pipeline

import (
	"encoding/json"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/coderag/crud"
	"github.com/coderag/diff"
	"github.com/coderag/filter"
	"github.com/coderag/parser"
	"github.com/coderag/proc"
	"github.com/coderag/status"
)

// --- Zig pipeline -------------------------------------------------
//
// runZigPipeline is the Zig equivalent of runCSharpPipeline. Zig has
// no .sln/.csproj equivalent — the "project" is just a directory
// containing .zig files. We walk upward from the changed file looking
// for a build.zig (treated as the project root) and feed the
// directory to the analyser.

// zigProjectLocks serialises analyser+apply work per Zig project directory
// (watcher workers and scans can otherwise run concurrent full-project
// analyses that clobber each other's temp output and entity diffs).
var zigProjectLocks sync.Map // map[string]*sync.Mutex

// lockZigProject acquires the per-project mutex and returns a func that
// unlocks it. Keys are made absolute so relative path variants serialise.
func lockZigProject(projectDir string) func() {
	key, err := filepath.Abs(projectDir)
	if err != nil {
		key = filepath.Clean(projectDir)
	}
	actual, _ := zigProjectLocks.LoadOrStore(key, &sync.Mutex{})
	mu := actual.(*sync.Mutex)
	mu.Lock()
	return mu.Unlock
}

// runZigPipelineWithResultsImpl holds the analyser-run and apply logic shared
// by the Zig pipeline entry points. Callers must already hold the project lock
// (lockZigProject) so concurrent runs for the same project cannot overlap.
func runZigPipelineWithResultsImpl(filePath string, client *crud.Config, results []AnalyserResult) error {
	projectDir := findZigProjectDir(filePath)
	if projectDir == "" {
		return fmt.Errorf("no Zig project root found for %s", filePath)
	}

	// Callers such as the new-file watcher pass no pre-computed results.
	// Run the analyser here so a newly created Zig file is indexed instead
	// of failing with "no analyser results".
	if len(results) == 0 {
		var err error
		results, err = RunZigAnalyser(projectDir, "")
		if err != nil {
			return fmt.Errorf("Zig analyser failed: %w", err)
		}
		if len(results) == 0 {
			return fmt.Errorf("Zig analyser produced no output for %s", projectDir)
		}
	}

	return applyZigResults(filePath, client, results)
}

func runZigPipeline(filePath string, client *crud.Config, results []AnalyserResult) error {
	projectDir := findZigProjectDir(filePath)
	if projectDir == "" {
		return fmt.Errorf("no Zig project root found for %s", filePath)
	}
	defer lockZigProject(projectDir)()

	return runZigPipelineWithResultsImpl(filePath, client, results)
}

func runZigPipelineWithResults(filePath string, client *crud.Config, results []AnalyserResult) error {
	projectDir := findZigProjectDir(filePath)
	if projectDir == "" {
		return fmt.Errorf("no Zig project root found for %s", filePath)
	}
	defer lockZigProject(projectDir)()

	return runZigPipelineWithResultsImpl(filePath, client, results)
}

func runZigPipelineModified(filePath string, client *crud.Config, results []AnalyserResult) error {
	projectDir := findZigProjectDir(filePath)
	if projectDir == "" {
		return fmt.Errorf("no Zig project root found for %s", filePath)
	}
	defer lockZigProject(projectDir)()

	log.Printf("Modified Zig file detected: %s, refreshing entities", filePath)

	// No DeleteEntitiesByFilePath pre-clear here: the full-project analyser
	// output plus the scoped diff in applyZigResultsCounted already
	// creates/updates/deletes correctly for the project, and deleting by file
	// beforehand races with other refreshes and loses entities.
	return runZigPipelineWithResultsImpl(filePath, client, results)
}

// applyZigResults pushes the analyser output into the LightRAG graph
// using the same entity/relation diff flow as the C# path. The scoped
// diff creates/updates/deletes entities for the project; no per-file
// pre-clear is needed.
func applyZigResults(filePath string, client *crud.Config, results []AnalyserResult) error {
	// Scope the diff to the Zig project that owns this file. Without this,
	// a multi-project workspace would diff against every other project's
	// entities and delete them.
	scopeDir := findZigProjectDir(filePath)
	if scopeDir == "" {
		scopeDir = filepath.Dir(filePath)
	}
	_, _, _, _, _, _, err := applyZigResultsCounted(filePath, scopeDir, client, results)
	return err
}

// ApplyZigScanResults is the full-project scan variant used by
// `coderag scan`. The diff catches any entities missing from the
// new result set as ActionDelete, so no per-file pre-clear is needed.
func ApplyZigScanResults(client *crud.Config, projectDir string, results []AnalyserResult) error {
	defer lockZigProject(projectDir)()
	// projectDir is the scan root: a single project dir for a normal scan,
	// or the workspace inputDir for a multi-root scan. Either way it is the
	// scope of what this scan is allowed to delete.
	_, _, _, _, _, _, err := applyZigResultsCounted(projectDir, projectDir, client, results)
	return err
}

// RefreshZigProject re-analyses one whole Zig project and applies the scoped
// diff to the graph. Used by the watcher when one or more files in the project
// changed.
func RefreshZigProject(projectDir string, client *crud.Config) error {
	defer lockZigProject(projectDir)()
	results, err := RunZigAnalyser(projectDir, "")
	if err != nil {
		return fmt.Errorf("Zig analyser failed: %w", err)
	}
	if len(results) == 0 {
		return fmt.Errorf("Zig analyser produced no output for %s", projectDir)
	}
	// Watcher refreshes are scoped to one project; keep the workspace-level
	// COVERAGE entities written by `coderag scan` instead of letting each
	// refresh add a generic COVERAGE:. node. Strip COVERAGE rows here.
	for i := range results {
		lines := strings.Split(results[i].Content, "\n")
		kept := lines[:0]
		for _, line := range lines {
			if strings.HasPrefix(line, "COVERAGE|") {
				continue
			}
			kept = append(kept, line)
		}
		results[i].Content = strings.Join(kept, "\n")
	}
	_, _, _, _, _, _, err = applyZigResultsCounted(projectDir, projectDir, client, results)
	return err
}

// applyZigResultsCounted is the shared body for both the per-file
// watcher path and the full-project scan path. scopeDir bounds the
// diff: only existing entities/relations whose path is inside scopeDir
// are compared against the new results, so sibling projects in the same
// workspace graph are left untouched. Returns the entity and relation
// create/update/delete counts.
func applyZigResultsCounted(filePath, scopeDir string, client *crud.Config, results []AnalyserResult) (createdEntities, updatedEntities, deletedEntities, createdRels, updatedRels, deletedRels int, err error) {
	applyCSharpResultsMu.Lock()
	defer applyCSharpResultsMu.Unlock()

	log.Printf("APPLY ZIG RESULTS: processing %d results for %s", len(results), filePath)
	parserResults := make([]struct {
		Filename string
		Content  string
	}, len(results))
	for i, r := range results {
		parserResults[i] = struct {
			Filename string
			Content  string
		}{r.Filename, r.Content}
	}

	entities, relations := parser.ParseZigOutput(parserResults)

	log.Printf("Zig analyser extracted %d entities, %d relations from %s",
		len(entities), len(relations), filePath)

	currentEntities, getErr := client.GetAllEntities()
	if getErr != nil {
		currentEntities = []map[string]any{}
	}

	oldEntityMap := entitySliceToMap(currentEntities)
	// Pull existing CHANGELOG entities out before scoping/diffing: the new
	// analyser output never contains them (they are synthetic records we
	// write ourselves), so diffing them would mark every changelog as
	// deleted. We update them in place instead (see changelog block below).
	oldChangelogs := make(map[string]map[string]any)
	for name, props := range oldEntityMap {
		if strings.EqualFold(getString(props, "entity_type"), "CHANGELOG") {
			oldChangelogs[name] = props
			delete(oldEntityMap, name)
		}
	}
	// Drop entities outside scopeDir before diffing: they belong to other
	// projects in the same workspace graph and must not be seen as deleted
	// just because this analyser run did not emit them.
	for name, props := range oldEntityMap {
		if !pathWithinScope(getString(props, "file_path"), scopeDir) {
			delete(oldEntityMap, name)
		}
	}
	newEntityMap := parserEntitiesToMap(entities)

	entityActions := diff.DiffEntities(oldEntityMap, newEntityMap)

	var entityBatch []crud.BatchEntityItem

	for _, action := range entityActions {
		switch action.Kind {
		case diff.ActionDelete:
			if _, delErr := client.DeleteEntity(action.EntityName); delErr != nil {
				log.Printf("ERROR deleting entity %q: %v", action.EntityName, delErr)
			} else {
				deletedEntities++
			}
		case diff.ActionCreate:
			data := filter.FilterEntityData(action.Data)
			entityBatch = append(entityBatch, crud.BatchEntityItem{
				EntityName: action.EntityName,
				EntityData: crud.EntityData{
					Description: filter.FilterDescription(getString(data, "description")),
					EntityType:  getString(data, "entity_type", "UNKNOWN"),
					SourceID:    getString(data, "source_id", filePath),
					FilePath:    getString(data, "file_path", filePath),
					StartLine:   getInt(data, "start_line"),
					EndLine:     getInt(data, "end_line"),
				},
			})
		case diff.ActionUpdate:
			data := filter.FilterEntityData(action.Data)
			if _, updErr := client.UpdateEntity(action.EntityName, data); updErr != nil {
				log.Printf("ERROR updating entity %q: %v", action.EntityName, updErr)
			} else {
				updatedEntities++
			}
		}
	}

	// Write one CHANGELOG entity per file that actually saw symbol changes.
	// These are what the MCP what_changed tool reads; without them scans
	// and watcher refreshes leave what_changed empty. All entries share the
	// same timestamp so a single apply reports as one point in time.
	changelogEntries := collectChangelogEntries(filePath, entityActions, oldEntityMap)
	changedAt := time.Now().Unix()
	newChangelogs := 0
	for i := range changelogEntries {
		entry := changelogEntries[i]
		entry.ChangedAt = changedAt
		descJSON, marshalErr := entry.description()
		if marshalErr != nil {
			log.Printf("ERROR marshaling changelog for %q: %v", entry.File, marshalErr)
			continue
		}
		name := "CHANGELOG:" + filepath.ToSlash(entry.File)
		if _, exists := oldChangelogs[name]; exists {
			data := map[string]any{
				"description": descJSON,
				"entity_type": "CHANGELOG",
				"source_id":   filepath.Base(entry.File),
				"file_path":   entry.File,
			}
			if _, updErr := client.UpdateEntity(name, data); updErr != nil {
				log.Printf("ERROR updating changelog %q: %v", name, updErr)
			}
		} else {
			entityBatch = append(entityBatch, crud.BatchEntityItem{
				EntityName: name,
				EntityData: crud.EntityData{
					Description: descJSON,
					EntityType:  "CHANGELOG",
					SourceID:    filepath.Base(entry.File),
					FilePath:    entry.File,
				},
			})
			newChangelogs++
		}
	}

	// Relations in the graph only carry the sidecar source_id (e.g.
	// "src__renderer.zig.txt"), not a full file_path. Collect the source_ids
	// owned by in-scope entities so their relations stay in scope while
	// relations from other Zig projects remain untouched.
	scopeSourceIDs := make(map[string]bool)
	for _, props := range oldEntityMap {
		if sid := getString(props, "source_id"); sid != "" {
			scopeSourceIDs[sid] = true
		}
	}

	oldRelMap := loadCurrentRelations(client)
	// Same scope guard for relations. Keep an edge when its path fields or
	// its sidecar source_id belong to this project scope.
	for key, rel := range oldRelMap {
		sid := getString(rel, "source_id")
		if pathWithinScope(getString(rel, "file_path"), scopeDir) ||
			pathWithinScope(sid, scopeDir) ||
			scopeSourceIDs[sid] {
			continue
		}
		delete(oldRelMap, key)
	}
	newRelMap := parserRelationsToMap(relations)
	relActions := diff.DiffRelations(oldRelMap, newRelMap)

	var relBatch []crud.BatchRelationItem

	for _, action := range relActions {
		switch action.Kind {
		case diff.ActionDelete:
			if _, delErr := client.DeleteRelation(action.Source, action.Target); delErr != nil {
				log.Printf("ERROR deleting relation %q -> %q: %v", action.Source, action.Target, delErr)
			} else {
				deletedRels++
			}
		case diff.ActionCreate:
			key := dedupKey{src: action.Source, tgt: action.Target, kw: action.Keywords}
			if _, loaded := relationDedup.LoadOrStore(key, true); loaded {
				log.Printf("RELATION SKIP (dedup): %s -> %s kw=%q", action.Source, action.Target, action.Keywords)
				continue
			}

			data := filter.FilterRelationData(action.Data)
			relBatch = append(relBatch, crud.BatchRelationItem{
				SourceEntity: action.Source,
				TargetEntity: action.Target,
				RelationData: crud.RelationData{
					Description: filter.FilterDescription(getString(data, "description")),
					Keywords:    getString(data, "keywords"),
					Weight:      getFloat(data, "weight", 1.0),
					SourceID:    getString(data, "source_id", filePath),
					FilePath:    getString(data, "file_path", filePath),
				},
			})
		case diff.ActionUpdate:
			data := filter.FilterRelationData(action.Data)
			if _, updErr := client.UpdateRelation(action.Source, action.Target, data); updErr != nil {
				log.Printf("ERROR updating relation %q -> %q: %v", action.Source, action.Target, updErr)
			} else {
				updatedRels++
				log.Printf("RELATION UPDATE OK: %s -> %s", action.Source, action.Target)
			}
		}
	}

	if len(entityBatch) > 0 || len(relBatch) > 0 {
		result, batchErr := client.BatchImport(entityBatch, relBatch)
		if batchErr == nil {
			if data, ok := result["data"].(map[string]any); ok {
				if c, ok := data["entities_created"].(float64); ok {
					createdEntities += int(c)
				}
				if c, ok := data["relations_created"].(float64); ok {
					createdRels += int(c)
				}
			}
		} else {
			log.Printf("ERROR batch import: %v", batchErr)
			err = batchErr
			return
		}
	}
	// Keep the created-entity count to real symbols; changelog rows were
	// piggybacked on the batch only to reuse the same import call.
	createdEntities -= newChangelogs

	log.Printf("Zig entities (local): created=%d, updated=%d, deleted=%d", createdEntities, updatedEntities, deletedEntities)
	log.Printf("Zig relations (local): created=%d, updated=%d, deleted=%d", createdRels, updatedRels, deletedRels)

	status.Default.Counts("crud", map[string]int{
		"files":             len(results),
		"entities_created":  createdEntities,
		"entities_updated":  updatedEntities,
		"entities_deleted":  deletedEntities,
		"relations_created": createdRels,
		"relations_updated": updatedRels,
		"relations_deleted": deletedRels,
	})
	status.Default.Detail("done", filePath,
		"Zig graph updated: %d entities (+%d/-%d/~%d), %d relations (+%d/-%d/~%d)",
		len(entities), createdEntities, deletedEntities, updatedEntities,
		len(relations), createdRels, deletedRels, updatedRels)

	return
}

// changelogMetadataTypes lists entity types that are not real symbols and
// must not show up in what_changed (e.g. EXPORTS carries the sidecar mtime
// and churns on every run). Compared case-insensitively.
var changelogMetadataTypes = map[string]bool{
	"EXPORTS":   true,
	"COVERAGE":  true,
	"IMPORT":    true,
	"CHANGELOG": true,
	"NOTE":      true,
	"USING":     true,
}

// changelogEntry is the per-file payload stored in a CHANGELOG entity's
// description JSON. Empty lists are initialised (not nil) so they always
// marshal as [] rather than null.
type changelogEntry struct {
	File      string   `json:"file"`
	ChangedAt int64    `json:"changed_at"`
	Added     []string `json:"added"`
	Removed   []string `json:"removed"`
	Updated   []string `json:"updated"`
}

// description renders the entry as the JSON string stored in the CHANGELOG
// entity description.
func (e changelogEntry) description() (string, error) {
	b, err := json.Marshal(e)
	if err != nil {
		return "", err
	}
	return string(b), nil
}

// collectChangelogEntries groups real symbol diff actions by file path.
// Metadata entity types (EXPORTS, COVERAGE, ...) are ignored, files with
// no symbol changes are omitted, and each name list is sorted so the JSON
// is stable across runs. ChangedAt is left zero for the caller to stamp.
func collectChangelogEntries(filePath string, actions []*diff.EntityAction, oldEntities map[string]map[string]any) []changelogEntry {
	byFile := make(map[string]*changelogEntry)
	entryFor := func(file string) *changelogEntry {
		e, ok := byFile[file]
		if !ok {
			e = &changelogEntry{
				File:    file,
				Added:   []string{},
				Removed: []string{},
				Updated: []string{},
			}
			byFile[file] = e
		}
		return e
	}

	for _, action := range actions {
		switch action.Kind {
		case diff.ActionCreate, diff.ActionUpdate:
			entityType := strings.ToUpper(getString(action.Data, "entity_type"))
			if changelogMetadataTypes[entityType] {
				continue
			}
			file := getString(action.Data, "file_path")
			if file == "" {
				file = filePath
			}
			entry := entryFor(file)
			if action.Kind == diff.ActionCreate {
				entry.Added = append(entry.Added, action.EntityName)
			} else {
				entry.Updated = append(entry.Updated, action.EntityName)
			}
		case diff.ActionDelete:
			oldProps := oldEntities[action.EntityName]
			entityType := strings.ToUpper(getString(oldProps, "entity_type"))
			if changelogMetadataTypes[entityType] {
				continue
			}
			file := getString(oldProps, "file_path")
			if file == "" {
				file = filePath
			}
			entry := entryFor(file)
			entry.Removed = append(entry.Removed, action.EntityName)
		}
	}

	// Stable output order: files sorted by path, names sorted inside each list.
	files := make([]string, 0, len(byFile))
	for file := range byFile {
		files = append(files, file)
	}
	sort.Strings(files)

	entries := make([]changelogEntry, 0, len(files))
	for _, file := range files {
		e := byFile[file]
		sort.Strings(e.Added)
		sort.Strings(e.Removed)
		sort.Strings(e.Updated)
		entries = append(entries, *e)
	}
	return entries
}

// pathWithinScope reports whether path lies inside the project/workspace
// scope directory. Both sides are made absolute so relative/forward-vs-
// backslash path variants compare correctly.
func pathWithinScope(path, scope string) bool {
	if path == "" || scope == "" {
		return false
	}
	absPath, err1 := filepath.Abs(path)
	absScope, err2 := filepath.Abs(scope)
	if err1 != nil || err2 != nil {
		return false
	}
	rel, err := filepath.Rel(absScope, absPath)
	if err != nil {
		return false
	}
	// rel == "." means path is the scope dir itself; otherwise the path
	// must descend into scope (rel starting with ".." means a sibling or
	// parent directory, e.g. ../zig2 must not count as inside zig).
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

// RunZigAnalyser shells out to zig_analyser.exe with the project dir.
// Output is read from the temp directory the analyser writes into.
// Honours ZIG_ANALYSER_PATH for non-canonical installs.
func RunZigAnalyser(projectDir string, outputDir string) ([]AnalyserResult, error) {
	analyserExe := os.Getenv("ZIG_ANALYSER_PATH")
	if analyserExe == "" {
		analyserExe = findZigAnalyser()
	}
	if analyserExe == "" {
		return nil, fmt.Errorf("zig_analyser not found; build it with 'cd coderag/cli/analysers/zig && go build -o zig_analyser.exe ./cmd/zig_analyser/' or set ZIG_ANALYSER_PATH")
	}

	if outputDir == "" {
		outputDir = filepath.Join(projectDir, ".coderag", "zig_analyser_tmp")
		if err := os.MkdirAll(outputDir, 0755); err != nil {
			return nil, fmt.Errorf("create temp dir: %w", err)
		}
		defer os.RemoveAll(outputDir)
	} else {
		if err := os.MkdirAll(outputDir, 0755); err != nil {
			return nil, fmt.Errorf("create output dir: %w", err)
		}
		entries, _ := os.ReadDir(outputDir)
		for _, entry := range entries {
			if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".txt") {
				continue
			}
			_ = os.Remove(filepath.Join(outputDir, entry.Name()))
		}
	}

	cmd := exec.Command(analyserExe, "scan", "--dir", projectDir, "--output", outputDir)
	proc.HideWindow(cmd)
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr

	log.Printf("Running Zig analyser on %s -> %s", projectDir, outputDir)
	status.Default.Stage("analyse", "running Zig analyser")
	if err := cmd.Run(); err != nil {
		status.Default.Error("analyse", "Zig analyser failed: %v", err)
		return nil, fmt.Errorf("run analyser: %w", err)
	}

	entries, err := os.ReadDir(outputDir)
	if err != nil {
		return nil, fmt.Errorf("read output dir: %w", err)
	}

	var results []AnalyserResult
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".txt") {
			continue
		}
		if entry.Name() == "_index.txt" {
			continue
		}
		content, err := os.ReadFile(filepath.Join(outputDir, entry.Name()))
		if err != nil {
			continue
		}
		results = append(results, AnalyserResult{entry.Name(), string(content)})
	}

	log.Printf("Zig analyser produced %d output files", len(results))
	status.Default.Counts("analyse", map[string]int{"files": len(results)})
	return results, nil
}

// findZigAnalyser locates zig_analyser.exe by probing the same
// well-known locations as findCSharpAnalyser (env var, repo-relative,
// executable-relative).
func findZigAnalyser() string {
	find := func(c string) string {
		if c == "" {
			return ""
		}
		abs, err := filepath.Abs(c)
		if err != nil {
			return ""
		}
		if _, err := os.Stat(abs); err == nil {
			return abs
		}
		return ""
	}

	names := func(dir string) []string {
		return []string{
			filepath.Join(dir, "zig_analyser.exe"),
			filepath.Join(dir, "zig_analyser"),
		}
	}

	for _, p := range []string{
		"coderag/cli/analysers/zig/zig_analyser.exe",
		"coderag/cli/analysers/zig/zig_analyser",
		"./coderag/cli/analysers/zig/zig_analyser.exe",
		"./coderag/cli/analysers/zig/zig_analyser",
		"../coderag/cli/analysers/zig/zig_analyser.exe",
		"../coderag/cli/analysers/zig/zig_analyser",
	} {
		if f := find(p); f != "" {
			return f
		}
	}

	if exe, err := os.Executable(); err == nil {
		exeDir := filepath.Dir(exe)
		for _, dir := range []string{
			filepath.Join(exeDir, "analysers", "zig"),
			filepath.Join(exeDir, "coderag", "cli", "analysers", "zig"),
		} {
			for _, c := range names(dir) {
				if f := find(c); f != "" {
					return f
				}
			}
		}
	}

	if repo := repoRoot(); repo != "" {
		for _, c := range names(filepath.Join(repo, "coderag", "cli", "analysers", "zig")) {
			if f := find(c); f != "" {
				return f
			}
		}
	}

	return ""
}

// findZigProjectDir walks up from a .zig file looking for a build.zig
// marker. Falls back to the file's containing directory when nothing
// is found (the analyser will still walk it).
func findZigProjectDir(filePath string) string {
	dir := filepath.Dir(filePath)
	for i := 0; i < 10; i++ {
		matches, _ := filepath.Glob(filepath.Join(dir, "build.zig"))
		if len(matches) > 0 {
			return dir
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	// No build.zig — use the file's directory as the project root.
	return filepath.Dir(filePath)
}
