"""Real Chromium against a local page: what the serializer sends and what it leaves alone.

Run with: pytest -m browser --no-cov
"""

import http.server
import threading
import time
from collections.abc import Iterator

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import Browser, Page, sync_playwright
from selfheal_client import Field, SelectorNotUsableError, SelfHealClient, capture_html
from selfheal_client.page import SERIALIZE_JS
from selfheal_contracts import FieldSpec, FieldType
from worker.healing.validator import validate_selector

from tests.helpers import Clock, FakeApi, job_body, make_client, respond

pytestmark = pytest.mark.browser

CSS = b".decoy{display:none}.ghost{visibility:hidden}.ghost .shown{visibility:visible}"
PAGE = b"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><link rel="stylesheet" href="/s.css">
<style>.inline-hidden{display:none}</style><script>window.marker = 1</script></head>
<body>
<!-- a comment before the list -->
<ul id="list"><li>one</li><!-- between --><li>two</li><li class="decoy">three-hidden</li><li>four</li></ul>
<section id="bal"><span class="k">Saldo</span><b class="v">R$ 10,00</b></section>
<div class="decoy"><span class="k">Saldo</span><b class="v" id="decoy-v">R$ 999,00</b></div>
<div class="ghost"><b id="ghost-v">R$ 888,00</b><b class="shown" id="shown-v">R$ 777,00</b></div>
<div class="inline-hidden"><b id="inline-v">R$ 666,00</b></div>
<img id="pix" src="data:image/png;base64,AAAA" srcset="data:image/png;base64,BBBB 1x, /real.png 2x" title="plain">
<a id="lnk" href="data:text/html,secret">x</a>
<div id="bg" style="background:url(data:image/png;base64,CCCC) no-repeat;display:block">bg</div>
<form><input id="pw" type="password" value="hunter2"><input id="user" type="text" value="alice"></form>
<svg id="icon" width="10" height="10"><circle r="3"/><title>icon-title</title></svg>
<noscript>enable-javascript</noscript><template id="tpl"><p>template-content</p></template>
<script id="s1">var secretToken = 'abc123';</script>
</body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body, ctype = (CSS, "text/css") if self.path == "/s.css" else (PAGE, "text/html; charset=utf-8")
        self.send_response(200)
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


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        chromium = pw.chromium.launch(args=["--no-sandbox"])
        yield chromium
        chromium.close()


@pytest.fixture
def page(browser: Browser, site: str) -> Iterator[Page]:
    context = browser.new_context()
    live = context.new_page()
    live.goto(f"{site}/")
    yield live
    context.close()


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def spec(name: str = "balance", **expect: str) -> FieldSpec:
    return Field(name, ".x", FieldType.DECIMAL, pattern=expect.get("pattern"), near_text=expect.get("near_text")).spec()


def test_nth_child_positions_are_preserved(page: Page) -> None:
    sent = soup(capture_html(page))
    for selector in (
        "#list li:nth-child(1)",
        "#list li:nth-child(2)",
        "#list li:nth-child(3)",
        "#list li:nth-child(4)",
    ):
        live_text = page.locator(selector).text_content()
        copy = sent.select_one(selector)
        assert copy is not None and copy.get_text() == live_text, selector
    # elements whose content is emptied are still there, in place
    assert [t.name for t in sent.select("head > *")] == ["meta", "link", "style", "script"]
    assert sent.select_one("script#s1") is not None and sent.select_one("svg#icon") is not None


def test_the_live_page_is_not_modified(page: Page) -> None:
    before = page.content()
    marked_before = page.evaluate("document.querySelectorAll('[aria-hidden]').length")
    capture_html(page)
    capture_html(page)
    assert page.content() == before
    assert page.evaluate("document.querySelectorAll('[aria-hidden]').length") == marked_before == 0
    assert page.evaluate("window.marker") == 1  # scripts were not touched either
    assert page.locator("#pw").input_value() == "hunter2"


def test_script_style_svg_noscript_template_lose_their_content_but_stay(page: Page) -> None:
    sent = soup(capture_html(page))
    for selector in ("script#s1", "head style", "svg#icon", "noscript", "template#tpl"):
        element = sent.select_one(selector)
        assert element is not None and element.get_text() == "" and not element.find(True), selector
    html = capture_html(page)
    for leaked in ("secretToken", "abc123", "enable-javascript", "template-content", "icon-title", "inline-hidden{"):
        assert leaked not in html


def test_data_uris_comments_and_password_values_are_removed(page: Page) -> None:
    html = capture_html(page)
    sent = soup(html)
    for leaked in ("AAAA", "BBBB", "CCCC", "text/html,secret", "hunter2", "a comment before", "between"):
        assert leaked not in html, leaked
    pix = sent.select_one("#pix")
    assert pix is not None and pix["src"] == "" and pix["srcset"] == "" and pix["title"] == "plain"
    assert sent.select_one("#lnk")["href"] == ""  # type: ignore[index]
    assert "display:block" in sent.select_one("#bg")["style"].replace(" ", "")  # type: ignore[index, union-attr]
    assert sent.select_one("#pw")["value"] == ""  # type: ignore[index]
    assert sent.select_one("#user")["value"] == "alice"  # type: ignore[index]
    assert sent.select_one("#bal .v") is not None  # the real content is untouched


def test_stylesheet_hidden_elements_are_marked_for_the_worker(page: Page) -> None:
    sent = soup(capture_html(page))
    marked = {" ".join(el.get_attribute_list("class")) for el in sent.select("[aria-hidden=true]")}
    assert marked == {"decoy", "ghost", "inline-hidden"}  # the first hidden element of each subtree
    assert sent.select_one("#decoy-v").find_parent(attrs={"aria-hidden": "true"}) is not None  # type: ignore[union-attr]
    assert sent.select_one("#bal").get("aria-hidden") is None  # type: ignore[union-attr]
    assert sent.select_one("li.decoy")["aria-hidden"] == "true"  # type: ignore[index]


def test_the_workers_validator_rejects_decoys_only_thanks_to_the_marking(page: Page) -> None:
    field = spec(near_text="Saldo", pattern=r"^R\$\s*[0-9.]+,[0-9]{2}$")
    raw = page.content()  # what the worker would see without the marking: the decoy looks visible
    sent = capture_html(page)
    for decoy in ("#decoy-v", "#ghost-v", "#inline-v"):
        assert validate_selector(sent, field, decoy).ok is False, decoy
    assert validate_selector(raw, field, "#decoy-v").ok is True  # the failure mode the marking exists to prevent
    assert validate_selector(sent, field, "#bal .v").ok is True


def test_selectors_still_resolve_identically_on_the_serialized_copy(page: Page) -> None:
    sent = soup(capture_html(page))
    for selector in ("#bal .v", "#list li:nth-child(4)", "#bal > span.k + b.v", "section#bal b", "#shown-v"):
        assert len(sent.select(selector)) == page.locator(selector).count() == 1, selector
    assert sent.select_one("#bal .v").get_text() == page.locator("#bal .v").text_content()  # type: ignore[union-attr]


def test_a_real_page_object_drives_heal_and_the_reader(page: Page, site: str) -> None:
    """Also proves, under mypy --strict, that Playwright's own Page satisfies the client's PageLike protocol."""
    clock = Clock()
    job = job_body("HEALED", selectors={"balance": "#bal .v"}, healed=["balance"])
    api = FakeApi(respond(202, job))
    client: SelfHealClient = make_client(api, clock, live_wait_s=0.5)
    domain = "127.0.0.1"
    outcome = client.heal(page, domain=domain, page_type="statement", fields=[spec(pattern=r"^R\$ [0-9,]+$")])
    assert dict(outcome.selectors) == {"balance": "#bal .v"}
    reader = client.reader(page, domain=domain, page_type="statement", wait_s=0.3)
    field = Field("balance", "#gone", FieldType.DECIMAL, pattern=r"^R\$ [0-9,]+$")
    assert reader.text(field) == "R$ 10,00" and reader.last_heal is not None
    assert reader.text(field) == "R$ 10,00" and reader.last_heal is None
    # a selector that matches only a CSS-hidden element is not accepted on the live page
    hidden_job = job_body("HEALED", selectors={"balance": "#decoy-v"}, healed=["balance"])
    with pytest.raises(SelectorNotUsableError):
        make_client(FakeApi(respond(202, hidden_job)), clock, live_wait_s=0.2).heal(
            page, domain=domain, page_type="statement", fields=[spec()]
        )


def test_serializing_a_large_page_is_fast_and_stays_within_limits(browser: Browser) -> None:
    rows = "".join(f'<li class="r{i % 7}"><span>item {i}</span><b>{i}</b></li>' for i in range(20_000))
    page = browser.new_page()
    page.set_content(f"<html><body><ul>{rows}</ul></body></html>")
    started = time.monotonic()
    html = capture_html(page)
    elapsed = time.monotonic() - started
    page.close()
    assert html.count("<li") == 20_000
    assert elapsed < 5.0, f"serialization took {elapsed:.2f}s"


def test_the_script_is_a_single_function_expression() -> None:
    assert SERIALIZE_JS.lstrip().startswith("() =>")
