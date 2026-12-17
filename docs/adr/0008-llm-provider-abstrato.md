# ADR 0008 — Abstract `LLMProvider` (Gemini, Groq, replay)

- **Status:** Accepted (Sprint 3)
- **Context:** LLM free tiers change models, quotas and prices often (it already happened during this project:
  Gemini's default model was retired for new accounts). Healing cannot depend on a single vendor.

## Decision
Minimal interface: `generate_structured(prompt, schema, *, system=None) -> (object, LLMUsage)`. The provider returns the
object already validated by Pydantic and the **real usage** (tokens in/out, latency, model).

- Implementations: `GeminiProvider` (`google-genai`), `GroqProvider`, `FakeProvider` (tests) and `ReplayProvider`
  (`LLM_PROVIDER=replay`: recorded responses for the v2 layout; offline demo/CI; labeled `replay-demo-v2` in events).
- `ManagedProvider` decorates any provider with an RPM/TPM *token bucket*, retry with *equal jitter* and `Retry-After`.
- Domain errors: `LLMTransientError` (job retry/backoff → `LLM_UNAVAILABLE`), `LLMPermanentError` (failure without
  retry → `LLM_ERROR`), `LLMOutputError` (invalid response: counts as an attempt and goes back to the agent with feedback).
- Configuration through the environment only (`LLM_PROVIDER`, keys, `LLM_MODEL`, `LLM_RPM`, `LLM_TPM`); empty = healing off.
  No secrets in code or logs.

## Alternatives
| Option | Why not |
|---|---|
| A single vendor's SDK directly in the graph | couples the domain; tests would depend on the network |
| LangChain `ChatModel` | heavy dependency for a single structured call; the graph already uses LangGraph only for the flow |
| Run a local model | laptop RAM/CPU and selector quality are uncertain; it can come in behind the same interface |

## Consequences
- (+) Switching model/vendor is configuration; tests and the demo run without a network.
- (+) Each attempt records model, tokens and latency: the basis for the metrics (`docs/metrics.md`).
- (−) `replay` proves the plumbing, **not** the quality of the AI: accuracy metrics need the real provider
  (`make test-live-llm`).
