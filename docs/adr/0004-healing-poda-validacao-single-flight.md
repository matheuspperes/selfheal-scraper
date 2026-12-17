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

### 3. Anti prompt-injection (`healing/prompts.py`, version `heal-v1`)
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
