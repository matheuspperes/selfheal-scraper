"""Healing integration in the consumer: SelectorBrokenError -> per-field graph -> re-extraction -> HEALED / HEAL_EXHAUSTED."""

from dataclasses import replace
from typing import Any

import pytest
from selfheal_contracts import JobMessage
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.healing.service import HealedField
from worker.llm.base import LLMPermanentError, LLMTransientError
from worker.llm.fake import FakeProvider
from worker.observability.events import EventWriter
from worker.processor import Action, JobProcessor, MessageOutcome
from worker.repo.state import JobStateRepository

from tests.conftest import JOBS, SELECTORS
from tests.healing_helpers import V2_SELECTORS, Rig, make_rig, proposal, v2_router
from tests.helpers import FakeFetcher, demo_html, get_job_item, list_events, make_job, put_job, seed_selectors
from tests.unit.test_processor import message_for

V1 = demo_html("v1")
V2 = demo_html("v2")
V2_OTHER = demo_html("v2", 2)  # same layout (same fingerprint), different content


def num(value: object) -> float:
    assert isinstance(value, int | float) and not isinstance(value, bool)
    return float(value)


class Harness:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.db = rig.clients.dynamodb()

    def submit(self, **kwargs: Any) -> str:
        record = make_job(**kwargs)
        put_job(self.db, JOBS, record)
        return record.job_id

    def run(self, job_id: str, *pages: str | Exception, receive_count: int = 1) -> MessageOutcome:
        message: JobMessage = message_for(job_id)
        return self.rig.processor(FakeFetcher(*pages)).process(message, receive_count, lambda: None)

    def job(self, job_id: str) -> dict[str, Any]:
        return get_job_item(self.db, JOBS, job_id)

    def events(self, job_id: str) -> list[str]:
        return [e.type.value for e in list_events(self.db, JOBS, job_id)]


def harness(
    provider: FakeProvider,
    clients: AwsClients,
    settings: Settings,
    cache: SelectorCache,
    states: JobStateRepository,
    events: EventWriter,
) -> Harness:
    seed_selectors(cache)
    return Harness(make_rig(clients, settings, cache, states, events, provider))


@pytest.fixture
def healing(
    clients: AwsClients, settings: Settings, cache: SelectorCache, states: JobStateRepository, events: EventWriter
) -> Harness:
    return harness(FakeProvider(v2_router()), clients, settings, cache, states, events)


def test_broken_selectors_are_healed_and_job_ends_healed(healing: Harness) -> None:
    job_id = healing.submit()
    outcome = healing.run(job_id, V2)
    assert outcome.action is Action.ACK
    job = healing.job(job_id)
    assert job["status"] == "HEALED"
    assert job["result"]["healed_fields"] == ["price", "title"]
    assert job["result"]["llm_fields"] == ["price", "title"]  # both selectors came from an LLM call
    assert job["result"]["data"]["price"] == "3499.90"
    assert healing.rig.provider.call_count == 2  # one proposal per broken field
    events = healing.events(job_id)
    for expected in ("SELECTOR_BROKEN", "DOM_PRUNED", "HEAL_ATTEMPT", "HEAL_VALIDATED", "SELECTOR_PROMOTED"):
        assert events.count(expected) == 2, expected
    assert events[-1] == "JOB_SUCCEEDED"
    stored = healing.db.Table(SELECTORS).scan()["Items"]
    active = {i["field"]: i["selector"] for i in stored if i["status"] == "ACTIVE" and int(i["version"]) == 2}
    assert active == {k: v for k, v in V2_SELECTORS.items() if k in active} and set(active) == {"price", "title"}


def test_event_payloads_carry_tokens_latency_and_model(healing: Harness) -> None:
    job_id = healing.submit()
    healing.run(job_id, V2)
    by_type = {e.type.value: e.payload for e in list_events(healing.db, JOBS, job_id)}
    pruned = {k: num(v) for k, v in by_type["DOM_PRUNED"].items() if k.startswith("dom_")}
    assert pruned["dom_bytes_raw"] > pruned["dom_bytes_pruned"] > 0
    assert pruned["dom_tokens_raw"] > pruned["dom_tokens_pruned"] > 0
    attempt = by_type["HEAL_ATTEMPT"]
    assert attempt["model"] == "fake-1" and num(attempt["tokens_in"]) > 0 and num(attempt["tokens_out"]) > 0
    assert attempt["latency_ms"] == 1
    assert by_type["HEAL_VALIDATED"]["valid"] is True


def test_second_job_with_same_fingerprint_does_not_call_the_ai(healing: Harness) -> None:
    healing.run(healing.submit(), V2)
    calls_after_first = healing.rig.provider.call_count
    assert calls_after_first == 2

    second = healing.submit()
    healing.run(second, V2_OTHER)
    assert healing.job(second)["status"] == "SUCCEEDED"
    assert healing.rig.provider.call_count == calls_after_first  # no new LLM call
    assert "HEAL_ATTEMPT" not in healing.events(second)


def test_llm_fields_lists_only_the_fields_the_llm_proposed(healing: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """A job mixing sources: healed_fields has every repaired field, llm_fields only the LLM-proposed ones."""
    original = JobProcessor._heal_fields

    def mixed(self: JobProcessor, *args: Any) -> dict[str, HealedField]:
        healed = original(self, *args)
        return {n: replace(h, source="deduped" if n == "title" else h.source) for n, h in healed.items()}

    monkeypatch.setattr(JobProcessor, "_heal_fields", mixed)
    job_id = healing.submit()
    healing.run(job_id, V2)
    result = healing.job(job_id)["result"]
    assert result["healed_fields"] == ["price", "title"] and result["llm_fields"] == ["price"]


def test_stale_cache_worker_reuses_peer_healing_without_ai(
    clients: AwsClients, settings: Settings, states: JobStateRepository, events: EventWriter
) -> None:
    """Another worker (in-memory cache still on v1) hits the same problem: reuses the peer's heal, no AI."""
    cache_a = SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=5.0)
    cache_b = SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=3600.0)
    seed_selectors(cache_a)
    stale = Harness(make_rig(clients, settings, cache_b, states, events, FakeProvider(v2_router())))
    for name in ("title", "price", "in_stock"):  # warms the cache with v1
        assert cache_b.lookup("demo-target", "product_detail", name) is not None

    first = Harness(make_rig(clients, settings, cache_a, states, events, FakeProvider(v2_router())))
    first.run(first.submit(), V2)
    assert first.rig.provider.call_count == 2

    job_id = stale.submit()
    stale.run(job_id, V2)
    job = stale.job(job_id)
    assert job["status"] == "HEALED" and job["result"]["data"]["title"]
    assert job["result"]["healed_fields"] == ["price", "title"] and job["result"]["llm_fields"] == []
    assert stale.rig.provider.call_count == 0
    reuse = [e for e in list_events(stale.db, JOBS, job_id) if e.type.value == "CACHE_HIT" and "reason" in e.payload]
    assert len(reuse) == 2 and all(e.payload["reason"] == "healed_by_peer" for e in reuse)


def test_graph_failure_fails_job_with_heal_exhausted_and_goes_to_dlq(
    clients: AwsClients, settings: Settings, cache: SelectorCache, states: JobStateRepository, events: EventWriter
) -> None:
    bad = harness(FakeProvider(proposal("#nao-existe")), clients, settings, cache, states, events)
    job_id = bad.submit(fields=[{"name": "price", "type": "decimal", "required": True}])
    outcome = bad.run(job_id, V2)
    assert (outcome.action, outcome.reason) == (Action.DLQ, "HEAL_EXHAUSTED")
    job = bad.job(job_id)
    assert job["status"] == "FAILED" and job["error"]["code"] == "HEAL_EXHAUSTED"
    events_seen = bad.events(job_id)
    assert "SELECTOR_PROMOTED" not in events_seen and events_seen[-1] == "JOB_FAILED"
    assert events_seen.count("HEAL_ATTEMPT") == 2  # max_heal_attempts = 2
    assert bad.rig.provider.call_count == 2


def test_max_heal_attempts_zero_keeps_sprint2_behaviour(
    clients: AwsClients, settings: Settings, cache: SelectorCache, states: JobStateRepository, events: EventWriter
) -> None:
    h = harness(FakeProvider(v2_router()), clients, settings, cache, states, events)
    job_id = h.submit(max_heal_attempts=0)
    outcome = h.run(job_id, V2)
    assert outcome.action is Action.ACK and outcome.reason == "SELECTOR_BROKEN"
    assert h.job(job_id)["error"]["code"] == "SELECTOR_BROKEN" and h.rig.provider.call_count == 0


def test_transient_llm_failure_retries_the_job(
    clients: AwsClients, settings: Settings, cache: SelectorCache, states: JobStateRepository, events: EventWriter
) -> None:
    h = harness(FakeProvider(LLMTransientError("429", retry_after_s=2)), clients, settings, cache, states, events)
    job_id = h.submit(fields=[{"name": "price", "type": "decimal", "required": True}])
    outcome = h.run(job_id, V2)
    assert outcome.action is Action.RETRY and outcome.reason == "LLM_UNAVAILABLE" and outcome.delay_s >= 2
    assert h.job(job_id)["status"] == "RUNNING"


def test_permanent_llm_failure_fails_the_job_without_retry(
    clients: AwsClients, settings: Settings, cache: SelectorCache, states: JobStateRepository, events: EventWriter
) -> None:
    h = harness(FakeProvider(LLMPermanentError("401 chave inválida")), clients, settings, cache, states, events)
    job_id = h.submit(fields=[{"name": "price", "type": "decimal", "required": True}])
    outcome = h.run(job_id, V2)
    assert outcome.action is Action.ACK and outcome.reason == "LLM_ERROR"
    assert h.job(job_id)["error"]["code"] == "LLM_ERROR"


def test_healer_metrics_count_outcomes(healing: Harness) -> None:
    healing.run(healing.submit(), V2)
    healing.run(healing.submit(), V2_OTHER)
    snap = healing.rig.healer.metrics.snapshot()
    assert snap["llm"] == 2 and snap["exhausted"] == 0 and snap["success_rate"] == 1.0
    assert snap["tokens_total"] > 0
