"""Shared healing types."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from selfheal_contracts import FieldSpec, SelectorRecord

from worker.errors import FieldFailure
from worker.observability.events import JobEventLog


class SelectorProposal(BaseModel):
    """Structured output required from the LLM. Nothing beyond it is accepted (extra=forbid)."""

    model_config = ConfigDict(extra="forbid")

    selector: str = Field(min_length=1, max_length=300, description="CSS selector that matches EXACTLY 1 element")
    strategy: Literal["css"] = Field(description="Always 'css'")
    rationale: str = Field(max_length=600, description="Short justification (1-2 sentences)")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence from 0 to 1")


# ---------------------------------------------------------------- graph context and result
@dataclass(frozen=True)
class AttemptFeedback:
    """A proposal rejected by the validator and the reasons (fed back into the next attempt's prompt)."""

    selector: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class HealContext:
    """Immutable data of ONE graph run (one field of a job)."""

    job_id: str
    trace_id: str
    domain: str
    page_type: str
    field: FieldSpec
    html: str
    max_attempts: int
    events: JobEventLog
    broken: SelectorRecord | None = None
    failure: FieldFailure | None = None
    heartbeat: Callable[[], None] = lambda: None
    mask: bool = False  # snapshot job: mask personal data in everything that leaves the worker (prompt, events)


@dataclass(frozen=True)
class HealResult:
    record: SelectorRecord | None
    attempts: int
    tokens_in: int
    tokens_out: int
    last_reasons: tuple[str, ...] = ()
