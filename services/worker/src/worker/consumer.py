"""SQS consumption loop: long polling, bounded concurrency and graceful shutdown."""

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from worker.config import Settings
from worker.logging_utils import get_logger

log = get_logger()
_RECEIVE_ERROR_PAUSE_S = 2.0


class _Handler(Protocol):
    def handle(self, message: dict[str, Any]) -> None: ...


class Consumer:
    def __init__(self, settings: Settings, sqs: Any, handler: _Handler) -> None:
        self._s = settings
        self._sqs = sqs
        self._handler = handler
        self._pool = ThreadPoolExecutor(max_workers=settings.max_concurrency, thread_name_prefix="job")
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._inflight: set[Future[None]] = set()

    # ------------------------------------------------------------------ control
    def stop(self) -> None:
        """Requests shutdown: stops receiving and lets in-flight jobs finish."""
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def inflight(self) -> int:
        with self._lock:
            return len(self._inflight)

    def run(self) -> None:
        log.info("consumer_started", extra={"concurrency": self._s.max_concurrency, "queue": self._s.queue_url})
        try:
            while not self._stop.is_set():
                if self.poll_once() == 0 and self._free_slots() == 0:
                    self._stop.wait(0.05)
        finally:
            self._drain()
        log.info("consumer_stopped")

    # ------------------------------------------------------------------ polling
    def _free_slots(self) -> int:
        return max(0, self._s.max_concurrency - self.inflight)

    def poll_once(self) -> int:
        """Receives up to `min(max_messages, free slots)` messages and dispatches them. Returns how many it received."""
        free = self._free_slots()
        if free == 0:
            return 0
        try:
            response = self._sqs.receive_message(
                QueueUrl=self._s.queue_url,
                MaxNumberOfMessages=min(self._s.max_messages, free),
                WaitTimeSeconds=self._s.wait_time_seconds,
                AttributeNames=["ApproximateReceiveCount"],
                MessageAttributeNames=["All"],
            )
        except (ClientError, BotoCoreError):
            log.exception("receive_failed")
            self._stop.wait(_RECEIVE_ERROR_PAUSE_S)  # avoids a tight loop (e.g. queue not created yet)
            return 0
        messages: list[dict[str, Any]] = response.get("Messages", [])
        for message in messages:
            self._submit(message)
        return len(messages)

    def _submit(self, message: dict[str, Any]) -> None:
        future = self._pool.submit(self._run_handler, message)
        with self._lock:
            self._inflight.add(future)
        future.add_done_callback(self._release)

    def _release(self, future: "Future[None]") -> None:
        with self._lock:
            self._inflight.discard(future)

    def _run_handler(self, message: dict[str, Any]) -> None:
        try:
            self._handler.handle(message)
        except Exception:
            log.exception("handler_crashed")  # the message is not deleted: SQS redelivers it

    # ------------------------------------------------------------------ shutdown
    def _drain(self) -> None:
        with self._lock:
            pending = list(self._inflight)
        if pending:
            log.info("draining", extra={"inflight": len(pending)})
            _done, not_done = wait(pending, timeout=self._s.shutdown_timeout_seconds)
            if not_done:
                log.warning("shutdown_timeout", extra={"abandoned": len(not_done)})
        self._pool.shutdown(wait=False, cancel_futures=True)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Useful in tests: waits until there are no in-flight jobs."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.inflight == 0:
                return True
            time.sleep(0.02)
        return False
