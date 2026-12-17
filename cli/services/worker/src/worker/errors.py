"""Hierarquia de erros do worker. A classe decide o destino da mensagem na SQS."""

from dataclasses import dataclass
from typing import Literal

FailureReason = Literal["no_selector", "not_found", "invalid_selector", "invalid_value", "forced"]


@dataclass(frozen=True)
class FieldFailure:
    field: str
    selector: str | None
    reason: FailureReason
    detail: str = ""


class WorkerError(Exception):
    """Base de todos os erros esperados do worker."""


class TransientError(WorkerError):
    """Falha provavelmente passageira (timeout, 5xx, rede): a mensagem volta à fila com backoff."""

    def __init__(self, message: str, *, code: str = "TRANSIENT_ERROR", retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


class PermanentError(WorkerError):
    """Falha que repetir não resolve (404, contrato inválido): job FAILED e mensagem confirmada."""

    def __init__(self, message: str, *, code: str = "PERMANENT_ERROR") -> None:
        super().__init__(message)
        self.code = code


class SelectorBrokenError(WorkerError):
    """Um ou mais seletores não extraíram um valor válido da página."""

    def __init__(self, failures: list[FieldFailure]) -> None:
        self.failures = failures
        super().__init__("; ".join(f"{f.field}: {f.reason}" + (f" ({f.detail})" if f.detail else "") for f in failures))


class HealExhaustedError(WorkerError):
    """O healing não produziu um seletor válido (tentativas esgotadas, ou falha recente do mesmo campo)."""

    def __init__(self, field: str, message: str, *, attempts: int = 0, tokens: int = 0) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.attempts = attempts
        self.tokens = tokens


class PromotionConflictError(WorkerError):
    """Outro worker promoveu/alterou o seletor ao mesmo tempo: reavalie com o estado atual do banco."""


class LeaseLostError(WorkerError):
    """Outro worker assumiu o job (lease expirou): este worker deve abandonar o processamento."""


class InvalidTransitionError(WorkerError):
    """Transição de estado proibida pela máquina de estados do job."""
