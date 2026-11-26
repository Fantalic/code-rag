//go:build !windows

package proc

import "os/exec"

// HideWindow has no effect on platforms without Windows console windows.
func HideWindow(cmd *exec.Cmd) {}
