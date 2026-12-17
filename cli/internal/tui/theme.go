// Package tui contains the selfheal terminal interface: event formatting, metric cards, and the Bubbletea
// models (`watch`). All rendering is a pure function over data, so it can be tested without a terminal.
package tui

import (
	"os"

	"github.com/charmbracelet/lipgloss"
	"github.com/selfheal/contracts"
)

// Theme centralizes the styles. With NO_COLOR (or plain=true) no color/bold style is applied: text only.
type Theme struct {
	plain bool
}

// NewTheme creates the theme; plain=true turns off colors and bold.
func NewTheme(plain bool) Theme { return Theme{plain: plain} }

// ThemeFromEnv honors the https://no-color.org convention (NO_COLOR variable set and non-empty).
func ThemeFromEnv(getenv func(string) string) Theme {
	if getenv == nil {
		getenv = os.Getenv
	}
	return NewTheme(getenv("NO_COLOR") != "")
}

// Plain reports whether the theme is monochrome.
func (t Theme) Plain() bool { return t.plain }

func (t Theme) style(color string, bold bool) lipgloss.Style {
	s := lipgloss.NewStyle()
	if t.plain {
		return s
	}
	s = s.Foreground(lipgloss.Color(color))
	if bold {
		s = s.Bold(true)
	}
	return s
}

// Red is the error/breakage style.
func (t Theme) Red() lipgloss.Style { return t.style("9", true) }

// Green is the success style.
func (t Theme) Green() lipgloss.Style { return t.style("10", true) }

// Yellow is the warning/retry style.
func (t Theme) Yellow() lipgloss.Style { return t.style("11", false) }

// Blue is the reuse style (cache/AI avoided).
func (t Theme) Blue() lipgloss.Style { return t.style("12", false) }

// Cyan is the information style (pruning).
func (t Theme) Cyan() lipgloss.Style { return t.style("14", false) }

// Dim is the secondary text style.
func (t Theme) Dim() lipgloss.Style { return t.style("8", false) }

// Bold is the emphasis style.
func (t Theme) Bold() lipgloss.Style {
	if t.plain {
		return lipgloss.NewStyle()
	}
	return lipgloss.NewStyle().Bold(true)
}

// Box draws a bordered panel (the border stays in plain mode; only the colors go away).
func (t Theme) Box(width int) lipgloss.Style {
	s := lipgloss.NewStyle().Border(lipgloss.RoundedBorder()).Padding(0, 1)
	if width > 0 {
		s = s.Width(width)
	}
	if !t.plain {
		s = s.BorderForeground(lipgloss.Color("8"))
	}
	return s
}

// EventStyle returns the style of an event (SELECTOR_BROKEN red, HEAL_VALIDATED green...).
func (t Theme) EventStyle(e contracts.JobEvent) lipgloss.Style {
	switch e.Type {
	case contracts.EventSelectorBroken, contracts.EventJobFailed:
		return t.Red()
	case contracts.EventHealValidated:
		if valid, ok := e.Payload["valid"].(bool); ok && !valid {
			return t.Yellow()
		}
		return t.Green()
	case contracts.EventSelectorPromoted, contracts.EventJobSucceeded:
		return t.Green()
	case contracts.EventHealAttempt, contracts.EventRetryScheduled:
		return t.Yellow()
	case contracts.EventDomPruned:
		return t.Cyan()
	case contracts.EventCacheHit, contracts.EventHealDeduped:
		return t.Blue()
	case contracts.EventCacheMiss, contracts.EventDuplicateIgnored:
		return t.Dim()
	default:
		return lipgloss.NewStyle()
	}
}
