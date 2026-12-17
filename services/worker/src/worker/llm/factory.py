"""Picks the provider via LLM_PROVIDER (gemini | groq | replay) and wraps it with rate limit + retry.

Missing LLM_PROVIDER (or "none") disables healing: the worker goes back to Sprint 2 behavior.
Keys come ONLY from the environment (GEMINI_API_KEY / GROQ_API_KEY); no secrets in code.
The default limits (RPM/TPM) approximate the free tier: check your account's and adjust LLM_RPM/LLM_TPM.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from worker.llm.base import LLMProvider
from worker.llm.gemini import GeminiProvider
from worker.llm.groq_provider import GroqProvider
from worker.llm.managed import ManagedProvider
from worker.llm.ratelimit import RateLimiter
from worker.llm.replay import ReplayProvider


@dataclass(frozen=True)
class _Defaults:
    model: str
    key_env: str
    rpm: int
    tpm: int


_DEFAULTS = {
    "gemini": _Defaults("gemini-3.5-flash-lite", "GEMINI_API_KEY", rpm=10, tpm=200_000),
    "groq": _Defaults("llama-3.3-70b-versatile", "GROQ_API_KEY", rpm=30, tpm=12_000),
}


class LLMConfigError(RuntimeError):
    """Invalid LLM configuration (unknown provider, missing key, invalid number)."""


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    api_key: str
    rpm: int
    tpm: int
    timeout_s: float
    retries: int
    max_wait_s: float
    max_output_tokens: int

    @staticmethod
    def from_env(env: Mapping[str, str]) -> "LLMSettings | None":
        provider = env.get("LLM_PROVIDER", "").strip().lower()
        if provider in ("", "none"):
            return None
        if provider not in _DEFAULTS:
            raise LLMConfigError(
                f"LLM_PROVIDER inválido: {provider!r} (use gemini, groq, replay (offline) ou deixe vazio)"
            )
        defaults = _DEFAULTS[provider]
        key_name = defaults.key_env
        api_key = env.get(key_name, "").strip()
        if not api_key:
            raise LLMConfigError(f"{key_name} é obrigatória quando LLM_PROVIDER={provider}")

        def number(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            try:
                value = float(raw) if raw else float(default)
            except ValueError as exc:
                raise LLMConfigError(f"{name} deve ser numérico: {raw!r}") from exc
            if value < 0:
                raise LLMConfigError(f"{name} não pode ser negativo")
            return value

        return LLMSettings(
            provider=provider,
            model=env.get("LLM_MODEL", "").strip() or defaults.model,
            api_key=api_key,
            rpm=int(number("LLM_RPM", float(defaults.rpm))),
            tpm=int(number("LLM_TPM", float(defaults.tpm))),
            timeout_s=number("LLM_TIMEOUT_SECONDS", 30.0),
            retries=int(number("LLM_MAX_RETRIES", 2)),
            max_wait_s=number("LLM_MAX_WAIT_SECONDS", 30.0),
            max_output_tokens=int(number("LLM_MAX_OUTPUT_TOKENS", 512)),
        )


def build_provider(env: Mapping[str, str]) -> LLMProvider | None:
    if env.get("LLM_PROVIDER", "").strip().lower() == "replay":
        return ReplayProvider()  # offline and deterministic (demo); not AI
    settings = LLMSettings.from_env(env)
    if settings is None:
        return None
    inner: LLMProvider
    if settings.provider == "gemini":
        inner = GeminiProvider(
            settings.api_key, settings.model, timeout_s=settings.timeout_s, max_output_tokens=settings.max_output_tokens
        )
    else:
        inner = GroqProvider(
            settings.api_key, settings.model, timeout_s=settings.timeout_s, max_output_tokens=settings.max_output_tokens
        )
    return ManagedProvider(
        inner,
        RateLimiter(settings.rpm, settings.tpm),
        retries=settings.retries,
        max_wait_s=settings.max_wait_s,
        max_output_tokens=settings.max_output_tokens,
    )
