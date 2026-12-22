"""Unit tests of the authenticated workflow: no network, no browser, no Docker (fakes + httpx.MockTransport)."""

import io
import json
import logging
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import run
from selfheal_client import HealOutcome, SelfHealClient, SelfHealError

from tests.fakes import API_KEY, JOB_ID, TRACE, FakeDemo, FakeIngest, FakeSite, make_client

ENV = {"SELFHEAL_API_URL": "https://api.test", "SELFHEAL_API_KEY": API_KEY}
BASE = "http://demo.test"
NO_DOTENV = Path("/nonexistent/.env")  # the tests never read the real .env


def config(**overrides: Any) -> run.Config:
    values: dict[str, Any] = {
        "api_url": "https://api.test",
        "api_key": API_KEY,
        "demo_url": BASE,
        "headed": False,
        "heal_timeout_s": 5.0,
    }
    return run.Config(**{**values, **overrides})


class Rig:
    def __init__(self, *, layout: str = "v1", ingest: FakeIngest | None = None) -> None:
        self.demo = FakeDemo(layout)
        self.site = FakeSite(self.demo)
        self.ingest = ingest or FakeIngest()
        self.lines: list[str] = []

    def workflow(self) -> run.Workflow:
        return run.Workflow(
            config(), self.demo.admin(), make_client(self.ingest), self.site, self.site.cookie, self.lines.append
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


# ------------------------------------------------------------------ the workflow
def test_the_happy_path_logs_in_once_heals_after_the_layout_change_and_restores_the_layout() -> None:
    rig = Rig(layout="v2")  # the demo-target was left on v2: the run forces v1 and puts v2 back at the end
    assert rig.workflow().run() == []
    assert rig.demo.layouts_set == ["v1", "v2", "v2"]
    assert rig.demo.layout == "v2" and rig.demo.logins == 1
    assert len(rig.ingest.posts) == 2  # one heal per field, only after the layout switch
    for post in rig.ingest.posts:
        assert post["target"]["render_mode"] == "snapshot" and post["target"]["domain"] == "demo.test"
        assert post["extraction_spec"]["fields"][0]["expect"]["pattern"]
    assert rig.site.actions[:6] == [
        f"goto {BASE}/login", "fill input[name=username]", "fill input[name=password]", "click button[type=submit]",
        f"wait {BASE}/account", "click a.go-statement",
    ]  # fmt: skip
    assert "R$ 1.234,56" in rig.text and "R$ 245,50" in rig.text
    assert rig.text.count("YES") == 2 and f"job={JOB_ID}" in rig.text
    assert rig.text.count("no   (current selector worked)") == 4  # 2 fields before the switch, 2 after the heal
    assert "logins performed by this run: 1   session cookie unchanged: True" in rig.text


def test_a_store_that_already_holds_the_selectors_needs_no_llm_call() -> None:
    rig = Rig(ingest=FakeIngest(healed=False))  # second run: the stored selectors already fit layout v2
    assert rig.workflow().run() == []
    assert "shared store, no LLM call" in rig.text and "YES" not in rig.text
    assert len(rig.ingest.posts) == 2


def test_the_layout_is_restored_when_the_workflow_fails() -> None:
    rig = Rig(ingest=FakeIngest(status=422))
    with pytest.raises(SelfHealError):
        rig.workflow().run()
    assert rig.demo.layout == "v1" and rig.demo.layouts_set[-2:] == ["v2", "v1"]


def test_a_second_login_fails_the_expectations() -> None:
    rig = Rig()
    rig.site.relogin_on_reload = True
    failures = rig.workflow().run()
    assert any("exactly 1 login" in f for f in failures) and any("cookie" in f for f in failures)
    assert "EXPECTATION FAILED" in rig.text


def test_selectors_that_did_not_break_are_reported() -> None:
    rig = Rig()
    rig.site.breaks_selectors = False
    failures = rig.workflow().run()
    assert any("expected a heal, got none" in f for f in failures)
    assert rig.ingest.posts == []


def test_a_wrong_value_fails_the_expectations() -> None:
    rig = Rig()
    rig.site.wrong_value = True
    assert any("unexpected value" in f for f in rig.workflow().run())


def test_rotation_must_be_off() -> None:
    rig = Rig()
    rig.demo.rotating = True
    with pytest.raises(run.DemoError, match="rotating"):
        rig.workflow().run()
    assert rig.demo.layouts_set == []


def test_a_failed_restore_is_reported_but_does_not_hide_the_result(caplog: pytest.LogCaptureFixture) -> None:
    rig = Rig()
    workflow = rig.workflow()
    original_restore = workflow._restore

    def failing_restore(layout: str) -> None:
        rig.demo.fail_set_layout = True
        original_restore(layout)

    workflow._restore = failing_restore  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger="authwf"):
        assert workflow.run() == []
    assert "could not restore the demo-target layout" in rig.text


def test_an_unknown_original_layout_is_restored_as_v1() -> None:
    rig = Rig(layout="weird")
    rig.workflow().run()
    assert rig.demo.layout == "v1"


# ------------------------------------------------------------------ reports
def test_heal_labels() -> None:
    assert run.heal_label(None).startswith("no")
    llm = HealOutcome({"balance": ".b"}, ("balance",), "J1", "T1", 1.0, ("balance",))
    assert run.heal_label(llm).startswith("YES") and "J1" in run.heal_label(llm)
    reused = HealOutcome({"balance": ".b"}, ("balance",), "J2", "T2", 1.0, ())
    assert run.heal_label(reused).startswith("no") and "reused" in run.heal_label(reused)
    stored = HealOutcome({"balance": ".b"}, (), "J3", "T3", 1.0, ())
    assert run.heal_label(stored).startswith("no") and "reused" not in run.heal_label(stored)
    reading = run.Reading("balance", "R$ 1,00", None, 0.25)
    assert run.format_reading(reading).endswith("0.2s") or run.format_reading(reading).endswith("0.3s")


# ------------------------------------------------------------------ configuration
def test_config_precedence_is_flag_then_environment_then_dotenv() -> None:
    dotenv = {"SELFHEAL_API_URL": "https://dotenv.test", "SELFHEAL_API_KEY": "dotenv-key", "DEMO_TARGET_PORT": "9000"}
    cfg = run.resolve_config([], {"SELFHEAL_API_URL": "https://env.test"}, dotenv)
    assert (cfg.api_url, cfg.api_key, cfg.demo_url) == ("https://env.test", "dotenv-key", "http://localhost:9000")
    flagged = run.resolve_config(["--api-url", "https://flag.test", "--demo-url", "http://d:1/", "--headed"], ENV, {})
    assert flagged.api_url == "https://flag.test" and flagged.demo_url == "http://d:1" and flagged.headed
    assert flagged.domain == "d" and API_KEY not in repr(flagged)


def test_default_demo_url_and_heal_timeout() -> None:
    cfg = run.resolve_config([], ENV, {})
    assert cfg.demo_url == "http://localhost:8080" and cfg.heal_timeout_s == 90.0 and not cfg.headed


@pytest.mark.parametrize(
    ("argv", "env", "message"),
    [
        ([], {"SELFHEAL_API_KEY": "k"}, "API URL missing"),
        ([], {"SELFHEAL_API_URL": "https://x"}, "API key missing"),
        (["--demo-url", "nonsense"], ENV, "no host"),
    ],
)
def test_configuration_errors(argv: list[str], env: dict[str, str], message: str) -> None:
    with pytest.raises(run.ConfigError, match=message):
        run.resolve_config(argv, env, {})


def test_heal_timeout_must_be_positive() -> None:
    with pytest.raises(SystemExit):
        run.resolve_config(["--heal-timeout-s", "0"], ENV, {})


def test_read_dotenv(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# c\nA=1\nB='two' # note\nbroken\n\nC=\n", encoding="utf-8")
    assert run.read_dotenv(env_file) == {"A": "1", "B": "two", "C": ""}
    assert run.read_dotenv(tmp_path / "missing") == {}


# ------------------------------------------------------------------ the demo-target admin client
def admin_with(handler: Any) -> run.DemoAdmin:
    return run.DemoAdmin("http://demo.test/", httpx.Client(transport=httpx.MockTransport(handler)))


def test_demo_admin_errors_are_domain_errors() -> None:
    with pytest.raises(run.DemoError, match="HTTP 500"):
        admin_with(lambda _r: httpx.Response(500)).layout()
    with pytest.raises(run.DemoError, match="unexpected payload"):
        admin_with(lambda _r: httpx.Response(200, json=[1])).logins()

    def refuse(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(run.DemoError, match="ConnectError"):
        admin_with(refuse).rotating()
    admin_with(lambda _r: httpx.Response(200, json={})).close()


# ------------------------------------------------------------------ main
def fake_session(rig: Rig) -> Any:
    @contextmanager
    def session(headed: bool) -> Any:
        yield rig.site, rig.site.cookie

    return session


def call_main(rig: Rig, argv: list[str] | None = None, env: dict[str, str] | None = None) -> tuple[int, str]:
    lines: list[str] = []
    code = run.main(
        argv or [],
        ENV if env is None else env,
        session=fake_session(rig),
        out=lines.append,
        make_client=lambda _cfg: make_client(rig.ingest),
        make_admin=lambda _cfg: rig.demo.admin(),
        dotenv_path=NO_DOTENV,
    )
    return code, "\n".join(lines)


def test_main_returns_0_and_prints_the_result() -> None:
    code, text = call_main(Rig())
    assert code == 0 and "result: OK" in text and API_KEY not in text


def test_main_returns_1_when_an_expectation_fails() -> None:
    rig = Rig()
    rig.site.relogin_on_reload = True
    code, text = call_main(rig)
    assert code == 1 and "result: FAILED" in text


def test_main_returns_1_on_a_client_or_demo_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, _ = call_main(Rig(ingest=FakeIngest(status=401)))
    assert code == 1
    err = capsys.readouterr().err
    assert "error:" in err and API_KEY not in err
    rotating = Rig()
    rotating.demo.rotating = True
    assert call_main(rotating)[0] == 1


def test_main_returns_2_on_a_configuration_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert call_main(Rig(), env={})[0] == 2
    assert "API URL missing" in capsys.readouterr().err


def test_the_default_factories_build_real_clients() -> None:
    cfg = config()
    with SelfHealClient(cfg.api_url, cfg.api_key) as client:
        assert API_KEY not in repr(client)
    run.DemoAdmin(cfg.demo_url).close()


# ------------------------------------------------------------------ logs
def test_json_logs_carry_a_trace_id_and_no_secrets() -> None:
    stream = io.StringIO()
    run.configure_logging(stream)
    run.log_event("something", detail="x")
    logging.getLogger("selfheal_client").info(
        "heal_submitted", extra={"job_id": JOB_ID, "trace_id": TRACE, "healed": 1, "field_count": 1}
    )
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert first["event"] == "something" and first["detail"] == "x" and first["trace_id"] == run.RUN_TRACE_ID
    assert second["trace_id"] == TRACE and second["job_id"] == JOB_ID and second["field_count"] == 1
    assert API_KEY not in stream.getvalue()


def test_browser_session_type_matches_the_main_parameter() -> None:
    assert isinstance(fake_session(Rig())(False), AbstractContextManager)
