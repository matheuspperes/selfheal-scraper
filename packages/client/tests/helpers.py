"""Test doubles: a fake page, a fake clock, and a scripted ingest API behind ``httpx.MockTransport``."""

import json
from collections import defaultdict
from collections.abc import Callable
from typing import Any

import httpx
from selfheal_client import SelfHealClient

KEY = "test-key-0123456789"
JOB_ID = "01JABCDEFGHJKMNPQRSTVWXYZ0"
TRACE = "a" * 32
NOW = "2026-01-01T00:00:00Z"
PAGE_HTML = "<html><body><p id='x'>fictitious</p></body></html>"


class Clock:
    """Deterministic time: ``sleep`` advances ``now``."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str) -> None:
        self._page, self._selector = page, selector

    def count(self) -> int:
        self._page.calls[self._selector] += 1
        failure = self._page.broken_selectors.get(self._selector)
        if failure is not None:
            raise failure
        return len(self._page.elements(self._selector))

    def is_visible(self) -> bool:
        return self._selector not in self._page.hidden

    def inner_text(self) -> str:
        texts = self._page.elements(self._selector)
        if self._selector in self._page.text_errors:
            raise self._page.text_errors[self._selector]
        return texts[0]


class FakePage:
    """``dom`` maps a selector to the texts it matches right now; ``on_tick`` may change it as time passes."""

    def __init__(
        self, clock: Clock, dom: dict[str, list[str]] | None = None, url: str = "https://bank.test/statement"
    ) -> None:
        self._clock = clock
        self.dom: dict[str, list[str]] = dom or {}
        self.appear_at: dict[str, tuple[float, list[str]]] = {}
        self.url = url
        self.html: Any = PAGE_HTML
        self.evaluate_error: BaseException | None = None
        self.evaluated: list[str] = []
        self.calls: defaultdict[str, int] = defaultdict(int)
        self.broken_selectors: dict[str, BaseException] = {}
        self.text_errors: dict[str, BaseException] = {}
        self.hidden: set[str] = set()

    def elements(self, selector: str) -> list[str]:
        if selector in self.appear_at and self._clock.now >= self.appear_at[selector][0]:
            return self.appear_at[selector][1]
        return self.dom.get(selector, [])

    def evaluate(self, expression: str) -> Any:
        self.evaluated.append(expression)
        if self.evaluate_error is not None:
            raise self.evaluate_error
        return self.html

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


def error_body(code: str, message: str = "boom") -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "trace_id": TRACE}}


def job_body(
    status: str,
    *,
    selectors: dict[str, str] | None = None,
    healed: list[str] | None = None,
    llm: list[str] | None = None,
    error_code: str | None = None,
    spec_fields: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": "1.0",
        "job_id": JOB_ID,
        "trace_id": TRACE,
        "status": status,
        "request": {
            "schema_version": "1.0",
            "idempotency_key": "selfheal-client-0123456789abcdef",
            "target": {"url": "https://bank.test/statement", "domain": "bank.test", "page_type": "statement",
                       "render_mode": "snapshot"},
            "extraction_spec": {"fields": spec_fields or [{"name": "balance", "type": "decimal"}]},
        },
        "created_at": NOW,
        "updated_at": NOW,
        "version": 1,
    }  # fmt: skip
    if status in ("SUCCEEDED", "HEALED"):
        body["result"] = {"data": {}, "selectors_used": selectors or {}, "healed_fields": healed or []}
        if llm is not None:  # an older server does not send the key at all
            body["result"]["llm_fields"] = llm
    if status == "FAILED":
        body["error"] = {"code": error_code or "HEAL_EXHAUSTED", "message": "page text must not be quoted"}
    return body


class FakeApi:
    """Serves ``Response`` objects from a script, one per request (the last one repeats), and records requests."""

    def __init__(self, *script: httpx.Response | Exception) -> None:
        self.script = list(script)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.script[min(len(self.requests), len(self.script)) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.content]


def respond(status: int, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body if body is not None else {}, headers=headers)


def make_client(api: Callable[[httpx.Request], httpx.Response], clock: Clock, **kwargs: Any) -> SelfHealClient:
    http = httpx.Client(transport=httpx.MockTransport(api))
    return SelfHealClient("https://api.test", KEY, http_client=http, sleep=clock.sleep, clock=clock, **kwargs)
