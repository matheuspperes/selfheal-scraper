"""selfheal client for snapshot mode: keep going in your own Playwright session with a validated selector."""

from selfheal_client.client import Field, HealOutcome, PageReader, SelfHealClient
from selfheal_client.errors import (
    ApiError,
    ConfigurationError,
    HealFailedError,
    HealTimeoutError,
    SelectorNotUsableError,
    SelfHealError,
    SnapshotCaptureError,
    SnapshotTooLargeError,
)
from selfheal_client.page import PageLike, capture_html

__all__ = [
    "ApiError",
    "ConfigurationError",
    "Field",
    "HealFailedError",
    "HealOutcome",
    "HealTimeoutError",
    "PageLike",
    "PageReader",
    "SelectorNotUsableError",
    "SelfHealClient",
    "SelfHealError",
    "SnapshotCaptureError",
    "SnapshotTooLargeError",
    "capture_html",
]
