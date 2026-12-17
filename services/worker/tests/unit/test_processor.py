import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from selfheal_contracts import JobMessage
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.errors import PermanentError, TransientError
from worker.observability.events import EventWriter
from worker.processor import Action, JobProcessor, MessageOutcome
from worker.repo.state import JobStateRepository

from tests.conftest import JOBS, SELECTORS
from tests.helpers import (
    FakeFetcher,
    demo_html,
    get_job_item,
    list_events,
    make_job,
    put_job,
    seed_selectors,
    selector_item,
)

V1 = demo_html("v1")
V2 = demo_html("v2")


def message_for(job_id: str) -> JobMessage:
    return JobMessage.model_validate(
        {"job_id": job_id, "trace_id": "ab" * 16, "enqueued_at": datetime.now(UTC).isoformat(), "attempt_hint": 0}
    )


class Env:
    def __init__(
        self,
        clients: AwsClients,
        settings: Settings,
        states: JobStateRepository,
        cache: SelectorCache,
        events: EventWriter,
    ) -> None:
        self.clients, self.settings, self.states, self.cache, self.events = clients, settings, states, cache, events
        self.extended = 0

    def processor(self, fetcher: FakeFetcher, settings: Settings | None = None) -> JobProcessor:
        return JobProcessor(
            settings or self.settings, self.states, self.cache, fetcher, self.events, sleep=lambda _s: None
        )

    def run(
        self, fetcher: FakeFetcher, job_id: str, receive_count: int = 1, settings: Settings | None = None
    ) -> MessageOutcome:
        def extend() -> None:
            self.extended += 1

        return self.processor(fetcher, settings).process(message_for(job_id), receive_count, extend)

    def events_of(self, job_id: str) -> list[str]:
        return [e.type.value for e in list_events(self.clients.dynamodb(), JOBS, job_id)]

    def job(self, job_id: str) -> dict[str, Any]:
        return get_job_item(self.clients.dynamodb(), JOBS, job_id)


@pytest.fixture
def env(
    clients: AwsClients, settings: Settings, states: JobStateRepository, cache: SelectorCache, events: EventWriter
) -> Env:
    seed_selectors(cache)
    return Env(clients, settings, states, cache, events)


@pytest.fixture
def job_id(env: Env) -> str:
    record = make_job()
    put_job(env.clients.dynamodb(), JOBS, record)
    return record.job_id


def test_happy_path_v1_succeeds_with_cache_hits(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(V1), job_id)
    assert outcome.action is Action.ACK
    job = env.job(job_id)
    assert job["status"] == "SUCCEEDED" and job["result"]["data"]["price"] == "3499.90"
    assert job["result"]["healed_fields"] == [] and job["attempts"] == 1
    events = env.events_of(job_id)
    assert events[0] == "JOB_STARTED" and events.count("CACHE_HIT") == 3 and events[-1] == "JOB_SUCCEEDED"
    assert selector_item(env.clients.dynamodb(), SELECTORS, "demo-target", "price")["success_count"] == 1


def test_duplicate_of_terminal_job_is_noop_with_event(env: Env, job_id: str) -> None:
    fetcher = FakeFetcher(V1)
    env.run(fetcher, job_id)
    before = env.job(job_id)
    outcome = env.run(fetcher, job_id, receive_count=2)
    assert outcome.action is Action.ACK and outcome.reason == "DUPLICATE"
    assert len(fetcher.calls) == 1  # did not re-fetch
    after = env.job(job_id)
    assert (after["version"], after["status"]) == (before["version"], before["status"])
    assert env.events_of(job_id)[-1] == "DUPLICATE_IGNORED"


def test_unknown_job_is_poison(env: Env) -> None:
    outcome = env.run(FakeFetcher(V1), "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B")
    assert (outcome.action, outcome.reason) == (Action.POISON, "JOB_NOT_FOUND")


def test_job_held_by_another_worker_is_retried_after_lease(env: Env, job_id: str) -> None:
    env.states.acquire(job_id, 60)
    fetcher = FakeFetcher(V1)
    outcome = env.run(fetcher, job_id)
    assert outcome.action is Action.RETRY and outcome.reason == "LEASE_HELD" and 59 <= outcome.delay_s <= 62
    assert fetcher.calls == []


def test_transient_error_releases_lease_and_schedules_backoff(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(TransientError("503", code="HTTP_503")), job_id)
    assert outcome.action is Action.RETRY and outcome.reason == "HTTP_503" and 1 <= outcome.delay_s <= 2
    job = env.job(job_id)
    assert job["status"] == "RUNNING"
    assert datetime.fromisoformat(str(job["lease_expires_at"]).replace("Z", "+00:00")) <= datetime.now(UTC)  # released
    assert env.events_of(job_id)[-1] == "RETRY_SCHEDULED"
    # the next delivery takes over immediately and completes
    again = env.run(FakeFetcher(V1), job_id, receive_count=2)
    assert again.action is Action.ACK
    final = env.job(job_id)
    assert final["status"] == "SUCCEEDED" and final["attempts"] == 2


def test_retry_after_header_is_honoured(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(TransientError("429", code="HTTP_429", retry_after_s=2)), job_id)
    assert outcome.action is Action.RETRY and outcome.delay_s >= 2


def test_transient_on_last_receive_fails_job_and_dead_letters(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(TransientError("503", code="HTTP_503")), job_id, receive_count=3)
    assert outcome.action is Action.DEAD_LETTER
    job = env.job(job_id)
    assert (
        job["status"] == "FAILED" and job["error"]["code"] == "RETRIES_EXHAUSTED" and job["error"]["retryable"] is False
    )


def test_permanent_error_fails_without_retry(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(PermanentError("nope", code="HTTP_404")), job_id)
    assert (outcome.action, outcome.reason) == (Action.ACK, "HTTP_404")
    job = env.job(job_id)
    assert job["status"] == "FAILED" and job["error"]["code"] == "HTTP_404" and job["error"]["retryable"] is False
    assert env.events_of(job_id)[-1] == "JOB_FAILED"


def test_error_code_is_sanitised(env: Env, job_id: str) -> None:
    env.run(FakeFetcher(PermanentError("x", code="código ruim!")), job_id)
    assert env.job(job_id)["error"]["code"] == "UNKNOWN_ERROR"


def test_unexpected_exception_is_treated_as_transient(env: Env, job_id: str) -> None:
    outcome = env.run(FakeFetcher(RuntimeError("bug")), job_id)
    assert outcome.action is Action.RETRY and outcome.reason == "INTERNAL_ERROR"


def test_v2_layout_breaks_selectors_after_two_strikes(env: Env, job_id: str) -> None:
    fetcher = FakeFetcher(V2)
    outcome = env.run(fetcher, job_id)
    assert (outcome.action, outcome.reason) == (Action.ACK, "SELECTOR_BROKEN")
    assert len(fetcher.calls) == 2  # confirmed with a new fetch
    job = env.job(job_id)
    assert job["status"] == "FAILED" and job["error"] == {
        "code": "SELECTOR_BROKEN",
        "message": job["error"]["message"],
        "retryable": False,
    }
    events = env.events_of(job_id)
    assert "SELECTOR_BROKEN" in events and events[-1] == "JOB_FAILED"
    for field in ("title", "price"):
        assert selector_item(env.clients.dynamodb(), SELECTORS, "demo-target", field)["status"] == "BROKEN"


def test_transient_page_glitch_recovers_without_breaking_selector(env: Env, job_id: str) -> None:
    fetcher = FakeFetcher(V2, V1)  # 1st response defective, 2nd normal
    outcome = env.run(fetcher, job_id)
    assert outcome.action is Action.ACK and env.job(job_id)["status"] == "SUCCEEDED"
    for field in ("title", "price"):
        item = selector_item(env.clients.dynamodb(), SELECTORS, "demo-target", field)
        assert (item["status"], item["failure_count"]) == ("ACTIVE", 0)  # success resets failures and restores ACTIVE


def test_missing_selectors_fail_as_selector_broken_with_cache_miss(env: Env) -> None:
    record = make_job(domain="outro-site.test", url="http://outro-site.test/p/1")
    put_job(env.clients.dynamodb(), JOBS, record)
    outcome = env.run(FakeFetcher(V1), record.job_id)
    assert outcome.reason == "SELECTOR_BROKEN"
    events = env.events_of(record.job_id)
    assert events.count("CACHE_MISS") == 3 and "SELECTOR_BROKEN" in events


def test_optional_missing_selector_is_not_an_error(env: Env) -> None:
    record = make_job(
        fields=[
            {"name": "title", "type": "string", "required": True},
            {"name": "sku", "type": "string", "required": False},
        ]
    )
    put_job(env.clients.dynamodb(), JOBS, record)
    assert env.run(FakeFetcher(V1), record.job_id).action is Action.ACK
    job = env.job(record.job_id)
    assert job["status"] == "SUCCEEDED" and job["result"]["data"] == {"title": "Notebook Aurora 14", "sku": None}


def test_lease_lost_during_processing_abandons_message(env: Env, job_id: str) -> None:
    def steal() -> str:
        # simulates expired lease + another worker: steals ownership during extraction
        item = env.clients.dynamodb().Table(JOBS)
        item.update_item(
            Key={"PK": f"JOB#{job_id}", "SK": "META"},
            UpdateExpression="SET attempts = attempts + :one",
            ExpressionAttributeValues={":one": 1},
        )
        return V1

    outcome = env.run(FakeFetcher(steal), job_id)
    assert outcome.action is Action.ABANDON and outcome.reason == "LEASE_LOST"
    assert env.job(job_id)["status"] == "RUNNING"  # nothing was overwritten


def test_heartbeat_extends_visibility_and_lease_during_slow_job(env: Env, job_id: str) -> None:
    from dataclasses import replace

    settings = replace(env.settings, visibility_timeout_seconds=3, lease_seconds=3)  # heartbeat every 1 s

    def slow() -> str:
        time.sleep(2.4)
        return V1

    outcome = env.run(FakeFetcher(slow), job_id, settings=settings)
    assert outcome.action is Action.ACK
    assert env.extended >= 1
    assert env.job(job_id)["status"] == "SUCCEEDED"


def test_concurrent_deliveries_process_once(env: Env, job_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Real DynamoDB runs the conditional UpdateItem atomically; moto does not, across threads. Serializing acquire
    # reproduces the real service's atomicity without hiding what is tested (the race loser sees HELD/TERMINAL).
    acquire_lock = threading.Lock()
    original_acquire = env.states.acquire

    def atomic_acquire(job: str, lease_seconds: int) -> Any:
        with acquire_lock:
            return original_acquire(job, lease_seconds)

    monkeypatch.setattr(env.states, "acquire", atomic_acquire)

    def slow() -> str:
        time.sleep(0.3)
        return V1

    fetcher = FakeFetcher(slow)
    lock = threading.Lock()
    outcomes: list[Action] = []

    def go() -> None:
        outcome = env.run(fetcher, job_id)
        with lock:
            outcomes.append(outcome.action)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # one wins ownership and processes; the other sees the lease taken (RETRY) or, if later, the job already terminal (ACK)
    assert outcomes.count(Action.ACK) >= 1 and set(outcomes) <= {Action.ACK, Action.RETRY}
    assert env.job(job_id)["status"] == "SUCCEEDED" and len(fetcher.calls) == 1
