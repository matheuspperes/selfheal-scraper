# ADR 0007 — DOM pruning before calling the LLM

- **Status:** Accepted (Sprint 3)
- **Context:** cost (tokens, free-tier quota, latency) and risk (prompt injection) grow with the size of the HTML.
  Real pages have tens of thousands of tokens of scripts, styles and irrelevant markup.

## Decision
`prune_dom(html, field_hints, max_chars)` is a **pure function** that:
1. removes `script/style/svg/iframe/head/...`, comments, tracking attributes and hidden elements;
2. keeps only attributes useful for selectors (`id`, `class`, `name`, `data-testid`, `aria-*`, `role`, `itemprop`...);
3. collapses whitespace, truncates long texts, discards subtrees without text and collapses repeated lists;
4. respects a budget (`HEAL_MAX_DOM_CHARS`, 12,000 characters) and a maximum depth. The budget applies to *unprotected*
   content: protected nodes (below) are never dropped, so the output can exceed it when many of them match;
5. **protects** nodes whose text/attributes match `field_hints` (the field name and the `expect.near_text` label): they are
   never removed, truncated or flattened;
6. with `expect.near_text`, also protects the label's **neighbourhood**, because the value sits next to the label and not
   inside it: the content inside the label's element and the adjacent siblings in the smallest enclosing element that has other
   text (dl, table row, flat spans, a card with a separate `R$` span, label after the value). This is capped (a quarter of
   the budget overall, 500 characters per label match), so a label repeated many times or a huge container cannot defeat
   the size limit. Without `near_text` the output is unchanged;
7. optionally **masks** personal data in the rendered DOM (snapshot jobs only, see [ADR 0010](0010-snapshot-mode.md)).

The pruned DOM only feeds the **proposal**. **Validation is always on the full DOM**, so aggressive pruning at worst lowers the
hit rate, never correctness. The content goes between delimiters with a *nonce* and is neutralized
(`neutralize`), with anti-injection instructions in the *system prompt*.

## Measurement
`make bench-pruning` (fails if the aggregate reduction is < 85%): on the demo-target v2 layout, ~10.6k → ~240 tokens
(≈ 97.8%). The v1 layout is a minimal page (< 500 tokens) and there is almost nothing to prune. For real pages use
`--html file.html`. The token estimate is `chars/4`; the provider's **real** tokens are recorded in `HEAL_ATTEMPT`.

## Alternatives
| Option | Why not |
|---|---|
| Send the whole HTML | expensive, slow, blows the free-tier TPM, larger injection surface |
| Only the snippet around the last selector | when the layout changes, the field's location changes too |
| Embeddings/RAG over the DOM | complexity and cost with no gain for product pages |
| Truncate by size | may cut off exactly the target field |

## Consequences
- (+) ≥ 85% fewer tokens with a tested guarantee that the target field survives.
- (−) Pruning heuristics need review when new patterns appear (SPAs with *shadow DOM*, for example).
