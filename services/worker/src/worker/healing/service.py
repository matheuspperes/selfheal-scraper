"""Healer: strict cache-first + single-flight + graph execution for ONE broken field.

Decision order (AI is the last resort):
  1. cache-first (a): is there a newer usable selector (another worker healed) or one with the same dom_fingerprint that
     VALIDATES on the current DOM?  -> reuse it, no AI, event CACHE_HIT(reason=healed_by_peer).
  2. single-flight (b): optimistic lock per (domain, page_type, field). Only the leader calls the LLM; followers wait
     for the leader's promotion and reuse it (event HEAL_DEDUPED). N simultaneous jobs => ONE AI call.
  3. the leader runs the graph; once exhausted, it marks failure with a cooldown (others fail fast, no new AI).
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
from worker.healing.promote import SelectorPromoter
from worker.healing.pruner import compute_fingerprint
from worker.healing.validator import validate_selector
from worker.llm.base import LLMPermanentError, LLMTransientError
from worker.logging_utils import get_logger
from worker.observability.events import JobEventLog
from worker.observability.metrics import HealMetrics

log = get_logger()
_HISTORY_FETCH = 10  # versions read from the history
_HISTORY_MAX_CHECKED = 5  # distinct candidate selectors validated per heal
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
    allow_reuse: bool = True  # False on force_heal: the caller wants a new proposal from the LLM
    mask: bool = False  # snapshot job: personal data is masked before it leaves the worker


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
        promoter: SelectorPromoter | None = None,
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
        self._promoter = promoter  # enables reuse of older versions by fingerprint (None = disabled)
        self._stats_lock = threading.Lock()
        self.llm_runs = 0  # graph runs (for metrics/diagnostics)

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
            # HELD: another worker/thread is the leader. Wait for its promotion and reuse it (single-flight).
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
        # never trusts the cache blindly: the peer's selector must VALIDATE on this DOM
        if not validate_selector(
            req.html, req.field, candidate.selector, strategy=candidate.strategy.value, hint=False
        ).ok:
            return None
        return candidate

    def _reuse_from_history(self, req: HealRequest, fingerprint: str) -> SelectorRecord | None:
        """Back to a known layout: re-promotes (as a new version) an older selector validated on this fingerprint."""
        if self._promoter is None:
            return None
        failing = req.failure.selector if req.failure else None
        history = self._cache.history(req.domain, req.page_type, req.field.name, limit=_HISTORY_FETCH)
        seen: set[str] = set()
        for prior in history:
            if prior.dom_fingerprint != fingerprint or prior.selector == failing or prior.selector in seen:
                continue
            seen.add(prior.selector)
            if len(seen) > _HISTORY_MAX_CHECKED:
                break
            # same deterministic gate as any proposal: it must VALIDATE on the full current DOM
            if not validate_selector(req.html, req.field, prior.selector, strategy=prior.strategy.value, hint=False).ok:
                continue
            return self._promoter.promote_prior(req.domain, req.page_type, req.broken, prior, fingerprint)
        return None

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

    # ------------------------------------------------------------------ leader
    def _lead(self, req: HealRequest, fingerprint: str, owner: str) -> HealedField:
        domain, page_type, field = req.domain, req.page_type, req.field.name
        marked_failed = False
        try:
            if req.allow_reuse:  # double-checked locking: a previous leader may have just promoted
                reused = self._find_reusable(req, fingerprint)
                if reused is not None:
                    self._emit_reuse(req, reused, reason="healed_by_peer")
                    return HealedField(field, reused, "reused")
                try:
                    from_history = self._reuse_from_history(req, fingerprint)
                except PromotionConflictError:
                    from_history = None  # a peer promoted first: re-check below
                    reused = self._find_reusable(req, fingerprint)
                    if reused is not None:
                        req.events.emit(EventType.HEAL_DEDUPED, field=field, version=reused.version, waited_s=0.0)
                        return HealedField(field, reused, "deduped")
                if from_history is not None:
                    self._emit_reuse(req, from_history, reason="fingerprint_history")
                    return HealedField(field, from_history, "reused")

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
                mask=req.mask,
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
