"""Process-level healing counters (thread-safe), exposed as a structured JSON log.

They complement, in real time, the aggregated Lambda metrics (`/metrics/summary`, computed from the
events): here the worker counts what it has seen itself since it started. Formulas in docs/metrics.md.
"""

import threading
from typing import Any

from worker.logging_utils import get_logger

log = get_logger()


class HealMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts = {"llm": 0, "reused": 0, "deduped": 0, "exhausted": 0, "errors": 0}
        self._tokens_in = 0
        self._tokens_out = 0

    def record_healed(self, source: str, tokens_in: int = 0, tokens_out: int = 0) -> None:
        with self._lock:
            self._counts[source] = self._counts.get(source, 0) + 1
            self._tokens_in += tokens_in
            self._tokens_out += tokens_out

    def record_exhausted(self, tokens: int = 0) -> None:
        with self._lock:
            self._counts["exhausted"] += 1
            self._tokens_out += tokens  # cost spent with no result (aggregate total)

    def record_error(self) -> None:
        with self._lock:
            self._counts["errors"] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            c = dict(self._counts)
            healed = c["llm"] + c["reused"] + c["deduped"]
            attempts = healed + c["exhausted"]
            return {
                **c,
                "tokens_in": self._tokens_in,
                "tokens_out": self._tokens_out,
                "tokens_total": self._tokens_in + self._tokens_out,
                "success_rate": round(healed / attempts, 4) if attempts else None,
                "ai_avoided_ratio": round((c["reused"] + c["deduped"]) / healed, 4) if healed else None,
            }

    def log_snapshot(self) -> None:
        log.info("heal_metrics", extra={"metrics": self.snapshot()})
