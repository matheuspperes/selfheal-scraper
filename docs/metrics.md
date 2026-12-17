# Metrics (`GET /metrics/summary`)

Computed by the Lambda from the jobs' **events** (`selfheal_contracts.metrics.summarize`, a pure, tested function).
The worker also keeps its own process-level counters (`worker.observability.metrics.HealMetrics`), logged as
`heal_metrics` (JSON, with `trace_id` when a job is in context).

## Conventions
- **Pair** = `(job_id, field)`. Redeliveries/retries of the same job do not inflate the counts.
- **broken** = pair with a `SELECTOR_BROKEN` event.
- **resolved** = broken pair with a resolution **after or at the same time as** the breakage:
  `SELECTOR_PROMOTED` (AI healed it), `HEAL_DEDUPED` (waited for the single-flight leader) or `CACHE_HIT` with `reason`
  (reused another worker's healing).
- DOM tokens use the `chars/4` estimate (`DOM_PRUNED` events); LLM tokens are the **real** ones reported by the provider
  (`HEAL_ATTEMPT.tokens_in/out`). Without a token estimate, the reduction falls back to bytes.

## Formulas
| Field | Formula |
|---|---|
| `selector_healing.mttr_seconds.mean` | mean of `(resolution_ts − first_breakage_ts)` over resolved pairs |
| `selector_healing.mttr_seconds.p95` | *nearest-rank* 95th percentile: `x[ceil(0.95·n)]` of the sorted list |
| `selector_healing.success_rate` | `resolved / broken` |
| `selector_healing.ai_avoided_ratio` | `(deduped + reused) / (promoted + deduped + reused)` — resolutions without a new AI call |
| `tokens.dom_reduction_ratio` | `1 − Σ dom_tokens_pruned / Σ dom_tokens_raw` (aggregate, **not** a mean of ratios) |
| `tokens.llm_total` | `Σ tokens_in + Σ tokens_out` of the `HEAL_ATTEMPT`s (includes rejected attempts) |
| `tokens.llm_per_promotion` | `llm_total / promoted` |
| `cache.hit_rate` | `hits / (hits + misses)`; lookups only (`CACHE_HIT` without `reason` and `CACHE_MISS`) |

Ratios without a denominator (nothing measured yet) are `null`, never 0. `scan.truncated=true` indicates the scan hit the
limit and the numbers are partial.

## Known limits
- Aggregation is a bounded `Scan` (fine for a demo/free tier). At real volume, replace it with incremental counters
  (DynamoDB Streams → aggregates) keeping these same definitions.
- `HEAL_EXHAUSTED` counts as broken and **not** resolved, dragging down `success_rate`; the cooldown prevents this from repeating
  per job (one pair per job).
