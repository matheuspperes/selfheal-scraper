"""Job state machine in DynamoDB.

QUEUED -> RUNNING -> SUCCEEDED | HEALED | FAILED, always with a conditional UpdateItem:

* ``version`` (optimistic locking) protects acquisition and completion against races;
* ``attempts`` is the *fencing token*: only the owner of the current attempt can extend the lease or complete;
* ``lease_expires_at`` allows taking over a RUNNING job whose worker died.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import JobError, JobRecord, JobResult, JobStatus, format_ts, job_pk
from selfheal_contracts.dynamo import from_dynamo, to_dynamo
from selfheal_contracts.keys import JOB_META_SK

from worker.aws import DynamoProvider
from worker.errors import InvalidTransitionError, LeaseLostError, TransientError

TERMINAL: Final = frozenset({JobStatus.SUCCEEDED, JobStatus.HEALED, JobStatus.FAILED})
_ALLOWED: Final[dict[JobStatus, frozenset[JobStatus]]] = {
    JobStatus.QUEUED: frozenset({JobStatus.RUNNING}),
    # RUNNING -> RUNNING = re-acquisition of a lease expired by another worker
    JobStatus.RUNNING: frozenset({JobStatus.RUNNING, JobStatus.SUCCEEDED, JobStatus.HEALED, JobStatus.FAILED}),
}
_ACQUIRE_ATTEMPTS = 5
_CONFLICT = "ConditionalCheckFailedException"


def assert_transition(source: JobStatus, target: JobStatus) -> None:
    if target not in _ALLOWED.get(source, frozenset()):
        raise InvalidTransitionError(f"transição inválida: {source.value} -> {target.value}")


class AcquireKind(StrEnum):
    ACQUIRED = "ACQUIRED"  # QUEUED -> RUNNING
    REACQUIRED = "REACQUIRED"  # lease expired from another worker
    TERMINAL = "TERMINAL"  # job already finished: duplicate message
    HELD = "HELD"  # another worker still owns the lease
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class AcquireResult:
    kind: AcquireKind
    job: JobRecord | None = None
    lease_remaining_s: float = 0.0


def _is_conflict(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) == _CONFLICT


def _to_record(item: dict[str, Any]) -> JobRecord:
    data = {k: v for k, v in from_dynamo(item).items() if k not in ("PK", "SK", "ttl")}
    return JobRecord.model_validate(data)


class JobStateRepository:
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

    @staticmethod
    def _key(job_id: str) -> dict[str, str]:
        return {"PK": job_pk(job_id), "SK": JOB_META_SK}

    # ------------------------------------------------------------------ read
    def get_job(self, job_id: str) -> JobRecord | None:
        try:
            item = self._table().get_item(Key=self._key(job_id), ConsistentRead=True).get("Item")
        except (ClientError, BotoCoreError) as exc:
            raise TransientError(f"falha ao ler job: {exc}", code="DYNAMODB_ERROR") from exc
        return None if item is None else _to_record(dict(item))

    # ------------------------------------------------------------------ acquisition
    def acquire(self, job_id: str, lease_seconds: int) -> AcquireResult:
        for _ in range(_ACQUIRE_ATTEMPTS):
            job = self.get_job(job_id)
            if job is None:
                return AcquireResult(AcquireKind.NOT_FOUND)
            if job.status in TERMINAL:
                return AcquireResult(AcquireKind.TERMINAL, job)

            now = self._clock()
            if job.status is JobStatus.RUNNING and job.lease_expires_at is not None and job.lease_expires_at > now:
                return AcquireResult(
                    AcquireKind.HELD, job, lease_remaining_s=(job.lease_expires_at - now).total_seconds()
                )

            assert_transition(job.status, JobStatus.RUNNING)
            values: dict[str, Any] = {
                ":from": job.status.value,
                ":running": JobStatus.RUNNING.value,
                ":v": job.version,
                ":nv": job.version + 1,
                ":zero": 0,
                ":one": 1,
                ":lease": format_ts(now + timedelta(seconds=lease_seconds)),
                ":now": format_ts(now),
            }
            condition = "#s = :from AND version = :v"
            if job.status is JobStatus.RUNNING:  # re-acquisition: fencing by the attempt that expired
                condition += " AND attempts = :att"
                values[":att"] = job.attempts
            try:
                response = self._table().update_item(
                    Key=self._key(job_id),
                    UpdateExpression=(
                        "SET #s = :running, attempts = if_not_exists(attempts, :zero) + :one, "
                        "version = :nv, lease_expires_at = :lease, updated_at = :now"
                    ),
                    ConditionExpression=condition,
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues=values,
                    ReturnValues="ALL_NEW",
                )
            except ClientError as exc:
                if _is_conflict(exc):
                    continue  # lost the race: re-read and re-evaluate
                raise TransientError(f"falha ao adquirir job: {exc}", code="DYNAMODB_ERROR") from exc
            except BotoCoreError as exc:
                raise TransientError(f"falha ao adquirir job: {exc}", code="DYNAMODB_ERROR") from exc
            kind = AcquireKind.ACQUIRED if job.status is JobStatus.QUEUED else AcquireKind.REACQUIRED
            return AcquireResult(kind, _to_record(dict(response["Attributes"])))
        raise TransientError("contenção ao adquirir o job; tente novamente", code="ACQUIRE_CONTENTION")

    # ------------------------------------------------------------------ lease
    def _guarded_update(self, job_id: str, attempts: int, expression: str, values: dict[str, Any]) -> None:
        try:
            self._table().update_item(
                Key=self._key(job_id),
                UpdateExpression=expression,
                ConditionExpression="#s = :running AND attempts = :att",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":running": JobStatus.RUNNING.value, ":att": attempts, **values},
            )
        except ClientError as exc:
            if _is_conflict(exc):
                raise LeaseLostError(f"lease do job {job_id} (tentativa {attempts}) foi perdido") from exc
            raise TransientError(f"falha ao atualizar lease: {exc}", code="DYNAMODB_ERROR") from exc
        except BotoCoreError as exc:
            raise TransientError(f"falha ao atualizar lease: {exc}", code="DYNAMODB_ERROR") from exc

    def extend_lease(self, job_id: str, attempts: int, lease_seconds: int) -> None:
        until = format_ts(self._clock() + timedelta(seconds=lease_seconds))
        self._guarded_update(job_id, attempts, "SET lease_expires_at = :lease", {":lease": until})

    def release(self, job_id: str, attempts: int) -> None:
        """Expires the lease now, so the SQS redelivery can take over the job immediately."""
        self._guarded_update(job_id, attempts, "SET lease_expires_at = :lease", {":lease": format_ts(self._clock())})

    # ------------------------------------------------------------------ completion
    def complete(
        self, job: JobRecord, status: JobStatus, *, result: JobResult | None = None, error: JobError | None = None
    ) -> None:
        assert_transition(JobStatus.RUNNING, status)
        if status is JobStatus.FAILED and error is None:
            raise ValueError("FAILED exige error")
        if status is not JobStatus.FAILED and result is None:
            raise ValueError(f"{status.value} exige result")
        values: dict[str, Any] = {
            ":running": JobStatus.RUNNING.value,
            ":att": job.attempts,
            ":v": job.version,
            ":nv": job.version + 1,
            ":st": status.value,
            ":result": to_dynamo(result.model_dump(mode="json")) if result else None,
            ":error": to_dynamo(error.model_dump(mode="json")) if error else None,
            ":now": format_ts(self._clock()),
        }
        try:
            self._table().update_item(
                Key=self._key(job.job_id),
                UpdateExpression=(
                    "SET #s = :st, #r = :result, #e = :error, version = :nv, updated_at = :now REMOVE lease_expires_at"
                ),
                ConditionExpression="#s = :running AND attempts = :att AND version = :v",
                ExpressionAttributeNames={"#s": "status", "#r": "result", "#e": "error"},
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if _is_conflict(exc):
                raise LeaseLostError(f"job {job.job_id} mudou durante o processamento (lease perdido)") from exc
            raise TransientError(f"falha ao concluir job: {exc}", code="DYNAMODB_ERROR") from exc
        except BotoCoreError as exc:
            raise TransientError(f"falha ao concluir job: {exc}", code="DYNAMODB_ERROR") from exc
