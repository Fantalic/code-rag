package main

import (
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/coderag/settings"
	"github.com/urfave/cli/v2"
)

// logsCmd streams log output from background processes.
// Offset polling reads from the tracked position each tick,
// allowing us to follow a file without platform-specific `tail`.
func logsCmd(c *cli.Context) error {
	// Detect --no-follow from raw os.Args so it works regardless of whether the
	// flag appears before or after the positional target argument.
	noFollow := false
	for _, arg := range os.Args {
		if arg == "--no-follow" {
			noFollow = true
			break
		}
	}
	target := ""
	for _, arg := range c.Args().Slice() {
		if arg == "--no-follow" {
			continue
		}
		if target == "" {
			target = arg
		}
	}
	if target != "start" {
		return fmt.Errorf("unknown log target %q; only 'start' is supported", target)
	}

	path := settings.PathStartLog()
	if _, err := os.Stat(path); err != nil {
		return fmt.Errorf("no background start log found; run coderag start first")
	}

	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()

	buf := make([]byte, 4096)
	offset := int64(0)

	// Print all existing contents.
	for {
		n, err := f.ReadAt(buf, offset)
		if n > 0 {
			if _, werr := os.Stdout.Write(buf[:n]); werr != nil {
				return werr
			}
			offset += int64(n)
		}
		if err != nil {
			break
		}
	}

	if noFollow {
		return nil
	}

	// Set up signal notification and polling ticker.
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()

	for {
		select {
		case <-sigCh:
			return nil
		case <-ticker.C:
			info, err := f.Stat()
			if err != nil {
				return err
			}
			if info.Size() < offset {
				offset = 0
			}
			for {
				n, err := f.ReadAt(buf, offset)
				if n > 0 {
					if _, werr := os.Stdout.Write(buf[:n]); werr != nil {
						return werr
					}
					offset += int64(n)
				}
				if err != nil {
					break
				}
			}
		}
	}
}
