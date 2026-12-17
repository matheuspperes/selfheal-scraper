"""Handling of ONE SQS message: validates the contract, calls the processor and applies the outcome (ack/retry/DLQ)."""

from collections.abc import Callable
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError
from selfheal_contracts import JobMessage

from worker.backoff import compute_backoff_seconds
from worker.config import Settings
from worker.logging_utils import get_logger
from worker.processor import Action, MessageOutcome

log = get_logger()


class MessageProcessor(Protocol):
    def process(
        self, message: JobMessage, receive_count: int, extend_visibility: Callable[[], None]
    ) -> MessageOutcome: ...


class MessageHandler:
    def __init__(self, settings: Settings, sqs: Any, processor: MessageProcessor) -> None:
        self._s = settings
        self._sqs = sqs
        self._processor = processor

    def handle(self, message: dict[str, Any]) -> None:
        receipt: str = message["ReceiptHandle"]
        receive_count = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        try:
            job_message = JobMessage.model_validate_json(message.get("Body", ""))
        except ValidationError as exc:
            self._poison(message, "INVALID_MESSAGE", str(exc)[:500])
            return

        def extend_visibility() -> None:
            self._sqs.change_message_visibility(
                QueueUrl=self._s.queue_url,
                ReceiptHandle=receipt,
                VisibilityTimeout=self._s.visibility_timeout_seconds,
            )

        try:
            outcome = self._processor.process(job_message, receive_count, extend_visibility)
        except Exception:
            # The processor handles its own errors; this is the safety net against bugs.
            log.exception("processor_crashed", extra={"job_id": job_message.job_id})
            outcome = MessageOutcome(
                Action.RETRY,
                delay_s=compute_backoff_seconds(
                    receive_count, base=self._s.backoff_base_seconds, cap=self._s.backoff_cap_seconds
                ),
                reason="PROCESSOR_CRASH",
            )
        try:
            self._apply(message, outcome)
        except (ClientError, BotoCoreError):
            # E.g. delete failed. The message reappears as DUPLICATE_IGNORED (the final state is already saved).
            log.exception("apply_outcome_failed", extra={"action": outcome.action.value})

    def _apply(self, message: dict[str, Any], outcome: MessageOutcome) -> None:
        receipt: str = message["ReceiptHandle"]
        if outcome.action is Action.ACK:
            self._sqs.delete_message(QueueUrl=self._s.queue_url, ReceiptHandle=receipt)
        elif outcome.action is Action.RETRY:
            self._sqs.change_message_visibility(
                QueueUrl=self._s.queue_url, ReceiptHandle=receipt, VisibilityTimeout=outcome.delay_s
            )
        elif outcome.action is Action.DEAD_LETTER:
            # visibility 0: the next receive triggers the redrive to the DLQ (without waiting for the timeout)
            self._sqs.change_message_visibility(QueueUrl=self._s.queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)
        elif outcome.action is Action.POISON:
            self._poison(message, outcome.reason or "POISON", "")
        elif outcome.action is Action.DLQ:
            # final state (FAILED) already persisted: copies the message to the DLQ (inspection/replay), dequeues it
            self._poison(message, outcome.reason or "DLQ", "estado final persistido", event="dead_lettered")
        # ABANDON: does nothing; another worker is the owner

    def _poison(self, message: dict[str, Any], reason: str, detail: str, *, event: str = "poison_message") -> None:
        """Message that will never succeed: goes straight to the DLQ (if configured) and leaves the main queue."""
        log.error(event, extra={"reason": reason, "detail": detail, "body": str(message.get("Body"))[:500]})
        try:
            if self._s.dlq_url:
                self._sqs.send_message(
                    QueueUrl=self._s.dlq_url,
                    MessageBody=message.get("Body", ""),
                    MessageAttributes={
                        "poison_reason": {"DataType": "String", "StringValue": reason},
                        "poison_detail": {"DataType": "String", "StringValue": detail[:200] or reason},
                    },
                )
            self._sqs.delete_message(QueueUrl=self._s.queue_url, ReceiptHandle=message["ReceiptHandle"])
        except (ClientError, BotoCoreError):
            log.exception("poison_handling_failed")  # no delete: SQS redelivers and eventually a normal redrive happens
