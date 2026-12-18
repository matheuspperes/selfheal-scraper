# Real scenario automation

A small client (`run.py`) that drives the **whole** pipeline (API -> SQS -> worker -> healing) the way a real
user would: it seeds selectors, submits a job every N seconds, polls it to a terminal status and reports.
The worker is the scraper; this script only seeds, submits and observes.

## Scenarios

| Scenario | Target | What it proves |
|---|---|---|
| `rotate` | local demo-target, layout flips v1 <-> v2 every `ROTATE_EVERY_S` (default 300 s) | selectors keep breaking and the system keeps healing; repeated rounds on the same layout hit the selector cache with **zero** LLM calls |
| `real` | `books.toscrape.com` (public practice site), `render_mode: browser`, seeded with **wrong** selectors (`h1.product-title`, `span.price`, `p.stock-status`) | healing works on a site the project does not control: round 1 heals all three fields with the real LLM, later rounds are cache hits |

`price` is a `decimal` (the converter parses `£51.77`), `title` and `availability` are `string`
(availability is free text such as `In stock (22 available)`).

## Prerequisites

- Stack up and provisioned: `make up`, `make tf-local-apply`, `make worker-up`.
- A **real LLM** in `.env` (`LLM_PROVIDER=gemini|groq` + key). The `replay` provider only knows demo-target layout v2,
  so it cannot heal `real` and is not meaningful for `rotate`.
- `SELFHEAL_API_URL` and `SELFHEAL_API_KEY`, from the environment or the repo `.env` (flags `--api-url` / `--api-key`
  win). Get the URL with `terraform -chdir=infra/terraform/envs/localstack output -raw function_url`.
- The demo-target admin URL defaults to `$SELFHEAL_DEMO_URL`, else `http://localhost:${DEMO_TARGET_PORT:-8080}`.
- Seeding runs `docker compose --profile worker run ... python -m worker.seed --force` (same as `make seed`), so
  Docker must be reachable. Use `--no-seed` to skip it.

## Run

```bash
make scenario-rotate                       # rotate every 300 s, one job per 60 s, 8 rounds
make scenario-rotate ROTATE_EVERY_S=120    # faster rotation
make scenario-real                         # 3 rounds, one job per 60 s
python examples/real_scenario/run.py --help
make test-examples                         # unit tests (no network, no Docker)
```

Windows: `.\tasks.ps1 scenario-rotate` / `scenario-real`.

## Output

One human-readable line per round on stdout, JSON logs (with `trace_id`) on stderr, and a metrics summary at the end.
Illustrative sample (not a real measurement):

```text
round 1/8  layout=v1  status=SUCCEEDED  healed=[]  llm=no  tokens=0  cache=hit  1.2s
round 2/8  layout=v2  status=HEALED  healed=[title,price]  llm=yes  tokens=1480  14.8s
round 3/8  layout=v2  status=SUCCEEDED  healed=[]  llm=no  tokens=0  cache=hit  1.1s
metrics (all jobs in the table, not only this run):
  mttr             mean 9.1s  p95 11.4s  (samples 2)
  success rate     1.0
  ai avoided ratio 0.0
  llm tokens       1480
  cache hit rate   0.6667
```

The metrics cover every job stored in DynamoDB, not only this run.

## Stopping

`Ctrl+C` stops cleanly: the script prints the summary and, for `rotate`, disables the rotation
(`POST /admin/rotation {"every_s": 0}`). `make down` resets the whole environment.
