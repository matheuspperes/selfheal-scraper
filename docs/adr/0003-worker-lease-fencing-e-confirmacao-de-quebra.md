# ADR 0003 — Worker: lease with *fencing*, receive-count backoff and breakage confirmation

- **Status:** Accepted (Sprint 2)
- **Context:** SQS delivers *at-least-once*; workers can die in the middle of a job; a layout may change (or a page
  may come back defective) and we do not want to mark a selector as broken because of a false positive.

## Decisions

### 1. Job ownership = `attempts` (fencing token) + `lease_expires_at`
- `acquire` is a conditional `UpdateItem` (`QUEUED` or `RUNNING` with an expired lease, and the expected `version`). The
  winner increments `attempts` and `version` and receives the lease.
- Every later write (`extend_lease`, `release`, `complete`) requires `attempts` to equal the owner's. A worker that
  lost the lease (slow process, GC, network) **cannot overwrite** the new owner's result: it gets
  `LeaseLostError` and abandons the message (`ABANDON`, no delete).
- The *heartbeat* extends the message's *visibility timeout* and the job's lease together, every 1/3 of the shorter of them.
- `release` does not erase the attribute: it only expires the lease, which makes the job immediately re-acquirable on the next delivery.

### 2. Messages and errors
| Situation | Effect |
|---|---|
| Invalid JSON/contract, nonexistent job | `POISON`: copies to the DLQ with `poison_reason` and deletes from the main queue |
| Job already terminal | `DUPLICATE_IGNORED` + delete (no-op) |
| Job owned by another worker (valid lease) | `RETRY` after the remaining lease time (does not count as a job attempt) |
| `TransientError` (timeout, network, 5xx, 408/425/429) | releases the lease, `ChangeMessageVisibility` with exponential *equal jitter* (honors `Retry-After`) |
| `PermanentError` (4xx, invalid URL, oversized page) | `FAILED` with `retryable=false` and delete |
| `SelectorBrokenError` | `SELECTOR_BROKEN` event, selector `BROKEN`, `FAILED` code `SELECTOR_BROKEN`, `retryable=false` |
| Unexpected exception | treated as transient (`INTERNAL_ERROR`) |
| Transient on the last delivery (`ApproximateReceiveCount >= maxReceiveCount`) | job `FAILED` `RETRIES_EXHAUSTED`; visibility 0 → the next receive triggers the SQS *redrive* and the message goes to the DLQ |

The worker **only deletes the message after** the final state is persisted. If the delete fails, the redelivery becomes
`DUPLICATE_IGNORED`. The final state is written **before** the terminal event (`JOB_SUCCEEDED`/`JOB_FAILED`): an outcome
that was not persisted is never recorded; readers that depend on the event must tolerate this millisecond window.

### 3. Selector lifecycle and breakage confirmation ("two-strike")
`ACTIVE → SUSPECT` on the 1st failure, `SUSPECT → BROKEN` on the 2nd consecutive one. Within the same job, the 1st failure triggers a
**new fetch of the page** and a 2nd extraction (`confirm_delay_seconds`); if the 2nd works, the selector goes back to `ACTIVE`
(`failure_count=0`) — absorbing defective/partial pages without burning an SQS attempt. `SUSPECT` remains
usable; `BROKEN` is not served (`seed` creates the next version).

### 4. Invalid values are also a breakage signal
**Strict** conversion (`to_decimal` only accepts a currency symbol + number). A selector that starts matching a different element
("Notebook Aurora 14" → price 14) becomes `invalid_value`, not silently wrong data.

### 5. Fetch security
Blocks link-local/unspecified/multicast destinations (including `169.254.169.254`, also after redirects and after
DNS resolution). Loopback and private networks are allowed because the lab target runs on them.

## Consequences / trade-offs
- Each "HELD" delivery consumes one SQS receive count; with `maxReceiveCount=3`, a long job contested by two
  workers may go to the DLQ. Mitigation: `VisibilityTimeout` ≥ lease and *heartbeat*.
- `DEAD_LETTER` relies on the SQS *redrive* (visibility 0 + new receive) instead of sending to the DLQ manually: it preserves
  the native semantics and `ApproximateReceiveCount`.
- The worker's IAM posture (least privilege) is not in Terraform yet: it needs `sqs:ReceiveMessage/DeleteMessage/
  ChangeMessageVisibility/SendMessage(DLQ)`, `dynamodb:GetItem/UpdateItem/PutItem/Query/TransactWriteItems` on both tables.
