"""PageReader (try, heal once, retry), LiveReader and the URL helper, with fakes only."""

import pytest
from playwright.sync_api import Error as PlaywrightError
from selfheal_client import ConfigurationError, Field, HealFailedError, SelectorNotUsableError
from selfheal_client.page import LiveReader, submitted_url
from selfheal_contracts import FieldType

from tests.helpers import Clock, FakeApi, FakeLocator, FakePage, job_body, make_client, respond

OLD, NEW = ".old-balance", ".new-balance"
BALANCE = Field("balance", OLD, FieldType.DECIMAL, near_text="Saldo", pattern=r"^R\$\s*[0-9.]+,[0-9]{2}$")
HEALED = job_body("HEALED", selectors={"balance": NEW}, healed=["balance"])


@pytest.fixture
def clock() -> Clock:
    return Clock()


def test_a_working_selector_is_read_without_any_request(clock: Clock) -> None:
    page = FakePage(clock, {OLD: ["R$ 1.234,56"]})
    api = FakeApi(respond(500))
    reader = make_client(api, clock).reader(page, domain="bank.test", page_type="statement")
    assert reader.text(BALANCE) == "R$ 1.234,56"
    assert api.requests == [] and page.evaluated == [] and reader.last_heal is None


def test_slowness_is_not_mistaken_for_breakage(clock: Clock) -> None:
    page = FakePage(clock)
    page.appear_at[OLD] = (clock.now + 1.0, ["R$ 9,99"])
    api = FakeApi(respond(500))
    reader = make_client(api, clock).reader(page, domain="bank.test", page_type="statement", wait_s=2.0)
    assert reader.text(BALANCE) == "R$ 9,99"
    assert api.requests == []


def test_a_broken_selector_heals_once_and_is_remembered(clock: Clock) -> None:
    page = FakePage(clock, {NEW: ["R$ 1.234,56"]})
    api = FakeApi(respond(202, HEALED))
    reader = make_client(api, clock).reader(page, domain="bank.test", page_type="statement", wait_s=0.2)
    assert reader.text(BALANCE) == "R$ 1.234,56"
    assert reader.last_heal is not None and reader.last_heal.healed_fields == ("balance",)
    assert reader.selectors == {"balance": NEW}
    before = len(api.requests)
    assert reader.text(BALANCE) == "R$ 1.234,56"  # the remembered selector: no heal, no wait
    assert len(api.requests) == before and reader.last_heal is None
    assert page.calls[OLD] > 0 and page.calls[NEW] > 0


def test_a_wrong_but_matching_selector_is_healed_when_a_pattern_is_set(clock: Clock) -> None:
    page = FakePage(clock, {OLD: ["Saldo bloqueado"], NEW: ["R$ 5,00"]})
    api = FakeApi(respond(202, HEALED))
    reader = make_client(api, clock).reader(page, domain="bank.test", page_type="statement", wait_s=0.2)
    assert reader.text(BALANCE) == "R$ 5,00" and len(api.requests) == 1
    without_pattern = Field("balance", OLD, FieldType.DECIMAL)
    fresh = make_client(FakeApi(respond(500)), clock).reader(page, domain="bank.test", page_type="statement")
    assert fresh.text(without_pattern) == "Saldo bloqueado"  # nothing to check against: the selector is accepted


def test_heal_errors_propagate_and_nothing_is_remembered(clock: Clock) -> None:
    page = FakePage(clock)
    api = FakeApi(respond(202, job_body("FAILED")))
    reader = make_client(api, clock).reader(page, domain="bank.test", page_type="statement", wait_s=0)
    with pytest.raises(HealFailedError):
        reader.text(BALANCE)
    assert reader.selectors == {} and reader.last_heal is None


def test_last_heal_is_reset_by_every_call(clock: Clock) -> None:
    page = FakePage(clock, {NEW: ["R$ 5,00"]})
    reader = make_client(FakeApi(respond(202, HEALED)), clock).reader(
        page, domain="bank.test", page_type="statement", wait_s=0
    )
    reader.text(BALANCE)
    assert reader.last_heal is not None
    reader.text(BALANCE)
    assert reader.last_heal is None


# ------------------------------------------------------------------ LiveReader
def test_live_reader_returns_none_on_playwright_errors_and_invalid_selectors(clock: Clock) -> None:
    page = FakePage(clock, {"a": ["x"], "b": ["y"]})
    page.broken_selectors["a"] = PlaywrightError("bad selector")
    page.text_errors["b"] = PlaywrightError("detached")
    live = LiveReader(page, sleep=clock.sleep, clock=clock)
    assert live.count("a") is None and live.read("a", None, 0) is None
    assert live.count("b") == 1 and live.read("b", None, 0) is None


def test_live_reader_polls_until_the_deadline(clock: Clock) -> None:
    page = FakePage(clock)
    live = LiveReader(page, sleep=clock.sleep, clock=clock)
    assert live.read("missing", None, 0.5, poll_s=0.1) is None
    assert 0.5 <= clock.now - 1000.0 < 0.7 and len(clock.sleeps) == 5


def test_live_reader_normalizes_whitespace(clock: Clock) -> None:
    page = FakePage(clock, {"v": ["  R$\n  1,00 \t"]})
    assert LiveReader(page, sleep=clock.sleep, clock=clock).read("v", None, 0) == "R$ 1,00"


# ------------------------------------------------------------------ URL helper
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Bank.TEST/a/b?x=1#f", ("https://bank.test/a/b", "bank.test")),
        ("http://u:p@bank.test:8080/", ("http://bank.test:8080/", "bank.test")),
        ("http://[::1]:8080/a?q=1", ("http://[::1]:8080/a", "::1")),
        ("https://bank.test", ("https://bank.test", "bank.test")),
    ],
)
def test_submitted_url(raw: str, expected: tuple[str, str]) -> None:
    assert submitted_url(raw) == expected


@pytest.mark.parametrize("raw", ["", "about:blank", "javascript:1", "https://", "http://h:abc/"])
def test_submitted_url_rejects_non_http(raw: str) -> None:
    with pytest.raises(ConfigurationError):
        submitted_url(raw)


def test_a_heal_that_is_not_usable_after_all_raises(clock: Clock) -> None:
    class ChangesAfterHeal(FakePage):
        """Resolves for heal()'s own check (locator calls 2 and 3; call 1 is the failed read of the old selector), then the page changes again."""

        locators = 0

        def locator(self, selector: str) -> FakeLocator:
            self.locators += 1
            if self.locators > 3:
                self.dom[NEW] = []
            return super().locator(selector)

    page = ChangesAfterHeal(clock, {NEW: ["R$ 5,00"]})
    reader = make_client(FakeApi(respond(202, HEALED)), clock, live_wait_s=0).reader(
        page, domain="bank.test", page_type="statement", wait_s=0
    )
    with pytest.raises(SelectorNotUsableError):
        reader.text(BALANCE)
    assert reader.selectors == {}


def test_the_reader_passes_max_heal_attempts_to_the_heal_call(clock: Clock) -> None:
    page = FakePage(clock, {NEW: ["R$ 1.234,56"]})
    api = FakeApi(respond(202, HEALED))
    reader = make_client(api, clock).reader(
        page, domain="bank.test", page_type="statement", wait_s=0.2, max_heal_attempts=4
    )
    reader.text(BALANCE)
    assert api.bodies()[0]["options"]["max_heal_attempts"] == 4
