import math
import random
from collections.abc import Callable

SQS_MAX_VISIBILITY_SECONDS = 43_200  # 12 h


def compute_backoff_seconds(
    receive_count: int,
    *,
    base: float,
    cap: float,
    retry_after: float | None = None,
    rng: Callable[[], float] = random.random,
) -> int:
    """Backoff exponencial com *equal jitter*: metade fixa + metade aleatória.

    ``delay = d/2 + U(0, d/2)`` com ``d = min(cap, base * 2**(receive_count-1))``.
    ``retry_after`` (Retry-After do servidor) funciona como piso. Resultado em segundos inteiros >= 1,
    pois é o que ChangeMessageVisibility aceita.
    """
    attempt = max(1, receive_count)
    ceiling = min(cap, base * (2 ** min(attempt - 1, 30)))
    delay = ceiling / 2 + rng() * ceiling / 2
    if retry_after is not None:
        delay = max(delay, retry_after)
    return int(min(SQS_MAX_VISIBILITY_SECONDS, max(1, math.ceil(delay))))
