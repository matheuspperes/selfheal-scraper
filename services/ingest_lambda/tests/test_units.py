import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import boto3
import pytest
from app.auth import SsmApiKeyProvider, require_api_key
from app.config import Settings
from app.container import build_service
from app.errors import IdempotencyConflict, RepositoryError, Unauthorized
from app.logging_utils import JsonFormatter, get_logger, trace_id_var
from app.metrics import summarize
from app.repo import JobRepository, from_dynamo, request_hash, to_dynamo
from app.routes import _hash_payload
from botocore.exceptions import ClientError
from selfheal_contracts import JobRequest

from tests.conftest import API_KEY, TABLE


# ------------------------------------------------------------------ config
def test_settings_from_env_ok_and_defaults() -> None:
    s = Settings.from_env({"JOBS_TABLE": "t", "QUEUE_URL": "q", "API_KEY": "k"})
    assert (s.max_body_bytes, s.max_plain_body_bytes, s.event_ttl_days, s.metrics_max_scan_items) == (
        262144,
        65536,
        None,
        5000,
    )
    s2 = Settings.from_env({"JOBS_TABLE": "t", "QUEUE_URL": "q", "API_KEY_SSM_PARAMETER": "/p", "EVENT_TTL_DAYS": "7"})
    assert s2.event_ttl_days == 7 and s2.api_key is None


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"JOBS_TABLE": "t", "API_KEY": "k"},
        {"JOBS_TABLE": "t", "QUEUE_URL": "q"},
        {"JOBS_TABLE": " ", "QUEUE_URL": "q", "API_KEY": "k"},
    ],
)
def test_settings_missing_required(env: dict[str, str]) -> None:
    with pytest.raises(RuntimeError):
        Settings.from_env(env)


# ------------------------------------------------------------------ auth
def test_require_api_key() -> None:
    require_api_key({"x-api-key": "abc"}, "abc")
    for headers, expected in [
        ({}, "abc"),
        ({"x-api-key": "abd"}, "abc"),
        ({"x-api-key": ""}, ""),
        ({"x-api-key": "é"}, "abc"),
    ]:
        with pytest.raises(Unauthorized):
            require_api_key(headers, expected)


def test_ssm_provider_reads_once_and_decrypts(aws: None) -> None:
    ssm = boto3.client("ssm")
    ssm.put_parameter(Name="/selfheal/api-key", Value="s3cr3t", Type="SecureString")
    provider = SsmApiKeyProvider(ssm, "/selfheal/api-key")
    assert provider() == "s3cr3t"
    ssm.delete_parameter(Name="/selfheal/api-key")
    assert provider() == "s3cr3t"  # cache per cold start


def test_build_service_wires_real_dependencies(dynamodb: Any, queue_url: str, aws: None) -> None:
    ssm = boto3.client("ssm")
    ssm.put_parameter(Name="/k", Value="from-ssm", Type="SecureString")
    svc = build_service({"JOBS_TABLE": TABLE, "QUEUE_URL": queue_url, "API_KEY_SSM_PARAMETER": "/k"})
    from app.http import ApiRequest

    assert svc.handle(ApiRequest("GET", "/metrics/summary", {"x-api-key": "from-ssm"})).status == 200
    local = build_service({"JOBS_TABLE": TABLE, "QUEUE_URL": queue_url, "API_KEY": API_KEY})
    assert local.handle(ApiRequest("GET", "/metrics/summary", {"x-api-key": API_KEY})).status == 200


# ------------------------------------------------------------------ repo helpers
def test_dynamo_conversions_roundtrip() -> None:
    original = {"a": 1.5, "b": [0.25, {"c": 2}], "d": None, "e": True}
    stored = to_dynamo(original)
    assert stored["a"] == Decimal("1.5") and isinstance(stored["b"][1]["c"], int)
    assert from_dynamo({"a": Decimal("3"), "b": Decimal("1.5"), "c": [Decimal("2")]}) == {"a": 3, "b": 1.5, "c": [2]}
    assert isinstance(from_dynamo(Decimal("3")), int)


def test_request_hash_ignores_idempotency_key_and_key_order() -> None:
    a = {"idempotency_key": "k1", "x": 1, "y": {"b": 1, "a": 2}}
    b = {"y": {"a": 2, "b": 1}, "x": 1, "idempotency_key": "k2"}
    assert request_hash(a) == request_hash(b)
    assert request_hash(a) != request_hash({**a, "x": 2})


def test_repo_wraps_client_errors(dynamodb: Any) -> None:
    repo = JobRepository(dynamodb, "tabela-inexistente", sleep=lambda _s: None)
    with pytest.raises(RepositoryError):
        repo.get_job("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B")
    with pytest.raises(RepositoryError):
        repo.list_events("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", after=None, limit=5)
    with pytest.raises(RepositoryError):
        repo.scan_for_metrics(10)
    from selfheal_contracts import EventType, JobEvent

    event = JobEvent(
        job_id="01JD8Z3Q5R7T9V1W2X3Y4Z5A6B",
        trace_id="a" * 32,
        type=EventType.JOB_STARTED,
        ts=datetime(2026, 1, 1, tzinfo=UTC),
    )
    with pytest.raises(RepositoryError):
        repo.put_event(event)
    with pytest.raises(RepositoryError):
        repo.mark_enqueue_failed("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "k" * 20, datetime(2026, 1, 1, tzinfo=UTC))


def _record(job_id: str, key: str) -> Any:
    from selfheal_contracts import JobRecord, JobRequest, JobStatus

    request = JobRequest.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": key,
            "target": {"url": "http://h/p", "domain": "h", "page_type": "t"},
            "extraction_spec": {"fields": [{"name": "a", "type": "string"}]},
        }
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return JobRecord(
        job_id=job_id,
        trace_id="a" * 32,
        status=JobStatus.QUEUED,
        request=request,
        created_at=now,
        updated_at=now,
        version=1,
    )


def test_create_job_conflict_and_dangling_idempotency(dynamodb: Any, repo: JobRepository) -> None:
    key = "k" * 20
    rec = _record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", key)
    assert repo.create_job(rec, "hash-1") == (rec, True)
    stored, created = repo.create_job(_record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6C", key), "hash-1")
    assert not created and stored.job_id == rec.job_id
    with pytest.raises(IdempotencyConflict):
        repo.create_job(_record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6D", key), "hash-2")

    # idempotency key pointing to a nonexistent job => consistency error
    dynamodb.Table(TABLE).delete_item(Key={"PK": f"JOB#{rec.job_id}", "SK": "META"})
    with pytest.raises(RepositoryError, match="inexistente"):
        repo.create_job(_record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6E", key), "hash-1")


def test_create_job_gives_up_after_retries_when_cancelled_without_idem(dynamodb: Any) -> None:
    sleeps: list[float] = []
    repo = JobRepository(dynamodb, TABLE, sleep=sleeps.append)
    rec = _record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "k" * 20)
    # force cancellation via JOB item collision (repeated ULID) with no existing IDEM
    dynamodb.Table(TABLE).put_item(Item={"PK": f"JOB#{rec.job_id}", "SK": "META", "status": "QUEUED"})
    with pytest.raises(RepositoryError, match="cancelada"):
        repo.create_job(rec, "h")
    assert len(sleeps) == 5 and sleeps == sorted(sleeps)  # exponential backoff


def test_create_job_non_cancellation_client_error_is_wrapped(dynamodb: Any) -> None:
    repo = JobRepository(dynamodb, "tabela-inexistente", sleep=lambda _s: None)
    with pytest.raises(RepositoryError, match="falha ao criar job"):
        repo.create_job(_record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "k" * 20), "h")
    assert isinstance(ClientError({"Error": {"Code": "x"}}, "op"), Exception)


def test_event_ttl_and_idempotency_ttl_are_written(dynamodb: Any) -> None:
    from selfheal_contracts import EventType, JobEvent

    repo = JobRepository(dynamodb, TABLE, event_ttl_days=7, idempotency_ttl_seconds=60)
    rec = _record("01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "k" * 20)
    repo.create_job(rec, "h")
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    repo.put_event(JobEvent(job_id=rec.job_id, trace_id="a" * 32, type=EventType.JOB_STARTED, ts=ts))
    table = dynamodb.Table(TABLE)
    idem = table.get_item(Key={"PK": f"IDEM#{'k' * 20}", "SK": "META"})["Item"]
    assert int(idem["ttl"]) == int((rec.created_at + timedelta(seconds=60)).timestamp())
    evt = next(i for i in table.scan()["Items"] if i["SK"].startswith("EVT#"))
    assert int(evt["ttl"]) == int((ts + timedelta(days=7)).timestamp())


# ------------------------------------------------------------------ pure metrics
def test_summarize_mttr_p95_and_fallback_to_bytes() -> None:
    def e(job: str, type_: str, ts: str, **payload: Any) -> dict[str, Any]:
        return {"job_id": job, "type": type_, "ts": ts, "payload": payload}

    events = []
    for i, secs in enumerate(range(1, 21)):  # 20 jobs, MTTR = 1..20 s
        job = f"job{i}"
        events.append(e(job, "SELECTOR_BROKEN", "2026-01-01T00:00:00Z", field="price"))
        events.append(e(job, "SELECTOR_PROMOTED", f"2026-01-01T00:00:{secs:02d}Z", field="price"))
    events.append(e("jobx", "SELECTOR_BROKEN", "2026-01-01T00:00:00Z", field="title"))  # never healed
    events.append(e("job0", "DOM_PRUNED", "2026-01-01T00:00:01Z", dom_bytes_raw=1000, dom_bytes_pruned=100))
    events.append(e("job0", "HEAL_ATTEMPT", "2026-01-01T00:00:01Z", tokens_in="n/a", tokens_out=True))

    out = summarize(["HEALED"] * 20 + ["FAILED"], events)
    healing = out["selector_healing"]
    assert healing["broken"] == 21 and healing["promoted"] == 20
    assert healing["success_rate"] == round(20 / 21, 4)
    assert healing["mttr_seconds"] == {"mean": 10.5, "p95": 19.0, "samples": 20}
    assert out["tokens"]["dom_reduction_ratio"] == 0.9
    assert out["tokens"]["llm_total"] == 0  # non-numeric/bool values are ignored
    assert out["jobs"]["by_status"] == {"HEALED": 20, "FAILED": 1}


# ------------------------------------------------------------------ logging
def test_json_formatter_includes_trace_and_extras() -> None:
    token = trace_id_var.set("t" * 32)
    try:
        record = logging.LogRecord("ingest", logging.INFO, __file__, 1, "olá %s", ("mundo",), None)
        record.job_id = "J1"
        entry = json.loads(JsonFormatter().format(record))
    finally:
        trace_id_var.reset(token)
    assert entry["msg"] == "olá mundo" and entry["trace_id"] == "t" * 32 and entry["job_id"] == "J1"
    assert entry["level"] == "INFO" and entry["ts"].endswith("+00:00")


def test_json_formatter_exception_and_logger_idempotent() -> None:
    try:
        raise ValueError("x")
    except ValueError:
        import sys

        record = logging.LogRecord("ingest", logging.ERROR, __file__, 1, "falhou", (), sys.exc_info())
    assert "ValueError" in json.loads(JsonFormatter().format(record))["exc"]
    json_handlers = [h for h in get_logger().handlers if isinstance(h.formatter, JsonFormatter)]
    get_logger()  # repeated calls do not duplicate handlers
    assert len(json_handlers) == 1
    assert len([h for h in get_logger().handlers if isinstance(h.formatter, JsonFormatter)]) == 1


def test_request_logs_are_json_lines(call: Any, capsys: pytest.CaptureFixture[str]) -> None:
    call("GET", "/healthz", auth=False)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert any(line["msg"] == "request" and line["status"] == 200 and line["trace_id"] for line in lines)
    assert all(line["trace_id"] for line in lines if line["msg"] == "request")


def test_sqs_publisher_wraps_client_errors(sqs: Any, queue_url: str) -> None:
    from app.errors import PublishError
    from app.publisher import SqsJobPublisher
    from selfheal_contracts import JobMessage

    message = JobMessage(
        job_id="01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", trace_id="a" * 32, enqueued_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    SqsJobPublisher(sqs, queue_url).publish(message)
    with pytest.raises(PublishError):
        SqsJobPublisher(sqs, queue_url + "-inexistente").publish(message)


def test_request_hash_of_request_without_new_fields_is_unchanged() -> None:
    # Literal computed with the code BEFORE description/expect existed: a client retry across the deploy must not
    # hit an idempotency conflict. This body deliberately does not use the example file, which may evolve.
    payload = {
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
                {"name": "in_stock", "type": "boolean", "required": False},
            ]
        },
        "options": {"max_heal_attempts": 2, "timeout_s": 30, "force_heal": False},
    }
    digest = request_hash(_hash_payload(JobRequest.model_validate(payload)))
    assert digest == "d49371a06b63e1b409e6ee4c08eed60a20da9f72a181b1749fd50966bc9886bd"


def test_request_hash_changes_when_expectations_are_used() -> None:
    base = {
        "schema_version": "1.0",
        "idempotency_key": "9f1c2a7be4d04a1f8c3e5b6a7d8e9f10",
        "target": {"url": "http://demo-target:8080/p", "domain": "demo-target", "page_type": "p"},
        "extraction_spec": {"fields": [{"name": "saldo", "type": "decimal"}]},
    }
    with_expect = {
        **base,
        "extraction_spec": {"fields": [{"name": "saldo", "type": "decimal", "expect": {"near_text": "Saldo"}}]},
    }
    hash_a = request_hash(_hash_payload(JobRequest.model_validate(base)))
    hash_b = request_hash(_hash_payload(JobRequest.model_validate(with_expect)))
    assert hash_a != hash_b
