"""Writing of JobEvent (jobs table, SK=EVT#<ts>#<seq>). Telemetry never brings processing down."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import EventType, JobEvent, event_sk, job_pk
from selfheal_contracts.dynamo import to_dynamo

from worker.aws import DynamoProvider
from worker.logging_utils import get_logger

log = get_logger()

# seq = attempt * 1000 + local counter. Grows across attempts (redeliveries) without querying the database,
# and does not collide with the Lambda events (seq 0 and 1, attempt 0).
ATTEMPT_SEQ_STRIDE = 1000
_UNOWNED_OFFSET = 900  # events outside a lease (e.g. DUPLICATE_IGNORED)


def _scalar(value: Any) -> str | int | float | bool | None:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


class EventWriter:
    def __init__(
        self,
        dynamodb: DynamoProvider,
        table_name: str,
        *,
        event_ttl_days: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dynamodb = dynamodb
        self._table_name = table_name
        self._ttl_days = event_ttl_days
        self._clock = clock

    def emit(
        self, *, job_id: str, trace_id: str, type_: EventType, seq: int, payload: dict[str, Any] | None = None
    ) -> None:
        event = JobEvent(
            job_id=job_id,
            trace_id=trace_id,
            seq=seq,
            type=type_,
            ts=self._clock(),
            payload={k: _scalar(v) for k, v in (payload or {}).items()},
        )
        item: dict[str, Any] = {
            "PK": job_pk(job_id),
            "SK": event_sk(event.ts, event.seq),
            **to_dynamo(event.model_dump(mode="json")),
        }
        if self._ttl_days is not None:
            item["ttl"] = int((event.ts + timedelta(days=self._ttl_days)).timestamp())
        try:
            self._dynamodb().Table(self._table_name).put_item(Item=item)
        except (ClientError, BotoCoreError):
            log.exception("event_write_failed", extra={"event": type_.value})


class JobEventLog:
    """Event emitter for ONE job in ONE attempt, with strictly increasing `seq`."""

    def __init__(self, writer: EventWriter, job_id: str, trace_id: str, attempt: int, *, owned: bool = True) -> None:
        self._writer = writer
        self._job_id = job_id
        self._trace_id = trace_id
        self._next = attempt * ATTEMPT_SEQ_STRIDE + (0 if owned else _UNOWNED_OFFSET)
        self._lock = threading.Lock()

    def emit(self, type_: EventType, **payload: Any) -> None:
        with self._lock:
            seq = self._next
            self._next += 1
        self._writer.emit(job_id=self._job_id, trace_id=self._trace_id, type_=type_, seq=seq, payload=payload)
