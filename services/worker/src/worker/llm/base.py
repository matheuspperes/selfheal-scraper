"""LLM provider contract: structured output validated by Pydantic + REAL token usage."""

import re
from dataclasses import dataclass
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


@dataclass(frozen=True)
class LLMUsage:
    tokens_in: int
    tokens_out: int
    latency_ms: int
    model: str

    @property
    def total(self) -> int:
        return self.tokens_in + self.tokens_out


class LLMError(Exception):
    """Base of the LLM layer errors."""


class LLMTransientError(LLMError):
    """Rate limit, timeout, network or 5xx: worth retrying (after `retry_after_s`, if given)."""

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class LLMPermanentError(LLMError):
    """Invalid credential, nonexistent model, rejected request: retrying will not fix it."""


class LLMOutputError(LLMError):
    """The response arrived but is not valid JSON for the schema. The tokens spent are kept in `usage`."""

    def __init__(self, message: str, *, usage: LLMUsage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class LLMProvider(Protocol):
    name: str
    model: str

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        """Generates a JSON response valid for `schema`. Raises LLMTransientError/PermanentError/OutputError."""
        ...


def parse_structured[M: BaseModel](text: str | None, schema: type[M], usage: LLMUsage) -> M:
    """Extracts the JSON object from the text (tolerates ```json fences) and validates it against the schema."""
    if not text or not text.strip():
        raise LLMOutputError("resposta vazia do modelo", usage=usage)
    cleaned = _FENCE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise LLMOutputError("a resposta não contém um objeto JSON", usage=usage)
    try:
        return schema.model_validate_json(cleaned[start : end + 1])
    except (ValidationError, ValueError) as exc:
        raise LLMOutputError(f"JSON inválido para o schema: {str(exc).splitlines()[0]}", usage=usage) from exc
