package tui

import (
	"fmt"
	"strings"

	"github.com/selfheal/contracts"
)

// Arrow returns the event's state symbol (timeline state arrows).
func Arrow(e contracts.JobEvent) string {
	switch e.Type {
	case contracts.EventSelectorBroken, contracts.EventJobFailed:
		return "✗"
	case contracts.EventHealValidated:
		if valid, ok := e.Payload["valid"].(bool); ok && !valid {
			return "↺"
		}
		return "✓"
	case contracts.EventSelectorPromoted, contracts.EventJobSucceeded:
		return "✓"
	case contracts.EventHealAttempt, contracts.EventRetryScheduled:
		return "↻"
	case contracts.EventCacheHit, contracts.EventHealDeduped:
		return "⚡"
	default:
		return "▸"
	}
}

// Summary condenses the event payload into a short phrase (no secrets: the payload is already sanitized by the worker).
func Summary(e contracts.JobEvent) string {
	p := e.Payload
	field := Str(p, "field")
	switch e.Type {
	case contracts.EventSelectorBroken:
		return join(field, quote(Str(p, "selector")), Str(p, "reason"))
	case contracts.EventDomPruned:
		raw, pruned := Num(p, "dom_tokens_raw"), Num(p, "dom_tokens_pruned")
		return join(field, fmt.Sprintf("%d → %d tokens (−%.1f%%)", int(raw), int(pruned), Pct(raw, pruned)))
	case contracts.EventHealAttempt:
		return join(field, fmt.Sprintf("#%d", int(Num(p, "attempt"))), Str(p, "model"),
			fmt.Sprintf("%d/%d tokens", int(Num(p, "tokens_in")), int(Num(p, "tokens_out"))), fmt.Sprintf("%dms", int(Num(p, "latency_ms"))))
	case contracts.EventHealValidated:
		verdict := "válido"
		if valid, ok := p["valid"].(bool); ok && !valid {
			verdict = "rejeitado: " + Str(p, "reasons")
		}
		return join(field, quote(Str(p, "selector")), verdict)
	case contracts.EventSelectorPromoted:
		return join(field, fmt.Sprintf("v%d → v%d", int(Num(p, "previous_version")), int(Num(p, "version"))), quote(Str(p, "selector")))
	case contracts.EventCacheHit:
		if r := Str(p, "reason"); r != "" {
			return join(field, fmt.Sprintf("v%d", int(Num(p, "version"))), r)
		}
		return join(field, fmt.Sprintf("v%d", int(Num(p, "version"))), Str(p, "layer"))
	case contracts.EventHealDeduped:
		return join(field, fmt.Sprintf("v%d (esperou o líder)", int(Num(p, "version"))))
	case contracts.EventJobFailed:
		return join(Str(p, "code"))
	case contracts.EventJobSucceeded:
		return join(Str(p, "status"), healed(Str(p, "healed_fields")))
	case contracts.EventRetryScheduled:
		return join(Str(p, "code"), Str(p, "reason"))
	default:
		return join(field)
	}
}

func healed(fields string) string {
	if fields == "" {
		return ""
	}
	return "curados: " + fields
}

// FormatEvent builds the timeline line: "15:04:05 ✗ SELECTOR_BROKEN  price '...'".
func FormatEvent(e contracts.JobEvent, th Theme) string {
	typ := fmt.Sprintf("%-18s", e.Type)
	line := fmt.Sprintf("%s %s %s %s", e.TS.UTC().Format("15:04:05"), Arrow(e), typ, Summary(e))
	return th.EventStyle(e).Render(strings.TrimRight(line, " "))
}

// Str reads a string from the payload ("" if absent or of another type).
func Str(p map[string]any, key string) string {
	if v, ok := p[key].(string); ok {
		return v
	}
	return ""
}

// Num reads a number from the payload (JSON decodes numbers as float64).
func Num(p map[string]any, key string) float64 {
	if v, ok := p[key].(float64); ok {
		return v
	}
	return 0
}

// Pct is the percentage reduction from raw to pruned.
func Pct(raw, pruned float64) float64 {
	if raw <= 0 {
		return 0
	}
	return (1 - pruned/raw) * 100
}

func quote(s string) string {
	if s == "" {
		return ""
	}
	return "'" + s + "'"
}

func join(parts ...string) string {
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p != "" {
			out = append(out, p)
		}
	}
	return strings.Join(out, "  ")
}
