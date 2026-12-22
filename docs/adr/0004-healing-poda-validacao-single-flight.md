# ADR 0004 — Healing: DOM pruning, deterministic validation and single-flight

- **Status:** Accepted (Sprint 3, part 1)
- **Context:** when a selector breaks, using an LLM to propose another one is expensive (tokens, free-tier rate limit) and
  dangerous (the HTML is untrusted content). The AI must be the **last** resort, used **once** per breakage, and its
  result must be **verified** by deterministic code before it reaches production.

## Decisions

### 1. Pruning (`healing/pruner.py`) — pure function
Removes script/style/noscript/svg/iframe/link/meta/template/head, comments, hidden elements and useless attributes
(`style`, `on*`, tracking `data-*`); keeps `id`, `class`, `name`, `role`, `itemprop`, `aria-*`, `data-testid`,
short `href`. Collapses whitespace, truncates long texts, discards subtrees without text, limits depth/size and
collapses repeated lists.
**Guarantee:** a node whose text/attributes contain a `field_hint` is *protected* and is never removed, truncated or flattened
(property test with random HTML). The **fingerprint** is the sha256 of the tag structure + normalized classes
(no text, no hash-like classes, identical siblings collapsed): equal across pages of the same layout, different across
layouts. Tokens = ⌈characters / 4⌉, applied equally to the raw and the pruned DOM (a heuristic; the *real* consumption comes from the API).

### 2. Deterministic validation (`healing/validator.py`) — the AI is never the final word
A selector is only promoted if: it is valid, non-brittle CSS (hash-like class/id, deep `nth-*`, long path, `:contains`,
list), it matches **exactly 1** element of the **full** DOM, the element is visible and is not `html/body`, the text converts to
the type and passes Pydantic validation (same function as the extractor) and appears in the page's visible text (cross-check).
When the field sets `expect`, the text must also match `expect.pattern` (enforced by the extractor itself, which the validator
calls) and `expect.near_text` must be the label next to the element (see section 6).

### 3. Anti prompt-injection (`healing/prompts.py`, version `heal-v3`, prompt in English)
DOM between delimiters with a random **nonce**; `<<<`/`>>>` inside the DOM are neutralized; explicit instructions to
treat the DOM as data and answer with JSON only; comments/scripts/hidden elements are already gone after pruning; page quotes in the
feedback are truncated and sanitized. The defense that really matters is validation: a selector that "obeys" the attack
(`body`) is rejected by the validator.

### 4. Cache-first and single-flight (`healing/service.py`, `healing/lock.py`)
1. **Reuse (a):** is there a usable selector that is **newer** or has the **same `dom_fingerprint`** and that **validates on the current
   DOM**? → reuse it, without AI (`CACHE_HIT`, `reason=healed_by_peer`).
2. **Single-flight (b):** lock per `(domain, page_type, field)` in the `selectors` table (SK `HEALLOCK#<field>`), acquired with a
   conditional `PutItem` (`attribute_not_exists(PK) OR expires_at < :now`) and lease renewed on each attempt. Only the leader
   calls the LLM; followers wait for the promotion and reuse it (`HEAL_DEDUPED`). If the leader exhausts its attempts, it writes
   `FAILED` with a cooldown: the others fail fast, **without** repeating the AI call.
3. **Promotion:** `TransactWriteItems` (Put V(n+1) ACTIVE, `source=llm`, `dom_fingerprint` + Update of the previous one → `RETIRED`).
   Losing the race becomes `PromotionConflictError` and the leader adopts the peer's selector.

### 5. LLM (`llm/`)
`LLMProvider.generate_structured(prompt, schema) -> (parsed, usage)`; Gemini (`google-genai`) and Groq (official SDK);
output validated by Pydantic (`extra=forbid`); `usage` with the **real** tokens from the response; `ManagedProvider` applies
token-bucket rate limiting (RPM and TPM), retry with equal-jitter backoff and honors `Retry-After`. An empty `LLM_PROVIDER` turns
healing off. The default limits (RPM/TPM) are approximations of the free tier: **check the ones for your account** (`LLM_RPM`, `LLM_TPM`).

## Recorded pitfall
boto3's `resource.meta.client` already serializes Python ↔ DynamoDB types. Passing already-serialized values
(`{"S": ...}`) to `transact_write_items` causes double serialization (fails in moto and on AWS). Use plain Python values.

### 6. The description guides, code validates (`FieldSpec.description` / `FieldSpec.expect`)
The LLM only sees a field's name and type, so on a page with "Saldo R$ 1.234,56" and "Limite R$ 5.000,00" either element
passes validation. The client may add a free-text `description` and an `expect` with a `pattern` and/or a `near_text`.
Rule: **the description only guides the LLM; anything that must be true is checked by code.**
- `pattern` is compiled and matched with pydantic's Rust regex engine (linear time, no ReDoS) and rejected at the API if
  it does not compile. It is enforced on every extraction (a mismatch is `invalid_value`, so the selector counts as broken)
  and again by the validator.
- `near_text` is checked by the validator only: on visible text, the label must be in the nearest text block that precedes
  the element inside the nearest ancestor with text outside it (or the nearest following block if nothing precedes it).
- The description and expectations come from the API client: the prompt collapses them to one line, neutralizes `<<<`/`>>>`
  and states they never override the security or output rules. One short `:nth-child`/`:nth-of-type` is allowed only when
  the description asks for an item by position, or when the description/label identifies the element among repeated
  siblings with identical tags and classes and no distinguishing attribute (prompt `heal-v3`; the `:nth` goes on the
  repeated container). When a selector matches several elements, the validator feedback says which match (in document
  order) passes visibility, `pattern` and `near_text` on its own, if exactly one does; it is only a hint.
  Likewise, when a proposal is brittle, matches nothing or is invalid CSS, the feedback may name a shorter piece of
  that same proposal that passes every check (same element; with nothing matched, only when `near_text` is set).
  It is also only a hint: code never promotes a selector the LLM did not propose.
- Limits: position is **not** verified (the validator cannot know "second"); `near_text` is not re-checked on normal
  extractions, so a label that changes while the selector still matches is not noticed until healing runs; a label split across
  tags (`Sal<b>do</b>`) is not recognized. Punctuation-only blocks (`:`, `|`) and lone currency markers (`R$`) between label and
  value are ignored, but a block with digits (another value) is not. `near_text` is a "contains" match: `Saldo` also
  accepts the label `Saldo bloqueado`; use a more specific label or the `pattern`.
- The idempotency hash of `POST /jobs` excludes unset optional members, so requests that do not use the new fields keep the hash
  they had before.

## Consequences
- AI cost ≈ 1 call per (domain, page type, field) per layout breakage, not per job.
- The AI can be *confidently wrong*; that is why promotion requires validation and `confidence` is informational only.
- The worker's IAM (least privilege) is still pending in Terraform and now also needs
  `dynamodb:TransactWriteItems/DeleteItem` on the `selectors` table.

## Integration and metrics (part 2)
- `processor` captures the confirmed breakage, heals field by field and **reuses the already-downloaded page** to re-extract; `HEALED`
  if healed, `FAILED/HEAL_EXHAUSTED` + `Action.DLQ` (message copied to the DLQ, job already terminal) if exhausted. LLM errors:
  transient → retry with backoff (`LLM_UNAVAILABLE`); permanent → `FAILED/LLM_ERROR` without retry.
- `max_heal_attempts=0` or no provider preserves the Sprint 2 behavior (`SELECTOR_BROKEN`).
- Metrics aggregated in the Lambda from the events (`selfheal_contracts.metrics`, formulas in `docs/metrics.md`).
