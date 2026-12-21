"""POST /jobs in snapshot mode: storage, limits, idempotency, compensation, and that the HTML never leaks."""

import base64
import gzip
import json
import logging
from datetime import timedelta
from typing import Any

import pytest
from app.config import Settings
from app.errors import PublishError
from app.http import ApiRequest, ApiResponse
from app.repo import JobRepository, request_hash
from app.routes import Dependencies, IngestService, _hash_payload
from selfheal_contracts import (
    MAX_COMPRESSED_BYTES,
    MAX_DECOMPRESSED_BYTES,
    JobMessage,
    JobRequest,
    compress_html,
    encode_snapshot,
    snapshot_key,
)

from tests.conftest import API_KEY, FIXED_NOW, TABLE

SECRET = "SECRET-BALANCE-1234567"
HTML = f"<html><body><dl><dt>Saldo</dt><dd>R$ {SECRET}</dd></dl></body></html>"


def _payload(html: str | None = HTML, key: str = "snap-0123456789abcdef", **target: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "idempotency_key": key,
        "target": {
            "url": "https://bank.example.com/account",
            "domain": "bank.example.com",
            "page_type": "account",
            "render_mode": "snapshot",
            **target,
        },
        "extraction_spec": {"fields": [{"name": "balance", "type": "decimal", "expect": {"near_text": "Saldo"}}]},
    }
    if html is not None:
        data["snapshot"] = encode_snapshot(html)
    return data


@pytest.fixture
def service_full(deps: Dependencies, queue_url: str) -> IngestService:
    """The conftest settings cap the body at 4 KiB; snapshot tests need the real defaults."""
    settings = Settings(jobs_table=TABLE, queue_url=queue_url, api_key=API_KEY)
    return IngestService(Dependencies(**{**deps.__dict__, "settings": settings}))


def _post(service: IngestService, body: Any = None, *, raw: bytes | None = None) -> ApiResponse:
    payload = raw if raw is not None else json.dumps(body).encode()
    return service.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, payload))


def _snapshot_item(repo: JobRepository, job_id: str) -> dict[str, Any] | None:
    item = repo._table.get_item(Key=snapshot_key(job_id), ConsistentRead=True).get("Item")
    return None if item is None else dict(item)


def _snapshot_items(repo: JobRepository) -> list[dict[str, Any]]:
    return list(repo._table.scan(FilterExpression="SK = :s", ExpressionAttributeValues={":s": "SNAPSHOT"})["Items"])


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


# ------------------------------------------------------------------ happy path
def test_snapshot_job_is_stored_apart_with_ttl_and_never_returned(
    service_full: IngestService, repo: JobRepository
) -> None:
    resp = _post(service_full, _payload())
    assert resp.status == 202, resp.body
    job_id = resp.body["job_id"]
    assert "snapshot" not in resp.body["request"] and resp.body["request"]["target"]["render_mode"] == "snapshot"

    item = _snapshot_item(repo, job_id)
    assert item is not None
    assert gzip.decompress(bytes(item["data"])).decode() == HTML
    assert int(item["ttl"]) == int((FIXED_NOW + timedelta(hours=1)).timestamp())

    # no endpoint exposes it
    texts = [
        json.dumps(service_full.handle(ApiRequest("GET", path, {"x-api-key": API_KEY}, {}, b"")).body)
        for path in (f"/jobs/{job_id}", f"/jobs/{job_id}/events", "/metrics/summary")
    ]
    assert all(
        SECRET not in t and "SNAPSHOT" not in t and "data" not in json.loads(t).get("request", {}) for t in texts
    )
    assert repo.get_job(job_id) is not None  # still a valid JobRecord (request without the html)


def test_other_modes_store_no_snapshot_item(service_full: IngestService, repo: JobRepository, job_payload: Any) -> None:
    assert _post(service_full, job_payload).status == 202
    assert _snapshot_items(repo) == []


# ------------------------------------------------------------------ limits
def test_snapshot_body_may_exceed_the_plain_limit_but_other_modes_may_not(
    service_full: IngestService, job_payload: dict[str, Any]
) -> None:
    random_html = "<p>" + "".join(f"{(i * 2654435761) % 10**9:09d} " for i in range(11_000)) + "</p>"
    big = _payload(random_html)
    assert 65_536 < len(json.dumps(big)) < 262_144
    assert _post(service_full, big).status == 202

    job_payload["padding"] = "x" * 70_000
    resp = _post(service_full, job_payload)
    assert resp.status == 413 and "65536" in resp.body["error"]["message"]

    job_payload["padding"] = "x" * 300_000
    assert _post(service_full, job_payload).status == 413
    big["padding"] = "x" * 300_000
    assert _post(service_full, big).status == 413


def test_decompression_bomb_is_413(service_full: IngestService, repo: JobRepository) -> None:
    bomb = gzip.compress(b"A" * (MAX_DECOMPRESSED_BYTES * 20), compresslevel=9)
    assert len(bomb) < MAX_COMPRESSED_BYTES
    data = _payload(None)
    data["snapshot"] = _b64(bomb)
    resp = _post(service_full, data)
    assert resp.status == 413 and resp.body["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert _snapshot_items(repo) == []


def test_oversized_compressed_snapshot_is_413_or_422_never_stored(
    service_full: IngestService, repo: JobRepository
) -> None:
    data = _payload(None)
    data["snapshot"] = "A" * 175_000  # over the base64 limit of a 128 KiB payload, under the 256 KiB body limit
    assert _post(service_full, data).status == 413
    data["snapshot"] = _b64(bytes(range(256)) * 600)  # decodes to 150 KiB, still under the 256 KiB body limit
    resp = _post(service_full, data)
    assert resp.status in (413, 422)
    assert _snapshot_items(repo) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(snapshot="not base64!!"),
        lambda d: d.update(snapshot=_b64(b"plain text")),
        lambda d: d.update(snapshot=_b64(gzip.compress(b"\xff\xfe"))),
        lambda d: d.update(snapshot=_b64(compress_html(HTML) + compress_html(HTML))),
        lambda d: d.update(snapshot=_b64(compress_html(HTML)[:-6])),
        lambda d: d.pop("snapshot"),
        lambda d: d.update(snapshot=12),
        lambda d: d["target"].update(render_mode="http"),
    ],
    ids=["b64", "not-gzip", "utf8", "two-members", "truncated", "missing", "not-string", "wrong-mode"],
)
def test_malformed_snapshot_is_422_without_echo(
    service_full: IngestService, repo: JobRepository, mutate: Any, caplog: pytest.LogCaptureFixture
) -> None:
    data = _payload()
    mutate(data)
    with caplog.at_level(logging.INFO):
        resp = _post(service_full, data)
    assert resp.status == 422 and resp.body["error"]["code"] == "VALIDATION_ERROR"
    blob = json.dumps(resp.body) + caplog.text
    assert SECRET not in blob and 'snapshot": "' not in blob and str(data.get("snapshot", "-"))[:40] not in blob
    assert _snapshot_items(repo) == []


def test_snapshot_never_reaches_the_logs(service_full: IngestService, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        assert _post(service_full, _payload()).status == 202
    assert SECRET not in caplog.text and encode_snapshot(HTML)[:30] not in caplog.text


# ------------------------------------------------------------------ idempotency
def test_replay_with_different_gzip_bytes_of_the_same_html_is_idempotent(
    service_full: IngestService, repo: JobRepository
) -> None:
    first = _post(service_full, _payload())
    again = _payload(None)
    other = gzip.compress(HTML.encode(), compresslevel=1, mtime=999)
    assert other != compress_html(HTML)
    again["snapshot"] = _b64(other)
    second = _post(service_full, again)
    assert (first.status, second.status) == (202, 200)
    assert second.body["job_id"] == first.body["job_id"]
    assert len(_snapshot_items(repo)) == 1


def test_same_key_with_different_html_is_409_and_stores_nothing_new(
    service_full: IngestService, repo: JobRepository
) -> None:
    assert _post(service_full, _payload()).status == 202
    resp = _post(service_full, _payload(HTML.replace(SECRET, "OTHER")))
    assert resp.status == 409 and resp.body["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(_snapshot_items(repo)) == 1


def test_hash_of_other_modes_is_untouched_and_snapshot_hash_depends_on_the_html(job_payload: dict[str, Any]) -> None:
    request = JobRequest.model_validate(job_payload)
    assert "snapshot_sha256" not in _hash_payload(request)
    assert _hash_payload(request, None) == _hash_payload(request)
    assert request_hash(_hash_payload(request, "a" * 64)) != request_hash(_hash_payload(request, "b" * 64))
    assert request_hash(_hash_payload(request, "a" * 64)) != request_hash(_hash_payload(request))


# ------------------------------------------------------------------ compensation
def test_enqueue_failure_deletes_the_snapshot_and_allows_retry(
    deps: Dependencies, queue_url: str, repo: JobRepository
) -> None:
    class FlakyPublisher:
        def __init__(self) -> None:
            self.calls = 0

        def publish(self, message: JobMessage) -> None:
            self.calls += 1
            if self.calls == 1:
                raise PublishError("sqs down")

    settings = Settings(jobs_table=TABLE, queue_url=queue_url, api_key=API_KEY)
    svc = IngestService(Dependencies(**{**deps.__dict__, "settings": settings, "publisher": FlakyPublisher()}))
    failed = _post(svc, _payload())
    assert failed.status == 500 and failed.body["error"]["code"] == "ENQUEUE_FAILED"
    assert _snapshot_items(repo) == []

    retry = _post(svc, _payload())
    assert retry.status == 202
    assert _snapshot_item(repo, retry.body["job_id"]) is not None


# ------------------------------------------------------------------ metrics scan
def test_metrics_scan_ignores_snapshot_items(service_full: IngestService, repo: JobRepository) -> None:
    job_id = _post(service_full, _payload()).body["job_id"]
    assert _snapshot_item(repo, job_id) is not None
    statuses, events, truncated = repo.scan_for_metrics(100)
    assert statuses == ["QUEUED"] and [e["type"] for e in events] == ["JOB_ENQUEUED"] and not truncated
    assert SECRET not in json.dumps(events, default=str)
    assert "data" not in events[0]
    summary = service_full.handle(ApiRequest("GET", "/metrics/summary", {"x-api-key": API_KEY}, {}, b""))
    assert summary.status == 200 and SECRET not in json.dumps(summary.body)


def test_encoded_size_boundary_is_413_not_422(service_full: IngestService, repo: JobRepository) -> None:
    from selfheal_contracts.snapshot import MAX_ENCODED_CHARS

    for size in (MAX_ENCODED_CHARS + 1, MAX_ENCODED_CHARS + 4, 200_000):
        data = _payload(None)
        data["snapshot"] = "A" * size
        resp = _post(service_full, data)
        assert resp.status == 413 and resp.body["error"]["code"] == "PAYLOAD_TOO_LARGE", size
        assert "A" * 50 not in json.dumps(resp.body)
    data = _payload(None)
    data["snapshot"] = "A" * MAX_ENCODED_CHARS  # at the textual limit: decodes to just over 128 KiB, still 413
    assert _post(service_full, data).status == 413
    assert _snapshot_items(repo) == []
    assert _post(service_full, _payload()).status == 202  # a normal snapshot is unaffected
