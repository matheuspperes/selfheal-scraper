"""Worker error hierarchy. The class decides the message's fate in SQS."""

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
    """Base of all expected worker errors."""


class TransientError(WorkerError):
    """Probably transient failure (timeout, 5xx, network): the message goes back to the queue with backoff."""

    def __init__(self, message: str, *, code: str = "TRANSIENT_ERROR", retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


class PermanentError(WorkerError):
    """Failure that retrying will not fix (404, invalid contract): job FAILED and message acknowledged."""

    def __init__(self, message: str, *, code: str = "PERMANENT_ERROR") -> None:
        super().__init__(message)
        self.code = code


class SelectorBrokenError(WorkerError):
    """One or more selectors did not extract a valid value from the page."""

    def __init__(self, failures: list[FieldFailure]) -> None:
        self.failures = failures
        super().__init__("; ".join(f"{f.field}: {f.reason}" + (f" ({f.detail})" if f.detail else "") for f in failures))


class HealExhaustedError(WorkerError):
    """Healing did not produce a valid selector (attempts exhausted, or a recent failure for the same field)."""

    def __init__(self, field: str, message: str, *, attempts: int = 0, tokens: int = 0) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.attempts = attempts
        self.tokens = tokens


class PromotionConflictError(WorkerError):
    """Another worker promoted/changed the selector at the same time: re-evaluate against the current database state."""


class LeaseLostError(WorkerError):
    """Another worker took over the job (lease expired): this worker must abandon processing."""


class InvalidTransitionError(WorkerError):
    """State transition forbidden by the job state machine."""
