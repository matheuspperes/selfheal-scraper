"""DynamoDB persistence (`jobs` table). The boto3 resource is injected to ease testing."""

import hashlib
import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import JobEvent, JobRecord, event_sk, idem_pk, job_pk, snapshot_key
from selfheal_contracts.keys import EVENT_SK_PREFIX, IDEM_SK, JOB_META_SK, SNAPSHOT_TTL_SECONDS

from app.errors import IdempotencyConflict, RepositoryError

_DUPLICATE_LOOKUP_ATTEMPTS = 5


def to_dynamo(value: Any) -> Any:
    """float -> Decimal (DynamoDB does not accept float), recursive."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_dynamo(v) for v in value]
    return value


def from_dynamo(value: Any) -> Any:
    """Decimal -> int/float, recursive."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamo(v) for v in value]
    return value


_KEY_ATTRS = ("PK", "SK", "ttl")


def _strip_keys(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in from_dynamo(item).items() if k not in _KEY_ATTRS}


class JobRepository:
    def __init__(
        self,
        dynamodb: Any,
        table_name: str,
        *,
        event_ttl_days: int | None = None,
        idempotency_ttl_seconds: int = 86_400,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._table = dynamodb.Table(table_name)
        self._client = dynamodb.meta.client
        self._table_name = table_name
        self._event_ttl_days = event_ttl_days
        self._idem_ttl = idempotency_ttl_seconds
        self._sleep = sleep

    # ------------------------------------------------------------------ jobs
    def create_job(self, record: JobRecord, request_hash: str, snapshot: bytes | None = None) -> tuple[JobRecord, bool]:
        """Writes the job + idempotency key (+ the compressed HTML snapshot, if any) atomically.

        The snapshot is a separate item (``SK=SNAPSHOT``) with a short ``ttl``; it is never read back by the API.
        Returns (job, True) if created, or (existing_job, False) if the key already existed.
        """
        key = record.request.idempotency_key
        job_item = {"PK": job_pk(record.job_id), "SK": JOB_META_SK, **to_dynamo(record.model_dump(mode="json"))}
        idem_item = {
            "PK": idem_pk(key),
            "SK": IDEM_SK,
            "job_id": record.job_id,
            "request_hash": request_hash,
            "ttl": int((record.created_at + timedelta(seconds=self._idem_ttl)).timestamp()),
        }
        not_exists = "attribute_not_exists(PK)"
        items = [
            {"Put": {"TableName": self._table_name, "Item": job_item, "ConditionExpression": not_exists}},
            {"Put": {"TableName": self._table_name, "Item": idem_item, "ConditionExpression": not_exists}},
        ]
        if snapshot is not None:
            snapshot_item = {
                **snapshot_key(record.job_id),
                "data": snapshot,
                "ttl": int((record.created_at + timedelta(seconds=SNAPSHOT_TTL_SECONDS)).timestamp()),
            }
            items.append(
                {"Put": {"TableName": self._table_name, "Item": snapshot_item, "ConditionExpression": not_exists}}
            )
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise RepositoryError(f"falha ao criar job: {exc}") from exc
            return self._resolve_duplicate(key, request_hash), False
        except BotoCoreError as exc:
            raise RepositoryError(f"falha ao criar job: {exc}") from exc
        return record, True

    def _resolve_duplicate(self, idempotency_key: str, request_hash: str) -> JobRecord:
        """The transaction was cancelled: either the key already exists, or there was a transient conflict."""
        for attempt in range(_DUPLICATE_LOOKUP_ATTEMPTS):
            idem = self._get_item(idem_pk(idempotency_key), IDEM_SK)
            if idem is not None:
                if idem["request_hash"] != request_hash:
                    raise IdempotencyConflict()
                existing = self.get_job(str(idem["job_id"]))
                if existing is None:
                    raise RepositoryError("chave de idempotência aponta para job inexistente")
                return existing
            self._sleep(0.05 * (2**attempt))
        raise RepositoryError("transação cancelada sem chave de idempotência correspondente")

    def get_job(self, job_id: str) -> JobRecord | None:
        item = self._get_item(job_pk(job_id), JOB_META_SK)
        return None if item is None else JobRecord.model_validate(_strip_keys(item))

    def mark_enqueue_failed(
        self, job_id: str, idempotency_key: str, now: datetime, *, has_snapshot: bool = False
    ) -> None:
        """Compensation: job -> FAILED, release the key so the client can retry the call, drop the snapshot."""
        error = {"code": "ENQUEUE_FAILED", "message": "falha ao publicar na fila", "retryable": True}
        items: list[dict[str, Any]] = [
            {
                "Update": {
                    "TableName": self._table_name,
                    "Key": {"PK": job_pk(job_id), "SK": JOB_META_SK},
                    "UpdateExpression": "SET #s = :failed, #e = :err, updated_at = :now, #v = #v + :one",
                    "ConditionExpression": "#s = :queued",
                    "ExpressionAttributeNames": {"#s": "status", "#e": "error", "#v": "version"},
                    "ExpressionAttributeValues": {
                        ":failed": "FAILED",
                        ":queued": "QUEUED",
                        ":err": error,
                        ":now": now.isoformat().replace("+00:00", "Z"),
                        ":one": 1,
                    },
                }
            },
            {"Delete": {"TableName": self._table_name, "Key": {"PK": idem_pk(idempotency_key), "SK": IDEM_SK}}},
        ]
        if has_snapshot:
            items.append({"Delete": {"TableName": self._table_name, "Key": snapshot_key(job_id)}})
        try:
            self._client.transact_write_items(TransactItems=items)
        except (ClientError, BotoCoreError) as exc:
            raise RepositoryError(f"falha na compensação do job {job_id}: {exc}") from exc

    # ------------------------------------------------------------------ events
    def put_event(self, event: JobEvent) -> None:
        item: dict[str, Any] = {
            "PK": job_pk(event.job_id),
            "SK": event_sk(event.ts, event.seq),
            **to_dynamo(event.model_dump(mode="json")),
        }
        if self._event_ttl_days is not None:
            item["ttl"] = int((event.ts + timedelta(days=self._event_ttl_days)).timestamp())
        try:
            self._table.put_item(Item=item)
        except (ClientError, BotoCoreError) as exc:
            raise RepositoryError(f"falha ao gravar evento: {exc}") from exc

    def list_events(self, job_id: str, *, after: str | None, limit: int) -> tuple[list[JobEvent], str | None]:
        """Events in chronological order; `after` is the cursor (SK) of the last event already seen."""
        params: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(job_pk(job_id)) & Key("SK").begins_with(EVENT_SK_PREFIX),
            "Limit": limit,
            "ConsistentRead": True,
        }
        if after is not None:
            params["ExclusiveStartKey"] = {"PK": job_pk(job_id), "SK": after}
        try:
            response = self._table.query(**params)
        except (ClientError, BotoCoreError) as exc:
            raise RepositoryError(f"falha ao listar eventos: {exc}") from exc
        items = response.get("Items", [])
        events = [JobEvent.model_validate(_strip_keys(i)) for i in items]
        cursor = str(items[-1]["SK"]) if items else after
        return events, cursor

    # ------------------------------------------------------------------ metrics
    def scan_for_metrics(self, max_items: int) -> tuple[list[str], list[dict[str, Any]], bool]:
        """(status of each job, raw events, truncated?). Paginated scan with an item cap."""
        statuses: list[str] = []
        events: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            # IDEM#<key> also uses SK=META, so the PK must be filtered to exclude them. The SK=SNAPSHOT items
            # (compressed page HTML) match neither branch, so they are neither counted nor transferred.
            "FilterExpression": "(SK = :meta AND begins_with(PK, :job)) OR begins_with(SK, :evt)",
            "ExpressionAttributeValues": {":meta": JOB_META_SK, ":job": "JOB#", ":evt": EVENT_SK_PREFIX},
            "ConsistentRead": True,
        }
        truncated = False
        try:
            while True:
                response = self._table.scan(**params)
                for item in response.get("Items", []):
                    if item["SK"] == JOB_META_SK:
                        statuses.append(str(item["status"]))
                    else:
                        events.append(from_dynamo(item))
                last_key = response.get("LastEvaluatedKey")
                if last_key is None:
                    break
                if len(statuses) + len(events) >= max_items:
                    truncated = True
                    break
                params["ExclusiveStartKey"] = last_key
        except (ClientError, BotoCoreError) as exc:
            raise RepositoryError(f"falha no scan de métricas: {exc}") from exc
        return statuses, events, truncated

    # ------------------------------------------------------------------ internal
    def _get_item(self, pk: str, sk: str) -> dict[str, Any] | None:
        try:
            response = self._table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True)
        except (ClientError, BotoCoreError) as exc:
            raise RepositoryError(f"falha de leitura: {exc}") from exc
        item = response.get("Item")
        return None if item is None else dict(item)


def request_hash(payload: dict[str, Any]) -> str:
    """Canonical hash of the request, ignoring idempotency_key itself.

    A snapshot request adds ``snapshot_sha256`` (sha256 of the DECOMPRESSED html) to the payload: the gzip bytes
    are not deterministic, the HTML is. Requests in the other modes hash exactly as they always did.
    """
    body = {k: v for k, v in payload.items() if k != "idempotency_key"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()
