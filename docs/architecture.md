# Architecture

selfheal is a **self-healing** extraction (scraping) pipeline: when a site's layout changes and a selector
breaks, the worker prunes the DOM, asks an LLM for a proposal, **validates it deterministically** and promotes the new selector.
AI is the last resort: it runs once per breakage and the result becomes a cache for subsequent jobs.

## 1. Components

```mermaid
flowchart LR
    CLI["Go CLI<br/>(Cobra + Bubbletea)"] -- "HTTPS + x-api-key" --> FURL["Lambda Function URL<br/>(ingest)"]
    FURL -- "writes QUEUED + event" --> JOBS[("DynamoDB<br/>jobs")]
    FURL -- "publishes JobMessage" --> SQS[["SQS<br/>selfheal-jobs"]]
    SQS -- "maxReceiveCount=3" --> DLQ[["SQS DLQ"]]
    SQS -- "long polling (20s)" --> W["Python 3.12 worker<br/>(container)"]
    W -- "lease, state, events" --> JOBS
    W <-- "versioned selectors<br/>+ single-flight lock" --> SEL[("DynamoDB<br/>selectors")]
    W -- "httpx / Playwright" --> SITE["Target site<br/>(demo-target v1/v2)"]
    W -- "LLMProvider<br/>(Gemini / Groq)" --> LLM["LLM"]
    FURL -. "GET /metrics/summary<br/>aggregates events" .-> JOBS
    FURL -. "JSON logs" .-> CWL["CloudWatch Logs"]
    W -. "JSON logs (trace_id)" .-> CWL
```

| Component | Responsibility | Decision |
|---|---|---|
| Ingest Lambda | validate, write `QUEUED`, publish, query state/events/metrics | thin, cheap edge; ADR 0001 |
| SQS + DLQ | decouple, absorb spikes, redelivery | ADR 0005 |
| Worker | lease, extraction, selector cache, healing | outside Lambda; ADR 0001 and 0003 |
| `selectors` | versioned selectors + layout fingerprint | ADR 0006 |
| DOM pruning | cut tokens by ≥ 85% without losing the target field | ADR 0007 |
| `LLMProvider` | swap Gemini/Groq/replay without touching the graph | ADR 0008 |
| CLI | `run`, `watch`, `metrics`... via a typed API | ADR 0009 |

**Snapshot mode.** Pages behind a login, a captcha or many clicks cannot be fetched by URL. With
`render_mode: "snapshot"` the client's own automation, already on the page, sends its current HTML (gzip + base64) in
`POST /jobs`. The Lambda stores it as a separate, short-lived item (`PK=JOB#<id>`, `SK=SNAPSHOT`, `ttl` = 1 h) in the same
transaction as the job; the worker reads it instead of fetching the URL, runs the same extraction and healing, masks personal
data before anything leaves the worker, and deletes the item when the job ends. The result carries the selector, never the
values (`data = {}`). See [ADR 0010](adr/0010-snapshot-mode.md).

**Python client.** `packages/client` (`selfheal_client`) is the client side of snapshot mode for a synchronous Playwright
`Page`: it serializes a detached clone of the live DOM (content of `script`/`style`/`svg`/`noscript`/`template` emptied
without removing the elements, `data:` URIs and password values blanked, elements hidden by CSS marked `aria-hidden` so the
worker sees what the user sees), submits it, polls the job and checks on the live page that each selector matches exactly one
element. `PageReader.text` wraps the everyday policy: try the current selector, heal once if it does not resolve, retry.

## 2. Healing sequence

```mermaid
sequenceDiagram
    autonumber
    participant Q as SQS
    participant W as Worker
    participant S as selectors (DynamoDB)
    participant T as Target site
    participant H as Healer
    participant L as LLMProvider
    Q->>W: JobMessage (at-least-once)
    W->>W: acquire lease (fencing) → RUNNING
    W->>T: fetch HTML
    W->>S: field's ACTIVE selector (L1 cache 5s → DynamoDB)
    W->>W: extract → failed (NO_MATCH)
    W->>S: ACTIVE → SUSPECT (1st failure)
    W->>T: refetch (confirmation)
    W->>W: failed again
    W->>S: SUSPECT → BROKEN (SELECTOR_BROKEN event)
    W->>H: heal(field, html)
    H->>S: is there a newer selector / same fingerprint that VALIDATES on the current DOM?
    alt reusable (another worker already healed it)
        S-->>H: selector → CACHE_HIT (reason=healed_by_peer), no AI
    else needs AI (single-flight: only the leader calls)
        H->>S: lock HEALLOCK#field (conditional put)
        H->>H: prune_dom → DOM_PRUNED (bytes/tokens)
        loop up to max_heal_attempts
            H->>L: versioned prompt (DOM between nonce delimiters)
            L-->>H: {selector, strategy, confidence} + real tokens → HEAL_ATTEMPT
            H->>H: validate on the FULL DOM → HEAL_VALIDATED
        end
        H->>S: TransactWrite: Put V(n+1) ACTIVE + old → RETIRED → SELECTOR_PROMOTED
    end
    W->>W: re-extract with the healed selector
    W->>W: write HEALED (+ healed_fields) → JOB_SUCCEEDED
    W->>Q: delete message
```

If the graph exhausts its attempts: job `FAILED/HEAL_EXHAUSTED`, the message is copied to the DLQ and the lock goes into
*cooldown* (other jobs fail fast, without repeating the AI call).

## 3. Job state machine

```mermaid
stateDiagram-v2
    [*] --> QUEUED: POST /jobs
    QUEUED --> RUNNING: worker acquires the lease
    RUNNING --> RUNNING: transient error (backoff, lease expires, redelivery)
    RUNNING --> SUCCEEDED: extraction ok
    RUNNING --> HEALED: extraction ok after healing
    RUNNING --> FAILED: permanent error / SELECTOR_BROKEN / HEAL_EXHAUSTED / attempts exhausted
    SUCCEEDED --> [*]
    HEALED --> [*]
    FAILED --> [*]
```

Guarantees: transition with optimistic `version` and *fencing* by `attempts`; the terminal state is written **before** the
`JOB_SUCCEEDED/JOB_FAILED` event; redeliveries of terminal jobs become `DUPLICATE_IGNORED` (ADR 0002 and 0003).

## 4. Selector state machine

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: seed or promotion (V n+1)
    ACTIVE --> SUSPECT: 1st extraction failure
    SUSPECT --> ACTIVE: extraction works again
    SUSPECT --> BROKEN: failure confirmed by refetch
    BROKEN --> RETIRED: new version promoted (transaction)
    ACTIVE --> RETIRED: new version promoted (force_heal)
    RETIRED --> [*]
```

Two confirmed failures prevent marking a selector as broken because of a faulty page (false positive).
