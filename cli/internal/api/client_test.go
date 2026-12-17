package api_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/contracts"
)

const key = "chave-super-secreta-123456"

type step struct {
	status int
	body   string
	header map[string]string
}

// sequence serves the responses in order (the last one repeats) and counts the calls.
func sequence(t *testing.T, steps ...step) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-api-key") != key {
			t.Errorf("x-api-key ausente/errada: %q", r.Header.Get("x-api-key"))
		}
		i := int(calls.Add(1)) - 1
		s := steps[min(i, len(steps)-1)]
		for k, v := range s.header {
			w.Header().Set(k, v)
		}
		w.WriteHeader(s.status)
		_, _ = w.Write([]byte(s.body))
	}))
	t.Cleanup(srv.Close)
	return srv, &calls
}

func client(t *testing.T, url string, opts ...api.Option) *api.Client {
	t.Helper()
	base := []api.Option{api.WithRetry(3, time.Millisecond, 4*time.Millisecond), api.WithSleep(func(context.Context, time.Duration) error { return nil })}
	c, err := api.New(url, key, append(base, opts...)...)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

const jobBody = `{"schema_version":"1.0","job_id":"01J9ZZZZZZZZZZZZZZZZZZZZZZ","status":"QUEUED","created_at":"2026-12-03T10:00:00Z","updated_at":"2026-12-03T10:00:00Z"}`

func errBody(code, msg string) string {
	b, _ := json.Marshal(map[string]any{"error": map[string]any{"code": code, "message": msg, "trace_id": "t1"}})
	return string(b)
}

func TestRetryPolicy(t *testing.T) {
	tests := []struct {
		name      string
		steps     []step
		wantCalls int32
		wantErr   error // nil = success
	}{
		{"503 depois 200", []step{{503, errBody("UNAVAILABLE", "x"), nil}, {200, jobBody, nil}}, 2, nil},
		{"429 com Retry-After depois 200", []step{{429, errBody("RATE", "x"), map[string]string{"Retry-After": "1"}}, {200, jobBody, nil}}, 2, nil},
		{"500 persistente esgota tentativas", []step{{500, errBody("BOOM", "x"), nil}}, 4, api.ErrServer},
		{"404 não repete", []step{{404, errBody("NOT_FOUND", "x"), nil}}, 1, api.ErrNotFound},
		{"401 não repete", []step{{401, errBody("UNAUTHORIZED", "x"), nil}}, 1, api.ErrUnauthorized},
		{"400 não repete", []step{{400, errBody("BAD", "x"), nil}}, 1, api.ErrBadRequest},
		{"501 não repete", []step{{501, "", nil}}, 1, api.ErrServer},
		{"JSON inválido não repete", []step{{200, "{", nil}}, 1, api.ErrInvalidResponse},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			srv, calls := sequence(t, tt.steps...)
			_, err := client(t, srv.URL).GetJob(context.Background(), "01J9ZZZZZZZZZZZZZZZZZZZZZZ")
			if (tt.wantErr != nil || err != nil) && !errors.Is(err, tt.wantErr) {
				t.Fatalf("erro = %v, esperado %v", err, tt.wantErr)
			}
			if calls.Load() != tt.wantCalls {
				t.Fatalf("chamadas = %d, esperado %d", calls.Load(), tt.wantCalls)
			}
		})
	}
}

func TestErrorAsExposesAPIEnvelope(t *testing.T) {
	srv, _ := sequence(t, step{422, `{"error":{"code":"VALIDATION_ERROR","message":"corpo inválido","trace_id":"abc","details":[{"loc":["target","url"],"msg":"url inválida"}]}}`, nil})
	_, _, err := client(t, srv.URL).CreateJob(context.Background(), contracts.JobRequest{})
	var apiErr *api.Error
	if !errors.As(err, &apiErr) {
		t.Fatalf("esperava *api.Error, veio %T: %v", err, err)
	}
	if apiErr.Status != 422 || apiErr.Code != "VALIDATION_ERROR" || apiErr.TraceID != "abc" || len(apiErr.Details) != 1 || !errors.Is(err, api.ErrBadRequest) {
		t.Fatalf("erro inesperado: %+v", apiErr)
	}
	if !strings.Contains(err.Error(), "trace_id=abc") {
		t.Fatalf("mensagem sem trace_id: %v", err)
	}
}

func TestNonJSONErrorBodyIsTruncated(t *testing.T) {
	srv, _ := sequence(t, step{502, strings.Repeat("x", 500), nil})
	_, err := client(t, srv.URL, api.WithRetry(0, 0, 0)).Metrics(context.Background())
	var apiErr *api.Error
	if !errors.As(err, &apiErr) || len(apiErr.Message) > 210 {
		t.Fatalf("mensagem deveria ser truncada: %v", err)
	}
}

func TestBackoffGrowsAndHonorsRetryAfter(t *testing.T) {
	var waits []time.Duration
	srv, _ := sequence(t,
		step{503, "", nil}, step{503, "", nil}, step{429, "", map[string]string{"Retry-After": "2"}}, step{200, `{}`, nil})
	c, err := api.New(srv.URL, key,
		api.WithRetry(4, 100*time.Millisecond, time.Second),
		api.WithJitter(func() float64 { return 0 }),
		api.WithSleep(func(_ context.Context, d time.Duration) error { waits = append(waits, d); return nil }))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.Metrics(context.Background()); err != nil {
		t.Fatal(err)
	}
	// no jitter: base/2 · 2^(n-1); the 3rd interval is raised to the Retry-After floor (2s)
	want := []time.Duration{50 * time.Millisecond, 100 * time.Millisecond}
	if len(waits) != 3 || waits[0] != want[0] || waits[1] != want[1] || waits[2] != 2*time.Second {
		t.Fatalf("esperas = %v", waits)
	}
}

func TestContextCancelStopsRetries(t *testing.T) {
	srv, calls := sequence(t, step{503, "", nil})
	ctx, cancel := context.WithCancel(context.Background())
	c := client(t, srv.URL, api.WithSleep(func(context.Context, time.Duration) error { cancel(); return ctx.Err() }))
	_, err := c.GetJob(ctx, "x")
	if !errors.Is(err, context.Canceled) || calls.Load() != 1 {
		t.Fatalf("err=%v chamadas=%d", err, calls.Load())
	}
}

func TestPerAttemptTimeoutIsRetried(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			select {
			case <-time.After(300 * time.Millisecond):
			case <-r.Context().Done():
			}
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer srv.Close()
	c := client(t, srv.URL, api.WithTimeout(40*time.Millisecond))
	if _, err := c.Metrics(context.Background()); err != nil || calls.Load() != 2 {
		t.Fatalf("err=%v chamadas=%d", err, calls.Load())
	}
}

func TestCreateJobReplayHeaderAndKeyNeverInErrors(t *testing.T) {
	srv, _ := sequence(t, step{200, jobBody, map[string]string{"x-idempotent-replay": "true"}})
	job, replay, err := client(t, srv.URL).CreateJob(context.Background(), contracts.JobRequest{})
	if err != nil || !replay || job.Status != contracts.StatusQueued {
		t.Fatalf("job=%+v replay=%v err=%v", job, replay, err)
	}
	// network error: the key must not appear in the message
	closed := httptest.NewServer(http.NotFoundHandler())
	url := closed.URL
	closed.Close()
	_, err = client(t, url, api.WithRetry(0, 0, 0)).Metrics(context.Background())
	if err == nil || strings.Contains(err.Error(), key) {
		t.Fatalf("erro de rede inesperado: %v", err)
	}
}

func TestListEventsQuery(t *testing.T) {
	var gotQuery, gotPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath, gotQuery = r.URL.Path, r.URL.RawQuery
		_, _ = w.Write([]byte(`{"job_id":"j","events":[],"next_after":""}`))
	}))
	defer srv.Close()
	if _, err := client(t, srv.URL+"/prefixo/").ListEvents(context.Background(), "j", "EVT#1", 50); err != nil {
		t.Fatal(err)
	}
	if gotPath != "/prefixo/jobs/j/events" || gotQuery != "after=EVT%231&limit=50" {
		t.Fatalf("path=%q query=%q", gotPath, gotQuery)
	}
}

func TestNewRejectsBadURLs(t *testing.T) {
	for _, bad := range []string{"", "localhost:8080", "ftp://x", "http://"} {
		if _, err := api.New(bad, key); err == nil {
			t.Errorf("New(%q) deveria falhar", bad)
		}
	}
}
