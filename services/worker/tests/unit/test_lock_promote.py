import pytest
from selfheal_contracts import SelectorSource, SelectorStatus
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.errors import PromotionConflictError, TransientError
from worker.healing.lock import HealLock, LockKind
from worker.healing.models import HealContext, SelectorProposal
from worker.healing.promote import SelectorPromoter

from tests.conftest import SELECTORS
from tests.healing_helpers import break_v1, field_spec
from tests.helpers import FakeClock, seed_selectors, selector_item

DOMAIN, PAGE = "demo-target", "product_detail"
FP = "ab" * 32


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def locks(clients: AwsClients, clock: FakeClock) -> HealLock:
    return HealLock(clients.dynamodb, SELECTORS, clock=clock)


# ------------------------------------------------------------------ lock
def test_lock_single_owner_then_held_then_free_after_release(locks: HealLock) -> None:
    assert locks.try_acquire(DOMAIN, PAGE, "price", "A", 60).kind is LockKind.ACQUIRED
    held = locks.try_acquire(DOMAIN, PAGE, "price", "B", 60)
    assert held.kind is LockKind.HELD and 59 <= held.expires_in_s <= 60

    locks.release(DOMAIN, PAGE, "price", "B")  # a non-owner cannot release
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 60).kind is LockKind.HELD
    locks.release(DOMAIN, PAGE, "price", "A")
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 60).kind is LockKind.ACQUIRED


def test_lock_is_per_field_and_per_page_type(locks: HealLock) -> None:
    assert locks.try_acquire(DOMAIN, PAGE, "price", "A", 60).kind is LockKind.ACQUIRED
    assert locks.try_acquire(DOMAIN, PAGE, "title", "B", 60).kind is LockKind.ACQUIRED
    assert locks.try_acquire(DOMAIN, "listing", "price", "C", 60).kind is LockKind.ACQUIRED
    assert locks.try_acquire("outro.test", PAGE, "price", "D", 60).kind is LockKind.ACQUIRED


def test_expired_lease_can_be_taken_over_and_renew_extends_it(locks: HealLock, clock: FakeClock) -> None:
    locks.try_acquire(DOMAIN, PAGE, "price", "A", 10)
    clock.advance(8)
    locks.renew(DOMAIN, PAGE, "price", "A", 10)  # new expiry: t+18
    clock.advance(5)  # t+13: without renewal it would already have expired
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 10).kind is LockKind.HELD
    clock.advance(6)  # t+19
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 10).kind is LockKind.ACQUIRED


def test_renew_by_a_non_owner_does_not_extend(locks: HealLock, clock: FakeClock) -> None:
    locks.try_acquire(DOMAIN, PAGE, "price", "A", 10)
    locks.renew(DOMAIN, PAGE, "price", "intruso", 1000)
    clock.advance(11)
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 10).kind is LockKind.ACQUIRED


def test_failure_marker_blocks_others_until_cooldown_ends(locks: HealLock, clock: FakeClock) -> None:
    locks.try_acquire(DOMAIN, PAGE, "price", "A", 60)
    locks.mark_failed(DOMAIN, PAGE, "price", "A", cooldown_s=30)
    failed = locks.try_acquire(DOMAIN, PAGE, "price", "B", 60)
    assert failed.kind is LockKind.FAILED_RECENTLY and 29 <= failed.expires_in_s <= 30
    clock.advance(31)
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 60).kind is LockKind.ACQUIRED


def test_mark_failed_by_a_non_owner_is_ignored(locks: HealLock) -> None:
    locks.try_acquire(DOMAIN, PAGE, "price", "A", 60)
    locks.mark_failed(DOMAIN, PAGE, "price", "intruso", cooldown_s=30)
    assert locks.try_acquire(DOMAIN, PAGE, "price", "B", 60).kind is LockKind.HELD  # still HEALING, not FAILED


def test_lock_does_not_pollute_selector_lookups(locks: HealLock, cache: SelectorCache) -> None:
    seed_selectors(cache)
    locks.try_acquire(DOMAIN, PAGE, "price", "A", 60)
    found = cache.lookup(DOMAIN, PAGE, "price")
    assert found is not None and found.record.version == 1


def test_lock_errors_are_transient_but_cleanup_never_raises(clients: AwsClients, clock: FakeClock) -> None:
    broken = HealLock(clients.dynamodb, "tabela-inexistente", clock=clock)
    with pytest.raises(TransientError):
        broken.try_acquire(DOMAIN, PAGE, "price", "A", 60)
    broken.renew(DOMAIN, PAGE, "price", "A", 60)
    broken.release(DOMAIN, PAGE, "price", "A")
    broken.mark_failed(DOMAIN, PAGE, "price", "A", 60)


# ------------------------------------------------------------------ promotion
def proposal(selector: str = '[data-testid="price"]', confidence: float = 0.9) -> SelectorProposal:
    return SelectorProposal(selector=selector, strategy="css", rationale="estável", confidence=confidence)


def context(broken: object = None) -> HealContext:
    return HealContext("j", "t", DOMAIN, PAGE, field_spec(), "", 2, None, broken=broken)  # type: ignore[arg-type]


@pytest.fixture
def promoter(clients: AwsClients, cache: SelectorCache, clock: FakeClock) -> SelectorPromoter:
    return SelectorPromoter(clients.dynamodb, SELECTORS, cache, clock=clock)


def test_promote_writes_next_version_active_and_retires_the_old_one(
    promoter: SelectorPromoter, cache: SelectorCache, clients: AwsClients
) -> None:
    broken = break_v1(cache)["price"]
    record = promoter.promote(context(broken), proposal(), FP)

    assert (record.version, record.status, record.source) == (2, SelectorStatus.ACTIVE, SelectorSource.LLM)
    assert record.dom_fingerprint == FP and record.confidence == pytest.approx(0.9)
    old = selector_item(clients.dynamodb(), SELECTORS, DOMAIN, "price", 1)
    new = selector_item(clients.dynamodb(), SELECTORS, DOMAIN, "price", 2)
    assert old["status"] == "RETIRED" and new["status"] == "ACTIVE" and new["selector"] == '[data-testid="price"]'
    found = cache.lookup(DOMAIN, PAGE, "price")  # in-memory cache was invalidated
    assert found is not None and found.record.version == 2


def test_promote_without_previous_version_creates_v1(promoter: SelectorPromoter, cache: SelectorCache) -> None:
    record = promoter.promote(context(None), proposal(), FP)
    assert record.version == 1 and cache.lookup(DOMAIN, PAGE, "price") is not None


def test_promote_retires_an_active_previous_version_too(
    promoter: SelectorPromoter, cache: SelectorCache, clients: AwsClients
) -> None:
    seed_selectors(cache)
    active = cache.lookup(DOMAIN, PAGE, "price")
    assert active is not None
    promoter.promote(context(active.record), proposal(), FP)  # e.g. force_heal over a selector that is still ACTIVE
    assert selector_item(clients.dynamodb(), SELECTORS, DOMAIN, "price", 1)["status"] == "RETIRED"


def test_promote_conflicts_when_a_peer_already_promoted_a_newer_version(
    promoter: SelectorPromoter, cache: SelectorCache
) -> None:
    broken = break_v1(cache)["price"]
    promoter.promote(context(broken), proposal(), FP)  # the "peer" promotes V2
    with pytest.raises(PromotionConflictError, match="já promoveu"):
        promoter.promote(context(broken), proposal('[itemprop="price"]'), FP)
    latest = cache.latest(DOMAIN, PAGE, "price")
    assert latest is not None and latest.version == 2 and latest.selector == '[data-testid="price"]'


def test_promote_loses_the_race_atomically_when_the_version_slot_is_taken(
    promoter: SelectorPromoter, cache: SelectorCache, monkeypatch: pytest.MonkeyPatch, clients: AwsClients
) -> None:
    broken = break_v1(cache)["price"]
    stale = cache.latest(DOMAIN, PAGE, "price")  # read "before" the peer promotes
    promoter.promote(context(broken), proposal(), FP)  # the peer writes V2 between the read and the write
    monkeypatch.setattr(cache, "latest", lambda *_a, **_k: stale)
    with pytest.raises(PromotionConflictError, match="perdeu a corrida"):
        promoter.promote(context(broken), proposal('[itemprop="price"]'), FP)
    # nothing partial: the peer's V2 stays intact and no V3 exists
    assert selector_item(clients.dynamodb(), SELECTORS, DOMAIN, "price", 2)["selector"] == '[data-testid="price"]'
    assert (
        clients.dynamodb()
        .Table(SELECTORS)
        .get_item(Key={"PK": f"SEL#{DOMAIN}#{PAGE}", "SK": "FIELD#price#V000003"})
        .get("Item")
        is None
    )


def test_promote_database_errors_are_transient(clients: AwsClients, cache: SelectorCache, clock: FakeClock) -> None:
    broken_table = SelectorPromoter(clients.dynamodb, "tabela-inexistente", cache, clock=clock)
    with pytest.raises(TransientError, match="falha ao promover"):
        broken_table.promote(context(None), proposal(), FP)
