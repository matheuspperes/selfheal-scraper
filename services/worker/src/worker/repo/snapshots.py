"""Access to the HTML snapshot of a ``render_mode=snapshot`` job (jobs table, ``PK=JOB#<id>``, ``SK=SNAPSHOT``).

The ingest Lambda writes it (compressed, with a ``ttl`` one hour ahead); the worker reads it once per job and deletes it
when the job reaches a terminal state. DynamoDB deletes expired items late (up to ~48 h), so the ``ttl`` is checked here
instead of trusting the item to be gone.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import SnapshotError, decompress_html, snapshot_key

from worker.aws import DynamoProvider
from worker.errors import PermanentError, TransientError

SNAPSHOT_UNAVAILABLE = "SNAPSHOT_UNAVAILABLE"


class SnapshotStore:
    def __init__(
        self,
        dynamodb: DynamoProvider,
        table_name: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dynamodb = dynamodb
        self._table_name = table_name
        self._clock = clock

    def _table(self) -> Any:
        return self._dynamodb().Table(self._table_name)

    def load(self, job_id: str) -> str:
        """The job's HTML. Missing, expired or undecodable snapshots are a PERMANENT failure (retrying cannot help)."""
        try:
            item = self._table().get_item(Key=snapshot_key(job_id), ConsistentRead=True).get("Item")
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"failed to read the snapshot: {exc}", code="DYNAMODB_ERROR") from exc
        if item is None:
            raise PermanentError("the page snapshot is missing or expired", code=SNAPSHOT_UNAVAILABLE)
        expires_at = item.get("ttl")
        if expires_at is not None and int(expires_at) <= int(self._clock().timestamp()):
            raise PermanentError("the page snapshot is missing or expired", code=SNAPSHOT_UNAVAILABLE)
        try:
            return decompress_html(bytes(item["data"]))
        except (SnapshotError, KeyError, TypeError, ValueError):
            raise PermanentError("the stored page snapshot is unreadable", code=SNAPSHOT_UNAVAILABLE) from None

    def delete(self, job_id: str) -> None:
        """Removes the snapshot (idempotent). Callers treat a failure as non-fatal: the ``ttl`` is the backstop."""
        try:
            self._table().delete_item(Key=snapshot_key(job_id))
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"failed to delete the snapshot: {exc}", code="DYNAMODB_ERROR") from exc
