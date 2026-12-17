package tui

import (
	"sort"

	"github.com/selfheal/contracts"
)

// Swap is the selector swap of a field: what broke and what healing promoted.
type Swap struct {
	Field    string
	Old, New string
	Version  int  // promoted version (0 = not promoted yet)
	Reused   bool // true when the selector came from cache/another worker's heal (no AI)
}

// Insights is the summary derived from events, shown in the side panel.
type Insights struct {
	Swaps         []Swap
	DomRaw        int // estimated tokens of the raw DOM
	DomPruned     int // estimated tokens sent to the LLM
	DomSaved      int
	DomSavedPct   float64
	LLMIn, LLMOut int
	Attempts      int
	AIAvoided     int // resolutions without an AI call (CACHE_HIT with reason / HEAL_DEDUPED)
}

// Derive computes Insights from the events already received.
func Derive(events []contracts.JobEvent) Insights {
	var in Insights
	swaps := map[string]*Swap{}
	get := func(field string) *Swap {
		if s, ok := swaps[field]; ok {
			return s
		}
		s := &Swap{Field: field}
		swaps[field] = s
		return s
	}
	for _, e := range events {
		p, field := e.Payload, Str(e.Payload, "field")
		switch e.Type {
		case contracts.EventSelectorBroken:
			get(field).Old = Str(p, "selector")
		case contracts.EventDomPruned:
			in.DomRaw += int(Num(p, "dom_tokens_raw"))
			in.DomPruned += int(Num(p, "dom_tokens_pruned"))
		case contracts.EventHealAttempt:
			in.Attempts++
			in.LLMIn += int(Num(p, "tokens_in"))
			in.LLMOut += int(Num(p, "tokens_out"))
		case contracts.EventSelectorPromoted:
			s := get(field)
			s.New, s.Version = Str(p, "selector"), int(Num(p, "version"))
			if s.Old == "" {
				s.Old = "(anterior)"
			}
		case contracts.EventCacheHit:
			if Str(p, "reason") != "" {
				s := get(field)
				s.Version, s.Reused = int(Num(p, "version")), true
				in.AIAvoided++
			}
		case contracts.EventHealDeduped:
			s := get(field)
			s.Version, s.Reused = int(Num(p, "version")), true
			in.AIAvoided++
		}
	}
	in.DomSaved = in.DomRaw - in.DomPruned
	in.DomSavedPct = Pct(float64(in.DomRaw), float64(in.DomPruned))
	for _, s := range swaps {
		if s.Old != "" || s.New != "" || s.Reused {
			in.Swaps = append(in.Swaps, *s)
		}
	}
	sort.Slice(in.Swaps, func(i, j int) bool { return in.Swaps[i].Field < in.Swaps[j].Field })
	return in
}

// stage: lifecycle milestones used in the progress bar.
var stage = map[contracts.EventType]int{
	contracts.EventJobEnqueued:      1,
	contracts.EventJobStarted:       2,
	contracts.EventSelectorBroken:   3,
	contracts.EventDomPruned:        4,
	contracts.EventHealAttempt:      5,
	contracts.EventHealValidated:    6,
	contracts.EventSelectorPromoted: 7,
	contracts.EventJobSucceeded:     8,
	contracts.EventJobFailed:        8,
}

const stageTotal = 8

// Progress returns 0..1: the furthest milestone seen so far; terminal job = 1.
func Progress(events []contracts.JobEvent, job *contracts.JobRecord) float64 {
	if job != nil && job.Status.IsTerminal() {
		return 1
	}
	best := 0
	for _, e := range events {
		if s := stage[e.Type]; s > best {
			best = s
		}
	}
	return float64(best) / stageTotal
}
