from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from selfheal_contracts import compress_html, snapshot_key
from worker.aws import AwsClients
from worker.errors import PermanentError, TransientError
from worker.repo.snapshots import SnapshotStore

from tests.conftest import JOBS

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
JOB_ID = "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B"
HTML = "<html><body><p>Saldo R$ 1,00</p></body></html>"


def _put(clients: AwsClients, **item: Any) -> None:
    clients.dynamodb().Table(JOBS).put_item(Item={**snapshot_key(JOB_ID), **item})


def _store(clients: AwsClients) -> SnapshotStore:
    return SnapshotStore(clients.dynamodb, JOBS, clock=lambda: NOW)


def test_load_returns_the_html(clients: AwsClients) -> None:
    _put(clients, data=compress_html(HTML), ttl=int((NOW + timedelta(minutes=5)).timestamp()))
    assert _store(clients).load(JOB_ID) == HTML


def test_load_without_ttl_attribute_is_accepted(clients: AwsClients) -> None:
    _put(clients, data=compress_html(HTML))
    assert _store(clients).load(JOB_ID) == HTML


@pytest.mark.parametrize("offset", [0, -1, -3600])
def test_expired_snapshot_is_unavailable_even_if_dynamodb_has_not_deleted_it_yet(
    clients: AwsClients, offset: int
) -> None:
    _put(clients, data=compress_html(HTML), ttl=int(NOW.timestamp()) + offset)
    with pytest.raises(PermanentError) as info:
        _store(clients).load(JOB_ID)
    assert info.value.code == "SNAPSHOT_UNAVAILABLE"


def test_missing_snapshot_is_unavailable(clients: AwsClients) -> None:
    with pytest.raises(PermanentError) as info:
        _store(clients).load(JOB_ID)
    assert info.value.code == "SNAPSHOT_UNAVAILABLE"


@pytest.mark.parametrize(
    "item", [{"data": b"not gzip"}, {"ttl": 4_102_444_800}, {"data": "a string", "ttl": 4_102_444_800}]
)
def test_unreadable_snapshot_is_unavailable_and_says_nothing_about_the_content(
    clients: AwsClients, item: dict[str, Any]
) -> None:
    _put(clients, **item)
    with pytest.raises(PermanentError) as info:
        _store(clients).load(JOB_ID)
    assert info.value.code == "SNAPSHOT_UNAVAILABLE" and "gzip" not in str(info.value)


def test_delete_is_idempotent(clients: AwsClients) -> None:
    _put(clients, data=compress_html(HTML))
    store = _store(clients)
    store.delete(JOB_ID)
    store.delete(JOB_ID)
    assert "Item" not in clients.dynamodb().Table(JOBS).get_item(Key=snapshot_key(JOB_ID))


def test_dynamodb_errors_are_transient(clients: AwsClients) -> None:
    broken = SnapshotStore(clients.dynamodb, "no-such-table")
    with pytest.raises(TransientError) as read:
        broken.load(JOB_ID)
    with pytest.raises(TransientError) as delete:
        broken.delete(JOB_ID)
    assert read.value.code == delete.value.code == "DYNAMODB_ERROR"
