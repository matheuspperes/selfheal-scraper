import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from app.auth import static_key
from app.config import Settings
from app.http import ApiRequest, ApiResponse
from app.publisher import SqsJobPublisher
from app.repo import JobRepository
from app.routes import Dependencies, IngestService
from moto import mock_aws

API_KEY = "test-api-key-0123456789"
TABLE = "selfheal-jobs"
FIXED_NOW = datetime(2026, 11, 30, 17, 59, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SECURITY_TOKEN", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)


@pytest.fixture
def aws() -> Iterator[None]:
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws: None) -> Any:
    resource = boto3.resource("dynamodb")
    resource.create_table(
        TableName=TABLE,
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return resource


@pytest.fixture
def sqs(aws: None) -> Any:
    return boto3.client("sqs")


@pytest.fixture
def queue_url(sqs: Any) -> str:
    return str(sqs.create_queue(QueueName="selfheal-jobs")["QueueUrl"])


@pytest.fixture
def settings(queue_url: str) -> Settings:
    return Settings(jobs_table=TABLE, queue_url=queue_url, api_key=API_KEY, max_body_bytes=4096)


@pytest.fixture
def repo(dynamodb: Any, settings: Settings) -> JobRepository:
    return JobRepository(dynamodb, TABLE, sleep=lambda _s: None)


class Counter:
    """Gerador determinístico de ULIDs/trace ids para asserções estáveis."""

    def __init__(self) -> None:
        self.n = 0

    def job_id(self) -> str:
        from selfheal_contracts import new_ulid

        self.n += 1
        return new_ulid(1_700_000_000_000 + self.n)

    def trace_id(self) -> str:
        return f"{self.n:032x}"


@pytest.fixture
def deps(settings: Settings, repo: JobRepository, sqs: Any) -> Dependencies:
    counter = Counter()
    return Dependencies(
        settings=settings,
        repo=repo,
        publisher=SqsJobPublisher(sqs, settings.queue_url),
        api_key=static_key(API_KEY),
        clock=lambda: FIXED_NOW,
        new_job_id=counter.job_id,
        new_trace_id=counter.trace_id,
    )


@pytest.fixture
def service(deps: Dependencies) -> IngestService:
    return IngestService(deps)


Caller = Callable[..., ApiResponse]


@pytest.fixture
def call(service: IngestService) -> Caller:
    def _call(
        method: str,
        path: str,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        raw: bytes | None = None,
        auth: bool = True,
    ) -> ApiResponse:
        hdrs = {"x-api-key": API_KEY} if auth else {}
        hdrs.update(headers or {})
        payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        return service.handle(ApiRequest(method, path, hdrs, query or {}, payload))

    return _call


@pytest.fixture
def job_payload() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "idempotency_key": "9f1c2a7be4d04a1f8c3e5b6a7d8e9f10",
        "target": {
            "url": "http://demo-target:8080/product/1",
            "domain": "demo-target",
            "page_type": "product_detail",
            "render_mode": "http",
        },
        "extraction_spec": {
            "fields": [
                {"name": "title", "type": "string", "required": True},
                {"name": "price", "type": "decimal", "required": True},
            ]
        },
        "options": {"max_heal_attempts": 2, "timeout_s": 30, "force_heal": False},
    }
