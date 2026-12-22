# Usage guide and reference (selfheal)

An event-driven scraping engine that **heals itself** when the page layout changes: the worker detects the broken
selector, prunes the DOM, triggers an agent (LangGraph) that proposes a new selector, validates it deterministically
and promotes the result to the cache. Target cost: **R$ 0** (AWS Always Free + LocalStack + free LLM).

```
CLI (Go) ──HTTPS+x-api-key──▶ Lambda Function URL ──▶ SQS (+DLQ) ──▶ Worker 
                                   │                                     │
                                   └────────────▶ DynamoDB ◀─────────────┘
                                                  jobs / selectors      ──▶ demo-target (FastAPI v1/v2)
```

## Structure

```
packages/contracts/   JSON schemas (generated), Pydantic models, Go structs, valid/invalid examples
services/ingest_lambda/   API (POST /jobs, GET /jobs/{id}[/events], GET /metrics/summary, GET /healthz)
services/demo_target/     fictional store with v1/v2 layout, /admin/layout and /admin/chaos
packages/client/        selfheal_client: snapshot-mode client for a Playwright page
examples/                scenario scripts (real_scenario, authenticated_workflow)
services/worker/          SQS consumer: state machine, fetcher, extractor, selector cache, events
infra/terraform/          modules/{queue,storage,ingest_lambda,observability} + envs/{localstack,aws}
docs/adr/                 architecture decisions
```

## Quickstart (LocalStack, zero cost)

Prerequisites: Docker, Terraform ≥ 1.6, Python 3.12+, Go 1.22+.
**Windows:** follow [docs/WINDOWS.md](docs/WINDOWS.md) (WSL2 + `make`, or native PowerShell with `.\tasks.ps1 <task>`).

```bash
cp .env.example .env
make install-dev            # Python dependencies (dev)
make up                     # LocalStack + demo-target
make tf-local-init
make tf-local-apply         # packages the Lambda and provisions SQS/DLQ/DynamoDB/SSM/Lambda; prints SELFHEAL_API_URL
```

Testing the API:

```bash
export API=$(terraform -chdir=infra/terraform/envs/localstack output -raw function_url)   # ...no trailing slash
export KEY=selfheal-local-dev-key

curl -s "$API/healthz"
curl -s -X POST "$API/jobs" -H "x-api-key: $KEY" -H 'content-type: application/json' -d '{
  "schema_version":"1.0",
  "idempotency_key":"demo-product-1-0000001",
  "target":{"url":"http://demo-target:8080/product/1","domain":"demo-target","page_type":"product_detail","render_mode":"http"},
  "extraction_spec":{"fields":[{"name":"title","type":"string"},{"name":"price","type":"decimal"}]}
}'                                                                # 202; repeating => 200 with the same job_id
curl -s "$API/jobs/<job_id>" -H "x-api-key: $KEY"
curl -s "$API/jobs/<job_id>/events" -H "x-api-key: $KEY"
curl -s "$API/metrics/summary" -H "x-api-key: $KEY"
```

Switching the target's layout (causes selectors to break):

```bash
curl -s -X POST localhost:8080/admin/layout -H 'content-type: application/json' -d '{"version":"v2"}'
curl -s -X POST localhost:8080/admin/chaos  -H 'content-type: application/json' -d '{"enabled":true,"every_n":3}'  # 503 every 3 requests
```

## Worker (Sprint 2)

```bash
make tf-local-apply         # creates the queue, DLQ and tables (if they do not exist yet)
make seed                   # seeds the demo-target v1 selectors (idempotent)
make worker-up              # starts the worker in compose;  make worker-logs  shows the JSON logs
```

Then send a job through the API (see above) with `"domain":"demo-target"`, `"page_type":"product_detail"` and the fields
`title` (string), `price` (decimal) and `in_stock` (boolean, optional). With the v2 layout active the job ends in
`FAILED` with `error.code = SELECTOR_BROKEN`; to re-enable it, go back to v1 and run `make seed` again (creates the next selector version).
Stopping with `make worker-down` sends SIGTERM: the worker finishes in-flight jobs (up to 30 s) before exiting.

Configuration via environment variables (see `services/worker/src/worker/config.py`): `JOBS_TABLE`, `SELECTORS_TABLE`,
`QUEUE_URL`, `DLQ_URL`, `MAX_CONCURRENCY`, `BACKOFF_BASE_SECONDS`, `LEASE_SECONDS`, `USER_AGENT`, ...

## CLI (`cli/`, Go)

```bash
make cli-build                      # 1st run does `go mod tidy` and generates cli/go.sum (commit it); binary in cli/dist/
export SELFHEAL_API_URL=...  SELFHEAL_API_KEY=...      # or ~/.config/selfheal/config.yaml (api_url, api_key)
selfheal demo switch-layout v1                         # demo-target (SELFHEAL_DEMO_URL, default http://localhost:8080)
selfheal run --url http://demo-target:8080/product/1 --page-type product_detail \
             --field title:string --field price:decimal --wait
selfheal demo switch-layout v2 && selfheal run ... --wait   # HEALED
selfheal watch <job_id>             # live timeline + "old → new selector / tokens saved" panel
selfheal logs <job_id> -f | status <job_id> | metrics [--json] | config | version
```

Configuration precedence: **flags > env > file**. The key is masked in `config` and redacted from any error.
Without a TTY (CI/pipe) `watch`, `metrics` and `status` fall back to plain output; `--json` is available; `NO_COLOR` is respected.
Exit codes: `0` ok · `1` error · `2` invalid usage/config · `3` job `FAILED` · `4` `--wait` timed out.
Tests: `make cli-test` (httptest + teatest, `-race`) · lint: `make cli-lint` · binaries: `make cli-build-all`.

## Agentic healing (Sprint 3)

When a field's selector breaks (confirmed by two extractions), the worker prunes the DOM (`prune_dom`), asks the LLM
for a proposal, **validates it deterministically** on the full DOM and only then promotes it (new `ACTIVE` version, `source=llm`).
The job ends `HEALED` (`result.healed_fields`, with `result.llm_fields` for the ones the LLM actually proposed; the others
were reused from the selector history or a concurrent job, with no LLM call); if the graph exhausts its attempts, it ends `FAILED/HEAL_EXHAUSTED` and the
message is copied to the DLQ. The 2nd job with the same layout (same fingerprint) uses the healed selector: **no AI call**.
Events: `DOM_PRUNED`, `HEAL_ATTEMPT`, `HEAL_VALIDATED`, `SELECTOR_PROMOTED` (+ `CACHE_HIT reason=healed_by_peer`, `HEAL_DEDUPED`).

```bash
make bench-pruning     # pruning token reduction (target ≥ 85%)
make test-live-llm     # opt-in: v1→v2 healing with the real LLM (requires LLM_PROVIDER + key in .env)
curl -H "x-api-key: $SELFHEAL_API_KEY" "$SELFHEAL_API_URL/metrics/summary"   # Function URL (terraform output)
```

Metrics (`/metrics/summary`, formulas in [docs/metrics.md](docs/metrics.md)): mean/p95 MTTR, % token reduction,
cache hit rate, healing success rate and total tokens.

Configuration (in `.env`, never in code): `LLM_PROVIDER=gemini|groq`, `GEMINI_API_KEY`/`GROQ_API_KEY`, and optional
`LLM_MODEL`, `LLM_RPM`, `LLM_TPM` (see `.env.example`). Decisions in [ADR 0004](docs/adr/0004-healing-poda-validacao-single-flight.md).

### Describing the expected value (`description` / `expect`)

A field can say what its value is, so that healing does not pick a look-alike (e.g. "Limite R$ 5.000,00" for a balance).
Both members are optional; requests without them behave exactly as before.

```json
{"name": "saldo", "type": "decimal",
 "description": "Current account balance, not the credit limit",
 "expect": {"pattern": "R\\$\\s*\\d", "near_text": "Saldo"}}
```

- `description` (1-300 chars) only **guides the LLM**; nothing is verified from it.
- `expect.pattern` (1-200 chars, Rust regex syntax, linear time) is searched, unanchored, in the element's
  whitespace-normalized text before type conversion. A selector whose text no longer matches counts as broken
  (`invalid_value`) and triggers healing. A pattern that does not compile is rejected with 422.
- `expect.near_text` (1-80 chars) is the label that must sit next to the value (visible text, case-insensitive). It is
  checked **only while healing**, for every proposal and every reuse of a known selector.
- At least one of `pattern` / `near_text` is required inside `expect`; blank strings are rejected.

Limits: the position of an item ("the second row") is not verified; `near_text` does not run on normal extractions, and
a label split across tags (`Sal<b>do</b>`) is not recognized. `near_text` is a "contains" match, so `Saldo` also accepts the label `Saldo bloqueado`; use a more specific label or the pattern. See [ADR 0004](docs/adr/0004-healing-poda-validacao-single-flight.md).

### Snapshot mode: pages behind a login, a captcha or many clicks

The worker cannot open such pages by URL. If your own automation (Playwright, Selenium...) is already on the page, send its
current HTML instead and keep going in your session with the selector you get back ([ADR 0010](docs/adr/0010-snapshot-mode.md)).

```bash
SNAPSHOT=$(gzip -c page.html | base64 -w0)      # base64(gzip(utf-8 html))
curl -X POST "$SELFHEAL_API_URL/jobs" -H "x-api-key: $SELFHEAL_API_KEY" -H "content-type: application/json" -d @- <<JSON
{"schema_version":"1.0","idempotency_key":"account-page-2026-12-21-01",
 "target":{"url":"https://bank.example.com/account","domain":"bank.example.com","page_type":"account","render_mode":"snapshot"},
 "extraction_spec":{"fields":[{"name":"balance","type":"decimal",
   "description":"Current account balance, not the credit limit","expect":{"near_text":"Saldo"}}]},
 "snapshot":"$SNAPSHOT"}
JSON
```

- `snapshot` is required when `render_mode` is `snapshot` and rejected otherwise. Limits: 128 KiB compressed, 3 MiB
  decompressed (413 beyond that); the request body may reach 256 KiB in this mode (64 KiB in the others). A malformed
  snapshot (bad base64, not gzip, several gzip members, invalid UTF-8) is a 422. Errors never echo the HTML.
- The job is processed like any other: the stored selector is tried first (the job can succeed with no AI call), and when it
  fails the healing graph proposes a new one, validated on your full HTML. The result has `data: {}` plus `selectors_used`
  and `healed_fields` / `llm_fields`: **read the value yourself on your own page** with `selectors_used[field]`.
- The HTML is kept for at most one hour (a separate item, never returned by any endpoint) and deleted when the job ends.
  `SNAPSHOT_UNAVAILABLE` means it was missing or expired; send a new job.
- Idempotency compares the decompressed HTML: the same page compressed differently is a replay (200); another page under the
  same `idempotency_key` is a 409.
- **Strip secrets from `target.url`.** The URL is stored with the job and returned by `GET /jobs/{id}`: remove tokens and
  session ids from its query string before sending it.
- **Personal data.** Before the page reaches the LLM, digits become `9`, e-mail addresses become a placeholder and long
  digit runs in ids are masked, in the page text and in value-like attributes; the same masking applies to page excerpts in
  events, errors and logs. **Names and other free text are not masked**, and neither are `description`/`expect`, which are sent
  as given. Check the LLM provider's data-use terms before using real personal data.
- Not supported: content inside iframes and shadow DOM (send a document that contains the element). The CLI only offers
  `http|browser`; snapshot jobs are sent through the API.

#### Python client for Playwright (`packages/client`)

`selfheal_client` does the client side of snapshot mode for a **synchronous Playwright `Page`**: it serializes the page,
submits the job, waits for it and checks the answer on your live page. It depends on `httpx` and the contracts package;
Playwright is only needed by you. Add `packages/client` and `packages/contracts/python` to `PYTHONPATH` (or install both).

```python
from selfheal_client import Field, SelfHealClient
from selfheal_contracts import FieldType

BALANCE = Field(
    "balance",
    ".summary .row:nth-child(2) .v",
    FieldType.DECIMAL,  # the selector you use today
    description="Current account balance, not the credit limit",
    near_text="Saldo",
    pattern=r"^R\$\s*[0-9.]+,[0-9]{2}$",
)

with SelfHealClient(api_url, api_key) as client:
    reader = client.reader(page, domain="bank.example.com", page_type="statement")
    balance = reader.text(BALANCE)  # tries the selector; if it does not resolve, heals once and retries
    if reader.last_heal:  # HealOutcome: selectors, healed_fields, llm_fields, job_id, trace_id, elapsed_s
        print("healed", reader.last_heal.job_id)
```

- `reader.text(field)` waits up to `wait_s` (2 s) for the selector to match **exactly one visible element** (so a slow page
  is not taken for a breakage); if it does not, it calls `client.heal(...)` once and reads again. Healed selectors are
  remembered in memory for that reader. With `pattern` set, a selector that still matches but reads the wrong value counts
  as broken. `client.heal(page, domain=, page_type=, fields=[...], timeout_s=60, max_heal_attempts=2)` is the lower-level call and
  never retries a read. `max_heal_attempts` (1..5, also accepted by `client.reader(...)`) is how many proposals the worker may
  try per field; more attempts mean more LLM calls per heal.
- The page is **not modified**: the client serializes a detached clone. Elements are kept (so `:nth-child` still matches) but
  `script`/`style`/`svg`/`noscript`/`template` lose their content, `data:` URIs and password values are blanked, comments are
  dropped, and elements hidden by a stylesheet are marked `aria-hidden` so the worker sees what the user sees.
- The submitted URL has its query, fragment and userinfo removed. Each heal call uses a new idempotency key, reused by the HTTP
  retries of that call. HTTP retries (3, exponential backoff) apply to 429, 5xx and connection errors only.
- Errors (`selfheal_client.SelfHealError` subclasses) never contain page content or the key: `ConfigurationError`, `ApiError`,
  `SnapshotTooLargeError`, `SnapshotCaptureError`, `HealTimeoutError`, `HealFailedError` (has the job's error `code`) and
  `SelectorNotUsableError` (the selector failed on the live page). `repr(client)` hides the key.
- **Unknown response fields are ignored.** The client parses API responses leniently (at any depth), so future additive
  fields do not break it; requests stay strict. Clients older than v0.4.0 reject responses that carry `llm_fields`:
  upgrade the client together with the server (see "Upgrade" in ADR 0010).
- **What `healed` means.** `healed_fields` lists every field the worker repaired in that job, whatever the source.
  `llm_fields` (a subset) lists those whose selector the LLM proposed in that job; count LLM calls from `llm_fields`, not
  from `healed_fields`. A healed field missing from `llm_fields` was reused (an older selector that fits your page again, or
  one a concurrent job just promoted). The selector store is shared: if it already holds a selector that fits your page
  (a previous run, or another client), the job succeeds with no LLM call, both lists are empty and you still get the
  selector in `selectors`.

A complete runnable example, with a login: [examples/authenticated_workflow](../examples/authenticated_workflow/README.md)
(`make scenario-auth`).

## Quality

```bash
make test       # contracts (+drift), Lambda and worker (moto, coverage >= 85%), demo-target, client and examples (>= 90%), Go contracts
make lint       # ruff, mypy --strict (Lambda and worker), go vet
make test-integration             # worker end to end WITHOUT Docker (moto + demo-target in a thread): scenarios a–h
make integration                  # SINGLE COMMAND on LocalStack: brings up compose, applies Terraform and runs the scenarios
make test-worker-browser          # real Chromium (needs `playwright install chromium`)
make test-client-browser | test-examples-browser   # the client against real pages; authenticated_workflow end to end
make tf-validate
make schemas    # regenerates the JSON Schemas after changing the Pydantic models
```

## API contract

| Route | Auth | Success | Errors |
|---|---|---|---|
| `GET /healthz` | no | 200 | — |
| `POST /jobs` | `x-api-key` | **202** new · **200** idempotent repeat | 400 invalid JSON · 401 · 409 key reused with a different payload · 413 · **422** list of errors · 500 |
| `GET /jobs/{id}` | `x-api-key` | 200 | 401 · 404 |
| `GET /jobs/{id}/events?limit=&after=` | `x-api-key` | 200 + `next_after` (cursor for `--follow`) | 400 · 401 · 404 |
| `GET /metrics/summary` | `x-api-key` | 200 (MTTR, token reduction, cache hit) | 401 |

Standard error: `{"error":{"code","message","trace_id"[,"details":[{"loc","msg","type"}]]}}`; `x-trace-id` is also sent in the header.

## Cost and security — what is worth knowing

- **Always Free:** SQS (1 M req/month), Lambda (1 M req/month), DynamoDB (25 GB + 25 provisioned RCU/WCU), CloudWatch (log/alarm limits: check your account). Recently created AWS accounts may be on the *Free Plan* with credits and a deadline: check yours.
- **DynamoDB `PAY_PER_REQUEST` is not part of the Always Free capacity quota** (cents at this scale). To stay
  strictly free: `dynamodb_billing_mode = "PROVISIONED"` (5/5 per table).
- The Function URL is public by definition (`auth_type NONE`); the barrier is `x-api-key` (constant time, in SSM). Use
  `lambda_reserved_concurrency` to limit abuse, and the AWS Budget (US$ 1) alerts by email.
- The `aws` environment's `terraform.tfstate` contains the generated API key: do not commit it.
- LocalStack: the image is pinned to `3.8.1`; newer images may require `LOCALSTACK_AUTH_TOKEN`.

Decisions: [ADR 0001](docs/adr/0001-worker-fora-da-lambda.md) · [ADR 0002](docs/adr/0002-idempotencia-em-duas-camadas.md) · [ADR 0003](docs/adr/0003-worker-lease-fencing-e-confirmacao-de-quebra.md) · [ADR 0004](docs/adr/0004-healing-poda-validacao-single-flight.md)
