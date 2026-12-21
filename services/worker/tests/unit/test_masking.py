"""Masking of personal data: the primitives, the pruner's masked rendering, and the masked validator/extractor details."""

import time
from typing import Any

import pytest
from bs4 import BeautifulSoup
from selfheal_contracts import ExtractionSpec, FieldSpec
from worker.errors import SelectorBrokenError
from worker.healing.masking import (
    EMAIL_PLACEHOLDER,
    mask_attribute,
    mask_emails,
    mask_identifier,
    mask_text,
)
from worker.healing.pruner import _PROFILES, _Builder, _rendered, compute_fingerprint, prune_dom
from worker.healing.validator import near_text_reason, snippet, validate_selector
from worker.scraper.extractor import extract

from tests.helpers import demo_html


# ------------------------------------------------------------------ primitives
@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("R$ 1.234,56", "R$ 9.999,99"),
        ("Saldo: -R$ 0,05 em 21/12/2026", "Saldo: -R$ 9,99 em 99/99/9999"),
        ("no digits here", "no digits here"),
        ("", ""),
        ("٣٤٥ (arabic-indic)", "999 (arabic-indic)"),
    ],
)
def test_mask_text_turns_every_digit_into_nine_and_keeps_the_format(raw: str, masked: str) -> None:
    assert mask_text(raw) == masked


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("write to maria.souza+bank@mail.example.com now", f"write to {EMAIL_PLACEHOLDER} now"),
        ("a@b.co", EMAIL_PLACEHOLDER),
        ("x a@b.co, c_d@e-f.org.", f"x {EMAIL_PLACEHOLDER}, {EMAIL_PLACEHOLDER}."),
        ("@handle and a@localhost and @", "@handle and a@localhost and @"),
        ("a@@b.com", "a@@b.com"),
        ("user@example.com@evil.com", f"{EMAIL_PLACEHOLDER}@evil.com"),
    ],
)
def test_mask_emails(raw: str, masked: str) -> None:
    assert mask_emails(raw) == masked


def test_emails_are_replaced_before_digits_so_the_placeholder_stays_readable() -> None:
    assert mask_text("joao.12@mail.com 12") == f"{EMAIL_PLACEHOLDER} 99"


def test_identifiers_keep_short_digit_runs_and_mask_long_ones() -> None:
    assert mask_identifier("row-3 col-12 acct-123456 id99999") == "row-3 col-12 acct-999999 id99999"
    assert mask_identifier("x-1234567890") == "x-9999999999"
    assert mask_identifier("who-me@example.com 1234567") == f"{EMAIL_PLACEHOLDER} 9999999"


def test_attributes_are_masked_by_what_they_are_for() -> None:
    kept = ("id", "class", "name", "role", "itemprop", "type", "for", "data-testid", "data-test", "data-qa", "data-cy")
    for name in kept:
        assert mask_attribute(name, "item-42") == "item-42", name
        assert mask_attribute(name, "acct-0012345678") == "acct-9999999999", name
    for name in ("value", "content", "datetime", "href", "title", "aria-label", "aria-valuenow", "data-balance"):
        assert mask_attribute(name, "item-42") == "item-99", name


def test_masking_is_linear_on_hostile_input() -> None:
    # quadratic behaviour on any of these would take minutes (or hours), not seconds
    hostile = ["a" * 3_000_000, "a@" * 150_000, "@" * 300_000, "a." * 300_000 + "@", "1" * 3_000_000]
    started = time.monotonic()
    for text in hostile:
        mask_text(text)
    assert time.monotonic() - started < 20.0


# ------------------------------------------------------------------ pruner
PAGE = """<html><head><title>Account 1234567</title></head><body>
<div id="acct-1234567" class="card col-2" data-testid="row-3" aria-label="Balance 4521" data-raw="9988">
  <span class="owner">Contact maria.souza@example.com</span>
  <span itemprop="price" content="1234.56" data-v-abc="123">R$ 1.234,56</span>
  <a href="/statement/20261221?id=55" title="Statement 2026">Statement</a>
  <button type="submit" name="otp" value="778899">Send 2 codes</button>
</div></body></html>"""


def test_pruned_dom_is_masked_but_keeps_what_selectors_are_built_from() -> None:
    html = prune_dom(PAGE, field_hints=["price"], mask=True).html
    assert "R$ 9.999,99" in html and EMAIL_PLACEHOLDER in html
    assert 'content="9999.99"' in html and 'aria-label="Balance 9999"' in html and 'data-raw="9999"' in html
    assert 'value="999999"' in html and 'href="/statement/99999999"' in html
    assert 'id="acct-9999999"' in html  # a run of 7 digits in an id is masked
    assert 'class="card col-2"' in html and 'data-testid="row-3"' in html and 'itemprop="price"' in html
    assert "<title>Account 9999999</title>" in html
    for leaked in ("1.234,56", "maria.souza", "1234567", "778899", "4521", "20261221"):
        assert leaked not in html


def test_without_mask_the_output_is_the_original_content() -> None:
    html = prune_dom(PAGE, field_hints=["price"]).html
    assert "R$ 1.234,56" in html and "maria.souza@example.com" in html and 'value="778899"' in html


def test_hints_are_matched_against_the_original_content_and_the_fingerprint_does_not_change() -> None:
    plain = prune_dom(PAGE, field_hints=["1.234,56"])
    masked = prune_dom(PAGE, field_hints=["1.234,56"], mask=True)
    assert masked.protected_nodes == plain.protected_nodes >= 1
    assert masked.fingerprint == plain.fingerprint == compute_fingerprint(PAGE)
    assert "1.234,56" not in masked.html  # protected because of the original text, rendered masked


def test_masking_does_not_change_the_fingerprint_of_a_real_page() -> None:
    page = demo_html("v2")
    assert prune_dom(page, mask=True).fingerprint == prune_dom(page).fingerprint


def test_masking_applies_to_flattened_deep_nodes_too() -> None:
    deep = "<div>" * 160 + "<p>balance 7654321 ana@mail.com</p>" + "</div>" * 160
    html = prune_dom(f"<body>{deep}</body>", mask=True).html
    assert "7654321" not in html and "ana@mail.com" not in html and "balance 9999999" in html


def test_the_size_limit_is_applied_to_the_masked_text() -> None:
    page = "<body>" + "".join(f"<p class='r{i}'>mail me at person{i}@example.com</p>" for i in range(400)) + "</body>"
    pruned = prune_dom(page, max_chars=2000, mask=True)
    assert pruned.trimmed and len(pruned.html) <= 2000 and "person" not in pruned.html


# ------------------------------------------------------------------ validator / extractor details
BALANCE_PAGE = (
    "<body><dl><dt>Saldo</dt><dd id='b'>R$ 7.654.321,09</dd></dl>"
    "<p id='mail'>maria.souza.77@example.com</p><p id='ref'>Ref 20261221 Limite</p><b id='lim'>R$ 5.000,00</b></body>"
)
DECIMAL = FieldSpec.model_validate({"name": "balance", "type": "decimal", "expect": {"near_text": "Saldo"}})


def test_snippet_masks_only_when_asked() -> None:
    assert snippet("R$ 1.234,56 a@b.co") == "R$ 1.234,56 a@b.co"
    assert snippet("R$ 1.234,56 a@b.co", mask=True) == f"R$ 9.999,99 {EMAIL_PLACEHOLDER}"
    assert len(snippet("9" * 100, limit=10, mask=True)) == 10


def test_validator_reasons_quote_masked_excerpts_when_masking() -> None:
    unmasked = validate_selector(BALANCE_PAGE, DECIMAL, "#mail")
    masked = validate_selector(BALANCE_PAGE, DECIMAL, "#mail", mask=True)
    assert not unmasked.ok and not masked.ok
    assert "maria.souza.77@example.com" in unmasked.reasons[0]
    assert "maria.souza" not in masked.reasons[0] and EMAIL_PLACEHOLDER in masked.reasons[0]
    nearest = validate_selector(BALANCE_PAGE, DECIMAL, "#lim", mask=True)
    assert "Limite" not in nearest.reasons[0] or "99999999" in nearest.reasons[0]
    assert "20261221" not in nearest.reasons[0] and "99999999" in nearest.reasons[0]
    # the label comes from the client, not from the page: it is quoted as given
    assert 'the label "Saldo"' in nearest.reasons[0]


def test_near_text_reason_masks_the_nearest_text_only() -> None:
    from bs4 import BeautifulSoup

    element = BeautifulSoup(BALANCE_PAGE, "html.parser").select_one("#lim")
    assert element is not None
    assert "Ref 20261221" in (near_text_reason(element, "Saldo") or "").replace("ref", "Ref")
    assert "20261221" not in (near_text_reason(element, "Saldo", mask=True) or "")


def test_validation_outcome_is_identical_with_and_without_masking() -> None:
    for selector in ("#b", "#mail", "#lim", "#missing", "dd"):
        plain = validate_selector(BALANCE_PAGE, DECIMAL, selector)
        masked = validate_selector(BALANCE_PAGE, DECIMAL, selector, mask=True)
        assert (plain.ok, plain.value, plain.match_count) == (masked.ok, masked.value, masked.match_count)


def test_extractor_masks_converter_details_on_request() -> None:
    spec = ExtractionSpec(fields=[FieldSpec.model_validate({"name": "balance", "type": "decimal"})])
    with pytest.raises(SelectorBrokenError) as plain:
        extract(BALANCE_PAGE, spec, {"balance": "#mail"})
    with pytest.raises(SelectorBrokenError) as masked:
        extract(BALANCE_PAGE, spec, {"balance": "#mail"}, mask=True)
    assert "maria.souza.77" in str(plain.value)
    assert "maria.souza" not in str(masked.value) and EMAIL_PLACEHOLDER in str(masked.value)
    assert [f.reason for f in masked.value.failures] == [f.reason for f in plain.value.failures] == ["invalid_value"]


# ------------------------------------------------------------------ mask BEFORE truncating
LOCAL = "qzjxkwvbnmprt"  # distinctive local part: no digits, never produced by the placeholder
ADDRESS = f"{LOCAL}@example.com"
PREFIX = LOCAL[:6]


def _offsets(limit: int) -> range:
    """Filler lengths that put the cut at every position around the address (before, inside, after)."""
    return range(max(0, limit - len(ADDRESS) - 3), limit + 4)


def _render(body: str, profile_index: int, **kwargs: Any) -> str:
    soup = BeautifulSoup(f"<html><head>{kwargs.get('head', '')}</head><body>{body}</body></html>", "lxml")
    assert soup.body is not None
    built = _Builder([], _PROFILES[profile_index], mask=True).build(soup.body, 0)
    return _rendered(built) if built is not None else ""


@pytest.mark.parametrize("index", range(len(_PROFILES)))
def test_no_email_prefix_survives_truncation_of_text(index: int) -> None:
    for offset in _offsets(_PROFILES[index].max_text):
        html = _render(f"<p>{'f' * offset} {ADDRESS}</p><div>{ADDRESS}{'f' * offset}</div>", index)
        assert PREFIX not in html, (index, offset)


@pytest.mark.parametrize("index", range(len(_PROFILES)))
def test_no_email_prefix_survives_truncation_of_collapsed_deep_text(index: int) -> None:
    profile = _PROFILES[index]
    for offset in _offsets(profile.max_text):
        nested = (
            "<div>" * (profile.max_depth + 2)
            + f"<p>{'f' * offset} {ADDRESS}</p><p>b</p>"
            + "</div>" * (profile.max_depth + 2)
        )
        assert PREFIX not in _render(nested, index), (index, offset)


@pytest.mark.parametrize(
    ("attribute", "limit"),
    [
        ("class", 160), ("id", 80), ("name", 80), ("aria-label", 80), ("aria-description", 80), ("for", 80),
        ("value", 60), ("content", 60), ("datetime", 60), ("data-owner", 60), ("data-testid", 80), ("itemprop", 80),
    ],
)  # fmt: skip
def test_no_email_prefix_survives_truncation_of_attributes(attribute: str, limit: int) -> None:
    for offset in _offsets(limit):
        element = f'<span {attribute}="{"f" * offset} {ADDRESS}">t</span>'
        element += f'<span {attribute}="{ADDRESS} {"f" * offset}">t</span>'
        for index in range(len(_PROFILES)):
            assert PREFIX not in _render(element, index), (attribute, offset, index)
        assert PREFIX not in prune_dom(f"<body>{element}</body>", mask=True).html


def test_no_email_prefix_survives_truncation_of_the_title_or_the_full_pipeline() -> None:
    for offset in _offsets(160):
        page = f"<html><head><title>{'f' * offset} {ADDRESS}</title></head><body><p>x</p></body></html>"
        assert PREFIX not in prune_dom(page, mask=True).html, offset
        deep = "<div>" * 20 + f"<p>{'f' * offset} {ADDRESS}</p>" + "</div>" * 20
        assert PREFIX not in prune_dom(f"<body>{deep}{deep}</body>", mask=True, max_chars=300).html, offset


def test_unmasked_output_is_unchanged_by_the_mask_first_order() -> None:
    page = f"<body><p class='c' aria-label='{'f' * 70} {ADDRESS}'>{'f' * 150} {ADDRESS}</p></body>"
    html = prune_dom(page).html
    assert "…" in html and PREFIX in html  # the original behavior: cut, nothing masked
    assert prune_dom(page, mask=False).html == html


def test_validator_reasons_and_converter_errors_never_keep_a_cut_address() -> None:
    spec = ExtractionSpec(fields=[FieldSpec.model_validate({"name": "balance", "type": "decimal"})])
    field = FieldSpec.model_validate({"name": "balance", "type": "decimal", "expect": {"near_text": "Saldo"}})
    for offset in _offsets(40):
        page = f"<body><dl><dt>Saldo</dt><dd id='v'>{'f' * offset} {ADDRESS}</dd></dl><p id='n'>{'f' * offset} {ADDRESS}</p><b id='x'>1</b></body>"
        reasons = " ".join(validate_selector(page, field, "#v", mask=True).reasons)
        assert PREFIX not in reasons, offset
        assert PREFIX not in " ".join(validate_selector(page, field, "#x", mask=True).reasons), offset
        assert PREFIX not in snippet(f"{'f' * offset} {ADDRESS}", mask=True)
        with pytest.raises(SelectorBrokenError) as info:
            extract(page, spec, {"balance": "#v"}, mask=True)
        assert PREFIX not in str(info.value), offset
    near = BeautifulSoup(page, "html.parser").select_one("#x")
    assert near is not None and PREFIX not in (near_text_reason(near, "Saldo", mask=True) or "")


# ------------------------------------------------------------------ URLs
@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("/statement/20261221?token=abcXYZ&u=joao%40example.com#frag", "/statement/99999999"),
        ("https://bank.example.com/a/12?x=1", "https://bank.example.com/a/99"),
        ("/u/joao%40example.com/home", f"/u/{EMAIL_PLACEHOLDER}/home"),
        ("#section-3", ""),
        ("?only=query", ""),
    ],
)
def test_urls_keep_the_path_only(raw: str, masked: str) -> None:
    assert mask_attribute("href", raw) == masked


def test_url_like_values_of_other_attributes_lose_the_query_too() -> None:
    assert mask_attribute("data-next", "/go/7?token=abcXYZ") == "/go/9"
    assert mask_attribute("content", "https://x.example.com/p?u=joao%40example.com") == "https://x.example.com/p"
    assert mask_attribute("title", "see ?a=b and 12") == "see ?a=b and 99"  # prose is not a URL
    assert mask_attribute("data-testid", "/row?x=1") == "/row?x=1"  # selector building blocks are left alone


def test_pruned_dom_drops_query_and_fragment_of_links_when_masking() -> None:
    page = (
        '<body><a href="/s?token=abcXYZ&u=joao%40example.com#top" data-next="/n?k=zzTOP">Statement</a>'
        '<span class="v">ok</span></body>'
    )
    masked = prune_dom(page, mask=True).html
    assert 'href="/s"' in masked and 'data-next="/n"' in masked
    for leaked in ("abcXYZ", "joao", "zzTOP", "#top"):
        assert leaked not in masked
    assert "abcXYZ" in prune_dom(page).html  # unmasked jobs are untouched
