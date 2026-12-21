"""The fictitious bank flow behind a login: /login -> /account -> /account/statement (layouts v1/v2)."""

from collections.abc import Iterator

import pytest
from app import DEMO_PASSWORD, DEMO_USER, MAX_LOGIN_BODY, SESSION_COOKIE, create_app
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

V1 = {"balance": ".summary .row:nth-child(2) .v", "second": ".list .item:nth-child(2) .v"}
V2 = {"balance": ".cards .card:nth-child(2) .amt", "second": ".inst li:nth-child(2) .amt"}


@pytest.fixture
def web() -> Iterator[TestClient]:
    with TestClient(create_app("v1"), follow_redirects=False) as c:
        yield c


FORM = {"content-type": "application/x-www-form-urlencoded"}


def login(web: TestClient, user: str = DEMO_USER, password: str = DEMO_PASSWORD) -> int:
    return web.post("/login", content=f"username={user}&password={password}", headers=FORM).status_code


def text(web: TestClient, selector: str) -> str:
    page = BeautifulSoup(web.get("/account/statement").text, "html.parser")
    matches = page.select(selector)
    assert len(matches) == 1, selector
    return " ".join(matches[0].get_text(" ").split())


def test_login_page_shows_the_fictitious_credentials(web: TestClient) -> None:
    resp = web.get("/login")
    assert resp.status_code == 200
    assert DEMO_USER in resp.text and DEMO_PASSWORD in resp.text
    page = BeautifulSoup(resp.text, "html.parser")
    assert page.select_one("input[type=password]") is not None


@pytest.mark.parametrize("path", ["/account", "/account/statement"])
def test_unauthenticated_access_redirects_to_login(web: TestClient, path: str) -> None:
    resp = web.get(path)
    assert resp.status_code == 303 and resp.headers["location"] == "/login"


def test_invalid_credentials_are_rejected_without_a_session(web: TestClient) -> None:
    assert login(web, DEMO_USER, "wrong") == 401
    assert login(web, "someone", DEMO_PASSWORD) == 401
    assert web.post("/login", content="", headers=FORM).status_code == 401
    assert SESSION_COOKIE not in web.cookies
    assert web.get("/admin/logins").json() == {"logins": 0, "sessions": 0}
    assert "inválidos" in web.post("/login", content="username=a&password=b", headers=FORM).text


def test_oversized_login_body_is_rejected(web: TestClient) -> None:
    resp = web.post("/login", content="x" * (MAX_LOGIN_BODY + 1), headers=FORM)
    assert resp.status_code == 413


def test_login_sets_an_http_only_session_cookie_and_counts(web: TestClient) -> None:
    resp = web.post("/login", content=f"username={DEMO_USER}&password={DEMO_PASSWORD}", headers=FORM)
    assert resp.status_code == 303 and resp.headers["location"] == "/account"
    cookie = resp.headers["set-cookie"].lower()
    assert f"{SESSION_COOKIE}=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert web.get("/admin/logins").json() == {"logins": 1, "sessions": 1}
    assert web.get("/login").headers["location"] == "/account"  # already logged in


def test_forged_cookie_is_not_a_session(web: TestClient) -> None:
    web.cookies.set(SESSION_COOKIE, "forged")
    assert web.get("/account").status_code == 303


def test_account_links_to_the_statement(web: TestClient) -> None:
    login(web)
    resp = web.get("/account")
    assert resp.status_code == 200
    assert BeautifulSoup(resp.text, "html.parser").select_one("a[href='/account/statement']") is not None


def test_v1_statement_values_labels_and_currency_symbol(web: TestClient) -> None:
    login(web)
    resp = web.get("/account/statement")
    assert resp.headers["x-layout-version"] == "v1"
    assert text(web, V1["balance"]) == "R$ 1.234,56"
    assert text(web, V1["second"]) == "R$ 245,50"
    page = BeautifulSoup(resp.text, "html.parser")
    labels = [r.select_one(".k").get_text(strip=True) for r in page.select(".summary .row")]
    assert labels == ["Limite", "Saldo", "Investimentos"]
    assert page.select_one(".summary .row:nth-child(2) .c").get_text(strip=True) == "R$"  # symbol in its own element
    assert len(page.select(".list .item")) == 3


def test_v2_breaks_every_v1_selector_and_keeps_the_values(web: TestClient) -> None:
    login(web)
    web.post("/admin/layout", json={"version": "v2"})
    resp = web.get("/account/statement")
    assert resp.headers["x-layout-version"] == "v2"
    page = BeautifulSoup(resp.text, "html.parser")
    for selector in V1.values():
        assert page.select_one(selector) is None
    assert text(web, V2["balance"]) == "R$ 1.234,56"
    assert text(web, V2["second"]) == "R$ 245,50"
    titles = [c.select_one(".t").get_text(strip=True) for c in page.select(".cards .card")]
    assert titles == ["Limite", "Saldo", "Investimentos", "Saldo"]  # the 4th is the stylesheet-hidden decoy
    assert "legacy" in page.select(".cards .card")[3]["class"]
    assert "display:none" in resp.text.replace(" ", "")  # hidden by the stylesheet, not inline
    assert page.select_one(".cards .card.legacy").get("style") is None
    assert page.find("svg") is not None and page.find("script") is not None


def test_statement_follows_rotation() -> None:
    clock = {"now": 1000.0}
    with TestClient(create_app("v1", lambda: clock["now"]), follow_redirects=False) as rot:
        login(rot)
        rot.post("/admin/rotation", json={"every_s": 10})
        assert rot.get("/account/statement").headers["x-layout-version"] == "v1"
        clock["now"] += 10
        assert rot.get("/account/statement").headers["x-layout-version"] == "v2"


def test_reset_drops_sessions_and_the_login_count(web: TestClient) -> None:
    login(web)
    web.post("/admin/reset")
    assert web.get("/admin/logins").json() == {"logins": 0, "sessions": 0}
    assert web.get("/account").status_code == 303


def test_pages_are_not_cached(web: TestClient) -> None:
    login(web)
    for path in ("/login", "/account", "/account/statement"):
        resp = web.get(path)
        assert resp.headers.get("cache-control") == "no-store" or resp.status_code == 303


def test_existing_product_page_is_unaffected(web: TestClient) -> None:
    resp = web.get("/product/1")
    assert resp.status_code == 200 and resp.headers["x-layout-version"] == "v1"
