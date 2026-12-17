"""Heartbeat: estende periodicamente o visibility timeout da mensagem e o lease do job durante jobs longos."""

import threading
from collections.abc import Callable
from types import TracebackType

from worker.errors import LeaseLostError
from worker.logging_utils import get_logger

log = get_logger()


class Heartbeat:
    def __init__(self, interval_s: float, beat: Callable[[], None]) -> None:
        self._interval = interval_s
        self._beat = beat
        self._stop = threading.Event()
        self.lease_lost = threading.Event()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._beat()
            except LeaseLostError:
                log.warning("heartbeat_lease_lost")
                self.lease_lost.set()
                return
            except Exception:
                log.exception("heartbeat_failed")  # tenta de novo no próximo ciclo

    def __enter__(self) -> "Heartbeat":
        self._thread.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
