package watcher

import (
	"crypto/md5"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/coderag/crud"
	"github.com/coderag/graphvcs"
	"github.com/coderag/pipeline"
	"github.com/coderag/proc"
	"github.com/coderag/registry"
	"github.com/coderag/router"
	"github.com/coderag/status"
	"github.com/fsnotify/fsnotify"
)

type Config struct {
	InputDir       string
	DebounceSecs   float64
	MaxWorkers     int
	LightRAGConfig *crud.Config
	UseGit         bool
	// IsPaused lets the owner drop incoming events during a branch switch
	// (the owner performs a full refresh after the checkout settles).
	IsPaused func() bool
	// OnSynced is called after a graph update has been applied so the owner
	// can persist a graph snapshot/commit.
	OnSynced func()
}

type Event struct {
	Path       string
	ChangeType string
	Results    []pipeline.AnalyserResult
}

type Debouncer struct {
	debounce time.Duration
	lock     sync.Mutex
	timers   map[string]*time.Timer
}

func NewDebouncer(seconds float64) *Debouncer {
	return &Debouncer{
		debounce: time.Duration(float64(time.Second) * seconds),
		timers:   make(map[string]*time.Timer),
	}
}

func (d *Debouncer) Schedule(path string, fn func()) {
	d.lock.Lock()
	defer d.lock.Unlock()
	if t, ok := d.timers[path]; ok {
		t.Stop()
	}
	d.timers[path] = time.AfterFunc(d.debounce, func() {
		d.lock.Lock()
		delete(d.timers, path)
		d.lock.Unlock()
		fn()
	})
}

type Watcher struct {
	config       *Config
	watcher      *fsnotify.Watcher
	debouncer    *Debouncer
	workQueue    chan Event
	stopEvent    chan struct{}
	fileHashes   map[string]string
	hashLock     sync.RWMutex
	wg           sync.WaitGroup
	solutionLock sync.Mutex
	solutions    map[string]chan struct{}
	// zigMu guards zigTimers, which coalesces rapid .zig file events into one
	// serialized project refresh per Zig project directory.
	zigMu     sync.Mutex
	zigTimers map[string]*time.Timer
}

func NewWatcher(cfg *Config) (*Watcher, error) {
	if cfg.MaxWorkers <= 0 {
		cfg.MaxWorkers = 4
	}
	if cfg.DebounceSecs <= 0 {
		cfg.DebounceSecs = 0.5
	}
	if os.Getenv("USE_GIT_WATCHER") == "false" || os.Getenv("USE_GIT_WATCHER") == "0" {
		cfg.UseGit = false
	}
	return &Watcher{
		config:     cfg,
		debouncer:  NewDebouncer(cfg.DebounceSecs),
		workQueue:  make(chan Event, 1000),
		stopEvent:  make(chan struct{}),
		fileHashes: make(map[string]string),
		solutions:  make(map[string]chan struct{}),
		zigTimers:  make(map[string]*time.Timer),
	}, nil
}

func (w *Watcher) Start() error {
	log.Printf("Watcher: performing initial full scan of %s", w.config.InputDir)
	if err := w.initialSync(); err != nil {
		log.Printf("Initial sync warning: %v", err)
	}

	if w.config.UseGit {
		log.Printf("Watcher: using git-based change detection")
		go w.gitWatcher()
	} else {
		watcher, err := fsnotify.NewWatcher()
		if err != nil {
			return fmt.Errorf("new watcher: %w", err)
		}
		w.watcher = watcher

		root := filepath.Clean(w.config.InputDir)
		if err := filepath.WalkDir(root, func(path string, d os.DirEntry, walkErr error) error {
			if walkErr != nil {
				return nil
			}
			if !d.IsDir() {
				return nil
			}
			// Prune cache/VCS/dependency directories, but never the root itself.
			if path != root && skipWatchDir(d.Name()) {
				return filepath.SkipDir
			}
			return w.watcher.Add(path)
		}); err != nil {
			return fmt.Errorf("walk input dir: %w", err)
		}

		go w.readEvents()
		go w.periodicResync()
	}

	log.Printf("Watcher: starting %d workers", w.config.MaxWorkers)
	for i := 0; i < w.config.MaxWorkers; i++ {
		w.wg.Add(1)
		go w.worker()
	}

	log.Printf("Watcher: monitoring %s", w.config.InputDir)
	return nil
}

func (w *Watcher) initialSync() error {
	files, err := w.collectSupportedFiles()
	if err != nil {
		return fmt.Errorf("collect files: %w", err)
	}

	log.Printf("Initial sync: found %d supported files", len(files))

	// Build hash map for all files (needed for future change detection)
	for _, filePath := range files {
		hash, err := fileHash(filePath)
		if err != nil {
			continue
		}
		w.hashLock.Lock()
		w.fileHashes[filePath] = hash
		w.hashLock.Unlock()
	}

	// Working-tree changes (uncommitted edits, staged changes, untracked files).
	changedFiles, gitErr := w.getGitChangedFiles(files)
	if gitErr != nil {
		log.Printf("Initial sync: git diff unavailable, processing all files: %v", gitErr)
		changedFiles = files
	}
	deletedFiles := w.getGitDeletedFiles()

	// Working-tree git diff is blind to commits made while the watcher was
	// off: a clean checkout whose HEAD moved still has a stale graph. Compare
	// HEAD with the commit recorded in the graph snapshot manifest, and fall
	// back to processing every supported file if no snapshot manifest exists.
	lastCommit, lastDirty, hasSnapshot := w.lastSnapshotMeta()
	headCommit := currentGitCommit(w.config.InputDir)
	if headCommit != "" {
		currentDirty := gitWorkingTreeDirty(w.config.InputDir)
		headMoved := hasSnapshot && lastCommit != "" && !strings.EqualFold(lastCommit, headCommit)
		revertedClean := hasSnapshot && lastCommit != "" && strings.EqualFold(lastCommit, headCommit) && lastDirty && !currentDirty
		switch {
		case headMoved:
			log.Printf("Initial sync: graph snapshot is at %s but HEAD is %s; processing all supported files",
				shortHash(lastCommit), shortHash(headCommit))
			changedFiles = files
			deletedFiles = append(deletedFiles, w.getGitCommittedDeletedFiles(lastCommit, headCommit)...)
		case revertedClean:
			log.Printf("Initial sync: graph snapshot was built from dirty files but the tree is now clean; processing all supported files")
			changedFiles = files
		case !hasSnapshot && gitErr == nil && len(changedFiles) == 0 && len(deletedFiles) == 0:
			log.Printf("Initial sync: no graph snapshot commit recorded; processing all supported files to verify the index")
			changedFiles = files
		}
	}

	// Dedupe deleted paths (working-tree deletions and committed deletions can overlap).
	deletedFiles = dedupePaths(deletedFiles)

	// Handle deleted files: clean up + cascade to affected files
	if len(deletedFiles) > 0 {
		log.Printf("Initial sync: %d file(s) deleted since last commit", len(deletedFiles))
		for _, delPath := range deletedFiles {
			w.queueDeletionWithCascade(delPath)
		}
	}

	if len(changedFiles) == 0 {
		log.Printf("Initial sync: no changed files detected, skipping processing")
		return nil
	}

	log.Printf("Initial sync: %d file(s) to process", len(changedFiles))
	status.Default.Stage("watch", "initial sync: %d changed file(s)", len(changedFiles))

	solutions := w.groupFilesBySolution(changedFiles)
	log.Printf("Initial sync: found %d solution(s) with changes", len(solutions))

	for sln, slnFiles := range solutions {
		results, err := w.analyseSolution(sln)
		if err != nil {
			log.Printf("Initial sync: analyser failed for %s: %v", sln, err)
			continue
		}

		for _, filePath := range slnFiles {
			w.workQueue <- Event{
				Path:       filePath,
				ChangeType: "modified",
				Results:    results,
			}
		}
	}

	// Non-C# files (Zig/Python) do not belong to a .sln solution, so enqueue
	// them directly to trigger their own analyser pipelines. Zig files are
	// coalesced per project into a single serialized project refresh.
	for _, filePath := range changedFiles {
		ext := strings.ToLower(filepath.Ext(filePath))
		if ext == ".cs" {
			continue
		}
		if ext == ".zig" {
			w.scheduleZigProjectRefresh(findZigProjectRootForFile(filePath))
			continue
		}
		w.workQueue <- Event{
			Path:       filePath,
			ChangeType: "modified",
		}
	}

	log.Printf("Initial sync: enqueued %d changed file(s) for processing", len(changedFiles))
	return nil
}

// gitOutput runs a git subcommand in dir and returns its stdout.
func gitOutput(dir string, args ...string) ([]byte, error) {
	cmd := exec.Command("git", args...)
	proc.HideWindow(cmd)
	cmd.Dir = dir
	return cmd.Output()
}

// addGitPaths adds the newline-separated relative paths from git output to set,
// resolved against dir.
func addGitPaths(set map[string]bool, dir string, output []byte) {
	for _, line := range strings.Split(strings.TrimSpace(string(output)), "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		fullPath := filepath.Join(dir, line)
		set[filepath.Clean(fullPath)] = true
	}
}

// lastSnapshotMeta reads the source commit/dirty state recorded in the graph
// snapshot manifest for the watched project (graphvcs keyed by project path id).
func (w *Watcher) lastSnapshotMeta() (commit string, dirty bool, ok bool) {
	abs, err := filepath.Abs(w.config.InputDir)
	if err != nil {
		abs = w.config.InputDir
	}
	meta, ok := graphvcs.LastSourceMeta(registry.NewID(abs))
	if !ok {
		return "", false, false
	}
	return strings.TrimSpace(meta.Commit), meta.Dirty, true
}

// currentGitCommit returns HEAD for dir, or "" when dir is not a git repo.
func currentGitCommit(dir string) string {
	out, err := gitOutput(dir, "rev-parse", "HEAD")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(out))
}

// gitWorkingTreeDirty reports whether git status has tracked or untracked
// changes (matching how graph snapshots record SourceMeta.Dirty).
func gitWorkingTreeDirty(dir string) bool {
	out, err := gitOutput(dir, "status", "--porcelain")
	if err != nil {
		return false
	}
	return strings.TrimSpace(string(out)) != ""
}

func shortHash(h string) string {
	if len(h) > 7 {
		return h[:7]
	}
	return h
}

func dedupePaths(paths []string) []string {
	seen := make(map[string]bool, len(paths))
	var out []string
	for _, p := range paths {
		clean := filepath.Clean(p)
		if clean == "" || seen[clean] {
			continue
		}
		seen[clean] = true
		out = append(out, clean)
	}
	return out
}

// getGitCommittedDeletedFiles lists supported files deleted in commits between
// oldCommit and the current HEAD (parent repo and nested submodules).
func (w *Watcher) getGitCommittedDeletedFiles(oldCommit, newCommit string) []string {
	var deleted []string
	collectRange := func(dir, oldRev, newRev string) {
		out, err := gitOutput(dir, "diff", "--diff-filter=D", "--name-only", oldRev+".."+newRev)
		if err != nil {
			return
		}
		for _, line := range strings.Split(strings.TrimSpace(string(out)), "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			full := filepath.Clean(filepath.Join(dir, line))
			if router.IsSupported(full) {
				deleted = append(deleted, full)
			}
		}
	}
	collectRange(w.config.InputDir, oldCommit, newCommit)

	for _, sub := range collectSubmoduleDirs(w.config.InputDir) {
		rel, err := filepath.Rel(w.config.InputDir, sub)
		if err != nil {
			continue
		}
		// The old submodule commit is the gitlink stored in oldCommit.
		out, err := gitOutput(w.config.InputDir, "rev-parse", oldCommit+":"+filepath.ToSlash(rel))
		if err != nil {
			continue
		}
		if oldSub := strings.TrimSpace(string(out)); oldSub != "" {
			collectRange(sub, oldSub, "HEAD")
		}
	}
	return deleted
}

// collectSubmoduleDirs finds nested git repositories (submodules) under root.
// The parent repo's git diff reports a submodule only as a directory entry, so
// changes inside it must be queried per submodule.
func collectSubmoduleDirs(root string) []string {
	var subs []string
	cleanRoot := filepath.Clean(root)
	_ = filepath.WalkDir(cleanRoot, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		if !d.IsDir() {
			return nil
		}
		if path != cleanRoot && skipWatchDir(d.Name()) {
			return filepath.SkipDir
		}
		if path == cleanRoot {
			return nil
		}
		// A submodule has a ".git" entry (directory for standalone clones,
		// file pointing at the superproject for real submodules).
		if _, statErr := os.Stat(filepath.Join(path, ".git")); statErr == nil {
			subs = append(subs, path)
			return filepath.SkipDir
		}
		return nil
	})
	return subs
}

func (w *Watcher) getGitChangedFiles(files []string) ([]string, error) {
	if _, err := gitOutput(w.config.InputDir, "rev-parse", "HEAD"); err != nil {
		return nil, fmt.Errorf("no git history")
	}

	diffSet := make(map[string]bool)
	output, err := gitOutput(w.config.InputDir, "diff", "--name-only", "HEAD")
	if err != nil {
		return nil, fmt.Errorf("git diff: %w", err)
	}
	addGitPaths(diffSet, w.config.InputDir, output)

	// Also check staged changes
	if out, err := gitOutput(w.config.InputDir, "diff", "--cached", "--name-only"); err == nil {
		addGitPaths(diffSet, w.config.InputDir, out)
	}

	// Untracked files (e.g. newly added Zig sources) are not in git diff
	if out, err := gitOutput(w.config.InputDir, "ls-files", "--others", "--exclude-standard"); err == nil {
		addGitPaths(diffSet, w.config.InputDir, out)
	}

	// Submodules: query each nested repo with the same checks
	for _, sub := range collectSubmoduleDirs(w.config.InputDir) {
		if out, err := gitOutput(sub, "diff", "--name-only", "HEAD"); err == nil {
			addGitPaths(diffSet, sub, out)
		}
		if out, err := gitOutput(sub, "diff", "--cached", "--name-only"); err == nil {
			addGitPaths(diffSet, sub, out)
		}
		if out, err := gitOutput(sub, "ls-files", "--others", "--exclude-standard"); err == nil {
			addGitPaths(diffSet, sub, out)
		}
	}

	var result []string
	for _, filePath := range files {
		cleanPath := filepath.Clean(filePath)
		if diffSet[cleanPath] {
			result = append(result, cleanPath)
		}
	}
	return result, nil
}

func (w *Watcher) getGitDeletedFiles() []string {
	if _, err := gitOutput(w.config.InputDir, "rev-parse", "HEAD"); err != nil {
		return nil
	}

	output, err := gitOutput(w.config.InputDir, "diff", "--name-only", "HEAD")
	if err != nil {
		return nil
	}

	var deleted []string
	collectDeleted := func(dir string, out []byte) {
		for _, line := range strings.Split(strings.TrimSpace(string(out)), "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			fullPath := filepath.Join(dir, line)
			cleanPath := filepath.Clean(fullPath)
			if _, statErr := os.Stat(cleanPath); os.IsNotExist(statErr) {
				if router.IsSupported(cleanPath) {
					deleted = append(deleted, cleanPath)
				}
			}
		}
	}
	collectDeleted(w.config.InputDir, output)

	// Deleted files inside submodules are not listed in the parent diff
	for _, sub := range collectSubmoduleDirs(w.config.InputDir) {
		if out, err := gitOutput(sub, "diff", "--name-only", "HEAD"); err == nil {
			collectDeleted(sub, out)
		}
	}
	return deleted
}

func (w *Watcher) queueDeletionWithCascade(delPath string) {
	w.hashLock.Lock()
	delete(w.fileHashes, delPath)
	w.hashLock.Unlock()

	// A deleted .zig file can leave dangling references or stale entities in
	// sibling files; schedule a project refresh so the scoped diff re-syncs
	// the whole project (the deleted file's entities are removed by the diff).
	if strings.ToLower(filepath.Ext(delPath)) == ".zig" {
		w.scheduleZigProjectRefresh(findZigProjectRootForFile(delPath))
	}

	// Find entities that belonged to the deleted file
	names, err := w.config.LightRAGConfig.GetEntitiesByFilePath(delPath)
	if err != nil {
		log.Printf("Cascade: failed to get entities for %s: %v", delPath, err)
	} else if len(names) > 0 {
		log.Printf("Cascade: %s defined %d entities, checking for affected files", delPath, len(names))
		affected, affErr := w.findAffectedFiles(names, delPath)
		if affErr == nil && len(affected) > 0 {
			log.Printf("Cascade: %d file(s) reference deleted entities, queuing for re-scan", len(affected))
			for _, affPath := range affected {
				// Schedule re-scan of affected file — will trigger analyser for its solution
				sln := findSolution(affPath)
				if sln != "" {
					results, resErr := w.analyseSolution(sln)
					if resErr != nil {
						log.Printf("Cascade: analyser failed for %s: %v", affPath, resErr)
						continue
					}
					w.workQueue <- Event{
						Path:       affPath,
						ChangeType: "modified",
						Results:    results,
					}
				}
			}
		}
	}

	// Queue the deletion itself
	w.workQueue <- Event{Path: delPath, ChangeType: "deleted"}
}

func (w *Watcher) findAffectedFiles(entityNames []string, excludePath string) ([]string, error) {
	relations, err := w.config.LightRAGConfig.GetAllRelations()
	if err != nil {
		return nil, fmt.Errorf("get all relations: %w", err)
	}

	// Build entity_name -> file_path map from all entities (fallback when relation's
	// source_id/file_path is wrong or empty — e.g. relations stored before the parser fix)
	entityMap := make(map[string]string)
	if nodes, err := w.config.LightRAGConfig.GetAllEntities(); err == nil {
		for _, node := range nodes {
			if props, ok := node["properties"].(map[string]any); ok {
				name, _ := props["entity_name"].(string)
				fp, _ := props["file_path"].(string)
				if name != "" && fp != "" {
					entityMap[name] = fp
				}
			}
		}
	}

	return findAffectedFilesFromData(relations, entityMap, entityNames, excludePath), nil
}

// findAffectedFilesFromData is the pure-logic core of cascade detection.
// It processes relation edges and entity map to find files (other than excludePath)
// that reference deleted entity names.
func findAffectedFilesFromData(relations []crud.RelationEdge, entityMap map[string]string, entityNames []string, excludePath string) []string {
	entitySet := make(map[string]bool, len(entityNames))
	for _, name := range entityNames {
		entitySet[name] = true
	}

	affectedSet := make(map[string]bool)
	for _, rel := range relations {
		if !entitySet[rel.Source] && !entitySet[rel.Target] {
			continue
		}

		// Try relation's own source_id/file_path first (correct since parser fix)
		if rel.SourceID != "" && rel.SourceID != excludePath {
			affectedSet[rel.SourceID] = true
		}
		if rel.FilePath != "" && rel.FilePath != excludePath {
			affectedSet[rel.FilePath] = true
		}

		// Entity-based fallback: find the surviving entity's file_path
		survivor := ""
		if entitySet[rel.Source] {
			survivor = rel.Target
		} else {
			survivor = rel.Source
		}
		if fp, ok := entityMap[survivor]; ok && fp != excludePath {
			affectedSet[fp] = true
		}
	}

	var result []string
	for fp := range affectedSet {
		result = append(result, fp)
	}
	return result
}

func (w *Watcher) groupFilesBySolution(files []string) map[string][]string {
	solutions := make(map[string][]string)
	for _, filePath := range files {
		sln := findSolution(filePath)
		if sln == "" {
			continue
		}
		solutions[sln] = append(solutions[sln], filePath)
	}
	return solutions
}

func (w *Watcher) analyseSolution(sln string) ([]pipeline.AnalyserResult, error) {
	w.solutionLock.Lock()

	if ch, exists := w.solutions[sln]; exists {
		w.solutionLock.Unlock()
		log.Printf("Waiting for another worker to finish analysing %s", sln)
		<-ch
		log.Printf("Another worker finished analysing %s", sln)
		return nil, fmt.Errorf("solution already being analysed")
	}

	w.solutions[sln] = make(chan struct{})
	w.solutionLock.Unlock()

	var results []pipeline.AnalyserResult
	var err error

	defer func() {
		w.solutionLock.Lock()
		close(w.solutions[sln])
		delete(w.solutions, sln)
		w.solutionLock.Unlock()
	}()

	results, err = pipeline.RunCSharpAnalyser(sln, "")
	if err != nil {
		return nil, err
	}

	return results, nil
}

// skipWatchDir reports directories that never contain source the graph should
// index (VCS metadata, Zig caches/installed packages, JS deps, tool scratch).
func skipWatchDir(name string) bool {
	// Hidden directories (.git, .ai, .godot, .venv, .zig-cache, .coderag, ...)
	// are tooling/VCS/cache state, never project sources for the graph.
	if strings.HasPrefix(name, ".") {
		return true
	}
	switch name {
	case "zig-pkg", "zig-out", "node_modules", "archive", "archives", "obj", "bin", "venv", "__pycache__":
		return true
	}
	return false
}

func (w *Watcher) collectSupportedFiles() ([]string, error) {
	var files []string
	root := filepath.Clean(w.config.InputDir)
	err := filepath.WalkDir(root, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		if d.IsDir() {
			// Never prune the root itself, even if it happens to have a skipped name.
			if path != root && skipWatchDir(d.Name()) {
				return filepath.SkipDir
			}
			return nil
		}
		if !d.Type().IsRegular() {
			return nil
		}
		if router.IsSupported(path) {
			files = append(files, path)
		}
		return nil
	})
	return files, err
}

func findSolution(filePath string) string {
	dir := filepath.Dir(filePath)
	for i := 0; i < 10; i++ {
		matches, _ := filepath.Glob(filepath.Join(dir, "*.sln"))
		if len(matches) > 0 {
			return matches[0]
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	return ""
}

func (w *Watcher) gitWatcher() {
	ticker := time.NewTicker(30 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-w.stopEvent:
			return
		case <-ticker.C:
			w.checkGitChanges()
		}
	}
}

func (w *Watcher) checkGitChanges() {
	cmd := exec.Command("git", "diff", "--name-only", "HEAD")
	proc.HideWindow(cmd)
	cmd.Dir = w.config.InputDir
	output, err := cmd.Output()
	if err != nil {
		return
	}
	changedFiles := strings.Split(strings.TrimSpace(string(output)), "\n")
	for _, file := range changedFiles {
		file = strings.TrimSpace(file)
		if file == "" {
			continue
		}
		fullPath := filepath.Join(w.config.InputDir, file)
		cleanPath := filepath.Clean(fullPath)
		inputDir := filepath.Clean(w.config.InputDir)
		if !strings.HasPrefix(cleanPath, inputDir) {
			continue
		}
		if _, err := os.Stat(cleanPath); os.IsNotExist(err) {
			w.queueDeletionWithCascade(cleanPath)
			continue
		}
		if !router.IsSupported(cleanPath) {
			continue
		}
		w.hashLock.RLock()
		prevHash := w.fileHashes[cleanPath]
		w.hashLock.RUnlock()
		newHash, err := fileHash(cleanPath)
		if err != nil {
			continue
		}
		if prevHash != "" && newHash == prevHash {
			continue
		}
		w.hashLock.Lock()
		w.fileHashes[cleanPath] = newHash
		w.hashLock.Unlock()
		changeType := "modified"
		if prevHash == "" {
			changeType = "created"
		}
		w.workQueue <- Event{Path: cleanPath, ChangeType: changeType}
	}
	cmd = exec.Command("git", "diff", "--cached", "--name-only")
	proc.HideWindow(cmd)
	cmd.Dir = w.config.InputDir
	output, err = cmd.Output()
	if err != nil {
		return
	}
	stagedFiles := strings.Split(strings.TrimSpace(string(output)), "\n")
	for _, file := range stagedFiles {
		file = strings.TrimSpace(file)
		if file == "" {
			continue
		}
		fullPath := filepath.Join(w.config.InputDir, file)
		cleanPath := filepath.Clean(fullPath)
		inputDir := filepath.Clean(w.config.InputDir)
		if !strings.HasPrefix(cleanPath, inputDir) {
			continue
		}
		if !router.IsSupported(cleanPath) {
			continue
		}
		w.hashLock.RLock()
		prevHash := w.fileHashes[cleanPath]
		w.hashLock.RUnlock()
		newHash, err := fileHash(cleanPath)
		if err != nil {
			continue
		}
		if prevHash != "" && newHash == prevHash {
			continue
		}
		w.hashLock.Lock()
		w.fileHashes[cleanPath] = newHash
		w.hashLock.Unlock()
		changeType := "modified"
		if prevHash == "" {
			changeType = "created"
		}
		w.workQueue <- Event{Path: cleanPath, ChangeType: changeType}
	}
}

func (w *Watcher) readEvents() {
	for {
		select {
		case <-w.stopEvent:
			return
		case event := <-w.watcher.Events:
			if event.Has(fsnotify.Create) || event.Has(fsnotify.Write) || event.Has(fsnotify.Remove) || event.Has(fsnotify.Rename) {
				w.handleEvent(event)
			}
		case err := <-w.watcher.Errors:
			if err != nil {
				log.Printf("Watcher error: %v", err)
			}
		}
	}
}

// periodicResync is a belt-and-braces fallback for fsnotify: every 15 s it
// re-hashes the supported files so a missed event can never leave the graph
// stale. New/changed Zig files schedule a per-project refresh, other changed
// files enqueue created/modified events, vanished files run the deletion
// cascade. Skipped while paused (branch switch in progress).
func (w *Watcher) periodicResync() {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-w.stopEvent:
			return
		case <-ticker.C:
			w.resyncFilesystem()
		}
	}
}

func (w *Watcher) resyncFilesystem() {
	if w.config.IsPaused != nil && w.config.IsPaused() {
		return
	}
	files, err := w.collectSupportedFiles()
	if err != nil {
		return
	}
	current := make(map[string]bool, len(files))
	for _, f := range files {
		current[f] = true
		hash, err := fileHash(f)
		if err != nil {
			continue
		}
		w.hashLock.RLock()
		prev := w.fileHashes[f]
		w.hashLock.RUnlock()
		if prev == hash {
			continue
		}
		w.hashLock.Lock()
		w.fileHashes[f] = hash
		w.hashLock.Unlock()
		if strings.EqualFold(filepath.Ext(f), ".zig") {
			w.scheduleZigProjectRefresh(findZigProjectRootForFile(f))
			continue
		}
		changeType := "modified"
		if prev == "" {
			changeType = "created"
		}
		select {
		case w.workQueue <- Event{Path: f, ChangeType: changeType}:
		case <-w.stopEvent:
			return
		}
	}
	// Detect deletions (hash entries that disappeared from disk).
	w.hashLock.Lock()
	var gone []string
	for p := range w.fileHashes {
		if !current[p] {
			gone = append(gone, p)
			delete(w.fileHashes, p)
		}
	}
	w.hashLock.Unlock()
	for _, p := range gone {
		w.queueDeletionWithCascade(p)
	}
}

// findZigProjectRootForFile walks up from a .zig file to the nearest dir
// containing build.zig (falls back to the file's dir).
func findZigProjectRootForFile(filePath string) string {
	dir := filepath.Dir(filePath)
	for i := 0; i < 10; i++ {
		if _, err := os.Stat(filepath.Join(dir, "build.zig")); err == nil {
			return dir
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	return filepath.Dir(filePath)
}

// scheduleZigProjectRefresh debounces Zig file events per project directory
// and enqueues a single zig-refresh event that re-analyses the whole project.
func (w *Watcher) scheduleZigProjectRefresh(projectDir string) {
	w.zigMu.Lock()
	if t, ok := w.zigTimers[projectDir]; ok {
		t.Stop()
	}
	w.zigTimers[projectDir] = time.AfterFunc(800*time.Millisecond, func() {
		w.zigMu.Lock()
		delete(w.zigTimers, projectDir)
		w.zigMu.Unlock()
		select {
		case w.workQueue <- Event{Path: projectDir, ChangeType: "zig-refresh"}:
		case <-w.stopEvent:
		}
	})
	w.zigMu.Unlock()
}

func (w *Watcher) handleEvent(event fsnotify.Event) {
	path := filepath.Clean(event.Name)

	// Directory events: watch newly created directories so files inside them are
	// observed, and never queue directory paths as files.
	info, statErr := os.Stat(path)
	if statErr == nil && info.IsDir() {
		if event.Has(fsnotify.Create) && w.watcher != nil && !skipWatchDir(filepath.Base(path)) {
			if err := w.watcher.Add(path); err != nil {
				log.Printf("Watcher: failed to add directory %s: %v", path, err)
			}
		}
		return
	}

	if !router.IsSupported(path) {
		return
	}

	if event.Has(fsnotify.Remove) || event.Has(fsnotify.Rename) {
		w.queueDeletionWithCascade(path)
		return
	}
	if event.Has(fsnotify.Create) || event.Has(fsnotify.Write) {
		w.debouncer.Schedule(path, func() {
			w.hashLock.RLock()
			prevHash := w.fileHashes[path]
			w.hashLock.RUnlock()
			newHash, err := fileHash(path)
			if err != nil {
				return
			}
			if prevHash != "" && newHash == prevHash {
				return
			}
			w.hashLock.Lock()
			w.fileHashes[path] = newHash
			w.hashLock.Unlock()
			changeType := "created"
			if prevHash != "" {
				changeType = "modified"
			}
			if strings.ToLower(filepath.Ext(path)) == ".zig" {
				w.scheduleZigProjectRefresh(findZigProjectRootForFile(path))
				return
			}
			w.workQueue <- Event{Path: path, ChangeType: changeType}
		})
	}
}

func (w *Watcher) worker() {
	defer w.wg.Done()
	for {
		select {
		case <-w.stopEvent:
			return
		case ev, ok := <-w.workQueue:
			if !ok {
				return
			}
			w.processEvent(ev)
		}
	}
}

func (w *Watcher) processEvent(ev Event) {
	if w.config.IsPaused != nil && w.config.IsPaused() {
		log.Printf("Watcher: paused; skipping event %s (%s)", ev.Path, ev.ChangeType)
		return
	}
	if ev.ChangeType == "initial" {
		log.Printf("Initial sync processing: %s", ev.Path)
	} else {
		log.Printf("Processing %s: %s", ev.ChangeType, ev.Path)
	}
	status.Default.Detail("debounce", ev.Path, "processing %s change", ev.ChangeType)
	status.Default.Stage("scan", "updating %s (%s)", ev.Path, ev.ChangeType)
	if ev.ChangeType == "zig-refresh" {
		status.Default.Stage("scan", "refreshing Zig project %s", ev.Path)
		if err := pipeline.RefreshZigProject(ev.Path, w.config.LightRAGConfig); err != nil {
			log.Printf("Pipeline failed for %s: %v", ev.Path, err)
			status.Default.Error("scan", "pipeline failed for %s: %v", ev.Path, err)
			return
		}
		if w.config.OnSynced != nil {
			w.config.OnSynced()
		}
		status.Default.Done("Zig project refreshed")
		return
	}
	if ev.ChangeType == "deleted" {
		status.Default.Stage("crud", "removing entities of deleted file")
		// Do NOT call DeleteDocument here: its DELETE /documents {"file_source": ...}
		// payload makes LightRAG drop every document and the whole graph in the
		// workspace. Code graphs have no prose documents anyway, so deletion is
		// handled by the cascaded zig-refresh (see scheduleZigProjectRefresh) and
		// by removing the deleted file's entities below.
		if err := w.config.LightRAGConfig.DeleteEntitiesByFilePath(ev.Path); err != nil {
			log.Printf("Delete entities by filepath failed: %v", err)
		}
		if w.config.OnSynced != nil {
			w.config.OnSynced()
		}
		status.Default.Done("index updated after deletion")
		return
	}
	if ev.ChangeType == "modified" {
		if err := pipeline.RunEventWithChangeType(ev.Path, w.config.LightRAGConfig, ev.Results, ev.ChangeType); err != nil {
			log.Printf("Pipeline failed for %s: %v", ev.Path, err)
			status.Default.Error("scan", "pipeline failed for %s: %v", ev.Path, err)
			return
		}
		if w.config.OnSynced != nil {
			w.config.OnSynced()
		}
		status.Default.Done("index updated: %s", ev.Path)
		return
	}
	if err := pipeline.RunEvent(ev.Path, w.config.LightRAGConfig, ev.Results); err != nil {
		log.Printf("Pipeline failed for %s: %v", ev.Path, err)
		status.Default.Error("scan", "pipeline failed for %s: %v", ev.Path, err)
		return
	}
	if w.config.OnSynced != nil {
		w.config.OnSynced()
	}
	status.Default.Done("index updated: %s", ev.Path)
}

func (w *Watcher) Stop() {
	close(w.stopEvent)
	if w.watcher != nil {
		w.watcher.Close()
	}
	close(w.workQueue)
	w.wg.Wait()
	log.Printf("Watcher: stopped")
}

func fileHash(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", md5.Sum(data)), nil
}
