"""Selector cache: in-memory cache (short TTL) over the DynamoDB `selectors` table.

Lifecycle: ACTIVE -> SUSPECT (1st failure) -> BROKEN (2nd consecutive failure); success returns SUSPECT -> ACTIVE.
`lookup` returns the newest version that is still usable (ACTIVE or SUSPECT).
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import SelectorRecord, SelectorStatus, format_ts, selector_pk, selector_sk
from selfheal_contracts.dynamo import from_dynamo, to_dynamo

from worker.aws import DynamoProvider
from worker.errors import TransientError

USABLE = (SelectorStatus.ACTIVE, SelectorStatus.SUSPECT)
_CONFLICT = "ConditionalCheckFailedException"
Layer = Literal["memory", "dynamodb"]
_CacheKey = tuple[str, str, str]


@dataclass(frozen=True)
class CachedSelector:
    record: SelectorRecord
    layer: Layer


def _to_record(item: dict[str, Any]) -> SelectorRecord:
    return SelectorRecord.model_validate({k: v for k, v in from_dynamo(item).items() if k not in ("PK", "SK", "ttl")})


def _is_conflict(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) == _CONFLICT


class SelectorCache:
    def __init__(
        self,
        dynamodb: DynamoProvider,
        table_name: str,
        *,
        ttl_seconds: float = 5.0,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dynamodb = dynamodb
        self._table_name = table_name
        self._ttl = ttl_seconds
        self._monotonic = monotonic
        self._clock = clock
        self._lock = threading.Lock()
        self._memory: dict[_CacheKey, tuple[float, SelectorRecord | None]] = {}

    def _table(self) -> Any:
        return self._dynamodb().Table(self._table_name)

    @staticmethod
    def _key(record: SelectorRecord) -> dict[str, str]:
        return {"PK": selector_pk(record.domain, record.page_type), "SK": selector_sk(record.field, record.version)}

    def invalidate(self, domain: str, page_type: str, field: str) -> None:
        with self._lock:
            self._memory.pop((domain, page_type, field), None)

    # ------------------------------------------------------------------ read
    def lookup(self, domain: str, page_type: str, field: str) -> CachedSelector | None:
        key = (domain, page_type, field)
        now = self._monotonic()
        with self._lock:
            entry = self._memory.get(key)
        if entry is not None and entry[0] > now:
            return None if entry[1] is None else CachedSelector(entry[1], "memory")

        record = self._latest(domain, page_type, field, usable_only=True)
        with self._lock:
            self._memory[key] = (self._monotonic() + self._ttl, record)
        return None if record is None else CachedSelector(record, "dynamodb")

    def latest(self, domain: str, page_type: str, field: str, *, usable_only: bool = False) -> SelectorRecord | None:
        """Newest version of the field (consistent read, no in-memory cache)."""
        return self._latest(domain, page_type, field, usable_only=usable_only)

    def _latest(self, domain: str, page_type: str, field: str, *, usable_only: bool) -> SelectorRecord | None:
        params: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(selector_pk(domain, page_type))
            & Key("SK").begins_with(f"FIELD#{field}#V"),
            "ScanIndexForward": False,  # newest version first
            "ConsistentRead": True,
        }
        try:
            while True:
                response = self._table().query(**params)
                for item in response.get("Items", []):
                    record = _to_record(dict(item))
                    if not usable_only or record.status in USABLE:
                        return record
                if "LastEvaluatedKey" not in response:
                    return None
                params["ExclusiveStartKey"] = response["LastEvaluatedKey"]
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"falha ao consultar seletores: {exc}", code="DYNAMODB_ERROR") from exc

    def history(self, domain: str, page_type: str, field: str, *, limit: int = 10) -> list[SelectorRecord]:
        """Newest `limit` versions of the field, any status (consistent read, no in-memory cache)."""
        try:
            response = self._table().query(
                KeyConditionExpression=Key("PK").eq(selector_pk(domain, page_type))
                & Key("SK").begins_with(f"FIELD#{field}#V"),
                ScanIndexForward=False,  # newest version first
                ConsistentRead=True,
                Limit=limit,
            )
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"falha ao consultar histórico de seletores: {exc}", code="DYNAMODB_ERROR") from exc
        return [_to_record(dict(item)) for item in response.get("Items", [])]

    # ------------------------------------------------------------------ counters / transitions
    def record_success(self, record: SelectorRecord) -> None:
        """success_count++, resets consecutive failures and SUSPECT -> ACTIVE (never resurrects BROKEN)."""
        try:
            self._table().update_item(
                Key=self._key(record),
                UpdateExpression=(
                    "SET last_success_at = :now, failure_count = :zero, #s = :active ADD success_count :one"
                ),
                ConditionExpression="#s IN (:active, :suspect)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":now": format_ts(self._clock()),
                    ":zero": 0,
                    ":one": 1,
                    ":active": SelectorStatus.ACTIVE.value,
                    ":suspect": SelectorStatus.SUSPECT.value,
                },
            )
        except ClientError as exc:
            if not _is_conflict(exc):
                raise TransientError(f"falha ao registrar sucesso: {exc}", code="DYNAMODB_ERROR") from exc
        except BotoCoreError as exc:
            raise TransientError(f"falha ao registrar sucesso: {exc}", code="DYNAMODB_ERROR") from exc

    def record_failure(self, record: SelectorRecord) -> SelectorStatus:
        """failure_count++ and ACTIVE -> SUSPECT -> BROKEN. Returns the resulting status."""
        try:
            for target, source in (
                (SelectorStatus.BROKEN, SelectorStatus.SUSPECT),
                (SelectorStatus.SUSPECT, SelectorStatus.ACTIVE),
            ):
                if self._transition(record, source, target):
                    return target
            current = self._table().get_item(Key=self._key(record), ConsistentRead=True).get("Item")
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"falha ao registrar falha: {exc}", code="DYNAMODB_ERROR") from exc
        finally:
            self.invalidate(record.domain, record.page_type, record.field)
        return _to_record(dict(current)).status if current else SelectorStatus.BROKEN

    def _transition(self, record: SelectorRecord, source: SelectorStatus, target: SelectorStatus) -> bool:
        try:
            self._table().update_item(
                Key=self._key(record),
                UpdateExpression="SET #s = :target ADD failure_count :one",
                ConditionExpression="#s = :source",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":target": target.value, ":source": source.value, ":one": 1},
            )
        except ClientError as exc:
            if _is_conflict(exc):
                return False
            raise
        return True

    # ------------------------------------------------------------------ seed
    def seed(self, template: SelectorRecord, *, force: bool = False) -> Literal["created", "exists"]:
        """Creates the initial selector. Idempotent; with `force` (or if the latest is broken) creates V(n+1)."""
        latest = self._latest(template.domain, template.page_type, template.field, usable_only=False)
        if latest is not None and latest.status in USABLE and not force:
            return "exists"
        record = template.model_copy(
            update={"version": 1 if latest is None else latest.version + 1, "created_at": self._clock()}
        )
        item = {**self._key(record), **to_dynamo(record.model_dump(mode="json"))}
        try:
            self._table().put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        except ClientError as exc:
            if _is_conflict(exc):
                return "exists"  # another process just created the same version
            raise TransientError(f"falha ao gravar seed: {exc}", code="DYNAMODB_ERROR") from exc
        self.invalidate(record.domain, record.page_type, record.field)
        return "created"
