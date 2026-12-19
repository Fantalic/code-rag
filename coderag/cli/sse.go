package main

import (
	"bufio"
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
)

func runSSEBridge(ctx context.Context, workspace string) error {
	req, err := http.NewRequestWithContext(ctx, "GET", "http://127.0.0.1:9622/sse", nil)
	if err != nil {
		return fmt.Errorf("SSE request: %w", err)
	}
	req.Header.Set("Accept", "text/event-stream")
	if workspace != "" {
		req.Header.Set("X-Coderag-Workspace", workspace)
	}

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return fmt.Errorf("SSE connect: %w", err)
	}
	defer resp.Body.Close()

	bodyReader := bufio.NewReader(resp.Body)

	endpointLine, err := bodyReader.ReadString('\n')
	if err != nil {
		return fmt.Errorf("read SSE endpoint line: %w", err)
	}
	endpointLine = strings.TrimSpace(endpointLine)

	if !strings.HasPrefix(endpointLine, "event: endpoint") {
		return fmt.Errorf("expected SSE event: endpoint, got: %s", endpointLine)
	}

	dataLine, err := bodyReader.ReadString('\n')
	if err != nil {
		return fmt.Errorf("read SSE data line: %w", err)
	}
	dataLine = strings.TrimSpace(dataLine)
	if !strings.HasPrefix(dataLine, "data: ") {
		return fmt.Errorf("expected SSE data line, got: %s", dataLine)
	}

	messageURL := strings.TrimPrefix(dataLine, "data: ")
	sessionID := extractSessionID(messageURL)
	if sessionID == "" {
		return fmt.Errorf("could not extract session_id from: %s", messageURL)
	}

	log.Printf("SSE session established: %s", sessionID)

	errCh := make(chan error, 2)

	// A closed stdio pipe must end the bridge so the client can restart it.
	go func() {
		stdin := bufio.NewReader(os.Stdin)
		for {
			line, err := stdin.ReadString('\n')
			if err != nil {
				errCh <- fmt.Errorf("stdin closed: %w", err)
				return
			}
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}

			postURL := fmt.Sprintf("http://127.0.0.1:9622/messages/?session_id=%s", sessionID)
			postReq, err := http.NewRequestWithContext(ctx, "POST", postURL, strings.NewReader(line))
			if err != nil {
				errCh <- fmt.Errorf("POST request: %w", err)
				return
			}
			postReq.Header.Set("Content-Type", "application/json")
			// The Python MCP server reads the workspace from each tool-call
			// request; without this header every session shares LightRAG's
			// currently active global workspace.
			if workspace != "" {
				postReq.Header.Set("X-Coderag-Workspace", workspace)
			}

			postResp, err := http.DefaultClient.Do(postReq)
			if err != nil {
				errCh <- fmt.Errorf("POST: %w", err)
				return
			}
			postResp.Body.Close()
		}
	}()

	go func() {
		for {
			line, err := bodyReader.ReadString('\n')
			if err != nil {
				errCh <- fmt.Errorf("SSE read closed: %w", err)
				return
			}
			line = strings.TrimSpace(line)

			if strings.HasPrefix(line, "data: ") {
				data := strings.TrimPrefix(line, "data: ")
				if _, err := fmt.Fprintln(os.Stdout, data); err != nil {
					errCh <- fmt.Errorf("stdout write: %w", err)
					return
				}
				_ = os.Stdout.Sync()
			}
		}
	}()

	return <-errCh
}

func extractSessionID(messageURL string) string {
	idx := strings.Index(messageURL, "session_id=")
	if idx < 0 {
		return ""
	}
	val := messageURL[idx+len("session_id="):]
	if amp := strings.Index(val, "&"); amp >= 0 {
		val = val[:amp]
	}
	return val
}
