"""Obtenção do HTML: httpx (padrão) ou Chromium via Playwright (`render_mode=browser`)."""

import ipaddress
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from worker.errors import PermanentError, TransientError

_MAX_REDIRECTS = 5
_RETRYABLE_4XX = frozenset({408, 425, 429})
_BLOCKED_RESOURCES = frozenset({"image", "font", "media"})


@dataclass(frozen=True)
class FetchedPage:
    html: str
    status: int
    url: str
    elapsed_ms: int


class PageFetcher(Protocol):
    def fetch(self, url: str, render_mode: str, timeout_s: float) -> FetchedPage: ...


class BrowserRenderer(Protocol):
    def render(self, url: str, timeout_s: float) -> FetchedPage: ...


Resolver = Callable[[str], list[str]]


def _default_resolver(host: str) -> list[str]:
    try:
        return [str(info[4][0]) for info in socket.getaddrinfo(host, None)]
    except socket.gaierror:
        return []  # a requisição em si falhará com um erro de rede transitório


def check_url_allowed(url: str, resolver: Resolver = _default_resolver) -> None:
    """Defesa contra SSRF: só http(s) e nunca endereços link-local (inclui 169.254.169.254, metadados de nuvem).

    Loopback e redes privadas ficam permitidos de propósito (o demo-target vive em rede privada).
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PermanentError(f"URL inválida ou esquema não suportado: {url!r}", code="INVALID_URL")
    host = parts.hostname
    try:
        addresses = [host] if ipaddress.ip_address(host) else []
    except ValueError:
        addresses = resolver(host)
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise PermanentError(f"destino bloqueado ({ip})", code="URL_BLOCKED")


def _retry_after(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


def classify_status(status: int, retry_after: str | None = None) -> None:
    """Levanta o erro adequado para um status HTTP não-2xx."""
    if 200 <= status < 300:
        return
    if status >= 500 or status in _RETRYABLE_4XX:
        raise TransientError(f"HTTP {status}", code=f"HTTP_{status}", retry_after_s=_retry_after(retry_after))
    raise PermanentError(f"HTTP {status}", code=f"HTTP_{status}")


class HttpFetcher:
    def __init__(
        self,
        *,
        user_agent: str,
        retries: int = 1,
        retry_base_seconds: float = 0.3,
        max_bytes: int = 5_000_000,
        transport: httpx.BaseTransport | None = None,
        resolver: Resolver = _default_resolver,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = httpx.Client(headers={"User-Agent": user_agent}, transport=transport, follow_redirects=False)
        self._retries = retries
        self._retry_base = retry_base_seconds
        self._max_bytes = max_bytes
        self._resolver = resolver
        self._sleep = sleep

    def fetch(self, url: str, render_mode: str, timeout_s: float) -> FetchedPage:
        started = time.monotonic()
        last: TransientError | None = None
        for attempt in range(self._retries + 1):
            try:
                html, status, final_url = self._get(url, timeout_s)
            except TransientError as exc:
                last = exc
                if attempt < self._retries:
                    delay = self._retry_base * (2**attempt)
                    self._sleep(min(delay if exc.retry_after_s is None else max(delay, exc.retry_after_s), 5.0))
                continue
            return FetchedPage(html, status, final_url, int((time.monotonic() - started) * 1000))
        raise last if last is not None else TransientError("falha desconhecida ao buscar a página")

    def _get(self, url: str, timeout_s: float) -> tuple[str, int, str]:
        current = url
        for _ in range(_MAX_REDIRECTS + 1):
            check_url_allowed(current, self._resolver)
            try:
                with self._client.stream("GET", current, timeout=httpx.Timeout(timeout_s)) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and "location" in response.headers:
                        current = urljoin(current, response.headers["location"])
                        continue
                    classify_status(response.status_code, response.headers.get("retry-after"))
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > self._max_bytes:
                            raise PermanentError(f"página maior que {self._max_bytes} bytes", code="PAGE_TOO_LARGE")
                    return (
                        bytes(body).decode(response.encoding or "utf-8", errors="replace"),
                        response.status_code,
                        current,
                    )
            except httpx.TimeoutException as exc:
                raise TransientError(f"timeout ao buscar {current}", code="TIMEOUT") from exc
            except (httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
                raise PermanentError(f"URL inválida: {exc}", code="INVALID_URL") from exc
            except httpx.TransportError as exc:
                raise TransientError(f"erro de rede: {exc}", code="NETWORK") from exc
        raise PermanentError("redirecionamentos demais", code="TOO_MANY_REDIRECTS")

    def close(self) -> None:
        self._client.close()


class PlaywrightRenderer:
    """Renderiza com Chromium: contexto efêmero por página e bloqueio de imagens/fontes/mídia.

    O Playwright síncrono é preso à thread que o cria, então cada render abre (e fecha) o seu próprio
    navegador. É mais lento que httpx; use `render_mode=browser` só quando a página precisa de JavaScript.
    """

    def __init__(self, *, user_agent: str, no_sandbox: bool = False, resolver: Resolver = _default_resolver) -> None:
        self._user_agent = user_agent
        self._no_sandbox = no_sandbox
        self._resolver = resolver

    def render(self, url: str, timeout_s: float) -> FetchedPage:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright

        check_url_allowed(url, self._resolver)
        started = time.monotonic()
        args = ["--disable-dev-shm-usage"] + (["--no-sandbox"] if self._no_sandbox else [])
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, args=args)
                try:
                    context = browser.new_context(user_agent=self._user_agent)
                    context.route("**/*", self._route)
                    page = context.new_page()
                    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
                    status = response.status if response is not None else 200
                    classify_status(status, response.headers.get("retry-after") if response else None)
                    html = page.content()
                    final_url = page.url
                finally:
                    browser.close()
        except PlaywrightTimeout as exc:
            raise TransientError(f"timeout ao renderizar {url}", code="TIMEOUT") from exc
        except PlaywrightError as exc:
            code = "NETWORK" if "net::ERR_" in str(exc) else "BROWSER_ERROR"
            raise TransientError(f"erro do navegador: {str(exc).splitlines()[0]}", code=code) from exc
        return FetchedPage(html, status, final_url, int((time.monotonic() - started) * 1000))

    @staticmethod
    def _route(route: Any) -> None:
        if route.request.resource_type in _BLOCKED_RESOURCES:
            route.abort()
        else:
            route.continue_()


class CompositeFetcher:
    """Despacha por render_mode: `http` -> HttpFetcher, `browser` -> renderer."""

    def __init__(self, http: HttpFetcher, browser: BrowserRenderer) -> None:
        self._http = http
        self._browser = browser

    def fetch(self, url: str, render_mode: str, timeout_s: float) -> FetchedPage:
        if render_mode == "browser":
            return self._browser.render(url, timeout_s)
        return self._http.fetch(url, render_mode, timeout_s)
