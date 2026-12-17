"""Contadores de healing do processo (thread-safe), expostos como log JSON estruturado.

São o complemento em tempo real das métricas agregadas da Lambda (`/metrics/summary`, calculadas a partir dos
eventos): aqui o worker conta o que ele mesmo viu desde que subiu. Fórmulas em docs/metrics.md.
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
            self._tokens_out += tokens  # custo gasto sem resultado (total agregado)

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
