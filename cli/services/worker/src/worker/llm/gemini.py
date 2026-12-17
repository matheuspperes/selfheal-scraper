"""Provider Gemini (SDK `google-genai`): JSON estruturado, timeout e tokens reais de `usage_metadata`."""

import time
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

from worker.llm.base import LLMPermanentError, LLMTransientError, LLMUsage, T, parse_structured

_TRANSIENT_CODES = frozenset({408, 409, 425, 429})


class GeminiProvider:
    name = "gemini"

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
        self._timeout_ms = int(timeout_s * 1000)
        self._max_out = max_output_tokens
        self._client = client if client is not None else genai.Client(api_key=api_key)

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.0,
            max_output_tokens=self._max_out,
            response_mime_type="application/json",
            response_json_schema=schema.model_json_schema(),
            http_options=types.HttpOptions(timeout=self._timeout_ms),
        )
        started = time.monotonic()
        try:
            response = self._client.models.generate_content(model=self.model, contents=prompt, config=config)
        except errors.APIError as exc:
            if exc.code in _TRANSIENT_CODES or exc.code >= 500:
                raise LLMTransientError(f"gemini HTTP {exc.code}") from exc
            raise LLMPermanentError(f"gemini HTTP {exc.code}: {exc.message}") from exc
        except (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError) as exc:
            raise LLMTransientError(f"gemini indisponível: {type(exc).__name__}") from exc

        meta = response.usage_metadata
        tokens_in = int(getattr(meta, "prompt_token_count", 0) or 0)
        # tokens de "thinking" são cobrados como saída
        tokens_out = int(getattr(meta, "candidates_token_count", 0) or 0) + int(
            getattr(meta, "thoughts_token_count", 0) or 0
        )
        usage = LLMUsage(tokens_in, tokens_out, int((time.monotonic() - started) * 1000), self.model)
        return parse_structured(response.text, schema, usage), usage
