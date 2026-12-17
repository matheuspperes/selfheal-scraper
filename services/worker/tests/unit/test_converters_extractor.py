from decimal import Decimal

import pytest
from selfheal_contracts import ExtractionSpec
from worker.errors import SelectorBrokenError
from worker.scraper.converters import (
    ValueConversionError,
    normalize_text,
    to_boolean,
    to_decimal,
    to_integer,
    to_string,
)
from worker.scraper.extractor import build_model, extract

from tests.helpers import DEFAULT_FIELDS, V1_SELECTORS, demo_html

V2_SELECTORS = {
    "title": "h2[data-testid=name]",
    "price": "[data-testid=price]",
    "in_stock": "[data-testid=availability]",
}


def spec(fields: list[dict[str, object]] | None = None) -> ExtractionSpec:
    return ExtractionSpec.model_validate({"fields": fields or DEFAULT_FIELDS})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("R$ 3.499,90", "3499.90"),
        ("R$\xa03.499,90", "3499.90"),
        ("$3,499.90", "3499.90"),
        ("129,90", "129.90"),
        ("129.90", "129.90"),
        ("1.234.567,89", "1234567.89"),
        ("1,234,567.89", "1234567.89"),
        ("1.234", "1234"),
        ("1,234", "1234"),
        ("0,123", "0.123"),
        ("0.123", "0.123"),
        ("12", "12"),
        ("-5,5", "-5.5"),
        ("R$ 99,00.", "99.00"),
        ("USD 1,299.00", "1299.00"),
        ("€ 10", "10"),
    ],
)
def test_to_decimal_accepts_ptbr_and_enus(text: str, expected: str) -> None:
    assert to_decimal(text) == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "12x R$ 29,90 ou R$ 300",
        "1.2.3",
        "1.234,56,7",
        "1,234.567,8",
        "R$ ,",
        "Notebook Aurora 14",
        "Preço: R$ 99,00",
    ],
)
def test_to_decimal_rejects_ambiguous_or_invalid(text: str) -> None:
    with pytest.raises(ValueConversionError):
        to_decimal(text)


def test_to_integer_and_string_and_normalize() -> None:
    assert to_integer("1.500") == 1500 and to_integer(" 42 ") == 42
    with pytest.raises(ValueConversionError):
        to_integer("3,5")
    assert normalize_text("  a \xa0\n b ") == "a b"
    assert to_string("  Olá   mundo ") == "Olá mundo"
    with pytest.raises(ValueConversionError):
        to_string(" \xa0 ")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Em estoque", True), ("DISPONÍVEL", True), ("sim", True), ("true", True), ("Indisponível", False),
     ("Esgotado", False), ("out of stock", False), ("0", False)],
)  # fmt: skip
def test_to_boolean(text: str, expected: bool) -> None:
    assert to_boolean(text) is expected


def test_to_boolean_rejects_unknown() -> None:
    with pytest.raises(ValueConversionError):
        to_boolean("talvez")


# ------------------------------------------------------------------ extractor
def test_extracts_v1_page() -> None:
    out = extract(demo_html("v1"), spec(), V1_SELECTORS)
    assert out.data == {"title": "Notebook Aurora 14", "price": "3499.90", "in_stock": True}
    assert out.selectors_used == V1_SELECTORS


def test_extracts_v2_page_with_v2_selectors() -> None:
    out = extract(demo_html("v2"), spec(), V2_SELECTORS)
    assert out.data == {"title": "Notebook Aurora 14", "price": "3499.90", "in_stock": True}


def test_out_of_stock_product() -> None:
    assert extract(demo_html("v1", 3), spec(), V1_SELECTORS).data["in_stock"] is False


def test_v1_selectors_on_v2_page_report_every_required_field_as_not_found() -> None:
    with pytest.raises(SelectorBrokenError) as exc:
        extract(demo_html("v2"), spec(), V1_SELECTORS)
    failures = {f.field: f.reason for f in exc.value.failures}
    assert failures == {"title": "not_found", "price": "not_found"}  # in_stock is optional
    assert "title: not_found" in str(exc.value)


def test_optional_field_missing_is_none_but_invalid_value_is_a_failure() -> None:
    selectors = {"title": "h1.product-title", "price": "span.price", "in_stock": ".nope"}
    out = extract(demo_html("v1"), spec(), selectors)
    assert out.data["in_stock"] is None
    with pytest.raises(SelectorBrokenError) as exc:
        extract(demo_html("v1"), spec(), {**selectors, "in_stock": "h1.product-title"})  # text that is not boolean
    assert [(f.field, f.reason) for f in exc.value.failures] == [("in_stock", "invalid_value")]


def test_semantic_break_selector_finds_wrong_element() -> None:
    with pytest.raises(SelectorBrokenError) as exc:
        extract(demo_html("v1"), spec(), {**V1_SELECTORS, "price": "h1.product-title"})
    assert exc.value.failures[0].reason == "invalid_value" and exc.value.failures[0].field == "price"


def test_invalid_selector_syntax_and_missing_selector() -> None:
    with pytest.raises(SelectorBrokenError) as exc:
        extract(demo_html("v1"), spec(), {"title": "h1[", "price": "span.price"})
    assert {f.field: f.reason for f in exc.value.failures} == {"title": "invalid_selector"}
    with pytest.raises(SelectorBrokenError) as exc2:
        extract(demo_html("v1"), spec(), {"price": "span.price"})
    assert {f.field: f.reason for f in exc2.value.failures} == {"title": "no_selector"}


def test_empty_element_counts_as_not_found() -> None:
    with pytest.raises(SelectorBrokenError) as exc:
        extract("<h1 class='product-title'>  </h1><span class='price'>R$ 1,00</span>", spec(), V1_SELECTORS)
    assert exc.value.failures[0].reason == "not_found"


def test_integer_and_string_fields() -> None:
    fields = [{"name": "qty", "type": "integer", "required": True}, {"name": "sku", "type": "string", "required": True}]
    out = extract("<i id=q>1.200</i><b id=s> AB-1 </b>", spec(fields), {"qty": "#q", "sku": "#s"})
    assert out.data == {"qty": 1200, "sku": "AB-1"}


def test_dynamic_model_is_cached_and_typed() -> None:
    model = build_model(spec())
    assert model is build_model(spec())
    assert set(model.model_fields) == {"title", "price", "in_stock"}
    assert model.model_fields["in_stock"].is_required() is False and model.model_fields["price"].is_required()
