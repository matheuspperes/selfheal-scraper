import pytest
from selfheal_contracts import EventType, SelectorRecord, SelectorStatus
from worker.aws import AwsClients
from worker.cache.selector_cache import CachedSelector, SelectorCache
from worker.errors import TransientError
from worker.observability.events import ATTEMPT_SEQ_STRIDE, EventWriter, JobEventLog

from tests.conftest import JOBS, SELECTORS
from tests.helpers import V1_SELECTORS, FakeClock, list_events, make_job, put_job, seed_selectors, selector_item


class Mono:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def mono() -> Mono:
    return Mono()


@pytest.fixture
def ttl_cache(clients: AwsClients, mono: Mono) -> SelectorCache:
    return SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=5.0, monotonic=mono)


def lookup(cache: SelectorCache, field: str = "price") -> CachedSelector | None:
    return cache.lookup("demo-target", "product_detail", field)


def record_of(cache: SelectorCache, field: str = "price") -> SelectorRecord:
    found = lookup(cache, field)
    assert found is not None
    return found.record


# ------------------------------------------------------------------ cache
def test_lookup_miss_then_seed_then_dynamodb_then_memory_then_ttl(ttl_cache: SelectorCache, mono: Mono) -> None:
    assert lookup(ttl_cache) is None  # miss (negative, in memory)
    seed_selectors(ttl_cache)  # the seed invalidates the negative entry
    first = lookup(ttl_cache)
    assert first is not None and first.layer == "dynamodb"
    assert first.record.selector == "span.price" and first.record.status is SelectorStatus.ACTIVE
    second = lookup(ttl_cache)
    assert second is not None and second.layer == "memory"
    mono.t += 5.1  # TTL expired
    third = lookup(ttl_cache)
    assert third is not None and third.layer == "dynamodb"


def test_fields_with_common_prefix_do_not_mix(ttl_cache: SelectorCache) -> None:
    seed_selectors(ttl_cache, selectors={"price": "span.price", "price_old": "s.old"})
    price, old = lookup(ttl_cache, "price"), lookup(ttl_cache, "price_old")
    assert price is not None and old is not None
    assert (price.record.selector, old.record.selector) == ("span.price", "s.old")


def test_two_strikes_active_suspect_broken(ttl_cache: SelectorCache, clients: AwsClients) -> None:
    seed_selectors(ttl_cache)
    record = record_of(ttl_cache)

    assert ttl_cache.record_failure(record) is SelectorStatus.SUSPECT
    suspect = lookup(ttl_cache)
    assert suspect is not None and suspect.record.status is SelectorStatus.SUSPECT  # still usable

    assert ttl_cache.record_failure(record) is SelectorStatus.BROKEN
    assert lookup(ttl_cache) is None  # BROKEN is not served
    assert ttl_cache.record_failure(record) is SelectorStatus.BROKEN  # idempotent
    item = selector_item(clients.dynamodb(), SELECTORS, "demo-target", "price")
    assert item["status"] == "BROKEN" and item["failure_count"] == 2  # the 3rd call neither transitions nor counts


def test_success_counts_resets_failures_and_recovers_suspect(ttl_cache: SelectorCache, clients: AwsClients) -> None:
    seed_selectors(ttl_cache)
    record = record_of(ttl_cache)
    ttl_cache.record_failure(record)
    ttl_cache.record_success(record)
    ttl_cache.record_success(record)
    item = selector_item(clients.dynamodb(), SELECTORS, "demo-target", "price")
    assert (item["status"], item["success_count"], item["failure_count"]) == ("ACTIVE", 2, 0)
    assert item["last_success_at"]


def test_success_never_resurrects_a_broken_selector(ttl_cache: SelectorCache, clients: AwsClients) -> None:
    seed_selectors(ttl_cache)
    record = record_of(ttl_cache)
    ttl_cache.record_failure(record)
    ttl_cache.record_failure(record)
    ttl_cache.record_success(record)
    item = selector_item(clients.dynamodb(), SELECTORS, "demo-target", "price")
    assert item["status"] == "BROKEN" and item["success_count"] == 0


def test_seed_is_idempotent_and_versions_after_break(ttl_cache: SelectorCache, clients: AwsClients) -> None:
    template_fields = V1_SELECTORS
    seed_selectors(ttl_cache)
    seed_selectors(ttl_cache)  # 2nd time: "exists"
    assert selector_item(clients.dynamodb(), SELECTORS, "demo-target", "price")["version"] == 1

    record = record_of(ttl_cache)
    ttl_cache.record_failure(record)
    ttl_cache.record_failure(record)
    seed_selectors(ttl_cache, selectors=template_fields)  # latest BROKEN => creates V2 ACTIVE
    fresh = lookup(ttl_cache)
    assert fresh is not None and fresh.record.version == 2 and fresh.record.status is SelectorStatus.ACTIVE
    assert selector_item(clients.dynamodb(), SELECTORS, "demo-target", "price", 1)["status"] == "BROKEN"


def test_seed_force_creates_new_version(ttl_cache: SelectorCache) -> None:
    seed_selectors(ttl_cache)
    record = record_of(ttl_cache)
    assert ttl_cache.seed(record, force=True) == "created"
    assert record_of(ttl_cache).version == 2


def test_cache_errors_are_transient(clients: AwsClients) -> None:
    broken = SelectorCache(clients.dynamodb, "tabela-inexistente")
    with pytest.raises(TransientError):
        broken.lookup("d", "p", "f")


# ------------------------------------------------------------------ events
def test_event_log_seq_is_monotonic_across_attempts_and_ordered_in_db(clients: AwsClients) -> None:
    record = make_job()
    put_job(clients.dynamodb(), JOBS, record)
    clock = FakeClock()
    writer = EventWriter(clients.dynamodb, JOBS, clock=clock)  # frozen clock: only seq breaks the tie
    first = JobEventLog(writer, record.job_id, record.trace_id, attempt=1)
    first.emit(EventType.JOB_STARTED, attempt=1)
    first.emit(EventType.CACHE_HIT, field="price", layer="memory")
    second = JobEventLog(writer, record.job_id, record.trace_id, attempt=2)
    second.emit(EventType.JOB_STARTED, attempt=2)
    JobEventLog(writer, record.job_id, record.trace_id, attempt=2, owned=False).emit(EventType.DUPLICATE_IGNORED)

    stored = list_events(clients.dynamodb(), JOBS, record.job_id)
    assert [e.seq for e in stored] == [
        ATTEMPT_SEQ_STRIDE,
        ATTEMPT_SEQ_STRIDE + 1,
        2 * ATTEMPT_SEQ_STRIDE,
        2 * ATTEMPT_SEQ_STRIDE + 900,
    ]
    assert [e.type for e in stored][:2] == [EventType.JOB_STARTED, EventType.CACHE_HIT]
    assert stored[1].payload == {"field": "price", "layer": "memory"} and stored[0].trace_id == record.trace_id


def test_event_payload_is_coerced_to_scalars_and_ttl_is_set(clients: AwsClients) -> None:
    clock = FakeClock()
    writer = EventWriter(clients.dynamodb, JOBS, event_ttl_days=2, clock=clock)
    JobEventLog(writer, "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "a" * 32, 1).emit(
        EventType.RETRY_SCHEDULED, ratio=0.5, bad=[1, 2]
    )
    item = clients.dynamodb().Table(JOBS).scan()["Items"][0]
    assert int(item["ttl"]) == int((clock.now + __import__("datetime").timedelta(days=2)).timestamp())
    assert item["payload"]["bad"] == "[1, 2]" and float(item["payload"]["ratio"]) == 0.5


def test_event_write_failure_never_raises(clients: AwsClients) -> None:
    writer = EventWriter(clients.dynamodb, "tabela-inexistente")
    JobEventLog(writer, "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "a" * 32, 1).emit(EventType.JOB_STARTED)  # only logs


def test_history_returns_newest_versions_first_with_any_status_and_respects_limit(ttl_cache: SelectorCache) -> None:
    seed_selectors(ttl_cache)
    for _ in range(3):
        ttl_cache.seed(record_of(ttl_cache), force=True)
    history = ttl_cache.history("demo-target", "product_detail", "price")
    assert [r.version for r in history] == [4, 3, 2, 1]
    assert [r.version for r in ttl_cache.history("demo-target", "product_detail", "price", limit=2)] == [4, 3]
    assert ttl_cache.history("demo-target", "product_detail", "price_extra") == []  # no prefix bleed


def test_history_errors_are_transient(clients: AwsClients) -> None:
    broken = SelectorCache(clients.dynamodb, "tabela-inexistente")
    with pytest.raises(TransientError) as exc:
        broken.history("demo-target", "product_detail", "price")
    assert exc.value.code == "DYNAMODB_ERROR"
