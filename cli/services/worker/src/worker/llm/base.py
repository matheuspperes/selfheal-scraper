"""Contrato dos providers de LLM: saída estruturada validada por Pydantic + uso REAL de tokens."""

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
    """Base dos erros da camada de LLM."""


class LLMTransientError(LLMError):
    """Rate limit, timeout, rede ou 5xx: vale tentar de novo (depois de `retry_after_s`, se informado)."""

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class LLMPermanentError(LLMError):
    """Credencial inválida, modelo inexistente, requisição rejeitada: repetir não resolve."""


class LLMOutputError(LLMError):
    """A resposta chegou, mas não é um JSON válido para o schema. Os tokens gastos ficam em `usage`."""

    def __init__(self, message: str, *, usage: LLMUsage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class LLMProvider(Protocol):
    name: str
    model: str

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        """Gera uma resposta JSON que valida em `schema`. Levanta LLMTransientError/PermanentError/OutputError."""
        ...


def parse_structured[M: BaseModel](text: str | None, schema: type[M], usage: LLMUsage) -> M:
    """Extrai o objeto JSON do texto (tolera cercas ```json) e valida no schema."""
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
