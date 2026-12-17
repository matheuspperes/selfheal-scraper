from collections.abc import Mapping
from dataclasses import dataclass


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    return int(raw) if raw else default


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    jobs_table: str
    selectors_table: str
    queue_url: str
    dlq_url: str | None = None
    # --- consumo ---------------------------------------------------------
    max_receive_count: int = 3  # deve casar com o redrive da fila (Terraform: 3)
    max_concurrency: int = 5
    max_messages: int = 5
    wait_time_seconds: int = 20
    visibility_timeout_seconds: int = 120  # deve casar com a fila (Terraform: 120)
    lease_seconds: int = 120
    shutdown_timeout_seconds: float = 30.0
    backoff_base_seconds: float = 5.0
    backoff_cap_seconds: float = 300.0
    # --- scraping ----------------------------------------------------------
    fetch_retries: int = 1
    fetch_retry_base_seconds: float = 0.3
    max_page_bytes: int = 5_000_000
    user_agent: str = "selfheal-worker/1.0"
    confirm_delay_seconds: float = 0.5
    # --- cache / eventos -----------------------------------------------------
    selector_cache_ttl_seconds: float = 5.0
    event_ttl_days: int | None = None
    # --- healing (Sprint 3) --------------------------------------------------
    heal_lock_lease_seconds: int = 90  # lease do líder; renovado a cada tentativa do LLM
    heal_wait_timeout_seconds: float = 60.0  # quanto um seguidor espera o líder antes de devolver a mensagem à fila
    heal_poll_seconds: float = 0.5
    heal_failure_cooldown_seconds: int = 60  # após esgotar, os demais falham rápido (sem nova chamada de IA)
    heal_max_dom_chars: int = 12_000

    def __post_init__(self) -> None:
        positive = {
            "max_receive_count": self.max_receive_count,
            "max_concurrency": self.max_concurrency,
            "max_messages": self.max_messages,
            "visibility_timeout_seconds": self.visibility_timeout_seconds,
            "lease_seconds": self.lease_seconds,
            "heal_lock_lease_seconds": self.heal_lock_lease_seconds,
            "heal_failure_cooldown_seconds": self.heal_failure_cooldown_seconds,
            "heal_max_dom_chars": self.heal_max_dom_chars,
        }
        for name, value in positive.items():
            if value < 1:
                raise ValueError(f"{name} deve ser >= 1")
        if not 0 <= self.wait_time_seconds <= 20:
            raise ValueError("wait_time_seconds deve estar entre 0 e 20")
        if not 1 <= self.max_messages <= 10:
            raise ValueError("max_messages deve estar entre 1 e 10")

    @staticmethod
    def from_env(env: Mapping[str, str]) -> "Settings":
        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise RuntimeError(f"variável de ambiente obrigatória ausente: {name}")
            return value

        ttl = env.get("EVENT_TTL_DAYS", "").strip()
        return Settings(
            jobs_table=required("JOBS_TABLE"),
            selectors_table=required("SELECTORS_TABLE"),
            queue_url=required("QUEUE_URL"),
            dlq_url=env.get("DLQ_URL", "").strip() or None,
            max_receive_count=_int(env, "MAX_RECEIVE_COUNT", 3),
            max_concurrency=_int(env, "MAX_CONCURRENCY", 5),
            max_messages=_int(env, "MAX_MESSAGES", 5),
            wait_time_seconds=_int(env, "WAIT_TIME_SECONDS", 20),
            visibility_timeout_seconds=_int(env, "VISIBILITY_TIMEOUT_SECONDS", 120),
            lease_seconds=_int(env, "LEASE_SECONDS", 120),
            shutdown_timeout_seconds=_float(env, "SHUTDOWN_TIMEOUT_SECONDS", 30.0),
            backoff_base_seconds=_float(env, "BACKOFF_BASE_SECONDS", 5.0),
            backoff_cap_seconds=_float(env, "BACKOFF_CAP_SECONDS", 300.0),
            fetch_retries=_int(env, "FETCH_RETRIES", 1),
            fetch_retry_base_seconds=_float(env, "FETCH_RETRY_BASE_SECONDS", 0.3),
            max_page_bytes=_int(env, "MAX_PAGE_BYTES", 5_000_000),
            user_agent=env.get("USER_AGENT", "").strip() or "selfheal-worker/1.0",
            confirm_delay_seconds=_float(env, "CONFIRM_DELAY_SECONDS", 0.5),
            selector_cache_ttl_seconds=_float(env, "SELECTOR_CACHE_TTL_SECONDS", 5.0),
            event_ttl_days=int(ttl) if ttl else None,
            heal_lock_lease_seconds=_int(env, "HEAL_LOCK_LEASE_SECONDS", 90),
            heal_wait_timeout_seconds=_float(env, "HEAL_WAIT_TIMEOUT_SECONDS", 60.0),
            heal_poll_seconds=_float(env, "HEAL_POLL_SECONDS", 0.5),
            heal_failure_cooldown_seconds=_int(env, "HEAL_FAILURE_COOLDOWN_SECONDS", 60),
            heal_max_dom_chars=_int(env, "HEAL_MAX_DOM_CHARS", 12_000),
        )
