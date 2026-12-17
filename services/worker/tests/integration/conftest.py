"""Integration fixtures.

Two modes, chosen by INTEGRATION_MODE:
  * moto (default)  -> SQS/DynamoDB simulated in memory; demo-target starts in a thread (uvicorn). No Docker.
  * localstack      -> real LocalStack SQS/DynamoDB (`make up` + `make tf-local-apply`) and the compose demo-target
                       (DEMO_TARGET_URL, default http://localhost:8080).
In both modes the worker runs in a thread of the test itself, built by `worker.main.build_consumer`
(the same wiring as production), with short backoff so the suite is fast.
"""

import contextlib
import os
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlparse

import boto3
import httpx
import pytest
import uvicorn
from app import create_app
from moto import mock_aws
from selfheal_contracts import JobEvent, JobMessage, new_ulid
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.consumer import Consumer
from worker.llm.base import LLMProvider
from worker.main import build_consumer

from tests.conftest import JOBS, SELECTORS, create_tables
from tests.helpers import get_job_item, list_events, make_job, put_job, seed_selectors

MODE = os.environ.get("INTEGRATION_MODE", "moto")
LOCALSTACK = MODE == "localstack"
TERMINAL = {"SUCCEEDED", "HEALED", "FAILED"}


# ------------------------------------------------------------------ AWS (moto or LocalStack)
@pytest.fixture
def aws() -> Iterator[None]:
    if LOCALSTACK:
        yield
    else:
        with mock_aws():
            yield


@pytest.fixture
def clients(aws: None) -> AwsClients:
    if not LOCALSTACK:
        create_tables(boto3.resource("dynamodb"))
    return AwsClients()


def _drain(sqs: Any, queue: str) -> None:
    """Empties the queue: purge (also clears in-flight messages) and, to be safe, consumes and DELETES whatever remains."""
    with contextlib.suppress(sqs.exceptions.PurgeQueueInProgress):  # purge < 60 s ago: the loop covers the visible ones
        sqs.purge_queue(QueueUrl=queue)
    while messages := sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=0).get("Messages"):
        for message in messages:
            sqs.delete_message(QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])


@pytest.fixture
def queues(clients: AwsClients) -> tuple[str, str]:
    if not LOCALSTACK:
        import json

        sqs = clients.sqs
        dlq = sqs.create_queue(QueueName="selfheal-jobs-dlq")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        main = sqs.create_queue(
            QueueName="selfheal-jobs",
            Attributes={
                "VisibilityTimeout": "10",
                "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": "3"}),
            },
        )["QueueUrl"]
        return main, dlq
    sqs = clients.sqs
    main = sqs.get_queue_url(QueueName=os.environ.get("QUEUE_NAME", "selfheal-jobs"))["QueueUrl"]
    dlq = sqs.get_queue_url(QueueName=os.environ.get("DLQ_NAME", "selfheal-jobs-dlq"))["QueueUrl"]
    for queue in (main, dlq):  # clean state: leftovers from previous runs
        _drain(sqs, queue)
    return main, dlq


@pytest.fixture
def settings(queues: tuple[str, str]) -> Settings:
    return Settings(
        jobs_table=os.environ.get("JOBS_TABLE", JOBS),
        selectors_table=os.environ.get("SELECTORS_TABLE", SELECTORS),
        queue_url=queues[0],
        dlq_url=queues[1],
        max_receive_count=3,
        max_concurrency=3,
        wait_time_seconds=1,
        visibility_timeout_seconds=10,
        lease_seconds=10,
        backoff_base_seconds=1.0,
        backoff_cap_seconds=2.0,
        fetch_retries=0,
        confirm_delay_seconds=0.0,
        selector_cache_ttl_seconds=30.0,
        shutdown_timeout_seconds=10.0,
    )


# ------------------------------------------------------------------ demo-target
class _ThreadedServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # do not steal pytest's handlers
        pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def demo_url() -> Iterator[str]:
    if LOCALSTACK:
        url = os.environ.get("DEMO_TARGET_URL", "http://localhost:8080").rstrip("/")
        try:
            httpx.get(f"{url}/healthz", timeout=3).raise_for_status()
        except httpx.HTTPError as exc:
            pytest.exit(f"demo-target indisponível em {url}: rode `make up` ({exc})", returncode=2)
        yield url
        return
    port = _free_port()
    server = _ThreadedServer(uvicorn.Config(create_app("v1"), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "demo-target não subiu"
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@dataclass
class DemoTarget:
    url: str

    @property
    def domain(self) -> str:
        return urlparse(self.url).hostname or ""

    def _post(self, path: str, body: dict[str, Any] | None = None) -> None:
        httpx.post(f"{self.url}{path}", json=body, timeout=5).raise_for_status()

    def reset(self) -> None:
        self._post("/admin/reset")

    def set_layout(self, version: str) -> None:
        self._post("/admin/layout", {"version": version})

    def set_chaos(self, every_n: int) -> None:
        self._post("/admin/chaos", {"enabled": True, "every_n": every_n})

    def touch(self, product_id: int = 1) -> int:
        """Makes a request (advances the chaos counter) and returns the status."""
        return httpx.get(f"{self.url}/product/{product_id}", timeout=5).status_code


@pytest.fixture
def demo(demo_url: str) -> Iterator[DemoTarget]:
    target = DemoTarget(demo_url)
    target.reset()
    yield target
    target.reset()


# ------------------------------------------------------------------ full pipeline
class Pipeline:
    def __init__(self, clients: AwsClients, settings: Settings, demo: DemoTarget, consumer: Consumer) -> None:
        self.clients, self.settings, self.demo, self.consumer = clients, settings, demo, consumer

    def submit(self, *, path: str = "/product/1", **job_kwargs: Any) -> str:
        """Does what the ingest Lambda does: writes the QUEUED job and publishes the JobMessage."""
        record = make_job(url=f"{self.demo.url}{path}", domain=self.demo.domain, **job_kwargs)
        put_job(self.clients.dynamodb(), self.settings.jobs_table, record)
        self.publish(record.job_id, record.trace_id)
        return record.job_id

    def publish(self, job_id: str, trace_id: str = "ab" * 16) -> None:
        message = JobMessage.model_validate(
            {"job_id": job_id, "trace_id": trace_id, "enqueued_at": "2026-12-01T12:00:00Z", "attempt_hint": 0}
        )
        self.clients.sqs.send_message(QueueUrl=self.settings.queue_url, MessageBody=message.model_dump_json())

    def job(self, job_id: str) -> dict[str, Any]:
        return get_job_item(self.clients.dynamodb(), self.settings.jobs_table, job_id)

    def events(self, job_id: str) -> list[JobEvent]:
        return list_events(self.clients.dynamodb(), self.settings.jobs_table, job_id)

    def event_types(self, job_id: str) -> list[str]:
        return [e.type.value for e in self.events(job_id)]

    def wait_for(self, job_id: str, statuses: set[str] = TERMINAL, timeout: float = 45.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.job(job_id)
            if job["status"] in statuses:
                if job["status"] in TERMINAL:
                    # the state is written before the final event (an unpersisted outcome is never recorded)
                    self.wait_for_any_event(job_id, {"JOB_SUCCEEDED", "JOB_FAILED"})
                return job
            time.sleep(0.1)
        raise AssertionError(
            f"timeout aguardando {statuses}; job={self.job(job_id)} eventos={self.event_types(job_id)}"
        )

    def wait_for_any_event(self, job_id: str, event_types: set[str], timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if event_types & set(self.event_types(job_id)):
                return
            time.sleep(0.05)
        raise AssertionError(f"nenhum de {event_types} em {self.event_types(job_id)}")

    def wait_for_event(self, job_id: str, event_type: str, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if event_type in self.event_types(job_id):
                return
            time.sleep(0.1)
        raise AssertionError(f"evento {event_type} não apareceu; eventos={self.event_types(job_id)}")

    def dlq_messages_for(self, job_id: str, timeout: float = 30.0) -> list[dict[str, Any]]:
        """Reads the DLQ until it finds messages for the job (other messages are returned to the queue)."""
        found: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not found:
            response = self.clients.sqs.receive_message(
                QueueUrl=self.settings.dlq_url or "", MaxNumberOfMessages=10, WaitTimeSeconds=1,
                MessageAttributeNames=["All"],
            )  # fmt: skip
            found = [m for m in response.get("Messages", []) if job_id in m["Body"]]
        return found

    def queue_depth(self) -> int:
        attrs = self.clients.sqs.get_queue_attributes(
            QueueUrl=self.settings.queue_url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        )["Attributes"]
        return int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])

    def wait_queue_empty(self, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.queue_depth() == 0:
                return True
            time.sleep(0.2)
        return False


def _purge_selectors(clients: AwsClients, table_name: str, domain: str) -> None:
    from boto3.dynamodb.conditions import Key

    table = clients.dynamodb().Table(table_name)
    pk = f"SEL#{domain}#product_detail"
    items = table.query(KeyConditionExpression=Key("PK").eq(pk), ConsistentRead=True)["Items"]
    with table.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})


@pytest.fixture
def llm_provider(request: pytest.FixtureRequest) -> LLMProvider | None:
    """Without parametrization the worker runs without healing (Sprint 2). Use `indirect=True` to inject a provider."""
    return getattr(request, "param", None)


@pytest.fixture
def pipeline(
    clients: AwsClients, settings: Settings, demo: DemoTarget, llm_provider: LLMProvider | None
) -> Iterator[Pipeline]:
    _purge_selectors(clients, settings.selectors_table, demo.domain)  # LocalStack is persistent across runs
    seed_selectors(SelectorCache(clients.dynamodb, settings.selectors_table, ttl_seconds=0), domain=demo.domain)
    env = {"BROWSER_NO_SANDBOX": "1"}
    consumer = build_consumer(replace(settings), env, provider=llm_provider)
    thread = threading.Thread(target=consumer.run, name="worker-under-test", daemon=True)
    thread.start()
    yield Pipeline(clients, settings, demo, consumer)
    consumer.stop()
    thread.join(timeout=settings.shutdown_timeout_seconds + 5)
    assert not thread.is_alive(), "worker não encerrou no shutdown"


@pytest.fixture
def unique_id() -> str:
    return new_ulid()
