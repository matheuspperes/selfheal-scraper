from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.observability.events import EventWriter
from worker.repo.state import JobStateRepository

JOBS = "selfheal-jobs"
SELECTORS = "selfheal-selectors"


@pytest.fixture(autouse=True)
def aws_env(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    import os

    if os.environ.get("INTEGRATION_MODE") == "localstack" and request.node.get_closest_marker("integration"):
        return  # uses AWS_ENDPOINT_URL and credentials from the environment
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SECURITY_TOKEN", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)


@pytest.fixture
def aws() -> Iterator[None]:
    with mock_aws():
        yield


def create_tables(dynamodb: Any, jobs: str = JOBS, selectors: str = SELECTORS) -> None:
    for name in (jobs, selectors):
        dynamodb.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture
def clients(aws: None) -> AwsClients:
    created = AwsClients()
    create_tables(boto3.resource("dynamodb"))
    return created


@pytest.fixture
def queues(clients: AwsClients) -> tuple[str, str]:
    import json

    sqs = clients.sqs
    dlq = sqs.create_queue(QueueName="selfheal-jobs-dlq")["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    main = sqs.create_queue(
        QueueName="selfheal-jobs",
        Attributes={
            "VisibilityTimeout": "5",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"}),
        },
    )["QueueUrl"]
    return main, dlq


@pytest.fixture
def settings(queues: tuple[str, str]) -> Settings:
    return Settings(
        jobs_table=JOBS,
        selectors_table=SELECTORS,
        queue_url=queues[0],
        dlq_url=queues[1],
        wait_time_seconds=1,
        visibility_timeout_seconds=5,
        lease_seconds=5,
        backoff_base_seconds=1.0,
        backoff_cap_seconds=2.0,
        fetch_retries=0,
        confirm_delay_seconds=0.0,
        shutdown_timeout_seconds=5.0,
    )


@pytest.fixture
def states(clients: AwsClients) -> JobStateRepository:
    return JobStateRepository(clients.dynamodb, JOBS)


@pytest.fixture
def cache(clients: AwsClients) -> SelectorCache:
    return SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=5.0)


@pytest.fixture
def events(clients: AwsClients) -> EventWriter:
    return EventWriter(clients.dynamodb, JOBS)
