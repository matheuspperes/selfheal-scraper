"""Provider decorator: rate limit (RPM/TPM), retry with backoff and real token usage fed to the limiter."""

import random
import time
from collections.abc import Callable

from worker.healing.heuristics import estimate_tokens
from worker.llm.base import LLMOutputError, LLMProvider, LLMTransientError, LLMUsage, T
from worker.llm.ratelimit import RateLimiter, RateLimitTimeout


class ManagedProvider:
    def __init__(
        self,
        inner: LLMProvider,
        limiter: RateLimiter,
        *,
        retries: int = 2,
        backoff_base_s: float = 1.0,
        backoff_cap_s: float = 20.0,
        max_wait_s: float = 30.0,
        max_output_tokens: int = 512,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._inner = inner
        self._limiter = limiter
        self._retries = retries
        self._base = backoff_base_s
        self._cap = backoff_cap_s
        self._max_wait = max_wait_s
        self._max_out = max_output_tokens
        self._sleep = sleep
        self._rng = rng
        self.name = inner.name
        self.model = inner.model

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        ceiling = min(self._cap, self._base * 2.0**attempt)
        delay = ceiling / 2 + self._rng() * ceiling / 2  # equal jitter
        return max(delay, retry_after) if retry_after is not None else delay

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        estimated = estimate_tokens(prompt) + estimate_tokens(system or "") + self._max_out
        for attempt in range(self._retries + 1):
            try:
                self._limiter.acquire(estimated, max_wait=self._max_wait)
            except RateLimitTimeout as exc:
                raise LLMTransientError(str(exc), retry_after_s=exc.wait_s) from exc
            try:
                parsed, usage = self._inner.generate_structured(prompt, schema, system=system)
            except LLMTransientError as exc:
                self._limiter.settle(estimated, 0)  # the call did not consume token quota
                if attempt == self._retries:
                    raise
                self._sleep(self._delay(attempt, exc.retry_after_s))
            except LLMOutputError as exc:
                self._limiter.settle(estimated, exc.usage.total if exc.usage else estimated)
                raise
            else:
                self._limiter.settle(estimated, usage.total)
                return parsed, usage
        raise AssertionError("inalcançável")  # pragma: no cover
