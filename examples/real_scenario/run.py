"""Scenario automation: drives the full self-healing pipeline (API -> SQS -> worker -> healing).

Two scenarios, both submitting a job every ``--interval-s`` seconds and reporting what happened:

  rotate  the local demo-target rotates its layout (v1 <-> v2) every ``--rotate-every-s`` seconds, so the stored
          selectors keep breaking and the worker keeps healing (or reusing healed selectors).
  real    a public practice site (books.toscrape.com) seeded with deliberately WRONG selectors: the first job must
          heal them with the real LLM, later jobs must hit the selector cache without calling the LLM.

This script is only a client: the worker is the scraper. See README.md in this directory.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Final, TextIO

# Lets `python examples/real_scenario/run.py` work without installing the contracts package.
sys.path.append(str(Path(__file__).resolve().parents[2] / "packages" / "contracts" / "python"))

import httpx
from pydantic import ValidationError
from selfheal_contracts import (
    SCHEMA_VERSION,
    EventType,
    ExtractionSpec,
    FieldSpec,
    FieldType,
    JobEvent,
    JobRecord,
    JobRequest,
    JobStatus,
    RenderMode,
    Target,
)

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
SEEDS_BOOKS_FILE: Final = Path(__file__).resolve().parent / "seeds.books.json"
CONTAINER_SEEDS_PATH: Final = "/seeds/seeds.books.json"

ENV_API_URL: Final = "SELFHEAL_API_URL"
ENV_API_KEY: Final = "SELFHEAL_API_KEY"
ENV_DEMO_URL: Final = "SELFHEAL_DEMO_URL"
ENV_DEMO_PORT: Final = "DEMO_TARGET_PORT"

TERMINAL_STATUSES: Final = frozenset({JobStatus.SUCCEEDED, JobStatus.HEALED, JobStatus.FAILED})
MIN_ROTATE_S: Final = 10
MAX_ROTATE_S: Final = 86_400

log = logging.getLogger("scenario")


# --------------------------------------------------------------------------- domain errors
class ScenarioError(Exception):
    """Base class for every expected failure of this script."""


class ConfigError(ScenarioError):
    """Missing or invalid configuration (API URL / key, flags)."""


class ApiError(ScenarioError):
    """The ingest API (or the demo-target admin) answered with an error or could not be reached."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class JobTimeoutError(ScenarioError):
    """The job did not reach a terminal status in time."""


class SeedError(ScenarioError):
    """Seeding the selectors failed."""


# --------------------------------------------------------------------------- scenarios
@dataclass(frozen=True)
class Scenario:
    name: str
    url: str
    domain: str
    page_type: str
    render_mode: RenderMode
    fields: tuple[tuple[str, FieldType], ...]
    default_rounds: int
    seed_file: Path | None  # None = the default demo-target v1 seed


SCENARIOS: Final[dict[str, Scenario]] = {
    # Same job as scripts/demo.sh (URL as the worker sees it inside the compose network).
    "rotate": Scenario(
        name="rotate",
        url="http://demo-target:8080/product/1",
        domain="demo-target",
        page_type="product_detail",
        render_mode=RenderMode.HTTP,
        fields=(("title", FieldType.STRING), ("price", FieldType.DECIMAL)),
        default_rounds=8,
        seed_file=None,
    ),
    "real": Scenario(
        name="real",
        url="https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
        domain="books.toscrape.com",
        page_type="product_detail",
        render_mode=RenderMode.BROWSER,
        fields=(
            ("title", FieldType.STRING),
            ("price", FieldType.DECIMAL),
            ("availability", FieldType.STRING),
        ),
        default_rounds=3,
        seed_file=SEEDS_BOOKS_FILE,
    ),
}


def build_job_request(scenario: Scenario, idempotency_key: str) -> JobRequest:
    """Builds (and validates against the contract) the request of one round."""
    return JobRequest(
        schema_version=SCHEMA_VERSION,
        idempotency_key=idempotency_key,
        target=Target(
            url=scenario.url,
            domain=scenario.domain,
            page_type=scenario.page_type,
            render_mode=scenario.render_mode,
        ),
        extraction_spec=ExtractionSpec(fields=[FieldSpec(name=n, type=t) for n, t in scenario.fields]),
    )


def make_idempotency_key(run_id: str, round_no: int) -> str:
    """Unique per run and round, so every round creates a NEW job (the point is to exercise the worker)."""
    return f"scenario-{run_id}-r{round_no:04d}"


# --------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class Config:
    scenario: Scenario
    api_url: str
    api_key: str = field(repr=False)
    demo_admin_url: str
    interval_s: float
    rounds: int
    rotate_every_s: int
    seed: bool
    job_timeout_s: float = 180.0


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
        value = value.split(" #", 1)[0].strip().strip("'\"")
        values[key.strip()] = value
    return values


def resolve_setting(flag: str | None, name: str, env: Mapping[str, str], dotenv: Mapping[str, str]) -> str:
    """Precedence: flag > environment > .env (same spirit as the CLI: flags > env > file)."""
    for candidate in (flag, env.get(name), dotenv.get(name)):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def non_negative_float(text: str) -> float:
    value = float(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    parser.add_argument("--interval-s", type=non_negative_float, default=60.0, help="seconds between rounds (60)")
    parser.add_argument("--rounds", type=positive_int, help="number of rounds (rotate: 8, real: 3)")
    parser.add_argument("--rotate-every-s", type=int, default=300, help="rotate only: layout rotation period (300)")
    parser.add_argument("--api-url", help=f"ingest API base URL (default: ${ENV_API_URL})")
    parser.add_argument("--api-key", help=f"API key (default: ${ENV_API_KEY}; prefer the environment)")
    parser.add_argument("--demo-admin-url", help=f"demo-target URL from the host (default: ${ENV_DEMO_URL})")
    parser.add_argument("--seed", action=argparse.BooleanOptionalAction, default=True, help="seed selectors first")
    return parser


def resolve_config(argv: Sequence[str], env: Mapping[str, str], dotenv: Mapping[str, str]) -> Config:
    parser = build_parser()
    args = parser.parse_args(argv)
    scenario = SCENARIOS[args.scenario]
    if (
        scenario.name == "rotate"
        and args.rotate_every_s != 0
        and not MIN_ROTATE_S <= args.rotate_every_s <= MAX_ROTATE_S
    ):
        raise ConfigError(f"--rotate-every-s must be 0 or between {MIN_ROTATE_S} and {MAX_ROTATE_S}")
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
    demo_url = resolve_setting(args.demo_admin_url, ENV_DEMO_URL, env, dotenv) or f"http://localhost:{port}"
    return Config(
        scenario=scenario,
        api_url=api_url,
        api_key=api_key,
        demo_admin_url=demo_url,
        interval_s=args.interval_s,
        rounds=args.rounds or scenario.default_rounds,
        rotate_every_s=args.rotate_every_s,
        seed=args.seed,
    )


# --------------------------------------------------------------------------- HTTP clients
def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
        error = body["error"] if isinstance(body, dict) and "error" in body else body
        return f"HTTP {response.status_code}: {json.dumps(error)[:300]}"
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"


def _request(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    try:
        response = client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise ApiError(f"{method} {url} failed: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise ApiError(f"{method} {url}: {_error_message(response)}", status=response.status_code)
    return response


def _parse[T](parse: Callable[[Any], T], payload: Any, what: str) -> T:
    try:
        return parse(payload)
    except ValidationError as exc:
        raise ApiError(f"unexpected {what} payload: {exc.error_count()} validation error(s)") from exc


class ApiClient:
    """Thin client of the ingest API. The API key only travels in the `x-api-key` header."""

    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None, *, timeout_s: float = 15.0):
        self._base = base_url.rstrip("/")
        self._headers = {"x-api-key": api_key, "accept": "application/json"}
        self._client = client or httpx.Client(timeout=timeout_s)

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        response = _request(self._client, method, self._base + path, headers=self._headers, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise ApiError(f"{method} {path}: response is not JSON") from exc

    def create_job(self, request: JobRequest) -> JobRecord:
        body = self._call("POST", "/jobs", json=request.model_dump(mode="json"))
        return _parse(JobRecord.model_validate, body, "job")

    def get_job(self, job_id: str) -> JobRecord:
        return _parse(JobRecord.model_validate, self._call("GET", f"/jobs/{job_id}"), "job")

    def list_events(self, job_id: str) -> list[JobEvent]:
        # `next_after` is a tail cursor: on the last page the API echoes `after` back instead of returning null,
        # so stop on an empty page or a cursor that did not advance.
        events: list[JobEvent] = []
        after: str | None = None
        while True:
            params = {"limit": "200", **({"after": after} if after else {})}
            page = self._call("GET", f"/jobs/{job_id}/events", params=params)
            batch = page.get("events", [])
            events.extend(_parse(JobEvent.model_validate, e, "event") for e in batch)
            next_after = page.get("next_after")
            if not batch or not next_after or next_after == after:
                return events
            after = next_after

    def metrics(self) -> dict[str, Any]:
        body = self._call("GET", "/metrics/summary")
        if not isinstance(body, dict):
            raise ApiError("unexpected metrics payload")
        return body


class DemoAdmin:
    """Client of the demo-target `/admin` endpoints (a lab target without authentication)."""

    def __init__(self, base_url: str, client: httpx.Client | None = None, *, timeout_s: float = 10.0) -> None:
        self._base = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout_s)

    def close(self) -> None:
        self._client.close()

    def set_layout(self, version: str) -> None:
        _request(self._client, "POST", f"{self._base}/admin/layout", json={"version": version})

    def get_layout(self) -> str:
        body = _request(self._client, "GET", f"{self._base}/admin/layout").json()
        return str(body.get("version", "?"))

    def set_rotation(self, every_s: int) -> None:
        _request(self._client, "POST", f"{self._base}/admin/rotation", json={"every_s": every_s})


# --------------------------------------------------------------------------- seeding
def build_seed_command(scenario: Scenario) -> list[str]:
    """Same invocation as `make seed` (docker compose run ... python -m worker.seed), plus the seed file."""
    command = ["docker", "compose", "--profile", "worker", "run", "--rm", "--no-deps"]
    if scenario.seed_file is not None:
        command += ["-v", f"{scenario.seed_file}:{CONTAINER_SEEDS_PATH}:ro"]
    command += ["--entrypoint", "python", "worker", "-m", "worker.seed"]
    # --force: always start from a fresh ACTIVE seed version, whatever earlier runs promoted.
    command += ["--file", CONTAINER_SEEDS_PATH, "--force"] if scenario.seed_file is not None else ["--force"]
    return command


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def run_seed(scenario: Scenario, runner: Runner = subprocess.run) -> None:
    command = build_seed_command(scenario)
    log_event("seed_start", scenario=scenario.name, command=" ".join(command))
    try:
        result = runner(command, cwd=REPO_ROOT, check=False, text=True, capture_output=True)
    except OSError as exc:
        raise SeedError(f"cannot run docker compose: {exc}") from exc
    if result.returncode != 0:
        raise SeedError(f"seed exited with {result.returncode}: {(result.stderr or result.stdout).strip()[-500:]}")
    log_event("seed_done", scenario=scenario.name, output=result.stdout.strip().splitlines()[-1:])


# --------------------------------------------------------------------------- polling and reporting
def wait_for_terminal(
    api: ApiClient,
    job_id: str,
    *,
    timeout_s: float,
    poll_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> JobRecord:
    deadline = clock() + timeout_s
    while True:
        job = api.get_job(job_id)
        if job.status in TERMINAL_STATUSES:
            return job
        if clock() >= deadline:
            raise JobTimeoutError(f"job {job_id} still {job.status.value} after {timeout_s:.0f}s")
        sleep(poll_s)


@dataclass(frozen=True)
class EventSummary:
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_hit: bool = False
    promoted_fields: tuple[str, ...] = ()

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def summarize_events(events: Sequence[JobEvent]) -> EventSummary:
    attempts = [e.payload for e in events if e.type is EventType.HEAL_ATTEMPT]
    promoted = tuple(str(e.payload.get("field", "?")) for e in events if e.type is EventType.SELECTOR_PROMOTED)
    return EventSummary(
        llm_calls=len(attempts),
        tokens_in=sum(_int(p.get("tokens_in")) for p in attempts),
        tokens_out=sum(_int(p.get("tokens_out")) for p in attempts),
        cache_hit=any(e.type is EventType.CACHE_HIT for e in events),
        promoted_fields=promoted,
    )


@dataclass(frozen=True)
class RoundReport:
    round_no: int
    total_rounds: int
    layout: str | None
    status: str
    healed_fields: tuple[str, ...]
    events: EventSummary
    elapsed_s: float
    job_id: str = ""
    trace_id: str = ""
    error: str | None = None


def format_round_line(report: RoundReport) -> str:
    width = len(str(report.total_rounds))
    parts = [f"round {report.round_no:>{width}}/{report.total_rounds}"]
    if report.layout:
        parts.append(f"layout={report.layout}")
    parts.append(f"status={report.status}")
    if report.error:
        parts.append(f"error={report.error}")
    else:
        parts.append(f"healed=[{','.join(report.healed_fields)}]")
        parts.append(f"llm={'yes' if report.events.llm_calls else 'no'}")
        parts.append(f"tokens={report.events.tokens}")
        if report.events.cache_hit:
            parts.append("cache=hit")
    parts.append(f"{report.elapsed_s:.1f}s")
    return "  ".join(parts)


def _fmt(value: object, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value}{suffix}"


def format_summary(metrics: Mapping[str, Any]) -> list[str]:
    healing = metrics.get("selector_healing", {})
    mttr = healing.get("mttr_seconds", {})
    jobs = metrics.get("jobs", {})
    return [
        "metrics (all jobs in the table, not only this run):",
        f"  jobs total       {_fmt(jobs.get('total'))}  by status {jobs.get('by_status', {})}",
        f"  mttr             mean {_fmt(mttr.get('mean'), 's')}  p95 {_fmt(mttr.get('p95'), 's')}"
        f"  (samples {_fmt(mttr.get('samples'))})",
        f"  success rate     {_fmt(healing.get('success_rate'))}",
        f"  ai avoided ratio {_fmt(healing.get('ai_avoided_ratio'))}",
        f"  llm tokens       {_fmt(metrics.get('tokens', {}).get('llm_total'))}",
        f"  cache hit rate   {_fmt(metrics.get('cache', {}).get('hit_rate'))}",
    ]


# --------------------------------------------------------------------------- structured logs
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "event": record.getMessage(),
            "trace_id": getattr(record, "trace_id", RUN_TRACE_ID),
        }
        payload.update(getattr(record, "fields", {}))
        return json.dumps(payload, default=str)


RUN_TRACE_ID: Final = uuid.uuid4().hex


def configure_logging(stream: TextIO | None = None) -> None:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter())
    log.handlers = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False


def log_event(event: str, *, trace_id: str | None = None, level: int = logging.INFO, **fields: Any) -> None:
    log.log(level, event, extra={"trace_id": trace_id or RUN_TRACE_ID, "fields": fields})


# --------------------------------------------------------------------------- main loop
def run_round(
    cfg: Config,
    api: ApiClient,
    admin: DemoAdmin | None,
    run_id: str,
    round_no: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> RoundReport:
    started = time.monotonic()
    layout: str | None = None
    if admin is not None:
        try:
            layout = admin.get_layout()
        except ApiError as exc:
            log_event("layout_unknown", level=logging.WARNING, error=str(exc))
    job_id = trace_id = ""
    try:
        request = build_job_request(cfg.scenario, make_idempotency_key(run_id, round_no))
        created = api.create_job(request)
        job_id, trace_id = created.job_id, created.trace_id
        job = wait_for_terminal(api, job_id, timeout_s=cfg.job_timeout_s, sleep=sleep)
        events = summarize_events(api.list_events(job_id))
    except ScenarioError as exc:
        log_event("round_error", trace_id=trace_id or None, level=logging.ERROR, round=round_no, error=str(exc))
        return RoundReport(
            round_no, cfg.rounds, layout, "ERROR", (), EventSummary(), time.monotonic() - started, job_id, trace_id,
            error=str(exc),
        )  # fmt: skip
    healed = tuple(job.result.healed_fields) if job.result else ()
    report = RoundReport(
        round_no, cfg.rounds, layout, job.status.value, healed, events, time.monotonic() - started, job_id, trace_id,
        error=job.error.code if job.error else None,
    )  # fmt: skip
    log_event(
        "round_done", trace_id=job.trace_id, round=round_no, job_id=job_id, layout=layout, status=job.status.value,
        healed_fields=list(healed), llm_calls=events.llm_calls, tokens_in=events.tokens_in,
        tokens_out=events.tokens_out, cache_hit=events.cache_hit, elapsed_s=round(report.elapsed_s, 2),
    )  # fmt: skip
    return report


def run_scenario(
    cfg: Config,
    api: ApiClient,
    admin: DemoAdmin | None,
    *,
    seeder: Callable[[Scenario], None] = run_seed,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    """Runs the scenario. Returns the exit code (1 if any round errored out)."""
    run_id = uuid.uuid4().hex[:12]
    log_event("scenario_start", scenario=cfg.scenario.name, rounds=cfg.rounds, interval_s=cfg.interval_s, run_id=run_id)
    errors = 0
    try:
        if cfg.seed:
            seeder(cfg.scenario)
        if cfg.scenario.name == "rotate":
            if admin is None:
                raise ConfigError("the rotate scenario needs the demo-target admin client")
            admin.set_layout("v1")
            admin.set_rotation(cfg.rotate_every_s)
            out(f"demo-target layout reset to v1; rotating every {cfg.rotate_every_s}s")
        for round_no in range(1, cfg.rounds + 1):
            report = run_round(cfg, api, admin, run_id, round_no, sleep=sleep)
            errors += report.status == "ERROR"
            out(format_round_line(report))
            if round_no < cfg.rounds:
                sleep(cfg.interval_s)
    except KeyboardInterrupt:
        out("interrupted: stopping and printing the summary")
    finally:
        _stop_rotation(cfg, admin)
    _print_summary(api, out)
    return 1 if errors else 0


def _stop_rotation(cfg: Config, admin: DemoAdmin | None) -> None:
    if cfg.scenario.name != "rotate" or admin is None:
        return
    try:
        admin.set_rotation(0)
    except ApiError as exc:
        log_event("rotation_stop_failed", level=logging.WARNING, error=str(exc))


def _print_summary(api: ApiClient, out: Callable[[str], None]) -> None:
    try:
        metrics = api.metrics()
    except ApiError as exc:
        out(f"could not fetch /metrics/summary: {exc}")
        return
    for line in format_summary(metrics):
        out(line)


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    configure_logging()
    environ = os.environ if env is None else env
    try:
        cfg = resolve_config(sys.argv[1:] if argv is None else argv, environ, read_dotenv(REPO_ROOT / ".env"))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with _Clients(cfg) as (api, admin):
        try:
            return run_scenario(cfg, api, admin)
        except ScenarioError as exc:
            log_event("scenario_failed", level=logging.ERROR, error=str(exc))
            print(f"error: {exc}", file=sys.stderr)
            return 1


class _Clients:
    """Context manager that closes both HTTP clients."""

    def __init__(self, cfg: Config) -> None:
        self._api = ApiClient(cfg.api_url, cfg.api_key)
        self._admin = DemoAdmin(cfg.demo_admin_url) if cfg.scenario.name == "rotate" else None

    def __enter__(self) -> tuple[ApiClient, DemoAdmin | None]:
        return self._api, self._admin

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._api.close()
        if self._admin is not None:
            self._admin.close()


if __name__ == "__main__":
    raise SystemExit(main())
