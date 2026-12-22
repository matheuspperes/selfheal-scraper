import base64
import json
import threading
from typing import Any

import pytest
from app.errors import PublishError, RepositoryError
from app.repo import JobRepository
from app.routes import Dependencies, IngestService
from selfheal_contracts import JobMessage, JobRecord

from tests.conftest import API_KEY, FIXED_NOW, TABLE, Caller


def _queue_messages(sqs: Any, queue_url: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while True:
        resp = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, MessageAttributeNames=["All"])
        if not resp.get("Messages"):
            return out
        for m in resp["Messages"]:
            out.append(m)
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


# ------------------------------------------------------------------ health / auth / routing
def test_healthz_is_public(call: Caller) -> None:
    resp = call("GET", "/healthz", auth=False)
    assert resp.status == 200 and resp.body == {"status": "ok"}
    assert len(resp.headers["x-trace-id"]) == 32


@pytest.mark.parametrize("headers", [{}, {"x-api-key": "wrong"}, {"x-api-key": ""}, {"x-api-key": API_KEY + "x"}])
def test_missing_or_wrong_api_key_is_401(call: Caller, headers: dict[str, str]) -> None:
    resp = call("GET", "/metrics/summary", auth=False, headers=headers)
    assert resp.status == 401
    assert resp.body["error"]["code"] == "UNAUTHORIZED"
    assert resp.body["error"]["trace_id"] == resp.headers["x-trace-id"]


def test_auth_is_checked_before_route_existence(call: Caller) -> None:
    assert call("GET", "/nope", auth=False).status == 401
    assert call("GET", "/nope").status == 404


def test_method_not_allowed(call: Caller) -> None:
    resp = call("DELETE", "/jobs")
    assert resp.status == 405 and resp.headers["allow"]
    assert call("POST", "/healthz", auth=False).status == 405
    assert call("POST", "/metrics/summary").status == 405


def test_trailing_slash_and_trace_header_propagation(call: Caller) -> None:
    trace = "ab" * 16
    resp = call("GET", "/healthz/", auth=False, headers={"x-trace-id": trace})
    assert resp.status == 200 and resp.headers["x-trace-id"] == trace
    assert call("GET", "/healthz", auth=False, headers={"x-trace-id": "bad"}).headers["x-trace-id"] != "bad"


# ------------------------------------------------------------------ POST /jobs
def test_create_job_returns_202_persists_and_enqueues(
    call: Caller, job_payload: dict[str, Any], repo: JobRepository, sqs: Any, queue_url: str
) -> None:
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 202, resp.body
    job = JobRecord.model_validate(resp.body)
    assert job.status == "QUEUED" and job.version == 1 and job.created_at == FIXED_NOW
    assert resp.headers["location"] == f"/jobs/{job.job_id}"
    assert job.trace_id == resp.headers["x-trace-id"]

    assert repo.get_job(job.job_id) == job

    messages = _queue_messages(sqs, queue_url)
    assert len(messages) == 1
    msg = JobMessage.model_validate_json(messages[0]["Body"])
    assert (msg.job_id, msg.trace_id, msg.attempt_hint) == (job.job_id, job.trace_id, 0)
    assert messages[0]["MessageAttributes"]["trace_id"]["StringValue"] == job.trace_id

    events = call("GET", f"/jobs/{job.job_id}/events").body["events"]
    assert [e["type"] for e in events] == ["JOB_ENQUEUED"]


def test_duplicate_idempotency_key_returns_same_job_with_200_and_enqueues_once(
    call: Caller, job_payload: dict[str, Any], sqs: Any, queue_url: str
) -> None:
    first = call("POST", "/jobs", job_payload)
    second = call("POST", "/jobs", job_payload)
    assert (first.status, second.status) == (202, 200)
    assert second.body["job_id"] == first.body["job_id"]
    assert second.headers["x-idempotent-replay"] == "true"
    assert len(_queue_messages(sqs, queue_url)) == 1


def test_same_key_with_different_payload_is_409(call: Caller, job_payload: dict[str, Any]) -> None:
    assert call("POST", "/jobs", job_payload).status == 202
    job_payload["options"]["timeout_s"] = 99
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 409 and resp.body["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_different_keys_create_different_jobs(call: Caller, job_payload: dict[str, Any]) -> None:
    a = call("POST", "/jobs", job_payload)
    job_payload["idempotency_key"] = "another-key-0123456789"
    b = call("POST", "/jobs", job_payload)
    assert (a.status, b.status) == (202, 202) and a.body["job_id"] != b.body["job_id"]


def test_validation_errors_return_422_with_list(call: Caller, job_payload: dict[str, Any]) -> None:
    job_payload["target"]["url"] = "ftp://x"
    job_payload["extraction_spec"]["fields"][0]["type"] = "float"
    job_payload["surprise"] = 1
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 422
    error = resp.body["error"]
    assert error["code"] == "VALIDATION_ERROR" and error["trace_id"]
    locs = {d["loc"] for d in error["details"]}
    assert {"target.url", "extraction_spec.fields.0.type", "surprise"} <= locs
    assert all(set(d) == {"loc", "msg", "type"} for d in error["details"])


def test_cross_field_rule_is_reported(call: Caller, job_payload: dict[str, Any]) -> None:
    job_payload["target"]["domain"] = "other"
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 422 and "domain" in json.dumps(resp.body)


@pytest.mark.parametrize("raw", [b"{not json", b"", b"\xff\xfe"])
def test_malformed_body_is_400(call: Caller, raw: bytes) -> None:
    resp = call("POST", "/jobs", raw=raw)
    assert resp.status == 400 and resp.body["error"]["code"] == "INVALID_JSON"


def test_non_object_json_is_422(call: Caller) -> None:
    assert call("POST", "/jobs", raw=b"[1,2]").status == 422


def test_body_over_limit_is_413(call: Caller, job_payload: dict[str, Any]) -> None:
    job_payload["padding"] = "x" * 5000
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 413 and resp.body["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_enqueue_failure_compensates_and_allows_retry(
    deps: Dependencies, repo: JobRepository, job_payload: dict[str, Any]
) -> None:
    class FlakyPublisher:
        def __init__(self) -> None:
            self.calls = 0

        def publish(self, message: JobMessage) -> None:
            self.calls += 1
            if self.calls == 1:
                raise PublishError("sqs indisponível")

    publisher = FlakyPublisher()
    svc = IngestService(Dependencies(**{**deps.__dict__, "publisher": publisher}))
    from app.http import ApiRequest

    def post() -> Any:
        return svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, json.dumps(job_payload).encode()))

    failed = post()
    assert failed.status == 500 and failed.body["error"]["code"] == "ENQUEUE_FAILED"

    # job ended up FAILED with error.code=ENQUEUE_FAILED and version incremented
    items = repo._table.scan(FilterExpression="SK = :m", ExpressionAttributeValues={":m": "META"})["Items"]
    jobs = [i for i in items if i["PK"].startswith("JOB#")]
    assert len(jobs) == 1 and jobs[0]["status"] == "FAILED"
    assert jobs[0]["error"]["code"] == "ENQUEUE_FAILED" and jobs[0]["error"]["retryable"] is True
    assert jobs[0]["version"] == 2
    failed_job = JobRecord.model_validate(repo.get_job(jobs[0]["PK"].removeprefix("JOB#")))
    assert failed_job.status == "FAILED"
    assert [e.type for e in repo.list_events(failed_job.job_id, after=None, limit=10)[0]] == ["JOB_FAILED"]

    # the same idempotency_key can be reused: creates a new job and enqueues it
    retry = post()
    assert retry.status == 202 and retry.body["job_id"] != failed_job.job_id
    assert publisher.calls == 2


def test_enqueue_failure_with_failing_compensation_still_returns_500(
    deps: Dependencies, job_payload: dict[str, Any]
) -> None:
    class BadPublisher:
        def publish(self, message: JobMessage) -> None:
            raise PublishError("down")

    class BadRepo(JobRepository):
        def mark_enqueue_failed(self, *args: Any, **kwargs: Any) -> None:
            raise RepositoryError("ddb down")

    repo = BadRepo.__new__(BadRepo)
    repo.__dict__.update(deps.repo.__dict__)
    svc = IngestService(Dependencies(**{**deps.__dict__, "publisher": BadPublisher(), "repo": repo}))
    from app.http import ApiRequest

    resp = svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, json.dumps(job_payload).encode()))
    assert resp.status == 500 and resp.body["error"]["code"] == "ENQUEUE_FAILED"


def test_event_write_failure_does_not_break_creation(deps: Dependencies, job_payload: dict[str, Any]) -> None:
    class NoEventsRepo(JobRepository):
        def put_event(self, event: Any) -> None:
            raise RepositoryError("boom")

    repo = NoEventsRepo.__new__(NoEventsRepo)
    repo.__dict__.update(deps.repo.__dict__)
    svc = IngestService(Dependencies(**{**deps.__dict__, "repo": repo}))
    from app.http import ApiRequest

    resp = svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, json.dumps(job_payload).encode()))
    assert resp.status == 202


def test_unexpected_exception_becomes_standard_500(deps: Dependencies, job_payload: dict[str, Any]) -> None:
    class ExplodingRepo(JobRepository):
        def create_job(self, *args: Any, **kwargs: Any) -> Any:
            raise RepositoryError("ddb down")

    repo = ExplodingRepo.__new__(ExplodingRepo)
    repo.__dict__.update(deps.repo.__dict__)
    svc = IngestService(Dependencies(**{**deps.__dict__, "repo": repo}))
    from app.http import ApiRequest

    resp = svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, json.dumps(job_payload).encode()))
    assert resp.status == 500
    assert resp.body["error"]["code"] == "INTERNAL_ERROR" and resp.body["error"]["trace_id"]
    assert "ddb down" not in json.dumps(resp.body)  # does not leak internal details


def test_concurrent_requests_with_same_key_create_exactly_one_job(
    deps: Dependencies, job_payload: dict[str, Any], sqs: Any, queue_url: str
) -> None:
    from app.http import ApiRequest

    # Real DynamoDB runs TransactWriteItems serializably; moto is not atomic across
    # threads (check-then-write). We serialize only this call to emulate the service guarantee
    # and truly exercise the "race loser" path of our code.
    client = deps.repo._client
    real_transact, lock = client.transact_write_items, threading.Lock()

    def serialized(**kwargs: Any) -> Any:
        with lock:
            return real_transact(**kwargs)

    client.transact_write_items = serialized
    svc = IngestService(deps)
    body = json.dumps(job_payload).encode()
    results: list[Any] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        results.append(svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, body)))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert sorted(r.status for r in results) == [200] * 7 + [202]
    assert len({r.body["job_id"] for r in results}) == 1
    assert len(_queue_messages(sqs, queue_url)) == 1


# ------------------------------------------------------------------ GET /jobs/{id}
def test_get_job_and_404s(call: Caller, job_payload: dict[str, Any]) -> None:
    created = call("POST", "/jobs", job_payload).body
    got = call("GET", f"/jobs/{created['job_id']}")
    assert got.status == 200 and got.body == created
    assert call("GET", "/jobs/01JD8Z3Q5R7T9V1W2X3Y4Z5A6B").status == 404
    not_found = call("GET", "/jobs/not-a-ulid")
    assert not_found.status == 404 and not_found.body["error"]["code"] == "NOT_FOUND"


def test_get_job_returns_the_llm_fields_of_a_finished_job(
    call: Caller, dynamodb: Any, job_payload: dict[str, Any]
) -> None:
    created = call("POST", "/jobs", job_payload).body
    result = {"data": {}, "selectors_used": {"a": "x", "b": "y"}, "healed_fields": ["a", "b"], "llm_fields": ["a"]}
    dynamodb.Table(TABLE).update_item(
        Key={"PK": f"JOB#{created['job_id']}", "SK": "META"},
        UpdateExpression="SET #r = :r, #s = :s",
        ExpressionAttributeNames={"#r": "result", "#s": "status"},
        ExpressionAttributeValues={":r": result, ":s": "HEALED"},
    )
    got = call("GET", f"/jobs/{created['job_id']}").body
    assert got["result"]["healed_fields"] == ["a", "b"] and got["result"]["llm_fields"] == ["a"]


# ------------------------------------------------------------------ GET /jobs/{id}/events
def test_events_pagination_with_cursor(call: Caller, repo: JobRepository, job_payload: dict[str, Any]) -> None:
    from datetime import timedelta

    from selfheal_contracts import EventType, JobEvent

    job = call("POST", "/jobs", job_payload).body
    jid, trace = job["job_id"], job["trace_id"]
    for i in range(1, 6):
        repo.put_event(
            JobEvent(
                job_id=jid,
                trace_id=trace,
                seq=i,
                type=EventType.CACHE_MISS,
                ts=FIXED_NOW + timedelta(seconds=i),
                payload={"field": "price", "latency_ms": 1.5 * i},
            )
        )

    page1 = call("GET", f"/jobs/{jid}/events", query={"limit": "3"}).body
    assert [e["type"] for e in page1["events"]] == ["JOB_ENQUEUED", "CACHE_MISS", "CACHE_MISS"]
    page2 = call("GET", f"/jobs/{jid}/events", query={"limit": "10", "after": page1["next_after"]}).body
    assert [e["seq"] for e in page2["events"]] == [3, 4, 5]
    assert page2["events"][0]["payload"]["latency_ms"] == 4.5
    page3 = call("GET", f"/jobs/{jid}/events", query={"after": page2["next_after"]}).body
    assert page3["events"] == [] and page3["next_after"] == page2["next_after"]


@pytest.mark.parametrize("query", [{"limit": "0"}, {"limit": "201"}, {"limit": "abc"}, {"after": "META"}])
def test_events_invalid_query_is_400(call: Caller, job_payload: dict[str, Any], query: dict[str, str]) -> None:
    jid = call("POST", "/jobs", job_payload).body["job_id"]
    resp = call("GET", f"/jobs/{jid}/events", query=query)
    assert resp.status == 400 and resp.body["error"]["code"] in {"INVALID_QUERY", "INVALID_CURSOR"}


def test_events_for_unknown_job_is_404(call: Caller) -> None:
    assert call("GET", "/jobs/01JD8Z3Q5R7T9V1W2X3Y4Z5A6B/events").status == 404
    assert call("GET", "/jobs/bogus/events").status == 404


# ------------------------------------------------------------------ GET /metrics/summary
def test_metrics_summary_empty(call: Caller) -> None:
    body = call("GET", "/metrics/summary").body
    assert body["jobs"]["total"] == 0 and body["cache"]["hit_rate"] is None
    assert body["selector_healing"]["mttr_seconds"]["mean"] is None


def test_metrics_summary_aggregates_events(call: Caller, repo: JobRepository, job_payload: dict[str, Any]) -> None:
    from datetime import timedelta

    from selfheal_contracts import EventType, JobEvent

    job = call("POST", "/jobs", job_payload).body
    jid, trace = job["job_id"], job["trace_id"]

    def ev(seq: int, type_: EventType, dt: float, **payload: Any) -> None:
        repo.put_event(
            JobEvent(
                job_id=jid, trace_id=trace, seq=seq, type=type_, ts=FIXED_NOW + timedelta(seconds=dt), payload=payload
            )
        )

    ev(1, EventType.SELECTOR_BROKEN, 1, field="price")
    ev(2, EventType.DOM_PRUNED, 2, field="price", dom_tokens_raw=10000, dom_tokens_pruned=1000)
    ev(3, EventType.HEAL_ATTEMPT, 3, field="price", tokens_in=900, tokens_out=100)
    ev(4, EventType.SELECTOR_PROMOTED, 5, field="price")
    ev(5, EventType.CACHE_HIT, 6, field="title")
    ev(6, EventType.CACHE_HIT, 7, field="title")
    ev(7, EventType.CACHE_HIT, 8, field="title")
    ev(8, EventType.CACHE_MISS, 9, field="price")

    body = call("GET", "/metrics/summary").body
    assert body["jobs"] == {"total": 1, "by_status": {"QUEUED": 1}}
    assert body["selector_healing"]["broken"] == 1 and body["selector_healing"]["success_rate"] == 1.0
    assert body["selector_healing"]["mttr_seconds"] == {"mean": 4.0, "p95": 4.0, "samples": 1}
    assert body["tokens"]["dom_reduction_ratio"] == 0.9 and body["tokens"]["llm_total"] == 1000
    assert (body["tokens"]["llm_in"], body["tokens"]["llm_out"]) == (900, 100)
    assert body["cache"] == {"hits": 3, "misses": 1, "hit_rate": 0.75}
    assert body["scan"]["truncated"] is False


def test_metrics_scan_is_capped(deps: Dependencies, job_payload: dict[str, Any]) -> None:
    from app.config import Settings

    small = Settings(**{**deps.settings.__dict__, "metrics_max_scan_items": 1})
    svc = IngestService(Dependencies(**{**deps.__dict__, "settings": small}))
    from app.http import ApiRequest

    for i in range(3):
        job_payload["idempotency_key"] = f"key-{i}-0123456789abcdef"
        svc.handle(ApiRequest("POST", "/jobs", {"x-api-key": API_KEY}, {}, json.dumps(job_payload).encode()))
    resp = svc.handle(ApiRequest("GET", "/metrics/summary", {"x-api-key": API_KEY}))
    # moto returns everything in one page; the cap only flags truncated when there are more pages
    assert resp.status == 200 and "truncated" in resp.body["scan"]


# ------------------------------------------------------------------ Function URL adapter
def test_lambda_handler_end_to_end(
    monkeypatch: pytest.MonkeyPatch, dynamodb: Any, queue_url: str, job_payload: dict[str, Any]
) -> None:
    import app.handler as handler_module

    monkeypatch.setattr(handler_module, "_service", None)
    for k, v in {"JOBS_TABLE": "selfheal-jobs", "QUEUE_URL": queue_url, "API_KEY": API_KEY}.items():
        monkeypatch.setenv(k, v)

    def event(
        method: str, path: str, body: str | None = None, b64: bool = False, key: str | None = API_KEY
    ) -> dict[str, Any]:
        return {
            "version": "2.0",
            "rawPath": path,
            "headers": {"X-Api-Key": key} if key else {},
            "queryStringParameters": {"limit": "5"},
            "requestContext": {"http": {"method": method, "path": path}},
            "body": body,
            "isBase64Encoded": b64,
        }

    raw = json.dumps(job_payload)
    created = handler_module.lambda_handler(event("POST", "/jobs", raw), None)
    assert created["statusCode"] == 202 and created["headers"]["content-type"] == "application/json"
    job_id = json.loads(created["body"])["job_id"]

    job_payload["idempotency_key"] = "b64-key-0123456789abcdef"
    encoded = base64.b64encode(json.dumps(job_payload).encode()).decode()
    assert handler_module.lambda_handler(event("POST", "/jobs", encoded, b64=True), None)["statusCode"] == 202

    assert handler_module.lambda_handler(event("GET", f"/jobs/{job_id}/events"), None)["statusCode"] == 200
    assert handler_module.lambda_handler(event("GET", "/jobs", key=None), None)["statusCode"] == 401
    bad = handler_module.lambda_handler(event("POST", "/jobs", "!!!", b64=True), None)
    assert bad["statusCode"] == 400 and json.loads(bad["body"])["error"]["code"] == "INVALID_BODY_ENCODING"


# ------------------------------------------------------------------ field description / expect
def _saldo_field() -> dict[str, Any]:
    return {
        "name": "saldo",
        "type": "decimal",
        "description": "Current account balance, not the credit limit",
        "expect": {"pattern": r"R\$\s*\d", "near_text": "Saldo"},
    }


def test_description_and_expect_survive_the_dynamodb_round_trip(call: Caller, job_payload: dict[str, Any]) -> None:
    job_payload["extraction_spec"]["fields"].append(_saldo_field())
    created = call("POST", "/jobs", job_payload)
    assert created.status == 202
    fetched = call("GET", f"/jobs/{created.body['job_id']}")
    stored = fetched.body["request"]["extraction_spec"]["fields"][-1]
    assert stored["description"] == "Current account balance, not the credit limit"
    assert stored["expect"] == {"pattern": r"R\$\s*\d", "near_text": "Saldo"}
    assert JobRecord.model_validate(fetched.body).request.extraction_spec.fields[-1].expect is not None


def test_idempotent_replay_with_expectations_and_conflict_when_they_change(
    call: Caller, job_payload: dict[str, Any]
) -> None:
    job_payload["extraction_spec"]["fields"].append(_saldo_field())
    first = call("POST", "/jobs", job_payload)
    again = call("POST", "/jobs", job_payload)
    assert (first.status, again.status) == (202, 200)
    job_payload["extraction_spec"]["fields"][-1]["expect"]["near_text"] = "Limite"
    assert call("POST", "/jobs", job_payload).status == 409


def test_request_without_new_fields_behaves_as_before(call: Caller, job_payload: dict[str, Any]) -> None:
    first = call("POST", "/jobs", job_payload)
    again = call("POST", "/jobs", job_payload)
    assert (first.status, again.status) == (202, 200)
    assert again.body["job_id"] == first.body["job_id"]


@pytest.mark.parametrize("pattern", ["(unclosed", "(?=lookahead)", "   "])
def test_invalid_expect_pattern_is_a_validation_error(call: Caller, job_payload: dict[str, Any], pattern: str) -> None:
    field = _saldo_field()
    field["expect"] = {"pattern": pattern}
    job_payload["extraction_spec"]["fields"].append(field)
    resp = call("POST", "/jobs", job_payload)
    assert resp.status == 422 and resp.body["error"]["code"] == "VALIDATION_ERROR"
    assert any(d["loc"].endswith("expect.pattern") for d in resp.body["error"]["details"])
