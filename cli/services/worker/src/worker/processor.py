"""Processamento de UM job: aquisição de lease, extração com seletores em cache e persistência do desfecho.

Quebra de seletor: para evitar falso positivo por página defeituosa, só é confirmada após duas extrações
consecutivas (a 2ª com a página rebuscada): 1ª falha -> SUSPECT, 2ª -> BROKEN. Um sucesso na 2ª extração devolve
o seletor a ACTIVE.

Confirmada a quebra:
* sem `Healer` (ou com options.max_heal_attempts = 0) o job falha com SELECTOR_BROKEN (comportamento da Sprint 2);
* com `Healer` o campo é curado (cache-first -> single-flight -> LLM), a página já baixada é reextraída e o job
  termina HEALED; se o healing esgota, termina FAILED/HEAL_EXHAUSTED e a mensagem é copiada para a DLQ.
"""

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from selfheal_contracts import (
    EventType,
    ExtractionSpec,
    JobError,
    JobMessage,
    JobRecord,
    JobResult,
    JobStatus,
    SelectorRecord,
    SelectorStatus,
)

from worker.backoff import compute_backoff_seconds
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.errors import (
    FieldFailure,
    HealExhaustedError,
    LeaseLostError,
    PermanentError,
    SelectorBrokenError,
    TransientError,
)
from worker.healing.service import HealedField, Healer, HealRequest
from worker.heartbeat import Heartbeat
from worker.logging_utils import get_logger, job_id_var, trace_id_var
from worker.observability.events import EventWriter, JobEventLog
from worker.repo.state import AcquireKind, JobStateRepository
from worker.scraper.extractor import extract
from worker.scraper.fetcher import FetchedPage, PageFetcher

log = get_logger()
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


class Action(StrEnum):
    ACK = "ACK"  # estado final persistido: apagar a mensagem
    RETRY = "RETRY"  # devolver à fila após `delay_s`
    DEAD_LETTER = "DEAD_LETTER"  # tentativas esgotadas: deixar a SQS mover para a DLQ
    POISON = "POISON"  # mensagem inválida: DLQ imediata
    DLQ = "DLQ"  # estado final persistido, mas a mensagem deve ir à DLQ agora (ex.: HEAL_EXHAUSTED)
    ABANDON = "ABANDON"  # lease perdido: outro worker é o dono, não mexer na mensagem


@dataclass(frozen=True)
class MessageOutcome:
    action: Action
    delay_s: int = 0
    reason: str = ""


def _safe_code(code: str) -> str:
    code = code.upper()
    return code if _CODE_RE.match(code) else "UNKNOWN_ERROR"


class JobProcessor:
    def __init__(
        self,
        settings: Settings,
        states: JobStateRepository,
        cache: SelectorCache,
        fetcher: PageFetcher,
        events: EventWriter,
        *,
        healer: Healer | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._s = settings
        self._states = states
        self._cache = cache
        self._fetcher = fetcher
        self._events = events
        self._healer = healer
        self._sleep = sleep
        self._clock = clock

    # ------------------------------------------------------------------ entrada
    def process(self, message: JobMessage, receive_count: int, extend_visibility: Callable[[], None]) -> MessageOutcome:
        trace_token = trace_id_var.set(message.trace_id)
        job_token = job_id_var.set(message.job_id)
        try:
            return self._process(message, receive_count, extend_visibility)
        finally:
            trace_id_var.reset(trace_token)
            job_id_var.reset(job_token)

    def _process(
        self, message: JobMessage, receive_count: int, extend_visibility: Callable[[], None]
    ) -> MessageOutcome:
        acquired = self._states.acquire(message.job_id, self._s.lease_seconds)
        if acquired.kind is AcquireKind.NOT_FOUND:
            return MessageOutcome(Action.POISON, reason="JOB_NOT_FOUND")
        job = acquired.job
        assert job is not None  # noqa: S101 - invariante de AcquireResult fora de NOT_FOUND
        if acquired.kind is AcquireKind.TERMINAL:
            JobEventLog(self._events, job.job_id, message.trace_id, job.attempts, owned=False).emit(
                EventType.DUPLICATE_IGNORED, status=job.status.value, receive_count=receive_count
            )
            log.info("duplicate_ignored", extra={"status": job.status.value})
            return MessageOutcome(Action.ACK, reason="DUPLICATE")
        if acquired.kind is AcquireKind.HELD:
            delay = max(1, math.ceil(acquired.lease_remaining_s) + 1)
            log.info("lease_held", extra={"delay_s": delay})
            return MessageOutcome(Action.RETRY, delay_s=delay, reason="LEASE_HELD")

        elog = JobEventLog(self._events, job.job_id, message.trace_id, job.attempts)
        elog.emit(
            EventType.JOB_STARTED,
            attempt=job.attempts,
            receive_count=receive_count,
            reacquired=acquired.kind is AcquireKind.REACQUIRED,
        )
        started = time.monotonic()

        def beat() -> None:
            extend_visibility()
            self._states.extend_lease(job.job_id, job.attempts, self._s.lease_seconds)

        interval = max(1.0, min(self._s.visibility_timeout_seconds, self._s.lease_seconds) / 3)
        error: Exception | None = None
        result: JobResult | None = None
        with Heartbeat(interval, beat):  # encerrado antes de concluir o job (evita corrida com o lease)
            try:
                result = self._execute(job, elog)
            except Exception as exc:
                error = exc

        try:
            if error is None and result is not None:
                return self._succeed(job, elog, result, started)
            return self._handle_error(job, elog, error, receive_count)
        except LeaseLostError:
            log.warning("lease_lost_on_completion")
            return MessageOutcome(Action.ABANDON, reason="LEASE_LOST")

    # ------------------------------------------------------------------ desfechos
    def _succeed(self, job: JobRecord, elog: JobEventLog, result: JobResult, started: float) -> MessageOutcome:
        status = JobStatus.HEALED if result.healed_fields else JobStatus.SUCCEEDED
        self._states.complete(job, status, result=result)
        elog.emit(
            EventType.JOB_SUCCEEDED,
            status=status.value,
            healed_fields=",".join(result.healed_fields),
            fields=len(result.data),
            attempts=job.attempts,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        log.info("job_succeeded", extra={"attempts": job.attempts})
        return MessageOutcome(Action.ACK)

    def _handle_error(
        self, job: JobRecord, elog: JobEventLog, error: Exception | None, receive_count: int
    ) -> MessageOutcome:
        if isinstance(error, LeaseLostError):
            return MessageOutcome(Action.ABANDON, reason="LEASE_LOST")
        if isinstance(error, HealExhaustedError):
            self._fail(job, elog, "HEAL_EXHAUSTED", str(error))
            return MessageOutcome(Action.DLQ, reason="HEAL_EXHAUSTED")
        if isinstance(error, SelectorBrokenError):
            return self._fail(job, elog, "SELECTOR_BROKEN", str(error))
        if isinstance(error, PermanentError):
            return self._fail(job, elog, error.code, str(error))
        if isinstance(error, TransientError):
            return self._on_transient(job, elog, error, receive_count)
        log.error("unexpected_error", exc_info=error)
        wrapped = TransientError(f"{type(error).__name__}: {error}", code="INTERNAL_ERROR")
        return self._on_transient(job, elog, wrapped, receive_count)

    def _fail(
        self, job: JobRecord, elog: JobEventLog, code: str, message: str, *, retryable: bool = False
    ) -> MessageOutcome:
        code = _safe_code(code)
        self._states.complete(
            job, JobStatus.FAILED, error=JobError(code=code, message=message[:1000], retryable=retryable)
        )
        elog.emit(EventType.JOB_FAILED, code=code, retryable=retryable, attempts=job.attempts)
        log.warning("job_failed", extra={"code": code, "detail": message[:300]})
        return MessageOutcome(Action.ACK, reason=code)

    def _on_transient(
        self, job: JobRecord, elog: JobEventLog, error: TransientError, receive_count: int
    ) -> MessageOutcome:
        if receive_count >= self._s.max_receive_count:
            self._fail(job, elog, "RETRIES_EXHAUSTED", f"{error.code}: {error}")
            # Não apaga a mensagem: no próximo recebimento a SQS (redrive policy) a move para a DLQ.
            return MessageOutcome(Action.DEAD_LETTER, reason=error.code)
        try:
            self._states.release(job.job_id, job.attempts)
        except LeaseLostError:
            return MessageOutcome(Action.ABANDON, reason="LEASE_LOST")
        except TransientError:
            log.warning("release_failed")  # o lease expira sozinho
        delay = compute_backoff_seconds(
            receive_count,
            base=self._s.backoff_base_seconds,
            cap=self._s.backoff_cap_seconds,
            retry_after=error.retry_after_s,
        )
        elog.emit(
            EventType.RETRY_SCHEDULED,
            delay_s=delay,
            reason=error.code,
            receive_count=receive_count,
            error=str(error)[:200],
        )
        log.warning("retry_scheduled", extra={"delay_s": delay, "reason": error.code})
        return MessageOutcome(Action.RETRY, delay_s=delay, reason=error.code)

    # ------------------------------------------------------------------ extração
    def _execute(self, job: JobRecord, elog: JobEventLog) -> JobResult:
        target = job.request.target
        spec = job.request.extraction_spec
        options = job.request.options
        can_heal = self._healer is not None and options.max_heal_attempts >= 1
        records: dict[str, SelectorRecord] = {}
        missing: list[FieldFailure] = []
        for field in spec.fields:
            hit = self._cache.lookup(target.domain, target.page_type, field.name)
            if hit is None:
                elog.emit(EventType.CACHE_MISS, field=field.name)
                if field.required:
                    missing.append(FieldFailure(field.name, None, "no_selector", "nenhum seletor ACTIVE/SUSPECT"))
                continue
            elog.emit(
                EventType.CACHE_HIT,
                field=field.name,
                version=hit.record.version,
                status=hit.record.status.value,
                layer=hit.layer,
            )
            records[field.name] = hit.record

        healed: dict[str, HealedField] = {}
        timeout = float(options.timeout_s)

        def fetch() -> FetchedPage:
            return self._fetcher.fetch(target.url, target.render_mode.value, timeout)

        def heal(html: str, failures: list[FieldFailure], *, allow_reuse: bool = True) -> None:
            for name, result in self._heal_fields(job, elog, html, failures, records, allow_reuse).items():
                healed[name] = result
                records[name] = result.record

        page: FetchedPage | None = None
        forced = options.force_heal and can_heal
        if missing or forced:
            if missing:
                self._emit_broken(elog, missing, records, {})
                if not can_heal:
                    raise SelectorBrokenError(missing)
            page = fetch()
            if missing:
                heal(page.html, missing)
            if forced:  # force_heal: pede uma nova proposta ao LLM para os campos que ainda têm seletor utilizável
                heal(
                    page.html,
                    [
                        FieldFailure(f.name, records[f.name].selector, "forced", "force_heal")
                        for f in spec.fields
                        if f.name in records and f.name not in healed
                    ],
                    allow_reuse=False,
                )

        for attempt in (1, 2):
            current = page if page is not None and attempt == 1 else fetch()
            try:
                outcome = extract(current.html, spec, self._selectors(records))
            except SelectorBrokenError as exc:
                statuses = {
                    f.field: self._cache.record_failure(records[f.field])
                    for f in exc.failures
                    if f.field in records and f.field not in healed
                }
                confirmed = all(s is SelectorStatus.BROKEN for s in statuses.values())
                if attempt < 2 and not confirmed:
                    log.info("selector_suspect_refetching", extra={"fields": sorted(statuses)})
                    self._sleep(self._s.confirm_delay_seconds)
                    continue
                self._emit_broken(elog, exc.failures, records, statuses)
                if not can_heal:
                    raise
                pending = [f for f in exc.failures if f.field not in healed]
                if not pending:  # um seletor recém-curado voltou a falhar: não há o que tentar de novo
                    raise HealExhaustedError(exc.failures[0].field, f"extração falhou após o healing: {exc}") from exc
                heal(current.html, pending)
                try:
                    outcome = extract(current.html, spec, self._selectors(records))
                except SelectorBrokenError as again:
                    raise HealExhaustedError(
                        again.failures[0].field if again.failures else "?", f"extração falhou após o healing: {again}"
                    ) from again
            for name in outcome.selectors_used:
                if name in records:
                    self._cache.record_success(records[name])
            return JobResult(data=outcome.data, selectors_used=outcome.selectors_used, healed_fields=sorted(healed))
        raise SelectorBrokenError([])  # inalcançável: o loop sempre retorna ou levanta

    @staticmethod
    def _selectors(records: dict[str, SelectorRecord]) -> dict[str, str]:
        return {name: record.selector for name, record in records.items()}

    def _heal_fields(
        self,
        job: JobRecord,
        elog: JobEventLog,
        html: str,
        failures: list[FieldFailure],
        records: dict[str, SelectorRecord],
        allow_reuse: bool,
    ) -> dict[str, HealedField]:
        healer = self._healer
        if healer is None:  # pragma: no cover - guardado por can_heal
            raise SelectorBrokenError(failures)
        target = job.request.target
        by_name = {f.name: f for f in ExtractionSpec.model_validate(job.request.extraction_spec).fields}
        out: dict[str, HealedField] = {}
        for failure in failures:
            out[failure.field] = healer.heal(
                HealRequest(
                    job_id=job.job_id,
                    trace_id=trace_id_var.get() or "",
                    domain=target.domain,
                    page_type=target.page_type,
                    html=html,
                    field=by_name[failure.field],
                    events=elog,
                    max_attempts=job.request.options.max_heal_attempts,
                    broken=records.get(failure.field),
                    failure=failure,
                    allow_reuse=allow_reuse,
                )
            )
        return out

    @staticmethod
    def _emit_broken(
        elog: JobEventLog,
        failures: list[FieldFailure],
        records: dict[str, SelectorRecord],
        statuses: dict[str, SelectorStatus],
    ) -> None:
        for failure in failures:
            record = records.get(failure.field)
            status = statuses.get(failure.field)
            elog.emit(
                EventType.SELECTOR_BROKEN,
                field=failure.field,
                selector=failure.selector,
                reason=failure.reason,
                detail=failure.detail[:200],
                version=record.version if record else None,
                selector_status=status.value if status else None,
            )
