# Métricas (`GET /metrics/summary`)

Calculadas pela Lambda a partir dos **eventos** dos jobs (`selfheal_contracts.metrics.summarize`, função pura e testada).
O worker também mantém contadores do próprio processo (`worker.observability.metrics.HealMetrics`), logados como
`heal_metrics` (JSON, com `trace_id` quando há job em contexto).

## Convenções
- **Par** = `(job_id, campo)`. Reentregas/retentativas do mesmo job não inflam as contagens.
- **quebrado** = par com evento `SELECTOR_BROKEN`.
- **resolvido** = par quebrado com uma resolução **posterior ou igual** à quebra:
  `SELECTOR_PROMOTED` (a IA curou), `HEAL_DEDUPED` (esperou o líder do single-flight) ou `CACHE_HIT` com `reason`
  (reutilizou a cura de outro worker).
- Tokens de DOM usam a estimativa `chars/4` (eventos `DOM_PRUNED`); tokens de LLM são os **reais** informados pelo provedor
  (`HEAL_ATTEMPT.tokens_in/out`). Sem estimativa de tokens, a redução cai para bytes.

## Fórmulas
| Campo | Fórmula |
|---|---|
| `selector_healing.mttr_seconds.mean` | média de `(ts_resolução − ts_1ª_quebra)` dos pares resolvidos |
| `selector_healing.mttr_seconds.p95` | percentil 95 *nearest-rank*: `x[ceil(0,95·n)]` da lista ordenada |
| `selector_healing.success_rate` | `resolvidos / quebrados` |
| `selector_healing.ai_avoided_ratio` | `(deduped + reused) / (promoted + deduped + reused)` — resoluções sem nova chamada de IA |
| `tokens.dom_reduction_ratio` | `1 − Σ dom_tokens_pruned / Σ dom_tokens_raw` (agregado, **não** média de razões) |
| `tokens.llm_total` | `Σ tokens_in + Σ tokens_out` dos `HEAL_ATTEMPT` (inclui tentativas rejeitadas) |
| `tokens.llm_per_promotion` | `llm_total / promoted` |
| `cache.hit_rate` | `hits / (hits + misses)`; só *lookups* (`CACHE_HIT` sem `reason` e `CACHE_MISS`) |

Razões sem denominador (nada medido ainda) valem `null`, nunca 0. `scan.truncated=true` indica que a varredura atingiu o
limite e os números são parciais.

## Limites conhecidos
- A agregação é um `Scan` limitado (adequado a demo/free tier). Em volume real, trocar por contadores incrementais
  (DynamoDB Streams → agregados) mantendo estas mesmas definições.
- `HEAL_EXHAUSTED` conta como quebrado e **não** resolvido, derrubando `success_rate`; o cooldown evita que isso se repita
  por job (um par por job).
