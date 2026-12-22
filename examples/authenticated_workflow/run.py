"""Authenticated workflow: heal a selector on a page behind a login, in the SAME browser session.

A Playwright script logs in to the demo-target (a fictitious bank), clicks through to the account statement and reads
two values with selectors of its own. While it is still logged in, the demo-target switches to layout v2, so those
selectors break. The script then asks selfheal (snapshot mode: it sends the HTML of its own page, never credentials or
cookies) for new selectors, validates them on the live page and keeps going, without logging in again.

Needs the stack up, an API URL and key, and Playwright with Chromium. See README.md in this directory.
"""

import argparse
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol, TextIO
from urllib.parse import urlsplit

# Lets `python examples/authenticated_workflow/run.py` work without installing the packages.
sys.path.append(str(Path(__file__).resolve().parents[2] / "packages" / "contracts" / "python"))
sys.path.append(str(Path(__file__).resolve().parents[2] / "packages" / "client"))

import httpx
from selfheal_client import (
    Field,
    HealOutcome,
    PageLike,
    PageReader,
    SelfHealClient,
    SelfHealError,
)
from selfheal_contracts import FieldType

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
ENV_API_URL: Final = "SELFHEAL_API_URL"
ENV_API_KEY: Final = "SELFHEAL_API_KEY"
ENV_DEMO_URL: Final = "SELFHEAL_DEMO_URL"
ENV_DEMO_PORT: Final = "DEMO_TARGET_PORT"

# Fictitious credentials, printed on the demo-target's own login page.
DEMO_USER: Final = "demo"
DEMO_PASSWORD: Final = "demo1234"  # noqa: S105
SESSION_COOKIE: Final = "demo_session"
PAGE_TYPE: Final = "statement"
PATTERN: Final = r"^R\$\s*[0-9.]+,[0-9]{2}$"
# One more than the default: on identical cards the validator's hint ("match 2 of 4 is next to the label") reaches
# the LLM only after its second proposal, so a third attempt lets the LLM use it.
HEAL_ATTEMPTS: Final = 3

# The selectors this script "owns" (written for layout v1). Layout v2 breaks them.
BALANCE: Final = Field(
    "balance",
    ".summary .row:nth-child(2) .v",
    FieldType.DECIMAL,
    description="Current account balance (the row labelled Saldo), not the credit limit or the investments",
    pattern=PATTERN,
    near_text="Saldo",
)
SECOND_INSTALLMENT: Final = Field(
    "second_installment",
    ".list .item:nth-child(2) .v",
    FieldType.DECIMAL,
    description="Amount of the second instalment, in the order the instalments are listed (Parcelas)",
    pattern=PATTERN,
)
FIELDS: Final = (BALANCE, SECOND_INSTALLMENT)
# What the demo-target shows (fictitious figures), in either layout.
EXPECTED: Final = {"balance": "R$ 1.234,56", "second_installment": "R$ 245,50"}

log = logging.getLogger("authwf")


# --------------------------------------------------------------------------- domain errors
class ScenarioError(Exception):
    """Base class of every expected failure of this script."""


class ConfigError(ScenarioError):
    """Missing or invalid configuration."""


class DemoError(ScenarioError):
    """The demo-target (admin API or pages) answered with an error or could not be reached."""


# --------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class Config:
    api_url: str
    api_key: str = field(repr=False)
    demo_url: str
    headed: bool
    heal_timeout_s: float

    @property
    def domain(self) -> str:
        return urlsplit(self.demo_url).hostname or ""


def read_dotenv(path: Path) -> dict[str, str]:
    """Minimal `.env` reader (KEY=value, comments, optional quotes). Never overrides the real environment."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.split(" #", 1)[0].strip().strip("'\"")
    return values


def resolve_setting(flag: str | None, name: str, env: Mapping[str, str], dotenv: Mapping[str, str]) -> str:
    """Precedence: flag > environment > .env."""
    for candidate in (flag, env.get(name), dotenv.get(name)):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def positive_float(text: str) -> float:
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--headed", action="store_true", help="show the browser window (default: headless)")
    parser.add_argument("--heal-timeout-s", type=positive_float, default=90.0, help="per heal call (90)")
    parser.add_argument("--api-url", help=f"ingest API base URL (default: ${ENV_API_URL})")
    parser.add_argument("--api-key", help=f"API key (default: ${ENV_API_KEY}; prefer the environment)")
    parser.add_argument("--demo-url", help=f"demo-target URL as the browser sees it (default: ${ENV_DEMO_URL})")
    return parser


def resolve_config(argv: Sequence[str], env: Mapping[str, str], dotenv: Mapping[str, str]) -> Config:
    args = build_parser().parse_args(argv)
    api_url = resolve_setting(args.api_url, ENV_API_URL, env, dotenv)
    if not api_url:
        raise ConfigError(
            f"API URL missing: pass --api-url or set {ENV_API_URL} "
            "(LocalStack: terraform -chdir=infra/terraform/envs/localstack output -raw function_url)"
        )
    api_key = resolve_setting(args.api_key, ENV_API_KEY, env, dotenv)
    if not api_key:
        raise ConfigError(f"API key missing: set {ENV_API_KEY} (environment or .env) or pass --api-key")
    port = resolve_setting(None, ENV_DEMO_PORT, env, dotenv) or "8080"
    demo_url = (resolve_setting(args.demo_url, ENV_DEMO_URL, env, dotenv) or f"http://localhost:{port}").rstrip("/")
    if not urlsplit(demo_url).hostname:
        raise ConfigError("the demo-target URL has no host")
    return Config(api_url, api_key, demo_url, args.headed, args.heal_timeout_s)


# --------------------------------------------------------------------------- demo-target admin
class DemoAdmin:
    """Client of the demo-target `/admin` endpoints (a lab target without authentication)."""

    def __init__(self, base_url: str, client: httpx.Client | None = None, *, timeout_s: float = 10.0) -> None:
        self._base = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout_s)

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self._client.request(method, self._base + path, json=body)
        except httpx.HTTPError as exc:
            raise DemoError(f"{method} {path} failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise DemoError(f"{method} {path}: HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise DemoError(f"{method} {path}: unexpected payload")
        return payload

    def layout(self) -> str:
        return str(self._call("GET", "/admin/layout").get("version", "?"))

    def set_layout(self, version: str) -> None:
        self._call("POST", "/admin/layout", {"version": version})

    def logins(self) -> int:
        return int(self._call("GET", "/admin/logins").get("logins", -1))

    def rotating(self) -> bool:
        return bool(self._call("GET", "/admin/rotation").get("enabled", False))


# --------------------------------------------------------------------------- the browser side
class SitePage(PageLike, Protocol):
    """What the workflow needs from a synchronous Playwright ``Page`` besides reading it."""

    def goto(self, url: str) -> object: ...

    def fill(self, selector: str, value: str) -> None: ...

    def click(self, selector: str) -> None: ...

    def wait_for_url(self, url: str) -> None: ...

    def reload(self) -> object: ...


@contextmanager
def browser_session(headed: bool) -> Iterator[tuple[SitePage, Callable[[], str | None]]]:  # pragma: no cover
    """A Chromium page plus a function returning its session cookie's value. Covered by the browser tests."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headed)
        try:
            context = browser.new_context()
            page = context.new_page()

            def session_cookie() -> str | None:
                return next((c["value"] for c in context.cookies() if c["name"] == SESSION_COOKIE), None)

            yield page, session_cookie
        finally:
            browser.close()


# --------------------------------------------------------------------------- the workflow
@dataclass(frozen=True)
class Reading:
    field: str
    text: str
    heal: HealOutcome | None
    elapsed_s: float


@dataclass
class Report:
    """Collects what happened; ``failures`` are the expectations that did not hold."""

    out: Callable[[str], None]
    failures: list[str] = field(default_factory=list)

    def expect(self, ok: bool, message: str) -> None:
        if not ok:
            self.failures.append(message)
            self.out(f"      EXPECTATION FAILED: {message}")


def heal_label(heal: HealOutcome | None) -> str:
    if heal is None:
        return "no   (current selector worked)"
    if heal.llm_fields:
        return f"YES  (LLM proposed a new selector) job={heal.job_id}"
    if heal.healed_fields:
        return f"no   (selector reused from the shared store, no LLM call) job={heal.job_id}"
    return f"no   (selector from the shared store, no LLM call) job={heal.job_id}"


def format_reading(reading: Reading) -> str:
    return f"      {reading.field:<19} {reading.text:<12} healed: {heal_label(reading.heal)}  {reading.elapsed_s:.1f}s"


class Workflow:
    """The scripted session. Everything it touches is injected, so it runs against fakes in the unit tests."""

    def __init__(
        self,
        cfg: Config,
        admin: DemoAdmin,
        client: SelfHealClient,
        page: SitePage,
        session_cookie: Callable[[], str | None],
        out: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg, self._admin, self._client, self._page = cfg, admin, client, page
        self._cookie = session_cookie
        self._clock = clock
        self._report = Report(out)
        self._out = out

    def run(self) -> list[str]:
        """Runs every step; returns the failed expectations (empty = success). The layout is always restored."""
        original = self._admin.layout()
        if self._admin.rotating():
            raise DemoError("the demo-target is rotating its layout: disable it first (POST /admin/rotation every_s=0)")
        try:
            self._admin.set_layout("v1")
            logins_before = self._admin.logins()
            self._login_and_open_statement()
            cookie = self._cookie()
            reader = self._client.reader(
                self._page,
                domain=self._cfg.domain,
                page_type=PAGE_TYPE,
                heal_timeout_s=self._cfg.heal_timeout_s,
                max_heal_attempts=HEAL_ATTEMPTS,
            )
            self._step(3, "read the statement (layout v1, the script's own selectors)")
            self._read_all(reader, expect_heal=False)
            self._step(4, "the site ships layout v2; the page is reloaded, the session stays")
            self._admin.set_layout("v2")
            self._page.reload()
            self._read_all(reader, expect_heal=True)
            self._step(5, "reload and read again: the healed selectors are remembered")
            self._page.reload()
            self._read_all(reader, expect_heal=False)
            self._step(6, "same session?")
            self._check_session(logins_before, cookie)
        finally:
            self._restore(original)
        return self._report.failures

    def _step(self, number: int, title: str) -> None:
        self._out(f"[{number}/6] {title}")

    def _login_and_open_statement(self) -> None:
        base = self._cfg.demo_url
        started = self._clock()
        self._step(1, "log in")
        self._page.goto(f"{base}/login")
        self._page.fill("input[name=username]", DEMO_USER)
        self._page.fill("input[name=password]", DEMO_PASSWORD)
        self._page.click("button[type=submit]")
        self._page.wait_for_url(f"{base}/account")
        self._out(f"      logged in as the fictitious user  {self._clock() - started:.1f}s")
        self._step(2, "click through to the statement")
        self._page.click("a.go-statement")
        self._page.wait_for_url(f"{base}/account/statement")

    def _read_all(self, reader: PageReader, *, expect_heal: bool) -> None:
        for spec in FIELDS:
            started = self._clock()
            text = reader.text(spec)
            reading = Reading(spec.name, text, reader.last_heal, self._clock() - started)
            self._out(format_reading(reading))
            self._report.expect(text == EXPECTED[spec.name], f"{spec.name}: unexpected value")
            healed = reading.heal is not None
            self._report.expect(
                healed == expect_heal,
                f"{spec.name}: expected {'a heal' if expect_heal else 'no heal'}, got {'a heal' if healed else 'none'}",
            )

    def _check_session(self, logins_before: int, cookie_before: str | None) -> None:
        logins = self._admin.logins() - logins_before
        same_cookie = cookie_before is not None and self._cookie() == cookie_before
        self._out(f"      logins performed by this run: {logins}   session cookie unchanged: {same_cookie}")
        self._report.expect(logins == 1, f"expected exactly 1 login, the demo-target counted {logins}")
        self._report.expect(same_cookie, "the session cookie changed or is missing")

    def _restore(self, layout: str) -> None:
        try:
            self._admin.set_layout(layout if layout in ("v1", "v2") else "v1")
        except DemoError as exc:
            log_event("layout_restore_failed", level=logging.WARNING, error=str(exc))
            self._out(f"warning: could not restore the demo-target layout ({exc})")


# --------------------------------------------------------------------------- structured logs
RUN_TRACE_ID: Final = uuid.uuid4().hex


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "event": record.getMessage(),
            "trace_id": getattr(record, "trace_id", RUN_TRACE_ID),
        }
        payload.update(getattr(record, "fields", {}))
        for key in ("job_id", "healed", "field_count", "code"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, default=str)


def configure_logging(stream: TextIO | None = None) -> None:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter())
    for name in ("authwf", "selfheal_client"):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False


def log_event(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    log.log(level, event, extra={"fields": fields})


# --------------------------------------------------------------------------- main
def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    session: Callable[[bool], AbstractContextManager[tuple[SitePage, Callable[[], str | None]]]] = browser_session,
    out: Callable[[str], None] = print,
    make_client: Callable[[Config], SelfHealClient] = lambda cfg: SelfHealClient(cfg.api_url, cfg.api_key),
    make_admin: Callable[[Config], DemoAdmin] = lambda cfg: DemoAdmin(cfg.demo_url),
    dotenv_path: Path = REPO_ROOT / ".env",
) -> int:
    configure_logging()
    environ = os.environ if env is None else env
    try:
        cfg = resolve_config(sys.argv[1:] if argv is None else argv, environ, read_dotenv(dotenv_path))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    admin = make_admin(cfg)
    try:
        with make_client(cfg) as client, session(cfg.headed) as (page, cookie):
            failures = Workflow(cfg, admin, client, page, cookie, out).run()
    except (ScenarioError, SelfHealError) as exc:
        log_event("workflow_failed", level=logging.ERROR, error=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        admin.close()
    if failures:
        out(f"result: FAILED ({len(failures)} expectation(s) did not hold)")
        return 1
    out("result: OK  (one login, selectors healed in the same session)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
