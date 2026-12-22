"""Pydantic v2 models for the selfheal contract (schema_version 1.0).

The ``packages/contracts/schemas/*.schema.json`` files are GENERATED from here
(``make schemas``); the drift test guarantees they never diverge. Cross-field rules
(e.g. domain == URL host) exist only in the models; the schema covers the structural part.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from selfheal_contracts.snapshot import MAX_ENCODED_CHARS
from selfheal_contracts.textmatch import check_pattern
from selfheal_contracts.ulid import ULID_PATTERN

SCHEMA_VERSION: Final = "1.0"
SchemaVersion = Literal["1.0"]


# --------------------------------------------------------------------------- base types
def _ensure_utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("datetime deve estar em UTC (sufixo Z ou +00:00)")
    return value.astimezone(UTC)


UtcDatetime = Annotated[
    AwareDatetime,
    AfterValidator(_ensure_utc),
    Field(json_schema_extra={"pattern": r"(Z|[+-]00:00)$"}),
]
Ulid = Annotated[str, StringConstraints(pattern=ULID_PATTERN)]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
HttpUrl = Annotated[str, StringConstraints(pattern=r"^https?://[^\s/?#]+([/?#]\S*)?$", max_length=2048)]
Hostname = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{16,128}$")]
ErrorCode = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Scalar = str | int | bool | None
PayloadValue = str | int | float | bool | None


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- enums
class FieldType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    DECIMAL = "decimal"
    BOOLEAN = "boolean"


class RenderMode(StrEnum):
    HTTP = "http"
    BROWSER = "browser"
    SNAPSHOT = "snapshot"  # the client sends the page HTML itself (see JobSubmission)


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    HEALED = "HEALED"
    FAILED = "FAILED"


class EventType(StrEnum):
    JOB_ENQUEUED = "JOB_ENQUEUED"
    JOB_STARTED = "JOB_STARTED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DUPLICATE_IGNORED = "DUPLICATE_IGNORED"
    CACHE_HIT = "CACHE_HIT"
    CACHE_MISS = "CACHE_MISS"
    SELECTOR_BROKEN = "SELECTOR_BROKEN"
    DOM_PRUNED = "DOM_PRUNED"
    HEAL_ATTEMPT = "HEAL_ATTEMPT"
    HEAL_VALIDATED = "HEAL_VALIDATED"
    HEAL_DEDUPED = "HEAL_DEDUPED"
    SELECTOR_PROMOTED = "SELECTOR_PROMOTED"
    JOB_SUCCEEDED = "JOB_SUCCEEDED"
    JOB_FAILED = "JOB_FAILED"


class SelectorStrategy(StrEnum):
    CSS = "css"
    XPATH = "xpath"


class SelectorStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPECT = "SUSPECT"
    BROKEN = "BROKEN"
    RETIRED = "RETIRED"


class SelectorSource(StrEnum):
    SEED = "seed"
    LLM = "llm"


# --------------------------------------------------------------------------- JobRequest
class Target(ContractModel):
    url: HttpUrl
    domain: Hostname
    page_type: Slug
    render_mode: RenderMode = RenderMode.HTTP

    @model_validator(mode="after")
    def _domain_matches_url(self) -> Self:
        host = urlsplit(self.url).hostname
        if host is None or host.lower() != self.domain:
            raise ValueError("domain deve ser igual ao host da url (minúsculo, sem porta)")
        return self


def _reject_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def _valid_pattern(value: str) -> str:
    _reject_blank(value)
    return check_pattern(value)


NonBlank = Annotated[str, AfterValidator(_reject_blank)]
Description = Annotated[NonBlank, StringConstraints(min_length=1, max_length=300)]
NearText = Annotated[NonBlank, StringConstraints(min_length=1, max_length=80)]
ValuePattern = Annotated[str, StringConstraints(min_length=1, max_length=200), AfterValidator(_valid_pattern)]


class FieldExpectation(ContractModel):
    """What the field's value must look like; enforced by code (never by the LLM).

    ``pattern``: regex (Rust syntax, linear time) searched, unanchored, in the element's whitespace-normalized
    raw text before type conversion. ``near_text``: label that must sit next to the value; checked only while healing.
    """

    pattern: ValuePattern | None = None
    near_text: NearText | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> Self:
        if self.pattern is None and self.near_text is None:
            raise ValueError("expect needs at least one of: pattern, near_text")
        return self


class FieldSpec(ContractModel):
    name: Slug
    type: FieldType
    required: bool = True
    description: Description | None = None  # guides the LLM only; validates nothing
    expect: FieldExpectation | None = None


class ExtractionSpec(ContractModel):
    fields: Annotated[list[FieldSpec], Field(min_length=1, max_length=50)]

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        names = [f.name for f in self.fields]
        if len(names) != len(set(names)):
            raise ValueError("nomes de campos devem ser únicos")
        return self


class JobOptions(ContractModel):
    max_heal_attempts: Annotated[int, Field(ge=0, le=5)] = 2
    timeout_s: Annotated[int, Field(ge=1, le=120)] = 30
    force_heal: bool = False


class JobRequest(ContractModel):
    schema_version: SchemaVersion
    idempotency_key: IdempotencyKey
    target: Target
    extraction_spec: ExtractionSpec
    options: JobOptions = JobOptions()


class JobSubmission(JobRequest):
    """Body of ``POST /jobs``: a :class:`JobRequest` plus, in snapshot mode, the page HTML.

    ``snapshot`` is ``base64(gzip(html))`` (see ``selfheal_contracts.snapshot``). It is required exactly when
    ``target.render_mode`` is ``snapshot`` and forbidden otherwise. It is deliberately NOT part of ``JobRequest``:
    the request is stored in ``JobRecord.request`` and returned by ``GET /jobs/{id}``, while the HTML is kept apart,
    short-lived, and never returned. The size limits and the encoding are enforced by the snapshot helpers.
    """

    snapshot: Annotated[str, Field(min_length=1, max_length=MAX_ENCODED_CHARS)] | None = None

    @model_validator(mode="after")
    def _snapshot_matches_mode(self) -> Self:
        snapshot_mode = self.target.render_mode is RenderMode.SNAPSHOT
        if snapshot_mode and self.snapshot is None:
            raise ValueError("snapshot is required when render_mode is 'snapshot'")
        if not snapshot_mode and self.snapshot is not None:
            raise ValueError("snapshot is only allowed when render_mode is 'snapshot'")
        return self

    def to_request(self) -> JobRequest:
        """The plain request that gets stored (without the HTML)."""
        return JobRequest(**{name: getattr(self, name) for name in JobRequest.model_fields})


# --------------------------------------------------------------------------- JobMessage
class JobMessage(ContractModel):
    schema_version: SchemaVersion = SCHEMA_VERSION
    job_id: Ulid
    trace_id: TraceId
    enqueued_at: UtcDatetime
    attempt_hint: Annotated[int, Field(ge=0)] = 0


# --------------------------------------------------------------------------- JobRecord
class JobResult(ContractModel):
    data: dict[str, Scalar]
    selectors_used: dict[str, str] = {}
    healed_fields: list[str] = []
    # Fields whose selector the LLM proposed in this job (a subset of ``healed_fields``; the rest were reused).
    llm_fields: list[str] = []


class JobError(ContractModel):
    code: ErrorCode
    message: Annotated[str, Field(max_length=1000)]
    retryable: bool = False


class JobRecord(ContractModel):
    schema_version: SchemaVersion = SCHEMA_VERSION
    job_id: Ulid
    trace_id: TraceId
    status: JobStatus
    request: JobRequest
    result: JobResult | None = None
    error: JobError | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    version: Annotated[int, Field(ge=1)]
    # Worker control (Sprint 2): `attempts` is the fencing token for job ownership and
    # `lease_expires_at` marks until when the current worker is the owner (RUNNING).
    attempts: Annotated[int, Field(ge=0)] = 0
    lease_expires_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _status_consistency(self) -> Self:
        done = self.status in (JobStatus.SUCCEEDED, JobStatus.HEALED)
        if done and (self.result is None or self.error is not None):
            raise ValueError(f"{self.status} exige result e proíbe error")
        if self.status is JobStatus.FAILED and self.error is None:
            raise ValueError("FAILED exige error")
        if self.status in (JobStatus.QUEUED, JobStatus.RUNNING) and self.result is not None:
            raise ValueError(f"{self.status} não pode ter result")
        return self


# --------------------------------------------------------------------------- JobEvent
class JobEvent(ContractModel):
    schema_version: SchemaVersion = SCHEMA_VERSION
    job_id: Ulid
    trace_id: TraceId
    seq: Annotated[int, Field(ge=0)] = 0
    type: EventType
    ts: UtcDatetime
    payload: dict[str, PayloadValue] = {}


# --------------------------------------------------------------------------- SelectorRecord
class SelectorRecord(ContractModel):
    schema_version: SchemaVersion = SCHEMA_VERSION
    domain: Hostname
    page_type: Slug
    field: Slug
    version: Annotated[int, Field(ge=1)]
    strategy: SelectorStrategy
    selector: Annotated[str, Field(min_length=1, max_length=512)]
    status: SelectorStatus
    dom_fingerprint: Sha256Hex | None = None
    source: SelectorSource
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    success_count: Annotated[int, Field(ge=0)] = 0
    failure_count: Annotated[int, Field(ge=0)] = 0
    created_at: UtcDatetime
    last_success_at: UtcDatetime | None = None
