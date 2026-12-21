"""The recorded replay answers for the demo-target's statement page (layout v2) are valid on that page."""

import pytest
from app import DEMO_PASSWORD, DEMO_USER, create_app
from fastapi.testclient import TestClient
from selfheal_contracts import FieldSpec
from worker.healing.validator import validate_selector
from worker.llm.replay import DEMO_V2_SELECTORS

AMOUNT = r"^R\$\s*[0-9.]+,[0-9]{2}$"


def v2_statement() -> str:
    with TestClient(create_app("v2"), follow_redirects=False) as client:
        form = {"content-type": "application/x-www-form-urlencoded"}
        client.post("/login", content=f"username={DEMO_USER}&password={DEMO_PASSWORD}", headers=form)
        response = client.get("/account/statement")
    assert response.headers["x-layout-version"] == "v2"
    return response.text


def field(name: str, near_text: str | None = None) -> FieldSpec:
    expect: dict[str, str] = {"pattern": AMOUNT}
    if near_text:
        expect["near_text"] = near_text
    return FieldSpec.model_validate({"name": name, "type": "decimal", "expect": expect})


@pytest.mark.parametrize(
    ("name", "near_text", "value"),
    [
        ("balance", "Saldo", "1234.56"),
        ("credit_limit", "Limite", "5000.00"),
        ("investments", "Investimentos", "8500.00"),
        ("second_installment", None, "245.50"),
    ],
)
def test_each_recorded_statement_selector_validates_on_the_v2_page(
    name: str, near_text: str | None, value: str
) -> None:
    result = validate_selector(v2_statement(), field(name, near_text), DEMO_V2_SELECTORS[name])
    assert result.ok, result.reasons
    assert result.value == value and result.match_count == 1


def test_the_stylesheet_hidden_decoy_is_rejected_once_it_is_marked_hidden() -> None:
    marked = v2_statement().replace('class="card legacy"', 'class="card legacy" aria-hidden="true"')
    decoy = ".cards .card:nth-child(4) .amt"
    assert validate_selector(marked, field("balance", "Saldo"), decoy).ok is False
