// Package demo talks to the demo-target /admin (lab target, no authentication).
package demo

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// ErrInvalidLayout indicates a layout other than v1/v2.
var ErrInvalidLayout = errors.New("layout inválido (use v1 ou v2)")

// Client is the demo-target client.
type Client struct {
	base string
	http interface {
		Do(*http.Request) (*http.Response, error)
	}
}

// New creates the client; timeout applies to each request.
func New(baseURL string, timeout time.Duration) *Client {
	return &Client{base: strings.TrimRight(baseURL, "/"), http: &http.Client{Timeout: timeout}}
}

// SwitchLayout does POST /admin/layout {"version": v} and returns the active layout.
func (c *Client) SwitchLayout(ctx context.Context, version string) (string, error) {
	if version != "v1" && version != "v2" {
		return "", fmt.Errorf("%w: %q", ErrInvalidLayout, version)
	}
	body, err := json.Marshal(map[string]string{"version": version})
	if err != nil {
		return "", err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/admin/layout", bytes.NewReader(body))
	if err != nil {
		return "", fmt.Errorf("montando requisição: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return "", fmt.Errorf("demo-target inacessível em %s: %w", c.base, err)
	}
	defer func() { _ = resp.Body.Close() }()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("demo-target respondeu %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var out struct {
		Version string `json:"version"`
	}
	if err := json.Unmarshal(raw, &out); err != nil || out.Version == "" {
		return "", fmt.Errorf("resposta inesperada do demo-target: %q", string(raw))
	}
	return out.Version, nil
}
