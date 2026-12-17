import pytest
from worker.backoff import SQS_MAX_VISIBILITY_SECONDS, compute_backoff_seconds
from worker.config import Settings

ENV = {"JOBS_TABLE": "j", "SELECTORS_TABLE": "s", "QUEUE_URL": "http://q"}


@pytest.mark.parametrize(("receive_count", "low", "high"), [(1, 3, 5), (2, 5, 10), (3, 10, 20), (4, 20, 40)])
def test_backoff_exponential_bounds_with_jitter(receive_count: int, low: int, high: int) -> None:
    assert compute_backoff_seconds(receive_count, base=5, cap=300, rng=lambda: 0.0) == low
    assert compute_backoff_seconds(receive_count, base=5, cap=300, rng=lambda: 0.999999) == high


def test_backoff_cap_floor_and_retry_after() -> None:
    assert compute_backoff_seconds(30, base=5, cap=60, rng=lambda: 1.0) == 60
    assert compute_backoff_seconds(1, base=0.1, cap=1, rng=lambda: 0.0) == 1  # never less than 1 s
    assert compute_backoff_seconds(1, base=1, cap=10, retry_after=30, rng=lambda: 0.0) == 30
    assert compute_backoff_seconds(1, base=1, cap=10, retry_after=10**9) == SQS_MAX_VISIBILITY_SECONDS
    assert compute_backoff_seconds(0, base=2, cap=10, rng=lambda: 0.0) == 1


def test_backoff_default_rng_stays_in_range() -> None:
    values = {compute_backoff_seconds(3, base=5, cap=300) for _ in range(200)}
    assert min(values) >= 10 and max(values) <= 20 and len(values) > 3


def test_settings_from_env_defaults_and_overrides() -> None:
    s = Settings.from_env(ENV)
    assert (s.max_receive_count, s.max_concurrency, s.wait_time_seconds, s.dlq_url) == (3, 5, 20, None)
    s2 = Settings.from_env({**ENV, "DLQ_URL": "http://d", "MAX_CONCURRENCY": "2", "BACKOFF_BASE_SECONDS": "1.5",
                            "EVENT_TTL_DAYS": "7", "USER_AGENT": "x/1"})  # fmt: skip
    assert (s2.dlq_url, s2.max_concurrency, s2.backoff_base_seconds, s2.event_ttl_days, s2.user_agent) == (
        "http://d", 2, 1.5, 7, "x/1",
    )  # fmt: skip


@pytest.mark.parametrize("missing", ["JOBS_TABLE", "SELECTORS_TABLE", "QUEUE_URL"])
def test_settings_requires_core_vars(missing: str) -> None:
    with pytest.raises(RuntimeError, match=missing):
        Settings.from_env({k: v for k, v in ENV.items() if k != missing})


@pytest.mark.parametrize(
    "override", [{"MAX_CONCURRENCY": "0"}, {"WAIT_TIME_SECONDS": "21"}, {"MAX_MESSAGES": "11"}, {"LEASE_SECONDS": "0"}]
)
def test_settings_validates_ranges(override: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Settings.from_env({**ENV, **override})
