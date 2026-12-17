package tui_test

import (
	"bytes"
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/exp/teatest"
	"github.com/muesli/termenv"
	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/cli/internal/tui"
	"github.com/selfheal/contracts"
)

func ptr(f float64) *float64 { return &f }

func at(s int) time.Time { return time.Date(2026, 12, 3, 10, 0, s, 0, time.UTC) }

func ev(s int, typ contracts.EventType, p map[string]any) contracts.JobEvent {
	return contracts.JobEvent{JobID: "J", Type: typ, TS: at(s), Payload: p}
}

func healingEvents() []contracts.JobEvent {
	return []contracts.JobEvent{
		ev(1, contracts.EventJobStarted, nil),
		ev(2, contracts.EventSelectorBroken, map[string]any{"field": "price", "selector": "span.price-v1", "reason": "NO_MATCH"}),
		ev(3, contracts.EventDomPruned, map[string]any{"field": "price", "dom_tokens_raw": 10000.0, "dom_tokens_pruned": 250.0}),
		ev(4, contracts.EventHealAttempt, map[string]any{"field": "price", "attempt": 1.0, "model": "gemini-3.5-flash-lite", "tokens_in": 700.0, "tokens_out": 60.0, "latency_ms": 820.0}),
		ev(5, contracts.EventHealValidated, map[string]any{"field": "price", "valid": false, "selector": ".x", "reasons": "casa 0 elementos"}),
		ev(6, contracts.EventHealValidated, map[string]any{"field": "price", "valid": true, "selector": "[data-testid=price]"}),
		ev(7, contracts.EventSelectorPromoted, map[string]any{"field": "price", "version": 2.0, "previous_version": 1.0, "selector": "[data-testid=price]"}),
	}
}

// ---------------------------------------------------------------- theme / formatting

func TestThemeColorsAndNoColor(t *testing.T) {
	prev := lipgloss.ColorProfile()
	lipgloss.SetColorProfile(termenv.ANSI256)
	defer lipgloss.SetColorProfile(prev)

	colored, plain := tui.NewTheme(false), tui.NewTheme(true)
	if !strings.Contains(colored.Red().Render("x"), "\x1b[") {
		t.Error("tema colorido deveria emitir ANSI")
	}
	for _, s := range []string{plain.Red().Render("x"), plain.Green().Render("x"), plain.Bold().Render("x"), plain.Box(10).Render("x")} {
		if strings.Contains(s, "\x1b[") {
			t.Errorf("NO_COLOR/plain não pode emitir ANSI: %q", s)
		}
	}
	if !tui.ThemeFromEnv(func(k string) string {
		if k == "NO_COLOR" {
			return "1"
		}
		return ""
	}).Plain() {
		t.Error("NO_COLOR=1 deveria ligar o modo plain")
	}
	if tui.ThemeFromEnv(func(string) string { return "" }).Plain() {
		t.Error("sem NO_COLOR o tema é colorido")
	}
}

func TestEventColorsByType(t *testing.T) {
	th := tui.NewTheme(false)
	color := func(e contracts.JobEvent) lipgloss.TerminalColor { return th.EventStyle(e).GetForeground() }
	broken := color(ev(1, contracts.EventSelectorBroken, nil))
	valid := color(ev(1, contracts.EventHealValidated, map[string]any{"valid": true}))
	invalid := color(ev(1, contracts.EventHealValidated, map[string]any{"valid": false}))
	if broken != lipgloss.Color("9") {
		t.Errorf("SELECTOR_BROKEN deveria ser vermelho, veio %v", broken)
	}
	if valid != lipgloss.Color("10") {
		t.Errorf("HEAL_VALIDATED válido deveria ser verde, veio %v", valid)
	}
	if invalid == valid || invalid == broken {
		t.Errorf("HEAL_VALIDATED rejeitado deve ter cor própria (amarelo), veio %v", invalid)
	}
	if color(ev(1, contracts.EventJobFailed, nil)) != lipgloss.Color("9") || color(ev(1, contracts.EventSelectorPromoted, nil)) != lipgloss.Color("10") {
		t.Error("JOB_FAILED vermelho / SELECTOR_PROMOTED verde")
	}
}

func TestFormatEventSummaries(t *testing.T) {
	th := tui.NewTheme(true)
	tests := []struct {
		e    contracts.JobEvent
		want []string
	}{
		{healingEvents()[1], []string{"10:00:02", "✗", "SELECTOR_BROKEN", "price", "'span.price-v1'", "NO_MATCH"}},
		{healingEvents()[2], []string{"▸", "DOM_PRUNED", "10000 → 250 tokens (−97.5%)"}},
		{healingEvents()[3], []string{"↻", "HEAL_ATTEMPT", "#1", "gemini-3.5-flash-lite", "700/60 tokens", "820ms"}},
		{healingEvents()[4], []string{"↺", "rejeitado: casa 0 elementos"}},
		{healingEvents()[5], []string{"✓", "HEAL_VALIDATED", "válido"}},
		{healingEvents()[6], []string{"✓", "SELECTOR_PROMOTED", "v1 → v2", "'[data-testid=price]'"}},
		{ev(8, contracts.EventCacheHit, map[string]any{"field": "price", "version": 2.0, "reason": "healed_by_peer"}), []string{"⚡", "CACHE_HIT", "v2", "healed_by_peer"}},
		{ev(9, contracts.EventJobFailed, map[string]any{"code": "HEAL_EXHAUSTED"}), []string{"✗", "JOB_FAILED", "HEAL_EXHAUSTED"}},
		{ev(10, contracts.EventJobSucceeded, map[string]any{"status": "HEALED", "healed_fields": "price"}), []string{"JOB_SUCCEEDED", "HEALED", "curados: price"}},
	}
	for _, tt := range tests {
		line := tui.FormatEvent(tt.e, th)
		for _, want := range tt.want {
			if !strings.Contains(line, want) {
				t.Errorf("%s: linha %q sem %q", tt.e.Type, line, want)
			}
		}
		if strings.HasSuffix(line, " ") {
			t.Errorf("linha com espaço no fim: %q", line)
		}
	}
}

func TestNumStrAreSafeOnWrongTypes(t *testing.T) {
	p := map[string]any{"a": "x", "n": 3.0}
	if tui.Str(p, "n") != "" || tui.Num(p, "a") != 0 || tui.Str(nil, "a") != "" || tui.Num(nil, "a") != 0 {
		t.Fatal("Str/Num devem tolerar tipos errados e mapas nulos")
	}
	if tui.Pct(0, 0) != 0 || tui.Pct(100, 25) != 75 {
		t.Fatal("Pct")
	}
}

// ---------------------------------------------------------------- insights / progress

func TestDeriveSwapsAndTokens(t *testing.T) {
	events := append(healingEvents(),
		ev(8, contracts.EventSelectorBroken, map[string]any{"field": "title", "selector": "h1.t"}),
		ev(9, contracts.EventCacheHit, map[string]any{"field": "title", "version": 2.0, "reason": "healed_by_peer"}),
		ev(10, contracts.EventHealDeduped, map[string]any{"field": "stock", "version": 3.0}),
	)
	in := tui.Derive(events)
	if in.DomRaw != 10000 || in.DomPruned != 250 || in.DomSaved != 9750 || in.DomSavedPct != 97.5 {
		t.Errorf("tokens de DOM: %+v", in)
	}
	if in.LLMIn != 700 || in.LLMOut != 60 || in.Attempts != 1 || in.AIAvoided != 2 {
		t.Errorf("tokens de LLM: %+v", in)
	}
	if len(in.Swaps) != 3 {
		t.Fatalf("swaps = %+v", in.Swaps)
	}
	price := in.Swaps[0]
	if in.Swaps[1].Field != "stock" || in.Swaps[2].Field != "title" {
		t.Errorf("swaps devem sair ordenados por campo: %+v", in.Swaps)
	}
	if price.Field != "price" || price.Old != "span.price-v1" || price.New != "[data-testid=price]" || price.Version != 2 || price.Reused {
		t.Errorf("swap do price: %+v", price)
	}
	if title := in.Swaps[2]; !title.Reused || title.Old != "h1.t" || title.New != "" {
		t.Errorf("swap do title: %+v", title)
	}
}

func TestProgress(t *testing.T) {
	if got := tui.Progress(nil, nil); got != 0 {
		t.Errorf("sem eventos = %v", got)
	}
	if got := tui.Progress(healingEvents()[:2], nil); got != 3.0/8 {
		t.Errorf("até SELECTOR_BROKEN = %v", got)
	}
	if got := tui.Progress(healingEvents(), nil); got != 7.0/8 {
		t.Errorf("até SELECTOR_PROMOTED = %v", got)
	}
	if got := tui.Progress(nil, &contracts.JobRecord{Status: contracts.StatusFailed}); got != 1 {
		t.Errorf("job terminal = %v", got)
	}
}

func TestProgressBarBounds(t *testing.T) {
	tests := map[float64]string{-1: "[░░░░░░░░░░]   0%", 0.5: "[█████░░░░░]  50%", 2: "[██████████] 100%"}
	for frac, want := range tests {
		if got := tui.ProgressBar(frac, 10); got != want {
			t.Errorf("ProgressBar(%v) = %q, esperado %q", frac, got, want)
		}
	}
}

// ---------------------------------------------------------------- metrics

func summary() *api.MetricsSummary {
	var m api.MetricsSummary
	m.Jobs.Total, m.Jobs.ByStatus = 3, map[string]int{"SUCCEEDED": 2, "HEALED": 1}
	m.SelectorHealing.Broken, m.SelectorHealing.Resolved = 2, 2
	m.SelectorHealing.SuccessRate, m.SelectorHealing.AIAvoidedRatio = ptr(1), ptr(0.5)
	m.SelectorHealing.MTTRSeconds.Mean, m.SelectorHealing.MTTRSeconds.P95, m.SelectorHealing.MTTRSeconds.Samples = ptr(4.2), ptr(95), 2
	m.Tokens.DomRaw, m.Tokens.DomPruned, m.Tokens.DomReductionRatio = 10000, 240, ptr(0.976)
	m.Tokens.LLMIn, m.Tokens.LLMOut, m.Tokens.LLMTotal = 700, 60, 760
	m.Cache.Hits, m.Cache.Misses, m.Cache.HitRate = 3, 1, ptr(0.75)
	return &m
}

func TestRenderMetricsCards(t *testing.T) {
	out := tui.RenderMetrics(summary(), tui.NewTheme(true), 120)
	for _, want := range []string{"MTTR do seletor", "4.20s", "p95 1.6min", "Tokens economizados", "97.6%", "DOM 10000 → 240 tokens", "Cache hit rate", "75.0%", "3 hits · 1 misses", "Sucesso do healing", "100.0%", "IA evitada 50.0%", "Tokens LLM", "760", "SUCCEEDED 2 · HEALED 1"} {
		if !strings.Contains(out, want) {
			t.Errorf("cards sem %q:\n%s", want, out)
		}
	}
	wide := strings.Count(tui.RenderMetrics(summary(), tui.NewTheme(true), 120), "\n")
	narrow := strings.Count(tui.RenderMetrics(summary(), tui.NewTheme(true), 60), "\n")
	if narrow <= wide {
		t.Errorf("em 60 colunas os cards deveriam empilhar (1 coluna): wide=%d narrow=%d", wide, narrow)
	}
}

func TestRenderMetricsEmptyAndTruncated(t *testing.T) {
	var empty api.MetricsSummary
	empty.Scan.Truncated = true
	out := tui.RenderMetrics(&empty, tui.NewTheme(true), 0)
	if strings.Count(out, "—") < 4 || !strings.Contains(out, "nenhum job") || !strings.Contains(out, "varredura truncada") {
		t.Errorf("métricas vazias deveriam mostrar — (null) e aviso:\n%s", out)
	}
	plain := tui.RenderMetricsPlain(&empty)
	if !strings.Contains(plain, "mttr_mean: —") || !strings.Contains(plain, "cache_hit_rate: —") {
		t.Errorf("fallback plano:\n%s", plain)
	}
}

func TestIsTerminalFalseForBuffers(t *testing.T) {
	if tui.IsTerminal(&bytes.Buffer{}) {
		t.Fatal("bytes.Buffer não é terminal")
	}
}

// ---------------------------------------------------------------- Bubbletea model

type fakeAPI struct {
	mu      sync.Mutex
	job     contracts.JobRecord
	events  []contracts.JobEvent
	jobErr  error
	evtErr  error
	metrics *api.MetricsSummary
	pages   int
}

func (f *fakeAPI) CreateJob(context.Context, contracts.JobRequest) (*contracts.JobRecord, bool, error) {
	return nil, false, errors.New("não usado")
}

func (f *fakeAPI) GetJob(context.Context, string) (*contracts.JobRecord, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.jobErr != nil {
		return nil, f.jobErr
	}
	j := f.job
	return &j, nil
}

func (f *fakeAPI) ListEvents(_ context.Context, _, after string, limit int) (*api.EventsPage, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.pages++
	if f.evtErr != nil {
		return nil, f.evtErr
	}
	start := 0
	if after != "" {
		for i, e := range f.events {
			if e.TS.Format(time.RFC3339) == after {
				start = i + 1
			}
		}
	}
	end := min(start+limit, len(f.events))
	page := &api.EventsPage{JobID: "J", Events: append([]contracts.JobEvent(nil), f.events[start:end]...)}
	if len(page.Events) > 0 {
		page.NextAfter = page.Events[len(page.Events)-1].TS.Format(time.RFC3339)
	}
	return page, nil
}

func (f *fakeAPI) Metrics(context.Context) (*api.MetricsSummary, error) {
	if f.metrics == nil {
		return nil, errors.New("sem métricas")
	}
	return f.metrics, nil
}

func newModel(f *fakeAPI) *tui.WatchModel {
	return tui.NewWatch(f, "J", tui.NewTheme(true), tui.WatchOptions{Interval: 100 * time.Millisecond, MaxInterval: time.Second, MaxErrors: 3, PageSize: 3})
}

// poll runs the model's polling command and returns the resulting message.
func poll(t *testing.T, m *tui.WatchModel) tea.Msg {
	t.Helper()
	cmd := m.Init()
	if cmd == nil {
		t.Fatal("Init deve disparar o polling")
	}
	return cmd()
}

func isQuit(cmd tea.Cmd) bool {
	if cmd == nil {
		return false
	}
	_, ok := cmd().(tea.QuitMsg)
	return ok
}

func TestWatchPollPaginatesAndAccumulatesEvents(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}, events: healingEvents()}
	m := newModel(f)
	_, cmd := m.Update(poll(t, m))
	if len(m.Events()) != 7 || f.pages < 3 {
		t.Fatalf("eventos=%d páginas=%d (PageSize=3 deveria paginar)", len(m.Events()), f.pages)
	}
	if m.Interval() != 100*time.Millisecond || cmd == nil || isQuit(cmd) {
		t.Fatalf("com eventos novos o intervalo volta ao base e o polling continua (interval=%v)", m.Interval())
	}
	// 2nd poll: nothing new -> no duplication and the interval grows 1.5×
	_, _ = m.Update(m.Init()())
	if len(m.Events()) != 7 {
		t.Fatalf("eventos duplicados: %d", len(m.Events()))
	}
	if m.Interval() != 150*time.Millisecond {
		t.Fatalf("backoff = %v, esperado 150ms", m.Interval())
	}
}

func TestWatchBackoffCapsAndResets(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}}
	m := newModel(f)
	for i := 0; i < 12; i++ {
		_, _ = m.Update(m.Init()())
	}
	if m.Interval() != time.Second {
		t.Fatalf("o backoff deve parar no teto (1s), está em %v", m.Interval())
	}
	f.events = healingEvents()[:1]
	_, _ = m.Update(m.Init()())
	if m.Interval() != 100*time.Millisecond {
		t.Fatalf("evento novo deve reiniciar o intervalo, está em %v", m.Interval())
	}
}

func TestWatchStopsWhenTerminalAndDrained(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusHealed}, events: healingEvents()}
	m := newModel(f)
	if _, cmd := m.Update(poll(t, m)); isQuit(cmd) {
		t.Fatal("ainda há eventos a drenar: não pode encerrar no 1º poll")
	}
	_, cmd := m.Update(m.Init()())
	if !isQuit(cmd) || m.Err() != nil || m.Job().Status != contracts.StatusHealed {
		t.Fatalf("job terminal sem eventos novos deve encerrar sem erro (err=%v)", m.Err())
	}
	if !strings.Contains(m.View(), "job finalizado") {
		t.Errorf("view final sem aviso:\n%s", m.View())
	}
}

func TestWatchErrors(t *testing.T) {
	t.Run("404 é fatal", func(t *testing.T) {
		f := &fakeAPI{jobErr: &api.Error{Status: 404, Code: "NOT_FOUND"}}
		m := newModel(f)
		_, cmd := m.Update(poll(t, m))
		if !isQuit(cmd) || !errors.Is(m.Err(), api.ErrNotFound) {
			t.Fatalf("err=%v", m.Err())
		}
	})
	t.Run("401 é fatal", func(t *testing.T) {
		m := newModel(&fakeAPI{jobErr: &api.Error{Status: 401}})
		if _, cmd := m.Update(poll(t, m)); !isQuit(cmd) || !errors.Is(m.Err(), api.ErrUnauthorized) {
			t.Fatalf("err=%v", m.Err())
		}
	})
	t.Run("falhas transitórias recuam e depois desistem", func(t *testing.T) {
		f := &fakeAPI{jobErr: &api.Error{Status: 503}}
		m := newModel(f)
		_, cmd := m.Update(poll(t, m))
		if isQuit(cmd) || m.Interval() != 200*time.Millisecond || !strings.Contains(m.View(), "falha ao consultar a API (tentativa 1/3)") {
			t.Fatalf("1ª falha: interval=%v\n%s", m.Interval(), m.View())
		}
		_, _ = m.Update(m.Init()())
		_, cmd = m.Update(m.Init()())
		if !isQuit(cmd) || m.Err() == nil || !errors.Is(m.Err(), api.ErrServer) {
			t.Fatalf("após 3 falhas deveria desistir: %v", m.Err())
		}
	})
	t.Run("recuperação zera o contador de falhas", func(t *testing.T) {
		f := &fakeAPI{jobErr: &api.Error{Status: 503}, job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}}
		m := newModel(f)
		_, _ = m.Update(poll(t, m))
		f.mu.Lock()
		f.jobErr = nil
		f.mu.Unlock()
		_, _ = m.Update(m.Init()())
		if strings.Contains(m.View(), "falha ao consultar") {
			t.Fatalf("a falha deveria ter sumido:\n%s", m.View())
		}
	})
}

func TestWatchKeysAndResize(t *testing.T) {
	m := newModel(&fakeAPI{})
	for _, key := range []tea.KeyMsg{{Type: tea.KeyRunes, Runes: []rune{'q'}}, {Type: tea.KeyEsc}, {Type: tea.KeyCtrlC}} {
		if _, cmd := m.Update(key); !isQuit(cmd) {
			t.Errorf("tecla %v deveria sair", key)
		}
	}
	if _, cmd := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune{'x'}}); cmd != nil {
		t.Error("outras teclas são ignoradas")
	}
}

func TestWatchViewShowsTimelineProgressAndSidePanel(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}, events: healingEvents()}
	m := newModel(f)
	_, _ = m.Update(tea.WindowSizeMsg{Width: 140, Height: 40})
	_, _ = m.Update(poll(t, m))
	view := m.View()
	for _, want := range []string{
		"selfheal watch", "RUNNING", "88%", // 7/8 of the cycle
		"✗ SELECTOR_BROKEN", "✓ SELECTOR_PROMOTED",
		"Seletor: antigo → novo", "span.price-v1", "[data-testid=price]", "v2",
		"economizados: 9750 (−97.5%)", "LLM: 700 in / 60 out (1 tentativas)",
	} {
		if !strings.Contains(view, want) {
			t.Errorf("view sem %q:\n%s", want, view)
		}
	}
	if strings.Contains(view, "\x1b[") {
		t.Error("tema plain não pode emitir ANSI")
	}
}

func TestWatchLayoutAdaptsToWidth(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}, events: healingEvents()}
	render := func(width int) string {
		m := newModel(f)
		_, _ = m.Update(tea.WindowSizeMsg{Width: width, Height: 40})
		_, _ = m.Update(poll(t, m))
		return m.View()
	}
	wide, narrow := render(140), render(80)
	if strings.Count(narrow, "\n") <= strings.Count(wide, "\n") {
		t.Errorf("em 80 colunas o painel deve ir para baixo da timeline (empilhado)")
	}
	for _, line := range strings.Split(narrow, "\n") {
		if w := lipgloss.Width(line); w > 80 {
			t.Errorf("linha com %d colunas excede 80: %q", w, line)
		}
	}
}

func TestWatchViewBeforeFirstResponse(t *testing.T) {
	view := newModel(&fakeAPI{}).View()
	if !strings.Contains(view, "aguardando…") || !strings.Contains(view, "sem eventos ainda…") || !strings.Contains(view, "nenhuma quebra neste job") {
		t.Fatalf("estado inicial:\n%s", view)
	}
}

func TestWatchSidePanelShowsReuseWithoutAI(t *testing.T) {
	f := &fakeAPI{
		job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning},
		events: []contracts.JobEvent{
			ev(1, contracts.EventSelectorBroken, map[string]any{"field": "title", "selector": "h1.t"}),
			ev(2, contracts.EventCacheHit, map[string]any{"field": "title", "version": 2.0, "reason": "healed_by_peer"}),
		},
	}
	m := newModel(f)
	_, _ = m.Update(poll(t, m))
	view := m.View()
	if !strings.Contains(view, "v2 reutilizado (sem IA)") || !strings.Contains(view, "IA evitada em 1 campo(s)") || !strings.Contains(view, "sem poda neste job") {
		t.Fatalf("painel:\n%s", view)
	}
}

func TestDashboardModel(t *testing.T) {
	f := &fakeAPI{metrics: summary()}
	d := tui.NewDashboard(f, tui.NewTheme(true), time.Millisecond)
	if !strings.Contains(d.View(), "carregando") {
		t.Fatalf("view inicial:\n%s", d.View())
	}
	_, cmd := d.Update(d.Init()())
	if cmd == nil || !strings.Contains(d.View(), "97.6%") || !strings.Contains(d.View(), "métricas ao vivo") {
		t.Fatalf("view com dados:\n%s", d.View())
	}
	f.metrics = nil // next update fails: keeps the data and warns
	_, _ = d.Update(d.Init()())
	if !strings.Contains(d.View(), "última atualização falhou") || !strings.Contains(d.View(), "97.6%") {
		t.Fatalf("view após falha:\n%s", d.View())
	}
	if _, cmd := d.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune{'q'}}); !isQuit(cmd) {
		t.Error("q deve sair")
	}
	failing := tui.NewDashboard(&fakeAPI{}, tui.NewTheme(true), 0)
	_, _ = failing.Update(failing.Init()())
	if !strings.Contains(failing.View(), "erro: sem métricas") {
		t.Fatalf("erro inicial:\n%s", failing.View())
	}
}

// teatest runs the real Bubbletea program (with a fake terminal): live timeline until the job ends.
func TestWatchProgramEndToEnd(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusHealed}, events: healingEvents()}
	m := tui.NewWatch(f, "J", tui.NewTheme(true), tui.WatchOptions{Interval: 5 * time.Millisecond, MaxInterval: 20 * time.Millisecond, MaxErrors: 3, PageSize: 100})
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(140, 40))
	teatest.WaitFor(t, tm.Output(), func(b []byte) bool {
		return bytes.Contains(b, []byte("SELECTOR_PROMOTED")) && bytes.Contains(b, []byte("job finalizado"))
	}, teatest.WithDuration(5*time.Second), teatest.WithCheckInterval(10*time.Millisecond))
	tm.WaitFinished(t, teatest.WithFinalTimeout(5*time.Second))
	final, ok := tm.FinalModel(t).(*tui.WatchModel)
	if !ok || final.Err() != nil || final.Job().Status != contracts.StatusHealed || len(final.Events()) != 7 {
		t.Fatalf("modelo final inesperado: %+v", final)
	}
}

func TestWatchProgramQuitsOnKey(t *testing.T) {
	f := &fakeAPI{job: contracts.JobRecord{JobID: "J", Status: contracts.StatusRunning}, events: healingEvents()[:2]}
	m := tui.NewWatch(f, "J", tui.NewTheme(true), tui.WatchOptions{Interval: 5 * time.Millisecond, MaxInterval: 20 * time.Millisecond, MaxErrors: 3, PageSize: 100})
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(120, 30))
	teatest.WaitFor(t, tm.Output(), func(b []byte) bool { return bytes.Contains(b, []byte("SELECTOR_BROKEN")) }, teatest.WithDuration(5*time.Second))
	tm.Send(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune{'q'}})
	tm.WaitFinished(t, teatest.WithFinalTimeout(5*time.Second))
}
