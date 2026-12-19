package pipeline

import (
	"path/filepath"
	"testing"
	"time"
)

func TestLockZigProjectSerializesPerProject(t *testing.T) {
	root := t.TempDir()
	projA := filepath.Join(root, "projA")
	projB := filepath.Join(root, "projB")

	unlockA := lockZigProject(projA)
	released := false
	defer func() {
		if !released {
			unlockA()
		}
	}()

	// Same project via a different path spelling must block until released.
	acquired := make(chan struct{})
	go func() {
		variant := filepath.Join(projA, "sub", "..")
		unlock := lockZigProject(variant)
		close(acquired)
		unlock()
	}()

	select {
	case <-acquired:
		t.Fatal("second lock for same project acquired before first released")
	case <-time.After(50 * time.Millisecond):
	}

	// A different project must not be blocked by projA's lock.
	unlockB := lockZigProject(projB)
	unlockB()

	unlockA()
	released = true

	select {
	case <-acquired:
	case <-time.After(2 * time.Second):
		t.Fatal("blocked goroutine did not acquire lock after release")
	}
}
