from collections.abc import Callable

import httpx
import pytest
from worker.errors import PermanentError, TransientError
from worker.scraper.fetcher import (
    CompositeFetcher,
    FetchedPage,
    HttpFetcher,
    check_url_allowed,
    classify_status,
)

URL = "http://demo-target:8080/product/1"


def fetcher(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    retries: int = 0,
    max_bytes: int = 1_000_000,
    sleeps: list[float] | None = None,
) -> HttpFetcher:
    return HttpFetcher(
        user_agent="selfheal-test/1.0",
        retries=retries,
        retry_base_seconds=0.5,
        max_bytes=max_bytes,
        transport=httpx.MockTransport(handler),
        resolver=lambda _host: ["10.0.0.5"],
        sleep=(sleeps if sleeps is not None else []).append,
    )


def test_success_sends_user_agent_and_decodes_body() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ua"] = request.headers["user-agent"]
        return httpx.Response(
            200, content="<h1>Olá, preço R$ 1</h1>".encode(), headers={"content-type": "text/html; charset=utf-8"}
        )

    page = fetcher(handler).fetch(URL, "http", 5)
    assert seen["ua"] == "selfheal-test/1.0" and "Olá" in page.html and page.status == 200 and page.url == URL


@pytest.mark.parametrize("status", [404, 410, 400, 401, 403, 422])
def test_4xx_is_permanent(status: int) -> None:
    with pytest.raises(PermanentError) as exc:
        fetcher(lambda r: httpx.Response(status)).fetch(URL, "http", 5)
    assert exc.value.code == f"HTTP_{status}"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 425, 429])
def test_5xx_and_throttling_are_transient(status: int) -> None:
    with pytest.raises(TransientError) as exc:
        fetcher(lambda r: httpx.Response(status)).fetch(URL, "http", 5)
    assert exc.value.code == f"HTTP_{status}"


def test_retry_after_is_exposed() -> None:
    with pytest.raises(TransientError) as exc:
        fetcher(lambda r: httpx.Response(429, headers={"retry-after": "7"})).fetch(URL, "http", 5)
    assert exc.value.retry_after_s == 7.0
    with pytest.raises(TransientError) as exc2:
        fetcher(lambda r: httpx.Response(503, headers={"retry-after": "soon"})).fetch(URL, "http", 5)
    assert exc2.value.retry_after_s is None


def test_inner_retries_are_limited_and_back_off() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, text="ok")

    assert fetcher(handler, retries=2, sleeps=sleeps).fetch(URL, "http", 5).html == "ok"
    assert len(calls) == 3 and sleeps == [0.5, 1.0]

    calls.clear()

    def always_503(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(TransientError):
        fetcher(always_503, retries=1).fetch(URL, "http", 5)
    assert len(calls) == 2  # 1 tentativa + 1 retry, nunca mais


def test_permanent_errors_are_not_retried() -> None:
    calls: list[int] = []

    def not_found(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404)

    with pytest.raises(PermanentError):
        fetcher(not_found, retries=3).fetch(URL, "http", 5)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [(httpx.ReadTimeout("t"), "TIMEOUT"), (httpx.ConnectTimeout("t"), "TIMEOUT"), (httpx.ConnectError("c"), "NETWORK"),
     (httpx.RemoteProtocolError("p"), "NETWORK")],
)  # fmt: skip
def test_network_failures_are_transient(error: Exception, code: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(TransientError) as exc:
        fetcher(handler).fetch(URL, "http", 5)
    assert exc.value.code == code


def test_redirects_are_followed_and_capped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "/product/1"})
        return httpx.Response(200, text="final")

    page = fetcher(handler).fetch("http://demo-target:8080/old", "http", 5)
    assert page.html == "final" and page.url == "http://demo-target:8080/product/1"
    with pytest.raises(PermanentError) as exc:
        fetcher(lambda r: httpx.Response(302, headers={"location": "/loop"})).fetch(URL, "http", 5)
    assert exc.value.code == "TOO_MANY_REDIRECTS"


def test_redirect_to_metadata_endpoint_is_blocked() -> None:
    handler = lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})  # noqa: E731
    with pytest.raises(PermanentError) as exc:
        fetcher(handler).fetch(URL, "http", 5)
    assert exc.value.code == "URL_BLOCKED"


def test_page_size_limit() -> None:
    with pytest.raises(PermanentError) as exc:
        fetcher(lambda r: httpx.Response(200, content=b"x" * 5000), max_bytes=1000).fetch(URL, "http", 5)
    assert exc.value.code == "PAGE_TOO_LARGE"


@pytest.mark.parametrize("url", ["ftp://x/y", "file:///etc/passwd", "javascript:alert(1)", "http://", "//x/y"])
def test_invalid_urls_are_permanent(url: str) -> None:
    with pytest.raises(PermanentError) as exc:
        check_url_allowed(url)
    assert exc.value.code == "INVALID_URL"


@pytest.mark.parametrize(
    "url", ["http://169.254.169.254/x", "http://[fe80::1]/x", "http://0.0.0.0/", "http://224.0.0.1/"]
)
def test_blocked_destinations(url: str) -> None:
    with pytest.raises(PermanentError) as exc:
        check_url_allowed(url)
    assert exc.value.code == "URL_BLOCKED"


def test_dns_resolving_to_link_local_is_blocked_but_private_and_loopback_are_allowed() -> None:
    with pytest.raises(PermanentError):
        check_url_allowed("http://evil.example/x", resolver=lambda _h: ["169.254.169.254"])
    for ok in ("http://127.0.0.1:8080/x", "http://10.0.0.7/x", "http://[::1]/x"):
        check_url_allowed(ok)
    check_url_allowed("http://demo-target/x", resolver=lambda _h: ["172.18.0.3"])
    check_url_allowed("http://nao-resolve.invalid/x", resolver=lambda _h: [])  # a rede falhará depois, como Transient


def test_classify_status_ok_range() -> None:
    classify_status(200)
    classify_status(299)


def test_composite_dispatches_by_render_mode() -> None:
    class Browser:
        def render(self, url: str, timeout_s: float) -> FetchedPage:
            return FetchedPage("browser", 200, url, 1)

    composite = CompositeFetcher(fetcher(lambda r: httpx.Response(200, text="http")), Browser())
    assert composite.fetch(URL, "http", 5).html == "http"
    assert composite.fetch(URL, "browser", 5).html == "browser"
