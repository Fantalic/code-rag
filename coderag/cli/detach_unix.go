//go:build !windows

package main

import (
	"os/exec"
	"syscall"
)

// configureDetach creates a new session leader on Unix/POSIX systems
// so the child process detaches from the parent's terminal.
func configureDetach(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
}
