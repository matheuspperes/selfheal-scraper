import pytest
from selfheal_contracts import FieldSpec
from worker.healing.validator import check_fragility, snippet, split_compounds, validate_selector

from tests.helpers import demo_html

V2 = demo_html("v2")
V1 = demo_html("v1")


def field(name: str, type_: str, required: bool = True) -> FieldSpec:
    return FieldSpec.model_validate({"name": name, "type": type_, "required": required})


PRICE = field("price", "decimal")
TITLE = field("title", "string")
STOCK = field("in_stock", "boolean")


# ------------------------------------------------------------------ accepts good selectors
@pytest.mark.parametrize(
    ("html", "spec", "selector", "value"),
    [
        (V2, PRICE, '[data-testid="price"]', "3499.90"),
        (V2, PRICE, '[itemprop="price"]', "3499.90"),
        (V2, TITLE, '[data-testid="name"]', "Notebook Aurora 14"),
        (V2, STOCK, '[data-testid="availability"]', True),
        (V1, PRICE, "span.price", "3499.90"),
        (V1, TITLE, "h1.product-title", "Notebook Aurora 14"),
    ],
)
def test_accepts_stable_unique_selectors(html: str, spec: FieldSpec, selector: str, value: object) -> None:
    result = validate_selector(html, spec, selector)
    assert result.ok and result.value == value and result.match_count == 1 and result.reasons == ()


# ------------------------------------------------------------------ adversarial cases
def test_rejects_selector_matching_zero_elements() -> None:
    result = validate_selector(V2, PRICE, "span.price")  # the v1 selector does not exist in the v2 layout
    assert not result.ok and result.match_count == 0 and "matched 0 elements" in result.reasons[-1]


def test_rejects_selector_matching_many_elements() -> None:
    result = validate_selector(V2, PRICE, '[data-testid="related-price"]')
    assert not result.ok and result.match_count >= 2 and "EXACTLY 1" in result.reasons[-1]


def test_rejects_value_of_the_wrong_type() -> None:
    result = validate_selector(V2, PRICE, '[data-testid="name"]')  # title posing as price
    assert not result.ok and "decimal" in result.reasons[0] and "Notebook Aurora 14" in result.reasons[0]
    assert not validate_selector(V2, STOCK, '[data-testid="name"]').ok


@pytest.mark.parametrize(
    ("selector", "fragment"),
    [
        ("div.css-1x9fa2 > span", "build-generated"),
        ("#_3fKx9z", "build-generated"),
        ("div:nth-child(2) > div:nth-child(1) > span:nth-child(3) > b", "nth-child"),
        ("li:nth-of-type(1) span:nth-of-type(2)", "nth-child"),
        ("html body div section div span b i", "path too long"),
        ("span:-soup-contains('3.499')", "text in the selector"),
        ('[data-testid="price"], [itemprop="price"]', "selector lists"),
    ],
)
def test_rejects_fragile_selectors_even_if_they_match_once(selector: str, fragment: str) -> None:
    reasons = check_fragility(selector)
    assert reasons and any(fragment in r for r in reasons), reasons
    assert not validate_selector(V2, PRICE, selector).ok


def test_fragile_selector_that_matches_once_is_still_rejected_with_the_reason() -> None:
    html = '<body><div class="css-1x9fa2"><span class="price">R$ 10,00</span></div></body>'
    result = validate_selector(html, PRICE, "div.css-1x9fa2 > span")
    assert result.match_count == 1 and not result.ok and "build-generated" in result.reasons[0]
    assert validate_selector(html, PRICE, "span.price").ok


def test_single_shallow_nth_child_is_allowed() -> None:
    html = "<body><ul><li>a</li><li>R$ 10,00</li></ul></body>"
    assert validate_selector(html, PRICE, "li:nth-child(2)").ok


@pytest.mark.parametrize("selector", ["", "   ", "x" * 301, "div[", "::bad(", "a>>b"])
def test_rejects_empty_oversized_and_invalid_syntax(selector: str) -> None:
    assert not validate_selector(V2, PRICE, selector).ok


def test_rejects_non_css_strategy() -> None:
    result = validate_selector(V2, PRICE, '//span[@data-testid="price"]', strategy="xpath")
    assert not result.ok and "CSS" in result.reasons[0]


def test_rejects_whole_page_hidden_empty_and_huge_elements() -> None:
    assert "contains the whole page" in validate_selector(V2, TITLE, "body").reasons[0]
    assert not validate_selector(V2, TITLE, "html").ok
    hidden = '<body><span id="a" style="display:none">R$ 10,00</span><p id="b" hidden>R$ 5,00</p></body>'
    for sel in ("#a", "#b"):
        assert "hidden" in validate_selector(hidden, PRICE, sel).reasons[0]
    assert "has no text" in validate_selector("<body><b id='e'></b></body>", TITLE, "#e").reasons[0]
    huge = f"<body><main id='m'>{'palavra ' * 200}</main></body>"
    assert "characters" in validate_selector(huge, TITLE, "#m").reasons[0]


def test_rejects_decoys_inside_script_style_and_template() -> None:
    html = (
        '<body><script id="s">{"price": "R$ 10,00"}</script><style id="st">x</style>'
        '<template id="t"><span>R$ 10,00</span></template></body>'
    )
    for sel in ("#s", "#st"):
        assert not validate_selector(html, PRICE, sel).ok


def test_cross_check_requires_text_to_be_visible_on_the_page() -> None:
    html = '<body><div aria-hidden="true"><b id="x">R$ 10,00</b></div><b id="y">R$ 20,00</b></body>'
    assert "hidden" in validate_selector(html, PRICE, "#x").reasons[0]
    assert validate_selector(html, PRICE, "#y").ok


def test_required_flag_does_not_leak_optional_fields_into_failure() -> None:
    assert validate_selector(V2, field("in_stock", "boolean", required=False), '[data-testid="availability"]').ok


# ------------------------------------------------------------------ utilities
def test_split_compounds_ignores_brackets_parens_and_quotes() -> None:
    assert split_compounds('div > a[href="x y"] + li:not(.a .b) ~ span') == [
        "div",
        'a[href="x y"]',
        "li:not(.a .b)",
        "span",
    ]


def test_snippet_sanitizes_untrusted_text() -> None:
    assert snippet('  a\n"b"\x00`c`  ' + "x" * 100).startswith("a 'b'")
    assert len(snippet("y" * 500)) == 40


# ------------------------------------------------------------------ feedback for ambiguous selectors
def _cards(*rows: tuple[str, str, str]) -> str:
    """Identical sibling cards: (label, value, extra attributes)."""
    return "<body><main>" + "".join(
        f'<article class="card"{extra}><h3 class="t">{label}</h3><p class="amt">{value}</p></article>'
        for label, value, extra in rows
    ) + "</main></body>"  # fmt: skip


BALANCE = FieldSpec.model_validate(
    {"name": "balance", "type": "string", "expect": {"near_text": "Saldo", "pattern": r"R\$\s*\d"}}
)
STATEMENT = _cards(
    ("Limite", "R$ 5.000,00", ""),
    ("Saldo", "R$ 1.234,56", ""),
    ("Investimentos", "R$ 9.999,00", ""),
    ("Saldo", "R$ 777,00", ' style="display:none"'),
)


def _reason(html: str, spec: FieldSpec, selector: str = "article.card .amt", *, mask: bool = False) -> str:
    result = validate_selector(html, spec, selector, mask=mask)
    assert not result.ok and result.match_count > 1
    (reason,) = [r for r in result.reasons if r.startswith("matched")]
    return reason


def test_ambiguous_selector_names_the_match_next_to_the_label_ignoring_a_hidden_decoy() -> None:
    reason = _reason(STATEMENT, BALANCE)
    assert reason.startswith("matched 4 elements; it must match EXACTLY 1.")
    assert 'match 2 of 4 (document order) is the one next to the label "Saldo"' in reason
    assert "distinguishing attribute" in reason and ":nth-child/:nth-of-type on the repeated container" in reason


def test_aria_hidden_decoy_is_not_a_candidate() -> None:
    page = _cards(("Saldo", "R$ 777,00", ' aria-hidden="true"'), ("Limite", "R$ 5,00", ""), ("Saldo", "R$ 1,00", ""))
    assert "match 3 of 3" in _reason(page, BALANCE)


def test_the_hint_never_makes_an_ambiguous_selector_valid() -> None:
    assert not validate_selector(STATEMENT, BALANCE, "article.card .amt").ok


def test_without_near_text_the_advice_is_generic() -> None:
    reason = _reason(STATEMENT, FieldSpec.model_validate({"name": "balance", "type": "string"}))
    assert "match 2" not in reason and "is the one next to" not in reason
    assert "one short :nth-child/:nth-of-type on the repeated container" in reason


def test_two_qualifying_matches_give_generic_advice() -> None:
    page = _cards(("Saldo", "R$ 1,00", ""), ("Saldo", "R$ 2,00", ""), ("Limite", "R$ 3,00", ""))
    reason = _reason(page, BALANCE)
    assert "is the one next to" not in reason and "repeated container" in reason


def test_no_qualifying_match_gives_generic_advice() -> None:
    page = _cards(("Limite", "R$ 1,00", ""), ("Investimentos", "R$ 2,00", ""))
    reason = _reason(page, BALANCE)
    assert "is the one next to" not in reason and "repeated container" in reason


def test_more_matches_than_the_cap_give_generic_advice() -> None:
    rows = [("Limite", "R$ 1,00", "")] * 25 + [("Saldo", "R$ 2,00", "")]
    reason = _reason(_cards(*rows), BALANCE)
    assert "matched 26 elements" in reason and "is the one next to" not in reason and "repeated container" in reason


def test_masked_mode_quotes_no_page_text_in_the_hint() -> None:
    reason = _reason(STATEMENT, BALANCE, mask=True)
    assert 'match 2 of 4 (document order) is the one next to the label "Saldo"' in reason
    assert not any(value in reason for value in ("1.234", "5.000", "9.999", "777", "234,56"))
