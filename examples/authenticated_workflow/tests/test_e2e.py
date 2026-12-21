"""End to end, in process: real Chromium + demo-target + the real ingest code + the real worker on moto (replay LLM).

The client talks to the ingest service through an in-process transport; the worker consumes the SQS queue in a thread,
exactly as built for production (``worker.main.build_consumer``). Nothing leaves localhost.

Run with: pytest -m browser --no-cov
"""

import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import boto3
import httpx
import pytest
import run
import uvicorn
from app import create_app
from moto import mock_aws
from selfheal_client import SelfHealClient
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.llm.base import LLMUsage, T
from worker.llm.replay import ReplayProvider
from worker.main import build_consumer

from tests.ingest_loader import load_ingest

pytestmark = pytest.mark.browser

JOBS, SELECTORS, KEY = "selfheal-jobs", "selfheal-selectors", "e2e-api-key-0123456789"


class CountingReplay(ReplayProvider):
    """The recorded answers, plus a count of how many times the "LLM" was asked."""

    def __init__(self) -> None:
        self.calls = 0

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        self.calls += 1
        return super().generate_structured(prompt, schema, system=system)


class _Server(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # do not steal pytest's handlers
        pass


@pytest.fixture(autouse=True)
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SECURITY_TOKEN", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)


@pytest.fixture(scope="module")
def demo_url() -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    server = _Server(uvicorn.Config(create_app("v1"), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "demo-target did not start"
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


class Stack:
    """moto tables and queues, the ingest service, the worker thread and the HTTP bridge the client uses."""

    def __init__(self) -> None:
        self.replay = CountingReplay()
        clients = AwsClients()
        dynamodb = boto3.resource("dynamodb")
        for name in (JOBS, SELECTORS):
            dynamodb.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                AttributeDefinitions=[
                    {"AttributeName": "PK", "AttributeType": "S"},
                    {"AttributeName": "SK", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        dlq = clients.sqs.create_queue(QueueName="selfheal-jobs-dlq")["QueueUrl"]
        arn = clients.sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        queue = clients.sqs.create_queue(
            QueueName="selfheal-jobs",
            Attributes={
                "VisibilityTimeout": "30",
                "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": "3"}),
            },
        )["QueueUrl"]
        self.clients = clients
        self.settings = Settings(
            jobs_table=JOBS,
            selectors_table=SELECTORS,
            queue_url=queue,
            dlq_url=dlq,
            wait_time_seconds=1,
            visibility_timeout_seconds=30,
            lease_seconds=30,
            backoff_base_seconds=1.0,
            backoff_cap_seconds=2.0,
            fetch_retries=0,
            confirm_delay_seconds=0.0,
            heal_poll_seconds=0.1,
            shutdown_timeout_seconds=10.0,
        )
        ingest = load_ingest()
        self._request = ingest["http"].ApiRequest
        self._service = ingest["routes"].IngestService(
            ingest["routes"].Dependencies(
                settings=ingest["config"].Settings(jobs_table=JOBS, queue_url=queue, api_key=KEY),
                repo=ingest["repo"].JobRepository(clients.dynamodb(), JOBS),
                publisher=ingest["publisher"].SqsJobPublisher(clients.sqs, queue),
                api_key=ingest["auth"].static_key(KEY),
            )
        )
        self.consumer = build_consumer(self.settings, {"BROWSER_NO_SANDBOX": "1"}, provider=self.replay)
        self._thread = threading.Thread(target=self.consumer.run, name="worker-under-test", daemon=True)
        self._thread.start()

    def bridge(self, request: httpx.Request) -> httpx.Response:
        """What the Function URL does: an HTTP request in, the ingest service's answer out."""
        api_request = self._request(
            request.method, request.url.path, dict(request.headers), dict(request.url.params), request.content
        )
        response = self._service.handle(api_request)
        return httpx.Response(response.status, json=response.body)

    def client(self) -> SelfHealClient:
        http = httpx.Client(transport=httpx.MockTransport(self.bridge))
        return SelfHealClient("http://ingest.local", KEY, http_client=http, poll_interval_s=0.2)

    def stored_selector(self, domain: str, field: str) -> str | None:
        cache = SelectorCache(self.clients.dynamodb, SELECTORS, ttl_seconds=0)
        record = cache.latest(domain, run.PAGE_TYPE, field)
        return record.selector if record else None

    def stop(self) -> None:
        self.consumer.stop()
        self._thread.join(timeout=15)
        assert not self._thread.is_alive(), "the worker did not stop"


@pytest.fixture
def stack() -> Iterator[Stack]:
    with mock_aws():
        built = Stack()
        yield built
        built.stop()


def run_once(stack: Stack, demo_url: str) -> tuple[list[str], list[str]]:
    """One full run of the example; returns (failed expectations, printed lines)."""
    lines: list[str] = []
    admin = run.DemoAdmin(demo_url)
    cfg = run.Config("http://ingest.local", KEY, demo_url, False, 60.0)
    try:
        with stack.client() as client, run.browser_session(False) as (page, cookie):
            failures = run.Workflow(cfg, admin, client, page, cookie, lines.append).run()
    finally:
        admin.close()
    return failures, lines


def test_login_layout_change_heal_and_continue_in_the_same_session(stack: Stack, demo_url: str) -> None:
    admin = run.DemoAdmin(demo_url)
    httpx.post(f"{demo_url}/admin/reset", timeout=5)

    failures, lines = run_once(stack, demo_url)

    text = "\n".join(lines)
    assert failures == [], text
    assert admin.logins() == 1  # the demo-target counted one login for the whole run, healing included
    assert admin.layout() == "v1"  # restored
    assert text.count("YES  (LLM proposed a new selector)") == 2
    assert "R$ 1.234,56" in text and "R$ 245,50" in text
    assert stack.replay.calls == 2
    assert stack.stored_selector("127.0.0.1", "balance") == ".cards .card:nth-child(2) .amt"
    assert stack.stored_selector("127.0.0.1", "second_installment") == ".inst li:nth-child(2) .amt"

    # second run: the shared store already holds the v2 selectors, so the heal calls need no LLM
    failures, lines = run_once(stack, demo_url)
    text = "\n".join(lines)
    assert failures == [], text
    assert text.count("shared store, no LLM call") == 2 and "YES" not in text
    assert stack.replay.calls == 2
    assert admin.logins() == 2  # one more login: a new browser, the previous session was never reused
    admin.close()


def test_the_example_leaves_no_secret_or_page_content_in_the_stack(stack: Stack, demo_url: str) -> None:
    httpx.post(f"{demo_url}/admin/reset", timeout=5)
    run_once(stack, demo_url)
    table: Any = stack.clients.dynamodb().Table(JOBS)
    items = table.scan(ConsistentRead=True)["Items"]
    dump = json.dumps(items, default=str)
    assert "demo1234" not in dump and "snapshot" not in {i["SK"] for i in items}  # snapshots are deleted at the end
