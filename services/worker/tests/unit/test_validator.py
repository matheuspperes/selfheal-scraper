from typing import Any

import pytest
from selfheal_contracts import FieldSpec
from worker.healing import validator
from worker.healing.validator import (
    MAX_HINT_VALIDATIONS,
    MAX_SHORTER_CANDIDATES,
    ValidationResult,
    _shorter_candidates,
    check_fragility,
    snippet,
    split_compounds,
    validate_selector,
)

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


# ------------------------------------------------------------------ shorter selector hint
_HINT = "a shorter selector matches exactly 1 element and passes every check: "
_HINT_END = "; propose it if that element holds the described value"


def _labelled(label: str) -> FieldSpec:
    return FieldSpec.model_validate({"name": "price", "type": "decimal", "expect": {"near_text": label}})


def _suggested(result: ValidationResult) -> str | None:
    hints = [r for r in result.reasons if r.startswith(_HINT)]
    if not hints:
        return None
    assert hints == [result.reasons[-1]] and hints[0].endswith(_HINT_END)
    return hints[0].removeprefix(_HINT).removesuffix(_HINT_END)


def _deep(inner: str) -> str:
    return f"<body><main><div><div><div><div>{inner}</div></div></div></div></main></body>"


_DEEP_PATH = "main div div div div"


@pytest.mark.parametrize(
    ("html", "spec", "selector", "expected"),
    [
        (
            '<body><section class="ferret"><table><tr class="viper"><td>x</td></tr><tr class="viper"><td>'
            '<div class="condor"><b class="otter">R$ 10,00</b></div></td></tr></table></section></body>',
            PRICE,
            "section.ferret tr.viper:nth-child(2) td .condor .otter",
            ".otter",
        ),
        (
            '<body><div class="ferret"><div class="parrot"><div class="viper"><i class="jackal">Preço à vista</i>'
            '<b class="dove">R$ 10,00</b></div></div></div></body>',
            PRICE,
            ".ferret .parrot .viper:has(.jackal:contains('Preço à vista')) .dove",
            ".dove",
        ),
        (
            '<body><div class="falcon"><div class="otter"><i class="tapir">a</i>'
            '<b class="heron">R$ 10,00</b></div></div></body>',
            PRICE,
            ".falcon .otter:has(.tapir:empty, .tapir:not(:empty)) .heron",
            ".heron",
        ),
        (
            '<body><section class="ferret"><table><tr class="viper"><th class="jackal">a</th></tr><tr class="viper">'
            '<td><div class="condor"><b class="otter">R$ 10,00</b></div></td></tr></table></section></body>',
            PRICE,
            "section.ferret tr.viper:has(th.jackal) + tr.viper td .condor .otter",
            ".otter",
        ),
        ('<body><a><i class="x"><b class="otter">R$ 10,00</b></i></a></body>', PRICE,
         "a .x .otter, b .y .otter", ".otter"),
        (
            '<body><div><span class="chip-k">Saldo</span><span class="chip-v">'
            '<b class="chip-left">R$ 10,00</b></span></div></body>',
            _labelled("Saldo"),
            ".chip-k:nth-of-type(4) ~ .chip-v .chip-left",
            ".chip-left",
        ),
        (
            '<body><table><tr><th class="willow">Preço à vista</th>'
            '<td><b class="urchin">R$ 10,00</b></td></tr></table></body>',
            _labelled("Preço à vista"),
            "tr:has(th.willow):has-text('Preço à vista') .urchin",
            ".urchin",
        ),
        (
            _deep('<p><span class="v">R$ 10,00</span></p>') + '<aside><span class="v">R$ 9,00</span></aside>',
            PRICE,
            f"{_DEEP_PATH} p .v",
            "p .v",
        ),
        (
            _deep('<dl><dt class="k">a</dt><dd>R$ 1,00</dd><dt class="s">b</dt><dd>R$ 10,00</dd></dl>'),
            PRICE,
            f"{_DEEP_PATH} dl dt.s + dd",
            "dt.s + dd",
        ),
    ],
    ids=["deep-nth", "text-pseudo", "comma", "long-path", "list", "zero-match", "invalid-css", "pair", "sibling"],
)  # fmt: skip
def test_rejection_suggests_a_shorter_piece_of_the_proposal(
    html: str, spec: FieldSpec, selector: str, expected: str
) -> None:
    result = validate_selector(html, spec, selector)
    assert not result.ok  # the hint never makes the proposal valid
    assert _suggested(result) == expected
    assert validate_selector(html, spec, expected).ok


@pytest.mark.parametrize(
    ("html", "spec", "selector"),
    [
        (
            "<body><table><tr><td>R$ 1,00</td></tr><tr><td>R$ 2,00</td></tr></table><b class='decoy'>R$ 9,00</b></body>",
            PRICE,
            "table tr:nth-child(2) td:nth-child(1), .ghost .decoy",
        ),
        (_deep('<b class="css-1x9fa2">R$ 10,00</b>'), PRICE, f"{_DEEP_PATH} .css-1x9fa2"),
        ('<body><p>Limite</p><p><b class="v">R$ 10,00</b></p></body>', _labelled("Saldo"), ".ghost .v"),
        (
            _deep('<b class="v">R$ 10,00</b>'),
            FieldSpec.model_validate({"name": "price", "type": "decimal", "expect": {"pattern": "USD"}}),
            f"{_DEEP_PATH} .v",
        ),
        ('<body><b class="v">R$ 10,00</b></body>', PRICE, ".ghost .v"),
        ('<body><b class="v">R$ 10,00</b></body>', PRICE, "b:has-text('x') .v"),
        (_deep('<b class="v">R$ 1,00</b><b class="v">R$ 2,00</b>'), PRICE, f"{_DEEP_PATH} .v"),
        (_deep('<b class="v" hidden>R$ 10,00</b>'), PRICE, f"{_DEEP_PATH} .v"),
        ('<body><div><b class="v" hidden>R$ 10,00</b></div></body>', PRICE, "div .v"),
        (_deep("<b>R$ 10,00</b>"), PRICE, f"{_DEEP_PATH} b"),
    ],
    ids=[
        "other-element", "hash-like", "near-text", "pattern", "zero-no-label", "invalid-no-label", "many", "hidden",
        "not-fragile", "bare-tag",
    ],
)  # fmt: skip
def test_no_shorter_selector_is_suggested(html: str, spec: FieldSpec, selector: str) -> None:
    result = validate_selector(html, spec, selector)
    assert not result.ok and result.reasons and _suggested(result) is None


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("a > b ~ c + d", ["d", "c d", "b d", "a d", "c + d", "b ~ c + d"]),
        ('main [data-x="a, b > c"] .v', [".v", '[data-x="a, b > c"] .v', "main .v"]),
        ("p:has(.a, .b) .d", [".d"]),
        (
            "a .x .o, b .y .o",
            [".o", ".x .o", "a .o", "a .x .o", ".y .o", "b .o", "b .y .o"],
        ),
        (".v", []),
    ],
)
def test_shorter_candidates_reuse_only_pieces_of_the_proposal(selector: str, expected: list[str]) -> None:
    assert _shorter_candidates(selector) == expected


@pytest.mark.parametrize("selector", ["div[", '.a "x .b', "a)) .b((", ",,,", ":has(", "a >> b", ".a, , .b", "\\"])
def test_malformed_selectors_never_raise(selector: str) -> None:
    _shorter_candidates(selector)
    assert not validate_selector('<body><b class="b">R$ 1,00</b></body>', _labelled("Saldo"), selector).ok


def test_hint_can_be_skipped() -> None:
    result = validate_selector(_deep('<b class="v">R$ 10,00</b>'), PRICE, f"{_DEEP_PATH} .v", hint=False)
    assert not result.ok and _suggested(result) is None


def test_masked_mode_hint_quotes_no_page_text() -> None:
    html = '<body><p>Saldo</p><p><b class="v">R$ 1.234,56</b></p></body>'
    result = validate_selector(html, _labelled("Saldo"), ".ghost .v", mask=True)
    assert _suggested(result) == ".v"
    assert not any("1.234" in reason or "234,56" in reason for reason in result.reasons)


def test_shorter_candidates_and_full_validations_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    long_list = ", ".join(f"a{i} b{i}" for i in range(20))
    assert len(_shorter_candidates(long_list)) == MAX_SHORTER_CANDIDATES

    validated: list[str] = []
    original = validator._validate

    def spy(*args: Any, **kwargs: Any) -> Any:
        validated.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(validator, "_validate", spy)
    spec = FieldSpec.model_validate({"name": "price", "type": "decimal", "expect": {"pattern": "USD"}})
    validate_selector(_deep('<b class="v">R$ 10,00</b>'), spec, f"{_DEEP_PATH} .v")
    assert len(validated) == 1 + MAX_HINT_VALIDATIONS
