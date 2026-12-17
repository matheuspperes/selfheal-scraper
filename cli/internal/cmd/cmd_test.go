package cmd_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/cli/internal/cmd"
	"github.com/selfheal/cli/internal/config"
	"github.com/selfheal/cli/internal/demo"
	"github.com/selfheal/cli/internal/tui"
	"github.com/selfheal/contracts"
)

const (
	testKey = "super-secret-key-0123456789"
	jobID   = "01J9ZZZZZZZZZZZZZZZZZZZZZZ"
)

// fakeAPI simulates the selfheal API; counters allow assertions about polling.
type fakeAPI struct {
	t        *testing.T
	mu       sync.Mutex
	statuses []contracts.JobStatus // sequence returned by GET /jobs/{id}; the last value repeats
	getCalls atomic.Int32
	events   []contracts.JobEvent
	metrics  string
	failPost int // number of 503s before accepting the POST
	posts    atomic.Int32
	status   int // forces the status of GET /jobs/{id} (0 = normal)
}

func (f *fakeAPI) handler() http.Handler {
	mux := http.NewServeMux()
	auth := func(next http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("x-api-key") != testKey {
				writeErr(w, http.StatusUnauthorized, "UNAUTHORIZED", "chave inválida")
				return
			}
			next(w, r)
		}
	}
	mux.HandleFunc("/jobs", auth(func(w http.ResponseWriter, r *http.Request) {
		n := int(f.posts.Add(1))
		if n <= f.failPost {
			writeErr(w, http.StatusServiceUnavailable, "UNAVAILABLE", "tente de novo")
			return
		}
		var req contracts.JobRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			f.t.Errorf("corpo inválido: %v", err)
		}
		if req.Target.Domain != "demo-target" || len(req.ExtractionSpec.Fields) == 0 {
			f.t.Errorf("request inesperado: %+v", req)
		}
		w.Header().Set("content-type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		_ = json.NewEncoder(w).Encode(f.job(contracts.StatusQueued, &req))
	}))
	mux.HandleFunc("/jobs/"+jobID, auth(func(w http.ResponseWriter, _ *http.Request) {
		if f.status != 0 {
			writeErr(w, f.status, "X", "forçado")
			return
		}
		i := int(f.getCalls.Add(1)) - 1
		f.mu.Lock()
		st := f.statuses[min(i, len(f.statuses)-1)]
		f.mu.Unlock()
		_ = json.NewEncoder(w).Encode(f.job(st, nil))
	}))
	mux.HandleFunc("/jobs/"+jobID+"/events", auth(func(w http.ResponseWriter, r *http.Request) {
		after := r.URL.Query().Get("after")
		out := []contracts.JobEvent{}
		next := ""
		seen := after == ""
		for _, e := range f.events {
			key := eventKey(e)
			if seen {
				out = append(out, e)
				next = key
			} else if key == after {
				seen = true
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"job_id": jobID, "events": out, "next_after": next})
	}))
	mux.HandleFunc("/jobs/NOPE", auth(func(w http.ResponseWriter, _ *http.Request) {
		writeErr(w, http.StatusNotFound, "NOT_FOUND", "job não encontrado")
	}))
	mux.HandleFunc("/metrics/summary", auth(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, f.metrics)
	}))
	return mux
}

func eventKey(e contracts.JobEvent) string { return "EVT#" + e.TS.Format(time.RFC3339Nano) }

func writeErr(w http.ResponseWriter, status int, code, msg string) {
	w.Header().Set("content-type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"code": code, "message": msg, "trace_id": "abc"}})
}

func (f *fakeAPI) job(st contracts.JobStatus, req *contracts.JobRequest) contracts.JobRecord {
	rec := contracts.JobRecord{SchemaVersion: "1.0", JobID: jobID, Status: st, CreatedAt: time.Unix(0, 0).UTC(), UpdatedAt: time.Unix(0, 0).UTC()}
	if req != nil {
		rec.Request = *req
	} else {
		rec.Request = contracts.JobRequest{Target: contracts.Target{URL: "http://demo-target:8080/product/1", PageType: "product_detail"}}
	}
	switch st {
	case contracts.StatusHealed:
		rec.Result = &contracts.JobResult{Data: map[string]any{"price": 3499.9, "title": "Notebook Aurora 14"}, HealedFields: []string{"price", "title"}}
	case contracts.StatusSucceeded:
		rec.Result = &contracts.JobResult{Data: map[string]any{"price": 3499.9}}
	case contracts.StatusFailed:
		rec.Error = &contracts.JobError{Code: "HEAL_EXHAUSTED", Message: "nenhum seletor válido"}
	}
	return rec
}

type harness struct {
	api  *fakeAPI
	srv  *httptest.Server
	out  bytes.Buffer
	errb bytes.Buffer
	tty  bool
	ran  tea.Model
	demo cmd.LayoutSwitcher
}

func newHarness(t *testing.T, statuses ...contracts.JobStatus) *harness {
	t.Helper()
	f := &fakeAPI{t: t, statuses: statuses}
	if len(statuses) == 0 {
		f.statuses = []contracts.JobStatus{contracts.StatusSucceeded}
	}
	srv := httptest.NewServer(f.handler())
	t.Cleanup(srv.Close)
	return &harness{api: f, srv: srv}
}

func (h *harness) run(t *testing.T, args ...string) int {
	t.Helper()
	t.Setenv("SELFHEAL_API_URL", "")
	t.Setenv("SELFHEAL_API_KEY", "")
	h.out.Reset()
	h.errb.Reset()
	d := cmd.DefaultDeps(strings.NewReader(""), &h.out, &h.errb)
	d.Getenv = func(string) string { return "" }
	d.ConfigOptions = config.Options{HomeDir: func() (string, error) { return t.TempDir(), nil }, Getenv: func(string) string { return "" }}
	d.NewAPI = func(cfg config.Config) (api.API, error) {
		return api.New(cfg.APIURL, cfg.APIKey, api.WithRetry(3, time.Millisecond, 2*time.Millisecond))
	}
	if h.demo != nil {
		d.NewDemo = func(config.Config) cmd.LayoutSwitcher { return h.demo }
	}
	d.IsTTY = func(io.Writer) bool { return h.tty }
	d.RunTUI = func(m tea.Model, _ io.Reader, _ io.Writer) error { h.ran = m; return nil }
	d.PollInterval = time.Millisecond
	d.Sleep = func(ctx context.Context, _ time.Duration) error { return ctx.Err() }
	full := append([]string{"--api-url", h.srv.URL, "--api-key", testKey}, args...)
	return cmd.ExecuteWith(context.Background(), d, full)
}

var runArgs = []string{"run", "--url", "http://demo-target:8080/product/1", "--page-type", "product_detail", "--field", "title:string", "--field", "price:decimal"}

func TestRunWithoutWaitPrintsJobID(t *testing.T) {
	h := newHarness(t)
	if code := h.run(t, runArgs...); code != 0 {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	if !strings.Contains(h.out.String(), "job criado: "+jobID) || !strings.Contains(h.out.String(), "selfheal watch "+jobID) {
		t.Fatalf("saída inesperada: %q", h.out.String())
	}
}

func TestRunWaitPollsUntilTerminal(t *testing.T) {
	tests := []struct {
		name     string
		statuses []contracts.JobStatus
		wantCode int
		wantOut  []string
	}{
		{"healed", []contracts.JobStatus{contracts.StatusRunning, contracts.StatusRunning, contracts.StatusHealed}, 0, []string{"HEALED", "curados:  price, title", "price = 3499.9"}},
		{"succeeded", []contracts.JobStatus{contracts.StatusSucceeded}, 0, []string{"SUCCEEDED"}},
		{"failed -> exit 3", []contracts.JobStatus{contracts.StatusRunning, contracts.StatusFailed}, cmd.ExitJobFail, []string{"FAILED", "HEAL_EXHAUSTED"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			h := newHarness(t, tt.statuses...)
			if code := h.run(t, append(runArgs, "--wait")...); code != tt.wantCode {
				t.Fatalf("exit %d (esperado %d): %s", code, tt.wantCode, h.errb.String())
			}
			for _, want := range tt.wantOut {
				if !strings.Contains(h.out.String(), want) {
					t.Errorf("saída sem %q:\n%s", want, h.out.String())
				}
			}
			if got := int(h.api.getCalls.Load()); got != len(tt.statuses) {
				t.Errorf("polls = %d, esperado %d", got, len(tt.statuses))
			}
		})
	}
}

func TestRunWaitTimeoutExitsWithCode4(t *testing.T) {
	h := newHarness(t, contracts.StatusRunning)
	if code := h.run(t, append(runArgs, "--wait", "--wait-timeout", "30ms")...); code != cmd.ExitTimeout {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	if !strings.Contains(h.errb.String(), "tempo esgotado") {
		t.Fatalf("stderr: %s", h.errb.String())
	}
}

func TestRunJSONOutput(t *testing.T) {
	h := newHarness(t, contracts.StatusHealed)
	if code := h.run(t, append(runArgs, "--wait", "--json")...); code != 0 {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	var job contracts.JobRecord
	if err := json.Unmarshal(h.out.Bytes(), &job); err != nil || job.Status != contracts.StatusHealed {
		t.Fatalf("JSON inválido (%v): %s", err, h.out.String())
	}
}

func TestRunRetriesTransientServerErrors(t *testing.T) {
	h := newHarness(t)
	h.api.failPost = 2
	if code := h.run(t, runArgs...); code != 0 {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	if h.api.posts.Load() != 3 {
		t.Fatalf("POSTs = %d, esperado 3 (2×503 + sucesso)", h.api.posts.Load())
	}
}

func TestUsageErrorsExitWithCode2(t *testing.T) {
	tests := []struct {
		name string
		args []string
		want string
	}{
		{"sem --url", []string{"run", "--page-type", "x", "--field", "a:string"}, "url"},
		{"campo malformado", []string{"run", "--url", "http://demo-target/x", "--page-type", "p", "--field", "abc"}, "campo inválido"},
		{"tipo desconhecido", []string{"run", "--url", "http://demo-target/x", "--page-type", "p", "--field", "a:money"}, "tipo"},
		{"flag inexistente", []string{"run", "--nope"}, "unknown flag"},
		{"layout inválido", []string{"demo", "switch-layout", "v9"}, "layout inválido"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			h := newHarness(t)
			h.demo = demo.New("http://127.0.0.1:1", time.Second)
			if code := h.run(t, tt.args...); code != cmd.ExitUsage && code != cmd.ExitError {
				t.Fatalf("exit %d", code)
			}
			if !strings.Contains(h.errb.String(), tt.want) {
				t.Fatalf("stderr sem %q: %s", tt.want, h.errb.String())
			}
		})
	}
}

func TestMissingConfigIsUsageError(t *testing.T) {
	var out, errb bytes.Buffer
	d := cmd.DefaultDeps(strings.NewReader(""), &out, &errb)
	d.ConfigOptions = config.Options{HomeDir: func() (string, error) { return t.TempDir(), nil }, Getenv: func(string) string { return "" }}
	t.Setenv("SELFHEAL_API_URL", "")
	t.Setenv("SELFHEAL_API_KEY", "")
	if code := cmd.ExecuteWith(context.Background(), d, []string{"status", jobID}); code != cmd.ExitUsage {
		t.Fatalf("exit %d: %s", code, errb.String())
	}
	if !strings.Contains(errb.String(), "API não configurada") {
		t.Fatalf("stderr: %s", errb.String())
	}
}

func TestUnauthorizedNeverPrintsTheKey(t *testing.T) {
	h := newHarness(t)
	var out, errb bytes.Buffer
	d := cmd.DefaultDeps(strings.NewReader(""), &out, &errb)
	d.ConfigOptions = config.Options{HomeDir: func() (string, error) { return t.TempDir(), nil }, Getenv: func(string) string { return "" }}
	d.NewAPI = func(cfg config.Config) (api.API, error) {
		return api.New(cfg.APIURL, cfg.APIKey, api.WithRetry(0, 0, 0))
	}
	t.Setenv("SELFHEAL_API_URL", "")
	t.Setenv("SELFHEAL_API_KEY", "")
	code := cmd.ExecuteWith(context.Background(), d, []string{"--api-url", h.srv.URL, "--api-key", "chave-errada-0123456789", "status", jobID})
	if code != cmd.ExitError || !strings.Contains(errb.String(), "401") {
		t.Fatalf("exit %d: %s", code, errb.String())
	}
	if strings.Contains(errb.String(), "chave-errada") || strings.Contains(out.String(), "chave-errada") {
		t.Fatalf("a chave vazou: %s", errb.String())
	}
}

func TestStatus(t *testing.T) {
	h := newHarness(t, contracts.StatusHealed)
	if code := h.run(t, "status", jobID); code != 0 || !strings.Contains(h.out.String(), "HEALED") {
		t.Fatalf("exit %d: %s | %s", code, h.out.String(), h.errb.String())
	}
	if code := h.run(t, "status", jobID, "--json"); code != 0 || !strings.Contains(h.out.String(), `"status": "HEALED"`) {
		t.Fatalf("json: %s", h.out.String())
	}
	if code := h.run(t, "status", "NOPE"); code != cmd.ExitError || !strings.Contains(h.errb.String(), "não encontrado") {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
}

func sampleEvents() []contracts.JobEvent {
	at := func(s int) time.Time { return time.Date(2026, 12, 3, 10, 0, s, 0, time.UTC) }
	return []contracts.JobEvent{
		{JobID: jobID, Type: contracts.EventJobStarted, TS: at(1), Payload: map[string]any{}},
		{JobID: jobID, Type: contracts.EventSelectorBroken, TS: at(2), Payload: map[string]any{"field": "price", "selector": "span.price-v1", "reason": "NO_MATCH"}},
		{JobID: jobID, Type: contracts.EventDomPruned, TS: at(3), Payload: map[string]any{"field": "price", "dom_tokens_raw": 10000.0, "dom_tokens_pruned": 240.0}},
		{JobID: jobID, Type: contracts.EventHealValidated, TS: at(4), Payload: map[string]any{"field": "price", "valid": true, "selector": "[data-testid=price]"}},
		{JobID: jobID, Type: contracts.EventSelectorPromoted, TS: at(5), Payload: map[string]any{"field": "price", "version": 2.0, "previous_version": 1.0, "selector": "[data-testid=price]"}},
		{JobID: jobID, Type: contracts.EventJobSucceeded, TS: at(6), Payload: map[string]any{"status": "HEALED"}},
	}
}

func TestLogsPlainAndJSON(t *testing.T) {
	h := newHarness(t, contracts.StatusHealed)
	h.api.events = sampleEvents()
	if code := h.run(t, "logs", jobID); code != 0 {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	for _, want := range []string{"10:00:02 ✗ SELECTOR_BROKEN", "10000 → 240 tokens (−97.6%)", "v1 → v2", "✓ JOB_SUCCEEDED"} {
		if !strings.Contains(h.out.String(), want) {
			t.Errorf("logs sem %q:\n%s", want, h.out.String())
		}
	}
	if strings.Contains(h.out.String(), "\x1b[") {
		t.Error("saída sem TTY não deve ter ANSI")
	}
	if code := h.run(t, "logs", jobID, "--json"); code != 0 {
		t.Fatal(h.errb.String())
	}
	lines := strings.Split(strings.TrimSpace(h.out.String()), "\n")
	if len(lines) != 6 {
		t.Fatalf("NDJSON com %d linhas, esperado 6", len(lines))
	}
	var e contracts.JobEvent
	if err := json.Unmarshal([]byte(lines[1]), &e); err != nil || e.Type != contracts.EventSelectorBroken {
		t.Fatalf("linha 2 inválida: %v %s", err, lines[1])
	}
}

func TestLogsFollowStopsWhenJobIsTerminal(t *testing.T) {
	h := newHarness(t, contracts.StatusRunning, contracts.StatusRunning, contracts.StatusHealed)
	h.api.events = sampleEvents()
	if code := h.run(t, "logs", jobID, "--follow"); code != 0 {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
	if strings.Count(h.out.String(), "SELECTOR_BROKEN") != 1 {
		t.Fatalf("evento repetido no follow:\n%s", h.out.String())
	}
	if h.api.getCalls.Load() < 3 {
		t.Fatalf("o follow deveria consultar o job até o estado terminal (%d chamadas)", h.api.getCalls.Load())
	}
}

const metricsBody = `{"generated_at":"2026-12-03T10:00:00Z","scan":{"items":10,"truncated":false},
"jobs":{"total":3,"by_status":{"SUCCEEDED":2,"HEALED":1}},
"selector_healing":{"broken":2,"resolved":2,"promoted":1,"deduped":0,"reused":1,"llm_attempts":1,"success_rate":1.0,"ai_avoided_ratio":0.5,
 "mttr_seconds":{"mean":4.2,"p95":6.0,"samples":2}},
"tokens":{"dom_raw":10000,"dom_pruned":240,"dom_reduction_ratio":0.976,"llm_in":700,"llm_out":60,"llm_total":760,"llm_per_promotion":760.0},
"cache":{"hits":3,"misses":1,"hit_rate":0.75}}`

func TestMetricsOutputs(t *testing.T) {
	h := newHarness(t)
	h.api.metrics = metricsBody
	if code := h.run(t, "metrics"); code != 0 {
		t.Fatal(h.errb.String())
	}
	for _, want := range []string{"mttr_mean: 4.20s", "mttr_p95: 6.00s", "dom_token_reduction: 97.6%", "cache_hit_rate: 75.0%", "healing_success_rate: 100.0%"} {
		if !strings.Contains(h.out.String(), want) {
			t.Errorf("fallback plano sem %q:\n%s", want, h.out.String())
		}
	}
	if code := h.run(t, "metrics", "--json"); code != 0 {
		t.Fatal(h.errb.String())
	}
	var m api.MetricsSummary
	if err := json.Unmarshal(h.out.Bytes(), &m); err != nil || m.Tokens.LLMTotal != 760 {
		t.Fatalf("json: %v %s", err, h.out.String())
	}
	h.tty = true
	if code := h.run(t, "metrics"); code != 0 {
		t.Fatal(h.errb.String())
	}
	for _, want := range []string{"MTTR do seletor", "Tokens economizados", "Cache hit rate", "97.6%"} {
		if !strings.Contains(h.out.String(), want) {
			t.Errorf("cards sem %q:\n%s", want, h.out.String())
		}
	}
}

func TestWatchFallsBackToPlainWithoutTTY(t *testing.T) {
	h := newHarness(t, contracts.StatusHealed)
	h.api.events = sampleEvents()
	h.api.metrics = metricsBody
	if code := h.run(t, "watch", jobID); code != 0 || !strings.Contains(h.out.String(), "SELECTOR_PROMOTED") || h.ran != nil {
		t.Fatalf("exit %d ran=%v\n%s%s", code, h.ran, h.out.String(), h.errb.String())
	}
	if code := h.run(t, "watch"); code != 0 || !strings.Contains(h.out.String(), "cache_hit_rate") {
		t.Fatalf("watch sem id: %d %s", code, h.out.String())
	}
}

func TestWatchUsesTUIWhenInteractive(t *testing.T) {
	h := newHarness(t, contracts.StatusHealed)
	h.tty = true
	if code := h.run(t, "watch", jobID); code != 0 {
		t.Fatal(h.errb.String())
	}
	if _, ok := h.ran.(*tui.WatchModel); !ok {
		t.Fatalf("esperava *tui.WatchModel, veio %T", h.ran)
	}
	if code := h.run(t, "watch"); code != 0 {
		t.Fatal(h.errb.String())
	}
	if _, ok := h.ran.(*tui.DashboardModel); !ok {
		t.Fatalf("esperava *tui.DashboardModel, veio %T", h.ran)
	}
}

type fakeDemo struct {
	got string
	err error
}

func (f *fakeDemo) SwitchLayout(_ context.Context, v string) (string, error) {
	f.got = v
	return v, f.err
}

func TestDemoSwitchLayout(t *testing.T) {
	h := newHarness(t)
	fd := &fakeDemo{}
	h.demo = fd
	if code := h.run(t, "demo", "switch-layout", "v2"); code != 0 || fd.got != "v2" || !strings.Contains(h.out.String(), "layout ativo no demo-target: v2") {
		t.Fatalf("exit %d got=%q out=%s err=%s", code, fd.got, h.out.String(), h.errb.String())
	}
	fd.err = errors.New("demo-target inacessível")
	if code := h.run(t, "demo", "switch-layout", "v1"); code != cmd.ExitError || !strings.Contains(h.errb.String(), "inacessível") {
		t.Fatalf("exit %d: %s", code, h.errb.String())
	}
}

func TestDemoSwitchLayoutAgainstHTTPServer(t *testing.T) {
	var gotBody string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		gotBody = r.Method + " " + r.URL.Path + " " + string(b)
		_, _ = io.WriteString(w, `{"version":"v2"}`)
	}))
	defer srv.Close()
	h := newHarness(t)
	h.demo = demo.New(srv.URL, time.Second)
	if code := h.run(t, "demo", "switch-layout", "v2"); code != 0 {
		t.Fatal(h.errb.String())
	}
	if gotBody != `POST /admin/layout {"version":"v2"}` {
		t.Fatalf("requisição: %q", gotBody)
	}
}

func TestConfigMasksKeyAndShowsSources(t *testing.T) {
	h := newHarness(t)
	if code := h.run(t, "config"); code != 0 {
		t.Fatal(h.errb.String())
	}
	out := h.out.String()
	if strings.Contains(out, testKey) {
		t.Fatalf("a chave apareceu na saída: %s", out)
	}
	for _, want := range []string{"api_key", "********89", "(flag)", "demo_url", "(default)"} {
		if !strings.Contains(out, want) {
			t.Errorf("config sem %q:\n%s", want, out)
		}
	}
}

func TestVersion(t *testing.T) {
	h := newHarness(t)
	if code := h.run(t, "version"); code != 0 || !strings.HasPrefix(h.out.String(), "selfheal ") {
		t.Fatalf("%d %q", code, h.out.String())
	}
	if code := h.run(t, "version", "--short"); code != 0 || strings.TrimSpace(h.out.String()) != "dev" {
		t.Fatalf("%d %q", code, h.out.String())
	}
}
