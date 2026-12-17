"""Token-bucket rate limiter (free tier RPM and TPM). Thread-safe, injectable clock and sleep."""

import threading
import time
from collections.abc import Callable


class RateLimitTimeout(Exception):
    """The required wait exceeds the maximum allowed; `wait_s` is the estimated time until capacity is available."""

    def __init__(self, wait_s: float) -> None:
        super().__init__(f"rate limit local: {wait_s:.1f}s de espera")
        self.wait_s = wait_s


class TokenBucket:
    def __init__(
        self,
        capacity: float,
        refill_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if capacity <= 0 or refill_per_second <= 0:
            raise ValueError("capacity e refill_per_second devem ser > 0")
        self.capacity = capacity
        self._rate = refill_per_second
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._level = capacity
        self._stamp = clock()

    def _refill(self) -> None:
        now = self._clock()
        self._level = min(self.capacity, self._level + (now - self._stamp) * self._rate)
        self._stamp = now

    def acquire(self, amount: float, *, max_wait: float) -> float:
        """Consumes `amount` (capped at capacity), waiting if needed. Returns how long it waited."""
        amount = min(amount, self.capacity)
        waited = 0.0
        while True:
            with self._lock:
                self._refill()
                if self._level >= amount:
                    self._level -= amount
                    return waited
                needed = (amount - self._level) / self._rate
            if waited + needed > max_wait:
                raise RateLimitTimeout(waited + needed)
            self._sleep(needed)
            waited += needed

    def adjust(self, delta: float) -> None:
        """Later adjustment: delta > 0 gives capacity back; delta < 0 charges the excess (may go negative)."""
        with self._lock:
            self._refill()
            self._level = min(self.capacity, self._level + delta)

    @property
    def level(self) -> float:
        with self._lock:
            self._refill()
            return self._level


class RateLimiter:
    """Combines the requests/min limit with the tokens/min one (0 disables the respective limit)."""

    def __init__(
        self,
        rpm: int,
        tpm: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._requests = TokenBucket(rpm, rpm / 60, clock=clock, sleep=sleep) if rpm > 0 else None
        self._tokens = TokenBucket(tpm, tpm / 60, clock=clock, sleep=sleep) if tpm > 0 else None

    def acquire(self, estimated_tokens: int, *, max_wait: float) -> float:
        waited = 0.0
        if self._requests is not None:
            waited += self._requests.acquire(1, max_wait=max_wait)
        if self._tokens is not None:
            waited += self._tokens.acquire(estimated_tokens, max_wait=max(0.0, max_wait - waited))
        return waited

    def settle(self, estimated_tokens: int, actual_tokens: int) -> None:
        """Replaces the estimate with the real usage reported by the API (refunds the surplus or charges the excess)."""
        if self._tokens is not None:
            self._tokens.adjust(min(estimated_tokens, self._tokens.capacity) - actual_tokens)
