"""Domain errors of the selfheal client.

No error carries page content or the API key: messages hold only reasons, counts, field names and job ids.
"""


class SelfHealError(Exception):
    """Base class of every expected failure of the client."""


class ConfigurationError(SelfHealError):
    """Invalid client configuration or arguments (API URL, key, domain, page URL...)."""


class ApiError(SelfHealError):
    """The ingest API answered with an error, or could not be reached after the bounded retries."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class SnapshotTooLargeError(SelfHealError):
    """The serialized page exceeds the snapshot limits (128 KiB compressed, 3 MiB decompressed)."""


class SnapshotCaptureError(SelfHealError):
    """The page could not be serialized (for example it navigated or closed while being read)."""


class HealTimeoutError(SelfHealError):
    """The job did not reach a terminal status before the deadline."""

    def __init__(self, message: str, *, job_id: str) -> None:
        super().__init__(message)
        self.job_id = job_id


class HealFailedError(SelfHealError):
    """The job ended FAILED. ``code`` is the job's error code (for example ``HEAL_EXHAUSTED``)."""

    def __init__(self, message: str, *, job_id: str, code: str, retryable: bool) -> None:
        super().__init__(message)
        self.job_id = job_id
        self.code = code
        self.retryable = retryable


class SelectorNotUsableError(SelfHealError):
    """A selector returned by selfheal does not work on the LIVE page (0 or several matches, or a wrong value).

    The selector itself is kept in ``selector`` and deliberately left out of the message: it is derived from the page.
    """

    def __init__(self, message: str, *, field: str, selector: str, matches: int) -> None:
        super().__init__(message)
        self.field = field
        self.selector = selector
        self.matches = matches
