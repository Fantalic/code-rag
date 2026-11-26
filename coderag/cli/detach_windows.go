//go:build windows

package main

import (
	"os/exec"
	"syscall"

	"github.com/coderag/proc"
)

// configureDetach detaches the child from the parent console and hides its window.
func configureDetach(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x00000008} // DETACHED_PROCESS
	proc.HideWindow(cmd)
}
