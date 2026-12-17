package tui

import (
	"fmt"
	"strings"

	"github.com/charmbracelet/lipgloss"
	"github.com/selfheal/cli/internal/api"
)

// card is a label/value/detail block.
type card struct{ title, value, detail string }

// Percent formats a 0..1 ratio as "97,8%" ("—" when null: no denominator yet).
func Percent(r *float64) string {
	if r == nil {
		return "—"
	}
	return fmt.Sprintf("%.1f%%", *r*100)
}

// Seconds formats a duration in seconds ("—" when null).
func Seconds(v *float64) string {
	if v == nil {
		return "—"
	}
	if *v >= 60 {
		return fmt.Sprintf("%.1fmin", *v/60)
	}
	return fmt.Sprintf("%.2fs", *v)
}

func cards(m *api.MetricsSummary) []card {
	h, t, c := m.SelectorHealing, m.Tokens, m.Cache
	return []card{
		{"MTTR do seletor", Seconds(h.MTTRSeconds.Mean), fmt.Sprintf("p95 %s · %d amostras", Seconds(h.MTTRSeconds.P95), h.MTTRSeconds.Samples)},
		{"Tokens economizados", Percent(t.DomReductionRatio), fmt.Sprintf("DOM %d → %d tokens", t.DomRaw, t.DomPruned)},
		{"Cache hit rate", Percent(c.HitRate), fmt.Sprintf("%d hits · %d misses", c.Hits, c.Misses)},
		{"Sucesso do healing", Percent(h.SuccessRate), fmt.Sprintf("%d/%d resolvidos · IA evitada %s", h.Resolved, h.Broken, Percent(h.AIAvoidedRatio))},
		{"Tokens LLM", fmt.Sprintf("%d", t.LLMTotal), fmt.Sprintf("%d in · %d out · %d tentativas", t.LLMIn, t.LLMOut, h.LLMAttempts)},
		{"Jobs", fmt.Sprintf("%d", m.Jobs.Total), statusLine(m.Jobs.ByStatus)},
	}
}

func statusLine(by map[string]int) string {
	if len(by) == 0 {
		return "nenhum job"
	}
	order := []string{"QUEUED", "RUNNING", "SUCCEEDED", "HEALED", "FAILED"}
	parts := make([]string, 0, len(order))
	for _, k := range order {
		if n := by[k]; n > 0 {
			parts = append(parts, fmt.Sprintf("%s %d", k, n))
		}
	}
	return strings.Join(parts, " · ")
}

// RenderMetrics draws the cards in a grid (3 columns if it fits in `width`, otherwise 1). width<=0 uses 100.
func RenderMetrics(m *api.MetricsSummary, th Theme, width int) string {
	if width <= 0 {
		width = 100
	}
	cols := 3
	if width < 96 {
		cols = 1
	}
	inner := width/cols - 4
	if inner < 24 {
		inner = 24
	}
	all := cards(m)
	rendered := make([]string, 0, len(all))
	for _, c := range all {
		body := th.Dim().Render(c.title) + "\n" + th.Bold().Render(c.value) + "\n" + th.Dim().Render(c.detail)
		rendered = append(rendered, th.Box(inner).Render(body))
	}
	var rows []string
	for i := 0; i < len(rendered); i += cols {
		end := i + cols
		if end > len(rendered) {
			end = len(rendered)
		}
		rows = append(rows, lipgloss.JoinHorizontal(lipgloss.Top, rendered[i:end]...))
	}
	out := strings.Join(rows, "\n")
	if m.Scan.Truncated {
		out += "\n" + th.Yellow().Render("aviso: varredura truncada, números parciais")
	}
	return out
}

// RenderMetricsPlain is the no-TTY/CI fallback: one "key: value" line per metric, stable for grep.
func RenderMetricsPlain(m *api.MetricsSummary) string {
	h, t, c := m.SelectorHealing, m.Tokens, m.Cache
	lines := []string{
		fmt.Sprintf("jobs_total: %d", m.Jobs.Total),
		"jobs_by_status: " + statusLine(m.Jobs.ByStatus),
		"mttr_mean: " + Seconds(h.MTTRSeconds.Mean),
		"mttr_p95: " + Seconds(h.MTTRSeconds.P95),
		"healing_success_rate: " + Percent(h.SuccessRate),
		"ai_avoided_ratio: " + Percent(h.AIAvoidedRatio),
		"dom_token_reduction: " + Percent(t.DomReductionRatio),
		fmt.Sprintf("dom_tokens: %d -> %d", t.DomRaw, t.DomPruned),
		fmt.Sprintf("llm_tokens_total: %d (in %d, out %d)", t.LLMTotal, t.LLMIn, t.LLMOut),
		"cache_hit_rate: " + Percent(c.HitRate),
		fmt.Sprintf("cache_hits_misses: %d/%d", c.Hits, c.Misses),
	}
	return strings.Join(lines, "\n")
}
