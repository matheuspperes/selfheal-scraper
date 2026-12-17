# ADR 0001 — The worker runs outside Lambda

- **Status:** Accepted (Sprint 1)
- **Context:** processing a job includes optional rendering with Playwright/Chromium, parsing of a large DOM and,
  in Sprint 3, a rate-limited LLM call. We need a cost of R$ 0 and identical behavior between LocalStack and AWS.

## Decision

- The **Lambda** is restricted to the edge: validate, write `QUEUED`, publish to SQS and query state/events/metrics
  (millisecond responses, ~256 MB).
- The **worker** is a long-running Docker container that does *long polling* on SQS (`WaitTimeSeconds=20`).
  It runs locally (Compose) and can move to ECS/Fargate without changing the code.

## Alternatives considered

| Option | Why not |
|---|---|
| Worker as a Lambda (SQS trigger) | Chromium + Playwright blows the package limit (250 MB unzipped) or requires a container image; cold starts of seconds; the 15 min maximum timeout forces hacks; the LLM free tier *rate limit* does not fit elastic concurrency; LocalStack runs Lambdas in extra containers (slow on a laptop). |
| Step Functions orchestrating everything | Outside Always Free at meaningful volume (billed per state transition) and ties the flow to real AWS, breaking the local test environment. Listed as "what I would do in production". |
| Fargate from day one | Not free. Kept for the roadmap. |

## Consequences

- (+) Full control of concurrency (semaphore in the consumer) and of the *visibility timeout* via heartbeat.
- (+) Playwright installed conventionally; a single Docker image for dev and production.
- (+) The Lambda stays small, cheap and testable with `moto`.
- (−) Someone has to host the worker; in the demo it runs on the dev's machine (acceptable for the portfolio).
- (−) One more operational piece (liveness, graceful shutdown) — handled in Sprint 2 (SIGTERM, heartbeat, DLQ).
