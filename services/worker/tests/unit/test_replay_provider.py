import pytest
from pydantic import BaseModel
from worker.llm.base import LLMPermanentError
from worker.llm.factory import build_provider
from worker.llm.replay import DEMO_V2_SELECTORS, ReplayProvider


class _Proposal(BaseModel):
    selector: str
    strategy: str
    rationale: str
    confidence: float


@pytest.mark.parametrize("field", sorted(DEMO_V2_SELECTORS))
def test_returns_recorded_selector_for_each_field(field: str) -> None:
    parsed, usage = ReplayProvider().generate_structured(f"Field: `{field}` — type string", _Proposal)
    assert parsed.selector == DEMO_V2_SELECTORS[field]
    assert usage.model == "replay-demo-v2"


def test_unknown_field_is_permanent_error() -> None:
    with pytest.raises(LLMPermanentError):
        ReplayProvider().generate_structured("Field: `nope`", _Proposal)


def test_factory_builds_replay_without_api_key() -> None:
    provider = build_provider({"LLM_PROVIDER": "replay"})
    assert isinstance(provider, ReplayProvider)
