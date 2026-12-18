from collections.abc import Iterator
from decimal import Decimal

import pytest
from app import PRODUCTS, ConfigError, create_app, format_brl
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


def soup(client: TestClient, product_id: int = 1) -> BeautifulSoup:
    resp = client.get(f"/product/{product_id}")
    assert resp.status_code == 200
    return BeautifulSoup(resp.text, "html.parser")


def test_v1_layout_has_documented_selectors(client: TestClient) -> None:
    page = soup(client)
    assert page.select_one("h1.product-title").get_text(strip=True) == "Notebook Aurora 14"
    assert page.select_one("span.price").get_text(strip=True) == "R$ 3.499,90"
    assert "in" in page.select_one("span.stock")["class"]
    assert client.get("/product/1").headers["x-layout-version"] == "v1"


def test_v2_layout_breaks_every_v1_selector_but_keeps_data(client: TestClient) -> None:
    assert client.post("/admin/layout", json={"version": "v2"}).json() == {"version": "v2"}
    page = soup(client)
    for old in ("h1.product-title", "span.price", "span.stock"):
        assert page.select_one(old) is None, f"{old} ainda existe em v2"
    assert page.select_one("h2[data-testid=name]").get_text(strip=True) == "Notebook Aurora 14"
    assert page.select_one("[data-testid=price]").get_text(strip=True).replace("\xa0", " ") == "R$ 3.499,90"
    assert page.select_one("[data-testid=availability]")["data-state"] == "available"
    assert client.get("/product/1").headers["x-layout-version"] == "v2"


def test_v2_contains_noise_for_dom_pruning(client: TestClient) -> None:
    v1 = client.get("/product/1").text
    client.post("/admin/layout", json={"version": "v2"})
    v2 = client.get("/product/1").text
    page = BeautifulSoup(v2, "html.parser")
    assert page.find("script") and page.find("style") and page.find("svg")
    assert len(v2) > 8 * len(v1) and len(v2) > 30_000  # enough noise for pruning to be measurable
    assert len(page.select("[data-testid=related-price]")) == 2  # trap: other prices on the page


def test_three_deterministic_products(client: TestClient) -> None:
    expected = {
        1: ("Notebook Aurora 14", "3.499,90", True),
        2: ("Mouse Vento Sem Fio", "129,90", True),
        3: ("Monitor Prisma 27", "1.899,00", False),
    }
    assert set(PRODUCTS) == set(expected)
    for pid, (name, price, in_stock) in expected.items():
        page = soup(client, pid)
        assert page.select_one("h1").get_text(strip=True) == name
        assert price in page.select_one(".price").get_text()
        assert bool(page.select_one(".stock.in")) is in_stock
    # deterministic: same response byte for byte
    assert client.get("/product/1").text == client.get("/product/1").text


def test_out_of_stock_in_v2(client: TestClient) -> None:
    client.post("/admin/layout", json={"version": "v2"})
    assert soup(client, 3).select_one("[data-testid=availability]")["data-state"] == "sold-out"


def test_unknown_product_and_bad_id(client: TestClient) -> None:
    assert client.get("/product/99").status_code == 404
    assert client.get("/product/abc").status_code == 422


def test_layout_admin_validation_and_get(client: TestClient) -> None:
    assert client.get("/admin/layout").json() == {"version": "v1"}
    assert client.post("/admin/layout", json={"version": "v3"}).status_code == 422
    assert client.post("/admin/layout", json={"version": "v2", "x": 1}).status_code == 422
    client.post("/admin/layout", json={"version": "v2"})
    assert client.get("/admin/layout").json() == {"version": "v2"}


def test_chaos_mode_fails_every_nth_request_deterministically(client: TestClient) -> None:
    assert client.get("/admin/chaos").json() == {"enabled": False, "every_n": 2}
    assert client.post("/admin/chaos", json={"enabled": True, "every_n": 3}).json() == {"enabled": True, "every_n": 3}
    codes = [client.get("/product/1").status_code for _ in range(6)]
    assert codes == [200, 200, 503, 200, 200, 503]
    assert client.get("/healthz").status_code == 200  # healthcheck is never affected
    client.post("/admin/chaos", json={"enabled": True, "every_n": 3})  # reconfiguring resets the counter
    assert [client.get("/product/1").status_code for _ in range(3)] == [200, 200, 503]
    client.post("/admin/chaos", json={"enabled": False})
    assert all(client.get("/product/1").status_code == 200 for _ in range(5))


def test_chaos_503_has_retry_after(client: TestClient) -> None:
    client.post("/admin/chaos", json={"enabled": True, "every_n": 1})
    resp = client.get("/product/1")
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"


@pytest.mark.parametrize("body", [{"enabled": True, "every_n": 0}, {"enabled": True, "every_n": 101}, {"every_n": 2}])
def test_chaos_validation(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/admin/chaos", json=body).status_code == 422


def test_reset_restores_defaults(client: TestClient) -> None:
    client.post("/admin/layout", json={"version": "v2"})
    client.post("/admin/chaos", json={"enabled": True, "every_n": 1})
    assert client.post("/admin/reset").json() == {"version": "v1", "chaos": {"enabled": False, "every_n": 2}}
    assert client.get("/product/1").status_code == 200


def test_initial_layout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_LAYOUT", "v2")
    with TestClient(create_app()) as c:
        assert c.get("/admin/layout").json() == {"version": "v2"}
    monkeypatch.setenv("DEMO_LAYOUT", "lixo")
    with TestClient(create_app()) as c:
        assert c.get("/admin/layout").json() == {"version": "v1"}


def test_format_brl() -> None:
    assert format_brl(Decimal("1234567.5")) == "1.234.567,50"
    assert format_brl(Decimal("0.5")) == "0,50"
    assert format_brl(Decimal("999")) == "999,00"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def rclient(clock: FakeClock) -> Iterator[TestClient]:
    with TestClient(create_app("v1", clock)) as c:
        yield c


def layout_header(client: TestClient) -> str:
    return client.get("/product/1").headers["x-layout-version"]


def test_rotation_off_by_default(rclient: TestClient, clock: FakeClock) -> None:
    assert rclient.get("/admin/rotation").json() == {
        "every_s": 0,
        "enabled": False,
        "current": "v1",
        "next_switch_in_s": None,
    }
    clock.now += 10_000
    assert layout_header(rclient) == "v1"


def test_rotation_flips_at_boundary_and_over_cycles(rclient: TestClient, clock: FakeClock) -> None:
    assert rclient.post("/admin/rotation", json={"every_s": 60}).json() == {
        "every_s": 60,
        "enabled": True,
        "current": "v1",
        "next_switch_in_s": 60.0,
    }
    clock.now += 59.9
    assert layout_header(rclient) == "v1"
    clock.now += 0.1
    assert layout_header(rclient) == "v2"
    clock.now += 59.9
    assert layout_header(rclient) == "v2"
    clock.now += 0.1
    assert layout_header(rclient) == "v1"
    clock.now += 60 * 5
    assert layout_header(rclient) == "v2"


def test_rotation_header_matches_body_and_layout_endpoint(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/rotation", json={"every_s": 10})
    clock.now += 10
    resp = rclient.get("/product/1")
    assert resp.headers["x-layout-version"] == "v2"
    assert BeautifulSoup(resp.text, "html.parser").select_one("h2[data-testid=name]") is not None
    assert rclient.get("/admin/layout").json() == {"version": "v2"}
    assert rclient.post("/admin/reset").json()["version"] == "v1"


def test_rotation_snapshot_reports_effective_layout(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/rotation", json={"every_s": 30})
    clock.now += 45
    assert rclient.get("/admin/rotation").json() == {
        "every_s": 30,
        "enabled": True,
        "current": "v2",
        "next_switch_in_s": 15.0,
    }
    app_state = rclient.app.state.demo  # type: ignore[attr-defined]
    assert app_state.snapshot()["version"] == "v2"


def test_rotation_starts_from_currently_served_layout(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/layout", json={"version": "v2"})
    rclient.post("/admin/rotation", json={"every_s": 20})
    assert layout_header(rclient) == "v2"
    clock.now += 20
    assert layout_header(rclient) == "v1"


def test_disabling_rotation_keeps_current_layout(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/rotation", json={"every_s": 10})
    clock.now += 10
    assert rclient.post("/admin/rotation", json={"every_s": 0}).json()["enabled"] is False
    clock.now += 10
    assert layout_header(rclient) == "v2"


def test_set_layout_during_rotation_restarts_clock(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/rotation", json={"every_s": 60})
    clock.now += 50
    rclient.post("/admin/layout", json={"version": "v1"})
    clock.now += 50  # would have flipped without the restart
    assert layout_header(rclient) == "v1"
    assert rclient.get("/admin/rotation").json()["next_switch_in_s"] == 10.0
    clock.now += 10
    assert layout_header(rclient) == "v2"


def test_reset_disables_rotation(rclient: TestClient, clock: FakeClock) -> None:
    rclient.post("/admin/rotation", json={"every_s": 10})
    rclient.post("/admin/reset")
    clock.now += 100
    assert rclient.get("/admin/rotation").json()["enabled"] is False
    assert layout_header(rclient) == "v1"


@pytest.mark.parametrize(
    "body", [{"every_s": 5}, {"every_s": 9}, {"every_s": 86401}, {"every_s": -1}, {}, {"every_s": 10, "x": 1}]
)
def test_rotation_validation(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/admin/rotation", json=body).status_code == 422


def test_rotation_accepts_limits(client: TestClient) -> None:
    assert client.post("/admin/rotation", json={"every_s": 10}).status_code == 200
    assert client.post("/admin/rotation", json={"every_s": 86400}).status_code == 200


def test_rotation_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_ROTATE_EVERY_S", "45")
    with TestClient(create_app()) as c:
        assert c.get("/admin/rotation").json()["every_s"] == 45
    monkeypatch.delenv("DEMO_ROTATE_EVERY_S")
    with TestClient(create_app()) as c:
        assert c.get("/admin/rotation").json()["enabled"] is False


@pytest.mark.parametrize("raw", ["abc", "5", "-3", "86401", "1.5", ""])
def test_rotation_from_env_invalid_fails_fast(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("DEMO_ROTATE_EVERY_S", raw)
    with pytest.raises(ConfigError, match="DEMO_ROTATE_EVERY_S"):
        create_app()
