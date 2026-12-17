package api

import "github.com/selfheal/contracts"

// EventsPage is the response of GET /jobs/{id}/events. NextAfter is the cursor of the last event seen.
type EventsPage struct {
	JobID     string               `json:"job_id"`
	Events    []contracts.JobEvent `json:"events"`
	NextAfter string               `json:"next_after"`
}

// MetricsSummary mirrors GET /metrics/summary (docs/metrics.md). Ratios without a denominator arrive as null.
type MetricsSummary struct {
	GeneratedAt string `json:"generated_at"`
	Scan        struct {
		Items     int  `json:"items"`
		Truncated bool `json:"truncated"`
	} `json:"scan"`
	Jobs struct {
		Total    int            `json:"total"`
		ByStatus map[string]int `json:"by_status"`
	} `json:"jobs"`
	SelectorHealing struct {
		Broken         int      `json:"broken"`
		Resolved       int      `json:"resolved"`
		Promoted       int      `json:"promoted"`
		Deduped        int      `json:"deduped"`
		Reused         int      `json:"reused"`
		LLMAttempts    int      `json:"llm_attempts"`
		SuccessRate    *float64 `json:"success_rate"`
		AIAvoidedRatio *float64 `json:"ai_avoided_ratio"`
		MTTRSeconds    struct {
			Mean    *float64 `json:"mean"`
			P95     *float64 `json:"p95"`
			Samples int      `json:"samples"`
		} `json:"mttr_seconds"`
	} `json:"selector_healing"`
	Tokens struct {
		DomRaw            int      `json:"dom_raw"`
		DomPruned         int      `json:"dom_pruned"`
		DomReductionRatio *float64 `json:"dom_reduction_ratio"`
		LLMIn             int      `json:"llm_in"`
		LLMOut            int      `json:"llm_out"`
		LLMTotal          int      `json:"llm_total"`
		LLMPerPromotion   *float64 `json:"llm_per_promotion"`
	} `json:"tokens"`
	Cache struct {
		Hits    int      `json:"hits"`
		Misses  int      `json:"misses"`
		HitRate *float64 `json:"hit_rate"`
	} `json:"cache"`
}
