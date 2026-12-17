// Package api is the typed HTTP client for the selfheal API (POST /jobs, GET /jobs/{id}, events, and metrics).
//
// All calls take a context, have a per-attempt timeout, and retry 5xx/429/network errors with exponential
// backoff + jitter (honoring Retry-After). The API key only travels in the x-api-key header and never appears in errors.
package api

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/selfheal/contracts"
)

// API is the interface used by the commands and the TUI (eases mocking).
type API interface {
	CreateJob(ctx context.Context, req contracts.JobRequest) (job *contracts.JobRecord, replay bool, err error)
	GetJob(ctx context.Context, id string) (*contracts.JobRecord, error)
	ListEvents(ctx context.Context, id, after string, limit int) (*EventsPage, error)
	Metrics(ctx context.Context) (*MetricsSummary, error)
}

// Doer is the subset of *http.Client in use (to inject fakes).
type Doer interface {
	Do(*http.Request) (*http.Response, error)
}

const maxBody = 4 << 20 // 4 MiB

// Client implements API over HTTP.
type Client struct {
	base      *url.URL
	key       string
	http      Doer
	timeout   time.Duration
	retries   int
	baseDelay time.Duration
	maxDelay  time.Duration
	sleep     func(context.Context, time.Duration) error
	jitter    func() float64
	userAgent string
}

// Option configures the Client.
type Option func(*Client)

// WithHTTPClient replaces the transport.
func WithHTTPClient(d Doer) Option { return func(c *Client) { c.http = d } }

// WithTimeout sets the timeout of EACH attempt.
func WithTimeout(d time.Duration) Option { return func(c *Client) { c.timeout = d } }

// WithRetry sets the number of retries (beyond the 1st attempt) and the base/cap delay of the backoff.
func WithRetry(retries int, base, maxDelay time.Duration) Option {
	return func(c *Client) { c.retries, c.baseDelay, c.maxDelay = retries, base, maxDelay }
}

// WithSleep replaces the wait between attempts (tests).
func WithSleep(f func(context.Context, time.Duration) error) Option {
	return func(c *Client) { c.sleep = f }
}

// WithJitter replaces the jitter source in [0,1) (tests).
func WithJitter(f func() float64) Option { return func(c *Client) { c.jitter = f } }

// WithUserAgent sets the User-Agent.
func WithUserAgent(ua string) Option { return func(c *Client) { c.userAgent = ua } }

// New creates the client. baseURL must be http(s)://host[:port][/prefix].
func New(baseURL, apiKey string, opts ...Option) (*Client, error) {
	u, err := url.Parse(strings.TrimRight(baseURL, "/"))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, fmt.Errorf("URL da API inválida: %q", baseURL)
	}
	c := &Client{
		base: u, key: apiKey, http: &http.Client{}, timeout: 15 * time.Second,
		retries: 3, baseDelay: 300 * time.Millisecond, maxDelay: 5 * time.Second,
		sleep: sleepCtx, jitter: rand.Float64, userAgent: "selfheal-cli",
	}
	for _, opt := range opts {
		opt(c)
	}
	return c, nil
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

// CreateJob does POST /jobs. replay=true when the API recognized the idempotency_key (200 instead of 202).
func (c *Client) CreateJob(ctx context.Context, req contracts.JobRequest) (*contracts.JobRecord, bool, error) {
	var job contracts.JobRecord
	h, err := c.do(ctx, http.MethodPost, "/jobs", nil, req, &job)
	if err != nil {
		return nil, false, err
	}
	return &job, h.Get("x-idempotent-replay") == "true", nil
}

// GetJob does GET /jobs/{id}.
func (c *Client) GetJob(ctx context.Context, id string) (*contracts.JobRecord, error) {
	var job contracts.JobRecord
	if _, err := c.do(ctx, http.MethodGet, "/jobs/"+url.PathEscape(id), nil, nil, &job); err != nil {
		return nil, err
	}
	return &job, nil
}

// ListEvents does GET /jobs/{id}/events?after=&limit=.
func (c *Client) ListEvents(ctx context.Context, id, after string, limit int) (*EventsPage, error) {
	q := url.Values{}
	if after != "" {
		q.Set("after", after)
	}
	if limit > 0 {
		q.Set("limit", strconv.Itoa(limit))
	}
	var page EventsPage
	if _, err := c.do(ctx, http.MethodGet, "/jobs/"+url.PathEscape(id)+"/events", q, nil, &page); err != nil {
		return nil, err
	}
	return &page, nil
}

// Metrics does GET /metrics/summary.
func (c *Client) Metrics(ctx context.Context) (*MetricsSummary, error) {
	var m MetricsSummary
	if _, err := c.do(ctx, http.MethodGet, "/metrics/summary", nil, nil, &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func (c *Client) do(ctx context.Context, method, path string, query url.Values, body, out any) (http.Header, error) {
	var payload []byte
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("serializando requisição: %w", err)
		}
		payload = b
	}
	target := *c.base
	target.Path = strings.TrimRight(c.base.Path, "/") + path
	target.RawQuery = query.Encode()

	var lastErr error
	for attempt := 0; attempt <= c.retries; attempt++ {
		if attempt > 0 {
			if err := c.sleep(ctx, c.backoff(attempt, lastErr)); err != nil {
				return nil, fmt.Errorf("%w (última falha: %w)", err, lastErr)
			}
		}
		header, err := c.once(ctx, method, target.String(), payload, out)
		if err == nil {
			return header, nil
		}
		lastErr = err
		if ctx.Err() != nil || !retryable(err) {
			return nil, err
		}
	}
	return nil, fmt.Errorf("após %d tentativas: %w", c.retries+1, lastErr)
}

func (c *Client) once(ctx context.Context, method, target string, payload []byte, out any) (http.Header, error) {
	attemptCtx, cancel := context.WithTimeout(ctx, c.timeout)
	defer cancel()
	var reader io.Reader
	if payload != nil {
		reader = bytes.NewReader(payload)
	}
	req, err := http.NewRequestWithContext(attemptCtx, method, target, reader)
	if err != nil {
		return nil, fmt.Errorf("montando requisição: %w", err)
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", c.userAgent)
	req.Header.Set("x-api-key", c.key)
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("falha de rede: %w", scrub(err, c.key))
	}
	defer func() { _ = resp.Body.Close() }()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxBody))
	if err != nil {
		return nil, fmt.Errorf("lendo resposta: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return nil, parseError(resp, raw)
	}
	if out != nil {
		if err := json.Unmarshal(raw, out); err != nil {
			return nil, fmt.Errorf("%w: %w", ErrInvalidResponse, err)
		}
	}
	return resp.Header, nil
}

// scrub ensures the key does not leak through transport error messages.
func scrub(err error, key string) error {
	if key == "" || !strings.Contains(err.Error(), key) {
		return err
	}
	return errors.New(strings.ReplaceAll(err.Error(), key, "********"))
}

func retryable(err error) bool {
	var apiErr *Error
	if errors.As(err, &apiErr) {
		return apiErr.Retryable()
	}
	if errors.Is(err, ErrInvalidResponse) {
		return false
	}
	// network errors and per-attempt timeouts: worth retrying (POST /jobs is idempotent via idempotency_key)
	return strings.HasPrefix(err.Error(), "falha de rede")
}

// backoff: exponential with "equal jitter" (fixed half + random half); Retry-After is a floor.
func (c *Client) backoff(attempt int, last error) time.Duration {
	d := c.baseDelay << (attempt - 1)
	if d <= 0 || d > c.maxDelay {
		d = c.maxDelay
	}
	d = d/2 + time.Duration(c.jitter()*float64(d/2))
	var apiErr *Error
	if errors.As(last, &apiErr) && apiErr.RetryAfter > d {
		d = apiErr.RetryAfter
	}
	return d
}

func parseError(resp *http.Response, raw []byte) *Error {
	e := &Error{Status: resp.StatusCode, RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After"))}
	var envelope struct {
		Error struct {
			Code    string   `json:"code"`
			Message string   `json:"message"`
			TraceID string   `json:"trace_id"`
			Details []Detail `json:"details"`
		} `json:"error"`
	}
	if json.Unmarshal(raw, &envelope) == nil && envelope.Error.Code != "" {
		e.Code, e.Message, e.TraceID, e.Details = envelope.Error.Code, envelope.Error.Message, envelope.Error.TraceID, envelope.Error.Details
		return e
	}
	text := strings.TrimSpace(string(raw))
	if len(text) > 200 {
		text = text[:200] + "…"
	}
	e.Message = text
	return e
}

func parseRetryAfter(v string) time.Duration {
	if v == "" {
		return 0
	}
	if secs, err := strconv.Atoi(strings.TrimSpace(v)); err == nil && secs >= 0 {
		return time.Duration(secs) * time.Second
	}
	if t, err := http.ParseTime(v); err == nil {
		if d := time.Until(t); d > 0 {
			return d
		}
	}
	return 0
}
