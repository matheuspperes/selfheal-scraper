import copy
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError
from selfheal_contracts import (
    EventType,
    JobEvent,
    JobMessage,
    JobRecord,
    JobRequest,
    JobStatus,
    SelectorRecord,
)

from tests.conftest import VALID_DIR, load


def _record(**overrides: Any) -> dict[str, Any]:
    data = copy.deepcopy(load(VALID_DIR / "job_record.json"))
    data.update(overrides)
    return data


# ------------------------------------------------------------------ JobRequest
def test_job_request_roundtrip(job_request: dict[str, Any]) -> None:
    model = JobRequest.model_validate(job_request)
    assert model.model_dump(mode="json", exclude_none=True) == job_request


def test_job_request_options_default(job_request: dict[str, Any]) -> None:
    del job_request["options"]
    model = JobRequest.model_validate(job_request)
    assert (model.options.max_heal_attempts, model.options.timeout_s) == (2, 30)
    assert model.options.force_heal is False


@pytest.mark.parametrize("url", ["ftp://demo-target/x", "demo-target/x", "javascript:alert(1)", "http://", "http:// x"])
def test_job_request_rejects_non_http_urls(job_request: dict[str, Any], url: str) -> None:
    job_request["target"]["url"] = url
    with pytest.raises(ValidationError):
        JobRequest.model_validate(job_request)


def test_job_request_accepts_https_with_port_and_query(job_request: dict[str, Any]) -> None:
    job_request["target"].update(url="https://shop.example.com:8443/p?id=1#x", domain="shop.example.com")
    assert JobRequest.model_validate(job_request).target.domain == "shop.example.com"


def test_job_request_domain_must_match_url_host(job_request: dict[str, Any]) -> None:
    job_request["target"]["domain"] = "other-host"
    with pytest.raises(ValidationError, match="domain deve ser igual"):
        JobRequest.model_validate(job_request)


@pytest.mark.parametrize("bad", ["float", "number", "STRING", ""])
def test_job_request_rejects_unknown_field_types(job_request: dict[str, Any], bad: str) -> None:
    job_request["extraction_spec"]["fields"][0]["type"] = bad
    with pytest.raises(ValidationError):
        JobRequest.model_validate(job_request)


def test_job_request_rejects_duplicate_field_names(job_request: dict[str, Any]) -> None:
    job_request["extraction_spec"]["fields"].append({"name": "title", "type": "string"})
    with pytest.raises(ValidationError, match="únicos"):
        JobRequest.model_validate(job_request)


def test_job_request_forbids_extra_keys_at_any_level(job_request: dict[str, Any]) -> None:
    job_request["options"]["surprise"] = True
    with pytest.raises(ValidationError):
        JobRequest.model_validate(job_request)


def test_job_request_requires_schema_version(job_request: dict[str, Any]) -> None:
    del job_request["schema_version"]
    with pytest.raises(ValidationError):
        JobRequest.model_validate(job_request)
    job_request["schema_version"] = "2.0"
    with pytest.raises(ValidationError):
        JobRequest.model_validate(job_request)


def test_models_are_immutable(job_request: dict[str, Any]) -> None:
    model = JobRequest.model_validate(job_request)
    with pytest.raises(ValidationError):
        model.idempotency_key = "x" * 20  # type: ignore[misc]


# ------------------------------------------------------------------ ULID and dates
def test_job_id_must_be_ulid() -> None:
    base = {"job_id": "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "trace_id": "a" * 32, "enqueued_at": "2026-11-30T17:59:00Z"}
    assert JobMessage.model_validate(base).attempt_hint == 0
    for bad in ["", "01jd8z3q5r7t9v1w2x3y4z5a6b", "01JD8Z3Q5R7T9V1W2X3Y4Z5A6I", "01JD8Z3Q5R7T9V1W2X3Y4Z5A6"]:
        with pytest.raises(ValidationError):
            JobMessage.model_validate({**base, "job_id": bad})


def test_datetimes_must_be_utc_aware() -> None:
    base = {"job_id": "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "trace_id": "a" * 32}
    with pytest.raises(ValidationError):
        JobMessage.model_validate({**base, "enqueued_at": "2026-11-30T17:59:00"})
    with pytest.raises(ValidationError, match="UTC"):
        JobMessage.model_validate({**base, "enqueued_at": "2026-11-30T14:59:00-03:00"})
    with pytest.raises(ValidationError, match="UTC"):
        JobMessage.model_validate({**base, "enqueued_at": datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1)))})
    ok = JobMessage.model_validate({**base, "enqueued_at": "2026-11-30T17:59:00+00:00"})
    assert ok.enqueued_at.tzinfo is UTC
    assert ok.model_dump(mode="json")["enqueued_at"] == "2026-11-30T17:59:00Z"


# ------------------------------------------------------------------ JobRecord
def test_job_record_roundtrip() -> None:
    data = load(VALID_DIR / "job_record.json")
    assert JobRecord.model_validate(data).status is JobStatus.HEALED


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "SUCCEEDED", "result": None},
        {"status": "FAILED", "result": None},
        {"status": "QUEUED"},
        {"status": "HEALED", "error": {"code": "BOOM", "message": "x", "retryable": False}},
        {"version": 0},
        {"status": "DONE"},
    ],
)
def test_job_record_status_consistency(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        JobRecord.model_validate(_record(**overrides))


def test_job_record_failed_with_error_is_valid() -> None:
    data = _record(
        status="FAILED", result=None, error={"code": "HEAL_EXHAUSTED", "message": "sem seletor", "retryable": False}
    )
    assert JobRecord.model_validate(data).error is not None


def test_job_error_code_format() -> None:
    data = _record(status="FAILED", result=None, error={"code": "lower", "message": "x"})
    with pytest.raises(ValidationError):
        JobRecord.model_validate(data)


# ------------------------------------------------------------------ JobEvent / SelectorRecord
def test_job_event_roundtrip_and_types() -> None:
    event = JobEvent.model_validate(load(VALID_DIR / "job_event.json"))
    assert event.type is EventType.HEAL_ATTEMPT and event.payload["latency_ms"] == 1420.5
    with pytest.raises(ValidationError):
        JobEvent.model_validate({**load(VALID_DIR / "job_event.json"), "payload": {"nested": {"a": 1}}})


def test_selector_record_bounds() -> None:
    base = load(VALID_DIR / "selector_record.json")
    assert SelectorRecord.model_validate(base).confidence == 0.93
    for key, value in [
        ("confidence", -0.1),
        ("version", 0),
        ("selector", ""),
        ("dom_fingerprint", "XYZ"),
        ("strategy", "regex"),
    ]:
        with pytest.raises(ValidationError):
            SelectorRecord.model_validate({**base, key: value})
