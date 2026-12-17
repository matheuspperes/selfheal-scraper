"""OPT-IN E2E with the REAL LLM: heals the demo-target's v1 -> v2 layout (consumes provider quota).

Run:  make test-live-llm   (requires LLM_PROVIDER and the matching key in .env / environment)
Otherwise the test is excluded (`-m 'not live_llm'`) and, even if selected, skipped when there is no credential.
"""

import os

import pytest
from worker.llm.base import LLMProvider
from worker.llm.factory import LLMConfigError, build_provider

from tests.integration.conftest import Pipeline

pytestmark = [pytest.mark.integration, pytest.mark.live_llm]


@pytest.fixture
def llm_provider() -> LLMProvider:
    try:
        provider = build_provider(os.environ)
    except LLMConfigError as exc:
        pytest.skip(f"LLM real não configurado: {exc}")
    if provider is None:
        pytest.skip("defina LLM_PROVIDER (gemini|groq) e a chave para rodar o teste com o LLM real")
    return provider


def test_live_llm_heals_v1_to_v2(pipeline: Pipeline) -> None:
    assert pipeline.wait_for(pipeline.submit())["status"] == "SUCCEEDED"  # v1 with the seed selectors
    pipeline.demo.set_layout("v2")

    job_id = pipeline.submit(max_heal_attempts=3)
    job = pipeline.wait_for(job_id, timeout=180)

    assert job["status"] == "HEALED", job.get("error")
    assert set(job["result"]["healed_fields"]) >= {"title", "price"}
    data = job["result"]["data"]
    assert data["title"] == "Notebook Aurora 14" and data["price"] == "3499.90"  # correct value, not just "some value"
    types = pipeline.event_types(job_id)
    assert "SELECTOR_PROMOTED" in types and "HEAL_ATTEMPT" in types
    attempts = [e for e in pipeline.events(job_id) if e.type.value == "HEAL_ATTEMPT"]
    assert all(e.payload["model"] for e in attempts)

    second = pipeline.submit()  # the healed selector holds for the next one: no new LLM call
    assert pipeline.wait_for(second)["status"] == "SUCCEEDED"
    assert "HEAL_ATTEMPT" not in pipeline.event_types(second)
