"""Healer: cache-first rigoroso + single-flight + execução do grafo para UM campo quebrado.

Ordem de decisão (a IA é o último recurso):
  1. cache-first (a): existe seletor utilizável mais novo (outro worker curou) ou com o mesmo dom_fingerprint e que
     VALIDA no DOM atual?  -> reutiliza, sem IA, evento CACHE_HIT(reason=healed_by_peer).
  2. single-flight (b): lock otimista por (domain, page_type, field). Só o líder chama o LLM; os seguidores esperam a
     promoção do líder e a reutilizam (evento HEAL_DEDUPED). N jobs simultâneos => UMA chamada de IA.
  3. o líder roda o grafo; ao esgotar, marca falha com cooldown (os demais falham rápido, sem repetir a IA).
"""

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from selfheal_contracts import EventType, FieldSpec, SelectorRecord

from worker.cache.selector_cache import USABLE, SelectorCache
from worker.config import Settings
from worker.errors import (
    FieldFailure,
    HealExhaustedError,
    PermanentError,
    PromotionConflictError,
    TransientError,
)
from worker.healing.graph import run_heal_graph
from worker.healing.lock import HealLock, LockKind
from worker.healing.models import HealContext, HealResult
from worker.healing.pruner import compute_fingerprint
from worker.healing.validator import validate_selector
from worker.llm.base import LLMPermanentError, LLMTransientError
from worker.logging_utils import get_logger
from worker.observability.events import JobEventLog
from worker.observability.metrics import HealMetrics

log = get_logger()
Source = Literal["llm", "reused", "deduped"]


@dataclass(frozen=True)
class HealRequest:
    job_id: str
    trace_id: str
    domain: str
    page_type: str
    html: str
    field: FieldSpec
    events: JobEventLog
    max_attempts: int
    broken: SelectorRecord | None = None
    failure: FieldFailure | None = None
    allow_reuse: bool = True  # False em force_heal: o chamador quer uma nova proposta do LLM


@dataclass(frozen=True)
class HealedField:
    field: str
    record: SelectorRecord
    source: Source
    tokens_in: int = 0
    tokens_out: int = 0


GraphRunner = Callable[[Any, HealContext], HealResult]


class Healer:
    def __init__(
        self,
        settings: Settings,
        cache: SelectorCache,
        locks: HealLock,
        graph: Any,
        *,
        runner: GraphRunner = run_heal_graph,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        metrics: HealMetrics | None = None,
    ) -> None:
        self.metrics = metrics if metrics is not None else HealMetrics()
        self._s = settings
        self._cache = cache
        self._locks = locks
        self._graph = graph
        self._runner = runner
        self._sleep = sleep
        self._monotonic = monotonic
        self._clock = clock
        self._stats_lock = threading.Lock()
        self.llm_runs = 0  # execuções do grafo (para métricas/diagnóstico)

    # ------------------------------------------------------------------ API
    def heal(self, req: HealRequest) -> HealedField:
        try:
            healed = self._heal(req)
        except HealExhaustedError as exc:
            self.metrics.record_exhausted(exc.tokens)
            self.metrics.log_snapshot()
            raise
        except (TransientError, PermanentError):
            self.metrics.record_error()
            raise
        self.metrics.record_healed(healed.source, healed.tokens_in, healed.tokens_out)
        self.metrics.log_snapshot()
        return healed

    def _heal(self, req: HealRequest) -> HealedField:
        fingerprint = compute_fingerprint(req.html)
        if req.allow_reuse:
            reused = self._find_reusable(req, fingerprint)
            if reused is not None:
                self._emit_reuse(req, reused, reason="healed_by_peer")
                return HealedField(req.field.name, reused, "reused")

        owner = f"{uuid.uuid4().hex[:12]}"
        started = self._monotonic()
        while True:
            lock = self._locks.try_acquire(
                req.domain, req.page_type, req.field.name, owner, self._s.heal_lock_lease_seconds
            )
            if lock.kind is LockKind.ACQUIRED:
                return self._lead(req, fingerprint, owner)
            if lock.kind is LockKind.FAILED_RECENTLY:
                raise HealExhaustedError(
                    req.field.name, f"healing falhou há instantes; novo ciclo em ~{lock.expires_in_s}s (cooldown)"
                )
            # HELD: outro worker/thread é o líder. Espera a promoção dele e a reutiliza (single-flight).
            peer = self._find_reusable(req, fingerprint)
            if peer is not None:
                req.events.emit(
                    EventType.HEAL_DEDUPED,
                    field=req.field.name,
                    version=peer.version,
                    waited_s=round(self._monotonic() - started, 3),
                )
                return HealedField(req.field.name, peer, "deduped")
            if self._monotonic() - started >= self._s.heal_wait_timeout_seconds:
                raise TransientError(
                    f"{req.field.name}: healing em andamento por outro worker", code="HEAL_IN_PROGRESS", retry_after_s=5
                )
            self._sleep(self._s.heal_poll_seconds)

    # ------------------------------------------------------------------ cache-first
    def _find_reusable(self, req: HealRequest, fingerprint: str) -> SelectorRecord | None:
        candidate = self._cache.latest(req.domain, req.page_type, req.field.name, usable_only=True)
        if candidate is None or candidate.status not in USABLE:
            return None
        failing = req.failure.selector if req.failure else None
        newer = req.broken is None or candidate.version > req.broken.version
        same_layout = candidate.dom_fingerprint == fingerprint
        if candidate.selector == failing or not (newer or same_layout):
            return None
        # nunca confia no cache às cegas: o seletor do par precisa VALIDAR neste DOM
        if not validate_selector(req.html, req.field, candidate.selector, strategy=candidate.strategy.value).ok:
            return None
        return candidate

    @staticmethod
    def _emit_reuse(req: HealRequest, record: SelectorRecord, *, reason: str) -> None:
        req.events.emit(
            EventType.CACHE_HIT,
            field=req.field.name,
            reason=reason,
            version=record.version,
            layer="dynamodb",
            fingerprint=record.dom_fingerprint,
        )

    # ------------------------------------------------------------------ líder
    def _lead(self, req: HealRequest, fingerprint: str, owner: str) -> HealedField:
        domain, page_type, field = req.domain, req.page_type, req.field.name
        marked_failed = False
        try:
            if req.allow_reuse:  # double-checked locking: um líder anterior pode ter acabado de promover
                reused = self._find_reusable(req, fingerprint)
                if reused is not None:
                    self._emit_reuse(req, reused, reason="healed_by_peer")
                    return HealedField(field, reused, "reused")

            ctx = HealContext(
                job_id=req.job_id,
                trace_id=req.trace_id,
                domain=domain,
                page_type=page_type,
                field=req.field,
                html=req.html,
                max_attempts=req.max_attempts,
                events=req.events,
                broken=req.broken,
                failure=req.failure,
                heartbeat=lambda: self._locks.renew(domain, page_type, field, owner, self._s.heal_lock_lease_seconds),
            )
            with self._stats_lock:
                self.llm_runs += 1
            try:
                result = self._runner(self._graph, ctx)
            except LLMTransientError as exc:
                raise TransientError(
                    f"LLM indisponível: {exc}", code="LLM_UNAVAILABLE", retry_after_s=exc.retry_after_s
                ) from exc
            except LLMPermanentError as exc:
                raise PermanentError(f"o provedor de LLM recusou a requisição: {exc}", code="LLM_ERROR") from exc
            except PromotionConflictError:
                peer = self._find_reusable(req, fingerprint)
                if peer is None:
                    raise TransientError(f"{field}: conflito de promoção", code="HEAL_CONFLICT") from None
                req.events.emit(EventType.HEAL_DEDUPED, field=field, version=peer.version, waited_s=0.0)
                return HealedField(field, peer, "deduped")

            if result.record is None:
                self._locks.mark_failed(domain, page_type, field, owner, self._s.heal_failure_cooldown_seconds)
                marked_failed = True
                raise HealExhaustedError(
                    field,
                    "nenhum seletor válido após "
                    + f"{result.attempts} tentativa(s): "
                    + "; ".join(result.last_reasons),
                    attempts=result.attempts,
                    tokens=result.tokens_in + result.tokens_out,
                )
            return HealedField(field, result.record, "llm", result.tokens_in, result.tokens_out)
        finally:
            if not marked_failed:
                self._locks.release(domain, page_type, field, owner)
