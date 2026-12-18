"""Sprint 3 scenarios (i) and (j): end-to-end healing with a fake (deterministic) LLM, SQS -> worker -> DynamoDB."""

import json
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key
from worker.llm.fake import FakeProvider

from tests.conftest import SELECTORS
from tests.healing_helpers import V2_SELECTORS, proposal, v2_router
from tests.integration.conftest import Pipeline

pytestmark = pytest.mark.integration


def latest_selector(pipeline: Pipeline, field: str) -> dict[str, Any]:
    table = pipeline.clients.dynamodb().Table(SELECTORS)
    pk = f"SEL#{pipeline.demo.domain}#product_detail"
    items = table.query(KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(f"FIELD#{field}#V"))["Items"]
    latest: dict[str, Any] = max(items, key=lambda i: int(i["version"]))
    return latest


@pytest.mark.parametrize("llm_provider", [FakeProvider(v2_router())], indirect=True)
def test_i_layout_change_is_healed_and_second_job_skips_the_ai(pipeline: Pipeline, llm_provider: FakeProvider) -> None:
    assert pipeline.wait_for(pipeline.submit())["status"] == "SUCCEEDED"  # v1 layout: seed selectors
    pipeline.demo.set_layout("v2")  # it "redesigns" the site: the v1 selectors break

    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id, timeout=60)
    assert job["status"] == "HEALED" and job["result"]["healed_fields"] == ["price", "title"]
    assert job["result"]["data"]["title"] == "Notebook Aurora 14"
    types = pipeline.event_types(job_id)
    for expected in ("SELECTOR_BROKEN", "DOM_PRUNED", "HEAL_ATTEMPT", "HEAL_VALIDATED", "SELECTOR_PROMOTED"):
        assert expected in types, expected
    price = latest_selector(pipeline, "price")
    assert (
        price["version"] == 2
        and price["status"] == "ACTIVE"
        and price["selector"] == V2_SELECTORS["price"]
        and price["source"] == "llm"
    )
    assert pipeline.wait_queue_empty()

    calls = llm_provider.call_count
    assert calls == 2
    second = pipeline.submit()  # same layout/fingerprint: the healed selector is in the cache -> no AI
    assert pipeline.wait_for(second)["status"] == "SUCCEEDED"
    assert llm_provider.call_count == calls
    assert "HEAL_ATTEMPT" not in pipeline.event_types(second)


@pytest.mark.parametrize("llm_provider", [FakeProvider(proposal("#nao-existe"))], indirect=True)
def test_j_heal_exhausted_fails_job_and_copies_message_to_dlq(pipeline: Pipeline) -> None:
    pipeline.demo.set_layout("v2")
    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id, timeout=60)
    assert job["status"] == "FAILED" and job["error"]["code"] == "HEAL_EXHAUSTED"
    assert "SELECTOR_PROMOTED" not in pipeline.event_types(job_id)
    dead = pipeline.dlq_messages_for(job_id)
    assert len(dead) == 1 and json.loads(dead[0]["Body"])["job_id"] == job_id
    assert dead[0]["MessageAttributes"]["poison_reason"]["StringValue"] == "HEAL_EXHAUSTED"
    assert pipeline.wait_queue_empty()
