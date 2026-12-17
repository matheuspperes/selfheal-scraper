# ADR 0005 — SQS Standard + DLQ as the backbone (vs. alternatives)

- **Status:** Accepted (Sprint 1)
- **Context:** the API must respond quickly (202) while the work is slow (rendering, rate-limited LLM),
  tolerate spikes and worker failures, and cost R$ 0. The same code must run on LocalStack and on AWS.

## Decision
An **SQS Standard** queue with a **DLQ** (`maxReceiveCount=3`), 20 s *long polling*, a 120 s visibility timeout extended by
*heartbeat* while the job runs. The job lives in DynamoDB; the message only carries `job_id`, `trace_id` and `attempt_hint`.

## Alternatives
| Option | Pros | Why not (for now) |
|---|---|---|
| **SQS FIFO** | native ordering and deduplication | dedup of only 5 min and lower throughput; global ordering does not matter here. Real idempotency is a business concern and lives in DynamoDB (ADR 0002) |
| **SNS + SQS** | *fan-out* | there are no multiple consumers; it would be complexity with no use |
| **Kinesis / MSK** | replay, partitioning | cost outside the free tier and overkill for hundreds of jobs |
| **EventBridge / Step Functions** | visual orchestration, declarative retries | billed per event/transition; they tie the flow to real AWS and paid LocalStack. They stay on the production roadmap |
| **Redis/RabbitMQ** | lower latency | requires hosting a broker; SQS is managed and has a free tier |
| **Synchronous call in the Lambda** | simple | 15 min timeout, cold start with Chromium, no control over LLM concurrency |

## Consequences
- (+) *At-least-once* + DLQ give resilience for free; the `dlq-not-empty` alarm exposes exhausted jobs.
- (+) Natural backpressure: the worker controls concurrency (semaphore) and the LLM pace.
- (−) *At-least-once* implies duplicates: handled with two-layer idempotency and lease with *fencing* (ADR 0002/0003).
- (−) No ordering between jobs of the same domain: the healing single-flight (ADR 0004) covers the only relevant contention.
