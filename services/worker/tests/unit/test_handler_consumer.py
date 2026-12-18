import json
import threading
import time
from typing import Any

import pytest
from botocore.exceptions import ClientError
from worker.aws import AwsClients
from worker.config import Settings
from worker.consumer import Consumer
from worker.handler import MessageHandler
from worker.processor import Action, MessageOutcome

JOB_BODY = json.dumps(
    {
        "schema_version": "1.0",
        "job_id": "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B",
        "trace_id": "ab" * 16,
        "enqueued_at": "2026-12-01T12:00:00Z",
        "attempt_hint": 0,
    }
)


class FakeProcessor:
    def __init__(self, outcome: MessageOutcome | Exception) -> None:
        self.outcome = outcome
        self.seen: list[tuple[str, int]] = []
        self.extend_calls = 0

    def process(self, message: Any, receive_count: int, extend: Any) -> MessageOutcome:
        self.seen.append((message.job_id, receive_count))
        extend()
        self.extend_calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def send(clients: AwsClients, queue: str, body: str = JOB_BODY) -> None:
    clients.sqs.send_message(QueueUrl=queue, MessageBody=body)


def receive(clients: AwsClients, queue: str, wait: int = 0) -> list[dict[str, Any]]:
    response = clients.sqs.receive_message(
        QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=wait, AttributeNames=["ApproximateReceiveCount"],
        MessageAttributeNames=["All"],
    )  # fmt: skip
    return list(response.get("Messages", []))


def count(clients: AwsClients, queue: str) -> int:
    attrs = clients.sqs.get_queue_attributes(
        QueueUrl=queue, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
    )["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])


def make_handler(
    clients: AwsClients, settings: Settings, outcome: MessageOutcome | Exception
) -> tuple[MessageHandler, FakeProcessor]:
    processor = FakeProcessor(outcome)
    return MessageHandler(settings, clients.sqs, processor), processor


# ------------------------------------------------------------------ handler
def test_ack_deletes_message(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    handler, processor = make_handler(clients, settings, MessageOutcome(Action.ACK))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)
    assert processor.seen == [("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", 1)] and processor.extend_calls == 1
    assert count(clients, queues[0]) == 0


def test_retry_sets_visibility_and_keeps_message(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.RETRY, delay_s=1))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)
    assert count(clients, queues[0]) == 1 and receive(clients, queues[0]) == []  # invisible for ~1 s
    time.sleep(1.2)
    [again] = receive(clients, queues[0])
    assert again["Attributes"]["ApproximateReceiveCount"] == "2"


def test_abandon_does_nothing(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.ABANDON))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)
    assert count(clients, queues[0]) == 1 and count(clients, queues[1]) == 0


@pytest.mark.parametrize("body", ["não é json", "{}", json.dumps({"job_id": "curto"}), ""])
def test_poison_message_goes_to_dlq_without_retry(
    clients: AwsClients, settings: Settings, queues: tuple[str, str], body: str
) -> None:
    handler, processor = make_handler(clients, settings, MessageOutcome(Action.ACK))
    send(clients, queues[0], body or " ")
    [message] = receive(clients, queues[0])
    message["Body"] = body
    handler.handle(message)
    assert processor.seen == [] and count(clients, queues[0]) == 0
    [dead] = receive(clients, queues[1])
    assert dead["MessageAttributes"]["poison_reason"]["StringValue"] == "INVALID_MESSAGE"


def test_processor_poison_outcome_goes_to_dlq(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.POISON, reason="JOB_NOT_FOUND"))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)
    [dead] = receive(clients, queues[1])
    assert (
        dead["MessageAttributes"]["poison_reason"]["StringValue"] == "JOB_NOT_FOUND" and count(clients, queues[0]) == 0
    )


def test_poison_without_dlq_configured_just_deletes(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    from dataclasses import replace

    handler, _ = make_handler(clients, replace(settings, dlq_url=None), MessageOutcome(Action.ACK))
    send(clients, queues[0], "lixo")
    [message] = receive(clients, queues[0])
    handler.handle(message)
    assert count(clients, queues[0]) == 0 and count(clients, queues[1]) == 0


def test_processor_crash_is_retried_with_backoff(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    handler, _ = make_handler(clients, settings, RuntimeError("bug"))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)  # does not propagate
    assert count(clients, queues[0]) == 1 and receive(clients, queues[0]) == []


def test_dead_letter_action_makes_next_receive_redrive_to_dlq(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.DEAD_LETTER))
    send(clients, queues[0])
    for _ in range(3):
        [message] = receive(clients, queues[0])
        handler.handle(message)
    assert receive(clients, queues[0]) == []  # 4th receive triggers the redrive
    [dead] = receive(clients, queues[1])
    assert json.loads(dead["Body"])["job_id"] == "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B"


def test_apply_failure_is_swallowed(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.ACK))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    message["ReceiptHandle"] = "inválido"
    handler.handle(message)  # delete fails; only logs


# ------------------------------------------------------------------ consumer
class Recorder:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.handled: list[str] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def handle(self, message: dict[str, Any]) -> None:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(self.delay)
        with self._lock:
            self.active -= 1
            self.handled.append(message["MessageId"])


def test_poll_once_dispatches_and_wait_idle(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    recorder = Recorder()
    consumer = Consumer(settings, clients.sqs, recorder)
    for _ in range(3):
        send(clients, queues[0])
    assert consumer.poll_once() == 3
    assert consumer.wait_idle(5) and len(recorder.handled) == 3
    consumer.stop()
    assert consumer.stopping


def test_concurrency_is_bounded(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    from dataclasses import replace

    recorder = Recorder(delay=0.25)
    consumer = Consumer(replace(settings, max_concurrency=2, wait_time_seconds=0), clients.sqs, recorder)
    for _ in range(6):
        send(clients, queues[0])
    thread = threading.Thread(target=consumer.run)
    thread.start()
    deadline = time.monotonic() + 10
    while len(recorder.handled) < 6 and time.monotonic() < deadline:
        time.sleep(0.05)
    consumer.stop()
    thread.join(10)
    assert len(recorder.handled) == 6 and recorder.max_active == 2


def test_poll_once_returns_zero_when_no_free_slot(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    from dataclasses import replace

    gate = threading.Event()

    class Blocking:
        def handle(self, message: dict[str, Any]) -> None:
            gate.wait(5)

    consumer = Consumer(replace(settings, max_concurrency=1, wait_time_seconds=0), clients.sqs, Blocking())
    send(clients, queues[0])
    send(clients, queues[0])
    assert consumer.poll_once() == 1 and consumer.inflight == 1
    assert consumer.poll_once() == 0  # no free slot: does not receive (avoids blowing the visibility timeout)
    gate.set()
    assert consumer.wait_idle(5)


def test_graceful_shutdown_waits_for_inflight_job(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    from dataclasses import replace

    recorder = Recorder(delay=1.0)
    # a single slot: the recorder never deletes the message, so with free slots a redelivery could be picked up
    # again before stop() (seen in CI with a newer moto), turning one in-flight job into several
    consumer = Consumer(replace(settings, wait_time_seconds=0, max_concurrency=1), clients.sqs, recorder)
    send(clients, queues[0])
    thread = threading.Thread(target=consumer.run)
    thread.start()
    while consumer.inflight == 0:
        time.sleep(0.02)
    consumer.stop()  # equivalent to SIGTERM
    thread.join(10)
    assert not thread.is_alive() and len(recorder.handled) == 1  # the in-flight job finished before exiting


def test_shutdown_timeout_abandons_stuck_job(clients: AwsClients, settings: Settings, queues: tuple[str, str]) -> None:
    from dataclasses import replace

    recorder = Recorder(delay=3.0)
    consumer = Consumer(replace(settings, wait_time_seconds=0, shutdown_timeout_seconds=0.3), clients.sqs, recorder)
    send(clients, queues[0])
    thread = threading.Thread(target=consumer.run)
    thread.start()
    while consumer.inflight == 0:
        time.sleep(0.02)
    consumer.stop()
    started = time.monotonic()
    thread.join(10)
    assert time.monotonic() - started < 2.5  # did not wait for the job's 3 s


def test_receive_errors_do_not_kill_the_loop(settings: Settings) -> None:
    class BrokenSqs:
        calls = 0

        def receive_message(self, **_: Any) -> Any:
            BrokenSqs.calls += 1
            raise ClientError(
                {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "x"}}, "ReceiveMessage"
            )

    consumer = Consumer(settings, BrokenSqs(), Recorder())
    consumer.stop()  # the post-error pause returns immediately
    assert consumer.poll_once() == 0 and BrokenSqs.calls == 1


def test_handler_exception_does_not_stop_consumer(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    class Crashing:
        def handle(self, message: dict[str, Any]) -> None:
            raise RuntimeError("boom")

    consumer = Consumer(settings, clients.sqs, Crashing())
    send(clients, queues[0])
    assert consumer.poll_once() == 1 and consumer.wait_idle(5)
    assert count(clients, queues[0]) == 1  # no delete: will be redelivered


def test_dlq_action_copies_message_to_dlq_and_deletes_it(
    clients: AwsClients, settings: Settings, queues: tuple[str, str]
) -> None:
    """HEAL_EXHAUSTED: the job is already FAILED; the message is copied to the DLQ (replay/inspection) and leaves the main queue."""
    handler, _ = make_handler(clients, settings, MessageOutcome(Action.DLQ, reason="HEAL_EXHAUSTED"))
    send(clients, queues[0])
    [message] = receive(clients, queues[0])
    handler.handle(message)
    assert count(clients, queues[0]) == 0
    [dead] = receive(clients, queues[1])
    assert dead["MessageAttributes"]["poison_reason"]["StringValue"] == "HEAL_EXHAUSTED"
    assert dead["Body"] == JOB_BODY
