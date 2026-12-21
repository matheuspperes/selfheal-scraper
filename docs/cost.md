# Cost: why it is R$ 0 and how to stay within the free tier

> Cloud limits and prices change. The numbers below were checked against the page
> [AWS Free Tier – serverless](https://aws.amazon.com/free/serverless) on 04/12/2026; **confirm in your account** before
> deploying to real AWS and set up a *budget* (see the end of this document).

## Two environments, two costs

| Environment | Cost | How |
|---|---|---|
| **LocalStack + Docker Compose** (project default, `make demo`) | **R$ 0** | everything runs on your machine; AWS charges nothing. The only external resource is the LLM (optional: `--offline` uses `replay`, no network) |
| **Real AWS** (`infra/terraform/envs/aws`) | R$ 0 *if* it stays within Always Free | services below + worker running **on your machine** (not on Fargate/EC2) |

## What each service consumes

| Service | Use in the project | Always Free (monthly) | Headroom |
|---|---|---|---|
| **Lambda** (ingest, 256 MB, ~tens of ms) | 1 invocation per API/CLI call | 1 million requests and 400,000 GB-s | 256 MB × 0.05 s ≈ 0.0125 GB-s/call → hundreds of thousands of calls |
| **Function URL** | HTTPS edge | no additional cost beyond Lambda | — |
| **SQS** (queue + DLQ) | ~3–6 requests per job (send, receive, delete, heartbeats) | 1,000,000 requests | ~150k jobs/month; 20 s *long polling* avoids empty *polling* |
| **DynamoDB** (`jobs`, `selectors`) | tens of items per job (state + events) | 25 GB and 25 RCU/25 WCU **provisioned** | see warning below |
| **CloudWatch Logs** | Lambda JSON logs, 7-day retention (`log_retention_days`) | check the ingestion limit of your account | short logs; no *debug* in production |
| **CloudWatch Alarm + SNS** | `dlq-not-empty` alarm | SNS: 1 million *publishes* | 1 alarm |
| **SSM Parameter Store** | API key (SecureString) | standard parameters at no cost | 1 parameter |

### Warning: DynamoDB on-demand is **not** Always Free
DynamoDB's Always Free covers **provisioned** capacity (25 RCU/WCU). That is why the module exposes
`dynamodb_billing_mode`: the default `PAY_PER_REQUEST` is convenient, but **outside** the capacity quota; to stay
strictly within the free tier use `PROVISIONED` with 5 RCU/5 WCU per table (module defaults = 10 in total).
At portfolio volumes the on-demand cost is cents, but "R$ 0" is only guaranteed with `PROVISIONED`.

### Warning: the new-account "Free Plan" is a different thing
New accounts receive credits for up to 6 months (*Free Plan*), whereas **Always Free** (table above) does not expire. The
credits can mask a cost that will show up later. Design for Always Free, not for the credits.

## The LLM
- The providers (Gemini, Groq) have a *free tier* with RPM/TPM/daily limits that **change**; the worker applies
  `LLM_RPM`/`LLM_TPM` (*token bucket*) and honors `Retry-After`. Adjust the values to **your** account's quota.
- AI consumption is low by design: AI runs **once per breakage** (single-flight), the DOM is pruned (≈ 97.8%
  reduction in the demo; ADR 0007) and the 2nd job with the same layout reuses the selector (ADR 0006). `selfheal metrics` shows
  `tokens.llm_total` and `ai_avoided_ratio`.
- No key? `LLM_PROVIDER=replay` runs everything offline (not AI).

## Guardrails to stay within the free tier
1. **Budget:** create an *AWS Budget* of R$ 1–5 with an email alert (Billing → Budgets) before the first `apply`.
2. **`terraform plan` before applying** (`make tf-aws-plan`): check that only the resources in the table above exist.
3. **No paid resources by default:** no NAT Gateway, ALB, Fargate/EC2, X-Ray or own KMS CMK in Terraform.
4. **Lambda concurrency cap:** set `lambda_reserved_concurrency` in the `aws` env (default `null` = no cap) to limit the account in case of URL abuse; the API
   requires `x-api-key` (constant-time comparison) and limits the body (`max_body_bytes`: 256 KiB, of which only `snapshot` requests may use more than 64 KiB).
5. **Short log retention** (7 days) and queue messages (4 days; DLQ 14 days).
6. **Local worker:** it is the piece that would "cost" on Fargate; keeping it out of the cloud keeps the R$ 0.
7. **Routine:** `terraform destroy` at the end of an AWS demo session; `make down` on LocalStack.
8. **Monitor:** Billing → *Free Tier usage* shows consumption against each limit.

## When it would stop being R$ 0 (and what I would do)
| Trigger | Cost | Response |
|---|---|---|
| > ~150k jobs/month | SQS | batch *heartbeats*, batched `ReceiveMessage`, increase visibility timeout |
| Managed 24/7 worker | Fargate/EC2 | ECS/Fargate Spot with queue-depth *autoscaling* (roadmap in the README) |
| DynamoDB on-demand | per request | `PROVISIONED` + *autoscaling*, TTL on old events |
| Paid LLM | per token | already mitigated: pruning, fingerprint cache, single-flight, *lite* models |
