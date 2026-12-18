# ADR 0006 — Versioned selector cache with layout fingerprint

- **Status:** Accepted (Sprints 2–3)
- **Context:** every job for the same site uses the same selectors. Calling the AI on every page would be expensive and slow; but a
  blind cache may serve a selector that is no longer valid. We need to reuse heals **without trusting blindly**.

## Decision
- `selectors` table: `PK=SEL#<domain>#<page_type>`, `SK=FIELD#<name>#V<n>`. Each version stores `status`
  (`ACTIVE|SUSPECT|BROKEN|RETIRED`), `source` (`seed|llm`), `confidence`, counters and `dom_fingerprint`.
- Two-layer reads: worker memory (TTL 5 s) → DynamoDB. `CACHE_HIT/CACHE_MISS` events with the layer.
- **Fingerprint** = sha256 of the tag structure + normalized classes, ignoring text, *hash-like* classes
  (CSS-in-JS) and sibling repetitions. Stable across products of the same layout; changes when the layout changes.
- **Reuse rule in healing:** a selector is only reused if (a) it is newer than the broken one **or** has the same
  fingerprint, **and** (b) it **validates on the current DOM** (1 match, visible, correct type). Reuse emits
  `CACHE_HIT reason=healed_by_peer` — never an AI call.
- **History reuse (layout rotation):** when the site goes back to a layout seen before, the leader (under the
  single-flight lock, only if reuse is allowed) scans the field's last versions for one whose `dom_fingerprint` equals
  the current page's (any status, skipping the failing selector; at most 5 distinct candidates). The first that
  validates on the current DOM is re-promoted as a **new** version `V(n+1)` through the normal transactional promotion
  — never re-activated in place. Emits `CACHE_HIT reason=fingerprint_history`, counts as `reused`, no AI call.
- Atomic promotion (`TransactWriteItems`: Put `V(n+1)` + Update old → `RETIRED`) with a version condition; a conflict
  means another worker already healed, so we adopt its selector (`HEAL_DEDUPED`).

## Alternatives
| Option | Why not |
|---|---|
| In-memory cache only | every worker would pay for the AI again; lost after a restart |
| Key by URL | every product would be a *miss*; the layout is what matters |
| Fingerprint by hash of the whole HTML | changes with every price/stock update: never reuses |
| Trust the cache without validating | a partial layout or A/B test would silently serve a wrong selector |

## Consequences
- (+) 2nd job with the same layout: zero AI (proven in `test_second_job_with_same_fingerprint_does_not_call_the_ai`).
- (+) Versioned history: auditable and reversible.
- (−) The fingerprint may collide on structurally identical pages with different semantics; validation on the current DOM is the safety net.
- (−) The lock item (`HEALLOCK#`) and TTL require a reasonable clock on the workers.
