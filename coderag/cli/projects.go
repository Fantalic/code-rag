package main

import (
	"fmt"
	"os"
	"path/filepath"
	"text/tabwriter"
	"time"

	"github.com/coderag/registry"
	"github.com/urfave/cli/v2"
)

// ── projects subcommand ───────────────────────────────────────────────────

func projectsListCmd(c *cli.Context) error {
	reg := registry.New(registry.DefaultPath())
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
	return nil
}

func projectsFocusCmd(c *cli.Context) error {
	return fmt.Errorf("projects focus is no longer supported; select the workspace per session with set_workspace")
}

func projectsForgetCmd(c *cli.Context) error {
	return fmt.Errorf("projects forget is no longer supported; the CLI no longer tracks a focused project")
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
