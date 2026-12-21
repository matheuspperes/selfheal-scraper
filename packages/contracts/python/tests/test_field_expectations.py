"""FieldSpec.description / FieldSpec.expect and the linear-time pattern matcher."""

import time
from typing import Any

import pytest
from pydantic import ValidationError
from selfheal_contracts import FieldExpectation, FieldSpec, InvalidPatternError, check_pattern, matches_pattern


def _field(**extra: Any) -> dict[str, Any]:
    return {"name": "saldo", "type": "decimal", **extra}


def test_new_members_are_optional_and_default_to_none() -> None:
    field = FieldSpec.model_validate(_field())
    assert field.description is None and field.expect is None
    assert field.model_dump(mode="json", exclude_none=True) == {"name": "saldo", "type": "decimal", "required": True}


def test_description_and_expect_roundtrip() -> None:
    raw = _field(description="Current balance", expect={"pattern": r"R\$\s*\d", "near_text": "Saldo"})
    field = FieldSpec.model_validate(raw)
    assert field.description == "Current balance"
    assert field.expect == FieldExpectation(pattern=r"R\$\s*\d", near_text="Saldo")


@pytest.mark.parametrize("text", ["", "   ", "\n\t", "x" * 301])
def test_description_bounds_and_blank(text: str) -> None:
    with pytest.raises(ValidationError):
        FieldSpec.model_validate(_field(description=text))


def test_description_at_limit_is_valid() -> None:
    FieldSpec.model_validate(_field(description="x" * 300))


@pytest.mark.parametrize(
    "expect",
    [
        {},
        {"pattern": None, "near_text": None},
        {"pattern": ""},
        {"pattern": "  "},
        {"near_text": ""},
        {"near_text": " \t"},
        {"near_text": "x" * 81},
        {"pattern": "x" * 201},
        {"pattern": "a", "unknown": 1},
    ],
)
def test_invalid_expect_is_rejected(expect: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FieldSpec.model_validate(_field(expect=expect))


@pytest.mark.parametrize("pattern", ["(unclosed", "[z-a]", "(?=ahead)", r"(a)\1", "*"])
def test_pattern_that_does_not_compile_is_rejected(pattern: str) -> None:
    with pytest.raises(ValidationError, match="pattern does not compile"):
        FieldSpec.model_validate(_field(expect={"pattern": pattern}))
    with pytest.raises(InvalidPatternError):
        check_pattern(pattern)


def test_each_expect_member_alone_is_enough() -> None:
    FieldSpec.model_validate(_field(expect={"pattern": r"\d"}))
    FieldSpec.model_validate(_field(expect={"near_text": "Saldo"}))


def test_matches_pattern_is_an_unanchored_search() -> None:
    assert matches_pattern(r"R\$\s*\d", "Saldo R$ 1.234,56")
    assert matches_pattern("^Saldo", "Saldo R$ 1")
    assert not matches_pattern("^R", "Saldo R$ 1")
    assert not matches_pattern(r"\d{5}", "R$ 1.234")


def test_matches_pattern_is_case_sensitive_unless_flagged() -> None:
    assert not matches_pattern("saldo", "Saldo")
    assert matches_pattern("(?i)saldo", "Saldo")


def test_catastrophic_backtracking_pattern_finishes_fast() -> None:
    # (a+)+$ is exponential in a backtracking engine; the Rust engine is linear.
    hostile = "a" * 100_000 + "b"
    started = time.perf_counter()
    assert not matches_pattern("(a+)+$", hostile)
    assert time.perf_counter() - started < 1.0


def test_matcher_compiles_each_pattern_once() -> None:
    from selfheal_contracts.textmatch import _compiled

    _compiled.cache_clear()
    for _ in range(5):
        matches_pattern("abc", "xabcx")
    assert _compiled.cache_info().misses == 1
