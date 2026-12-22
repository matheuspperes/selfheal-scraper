# ADR 0010 — Snapshot mode: the client sends the page HTML

- **Status:** Accepted
- **Context:** the worker can only open pages reachable by URL. Pages behind a login, a captcha or many clicks are out of
  reach. The client's own automation (Playwright, Selenium...) is already on such a page, inside its session.

## Decision
A new `render_mode: "snapshot"`. The client sends the current HTML of its page; selfheal returns a **validated selector**
and the client goes on in its own session. Everything else is shared with the `http`/`browser` modes: the stored selector is
tried first (a job can succeed without AI), then healing, the single-flight lock, promotion and history reuse.

- **Why HTML and not cookies, credentials or steps.** Sending a session, a password or a click script would make selfheal
  hold secrets and re-drive a site it cannot see, and would break on every captcha or MFA step. The HTML is the one thing
  the healer needs, it is data (no capability), and the client keeps control of its session.
- **Contract.** `POST /jobs` validates a `JobSubmission` (a `JobRequest` plus `snapshot`, required exactly in snapshot mode,
  forbidden otherwise). The HTML is **not** part of `JobRequest`, because `JobRecord.request` is returned by `GET /jobs/{id}`;
  the stored request is a plain `JobRequest`. `snapshot` is `base64(gzip(utf-8 html))`, with one shared encode/decode helper
  in `selfheal_contracts.snapshot`: strict base64, a single gzip member, bounded inflation (it never inflates past the
  limit), UTF-8, domain errors that never quote the payload. Limits: 128 KiB compressed, 3 MiB decompressed. The request
  body limit is 256 KiB for snapshot requests and stays 64 KiB for every other mode. Over a limit: 413; malformed: 422.
- **Storage: a DynamoDB item, not S3.** The snapshot is the item `PK=JOB#<id>`, `SK=SNAPSHOT` (compressed bytes, `ttl` = now +
  1 h), written in the **same transaction** as the job and the idempotency item, so a job never exists without its page. It
  fits the 400 KB item limit, adds no resource, no IAM and no extra request path (S3 would need a bucket, a lifecycle rule, a
  second write that cannot join the transaction, and a presigned or proxied upload). No endpoint returns it, the metrics scan
  filters it out, the compensation for a failed enqueue deletes it, and the worker deletes it when the job reaches any terminal
  state (kept while a retry is scheduled; a failed delete is logged and never changes the outcome). DynamoDB deletes expired
  items late, so the worker checks `ttl` itself: a missing or expired snapshot is the permanent error `SNAPSHOT_UNAVAILABLE`.
- **Idempotency.** gzip bytes are not deterministic, so the request hash includes the sha256 of the **decompressed** HTML. The
  same HTML compressed differently is an idempotent replay; different HTML under the same key is a 409. The hash of the
  other modes is unchanged.
- **No values in the result.** A snapshot job returns `result.data = {}` (with `selectors_used`, `healed_fields` and `llm_fields` as usual):
  the client reads the value on its own page with the selector it got. This also keeps page values out of the job record.
- **Upgrade (v0.4.0, `result.llm_fields`).** The contract models forbid unknown keys, so a client older than v0.4.0
  rejects a response with `llm_fields` (`ApiError`). Upgrade the client together with the server; from v0.4.0 the client
  ignores unknown response fields. Deploy the ingest Lambda before (or with) the worker: the Lambda validates stored job
  records strictly (`app/repo.py`, `get_job`), so an older Lambda fails on records a newer worker wrote.
- **No confirmation delay.** The HTML cannot change and the client already saw the breakage, so a failing stored selector goes
  straight to healing instead of waiting for a second extraction.

## Data protection
Logged-in pages hold personal data, and the LLM is an external service. For snapshot jobs only (other modes are
byte-identical to before):

- **The pruned DOM is masked** before it goes to the LLM, in the pruner's own node tree (not by a regex over HTML): every
  digit becomes `9`, e-mail addresses become a fixed placeholder, formatting is kept (`R$ 1.234,56` -> `R$ 9.999,99`). Text and
  value-like attributes (`value`, `content`, `datetime`, `href`, `aria-*`, `title`, `data-*`) are masked; the attributes
  selectors are built from (`id`, `class`, `name`, `role`, `itemprop`, `type`, `for`, `data-testid`, `data-test`, `data-qa`,
  `data-cy`) keep their digits except runs of six or more. Field-hint matching and the layout fingerprint use the original
  content, so masking changes neither what is protected nor the fingerprint.
  Masking runs **before** any truncation (a cut e-mail address would no longer be recognized), and URLs (`href` and
  other URL-like values) keep only their path: query strings and fragments can carry tokens or percent-encoded e-mails.
- **The validator still runs on the real HTML** inside the worker (the pattern and `near_text` checks need the real values).
  Page excerpts are masked where they leave it: `snippet()` (validator feedback to the LLM and `HEAL_VALIDATED`/`HEAL_*`
  reasons), the extractor's converter errors (`SELECTOR_BROKEN` detail, `JobError.message`, logs) and the text of an unexpected
  exception. Those are the few choke points; the rest of the system never handles page text.
- **Known limits.** Names, addresses and other free text are **not** masked. Digits in `id`/`class`/`name` shorter than six
  are kept. The client-supplied `description` and `expect` are sent as given: do not put real values in them. The LLM
  provider's own terms for data use apply to whatever remains.

## Not supported
**iframes** (removed by the pruner, like in the other modes) and **shadow DOM** (it is not part of the serialized HTML):
the client must send a document that contains the element. Only CSS selectors are produced.

## Alternatives
| Option | Why not |
|---|---|
| Client sends cookies or credentials | selfheal would hold session secrets and still hit captchas/MFA |
| Client sends a click script | fragile, site-specific, and the worker cannot see the page it drives |
| Upload the HTML to S3 | extra resource and IAM, no transactional link to the job, lifecycle to manage |
| Put the HTML inside `JobRequest` | it would be stored in `JobRecord.request` and returned by `GET /jobs/{id}` |
| Mask with a regex over the HTML | breaks markup, cannot tell attributes from text, and could not keep the fingerprint |

## Consequences
- (+) Works on any page the client can reach, with no credentials in selfheal; the stored selector is shared across modes.
- (+) The page is short-lived (1 h, deleted at the end of the job), never returned, never logged.
- (-) The page is still sent (masked) to an external LLM, and masking is heuristic.
- (-) The client pays the upload (up to 128 KiB) and must strip secrets from the `url` it sends (tokens in the query).
  The Python client (`packages/client`) does both for the caller: it removes query, fragment and userinfo from the URL,
  empties script/style/svg/noscript/template content, blanks `data:` URIs and password values, and refuses a page that does
  not fit the limits (`SnapshotTooLargeError`) before sending anything. Page content outside those rules (names, free text,
  tokens in the path or in attributes) is still sent: the data-protection limits above apply unchanged.

## Client-side serialization (`selfheal_client`)
- **Elements are never removed**, only emptied (script, style, svg, noscript, template): removal would shift `:nth-child`, and
  the selector the worker validates must match the same element on the live page.
- **CSS-hidden elements** (computed `display:none` / `visibility:hidden`) are marked `aria-hidden="true"` in the clone, because
  the worker's pruner and validator only recognise inline hiding (`hidden`, `aria-hidden`, `style`). Without it a
  stylesheet-hidden decoy looks visible to the validator. Only the first hidden element of a subtree is marked; a descendant
  that overrides `visibility:visible` inside a hidden ancestor is treated as hidden by the worker (a known limit).
- **The live page is the final judge**: after the job, the client requires each selector to match exactly one visible element
  whose text matches `expect.pattern` (when set) before returning it.
