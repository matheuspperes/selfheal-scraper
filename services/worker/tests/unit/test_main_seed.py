import json
import os
import signal
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from worker import main as worker_main
from worker import seed
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings

from tests.conftest import SELECTORS
from tests.helpers import selector_item

ENV_OK = {"JOBS_TABLE": "selfheal-jobs", "SELECTORS_TABLE": "selfheal-selectors", "QUEUE_URL": "x"}


# ------------------------------------------------------------------ config
def test_from_env_reads_everything() -> None:
    env = {
        **ENV_OK,
        "DLQ_URL": " dlq ",
        "MAX_CONCURRENCY": "3",
        "BACKOFF_BASE_SECONDS": "1.5",
        "EVENT_TTL_DAYS": "7",
        "USER_AGENT": "ua/1",
    }
    s = Settings.from_env(env)
    assert (s.dlq_url, s.max_concurrency, s.backoff_base_seconds, s.event_ttl_days, s.user_agent) == (
        "dlq",
        3,
        1.5,
        7,
        "ua/1",
    )
    defaults = Settings.from_env(ENV_OK)
    assert (defaults.wait_time_seconds, defaults.max_messages, defaults.dlq_url, defaults.event_ttl_days) == (
        20,
        5,
        None,
        None,
    )


@pytest.mark.parametrize("missing", ["JOBS_TABLE", "SELECTORS_TABLE", "QUEUE_URL"])
def test_from_env_requires_core_variables(missing: str) -> None:
    env = {k: v for k, v in ENV_OK.items() if k != missing}
    with pytest.raises(RuntimeError, match=missing):
        Settings.from_env(env)


@pytest.mark.parametrize(
    ("name", "value"),
    [("MAX_CONCURRENCY", "0"), ("WAIT_TIME_SECONDS", "21"), ("MAX_MESSAGES", "11"), ("LEASE_SECONDS", "x")],
)
def test_from_env_rejects_invalid_values(name: str, value: str) -> None:
    with pytest.raises(ValueError):
        Settings.from_env({**ENV_OK, name: value})


# ------------------------------------------------------------------ main
def test_main_returns_2_on_invalid_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert worker_main.main({}) == 2
    assert "JOBS_TABLE" in capsys.readouterr().err


def test_main_runs_until_sigterm(clients: AwsClients, queues: tuple[str, str]) -> None:
    env = {
        **ENV_OK,
        "QUEUE_URL": queues[0],
        "DLQ_URL": queues[1],
        "WAIT_TIME_SECONDS": "1",
        "SHUTDOWN_TIMEOUT_SECONDS": "2",
    }
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    timer = threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGTERM))  # real SIGTERM, delivered to the process
    timer.start()
    try:
        assert worker_main.main(env) == 0
    finally:
        timer.cancel()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# ------------------------------------------------------------------ seed
def test_seed_demo_is_idempotent(clients: AwsClients, capsys: pytest.CaptureFixture[str]) -> None:
    env = {"SELECTORS_TABLE": SELECTORS}
    assert seed.main(["--domain", "demo-target", "--domain", "localhost"], env) == 0
    assert "6 criado(s), 0 já existente(s)" in capsys.readouterr().out
    assert seed.main(["--domain", "demo-target", "--domain", "localhost"], env) == 0
    assert "0 criado(s), 6 já existente(s)" in capsys.readouterr().out
    assert selector_item(clients.dynamodb(), SELECTORS, "localhost", "price")["selector"] == "span.price"


def test_seed_defaults_and_force(clients: AwsClients) -> None:
    env = {"SELECTORS_TABLE": SELECTORS}
    seed.main([], env)
    cache = SelectorCache(clients.dynamodb, SELECTORS, ttl_seconds=0)
    assert cache.lookup("127.0.0.1", "product_detail", "title") is not None
    seed.main(["--domain", "demo-target", "--force"], env)
    assert selector_item(clients.dynamodb(), SELECTORS, "demo-target", "title", 2)["status"] == "ACTIVE"


def test_seed_from_file(clients: AwsClients, tmp_path: Path) -> None:
    file = tmp_path / "seeds.json"
    file.write_text(
        json.dumps([{"domain": "loja.test", "page_type": "product_detail", "field": "price", "selector": "b.preco"}])
    )
    assert seed.main(["--file", str(file)], {"SELECTORS_TABLE": SELECTORS}) == 0
    item = selector_item(clients.dynamodb(), SELECTORS, "loja.test", "price")
    assert item["selector"] == "b.preco" and item["source"] == "seed" and item["status"] == "ACTIVE"


def test_seed_requires_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert seed.main([], {}) == 2 and "SELECTORS_TABLE" in capsys.readouterr().err


def test_build_templates_defaults_to_css() -> None:
    [record] = seed.build_templates([{"domain": "d", "page_type": "p", "field": "f", "selector": "x"}])
    assert record.strategy.value == "css" and record.created_at <= datetime.now(UTC)


def test_build_healer_is_off_without_provider_and_on_with_one(clients: AwsClients) -> None:
    from worker.cache.selector_cache import SelectorCache
    from worker.config import Settings as S
    from worker.llm.fake import FakeProvider
    from worker.main import build_healer

    settings = S(jobs_table="j", selectors_table="s", queue_url="q", dlq_url=None)
    cache = SelectorCache(clients.dynamodb, "s", ttl_seconds=1.0)
    assert build_healer(settings, clients, cache, None) is None
    assert build_healer(settings, clients, cache, FakeProvider({"selector": "x"})) is not None
