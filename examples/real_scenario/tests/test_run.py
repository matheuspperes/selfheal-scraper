"""Unit tests for the scenario automation: no network, no Docker (httpx.MockTransport + fake runner)."""

import json
import logging
import subprocess
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import pytest
import run
from selfheal_contracts import EventType, JobEvent, JobRequest, JobStatus

JOB_ID = "01JABCDEFGHJKMNPQRSTVWXYZ0"
TRACE = "a" * 32
NOW = "2026-01-01T00:00:00Z"
ENV = {"SELFHEAL_API_URL": "http://api.test", "SELFHEAL_API_KEY": "k-test"}


def job_body(status: str, *, healed: list[str] | None = None, error: bool = False) -> dict[str, Any]:
    request = run.build_job_request(run.SCENARIOS["rotate"], "scenario-test-r0001").model_dump(mode="json")
    body: dict[str, Any] = {
        "schema_version": "1.0", "job_id": JOB_ID, "trace_id": TRACE, "status": status, "request": request,
        "created_at": NOW, "updated_at": NOW, "version": 1,
    }  # fmt: skip
    if status in ("SUCCEEDED", "HEALED"):
        body["result"] = {"data": {"title": "x"}, "healed_fields": healed or []}
    if error:
        body["error"] = {"code": "SELECTOR_BROKEN", "message": "boom"}
    return body


def event(kind: str, seq: int = 0, **payload: Any) -> dict[str, Any]:
    return {"schema_version": "1.0", "job_id": JOB_ID, "trace_id": TRACE, "seq": seq, "type": kind, "ts": NOW,
            "payload": payload}  # fmt: skip


def make_api(handler: Callable[[httpx.Request], httpx.Response]) -> run.ApiClient:
    return run.ApiClient("http://api.test/", "k-test", httpx.Client(transport=httpx.MockTransport(handler)))


def make_cfg(name: str = "rotate", **overrides: Any) -> run.Config:
    base: dict[str, Any] = {
        "scenario": run.SCENARIOS[name], "api_url": "http://api.test", "api_key": "k", "demo_admin_url": "http://demo",
        "interval_s": 0.0, "rounds": 2, "rotate_every_s": 300, "seed": True, "job_timeout_s": 5.0,
    }  # fmt: skip
    return run.Config(**{**base, **overrides})


# --------------------------------------------------------------------------- config
def test_resolve_config_defaults_for_rotate() -> None:
    cfg = run.resolve_config(["--scenario", "rotate"], ENV, {})
    assert (cfg.rounds, cfg.interval_s, cfg.rotate_every_s, cfg.seed) == (8, 60.0, 300, True)
    assert cfg.demo_admin_url == "http://localhost:8080"
    assert cfg.api_url == "http://api.test"
    assert "k-test" not in repr(cfg)


def test_resolve_config_real_defaults_and_flags_win_over_env() -> None:
    argv = [
        "--scenario",
        "real",
        "--api-url",
        "http://flag",
        "--api-key",
        "kk",
        "--no-seed",
        "--demo-admin-url",
        "http://d",
    ]
    cfg = run.resolve_config(argv, ENV, {})
    assert (cfg.rounds, cfg.api_url, cfg.api_key, cfg.seed, cfg.demo_admin_url) == (
        3,
        "http://flag",
        "kk",
        False,
        "http://d",
    )


def test_demo_url_resolution_order() -> None:
    port = run.resolve_config(["--scenario", "real"], {**ENV, "DEMO_TARGET_PORT": "9090"}, {})
    assert port.demo_admin_url == "http://localhost:9090"
    env_url = run.resolve_config(["--scenario", "real"], {**ENV, "SELFHEAL_DEMO_URL": "http://x:1"}, {})
    assert env_url.demo_admin_url == "http://x:1"


def test_dotenv_is_used_when_env_is_empty() -> None:
    cfg = run.resolve_config(["--scenario", "real"], {}, {"SELFHEAL_API_URL": "http://dot", "SELFHEAL_API_KEY": "kd"})
    assert (cfg.api_url, cfg.api_key) == ("http://dot", "kd")


def test_missing_api_url_and_key_are_clear_errors() -> None:
    with pytest.raises(run.ConfigError, match="API URL missing"):
        run.resolve_config(["--scenario", "real"], {"SELFHEAL_API_KEY": "k"}, {})
    with pytest.raises(run.ConfigError, match="API key missing"):
        run.resolve_config(["--scenario", "real"], {"SELFHEAL_API_URL": "http://a"}, {})


@pytest.mark.parametrize("value", ["5", "86401", "-1"])
def test_rotate_every_out_of_range(value: str) -> None:
    with pytest.raises(run.ConfigError, match="--rotate-every-s"):
        run.resolve_config(["--scenario", "rotate", "--rotate-every-s", value], ENV, {})


def test_rotate_every_zero_is_allowed_and_ignored_for_real() -> None:
    assert run.resolve_config(["--scenario", "rotate", "--rotate-every-s", "0"], ENV, {}).rotate_every_s == 0
    assert run.resolve_config(["--scenario", "real", "--rotate-every-s", "1"], ENV, {}).scenario.name == "real"


@pytest.mark.parametrize("argv", [[], ["--scenario", "x"], ["--scenario", "real", "--rounds", "0"],
                                   ["--scenario", "real", "--interval-s", "-1"]])  # fmt: skip
def test_invalid_arguments_exit(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        run.resolve_config(argv, ENV, {})


def test_read_dotenv(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("# c\nA=1\nB='two' # note\n\nbad line\nC=\n", encoding="utf-8")
    assert run.read_dotenv(path) == {"A": "1", "B": "two", "C": ""}
    assert run.read_dotenv(tmp_path / "missing") == {}


# --------------------------------------------------------------------------- request building
@pytest.mark.parametrize("name", ["rotate", "real"])
def test_build_job_request_matches_contract(name: str) -> None:
    scenario = run.SCENARIOS[name]
    request = run.build_job_request(scenario, run.make_idempotency_key("abc123", 3))
    again = JobRequest.model_validate(request.model_dump(mode="json"))
    assert again == request
    assert request.idempotency_key == "scenario-abc123-r0003"
    assert request.target.domain == scenario.domain


def test_real_scenario_job_shape() -> None:
    request = run.build_job_request(run.SCENARIOS["real"], "scenario-abc123-r0001")
    assert request.target.render_mode.value == "browser"
    assert [(f.name, f.type.value) for f in request.extraction_spec.fields] == [
        ("title", "string"), ("price", "decimal"), ("availability", "string"),
    ]  # fmt: skip


def test_seeds_file_has_one_wrong_selector_per_field() -> None:
    entries = json.loads(run.SEEDS_BOOKS_FILE.read_text(encoding="utf-8"))
    assert {e["field"] for e in entries} == {n for n, _ in run.SCENARIOS["real"].fields}
    assert {e["domain"] for e in entries} == {"books.toscrape.com"}


# --------------------------------------------------------------------------- API client
def test_api_client_roundtrip_and_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json=job_body("QUEUED"))
        return httpx.Response(200, json=job_body("QUEUED"))

    api = make_api(handler)
    created = api.create_job(run.build_job_request(run.SCENARIOS["rotate"], "scenario-test-r0001"))
    assert created.job_id == JOB_ID and created.status is JobStatus.QUEUED
    assert api.get_job(JOB_ID).trace_id == TRACE
    assert all(r.headers["x-api-key"] == "k-test" for r in seen)
    assert str(seen[0].url) == "http://api.test/jobs"
    api.close()


def test_list_events_follows_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("after") is None:
            return httpx.Response(200, json={"events": [event("JOB_STARTED")], "next_after": "EVT#1"})
        assert request.url.params["after"] == "EVT#1"
        return httpx.Response(200, json={"events": [event("JOB_SUCCEEDED", 1)], "next_after": None})

    events = make_api(handler).list_events(JOB_ID)
    assert [e.type for e in events] == [EventType.JOB_STARTED, EventType.JOB_SUCCEEDED]


def test_list_events_stops_on_tail_cursor() -> None:
    """The real API echoes `after` back on the last page (tail cursor): this must not loop forever."""
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("after")
        calls.append(after)
        if after is None:
            return httpx.Response(200, json={"events": [event("JOB_STARTED")], "next_after": "EVT#1"})
        return httpx.Response(200, json={"events": [], "next_after": after})

    events = make_api(handler).list_events(JOB_ID)
    assert [e.type for e in events] == [EventType.JOB_STARTED]
    assert calls == [None, "EVT#1"]


def test_api_errors_are_domain_errors() -> None:
    api = make_api(lambda r: httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "no"}}))
    with pytest.raises(run.ApiError, match="UNAUTHORIZED") as info:
        api.get_job(JOB_ID)
    assert info.value.status == 401
    assert "k-test" not in str(info.value)

    text_error = make_api(lambda r: httpx.Response(502, text="bad gateway"))
    with pytest.raises(run.ApiError, match="bad gateway"):
        text_error.metrics()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(run.ApiError, match="ConnectError"):
        make_api(boom).get_job(JOB_ID)


def test_api_rejects_malformed_payloads() -> None:
    with pytest.raises(run.ApiError, match="unexpected job payload"):
        make_api(lambda r: httpx.Response(200, json={"nope": 1})).get_job(JOB_ID)
    with pytest.raises(run.ApiError, match="not JSON"):
        make_api(lambda r: httpx.Response(200, text="<html>")).get_job(JOB_ID)
    with pytest.raises(run.ApiError, match="unexpected metrics"):
        make_api(lambda r: httpx.Response(200, json=[1])).metrics()


# --------------------------------------------------------------------------- polling
def test_wait_for_terminal_polls_until_done() -> None:
    statuses = iter(["QUEUED", "RUNNING", "HEALED"])
    sleeps: list[float] = []
    api = make_api(lambda r: httpx.Response(200, json=job_body(next(statuses), healed=["title"])))
    job = run.wait_for_terminal(api, JOB_ID, timeout_s=60, poll_s=1.5, sleep=sleeps.append)
    assert job.status is JobStatus.HEALED
    assert sleeps == [1.5, 1.5]


def test_wait_for_terminal_times_out() -> None:
    api = make_api(lambda r: httpx.Response(200, json=job_body("RUNNING")))
    ticks = iter([0.0, 1.0, 100.0])
    with pytest.raises(run.JobTimeoutError, match="RUNNING"):
        run.wait_for_terminal(api, JOB_ID, timeout_s=10, sleep=lambda s: None, clock=lambda: next(ticks))


def test_wait_for_terminal_accepts_failed() -> None:
    api = make_api(lambda r: httpx.Response(200, json=job_body("FAILED", error=True)))
    assert run.wait_for_terminal(api, JOB_ID, timeout_s=1).status is JobStatus.FAILED


# --------------------------------------------------------------------------- events and formatting
def test_summarize_events_detects_llm_and_sums_tokens() -> None:
    raw = [
        event("CACHE_MISS"),
        event("HEAL_ATTEMPT", 1, field="title", tokens_in=100, tokens_out=20, outcome="invalid_output"),
        event("HEAL_ATTEMPT", 2, field="title", tokens_in=110, tokens_out="bad", outcome="proposed"),
        event("SELECTOR_PROMOTED", 3, field="title"),
        event("SELECTOR_PROMOTED", 4),
    ]
    summary = run.summarize_events([JobEvent.model_validate(e) for e in raw])
    assert (summary.llm_calls, summary.tokens_in, summary.tokens_out, summary.tokens) == (2, 210, 20, 230)
    assert summary.promoted_fields == ("title", "?")
    assert summary.cache_hit is False


def test_summarize_events_cache_hit_without_llm() -> None:
    summary = run.summarize_events([JobEvent.model_validate(event("CACHE_HIT", field="title"))])
    assert summary.cache_hit and summary.llm_calls == 0 and summary.tokens == 0


def test_format_round_line_variants() -> None:
    healed = run.RoundReport(2, 10, "v2", "HEALED", ("title", "price"), run.EventSummary(1, 900, 100), 12.34)
    assert run.format_round_line(healed) == (
        "round  2/10  layout=v2  status=HEALED  healed=[title,price]  llm=yes  tokens=1000  12.3s"
    )
    cached = run.RoundReport(1, 3, None, "SUCCEEDED", (), run.EventSummary(cache_hit=True), 1.0)
    assert run.format_round_line(cached) == "round 1/3  status=SUCCEEDED  healed=[]  llm=no  tokens=0  cache=hit  1.0s"
    failed = run.RoundReport(1, 3, "v1", "ERROR", (), run.EventSummary(), 0.5, error="boom")
    assert run.format_round_line(failed) == "round 1/3  layout=v1  status=ERROR  error=boom  0.5s"


def test_format_summary_handles_missing_values() -> None:
    lines = run.format_summary({})
    assert any("mttr" in line and "n/a" in line for line in lines)
    full = run.format_summary(
        {
            "jobs": {"total": 3, "by_status": {"HEALED": 1}},
            "selector_healing": {
                "mttr_seconds": {"mean": 4.2, "p95": 9.0, "samples": 2},
                "success_rate": 1.0,
                "ai_avoided_ratio": 0.5,
            },
            "tokens": {"llm_total": 1234},
            "cache": {"hit_rate": 0.75},
        }
    )
    text = "\n".join(full)
    for expected in ("mean 4.2s", "p95 9.0s", "1.0", "0.5", "1234", "0.75"):
        assert expected in text


# --------------------------------------------------------------------------- demo admin
def test_demo_admin_calls() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={"version": "v2"})

    admin = run.DemoAdmin("http://demo/", httpx.Client(transport=httpx.MockTransport(handler)))
    admin.set_layout("v1")
    admin.set_rotation(300)
    assert admin.get_layout() == "v2"
    assert seen[0] == ("POST", "/admin/layout", b'{"version":"v1"}')
    assert seen[1][:2] == ("POST", "/admin/rotation") and json.loads(seen[1][2]) == {"every_s": 300}
    admin.close()


def test_demo_admin_error() -> None:
    admin = run.DemoAdmin("http://demo", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    with pytest.raises(run.ApiError, match="404"):
        admin.set_rotation(10)


# --------------------------------------------------------------------------- seeding
def test_seed_command_rotate_is_default_seed_with_force() -> None:
    command = run.build_seed_command(run.SCENARIOS["rotate"])
    assert command[:7] == ["docker", "compose", "--profile", "worker", "run", "--rm", "--no-deps"]
    assert command[-6:] == ["--entrypoint", "python", "worker", "-m", "worker.seed", "--force"]
    assert "-v" not in command


def test_seed_command_real_mounts_the_file() -> None:
    command = run.build_seed_command(run.SCENARIOS["real"])
    assert f"{run.SEEDS_BOOKS_FILE}:/seeds/seeds.books.json:ro" in command
    assert command[-4:] == ["worker.seed", "--file", "/seeds/seeds.books.json", "--force"]
    assert command.index("-v") < command.index("--entrypoint")


def test_run_seed_success_and_failures() -> None:
    calls: list[Any] = []

    def ok(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "created x\nseed done\n", "")

    run.run_seed(run.SCENARIOS["real"], runner=ok)
    assert calls[0][1]["cwd"] == run.REPO_ROOT and calls[0][1]["check"] is False

    def bad(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 3, "", "no such service")

    with pytest.raises(run.SeedError, match="no such service"):
        run.run_seed(run.SCENARIOS["rotate"], runner=bad)

    def missing(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    with pytest.raises(run.SeedError, match="cannot run docker"):
        run.run_seed(run.SCENARIOS["rotate"], runner=missing)


# --------------------------------------------------------------------------- scenario loop
class FakeSite:
    """API + demo-target admin behind one MockTransport."""

    def __init__(self, statuses: list[str], *, metrics_ok: bool = True) -> None:
        self.statuses = iter(statuses)
        self.current = "QUEUED"
        self.calls: list[str] = []
        self.keys: list[str] = []
        self.metrics_ok = metrics_ok

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if path == "/jobs":
            self.keys.append(json.loads(request.content)["idempotency_key"])
            self.current = next(self.statuses)
            return httpx.Response(202, json=job_body("QUEUED"))
        if path.endswith("/events"):
            events = [event("HEAL_ATTEMPT", tokens_in=10, tokens_out=5)] if self.current == "HEALED" else []
            return httpx.Response(200, json={"events": events, "next_after": None})
        if path.startswith("/jobs/"):
            return httpx.Response(
                200, json=job_body(self.current, healed=["title"] if self.current == "HEALED" else [])
            )
        if path == "/metrics/summary":
            if not self.metrics_ok:
                return httpx.Response(500, text="down")
            return httpx.Response(200, json={"selector_healing": {"success_rate": 1.0}})
        return httpx.Response(200, json={"version": "v2"})

    def clients(self) -> tuple[run.ApiClient, run.DemoAdmin]:
        transport = httpx.MockTransport(self.handler)
        return (
            run.ApiClient("http://api.test", "k", httpx.Client(transport=transport)),
            run.DemoAdmin("http://demo", httpx.Client(transport=transport)),
        )


def test_run_scenario_rotate_full_flow() -> None:
    site = FakeSite(["SUCCEEDED", "HEALED"])
    api, admin = site.clients()
    lines: list[str] = []
    seeded: list[str] = []
    sleeps: list[float] = []
    code = run.run_scenario(
        make_cfg(interval_s=7.0),
        api,
        admin,
        seeder=lambda s: seeded.append(s.name),
        sleep=sleeps.append,
        out=lines.append,
    )
    assert code == 0 and seeded == ["rotate"]
    assert sleeps.count(7.0) == 1  # between rounds only, never after the last one
    assert len(set(site.keys)) == 2  # unique idempotency key per round
    text = "\n".join(lines)
    assert "status=SUCCEEDED" in text and "status=HEALED" in text and "healed=[title]" in text
    assert "layout=v2" in text and "llm=yes" in text and "tokens=15" in text
    assert "success rate     1.0" in text
    assert site.calls.count("POST /admin/rotation") == 2  # start and final stop (every_s=0)


def test_run_scenario_real_skips_admin_and_seed_when_disabled() -> None:
    site = FakeSite(["HEALED", "SUCCEEDED"])
    api, _ = site.clients()
    lines: list[str] = []
    seeded: list[str] = []
    code = run.run_scenario(
        make_cfg("real", seed=False),
        api,
        None,
        seeder=lambda s: seeded.append(s.name),
        sleep=lambda s: None,
        out=lines.append,
    )
    assert code == 0 and seeded == []
    assert not any("/admin" in c for c in site.calls)
    assert all("layout=" not in line for line in lines[:2])


def test_run_scenario_reports_round_errors_and_summary_failure() -> None:
    site = FakeSite(["RUNNING", "SUCCEEDED"], metrics_ok=False)
    api, admin = site.clients()
    lines: list[str] = []
    cfg = make_cfg(job_timeout_s=0.0)
    code = run.run_scenario(cfg, api, admin, seeder=lambda s: None, sleep=lambda s: None, out=lines.append)
    assert code == 1
    assert any("status=ERROR" in line and "still RUNNING" in line for line in lines)
    assert any("could not fetch /metrics/summary" in line for line in lines)


def test_run_scenario_keyboard_interrupt_prints_summary_and_stops_rotation() -> None:
    site = FakeSite(["SUCCEEDED"])
    api, admin = site.clients()
    lines: list[str] = []

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    code = run.run_scenario(make_cfg(), api, admin, seeder=lambda s: None, sleep=interrupt, out=lines.append)
    assert code == 0
    assert any("interrupted" in line for line in lines)
    assert any("metrics" in line for line in lines)
    assert site.calls[-2:] == ["POST /admin/rotation", "GET /metrics/summary"]


def test_rotation_stop_failure_is_only_logged() -> None:
    admin = run.DemoAdmin("http://demo", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    run._stop_rotation(make_cfg(), admin)  # must not raise
    run._stop_rotation(make_cfg("real"), admin)
    run._stop_rotation(make_cfg(), None)


def test_rotate_requires_admin_client() -> None:
    site = FakeSite([])
    api, _ = site.clients()
    with pytest.raises(run.ConfigError):
        run.run_scenario(make_cfg(seed=False), api, None, out=lambda s: None)


def test_run_round_tolerates_unknown_layout() -> None:
    site = FakeSite(["SUCCEEDED"])
    transport = httpx.MockTransport(lambda r: httpx.Response(500) if r.url.path == "/admin/layout" else site.handler(r))
    api = run.ApiClient("http://api.test", "k", httpx.Client(transport=transport))
    admin = run.DemoAdmin("http://demo", httpx.Client(transport=transport))
    report = run.run_round(make_cfg(), api, admin, "rid", 1, sleep=lambda s: None)
    assert report.layout is None and report.status == "SUCCEEDED" and report.job_id == JOB_ID


def test_failed_job_reports_error_code() -> None:
    site = FakeSite(["FAILED"])
    transport = httpx.MockTransport(
        lambda r: (
            httpx.Response(200, json=job_body("FAILED", error=True))
            if r.method == "GET" and r.url.path.startswith("/jobs/") and not r.url.path.endswith("/events")
            else site.handler(r)
        )
    )
    api = run.ApiClient("http://api.test", "k", httpx.Client(transport=transport))
    report = run.run_round(make_cfg(), api, None, "rid", 1, sleep=lambda s: None)
    assert report.status == "FAILED" and report.error == "SELECTOR_BROKEN"


# --------------------------------------------------------------------------- logging and main
def test_json_logs_carry_trace_id() -> None:
    stream = StringIO()
    run.configure_logging(stream)
    run.log_event("hello", trace_id="t" * 32, answer=42)
    run.log_event("no_trace", level=logging.WARNING)
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert first["trace_id"] == "t" * 32 and first["answer"] == 42 and first["event"] == "hello"
    assert second["trace_id"] == run.RUN_TRACE_ID and second["level"] == "WARNING"


def test_main_config_error_returns_2(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(run, "read_dotenv", lambda path: {})
    assert run.main(["--scenario", "real"], {}) == 2
    assert "API URL missing" in capsys.readouterr().err


def test_main_runs_with_patched_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(cfg: run.Config, api: run.ApiClient, admin: run.DemoAdmin | None) -> int:
        captured.update(cfg=cfg, admin=admin)
        return 0

    monkeypatch.setattr(run, "run_scenario", fake_run)
    monkeypatch.setattr(run, "read_dotenv", lambda path: {})
    assert run.main(["--scenario", "rotate"], ENV) == 0
    assert captured["admin"] is not None
    assert run.main(["--scenario", "real"], ENV) == 0
    assert captured["admin"] is None


def test_main_domain_error_returns_1(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def failing(cfg: run.Config, api: run.ApiClient, admin: run.DemoAdmin | None) -> int:
        raise run.SeedError("seed exploded")

    monkeypatch.setattr(run, "run_scenario", failing)
    monkeypatch.setattr(run, "read_dotenv", lambda path: {})
    assert run.main(["--scenario", "real"], ENV) == 1
    assert "seed exploded" in capsys.readouterr().err
