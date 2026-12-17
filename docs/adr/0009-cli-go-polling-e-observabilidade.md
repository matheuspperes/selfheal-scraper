# ADR 0009 — Go CLI with a typed client, polling with backoff and a no-TTY fallback

- **Status:** Accepted (Sprint 4)
- **Context:** the product needs an operations interface that works in the dev's terminal and in CI, and that shows
  healing happening. The API is HTTP only (Function URL), with no WebSocket/SSE.

## Decision
- **Go + Cobra + Viper** (single static binary, cross-compiled for 6 targets). Configuration precedence:
  flags > env (`SELFHEAL_API_URL`, `SELFHEAL_API_KEY`) > `~/.config/selfheal/config.yaml`. The key is masked in
  `config`, redacted from error messages, and a file with a key readable by other users triggers a warning.
- `internal/api`: typed HTTP client with `context`, per-attempt timeout, retry with *equal jitter* on 5xx/429/network
  (honors `Retry-After`; POST is safe thanks to `idempotency_key`), errors with `errors.Is/As` and an interface for mocks. The
  structs come from `packages/contracts/go` (local `replace`) — the same contract validated against the JSON Schemas.
- **Follow-up by polling** `GET /jobs/{id}` and `/events?after=` with backoff (500 ms → 5 s, back to the base on every
  new event). Without a streaming endpoint, polling is the simplest and most robust; the `after` cursor avoids re-reading events.
- **Bubbletea + Lipgloss** only where there is a TTY. Without a TTY (CI/pipe) or with `NO_COLOR`, `watch/logs/metrics` fall back to stable
  plain output (`key: value`, NDJSON with `--json`). Rendering is pure functions, tested without a terminal (`teatest`).
- Exit codes: 0 ok · 1 error · 2 usage/config · 3 job `FAILED` · 4 `--wait` timed out.

## Alternatives
| Option | Why not |
|---|---|
| Python (Typer/Rich) | requires a runtime; worse distribution for recruiters/devs to try it |
| WebSocket/SSE on the Lambda | Function URL does not hold long connections cheaply; outside the free tier at volume |
| Always-on TUI | breaks CI and logs; the plain fallback is a requirement |

## Consequences
- (+) `selfheal run --wait` works as a *smoke test* in pipelines (exit code 3 if the job fails).
- (−) Polling adds latency of up to the interval (≤ 5 s) and extra requests (within the free tier).
