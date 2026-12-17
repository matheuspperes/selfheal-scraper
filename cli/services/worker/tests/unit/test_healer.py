"""Healer: cache-first (reuso por fingerprint/versão), single-flight, cooldown de falha e mapeamento de erros."""

import threading
import time
from typing import Any

import pytest
from selfheal_contracts import EventType, SelectorRecord
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.errors import FieldFailure, HealExhaustedError, PermanentError, TransientError
from worker.healing.lock import HealLock, LockKind
from worker.healing.models import HealContext, SelectorProposal
from worker.healing.promote import SelectorPromoter
from worker.healing.pruner import compute_fingerprint
from worker.healing.service import HealedField, HealRequest
from worker.llm.base import LLMPermanentError, LLMTransientError
from worker.llm.fake import FakeCall, FakeProvider
from worker.observability.events import EventWriter, JobEventLog
from worker.repo.state import JobStateRepository

from tests.conftest import JOBS, SELECTORS
from tests.healing_helpers import Rig, break_v1, field_spec, make_rig, proposal
from tests.helpers import demo_html, list_events

V1 = demo_html("v1")
V2 = demo_html("v2")
V2_PRODUCT_2 = demo_html("v2", 2)  # mesmo layout, conteúdo diferente
PRICE_V2 = '[data-testid="price"]'


class Mono:
    """Relógio monotônico falso: `sleep` o avança, então esperas longas não custam tempo real."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def setup_rig(
    provider: FakeProvider,
    clients: AwsClients,
    settings: Settings,
    cache: SelectorCache,
    states: JobStateRepository,
    events: EventWriter,
    **kwargs: Any,
) -> Rig:
    return make_rig(clients, settings, cache, states, events, provider, **kwargs)


def request(
    rig: Rig,
    job_id: str,
    *,
    html: str = V2,
    field: str = "price",
    broken: SelectorRecord | None = None,
    attempts: int = 2,
    allow_reuse: bool = True,
) -> HealRequest:
    return HealRequest(
        job_id=job_id,
        trace_id="ab" * 16,
        domain="demo-target",
        page_type="product_detail",
        html=html,
        field=field_spec(field),
        events=JobEventLog(rig.writer, job_id, "ab" * 16, 1),
        max_attempts=attempts,
        broken=broken,
        failure=FieldFailure(field, broken.selector if broken else None, "not_found", "elemento ausente"),
        allow_reuse=allow_reuse,
    )


def types_of(rig: Rig, job_id: str) -> list[str]:
    return [e.type.value for e in list_events(rig.clients.dynamodb(), JOBS, job_id)]


JOB_A = "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B"
JOB_B = "01JD8Z3Q5R7T9V1W2X3Y4Z5A6C"
JOB_C = "01JD8Z3Q5R7T9V1W2X3Y4Z5A6D"


# ------------------------------------------------------------------ líder
def test_leader_heals_with_one_llm_call_and_releases_the_lock(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    healed = rig.healer.heal(request(rig, JOB_A, broken=broken))

    assert (healed.source, healed.record.version, healed.record.selector) == ("llm", 2, PRICE_V2)
    assert healed.tokens_in > 0 and healed.tokens_out > 0 and rig.provider.call_count == 1
    assert types_of(rig, JOB_A) == ["DOM_PRUNED", "HEAL_ATTEMPT", "HEAL_VALIDATED", "SELECTOR_PROMOTED"]
    assert rig.locks.try_acquire("demo-target", "product_detail", "price", "novo", 60).kind is LockKind.ACQUIRED


# ------------------------------------------------------------------ PROVA: 2º job, mesmo fingerprint, sem IA
def test_second_job_with_same_fingerprint_does_not_call_the_ai(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    first = rig.healer.heal(request(rig, JOB_A, broken=broken))
    assert rig.provider.call_count == 1 and first.source == "llm"
    assert compute_fingerprint(V2) == compute_fingerprint(V2_PRODUCT_2) == first.record.dom_fingerprint

    # outro job vê a mesma quebra (ainda com o V1 em mãos), numa página de OUTRO produto com o mesmo layout
    second = rig.healer.heal(request(rig, JOB_B, html=V2_PRODUCT_2, broken=broken))
    assert second.source == "reused" and second.record.version == first.record.version
    assert rig.provider.call_count == 1  # <- nenhuma nova chamada de IA
    assert (second.tokens_in, second.tokens_out) == (0, 0)
    hits = [e for e in list_events(clients.dynamodb(), JOBS, JOB_B) if e.type is EventType.CACHE_HIT]
    assert len(hits) == 1 and hits[0].payload["reason"] == "healed_by_peer" and hits[0].payload["version"] == 2
    assert types_of(rig, JOB_B) == ["CACHE_HIT"]  # sem DOM_PRUNED/HEAL_ATTEMPT: nada foi enviado ao LLM


def test_reuse_when_same_fingerprint_even_without_a_broken_record(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    rig.healer.heal(request(rig, JOB_A, broken=broken))
    again = rig.healer.heal(request(rig, JOB_B, html=V2_PRODUCT_2, broken=None))
    assert again.source == "reused" and rig.provider.call_count == 1


def test_candidate_that_does_not_validate_on_the_page_is_not_reused(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2), proposal("span.price")), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    v2_record = rig.healer.heal(request(rig, JOB_A, broken=broken)).record
    # o layout volta ao v1: o V2 (ativo) já não valida neste DOM -> cache-first NÃO o reutiliza
    healed = rig.healer.heal(request(rig, JOB_B, html=V1, broken=v2_record))
    assert healed.source == "llm" and healed.record.version == 3 and healed.record.selector == "span.price"
    assert rig.provider.call_count == 2


def test_force_reuse_disabled_always_asks_the_llm(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(
        FakeProvider(proposal(PRICE_V2), proposal('[itemprop="price"]')), clients, settings, cache, states, events
    )
    broken = break_v1(cache)["price"]
    current = rig.healer.heal(request(rig, JOB_A, broken=broken)).record
    forced = rig.healer.heal(request(rig, JOB_B, broken=current, allow_reuse=False))
    assert forced.source == "llm" and forced.record.version == 3 and rig.provider.call_count == 2


# ------------------------------------------------------------------ single-flight
def test_n_concurrent_jobs_trigger_exactly_one_llm_call(clients, settings, cache, states, events, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # O DynamoDB real faz o PutItem condicional atomicamente; o moto não, entre threads: serializa só a aquisição.
    gate = threading.Lock()
    original = HealLock.try_acquire

    def atomic(self: HealLock, *args: Any, **kwargs: Any) -> Any:
        with gate:
            return original(self, *args, **kwargs)

    monkeypatch.setattr(HealLock, "try_acquire", atomic)
    provider = FakeProvider(proposal(PRICE_V2), delay_s=0.4)
    rig = setup_rig(provider, clients, settings, cache, states, events, sleep=time.sleep, heal_poll_seconds=0.02)
    rig.healer = rig.healer  # (o healer já usa sleep real)
    broken = break_v1(cache)["price"]

    n = 6
    barrier = threading.Barrier(n)
    results: dict[str, HealedField] = {}
    errors: list[BaseException] = []

    def job(index: int) -> None:
        job_id = f"01JD8Z3Q5R7T9V1W2X3Y4Z5A{index:02d}"
        try:
            barrier.wait()
            results[job_id] = rig.healer.heal(request(rig, job_id, broken=broken))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=job, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert not errors, errors
    assert provider.call_count == 1  # <- UMA chamada de IA para N jobs simultâneos
    assert len(results) == n and {h.record.version for h in results.values()} == {2}
    sources = sorted(h.source for h in results.values())
    assert sources.count("llm") == 1 and set(sources) <= {"llm", "deduped", "reused"} and "deduped" in sources
    deduped = sum(types_of(rig, j).count("HEAL_DEDUPED") for j in results)
    peer_hits = sum(types_of(rig, j).count("CACHE_HIT") for j in results)
    assert deduped + peer_hits == n - 1


def test_follower_times_out_with_a_retryable_error_when_the_leader_never_finishes(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    mono = Mono()
    rig = setup_rig(
        FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events,
        sleep=mono.sleep, monotonic=mono, heal_poll_seconds=1.0, heal_wait_timeout_seconds=5.0,
    )  # fmt: skip
    rig.locks.try_acquire("demo-target", "product_detail", "price", "lider-travado", 600)
    broken = break_v1(cache)["price"]
    with pytest.raises(TransientError) as exc:
        rig.healer.heal(request(rig, JOB_B, broken=broken))
    assert exc.value.code == "HEAL_IN_PROGRESS" and rig.provider.call_count == 0 and mono.t >= 5.0


# ------------------------------------------------------------------ esgotamento e cooldown
def test_exhaustion_marks_cooldown_and_followers_fail_fast_without_calling_the_ai(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(
        FakeProvider(proposal("span.price")), clients, settings, cache, states, events, heal_failure_cooldown_seconds=60
    )
    broken = break_v1(cache)["price"]
    with pytest.raises(HealExhaustedError) as first:
        rig.healer.heal(request(rig, JOB_A, broken=broken, attempts=2))
    assert first.value.attempts == 2 and first.value.tokens > 0 and "casou 0 elementos" in str(first.value)
    assert rig.provider.call_count == 2

    with pytest.raises(HealExhaustedError, match="cooldown"):
        rig.healer.heal(request(rig, JOB_B, broken=broken))
    assert rig.provider.call_count == 2  # <- o seguidor NÃO gastou IA

    rig.clock.advance(61)  # cooldown vencido: um novo ciclo é permitido
    with pytest.raises(HealExhaustedError):
        rig.healer.heal(request(rig, JOB_C, broken=broken, attempts=1))
    assert rig.provider.call_count == 3


# ------------------------------------------------------------------ erros do LLM e conflitos
def test_llm_transient_error_becomes_a_retryable_worker_error_and_frees_the_lock(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(FakeProvider(LLMTransientError("429", retry_after_s=7)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    with pytest.raises(TransientError) as exc:
        rig.healer.heal(request(rig, JOB_A, broken=broken))
    assert exc.value.code == "LLM_UNAVAILABLE" and exc.value.retry_after_s == 7
    assert rig.locks.try_acquire("demo-target", "product_detail", "price", "outro", 60).kind is LockKind.ACQUIRED


def test_llm_permanent_error_becomes_a_permanent_worker_error(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(LLMPermanentError("API key inválida")), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    with pytest.raises(PermanentError) as exc:
        rig.healer.heal(request(rig, JOB_A, broken=broken))
    assert exc.value.code == "LLM_ERROR"


def test_promotion_conflict_during_the_run_is_resolved_by_reusing_the_peers_selector(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    holder: dict[str, Any] = {}

    def peer_wins_meanwhile(call: FakeCall) -> dict[str, Any]:
        # enquanto o LLM "pensa", outro worker (cujo lease do lock já havia vencido) promove a V2 direto no banco
        peer_cache = SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=0)
        peer = SelectorPromoter(clients.dynamodb, SELECTORS, peer_cache)
        ctx = HealContext(
            "peer", "t", "demo-target", "product_detail", field_spec("price"), V2, 2,
            JobEventLog(events, "peer", "ab" * 16, 1), broken=holder["broken"],
        )  # fmt: skip
        peer.promote(
            ctx,
            SelectorProposal(selector='[itemprop="price"]', strategy="css", rationale="par", confidence=0.8),
            "c" * 64,
        )
        return proposal(PRICE_V2)

    rig = setup_rig(FakeProvider(peer_wins_meanwhile), clients, settings, cache, states, events)
    holder["broken"] = break_v1(cache)["price"]
    healed = rig.healer.heal(request(rig, JOB_A, broken=holder["broken"]))

    # a promoção do líder perde a corrida (PromotionConflict) e ele adota o seletor do par, que valida no DOM
    assert healed.source == "deduped" and healed.record.selector == '[itemprop="price"]' and healed.record.version == 2
    assert types_of(rig, JOB_A)[-1] == "HEAL_DEDUPED" and "SELECTOR_PROMOTED" not in types_of(rig, JOB_A)
    assert rig.provider.call_count == 1
