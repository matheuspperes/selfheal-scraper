"""HTTP client of the selfheal ingest API for snapshot mode, plus the page-facing helpers built on it.

``SelfHealClient.heal`` serializes the live Playwright page, submits it, polls the job and checks the returned
selectors on the live page. ``PageReader.text`` is the everyday call: use the current selector, and heal once only if
it does not resolve.
"""

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from selfheal_contracts import (
    SCHEMA_VERSION,
    ExtractionSpec,
    FieldExpectation,
    FieldSpec,
    FieldType,
    JobOptions,
    JobRecord,
    JobStatus,
    JobSubmission,
    RenderMode,
    Target,
    encode_snapshot,
    new_ulid,
)
from selfheal_contracts import (
    SnapshotTooLargeError as ContractSnapshotTooLargeError,
)

from selfheal_client.errors import (
    ApiError,
    ConfigurationError,
    HealFailedError,
    HealTimeoutError,
    SelectorNotUsableError,
    SnapshotTooLargeError,
)
from selfheal_client.page import LiveReader, PageLike, capture_html, submitted_url

log = logging.getLogger("selfheal_client")

TERMINAL: Final = frozenset({JobStatus.SUCCEEDED, JobStatus.HEALED, JobStatus.FAILED})
RETRY_AFTER_CAP_S: Final = 10.0
MAX_ERROR_TEXT: Final = 200
MAX_HEAL_ATTEMPTS: Final = 5  # the API accepts 0..5; 0 would disable healing, which makes no sense for a heal call


@dataclass(frozen=True)
class Field:
    """A value to read from a page: the selector the caller uses today, and what the value is.

    ``description`` guides the LLM only; ``pattern`` (Rust regex, searched in the element's normalized text) and
    ``near_text`` (the label next to the value) are enforced by code, see docs/guia-de-uso.md.
    """

    name: str
    selector: str
    type: FieldType = FieldType.STRING
    description: str | None = None
    pattern: str | None = None
    near_text: str | None = None

    def spec(self) -> FieldSpec:
        expect = None
        if self.pattern is not None or self.near_text is not None:
            expect = _validated(lambda: FieldExpectation(pattern=self.pattern, near_text=self.near_text))
        return _validated(
            lambda: FieldSpec(name=self.name, type=self.type, description=self.description, expect=expect)
        )


@dataclass(frozen=True)
class HealOutcome:
    """What a heal call returned. ``healed_fields`` are the fields the worker repaired in this job, whatever the
    source: a new LLM proposal, or a selector reused from the shared store (no LLM call). ``llm_fields`` is the subset
    whose selector the LLM proposed in this job; it is empty when talking to a server that predates the field.
    ``selectors`` has EVERY requested field (a stored selector that still works is returned without any LLM call)."""

    selectors: Mapping[str, str]
    healed_fields: tuple[str, ...]
    job_id: str
    trace_id: str
    elapsed_s: float
    llm_fields: tuple[str, ...] = ()


def _validated[T](build: Callable[[], T]) -> T:
    """Runs a contract constructor; a validation failure becomes a ConfigurationError that quotes no input values."""
    try:
        return build()
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors(include_input=False)
        )
        raise ConfigurationError(f"invalid request: {problems}") from None


def _error_summary(response: httpx.Response) -> tuple[str | None, str]:
    """``(code, message)`` of the API's standard error body, bounded; never anything else from the body."""
    try:
        body = response.json()
        error = body["error"]
        code, message = error.get("code"), error.get("message")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, ""
    return (code if isinstance(code, str) else None), (message if isinstance(message, str) else "")[:MAX_ERROR_TEXT]


class SelfHealClient:
    """Client of the ingest API. Use it as a context manager; ``repr`` never shows the API key."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        *,
        http_client: httpx.Client | None = None,
        request_timeout_s: float = 15.0,
        max_retries: int = 3,
        backoff_s: float = 0.5,
        poll_interval_s: float = 0.5,
        live_wait_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        parts = urlsplit(api_url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigurationError("api_url must be an http(s) URL")
        if not api_key.strip():
            raise ConfigurationError("api_key must not be empty")
        if max_retries < 0 or backoff_s < 0 or poll_interval_s <= 0 or request_timeout_s <= 0 or live_wait_s < 0:
            raise ConfigurationError("retry, poll and timeout settings must be positive (retries/backoff may be 0)")
        self._base = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path.rstrip('/')}"
        self._api_key = api_key.strip()
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=request_timeout_s)
        self._max_retries = max_retries
        self._backoff_s = backoff_s
        self._poll_s = poll_interval_s
        self._live_wait_s = live_wait_s
        self._sleep = sleep
        self._clock = clock

    def __repr__(self) -> str:
        return f"SelfHealClient(api_url={self._base!r})"

    def __enter__(self) -> "SelfHealClient":
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    # ------------------------------------------------------------------ public API
    def heal(
        self,
        page: PageLike,
        *,
        domain: str,
        page_type: str,
        fields: Sequence[FieldSpec | Field],
        timeout_s: float = 60.0,
        max_heal_attempts: int = 2,
    ) -> HealOutcome:
        """Asks selfheal for working selectors for ``fields`` on the page the caller is on right now.

        Submits the page's HTML (see ``capture_html``), waits for the job and verifies on the LIVE page that every
        returned selector matches exactly one element (and, when a field has ``expect.pattern``, that its text
        matches). ``max_heal_attempts`` (1..5) is how many proposals the worker may try per field: more attempts mean
        more LLM calls per heal. Raises ``HealFailedError``, ``HealTimeoutError``, ``SelectorNotUsableError``,
        ``ApiError``...
        """
        if timeout_s <= 0:
            raise ConfigurationError("timeout_s must be positive")
        if not 1 <= max_heal_attempts <= MAX_HEAL_ATTEMPTS:
            raise ConfigurationError(f"max_heal_attempts must be between 1 and {MAX_HEAL_ATTEMPTS}")
        specs = [f.spec() if isinstance(f, Field) else f for f in fields]
        if not specs:
            raise ConfigurationError("fields must not be empty")
        url, host = submitted_url(page.url)
        if domain != host:
            raise ConfigurationError("domain must be the host of the page URL (lower case, without port)")
        started = self._clock()
        body = self._submission(page, url, domain, page_type, specs, max_heal_attempts)
        job = self._submit(body)
        log.info("heal_submitted", extra={"job_id": job.job_id, "trace_id": job.trace_id})
        job = self._wait(job, started + timeout_s)
        if job.status is JobStatus.FAILED:
            error = job.error
            code = error.code if error else "UNKNOWN"
            log.warning("heal_failed", extra={"job_id": job.job_id, "trace_id": job.trace_id, "code": code})
            raise HealFailedError(
                f"selfheal job {job.job_id} failed: {code}",
                job_id=job.job_id,
                code=code,
                retryable=bool(error and error.retryable),
            )
        selectors = self._live_checked(page, specs, dict(job.result.selectors_used) if job.result else {})
        healed = tuple(job.result.healed_fields) if job.result else ()
        llm = tuple(job.result.llm_fields) if job.result else ()
        log.info(
            "heal_done",
            extra={
                "job_id": job.job_id,
                "trace_id": job.trace_id,
                "healed": len(healed),
                "field_count": len(selectors),
            },
        )
        return HealOutcome(selectors, healed, job.job_id, job.trace_id, round(self._clock() - started, 3), llm)

    def reader(
        self,
        page: PageLike,
        *,
        domain: str,
        page_type: str,
        wait_s: float = 2.0,
        heal_timeout_s: float = 60.0,
        max_heal_attempts: int = 2,
    ) -> "PageReader":
        """A reader that remembers, for this page type, the selectors it had to heal (in memory only)."""
        return PageReader(
            self,
            page,
            domain=domain,
            page_type=page_type,
            wait_s=wait_s,
            heal_timeout_s=heal_timeout_s,
            max_heal_attempts=max_heal_attempts,
        )

    def live_reader(self, page: PageLike) -> LiveReader:
        """Reads the live page with this client's sleep/clock (used by ``heal`` and ``PageReader``)."""
        return LiveReader(page, sleep=self._sleep, clock=self._clock)

    # ------------------------------------------------------------------ submission
    def _submission(
        self, page: PageLike, url: str, domain: str, page_type: str, specs: list[FieldSpec], max_heal_attempts: int
    ) -> dict[str, Any]:
        html = capture_html(page)
        try:
            snapshot = encode_snapshot(html)
        except ContractSnapshotTooLargeError as exc:
            raise SnapshotTooLargeError(str(exc)) from None
        submission = _validated(
            lambda: JobSubmission(
                schema_version=SCHEMA_VERSION,
                idempotency_key=f"selfheal-client-{new_ulid()}",  # new per heal call, reused by its HTTP retries
                target=Target(url=url, domain=domain, page_type=page_type, render_mode=RenderMode.SNAPSHOT),
                extraction_spec=ExtractionSpec(fields=specs),
                snapshot=snapshot,
                options=JobOptions(max_heal_attempts=max_heal_attempts),
            )
        )
        return submission.model_dump(mode="json")

    def _submit(self, body: dict[str, Any]) -> JobRecord:
        return self._job(self._send("POST", "/jobs", json=body))

    def _wait(self, job: JobRecord, deadline: float) -> JobRecord:
        while job.status not in TERMINAL:
            if self._clock() >= deadline:
                raise HealTimeoutError(f"selfheal job {job.job_id} did not finish in time", job_id=job.job_id)
            self._sleep(self._poll_s)
            job = self._job(self._send("GET", f"/jobs/{job.job_id}"))
        return job

    @staticmethod
    def _job(response: httpx.Response) -> JobRecord:
        try:
            # responses ignore unknown keys (at any depth) so additive API fields never break an existing client;
            # requests stay strict (JobSubmission keeps extra="forbid")
            return JobRecord.model_validate(response.json(), extra="ignore")
        except (ValueError, ValidationError):
            raise ApiError("the API returned an unexpected job payload", status=response.status_code) from None

    def _live_checked(self, page: PageLike, specs: list[FieldSpec], used: Mapping[str, str]) -> dict[str, str]:
        live = self.live_reader(page)
        checked: dict[str, str] = {}
        for spec in specs:
            selector = used.get(spec.name)
            if selector is None:
                if spec.required:
                    raise SelectorNotUsableError(
                        f"selfheal returned no selector for required field {spec.name!r}",
                        field=spec.name,
                        selector="",
                        matches=0,
                    )
                continue
            pattern = spec.expect.pattern if spec.expect else None
            if live.read(selector, pattern, self._live_wait_s) is None:
                raise _unusable(spec.name, selector, live.count(selector), pattern is not None)
            checked[spec.name] = selector
        return checked

    # ------------------------------------------------------------------ HTTP with bounded retries
    def _send(self, method: str, path: str, *, json: Any = None) -> httpx.Response:
        """429, 5xx and connection errors are retried with exponential backoff; any other error is final."""
        reason = ""
        for attempt in range(self._max_retries + 1):
            retry_after: float | None = None
            try:
                response = self._http.request(method, self._base + path, headers=self._headers(), json=json)
            except httpx.TransportError as exc:
                reason = type(exc).__name__
            else:
                if response.status_code < 400:
                    return response
                if response.status_code != 429 and response.status_code < 500:
                    raise self._api_error(response)
                reason = f"HTTP {response.status_code}"
                retry_after = _retry_after(response)
            if attempt < self._max_retries:
                self._sleep(max(self._backoff_s * 2**attempt, retry_after or 0.0))
        raise ApiError(f"{method} {path} failed after {self._max_retries + 1} attempts ({reason})")

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key, "accept": "application/json"}

    @staticmethod
    def _api_error(response: httpx.Response) -> ApiError | SnapshotTooLargeError:
        code, message = _error_summary(response)
        if response.status_code == 413:
            return SnapshotTooLargeError("the API rejected the snapshot as too large")
        detail = f" ({code}: {message})" if code else ""
        return ApiError(f"the API answered HTTP {response.status_code}{detail}", status=response.status_code, code=code)


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after", "")
    if not raw.isdigit():
        return None
    return min(float(raw), RETRY_AFTER_CAP_S)


def _unusable(name: str, selector: str, matches: int | None, had_pattern: bool) -> SelectorNotUsableError:
    count = matches if matches is not None else 0
    if count == 1:
        reason = "its text is empty" + (" or does not match expect.pattern" if had_pattern else "")
    else:
        reason = f"it matches {count} elements on the live page (exactly 1 is required)"
    return SelectorNotUsableError(
        f"the selector selfheal returned for field {name!r} is not usable: {reason}",
        field=name,
        selector=selector,
        matches=count,
    )


@dataclass
class PageReader:
    """Reads text from a page with the "try, heal once, retry" policy.

    Selectors that had to be healed are remembered in memory, so later reads go straight to them. ``last_heal`` is the
    outcome of the heal done by the most recent ``text`` call (None when that call needed none).
    """

    client: SelfHealClient
    page: PageLike
    domain: str
    page_type: str
    wait_s: float = 2.0
    heal_timeout_s: float = 60.0
    max_heal_attempts: int = 2
    last_heal: HealOutcome | None = field(default=None, init=False)
    _selectors: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    @property
    def selectors(self) -> dict[str, str]:
        """The healed selectors remembered so far (field name -> selector)."""
        return dict(self._selectors)

    def text(self, spec: Field) -> str:
        """The field's text. Tries the remembered (else the field's own) selector for up to ``wait_s``; if it does not
        resolve to exactly one element (or its text does not match ``pattern``), heals once and reads again."""
        self.last_heal = None
        live = self.client.live_reader(self.page)
        selector = self._selectors.get(spec.name, spec.selector)
        value = live.read(selector, spec.pattern, self.wait_s)
        if value is not None:
            return value
        outcome = self.client.heal(
            self.page,
            domain=self.domain,
            page_type=self.page_type,
            fields=[spec],
            timeout_s=self.heal_timeout_s,
            max_heal_attempts=self.max_heal_attempts,
        )
        self.last_heal = outcome
        selector = outcome.selectors[spec.name]
        value = live.read(selector, spec.pattern, self.wait_s)
        if value is None:  # the page changed again between the check in heal() and now
            raise _unusable(spec.name, selector, live.count(selector), spec.pattern is not None)
        self._selectors[spec.name] = selector
        return value
