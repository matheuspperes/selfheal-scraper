"""Healer: cache-first (reuse by fingerprint/version), single-flight, failure cooldown and error mapping."""

import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from selfheal_contracts import (
    EventType,
    SelectorRecord,
    SelectorSource,
    SelectorStatus,
    SelectorStrategy,
    selector_pk,
    selector_sk,
)
from selfheal_contracts.dynamo import to_dynamo
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.errors import FieldFailure, HealExhaustedError, PermanentError, PromotionConflictError, TransientError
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
V2_PRODUCT_2 = demo_html("v2", 2)  # same layout, different content
PRICE_V2 = '[data-testid="price"]'


class Mono:
    """Fake monotonic clock: `sleep` advances it, so long waits cost no real time."""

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


# ------------------------------------------------------------------ leader
def test_leader_heals_with_one_llm_call_and_releases_the_lock(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    healed = rig.healer.heal(request(rig, JOB_A, broken=broken))

    assert (healed.source, healed.record.version, healed.record.selector) == ("llm", 2, PRICE_V2)
    assert healed.tokens_in > 0 and healed.tokens_out > 0 and rig.provider.call_count == 1
    assert types_of(rig, JOB_A) == ["DOM_PRUNED", "HEAL_ATTEMPT", "HEAL_VALIDATED", "SELECTOR_PROMOTED"]
    assert rig.locks.try_acquire("demo-target", "product_detail", "price", "novo", 60).kind is LockKind.ACQUIRED


# ------------------------------------------------------------------ PROOF: 2nd job, same fingerprint, no AI
def test_second_job_with_same_fingerprint_does_not_call_the_ai(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    broken = break_v1(cache)["price"]
    first = rig.healer.heal(request(rig, JOB_A, broken=broken))
    assert rig.provider.call_count == 1 and first.source == "llm"
    assert compute_fingerprint(V2) == compute_fingerprint(V2_PRODUCT_2) == first.record.dom_fingerprint

    # another job sees the same breakage (still holding V1), on a page of ANOTHER product with the same layout
    second = rig.healer.heal(request(rig, JOB_B, html=V2_PRODUCT_2, broken=broken))
    assert second.source == "reused" and second.record.version == first.record.version
    assert rig.provider.call_count == 1  # <- no new AI call
    assert (second.tokens_in, second.tokens_out) == (0, 0)
    hits = [e for e in list_events(clients.dynamodb(), JOBS, JOB_B) if e.type is EventType.CACHE_HIT]
    assert len(hits) == 1 and hits[0].payload["reason"] == "healed_by_peer" and hits[0].payload["version"] == 2
    assert types_of(rig, JOB_B) == ["CACHE_HIT"]  # no DOM_PRUNED/HEAL_ATTEMPT: nothing was sent to the LLM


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
    # the layout goes back to v1: V2 (active) no longer validates on this DOM -> cache-first does NOT reuse it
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
    # Real DynamoDB does the conditional PutItem atomically; moto does not, across threads: serializes only the acquisition.
    gate = threading.Lock()
    original = HealLock.try_acquire

    def atomic(self: HealLock, *args: Any, **kwargs: Any) -> Any:
        with gate:
            return original(self, *args, **kwargs)

    monkeypatch.setattr(HealLock, "try_acquire", atomic)
    provider = FakeProvider(proposal(PRICE_V2), delay_s=0.4)
    rig = setup_rig(provider, clients, settings, cache, states, events, sleep=time.sleep, heal_poll_seconds=0.02)
    rig.healer = rig.healer  # (the healer already uses real sleep)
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
    assert provider.call_count == 1  # <- ONE AI call for N simultaneous jobs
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


# ------------------------------------------------------------------ exhaustion and cooldown
def test_exhaustion_marks_cooldown_and_followers_fail_fast_without_calling_the_ai(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(
        FakeProvider(proposal("span.price")), clients, settings, cache, states, events, heal_failure_cooldown_seconds=60
    )
    broken = break_v1(cache)["price"]
    with pytest.raises(HealExhaustedError) as first:
        rig.healer.heal(request(rig, JOB_A, broken=broken, attempts=2))
    assert first.value.attempts == 2 and first.value.tokens > 0 and "matched 0 elements" in str(first.value)
    assert rig.provider.call_count == 2

    with pytest.raises(HealExhaustedError, match="cooldown"):
        rig.healer.heal(request(rig, JOB_B, broken=broken))
    assert rig.provider.call_count == 2  # <- the follower did NOT spend AI

    rig.clock.advance(61)  # cooldown expired: a new cycle is allowed
    with pytest.raises(HealExhaustedError):
        rig.healer.heal(request(rig, JOB_C, broken=broken, attempts=1))
    assert rig.provider.call_count == 3


# ------------------------------------------------------------------ LLM errors and conflicts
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
        # while the LLM "thinks", another worker (whose lock lease had already expired) promotes V2 straight in the database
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

    # the leader's promotion loses the race (PromotionConflict) and it adopts the peer's selector, which validates on the DOM
    assert healed.source == "deduped" and healed.record.selector == '[itemprop="price"]' and healed.record.version == 2
    assert types_of(rig, JOB_A)[-1] == "HEAL_DEDUPED" and "SELECTOR_PROMOTED" not in types_of(rig, JOB_A)
    assert rig.provider.call_count == 1


# ------------------------------------------------------------------ reuse of older versions (layout rotation)
V1_PRICE = "span.price"


def put_history(
    clients: AwsClients, version: int, selector: str, status: str, fingerprint: str | None
) -> SelectorRecord:
    """Writes a version straight into the `selectors` table (a history built by earlier rotations)."""
    record = SelectorRecord(
        domain="demo-target",
        page_type="product_detail",
        field="price",
        version=version,
        strategy=SelectorStrategy.CSS,
        selector=selector,
        status=SelectorStatus(status),
        dom_fingerprint=fingerprint,
        source=SelectorSource.LLM,
        confidence=0.9,
        created_at=datetime.now(UTC),
    )
    key = {"PK": selector_pk("demo-target", "product_detail"), "SK": selector_sk("price", version)}
    clients.dynamodb().Table(SELECTORS).put_item(Item={**key, **to_dynamo(record.model_dump(mode="json"))})
    return record


def test_back_to_a_previous_layout_reuses_the_retired_selector_without_calling_the_ai(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(FakeProvider(proposal(PRICE_V2), proposal(V1_PRICE)), clients, settings, cache, states, events)
    v1 = break_v1(cache)["price"]
    to_v2 = rig.healer.heal(request(rig, JOB_A, html=V2, broken=v1))  # LLM #1: v1 -> v2 layout
    to_v1 = rig.healer.heal(request(rig, JOB_B, html=V1, broken=to_v2.record))  # LLM #2: back to v1 (first time seen)
    assert (to_v2.source, to_v1.source, rig.provider.call_count) == ("llm", "llm", 2)

    back_to_v2 = rig.healer.heal(request(rig, JOB_C, html=V2, broken=to_v1.record))  # v2 layout seen before
    assert back_to_v2.source == "reused" and rig.provider.call_count == 2  # <- no new AI call
    assert back_to_v2.record.version == 4 and back_to_v2.record.selector == PRICE_V2  # new version, not re-activated
    assert back_to_v2.record.status is SelectorStatus.ACTIVE
    assert back_to_v2.record.dom_fingerprint == compute_fingerprint(V2)
    assert (back_to_v2.tokens_in, back_to_v2.tokens_out) == (0, 0)
    assert types_of(rig, JOB_C) == ["CACHE_HIT"]
    hit = next(e for e in list_events(clients.dynamodb(), JOBS, JOB_C) if e.type is EventType.CACHE_HIT)
    assert hit.payload["reason"] == "fingerprint_history" and hit.payload["version"] == 4

    statuses = {r.version: r.status for r in cache.history("demo-target", "product_detail", "price")}
    assert statuses[4] is SelectorStatus.ACTIVE and statuses[3] is SelectorStatus.RETIRED
    assert statuses[2] is SelectorStatus.RETIRED  # the old item stays untouched
    snapshot = rig.healer.metrics.snapshot()
    assert snapshot["llm"] == 2 and snapshot["reused"] == 1


def test_history_candidate_that_fails_validation_falls_through_to_the_llm(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    put_history(clients, 1, PRICE_V2, "RETIRED", "f" * 64)  # valid on the DOM but a different layout: ignored
    put_history(clients, 2, ".gone", "RETIRED", compute_fingerprint(V2))  # same layout but does not validate
    broken = put_history(clients, 3, V1_PRICE, "BROKEN", compute_fingerprint(V1))
    healed = rig.healer.heal(request(rig, JOB_A, html=V2, broken=broken))
    assert healed.source == "llm" and healed.record.version == 4 and rig.provider.call_count == 1


def test_history_skips_the_failing_selector_and_records_without_fingerprint(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    put_history(clients, 1, PRICE_V2, "RETIRED", None)  # no fingerprint: ignored
    put_history(clients, 2, PRICE_V2, "RETIRED", compute_fingerprint(V2))  # equals the failing selector: skipped
    broken = put_history(clients, 3, PRICE_V2, "BROKEN", compute_fingerprint(V1))
    healed = rig.healer.heal(request(rig, JOB_A, html=V2, broken=broken))
    assert healed.source == "llm" and rig.provider.call_count == 1


def test_history_reuse_is_disabled_with_allow_reuse_false(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events
) -> None:
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    put_history(clients, 1, PRICE_V2, "RETIRED", compute_fingerprint(V2))
    broken = put_history(clients, 2, V1_PRICE, "BROKEN", compute_fingerprint(V1))
    forced = rig.healer.heal(request(rig, JOB_A, html=V2, broken=broken, allow_reuse=False))
    assert forced.source == "llm" and rig.provider.call_count == 1


def test_history_reuse_is_disabled_without_a_promoter(clients, settings, cache, states, events) -> None:  # type: ignore[no-untyped-def]
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    put_history(clients, 1, PRICE_V2, "RETIRED", compute_fingerprint(V2))
    broken = put_history(clients, 2, V1_PRICE, "BROKEN", compute_fingerprint(V1))
    rig.healer._promoter = None  # healer assembled without a promoter
    assert rig.healer.heal(request(rig, JOB_A, html=V2, broken=broken)).source == "llm"


class RacingPromoter(SelectorPromoter):
    """A peer promotes first (optionally) and then this promotion loses the race."""

    def __init__(self, *args: Any, peer_promotes: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.peer_promotes = peer_promotes

    def promote_prior(self, domain, page_type, broken, prior, fingerprint):  # type: ignore[no-untyped-def]
        if self.peer_promotes:
            super().promote_prior(domain, page_type, broken, prior, fingerprint)
        raise PromotionConflictError("perdeu a corrida")


@pytest.mark.parametrize(("peer_promotes", "source", "calls"), [(True, "deduped", 0), (False, "llm", 1)])
def test_history_promotion_conflict_adopts_the_peer_or_falls_back_to_the_llm(  # type: ignore[no-untyped-def]
    clients, settings, cache, states, events, peer_promotes, source, calls
) -> None:
    rig = setup_rig(FakeProvider(proposal(PRICE_V2)), clients, settings, cache, states, events)
    put_history(clients, 1, PRICE_V2, "RETIRED", compute_fingerprint(V2))
    broken = put_history(clients, 2, V1_PRICE, "BROKEN", compute_fingerprint(V1))
    rig.healer._promoter = RacingPromoter(clients.dynamodb, SELECTORS, cache, peer_promotes=peer_promotes)
    healed = rig.healer.heal(request(rig, JOB_A, html=V2, broken=broken))
    assert healed.source == source and rig.provider.call_count == calls
