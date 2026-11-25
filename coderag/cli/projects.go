package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"text/tabwriter"
	"time"

	"github.com/coderag/crud"
	"github.com/coderag/projects"
	"github.com/coderag/registry"
	"github.com/urfave/cli/v2"
)

// ── projects subcommand ───────────────────────────────────────────────────

func projectsListCmd(c *cli.Context) error {
	reg := registry.New(registry.DefaultPath())
	focused, _ := reg.Focused()
	items := reg.List()
	w := tabwriter.NewWriter(os.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tNAME\tKIND\tSCANS\tLAST STATUS\tLAST SCAN\tPATH")
	for _, p := range items {
		last := time.Unix(p.LastScanAt, 0).Format("2006-01-02 15:04")
		if p.LastScanAt == 0 {
			last = "-"
		}
		fmt.Fprintf(w, "%s\t%s\t%s\t%d\t%s\t%s\t%s\n",
			p.ID, p.Name, p.Kind, p.ScanCount, p.LastStatus, last, p.Path)
	}
	w.Flush()
	if focused.ID != "" {
		fmt.Printf("\n* focused: %s (%s)\n", focused.Name, focused.ID)
	} else {
		fmt.Println("\n(no focused project; run `coderag projects focus <path|id>`)")
	}
	return nil
}

func projectsFocusCmd(c *cli.Context) error {
	target := strings.TrimSpace(c.Args().First())
	if target == "" {
		return fmt.Errorf("usage: coderag projects focus <path-or-id>")
	}
	reg := registry.New(registry.DefaultPath())

	// Resolve as path (derive id) or as existing id, keeping the project path.
	var id string
	var projPath string
	if existing, ok := reg.Get(target); ok {
		id = existing.ID
		projPath = existing.Path
	} else if proj := findProjectByPath(reg, target); proj.ID != "" {
		id = proj.ID
		projPath = proj.Path
	} else {
		// Treat as path: derive id and use the supplied target as the path.
		id = registry.NewID(target)
		projPath = target
	}

	// Resolve workspace (also sets focus in the registry).
	ws, err := resolveWorkspace(c, projPath)
	if err != nil {
		return err
	}

	// Read back the freshly persisted state (resolveWorkspace opens its own
	// registry instance, so a separate handle is needed to see the override).
	mirrorReg := registry.New(registry.DefaultPath())

	// Best-effort mirror push to the server project registry.
	base := c.String("url")
	if base == "" {
		base = os.Getenv("LIGHTRAG_URL")
	}
	if base != "" {
		pc := projects.New(base)
		defer pc.Close()
		saved, _ := mirrorReg.Get(id)
		if err := pc.Push(saved, true); err != nil {
			fmt.Printf("Warning: could not sync project to server: %v\n", err)
		}
	}

	// Switch the active graph workspace to match the focused project.
	if projPath != "" {
		cc := crud.NewConfig()
		if base != "" {
			cc.BaseURL = base
		}
		if err := cc.SetWorkspace(ws); err != nil {
			fmt.Printf("Warning: could not switch graph workspace to '%s': %v\n", ws, err)
		} else if !quietMode {
			fmt.Printf("graph workspace: %s\n", ws)
		}
	}

	proj, _ := mirrorReg.Get(id)
	fmt.Printf("focused: %s (%s)\n", proj.Name, proj.ID)
	return nil
}

func projectsForgetCmd(c *cli.Context) error {
	target := strings.TrimSpace(c.Args().First())
	if target == "" {
		return fmt.Errorf("usage: coderag projects forget <path-or-id>")
	}
	reg := registry.New(registry.DefaultPath())
	var id string
	if proj, ok := reg.Get(target); ok {
		id = proj.ID
	} else if proj := findProjectByPath(reg, target); proj.ID != "" {
		id = proj.ID
	} else {
		id = registry.NewID(target)
	}
	if err := reg.Forget(id); err != nil {
		return err
	}
	fmt.Printf("forgot project %s\n", id)
	return nil
}

func findProjectByPath(reg *registry.Registry, path string) registry.Project {
	abs, _ := filepath.Abs(path)
	want := registry.NewID(abs)
	p, ok := reg.Get(want)
	if ok {
		return p
	}
	return registry.Project{}
}
