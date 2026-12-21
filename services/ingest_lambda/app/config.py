from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    jobs_table: str
    queue_url: str
    api_key_ssm_parameter: str | None = None
    api_key: str | None = None  # local development only; in AWS use SSM
    max_body_bytes: int = 262_144  # hard cap: only snapshot requests may exceed `max_plain_body_bytes`
    max_plain_body_bytes: int = 65_536  # limit for every other render mode
    event_ttl_days: int | None = None
    idempotency_ttl_seconds: int = 86_400
    metrics_max_scan_items: int = 5_000

    @staticmethod
    def from_env(env: Mapping[str, str]) -> "Settings":
        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise RuntimeError(f"variável de ambiente obrigatória ausente: {name}")
            return value

        ssm_param = env.get("API_KEY_SSM_PARAMETER", "").strip() or None
        api_key = env.get("API_KEY", "").strip() or None
        if ssm_param is None and api_key is None:
            raise RuntimeError("defina API_KEY_SSM_PARAMETER (AWS) ou API_KEY (local)")
        ttl_days = env.get("EVENT_TTL_DAYS", "").strip()
        return Settings(
            jobs_table=required("JOBS_TABLE"),
            queue_url=required("QUEUE_URL"),
            api_key_ssm_parameter=ssm_param,
            api_key=api_key,
            max_body_bytes=int(env.get("MAX_BODY_BYTES", "262144")),
            max_plain_body_bytes=int(env.get("MAX_PLAIN_BODY_BYTES", "65536")),
            event_ttl_days=int(ttl_days) if ttl_days else None,
            idempotency_ttl_seconds=int(env.get("IDEMPOTENCY_TTL_SECONDS", "86400")),
            metrics_max_scan_items=int(env.get("METRICS_MAX_SCAN_ITEMS", "5000")),
        )
