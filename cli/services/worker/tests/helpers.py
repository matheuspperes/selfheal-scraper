import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any

from app import create_app  # demo-target (services/demo_target)
from fastapi.testclient import TestClient
from selfheal_contracts import (
    ExtractionSpec,
    JobEvent,
    JobRecord,
    JobRequest,
    JobStatus,
    SelectorRecord,
    SelectorSource,
    SelectorStatus,
    SelectorStrategy,
    new_ulid,
)
from selfheal_contracts.dynamo import from_dynamo, to_dynamo
from selfheal_contracts.keys import EVENT_SK_PREFIX, JOB_META_SK, job_pk
from worker.cache.selector_cache import SelectorCache
from worker.scraper.fetcher import FetchedPage

DEFAULT_FIELDS = [
    {"name": "title", "type": "string", "required": True},
    {"name": "price", "type": "decimal", "required": True},
    {"name": "in_stock", "type": "boolean", "required": False},
]
V1_SELECTORS = {"title": "h1.product-title", "price": "span.price", "in_stock": "span.stock"}


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@cache
def demo_html(layout: str, product_id: int = 1) -> str:
    """HTML real do demo-target (v1 ou v2)."""
    with TestClient(create_app("v1" if layout == "v1" else "v2")) as client:
        return client.get(f"/product/{product_id}").text


def make_job(
    *,
    job_id: str | None = None,
    url: str = "http://demo-target:8080/product/1",
    domain: str = "demo-target",
    fields: list[dict[str, Any]] | None = None,
    max_heal_attempts: int = 2,
    timeout_s: int = 30,
    idempotency_key: str | None = None,
    force_heal: bool = False,
) -> JobRecord:
    now = datetime.now(UTC)
    jid = job_id or new_ulid()
    request = JobRequest.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": idempotency_key or f"idem-{jid}",
            "target": {"url": url, "domain": domain, "page_type": "product_detail", "render_mode": "http"},
            "extraction_spec": ExtractionSpec.model_validate({"fields": fields or DEFAULT_FIELDS}).model_dump(
                mode="json"
            ),
            "options": {"max_heal_attempts": max_heal_attempts, "timeout_s": timeout_s, "force_heal": force_heal},
        }
    )
    return JobRecord(
        job_id=jid,
        trace_id="ab" * 16,
        status=JobStatus.QUEUED,
        request=request,
        created_at=now,
        updated_at=now,
        version=1,
    )


def put_job(dynamodb: Any, table: str, record: JobRecord, *, lambda_style: bool = False) -> None:
    """Grava o job como a Lambda faz. `lambda_style` remove os atributos novos (job criado por Lambda antiga)."""
    item = {"PK": job_pk(record.job_id), "SK": JOB_META_SK, **to_dynamo(record.model_dump(mode="json"))}
    if lambda_style:
        item.pop("attempts", None)
        item.pop("lease_expires_at", None)
    dynamodb.Table(table).put_item(Item=item)


def get_job_item(dynamodb: Any, table: str, job_id: str) -> dict[str, Any]:
    item = dynamodb.Table(table).get_item(Key={"PK": job_pk(job_id), "SK": JOB_META_SK}, ConsistentRead=True)["Item"]
    return dict(from_dynamo(item))


def list_events(dynamodb: Any, table: str, job_id: str) -> list[JobEvent]:
    from boto3.dynamodb.conditions import Key

    response = dynamodb.Table(table).query(
        KeyConditionExpression=Key("PK").eq(job_pk(job_id)) & Key("SK").begins_with(EVENT_SK_PREFIX),
        ConsistentRead=True,
    )
    return [
        JobEvent.model_validate({k: v for k, v in from_dynamo(i).items() if k not in ("PK", "SK", "ttl")})
        for i in response["Items"]
    ]


def seed_selectors(cache: SelectorCache, domain: str = "demo-target", selectors: dict[str, str] | None = None) -> None:
    for field, selector in (selectors or V1_SELECTORS).items():
        template = SelectorRecord(
            domain=domain,
            page_type="product_detail",
            field=field,
            version=1,
            strategy=SelectorStrategy.CSS,
            selector=selector,
            status=SelectorStatus.ACTIVE,
            source=SelectorSource.SEED,
            confidence=1.0,
            created_at=datetime.now(UTC),
        )
        cache.seed(template)


def selector_item(dynamodb: Any, table: str, domain: str, field: str, version: int = 1) -> dict[str, Any]:
    from selfheal_contracts import selector_pk, selector_sk

    item = dynamodb.Table(table).get_item(
        Key={"PK": selector_pk(domain, "product_detail"), "SK": selector_sk(field, version)}, ConsistentRead=True
    )["Item"]
    return dict(from_dynamo(item))


class FakeFetcher:
    """Devolve páginas programadas, na ordem; cada item pode ser um HTML (str), uma exceção ou um callable."""

    def __init__(self, *responses: str | Exception | Callable[[], str]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, float]] = []

    def fetch(self, url: str, render_mode: str, timeout_s: float) -> FetchedPage:
        self.calls.append((url, render_mode, timeout_s))
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        html = item() if callable(item) else item
        return FetchedPage(html=html, status=200, url=url, elapsed_ms=1)


def to_json(value: Any) -> str:
    return json.dumps(value, default=str)
