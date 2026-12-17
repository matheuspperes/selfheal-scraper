"""Provider Groq (SDK oficial `groq`): modo JSON, timeout e tokens reais de `usage`."""

import json
import time
from typing import Any

import groq

from worker.llm.base import LLMPermanentError, LLMTransientError, LLMUsage, T, parse_structured


class GroqProvider:
    name = "groq"

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        timeout_s: float = 30.0,
        max_output_tokens: int = 512,
        client: Any = None,
    ) -> None:
        self.model = model
        self._max_out = max_output_tokens
        # max_retries=0: retry e rate limit ficam por conta do ManagedProvider (comportamento único e testável)
        self._client: Any = (
            client if client is not None else groq.Groq(api_key=api_key, timeout=timeout_s, max_retries=0)
        )

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        contract = (
            "Responda SOMENTE com um objeto JSON válido que siga este JSON Schema, sem texto fora do JSON:\n"
            + json.dumps(schema.model_json_schema(), ensure_ascii=False)
        )
        messages = [
            {"role": "system", "content": f"{system}\n\n{contract}" if system else contract},
            {"role": "user", "content": prompt},
        ]
        started = time.monotonic()
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=0,
                max_completion_tokens=self._max_out,
                response_format={"type": "json_object"},
            )
        except groq.RateLimitError as exc:
            raise LLMTransientError("groq rate limit (429)", retry_after_s=_retry_after(exc)) from exc
        except (groq.APITimeoutError, groq.APIConnectionError, groq.InternalServerError) as exc:
            raise LLMTransientError(f"groq indisponível: {type(exc).__name__}") from exc
        except groq.APIStatusError as exc:
            if exc.status_code in (408, 409, 425) or exc.status_code >= 500:
                raise LLMTransientError(f"groq HTTP {exc.status_code}") from exc
            raise LLMPermanentError(f"groq HTTP {exc.status_code}: {exc.message}") from exc

        usage_data = response.usage
        usage = LLMUsage(
            int(getattr(usage_data, "prompt_tokens", 0) or 0),
            int(getattr(usage_data, "completion_tokens", 0) or 0),
            int((time.monotonic() - started) * 1000),
            self.model,
        )
        content = response.choices[0].message.content if response.choices else None
        return parse_structured(content, schema, usage), usage


def _retry_after(exc: groq.RateLimitError) -> float | None:
    try:
        return float(exc.response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
