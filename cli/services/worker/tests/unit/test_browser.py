"""Playwright real (Chromium). Rode com: pytest -m browser --no-cov"""

import http.server
import socket
import threading
from collections.abc import Iterator

import pytest
from selfheal_contracts import ExtractionSpec
from worker.errors import PermanentError, TransientError
from worker.scraper.extractor import extract
from worker.scraper.fetcher import PlaywrightRenderer

from tests.helpers import DEFAULT_FIELDS, V1_SELECTORS

pytestmark = pytest.mark.browser

PAGE = b"""<html><head><link rel="stylesheet" href="/style.css"></head><body>
<img src="/pic.png"><h1 class="product-title">Teclado Mec\xc3\xa2nico</h1>
<span class="price">R$ 1.299,90</span><span class="stock">Em estoque</span>
<script>document.body.insertAdjacentHTML('beforeend', '<p id="js">renderizado por js</p>')</script>
</body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self) -> None:
        type(self).seen.append(self.path)
        status, body, ctype = 200, b"", "text/html; charset=utf-8"
        if self.path == "/page":
            body = PAGE
        elif self.path == "/missing":
            status, body = 404, b"nope"
        elif self.path == "/down":
            status, body = 503, b"down"
        elif self.path == "/style.css":
            body, ctype = b"body{}", "text/css"
        else:
            body, ctype = b"x", "image/png"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def renderer() -> PlaywrightRenderer:
    return PlaywrightRenderer(user_agent="selfheal-test/1.0", no_sandbox=True)


def test_renders_javascript_and_blocks_heavy_resources(site: str, renderer: PlaywrightRenderer) -> None:
    _Handler.seen.clear()
    page = renderer.render(f"{site}/page", 20)
    assert page.status == 200 and "renderizado por js" in page.html and "Teclado Mecânico" in page.html
    assert "/pic.png" not in _Handler.seen  # imagem bloqueada
    outcome = extract(page.html, ExtractionSpec.model_validate({"fields": DEFAULT_FIELDS}), V1_SELECTORS)
    assert outcome.data["title"] == "Teclado Mecânico" and str(outcome.data["price"]) == "1299.90"


def test_http_errors_are_classified(site: str, renderer: PlaywrightRenderer) -> None:
    with pytest.raises(PermanentError) as perm:
        renderer.render(f"{site}/missing", 20)
    assert perm.value.code == "HTTP_404"
    with pytest.raises(TransientError) as trans:
        renderer.render(f"{site}/down", 20)
    assert trans.value.code == "HTTP_503"


def test_unreachable_host_is_transient(renderer: PlaywrightRenderer) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # porta livre, ninguém escutando
    with pytest.raises(TransientError) as exc:
        renderer.render(f"http://127.0.0.1:{port}/", 10)
    assert exc.value.code == "NETWORK"


def test_metadata_endpoint_is_blocked_before_launching_browser(renderer: PlaywrightRenderer) -> None:
    with pytest.raises(PermanentError) as exc:
        renderer.render("http://169.254.169.254/latest/meta-data", 5)
    assert exc.value.code == "URL_BLOCKED"
