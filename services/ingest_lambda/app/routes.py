"""API routing and use cases (independent of AWS Lambda; receives ApiRequest)."""

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from selfheal_contracts import (
    EventType,
    JobEvent,
    JobMessage,
    JobRecord,
    JobRequest,
    JobStatus,
    JobSubmission,
    RenderMode,
    SnapshotError,
    SnapshotTooLargeError,
    decompress_html,
    is_ulid,
    new_ulid,
)
from selfheal_contracts.snapshot import MAX_COMPRESSED_BYTES, MAX_ENCODED_CHARS, decode_base64

from app.auth import ApiKeyProvider, require_api_key
from app.config import Settings
from app.errors import (
    ApiError,
    BadRequest,
    EnqueueFailed,
    MethodNotAllowed,
    NotFound,
    PayloadTooLarge,
    PublishError,
    RepositoryError,
    ValidationFailed,
)
from app.http import ApiRequest, ApiResponse
from app.logging_utils import get_logger, trace_id_var
from app.metrics import summarize
from app.publisher import JobPublisher
from app.repo import JobRepository, request_hash

_TRACE_RE = re.compile(r"^[0-9a-f]{32}$")
_EVENTS_RE = re.compile(r"^/jobs/([^/]+)/events$")
_JOB_RE = re.compile(r"^/jobs/([^/]+)$")
_MAX_EVENTS_LIMIT = 200
_DEFAULT_EVENTS_LIMIT = 100

log = get_logger()


@dataclass(frozen=True)
class Dependencies:
    settings: Settings
    repo: JobRepository
    publisher: JobPublisher
    api_key: ApiKeyProvider
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    new_job_id: Callable[[], str] = new_ulid
    new_trace_id: Callable[[], str] = lambda: uuid.uuid4().hex


class IngestService:
    def __init__(self, deps: Dependencies) -> None:
        self._d = deps

    # ------------------------------------------------------------------ entry
    def handle(self, request: ApiRequest) -> ApiResponse:
        trace_id = request.headers.get("x-trace-id", "")
        trace_id = trace_id if _TRACE_RE.match(trace_id) else self._d.new_trace_id()
        token = trace_id_var.set(trace_id)
        try:
            try:
                response = self._dispatch(request, trace_id)
            except ApiError as exc:
                if exc.status >= 500:
                    log.error("api_error", extra={"code": exc.code, "path": request.path})
                response = self._error(exc, trace_id)
            except Exception:
                log.exception("unhandled_error", extra={"path": request.path})
                response = self._error(ApiError(500, "INTERNAL_ERROR", "erro interno"), trace_id)
            log.info("request", extra={"method": request.method, "path": request.path, "status": response.status})
        finally:
            trace_id_var.reset(token)
        return ApiResponse(response.status, response.body, {**response.headers, "x-trace-id": trace_id})

    def _dispatch(self, request: ApiRequest, trace_id: str) -> ApiResponse:
        path = request.path.rstrip("/") or "/"
        if path == "/healthz":
            self._allow(request, "GET")
            return ApiResponse(200, {"status": "ok"})

        require_api_key(request.headers, self._d.api_key())

        if path == "/jobs":
            self._allow(request, "POST")
            return self._create_job(request, trace_id)
        if path == "/metrics/summary":
            self._allow(request, "GET")
            return self._metrics()
        if match := _EVENTS_RE.match(path):
            self._allow(request, "GET")
            return self._list_events(match.group(1), request)
        if match := _JOB_RE.match(path):
            self._allow(request, "GET")
            return self._get_job(match.group(1))
        raise NotFound("rota não encontrada")

    @staticmethod
    def _allow(request: ApiRequest, method: str) -> None:
        if request.method != method:
            raise MethodNotAllowed()

    @staticmethod
    def _error(exc: ApiError, trace_id: str) -> ApiResponse:
        error: dict[str, Any] = {"code": exc.code, "message": exc.message, "trace_id": trace_id}
        if exc.details is not None:
            error["details"] = exc.details
        headers = {"allow": "GET, POST"} if exc.status == 405 else {}
        return ApiResponse(exc.status, {"error": error}, headers)

    # ------------------------------------------------------------------ POST /jobs
    def _create_job(self, request: ApiRequest, trace_id: str) -> ApiResponse:
        payload = self._parse_body(request)
        try:
            submission = JobSubmission.model_validate(payload)
        except ValidationError as exc:
            raise ValidationFailed(_format_validation_errors(exc)) from exc
        job_request = submission.to_request()
        compressed, snapshot_sha256 = self._read_snapshot(submission)

        now = self._d.clock()
        candidate = JobRecord(
            job_id=self._d.new_job_id(),
            trace_id=trace_id,
            status=JobStatus.QUEUED,
            request=job_request,
            created_at=now,
            updated_at=now,
            version=1,
        )
        stored, created = self._d.repo.create_job(
            candidate, request_hash(_hash_payload(job_request, snapshot_sha256)), compressed
        )
        body = stored.model_dump(mode="json")
        if not created:
            log.info("idempotent_replay", extra={"job_id": stored.job_id})
            return ApiResponse(200, body, {"location": f"/jobs/{stored.job_id}", "x-idempotent-replay": "true"})

        message = JobMessage(job_id=stored.job_id, trace_id=trace_id, enqueued_at=now)
        try:
            self._d.publisher.publish(message)
        except PublishError as exc:
            log.error("enqueue_failed", extra={"job_id": stored.job_id, "error": str(exc)})
            self._compensate(stored, now, has_snapshot=compressed is not None)
            raise EnqueueFailed() from exc

        self._record_event(stored, EventType.JOB_ENQUEUED, now)
        return ApiResponse(202, body, {"location": f"/jobs/{stored.job_id}"})

    def _compensate(self, job: JobRecord, now: datetime, *, has_snapshot: bool = False) -> None:
        try:
            self._d.repo.mark_enqueue_failed(job.job_id, job.request.idempotency_key, now, has_snapshot=has_snapshot)
        except RepositoryError:
            log.exception("compensation_failed", extra={"job_id": job.job_id})
            return
        self._record_event(job, EventType.JOB_FAILED, now, {"error_code": "ENQUEUE_FAILED"}, seq=1)

    def _record_event(
        self, job: JobRecord, type_: EventType, ts: datetime, payload: dict[str, Any] | None = None, seq: int = 0
    ) -> None:
        """Events are telemetry: failing to write them never fails the request."""
        try:
            self._d.repo.put_event(
                JobEvent(job_id=job.job_id, trace_id=job.trace_id, seq=seq, type=type_, ts=ts, payload=payload or {})
            )
        except RepositoryError:
            log.exception("event_write_failed", extra={"job_id": job.job_id, "event": type_.value})

    def _parse_body(self, request: ApiRequest) -> Any:
        settings = self._d.settings
        if len(request.body) > settings.max_body_bytes:
            raise PayloadTooLarge(settings.max_body_bytes)
        try:
            payload = json.loads(request.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BadRequest("INVALID_JSON", "corpo não é JSON válido") from exc
        # Only snapshot requests (which carry a page) may exceed the limit that every other mode keeps.
        plain_limit = min(settings.max_plain_body_bytes, settings.max_body_bytes)
        if not _is_snapshot_payload(payload):
            if len(request.body) > plain_limit:
                raise PayloadTooLarge(plain_limit)
        elif isinstance(encoded := payload.get("snapshot"), str) and len(encoded) > MAX_ENCODED_CHARS:
            # over the limit, not malformed: 413 (the model's max_length would answer 422)
            raise PayloadTooLarge(f"snapshot exceeds {MAX_COMPRESSED_BYTES} bytes once compressed")
        return payload

    @staticmethod
    def _read_snapshot(submission: JobSubmission) -> tuple[bytes | None, str | None]:
        """(compressed bytes to store, sha256 of the decompressed html) of a snapshot request; (None, None) otherwise.

        Raises 413/422 without echoing any part of the payload.
        """
        if submission.snapshot is None:
            return None, None
        try:
            compressed = decode_base64(submission.snapshot)
            html = decompress_html(compressed)
        except SnapshotTooLargeError as exc:
            raise PayloadTooLarge(str(exc)) from exc
        except SnapshotError as exc:
            raise ValidationFailed([{"loc": "snapshot", "msg": str(exc), "type": "snapshot_invalid"}]) from exc
        return compressed, hashlib.sha256(html.encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------ GET
    def _get_job(self, job_id: str) -> ApiResponse:
        job = self._d.repo.get_job(job_id) if is_ulid(job_id) else None
        if job is None:
            raise NotFound("job não encontrado")
        return ApiResponse(200, job.model_dump(mode="json"))

    def _list_events(self, job_id: str, request: ApiRequest) -> ApiResponse:
        limit = _parse_limit(request.query.get("limit"))
        after = request.query.get("after")
        if after is not None and not after.startswith("EVT#"):
            raise BadRequest("INVALID_CURSOR", "cursor 'after' inválido")
        if not is_ulid(job_id) or self._d.repo.get_job(job_id) is None:
            raise NotFound("job não encontrado")
        events, cursor = self._d.repo.list_events(job_id, after=after, limit=limit)
        return ApiResponse(
            200, {"job_id": job_id, "events": [e.model_dump(mode="json") for e in events], "next_after": cursor}
        )

    def _metrics(self) -> ApiResponse:
        statuses, events, truncated = self._d.repo.scan_for_metrics(self._d.settings.metrics_max_scan_items)
        return ApiResponse(200, summarize(statuses, events, truncated=truncated))


def _parse_limit(raw: str | None) -> int:
    if raw is None:
        return _DEFAULT_EVENTS_LIMIT
    try:
        value = int(raw)
    except ValueError as exc:
        raise BadRequest("INVALID_QUERY", "limit deve ser inteiro") from exc
    if not 1 <= value <= _MAX_EVENTS_LIMIT:
        raise BadRequest("INVALID_QUERY", f"limit deve estar entre 1 e {_MAX_EVENTS_LIMIT}")
    return value


def _format_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": ".".join(str(p) for p in e["loc"]), "msg": e["msg"], "type": e["type"]}
        for e in exc.errors(include_url=False, include_context=False, include_input=False)
    ]


def _is_snapshot_payload(payload: Any) -> bool:
    target = payload.get("target") if isinstance(payload, dict) else None
    return isinstance(target, dict) and target.get("render_mode") == RenderMode.SNAPSHOT.value


def _hash_payload(job_request: JobRequest, snapshot_sha256: str | None = None) -> dict[str, Any]:
    """Request body for the idempotency hash.

    ``exclude_none`` keeps optional contract members that the client did not send (e.g. ``description``, ``expect``)
    out of the hash, so a request that does not use them hashes exactly as it did before they existed.
    """
    body = job_request.model_dump(mode="json", exclude_none=True)
    if snapshot_sha256 is not None:
        body["snapshot_sha256"] = snapshot_sha256
    return body
