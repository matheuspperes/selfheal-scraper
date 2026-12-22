"""SelfHealClient: submission, polling, retries and the live-page check (no network: httpx.MockTransport)."""

import logging
import re
from typing import Any

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from pydantic import ValidationError
from selfheal_client import (
    ApiError,
    ConfigurationError,
    Field,
    HealFailedError,
    HealTimeoutError,
    SelectorNotUsableError,
    SelfHealClient,
    SnapshotCaptureError,
    SnapshotTooLargeError,
)
from selfheal_contracts import FieldType, JobStatus, JobSubmission, decode_snapshot, encode_snapshot

from tests.helpers import (
    JOB_ID,
    KEY,
    TRACE,
    Clock,
    FakeApi,
    FakePage,
    error_body,
    job_body,
    make_client,
    respond,
)

BALANCE = Field("balance", ".new-balance", FieldType.DECIMAL, near_text="Saldo", pattern=r"^R\$\s*[0-9.]+,[0-9]{2}$")
DONE = job_body("HEALED", selectors={"balance": ".new-balance"}, healed=["balance"])


def heal_args(**overrides: Any) -> dict[str, Any]:
    return {"domain": "bank.test", "page_type": "statement", "fields": [BALANCE], **overrides}


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def page(clock: Clock) -> FakePage:
    return FakePage(clock, {".new-balance": ["R$ 1.234,56"]})


# ------------------------------------------------------------------ configuration
def test_repr_never_shows_the_key() -> None:
    client = SelfHealClient("https://user:pass@api.test/base/", KEY)
    assert KEY not in repr(client) and "pass" not in repr(client)
    assert repr(client) == "SelfHealClient(api_url='https://api.test/base')"
    client.close()


@pytest.mark.parametrize(
    ("api_url", "key", "kwargs"),
    [
        ("ftp://api.test", KEY, {}),
        ("api.test", KEY, {}),
        ("https://api.test", "  ", {}),
        ("https://api.test", KEY, {"max_retries": -1}),
        ("https://api.test", KEY, {"poll_interval_s": 0}),
        ("https://api.test", KEY, {"request_timeout_s": 0}),
    ],
)
def test_invalid_configuration_is_rejected(api_url: str, key: str, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError):
        SelfHealClient(api_url, key, **kwargs)


def test_context_manager_closes_only_the_http_client_it_owns() -> None:
    injected = httpx.Client(transport=httpx.MockTransport(FakeApi(respond(200))))
    with SelfHealClient("https://api.test", KEY, http_client=injected):
        pass
    assert not injected.is_closed
    with SelfHealClient("https://api.test", KEY) as owned:
        inner = owned._http
    assert inner.is_closed


# ------------------------------------------------------------------ the happy path
def test_heal_submits_the_snapshot_polls_and_returns_the_checked_selectors(clock: Clock, page: FakePage) -> None:
    page.url = "https://user:secret@Bank.test:8443/statement?token=abc#frag"
    page.html = "<html><body>fictitious</body></html>"
    api = FakeApi(respond(202, job_body("QUEUED")), respond(200, job_body("RUNNING")), respond(200, DONE))
    outcome = make_client(api, clock).heal(page, **heal_args(domain="bank.test"))

    assert dict(outcome.selectors) == {"balance": ".new-balance"}
    assert outcome.healed_fields == ("balance",)
    assert (outcome.job_id, outcome.trace_id) == (JOB_ID, TRACE)
    post = api.bodies()[0]
    assert post["target"] == {
        "url": "https://bank.test:8443/statement",  # no userinfo, query or fragment
        "domain": "bank.test",
        "page_type": "statement",
        "render_mode": "snapshot",
    }
    assert decode_snapshot(post["snapshot"]) == page.html
    field = post["extraction_spec"]["fields"][0]
    assert field["expect"] == {"pattern": BALANCE.pattern, "near_text": "Saldo"}
    assert api.requests[0].headers["x-api-key"] == KEY
    assert [r.method for r in api.requests] == ["POST", "GET", "GET"]
    assert str(api.requests[1].url) == f"https://api.test/jobs/{JOB_ID}"
    assert len(page.evaluated) == 1


def test_llm_fields_tell_llm_proposals_from_reused_selectors(clock: Clock, page: FakePage) -> None:
    both = job_body("HEALED", selectors={"balance": ".new-balance"}, healed=["balance"], llm=["balance"])
    reused = job_body("HEALED", selectors={"balance": ".new-balance"}, healed=["balance"], llm=[])
    for body, expected in ((both, ("balance",)), (reused, ()), (DONE, ())):  # DONE: no llm_fields key (old server)
        outcome = make_client(FakeApi(respond(202, body)), clock).heal(page, **heal_args())
        assert outcome.healed_fields == ("balance",) and outcome.llm_fields == expected


def test_unknown_response_fields_are_ignored_at_any_depth(clock: Clock, page: FakePage) -> None:
    body = dict(DONE)
    body["future_top_level"] = {"a": 1}
    body["result"] = {**DONE["result"], "future_result_field": ["x"]}
    body["request"] = {**DONE["request"], "target": {**DONE["request"]["target"], "future_target": 1}}
    outcome = make_client(FakeApi(respond(202, body)), clock).heal(page, **heal_args())
    assert outcome.healed_fields == ("balance",)


def test_an_invalid_job_payload_is_still_an_api_error_even_with_unknown_fields(clock: Clock, page: FakePage) -> None:
    body = {k: v for k, v in DONE.items() if k != "job_id"}
    body["future_top_level"] = 1
    with pytest.raises(ApiError, match="unexpected job payload"):
        make_client(FakeApi(respond(202, body)), clock).heal(page, **heal_args())
    wrong_type = {**DONE, "version": "one"}
    with pytest.raises(ApiError, match="unexpected job payload"):
        make_client(FakeApi(respond(202, wrong_type)), clock).heal(page, **heal_args())


def test_requests_stay_strict_about_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        JobSubmission.model_validate({"future": 1})
    valid = JobSubmission.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": "selfheal-client-0123456789abcdef",
            "target": {"url": "https://a.test/x", "domain": "a.test", "page_type": "p", "render_mode": "snapshot"},
            "extraction_spec": {"fields": [{"name": "f", "type": "string"}]},
            "snapshot": encode_snapshot("<html></html>"),
        }
    )
    with pytest.raises(ValidationError):
        JobSubmission.model_validate({**valid.model_dump(mode="json"), "future": 1})


def test_max_heal_attempts_is_sent_and_defaults_to_two(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, DONE))
    client = make_client(api, clock)
    client.heal(page, **heal_args())
    client.heal(page, **heal_args(max_heal_attempts=5))
    assert [b["options"]["max_heal_attempts"] for b in api.bodies()[:2]] == [2, 5]


@pytest.mark.parametrize("attempts", [0, 6, -1])
def test_max_heal_attempts_out_of_range_is_a_configuration_error(clock: Clock, page: FakePage, attempts: int) -> None:
    api = FakeApi(respond(202, DONE))
    with pytest.raises(ConfigurationError, match="max_heal_attempts"):
        make_client(api, clock).heal(page, **heal_args(max_heal_attempts=attempts))
    assert api.requests == []


def test_heal_accepts_contract_field_specs_too(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, DONE))
    spec = BALANCE.spec()
    outcome = make_client(api, clock).heal(page, **heal_args(fields=[spec]))
    assert outcome.selectors == {"balance": ".new-balance"}


def test_a_stored_selector_that_still_works_returns_without_healing(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, job_body("SUCCEEDED", selectors={"balance": ".new-balance"})))
    outcome = make_client(api, clock).heal(page, **heal_args())
    assert outcome.healed_fields == () and outcome.selectors == {"balance": ".new-balance"}


def test_idempotency_key_is_new_per_call_and_stable_across_http_retries(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(503), respond(502), respond(202, DONE), respond(202, DONE), respond(202, DONE))
    client = make_client(api, clock)
    client.heal(page, **heal_args())
    client.heal(page, **heal_args())
    keys = [b["idempotency_key"] for b in api.bodies()]
    assert len(keys) == 4  # 3 attempts of the first call + the second call
    assert keys[0] == keys[1] == keys[2] != keys[3]
    assert all(re.fullmatch(r"[A-Za-z0-9._:-]{16,128}", k) for k in keys)


# ------------------------------------------------------------------ HTTP retries
def test_retries_use_exponential_backoff_and_retry_after(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(429, headers={"retry-after": "3"}), httpx.ConnectError("x"), respond(500), respond(202, DONE))
    make_client(api, clock, backoff_s=0.5).heal(page, **heal_args())
    assert len(api.requests) == 4
    assert clock.sleeps == [3.0, 1.0, 2.0]  # max(0.5, Retry-After 3), 0.5*2, 0.5*4


def test_retry_after_is_capped_and_ignored_when_not_a_number(clock: Clock, page: FakePage) -> None:
    api = FakeApi(
        respond(429, headers={"retry-after": "9999"}), respond(503, headers={"retry-after": "soon"}), respond(202, DONE)
    )
    make_client(api, clock, backoff_s=0.5).heal(page, **heal_args())
    assert clock.sleeps == [10.0, 1.0]


def test_retries_are_bounded_and_the_error_has_no_secrets(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(503, error_body("UNAVAILABLE", "page text")))
    with pytest.raises(ApiError) as exc:
        make_client(api, clock, max_retries=2).heal(page, **heal_args())
    assert len(api.requests) == 3 and "3 attempts" in str(exc.value) and "HTTP 503" in str(exc.value)
    assert KEY not in str(exc.value)


def test_connection_errors_exhaust_into_an_api_error(clock: Clock, page: FakePage) -> None:
    api = FakeApi(httpx.ConnectTimeout("slow"))
    with pytest.raises(ApiError, match="ConnectTimeout"):
        make_client(api, clock, max_retries=1).heal(page, **heal_args())
    assert len(api.requests) == 2


def test_zero_retries_means_a_single_attempt(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(500))
    with pytest.raises(ApiError):
        make_client(api, clock, max_retries=0).heal(page, **heal_args())
    assert len(api.requests) == 1 and clock.sleeps == []


@pytest.mark.parametrize("status", [400, 401, 404, 409, 422])
def test_other_4xx_are_final_and_not_retried(clock: Clock, page: FakePage, status: int) -> None:
    api = FakeApi(respond(status, error_body("NOPE", "reason")))
    with pytest.raises(ApiError) as exc:
        make_client(api, clock).heal(page, **heal_args())
    assert len(api.requests) == 1 and exc.value.status == status and exc.value.code == "NOPE"
    assert "reason" in str(exc.value) and KEY not in str(exc.value)


def test_error_body_that_is_not_the_standard_one_is_ignored(clock: Clock, page: FakePage) -> None:
    api = FakeApi(httpx.Response(400, text="<html>secret page echo</html>"))
    with pytest.raises(ApiError) as exc:
        make_client(api, clock).heal(page, **heal_args())
    assert "secret page echo" not in str(exc.value) and exc.value.code is None


def test_a_413_is_a_snapshot_too_large_error(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(413, error_body("PAYLOAD_TOO_LARGE")))
    with pytest.raises(SnapshotTooLargeError):
        make_client(api, clock).heal(page, **heal_args())


def test_unexpected_job_payload_is_an_api_error(clock: Clock, page: FakePage) -> None:
    for response in (respond(202, {"hello": "world"}), httpx.Response(202, text="not json")):
        with pytest.raises(ApiError, match="unexpected job payload"):
            make_client(FakeApi(response), clock).heal(page, **heal_args())


# ------------------------------------------------------------------ job outcomes
def test_a_failed_job_carries_its_error_code_but_not_its_message(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, job_body("FAILED", error_code="HEAL_EXHAUSTED")))
    with pytest.raises(HealFailedError) as exc:
        make_client(api, clock).heal(page, **heal_args())
    assert exc.value.code == "HEAL_EXHAUSTED" and exc.value.job_id == JOB_ID and not exc.value.retryable
    assert "page text" not in str(exc.value)


def test_job_that_never_finishes_times_out(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, job_body("QUEUED")), respond(200, job_body("RUNNING")))
    with pytest.raises(HealTimeoutError) as exc:
        make_client(api, clock, poll_interval_s=1.0).heal(page, **heal_args(timeout_s=5))
    assert exc.value.job_id == JOB_ID
    assert clock.now - 1000.0 >= 5


# ------------------------------------------------------------------ the live-page check
@pytest.mark.parametrize(
    ("elements", "matches"),
    [([], 0), (["R$ 1,00", "R$ 2,00"], 2), (["no digits here"], 1), ([" "], 1)],
)
def test_a_selector_that_does_not_work_on_the_live_page_is_rejected(
    clock: Clock, elements: list[str], matches: int
) -> None:
    page = FakePage(clock, {".new-balance": elements})
    api = FakeApi(respond(202, DONE))
    with pytest.raises(SelectorNotUsableError) as exc:
        make_client(api, clock, live_wait_s=0.3).heal(page, **heal_args())
    assert exc.value.field == "balance" and exc.value.selector == ".new-balance" and exc.value.matches == matches
    assert ".new-balance" not in str(exc.value) and "balance" in str(exc.value)


def test_a_wrong_but_matching_selector_is_caught_by_the_pattern(clock: Clock) -> None:
    page = FakePage(clock, {".new-balance": ["Saldo bloqueado"]})
    with pytest.raises(SelectorNotUsableError, match=r"expect\.pattern"):
        make_client(FakeApi(respond(202, DONE)), clock, live_wait_s=0).heal(page, **heal_args())


def test_the_live_check_waits_for_a_slow_page(clock: Clock) -> None:
    page = FakePage(clock)
    page.appear_at[".new-balance"] = (clock.now + 1.0, ["R$ 1,00"])
    outcome = make_client(FakeApi(respond(202, DONE)), clock, live_wait_s=2.0).heal(page, **heal_args())
    assert outcome.selectors == {"balance": ".new-balance"}


def test_an_invalid_selector_or_a_failing_page_read_is_not_usable_instead_of_crashing(clock: Clock) -> None:
    page = FakePage(clock, {".new-balance": ["R$ 1,00"]})
    page.broken_selectors[".new-balance"] = PlaywrightError("Unexpected token")
    with pytest.raises(SelectorNotUsableError):
        make_client(FakeApi(respond(202, DONE)), clock, live_wait_s=0).heal(page, **heal_args())
    page = FakePage(clock, {".new-balance": ["R$ 1,00"]})
    page.text_errors[".new-balance"] = PlaywrightError("context destroyed")
    with pytest.raises(SelectorNotUsableError):
        make_client(FakeApi(respond(202, DONE)), clock, live_wait_s=0).heal(page, **heal_args())


def test_missing_selector_for_a_required_field_is_an_error_and_optional_is_skipped(
    clock: Clock, page: FakePage
) -> None:
    empty = job_body("SUCCEEDED", selectors={})
    with pytest.raises(SelectorNotUsableError, match="no selector"):
        make_client(FakeApi(respond(202, empty)), clock).heal(page, **heal_args())
    optional = Field("balance", ".x", FieldType.DECIMAL).spec().model_copy(update={"required": False})
    outcome = make_client(FakeApi(respond(202, empty)), clock).heal(page, **heal_args(fields=[optional]))
    assert outcome.selectors == {}


# ------------------------------------------------------------------ arguments and capture
def test_argument_errors(clock: Clock, page: FakePage) -> None:
    client = make_client(FakeApi(respond(202, DONE)), clock)
    with pytest.raises(ConfigurationError, match="timeout_s"):
        client.heal(page, **heal_args(timeout_s=0))
    with pytest.raises(ConfigurationError, match="fields"):
        client.heal(page, **heal_args(fields=[]))
    with pytest.raises(ConfigurationError, match="domain"):
        client.heal(page, **heal_args(domain="other.test"))
    with pytest.raises(ConfigurationError) as exc:
        client.heal(page, **heal_args(page_type="Not A Slug!"))
    assert "page_type" in str(exc.value) and "Not A Slug" not in str(exc.value)
    with pytest.raises(ConfigurationError, match="pattern"):
        client.heal(page, **heal_args(fields=[Field("balance", ".x", pattern="(unclosed")]))


@pytest.mark.parametrize("url", ["about:blank", "file:///tmp/x.html", "https:///nohost", "http://h:99999999/x"])
def test_page_url_must_be_http(clock: Clock, url: str) -> None:
    page = FakePage(clock, url=url)
    with pytest.raises(ConfigurationError):
        make_client(FakeApi(respond(202, DONE)), clock).heal(page, **heal_args(domain="bank.test"))


def test_overlong_page_url_is_refused(clock: Clock) -> None:
    page = FakePage(clock, url="https://bank.test/" + "a" * 2100)
    with pytest.raises(ConfigurationError, match="2048"):
        make_client(FakeApi(respond(202, DONE)), clock).heal(page, **heal_args())


def test_oversized_page_is_a_snapshot_error_before_any_request(clock: Clock, page: FakePage) -> None:
    import random

    rng = random.Random(1)
    page.html = (
        "<html>" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(400_000)) + "</html>"
    )
    api = FakeApi(respond(202, DONE))
    with pytest.raises(SnapshotTooLargeError):
        make_client(api, clock).heal(page, **heal_args())
    assert api.requests == []


def test_capture_failures_are_domain_errors_without_the_original_message(clock: Clock, page: FakePage) -> None:
    api = FakeApi(respond(202, DONE))
    page.evaluate_error = PlaywrightError("Execution context was destroyed: <html>secret</html>")
    with pytest.raises(SnapshotCaptureError) as exc:
        make_client(api, clock).heal(page, **heal_args())
    assert "secret" not in str(exc.value)
    page.evaluate_error = None
    for bad in (None, "   ", 42):
        page.html = bad
        with pytest.raises(SnapshotCaptureError):
            make_client(api, clock).heal(page, **heal_args())
    assert api.requests == []


# ------------------------------------------------------------------ logs
def test_logs_carry_the_trace_id_and_never_page_content_or_the_key(
    clock: Clock, page: FakePage, caplog: pytest.LogCaptureFixture
) -> None:
    page.html = "<html><body>very-secret-content</body></html>"
    api = FakeApi(respond(202, DONE))
    with caplog.at_level(logging.INFO, logger="selfheal_client"):
        make_client(api, clock).heal(page, **heal_args())
    records = [r for r in caplog.records if r.name == "selfheal_client"]
    assert [r.getMessage() for r in records] == ["heal_submitted", "heal_done"]
    assert all(getattr(r, "trace_id", None) == TRACE for r in records)
    dump = " ".join(f"{r.getMessage()} {r.__dict__}" for r in records)
    assert KEY not in dump and "very-secret-content" not in dump and ".new-balance" not in dump


def test_job_status_enum_matches_the_api_strings() -> None:
    assert {s.value for s in JobStatus} >= {"QUEUED", "RUNNING", "SUCCEEDED", "HEALED", "FAILED"}


def test_an_element_hidden_by_css_is_not_a_usable_selector(clock: Clock) -> None:
    page = FakePage(clock, {".new-balance": ["R$ 1,00"]})
    page.hidden.add(".new-balance")
    with pytest.raises(SelectorNotUsableError):
        make_client(FakeApi(respond(202, DONE)), clock, live_wait_s=0).heal(page, **heal_args())
