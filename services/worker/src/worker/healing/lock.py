"""Distributed lock (lease via conditional write) for single-flight healing per (domain, page_type, field).

Lives in the `selectors` table, at SK=HEALLOCK#<field> (never collides with FIELD#<field>#V<n>). States:
  HEALING  — a leader is healing the field (lease in `expires_at`; renewed on every attempt);
  FAILED   — the leader exhausted its attempts; during the cooldown the others fail fast (no AI quota burned).
Acquisition = PutItem with `attribute_not_exists(PK) OR expires_at < :now` (optimistic: first writer wins).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import selector_pk

from worker.aws import DynamoProvider
from worker.errors import TransientError
from worker.logging_utils import get_logger

log = get_logger()
_CONFLICT = "ConditionalCheckFailedException"
_ACQUIRE_ATTEMPTS = 3


class LockKind(StrEnum):
    ACQUIRED = "ACQUIRED"
    HELD = "HELD"
    FAILED_RECENTLY = "FAILED_RECENTLY"


@dataclass(frozen=True)
class LockResult:
    kind: LockKind
    expires_in_s: int = 0


def _conflict(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) == _CONFLICT


class HealLock:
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

    def _now(self) -> int:
        return int(self._clock().timestamp())

    def _table(self) -> Any:
        return self._dynamodb().Table(self._table_name)

    @staticmethod
    def _key(domain: str, page_type: str, field: str) -> dict[str, str]:
        return {"PK": selector_pk(domain, page_type), "SK": f"HEALLOCK#{field}"}

    def try_acquire(self, domain: str, page_type: str, field: str, owner: str, lease_s: int) -> LockResult:
        key = self._key(domain, page_type, field)
        try:
            for _ in range(_ACQUIRE_ATTEMPTS):
                now = self._now()
                try:
                    self._table().put_item(
                        Item={
                            **key,
                            "owner": owner,
                            "state": "HEALING",
                            "expires_at": now + lease_s,
                            "ttl": now + lease_s + 3600,
                        },
                        ConditionExpression="attribute_not_exists(PK) OR expires_at < :now",
                        ExpressionAttributeValues={":now": now},
                    )
                except ClientError as exc:
                    if not _conflict(exc):
                        raise
                else:
                    return LockResult(LockKind.ACQUIRED, lease_s)
                item = self._table().get_item(Key=key, ConsistentRead=True).get("Item")
                if item is None:  # released between the put and the get: try again
                    continue
                remaining = max(0, int(item["expires_at"]) - now)
                failed = item.get("state") == "FAILED"
                return LockResult(LockKind.FAILED_RECENTLY if failed else LockKind.HELD, remaining)
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"falha ao adquirir lock de healing: {exc}", code="DYNAMODB_ERROR") from exc
        return LockResult(LockKind.HELD, 1)

    def renew(self, domain: str, page_type: str, field: str, owner: str, lease_s: int) -> None:
        """Extends the leader's lease. Fails silently: if the lock is lost, the conditional promotion protects it."""
        try:
            self._table().update_item(
                Key=self._key(domain, page_type, field),
                UpdateExpression="SET expires_at = :exp, #t = :ttl",
                ConditionExpression="#o = :owner AND #s = :healing",
                ExpressionAttributeNames={"#o": "owner", "#s": "state", "#t": "ttl"},
                ExpressionAttributeValues={
                    ":exp": self._now() + lease_s,
                    ":ttl": self._now() + lease_s + 3600,
                    ":owner": owner,
                    ":healing": "HEALING",
                },
            )
        except (ClientError, BotoCoreError) as exc:
            log.warning("heal_lock_renew_failed", extra={"field": field, "error": str(exc)})

    def release(self, domain: str, page_type: str, field: str, owner: str) -> None:
        try:
            self._table().delete_item(
                Key=self._key(domain, page_type, field),
                ConditionExpression="#o = :owner",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":owner": owner},
            )
        except (ClientError, BotoCoreError) as exc:
            log.warning("heal_lock_release_failed", extra={"field": field, "error": str(exc)})

    def mark_failed(self, domain: str, page_type: str, field: str, owner: str, cooldown_s: int) -> None:
        """Marks failure with a cooldown: the other workers fail fast instead of repeating the AI call."""
        try:
            self._table().update_item(
                Key=self._key(domain, page_type, field),
                UpdateExpression="SET #s = :failed, expires_at = :exp, #t = :ttl",
                ConditionExpression="#o = :owner",
                ExpressionAttributeNames={"#o": "owner", "#s": "state", "#t": "ttl"},
                ExpressionAttributeValues={
                    ":failed": "FAILED",
                    ":exp": self._now() + cooldown_s,
                    ":ttl": self._now() + cooldown_s + 3600,
                    ":owner": owner,
                },
            )
        except (ClientError, BotoCoreError) as exc:
            log.warning("heal_lock_mark_failed_error", extra={"field": field, "error": str(exc)})
