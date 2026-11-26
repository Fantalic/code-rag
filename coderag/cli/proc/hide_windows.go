//go:build windows

package proc

import (
	"os/exec"
	"syscall"
)

// HideWindow prevents Windows from creating a visible console for a child process.
func HideWindow(cmd *exec.Cmd) {
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	// STARTF_USESHOWWINDOW hides the console even when the process is detached.
	cmd.SysProcAttr.HideWindow = true
	// CREATE_NO_WINDOW removes the console entirely for non-detached children.
	// Windows ignores this flag when DETACHED_PROCESS or CREATE_NEW_CONSOLE is set.
	if cmd.SysProcAttr.CreationFlags&(0x00000008|0x00000010) == 0 {
		cmd.SysProcAttr.CreationFlags |= 0x08000000
	}
}
