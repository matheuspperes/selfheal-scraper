from datetime import UTC, datetime, timedelta, timezone

import pytest
from selfheal_contracts import event_sk, idem_pk, is_ulid, job_pk, new_ulid, selector_pk, selector_sk


def test_new_ulid_format_and_ordering() -> None:
    a, b = new_ulid(1_000), new_ulid(2_000)
    assert is_ulid(a) and is_ulid(b) and len(a) == 26
    assert a < b
    assert new_ulid() != new_ulid()


def test_new_ulid_bounds() -> None:
    assert is_ulid(new_ulid(0))
    with pytest.raises(ValueError):
        new_ulid(-1)
    with pytest.raises(ValueError):
        new_ulid(1 << 48)


def test_is_ulid_rejects_garbage() -> None:
    assert not is_ulid("nope") and not is_ulid("U" * 26) and not is_ulid("")


def test_key_builders() -> None:
    assert job_pk("X") == "JOB#X" and idem_pk("k") == "IDEM#k"
    assert selector_pk("d", "p") == "SEL#d#p"
    assert selector_sk("price", 2) == "FIELD#price#V000002"
    with pytest.raises(ValueError):
        selector_sk("price", 0)


def test_event_sk_sorts_chronologically_and_normalizes_tz() -> None:
    t = datetime(2026, 11, 30, 17, 59, 3, 120_000, tzinfo=UTC)
    local = t.astimezone(timezone(timedelta(hours=-3)))
    assert event_sk(local, 1) == event_sk(t, 1) == "EVT#2026-11-30T17:59:03.120000Z#000001"
    assert event_sk(t, 9) < event_sk(t, 10) < event_sk(t + timedelta(microseconds=1), 0)


def test_event_sk_validation() -> None:
    with pytest.raises(ValueError):
        event_sk(datetime(2026, 1, 1), 0)
    with pytest.raises(ValueError):
        event_sk(datetime(2026, 1, 1, tzinfo=UTC), -1)


def test_dynamo_conversions_roundtrip() -> None:
    from decimal import Decimal

    from selfheal_contracts.dynamo import from_dynamo, to_dynamo

    original = {"a": 1.5, "b": [0.25, {"c": 2}], "d": None, "e": True}
    stored = to_dynamo(original)
    assert stored["a"] == Decimal("1.5") and isinstance(stored["b"][1]["c"], int)
    assert from_dynamo({"a": Decimal(3), "b": Decimal("1.5"), "c": [Decimal(2)]}) == {"a": 3, "b": 1.5, "c": [2]}
