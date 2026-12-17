# ADR 0002 — Two-layer idempotency

- **Status:** Accepted (Sprint 1 implements layer 1; Sprint 2 implements layer 2)
- **Context:** SQS Standard delivers *at-least-once* and may duplicate messages; clients (CLI, scripts, network
  retries) also repeat requests. A duplicated side effect = a job processed twice (AI cost, inconsistent state).

## Decision

**Layer 1 — ingestion (Lambda), by `idempotency_key`.**
`POST /jobs` writes, in a single `TransactWriteItems`, the `JOB#<id>/META` item **and** the `IDEM#<key>/META` item, both
with `attribute_not_exists(PK)`.

- New key → `202`, publishes to SQS.
- Repeated key with the **same** payload → `200` with the original job (`x-idempotent-replay: true`); **nothing** is
  re-enqueued.
- Repeated key with a **different** payload (canonical hash excluding the key itself) → `409 IDEMPOTENCY_CONFLICT`.
- The cancelled transaction is resolved by reading `IDEM#<key>` with `ConsistentRead`, with *retry* and backoff for the
  case of a transient transaction conflict (the other request has not committed yet).
- If publishing to SQS fails, we compensate in a transaction: job → `FAILED/ENQUEUE_FAILED` **and** removal of the
  `IDEM#` item, so the client can retry with the same key. Without this, a transient error would "burn" the key.
- `IDEM#` expires by TTL (24 h by default).

**Layer 2 — processing (worker), by state.**
Duplicate messages are unavoidable. The worker only processes if it wins the conditional transition
`QUEUED → RUNNING` (`UpdateItem` with `ConditionExpression` + `version`, *optimistic locking*). A message for a job already
in a terminal state becomes a *no-op* with a `DUPLICATE_IGNORED` event. A `lease_expires_at` allows taking over jobs stuck
in `RUNNING` after a worker crash.

## Alternatives considered

- **SQS FIFO with `MessageDeduplicationId`:** a deduplication window of only 5 min, lower throughput, and it does not
  protect against redelivery after the *visibility timeout*. It does not replace layer 2.
- **Layer 2 only:** a client that repeats the POST would create two distinct jobs.
- **Two separate `PutItem` calls:** a crash between them leaves an orphan job or a key without a job.

## Consequences

- (+) Creating a job is atomic and safe to retry; the `409` exposes a client bug instead of masking it.
- (+) Each layer is testable in isolation (`moto` for layer 1; LocalStack + DLQ for layer 2).
- (−) A scan/listing must ignore `IDEM#` items (already handled in `scan_for_metrics`; there is a test).
- (−) A concurrent client that retries while the original job is still being published receives `200` with status
  `QUEUED`; if the original publish fails, that job will move to `FAILED` and the client should query it.
