"""Snapshot jobs end to end: ingest Lambda code (POST /jobs) -> SQS -> worker code, with the fake LLM and moto.

The network fetcher must never be touched; the page is the HTML the client sent.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from selfheal_contracts import (
    JobMessage,
    SelectorRecord,
    SelectorSource,
    SelectorStatus,
    SelectorStrategy,
    encode_snapshot,
    snapshot_key,
)
from selfheal_contracts.dynamo import from_dynamo
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.errors import LeaseLostError, TransientError
from worker.llm.base import LLMTransientError
from worker.llm.fake import FakeProvider
from worker.observability.events import EventWriter
from worker.processor import Action, JobProcessor, MessageOutcome
from worker.repo.snapshots import SnapshotStore
from worker.repo.state import JobStateRepository

from tests.conftest import JOBS
from tests.healing_helpers import Rig, make_rig, proposal
from tests.helpers import FakeFetcher, demo_html, get_job_item, make_job, put_job, seed_selectors
from tests.snapshot_helpers import (
    ACCOUNT,
    BALANCE,
    BALANCE_DIGITS,
    DOMAIN,
    EMAIL,
    KEY,
    NEW_LAYOUT,
    REFERENCE,
    load_ingest,
    submission,
)

GOOD = '[data-testid="account-balance"]'
LEAKS = (BALANCE, BALANCE_DIGITS, "7.654", "654.321", EMAIL, "maria.souza", ACCOUNT, REFERENCE)
NO_PATTERN_SPEC = {"fields": [{"name": "balance", "type": "decimal", "expect": {"near_text": "Saldo"}}]}


def seed_balance(cache: SelectorCache, selector: str) -> None:
    cache.seed(
        SelectorRecord(
            domain=DOMAIN,
            page_type="account",
            field="balance",
            version=1,
            strategy=SelectorStrategy.CSS,
            selector=selector,
            status=SelectorStatus.ACTIVE,
            source=SelectorSource.SEED,
            confidence=1.0,
            created_at=datetime.now(UTC),
        )
    )


class CountingStore(SnapshotStore):
    def __init__(self, *args: Any, fail_delete: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.loads = 0
        self.deletes = 0
        self._fail_delete = fail_delete

    def load(self, job_id: str) -> str:
        self.loads += 1
        return super().load(job_id)

    def delete(self, job_id: str) -> None:
        self.deletes += 1
        if self._fail_delete:
            raise TransientError("dynamodb down", code="DYNAMODB_ERROR")
        super().delete(job_id)


class Bank:
    """POSTs through the real ingest code, then runs the real processor on the queued message."""

    def __init__(
        self,
        clients: AwsClients,
        settings: Settings,
        cache: SelectorCache,
        states: JobStateRepository,
        events: EventWriter,
        provider: FakeProvider,
        queue_url: str,
    ) -> None:
        self.clients, self.cache, self.events, self.provider, self.queue_url = (
            clients,
            cache,
            events,
            provider,
            queue_url,
        )
        self.states = states
        self.rig: Rig = make_rig(clients, settings, cache, states, events, provider)
        self.db = clients.dynamodb()
        ingest = load_ingest()
        self.ApiRequest = ingest["http"].ApiRequest
        self.service = ingest["routes"].IngestService(
            ingest["routes"].Dependencies(
                settings=ingest["config"].Settings(jobs_table=JOBS, queue_url=queue_url, api_key=KEY),
                repo=ingest["repo"].JobRepository(self.db, JOBS, sleep=lambda _s: None),
                publisher=ingest["publisher"].SqsJobPublisher(clients.sqs, queue_url),
                api_key=ingest["auth"].static_key(KEY),
            )
        )
        self.fetcher = FakeFetcher("<html>the network must not be used</html>")
        self.store = CountingStore(clients.dynamodb, JOBS)
        self.sleeps: list[float] = []
        self.messages: dict[str, JobMessage] = {}

    def call(self, method: str, path: str, body: Any = None) -> Any:
        raw = json.dumps(body).encode() if body is not None else b""
        return self.service.handle(self.ApiRequest(method, path, {"x-api-key": KEY}, {}, raw))

    def post(self, body: dict[str, Any] | None = None) -> str:
        response = self.call("POST", "/jobs", body or submission())
        assert response.status == 202, response.body
        job_id = str(response.body["job_id"])
        received = self.clients.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=0)
        self.messages[job_id] = JobMessage.model_validate_json(received["Messages"][0]["Body"])
        return job_id

    def processor(self, **overrides: Any) -> JobProcessor:
        kwargs: dict[str, Any] = {
            "healer": self.rig.healer,
            "snapshots": self.store,
            "sleep": self.sleeps.append,
            **overrides,
        }
        return JobProcessor(self.rig.settings, self.states, self.cache, self.fetcher, self.events, **kwargs)

    def run(self, job_id: str, *, receive_count: int = 1, **overrides: Any) -> MessageOutcome:
        return self.processor(**overrides).process(self.messages[job_id], receive_count, lambda: None)

    def job(self, job_id: str) -> dict[str, Any]:
        return get_job_item(self.db, JOBS, job_id)

    def snapshot_exists(self, job_id: str) -> bool:
        return "Item" in self.db.Table(JOBS).get_item(Key=snapshot_key(job_id), ConsistentRead=True)

    def event_items(self, job_id: str) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Key

        response = self.db.Table(JOBS).query(
            KeyConditionExpression=Key("PK").eq(f"JOB#{job_id}") & Key("SK").begins_with("EVT#"), ConsistentRead=True
        )
        return [dict(from_dynamo(i)) for i in response["Items"]]


@pytest.fixture
def bank(
    clients: AwsClients,
    settings: Settings,
    cache: SelectorCache,
    states: JobStateRepository,
    events: EventWriter,
    queues: tuple[str, str],
) -> Bank:
    return Bank(clients, settings, cache, states, events, FakeProvider(proposal(GOOD)), queues[0])


def bank_with(bank: Bank, *responses: Any) -> Bank:
    bank.provider = FakeProvider(*responses)
    bank.rig = make_rig(bank.clients, bank.rig.settings, bank.cache, bank.states, bank.events, bank.provider)
    return bank


# ------------------------------------------------------------------ the three outcomes
def test_broken_selector_is_healed_from_the_snapshot_without_touching_the_network(bank: Bank) -> None:
    seed_balance(bank.cache, ".old-balance")
    job_id = bank.post(submission(NEW_LAYOUT))
    assert bank.snapshot_exists(job_id)

    outcome = bank.run(job_id)

    assert outcome.action is Action.ACK
    job = bank.job(job_id)
    assert job["status"] == "HEALED"
    assert job["result"] == {
        "data": {},
        "selectors_used": {"balance": GOOD},
        "healed_fields": ["balance"],
        "llm_fields": ["balance"],
    }
    assert bank.fetcher.calls == []
    assert (bank.store.loads, bank.store.deletes) == (1, 1) and not bank.snapshot_exists(job_id)
    assert bank.provider.call_count == 1
    assert bank.sleeps == []  # no confirmation delay: the HTML cannot change
    types = [e["type"] for e in bank.event_items(job_id)]
    assert "SELECTOR_BROKEN" in types and "SELECTOR_PROMOTED" in types and types[-1] == "JOB_SUCCEEDED"
    promoted = bank.cache.latest(DOMAIN, "account", "balance")
    assert promoted is not None and promoted.version == 2 and promoted.selector == GOOD
    fetched = bank.call("GET", f"/jobs/{job_id}").body
    assert fetched["status"] == "HEALED" and fetched["result"]["data"] == {}
    assert "snapshot" not in fetched and "snapshot" not in fetched["request"]
    assert encode_snapshot(NEW_LAYOUT)[:40] not in json.dumps(fetched)


def test_stored_selector_still_valid_succeeds_without_the_llm(bank: Bank) -> None:
    seed_balance(bank.cache, GOOD)
    job_id = bank.post()
    assert bank.run(job_id).action is Action.ACK
    job = bank.job(job_id)
    assert job["status"] == "SUCCEEDED"
    assert job["result"] == {"data": {}, "selectors_used": {"balance": GOOD}, "healed_fields": [], "llm_fields": []}
    assert bank.provider.call_count == 0 and bank.fetcher.calls == []
    assert not bank.snapshot_exists(job_id)


def test_no_selector_stored_yet_is_healed_from_scratch(bank: Bank) -> None:
    job_id = bank.post()
    assert bank.run(job_id).action is Action.ACK
    job = bank.job(job_id)
    assert job["status"] == "HEALED" and job["result"]["healed_fields"] == ["balance"]
    assert [e["type"] for e in bank.event_items(job_id)].count("CACHE_MISS") == 1
    assert bank.provider.call_count == 1 and bank.fetcher.calls == []


def test_validation_runs_on_the_real_values_not_the_masked_ones(bank: Bank) -> None:
    """The pattern only holds for the real balance (digits that the LLM never sees); near_text rejects the limit."""
    spec = {
        "fields": [
            {
                "name": "balance",
                "type": "decimal",
                "expect": {"near_text": "Saldo", "pattern": r"^R\$ 7\.654\.321,09$"},
            }
        ]
    }
    bank_with(bank, proposal('[data-testid="credit-limit"]'), proposal(GOOD))
    job_id = bank.post(submission(spec=spec))
    assert bank.run(job_id).action is Action.ACK
    assert bank.job(job_id)["status"] == "HEALED" and bank.provider.call_count == 2
    validated = [e for e in bank.event_items(job_id) if e["type"] == "HEAL_VALIDATED"]
    assert [e["payload"]["valid"] for e in validated] == [False, True]


# ------------------------------------------------------------------ data protection
def test_no_personal_data_leaves_the_worker(bank: Bank, capsys: pytest.CaptureFixture[str]) -> None:
    """Every prompt (3 attempts, with feedback), event, log line, job record and API answer is free of real values."""
    seed_balance(bank.cache, '[data-testid="holder-email"]')  # fails with a converter error that quotes the text
    bank_with(
        bank,
        proposal('[data-testid="holder-email"]'),  # rejected: element text is not a decimal (quotes the text)
        proposal('[data-testid="credit-limit"]'),  # rejected: label not next to it (quotes the nearest text)
        proposal(GOOD),
    )
    job_id = bank.post(submission(spec=NO_PATTERN_SPEC, max_heal_attempts=3))
    assert bank.run(job_id).action is Action.ACK
    assert bank.job(job_id)["status"] == "HEALED" and bank.provider.call_count == 3

    prompts = [c.prompt for c in bank.provider.calls] + [c.system or "" for c in bank.provider.calls]
    assert "PREVIOUS ATTEMPTS REJECTED" in prompts[2]  # the 3rd prompt carries both rejections as feedback
    assert "user@example.invalid" in prompts[1] and "R$ 9.999.999,99" in prompts[0]
    assert all("personal data in the page was masked" in p for p in prompts[:3])
    events = bank.event_items(job_id)
    broken = next(e for e in events if e["type"] == "SELECTOR_BROKEN")
    assert "user@example.invalid" in broken["payload"]["detail"]

    surface = {
        "prompts": "\n".join(prompts),
        "events": json.dumps(events, default=str),
        "record": json.dumps(bank.job(job_id), default=str),
        "api": json.dumps([bank.call("GET", f"/jobs/{job_id}").body, bank.call("GET", f"/jobs/{job_id}/events").body]),
        "logs": "".join(capsys.readouterr()),
    }
    for name, text in surface.items():
        for secret in LEAKS:
            assert secret not in text, f"{secret!r} leaked into {name}"
    assert "Maria Souza" in surface["prompts"]  # documented limit: names and free text are not masked


def test_exhausted_healing_error_is_masked_and_still_deletes_the_snapshot(
    bank: Bank, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_balance(bank.cache, '[data-testid="holder-email"]')
    bank_with(bank, proposal('[data-testid="holder-email"]'), proposal('[data-testid="credit-limit"]'))
    job_id = bank.post(submission(spec=NO_PATTERN_SPEC))
    outcome = bank.run(job_id)
    assert outcome.action is Action.DLQ and outcome.reason == "HEAL_EXHAUSTED"
    job = bank.job(job_id)
    assert job["status"] == "FAILED" and job["error"]["code"] == "HEAL_EXHAUSTED"
    assert not bank.snapshot_exists(job_id)
    surface = json.dumps([job, bank.event_items(job_id)], default=str) + capsys.readouterr().out
    assert "ref. 99999999 limite" in job["error"]["message"]  # the last rejection, quoted with its digits masked
    for secret in LEAKS:
        assert secret not in surface


def test_unexpected_exception_text_is_masked_for_snapshot_jobs(bank: Bank, capsys: pytest.CaptureFixture[str]) -> None:
    seed_balance(bank.cache, GOOD)
    job_id = bank.post()

    class Boom(Exception):
        pass

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise Boom(f"cannot parse {EMAIL} with {BALANCE}")

    bank.cache.record_success = explode  # type: ignore[method-assign]
    outcome = bank.run(job_id)
    assert outcome.action is Action.RETRY
    retry = next(e for e in bank.event_items(job_id) if e["type"] == "RETRY_SCHEDULED")
    text = json.dumps(retry, default=str) + capsys.readouterr().out
    assert "user@example.invalid" in text and EMAIL not in text and BALANCE not in text
    assert bank.snapshot_exists(job_id)  # a retry keeps the snapshot


# ------------------------------------------------------------------ snapshot lifecycle
def test_expired_snapshot_is_a_permanent_failure(bank: Bank) -> None:
    seed_balance(bank.cache, GOOD)
    job_id = bank.post()
    late = CountingStore(bank.clients.dynamodb, JOBS, clock=lambda: datetime.now(UTC) + timedelta(hours=2))
    outcome = bank.run(job_id, snapshots=late)
    assert outcome.action is Action.ACK and outcome.reason == "SNAPSHOT_UNAVAILABLE"
    job = bank.job(job_id)
    assert job["status"] == "FAILED" and job["error"] == {
        "code": "SNAPSHOT_UNAVAILABLE",
        "message": "the page snapshot is missing or expired",
        "retryable": False,
    }
    assert not bank.snapshot_exists(job_id) and late.deletes == 1  # even an expired item is cleaned up
    assert bank.provider.call_count == 0 and bank.fetcher.calls == []


def test_missing_snapshot_and_unconfigured_store_are_permanent_failures(bank: Bank) -> None:
    seed_balance(bank.cache, GOOD)
    first = bank.post(submission(key="missing-snapshot-0123456"))
    bank.db.Table(JOBS).delete_item(Key=snapshot_key(first))
    assert bank.run(first).reason == "SNAPSHOT_UNAVAILABLE"
    assert bank.job(first)["error"]["code"] == "SNAPSHOT_UNAVAILABLE"

    second = bank.post(submission(key="no-store-0123456789abc"))
    assert bank.run(second, snapshots=None).reason == "SNAPSHOT_UNAVAILABLE"
    assert bank.snapshot_exists(second)  # nothing to delete with: the TTL is the backstop


def test_corrupt_snapshot_is_a_permanent_failure(bank: Bank) -> None:
    job_id = bank.post()
    bank.db.Table(JOBS).put_item(Item={**snapshot_key(job_id), "data": b"not gzip", "ttl": 4_102_444_800})
    assert bank.run(job_id).reason == "SNAPSHOT_UNAVAILABLE"
    assert bank.job(job_id)["error"]["message"] == "the stored page snapshot is unreadable"


def test_retry_keeps_the_snapshot_and_the_second_attempt_works(bank: Bank) -> None:
    bank_with(bank, LLMTransientError("rate limited"), proposal(GOOD))
    job_id = bank.post()
    first = bank.run(job_id, receive_count=1)
    assert first.action is Action.RETRY and first.reason == "LLM_UNAVAILABLE"
    assert bank.job(job_id)["status"] == "RUNNING" and bank.snapshot_exists(job_id)
    assert bank.store.deletes == 0

    second = bank.run(job_id, receive_count=2)
    assert second.action is Action.ACK
    assert bank.job(job_id)["status"] == "HEALED" and not bank.snapshot_exists(job_id)
    assert bank.store.loads == 2 and bank.fetcher.calls == []


def test_exhausted_retries_delete_the_snapshot(bank: Bank) -> None:
    bank_with(bank, LLMTransientError("rate limited"))
    job_id = bank.post()
    outcome = bank.run(job_id, receive_count=3)
    assert outcome.action is Action.DEAD_LETTER
    job = bank.job(job_id)
    assert job["status"] == "FAILED" and job["error"]["code"] == "RETRIES_EXHAUSTED"
    assert not bank.snapshot_exists(job_id)


def test_failed_delete_is_logged_and_never_changes_the_outcome(bank: Bank, capsys: pytest.CaptureFixture[str]) -> None:
    seed_balance(bank.cache, GOOD)
    job_id = bank.post()
    flaky = CountingStore(bank.clients.dynamodb, JOBS, fail_delete=True)
    assert bank.run(job_id, snapshots=flaky).action is Action.ACK
    assert bank.job(job_id)["status"] == "SUCCEEDED"
    assert bank.snapshot_exists(job_id) and "snapshot_delete_failed" in capsys.readouterr().out

    # a redelivered message of the finished job retries the cleanup
    assert bank.run(job_id, receive_count=2).reason == "DUPLICATE"
    assert not bank.snapshot_exists(job_id)


def test_lost_lease_does_not_delete_the_snapshot(bank: Bank) -> None:
    seed_balance(bank.cache, GOOD)
    job_id = bank.post()

    class LeaseLost(JobStateRepository):
        def complete(self, *args: Any, **kwargs: Any) -> None:
            raise LeaseLostError("another worker owns the job")

    bank.states = LeaseLost(bank.clients.dynamodb, JOBS)
    assert bank.run(job_id).action is Action.ABANDON
    assert bank.snapshot_exists(job_id) and bank.store.deletes == 0


def test_other_modes_are_untouched_by_the_snapshot_machinery(bank: Bank) -> None:
    """A plain http job ignores the snapshot store entirely and still extracts values through the network fetcher."""
    seed_selectors(bank.cache)
    record = make_job()
    put_job(bank.db, JOBS, record)
    message = JobMessage.model_validate(
        {"job_id": record.job_id, "trace_id": "ab" * 16, "enqueued_at": datetime.now(UTC).isoformat()}
    )
    bank.fetcher = FakeFetcher(demo_html("v1"))
    assert bank.processor().process(message, 1, lambda: None).action is Action.ACK
    job = bank.job(record.job_id)
    assert job["status"] == "SUCCEEDED" and job["result"]["data"]["price"] == "3499.90"
    assert len(bank.fetcher.calls) == 1
    assert (bank.store.loads, bank.store.deletes) == (0, 0)
