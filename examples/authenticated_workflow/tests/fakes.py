"""Doubles for the unit tests: a fake demo-target (admin API + site state), a fake page and a fake ingest API."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import run
from selfheal_client import SelfHealClient

JOB_ID = "01JABCDEFGHJKMNPQRSTVWXYZ0"
TRACE = "b" * 32
NOW = "2026-01-01T00:00:00Z"
API_KEY = "test-key-0123456789"

V1_DOM = {".summary .row:nth-child(2) .v": "R$ 1.234,56", ".list .item:nth-child(2) .v": "R$ 245,50"}
V2_DOM = {".cards .card:nth-child(2) .amt": "R$ 1.234,56", ".inst li:nth-child(2) .amt": "R$ 245,50"}
V2_SELECTORS = {"balance": ".cards .card:nth-child(2) .amt", "second_installment": ".inst li:nth-child(2) .amt"}


class FakeDemo:
    """State of a fake demo-target; ``handler`` serves its admin API through ``httpx.MockTransport``."""

    def __init__(self, layout: str = "v1") -> None:
        self.layout = layout
        self.logins = 0
        self.rotating = False
        self.fail_set_layout = False
        self.layouts_set: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/admin/layout" and request.method == "POST":
            if self.fail_set_layout:
                return httpx.Response(500)
            self.layout = json.loads(request.content)["version"]
            self.layouts_set.append(self.layout)
        if path in ("/admin/layout",):
            return httpx.Response(200, json={"version": self.layout})
        if path == "/admin/logins":
            return httpx.Response(200, json={"logins": self.logins, "sessions": 1})
        if path == "/admin/rotation":
            return httpx.Response(200, json={"enabled": self.rotating})
        return httpx.Response(404)

    def admin(self) -> run.DemoAdmin:
        return run.DemoAdmin("http://demo.test", httpx.Client(transport=httpx.MockTransport(self.handler)))


class FakeLocator:
    def __init__(self, page: "FakeSite", selector: str) -> None:
        self._page, self._selector = page, selector

    def count(self) -> int:
        return 1 if self._selector in self._page.dom() else 0

    def inner_text(self) -> str:
        return self._page.dom()[self._selector]

    def is_visible(self) -> bool:
        return True


class FakeSite:
    """A page that follows the demo-target's flow; its DOM depends on the fake demo's current layout."""

    def __init__(self, demo: FakeDemo, base: str = "http://demo.test") -> None:
        self._demo = demo
        self.url = base
        self.actions: list[str] = []
        self.relogin_on_reload = False
        self.breaks_selectors = True  # False: the v1 selectors keep working after the layout switch
        self.wrong_value = False

    def dom(self) -> dict[str, str]:
        if self._demo.layout == "v1" or not self.breaks_selectors:
            dom = dict(V1_DOM)
            if self._demo.layout == "v2":
                dom.update(V2_DOM)
        else:
            dom = dict(V2_DOM)
        if self.wrong_value:
            dom = {selector: "R$ 0,01" for selector in dom}
        return dom

    def goto(self, url: str) -> object:
        self.actions.append(f"goto {url}")
        self.url = url
        return None

    def fill(self, selector: str, value: str) -> None:
        self.actions.append(f"fill {selector}")

    def click(self, selector: str) -> None:
        self.actions.append(f"click {selector}")
        if selector == "button[type=submit]":
            self._demo.logins += 1

    def wait_for_url(self, url: str) -> None:
        self.actions.append(f"wait {url}")
        self.url = url

    def reload(self) -> object:
        self.actions.append("reload")
        if self.relogin_on_reload:
            self._demo.logins += 1
        return None

    def evaluate(self, expression: str) -> Any:
        return "<html><body>fictitious statement</body></html>"

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def cookie(self) -> str:
        return f"session-{self._demo.logins}"


def job_body(status: str, selectors: dict[str, str], healed: list[str]) -> dict[str, Any]:
    return {
        "schema_version": "1.0", "job_id": JOB_ID, "trace_id": TRACE, "status": status,
        "request": {
            "schema_version": "1.0", "idempotency_key": "selfheal-client-0123456789abcdef",
            "target": {"url": "http://demo.test/account/statement", "domain": "demo.test", "page_type": "statement",
                       "render_mode": "snapshot"},
            "extraction_spec": {"fields": [{"name": "balance", "type": "decimal"}]},
        },
        "result": {"data": {}, "selectors_used": selectors, "healed_fields": healed, "llm_fields": healed},
        "created_at": NOW, "updated_at": NOW, "version": 1,
    }  # fmt: skip


class FakeIngest:
    """Answers each POST /jobs with a finished job whose selector is the v2 one of the requested field."""

    def __init__(self, *, healed: bool = True, status: int = 202) -> None:
        self.healed = healed
        self.status = status
        self.posts: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.status >= 400:
            return httpx.Response(self.status, json={"error": {"code": "NOPE", "message": "rejected"}})
        body = json.loads(request.content)
        self.posts.append(body)
        name = body["extraction_spec"]["fields"][0]["name"]
        job = job_body(
            "HEALED" if self.healed else "SUCCEEDED", {name: V2_SELECTORS[name]}, [name] if self.healed else []
        )
        return httpx.Response(self.status, json=job)


class Clock:
    """Deterministic time: sleeping advances it, so polling loops take no real time."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_client(api: Callable[[httpx.Request], httpx.Response]) -> SelfHealClient:
    clock = Clock()
    http = httpx.Client(transport=httpx.MockTransport(api))
    return SelfHealClient("https://api.test", API_KEY, http_client=http, sleep=clock.sleep, clock=clock, live_wait_s=0)
