# CLAUDE.md — selfheal

**Self-healing** scraping monorepo, zero cost (R$ 0; AWS Always Free / LocalStack).
Portfolio project: when a site's layout changes and the selector breaks, the worker asks an LLM for a new selector,
validates it deterministically against the full DOM, and safely promotes it.

Language: **English** for everything in the repository — code, comments, docstrings, docs, ADRs, README and this file. Replies to the user in chat stay in Portuguese (pt-BR).
Exception (legacy, not yet translated): user-visible strings — CLI output and error/log/event messages — are still in Portuguese. The LLM prompt (`heal-v3`) and the validator reasons are in English; the `replay` provider parses the prompt (regex ``Field: `name` ``), so changing that line requires updating replay and its tests together.
New code is always in English, including comments and any new user-visible string; the exception covers only strings that already exist.
User environment: Windows + **WSL2/Ubuntu**, project in `~/dev/selfheal`. Everything runs in WSL.

## Mandatory rules (apply to every change)

- Clean Code; strict typing (`mypy --strict` for Python, `go vet` for Go).
- Explicit domain errors (dedicated types); no silent `except Exception`.
- Structured JSON logs, always with `trace_id`.
- No secrets in code (`.env` outside git; SSM on AWS). Least privilege in IAM.
- Idempotency for anything that is redelivered (SQS is at-least-once).
- Automated tests for every change; do not reduce coverage (worker ~95%).
- When delivering: COMPLETE files (no `...`), the path of each file, validation commands, and an acceptance-criteria checklist.
- Be economical: minimal, focused changes; do not reformat code that was not asked about.

## Versioning (Git tags / GitHub releases)

One version for the whole repository, `vMAJOR.MINOR.PATCH` (SemVer), taken from the conventional commit types in the PR:

| Commit type | Bump | Example |
|---|---|---|
| `feat` | MINOR | `v0.1.0` → `v0.2.0` |
| `fix`, `perf`, `refactor`, `build`, `chore` | PATCH | `v0.1.0` → `v0.1.1` |
| `docs`, `test`, `ci`, `style` | none | — |
| `feat!` / `fix!` / `BREAKING CHANGE:` | MINOR while in `0.x`, MAJOR from `1.0.0` on | `v0.2.0` → `v0.3.0` |

- One bump per PR: the highest one among its commits. A MINOR bump resets PATCH to 0.
- State the resulting version in the PR description. After the merge, create an annotated tag on `master`; never move or reuse a published tag.
- The first tag is `v0.1.0` (the state of `master` after PR #1).
- Independent of this version: the contracts' `schema_version` and the prompt's `PROMPT_VERSION`.
- Creating and pushing tags or releases needs the user's confirmation.

## Architecture

```
CLI (Go) ──HTTP──▶ Lambda Function URL (ingest, Python 3.12)
                      │ writes jobs (DynamoDB) + enqueues (SQS)
                      ▼
                  SQS (+DLQ, maxReceiveCount=3)
                      ▼
                  Worker Python 3.12 ──▶ demo-target (FastAPI, layouts v1/v2)
                      │  extracts using selectors from DynamoDB `selectors`
                      │  failed? ▶ LangGraph healing graph ▶ LLMProvider
                      ▼
                  DynamoDB (jobs, selectors) + CloudWatch Logs
```

Structure:

```
packages/contracts/{schemas,python,go}   contracts (JSON Schema → Pydantic v2 + Go structs), Dynamo keys, metrics
services/ingest_lambda                   API (POST /jobs, GET /jobs/{id}, /events, /metrics/summary)
services/worker                          SQS consumer, processor, healing (LangGraph), llm providers, observability
services/demo_target                     FastAPI with layout v1/v2 (simulates a site change) + a login-protected statement page
packages/client                          selfheal_client: snapshot-mode client for a Playwright page (heal, PageReader)
examples/{real_scenario,authenticated_workflow}   scenario scripts: long-running healing; login + heal in the same session
cli                                      Cobra + Bubbletea + Lipgloss
infra/terraform/{modules,envs/{localstack,aws}}
docs/{architecture,cost,metrics,guia-de-uso,linkedin}.md  +  docs/adr/0001..0009
scripts/ (demo.sh, record_demo.sh)   docker-compose.yml   Makefile   tasks.ps1   .github/workflows
```

### Contracts (schema_version "1.0")
`JobRequest`, `JobMessage` (job_id ULID, trace_id, attempt_hint), `JobRecord`
(status `QUEUED|RUNNING|SUCCEEDED|HEALED|FAILED`, `version` for optimistic locking), `JobEvent`,
`SelectorRecord` (status `ACTIVE|SUSPECT|BROKEN|RETIRED`, fingerprint, confidence, counters).

DynamoDB:
- `jobs`: PK=`JOB#<id>`, SK=`META` | `EVT#<ts>#<seq>`; idempotency in item `IDEM#<key>` (SK=META).
- `selectors`: PK=`SEL#<domain>#<page_type>`, SK=`FIELD#<name>#V<6 digits>`.

## What is already implemented

- **Sprints 1–4 complete**: contracts, Terraform infra (localstack + aws), ingest Lambda, demo-target, full worker, healing, Go CLI, docker-compose, demo, CI, docs, README EN/PT, LinkedIn material.
- **Ingest Lambda**: pure `IngestService` core + thin Function URL adapter; `x-api-key` checked with `hmac.compare_digest`; two-layer idempotency (IDEM# item + request hash in one transaction; compensation if SQS fails); metrics computed from events (`selfheal_contracts.metrics.summarize`).
- **Worker**: SQS long polling; lease with fencing (`attempts`) + heartbeat; `Action` enum (ACK/RETRY/DEAD_LETTER/POISON/DLQ/ABANDON); two-strike selector lifecycle (ACTIVE→SUSPECT→BROKEN); selector cache with fingerprint.
- **Healing (LangGraph)**: `load_context → prune_dom → propose_selector → validate_selector → promote | retry | fail_terminal`; single-flight lock in DynamoDB; promotion via `TransactWriteItems`; deterministic validator against the full DOM; prompt with nonce (anti prompt injection).
- **LLM**: `LLMProvider` interface — Gemini Flash, Groq and `replay` (offline, deterministic, only knows layout v2; NOT AI; `LLM_PROVIDER=replay`).
- **Demo**: `make demo` / `make demo-offline`; `scripts/demo.sh` resets state (`make -s down` + removes the localstack tfstate).
- **Docs**: ADRs 0001–0009, `architecture.md`, `cost.md`, `metrics.md` (formulas), `guia-de-uso.md`, technical study guide (Claude Docs).
- **Git**: `git_commits.sh` (15 conventional commits) exists, but the user opted for **a single "Initial commit"**.
- **PT→EN translation of comments/docstrings**: `packages/contracts` ✅ and `services/ingest_lambda` ✅ (identical AST, lint/test OK).

## Key decisions (see `docs/adr/`)

- Queue + DLQ + visibility/heartbeat instead of a heavy orchestrator; redelivery handled by idempotency and fencing.
- A new selector is promoted only after deterministic validation against the full DOM (the LLM proposes, code decides).
- `LLMProvider` as a port: swap providers without touching the graph; `replay` enables CI/demo with no key and no network.
- Contracts in JSON Schema as the single source → generated for Python and Go (`make schemas-check` fails if they diverge).
- Metrics derived from events (single source of the formulas in `selfheal_contracts.metrics`).
- Zero cost: LocalStack in dev; AWS Always Free on deploy; no paid resources.

## Commands

```
make lint            # ruff + mypy --strict (Lambda and worker) + go vet
make test            # all Python tests (+ contracts)
make test-contracts | test-lambda | test-worker | test-client | test-examples | test-go
make test-worker-browser | test-client-browser | test-examples-browser   # real Chromium (playwright install chromium)
make cli-lint cli-test   # Go (needs network for the module proxy and golangci-lint)
make tf-validate     # terraform validate (localstack and aws)
make demo | demo-offline | demo-record
make scenario-auth   # login + layout change + heal in the same browser session (stack up; LLM_PROVIDER=replay works)
make -C cli tidy     # generates cli/go.sum (commit it)
```

Run `make lint` and `make test` before any delivery (activate the venv first: `. .venv/bin/activate`). Only run `cli-*`/`tf-validate` if you touch Go/infra.

## Convention for translation tasks (EN) — level 1 completed on 2026-12-16

Level 1 = **comments and docstrings** only; do not change code, string literals, names, tests or formatting.
Level 2 (visible strings: errors/logs/CLI) and level 3 (LLM prompt, validator messages, event names)
**stay in Portuguese on purpose**: the `replay` provider depends on the PT prompt (regex ``Campo: `name` ``).

Mandatory verification: hash of the Python AST with docstrings neutralized (and the Go AST without comments) identical
before/after; then `make lint` + `make test`.

Planned order:
1. `packages/contracts` ✅
2. `services/ingest_lambda` ✅ (62 items; AST/tokenize identical; lint OK; 55 tests, coverage 98.19%)
3. `services/worker` (except healing/llm) ✅ (33 files; AST/tokenize identical; 501 tests; coverage fluctuates 94.9–95.0% due to a race on the line in `healing/lock.py:89`)
4. `services/worker` healing + llm ✅ (169 items + `scripts/bench_pruning.py`; prompt/validator/events remain in PT; 501 tests). Docstrings used as `--help` (`description=__doc__`) were also translated, as in `generate.py`.
5. `services/demo_target` + `scripts/` ✅ (HTML v1/v2 untouched; `bash -n` OK; 15 tests, 100%)
6. `cli/` (Go) ✅ (`main.go` + `internal/`, 174 comments; token hash without comments identical; vet/build/test OK)
7. `infra/terraform` ✅ (only `#` lines; `description = "..."` untouched)
8. Makefile, tasks.ps1, docker-compose.yml, .env.example, `.github/workflows` ✅

Left in PT on purpose (visible text): the `## ` lines in the Makefiles (`make help`), the comment at the end of a Makefile recipe
(make echoes the line), the `tasks.ps1` header lines 1–8 (`Show-Help` prints them).

## Next steps

1. ✅ Level 1 translation completed (items 1–8).
   Pending issues found: `terraform fmt` flags `infra/terraform/envs/localstack/versions.tf` (pre-existing; makes `make tf-validate`
   fail before the validate step); `cli/` contains loose copies, divergent from the monorepo (`cli/services`, `cli/packages`, `cli/infra`,
   `cli/scripts`, `cli/docs`, ...) — the real CLI is only `main.go`, `internal/`, `Makefile`, `go.mod/go.sum`, `dist/`.
2. ✅ Real `make demo` (2026-12-17, `gemini-3.5-flash-lite`): SUCCEEDED → HEALED → CACHE_HIT; README metrics filled in
   (MTTR 2.59 s mean / 3.36 s p95, ≈ 903 tokens per promotion, 100% success, 137 s total). Open: the demo is over its
   120 s budget (offline replay: 116 s).
3. ✅ Worker test total confirmed on 2026-12-16: 501 passing (5 deselected: browser/live_llm), coverage 95.01%; README correct. Note: `README.pt-BR.md` does not exist in the repo (the README is only in EN).
4. `make -C cli tidy` and commit `cli/go.sum`; validate `make cli-lint cli-test` locally.
5. Validate the worker Dockerfile build with the Playwright fix (`libatomic1` + `python -m playwright install-deps chromium`).
6. Optional: demo GIF (`vhs` failed on WSL; alternative `asciinema` + `agg`).

## Notes for the agent

- The sandbox the project came from had no Docker/LocalStack/`terraform apply`/real LLM — none of that was exercised end to end outside the user's machine.
- Do not commit `.env`, `.mypy_cache`, `__pycache__`, `cli/dist/`.
- When editing "comment-only" files, never reformat; run the AST check before delivering.
