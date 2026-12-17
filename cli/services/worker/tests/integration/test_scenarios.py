"""Cenários (a)–(g) da Sprint 2, de ponta a ponta: SQS -> worker -> demo-target -> DynamoDB (+ DLQ)."""

import json

import pytest

from tests.conftest import SELECTORS
from tests.helpers import selector_item
from tests.integration.conftest import Pipeline

pytestmark = pytest.mark.integration


def test_a_v1_success(pipeline: Pipeline) -> None:
    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id)

    assert job["status"] == "SUCCEEDED" and job["attempts"] == 1
    data = job["result"]["data"]
    assert data["title"] == "Notebook Aurora 14" and data["price"] == "3499.90" and isinstance(data["in_stock"], bool)
    assert job["result"]["selectors_used"]["price"] == "span.price" and job["result"]["healed_fields"] == []
    assert pipeline.wait_queue_empty(), "a mensagem deveria ter sido apagada após o estado final"

    events = pipeline.events(job_id)
    types = [e.type.value for e in events]
    assert types[0] == "JOB_STARTED" and types[-1] == "JOB_SUCCEEDED" and types.count("CACHE_HIT") == 3
    assert [e.seq for e in events] == sorted({e.seq for e in events}), "seq deve ser estritamente crescente"
    assert {e.trace_id for e in events} == {job["trace_id"]}


def test_b_duplicate_message_is_noop(pipeline: Pipeline) -> None:
    job_id = pipeline.submit()
    first = pipeline.wait_for(job_id)
    pipeline.publish(job_id, first["trace_id"])  # a SQS é at-least-once: entrega duplicada

    pipeline.wait_for_event(job_id, "DUPLICATE_IGNORED")
    assert pipeline.wait_queue_empty()
    again = pipeline.job(job_id)
    assert (again["status"], again["version"], again["attempts"]) == ("SUCCEEDED", first["version"], 1)
    assert pipeline.event_types(job_id).count("JOB_SUCCEEDED") == 1  # não reprocessou


def test_c_transient_503_retries_until_success(pipeline: Pipeline) -> None:
    pipeline.demo.set_chaos(every_n=2)  # 1 a cada 2 requisições responde 503
    assert pipeline.demo.touch() == 200  # consome a requisição "boa": a próxima (a do worker) falha
    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id)

    assert job["status"] == "SUCCEEDED" and job["attempts"] == 2
    types = pipeline.event_types(job_id)
    assert types.count("RETRY_SCHEDULED") == 1 and types.count("JOB_STARTED") == 2 and types[-1] == "JOB_SUCCEEDED"
    retry = next(e for e in pipeline.events(job_id) if e.type.value == "RETRY_SCHEDULED")
    delay = retry.payload["delay_s"]
    assert retry.payload["reason"] == "HTTP_503" and isinstance(delay, int | float) and delay >= 1


def test_d_permanent_404_fails_without_retry(pipeline: Pipeline) -> None:
    job_id = pipeline.submit(path="/product/9999")
    job = pipeline.wait_for(job_id)

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "HTTP_404" and job["error"]["retryable"] is False
    types = pipeline.event_types(job_id)
    assert "RETRY_SCHEDULED" not in types and types[-1] == "JOB_FAILED" and job["attempts"] == 1
    assert pipeline.wait_queue_empty()


def test_e_v2_layout_raises_selector_broken(pipeline: Pipeline) -> None:
    pipeline.demo.set_layout("v2")
    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id)

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "SELECTOR_BROKEN" and job["error"]["retryable"] is False
    types = pipeline.event_types(job_id)
    assert "SELECTOR_BROKEN" in types and types[-1] == "JOB_FAILED"
    for field in ("title", "price"):
        item = selector_item(pipeline.clients.dynamodb(), SELECTORS, pipeline.demo.domain, field)
        assert item["status"] == "BROKEN" and item["failure_count"] == 2
    assert pipeline.wait_queue_empty()


def test_f_three_failures_end_in_dlq(pipeline: Pipeline) -> None:
    pipeline.demo.set_chaos(every_n=1)  # toda requisição responde 503
    job_id = pipeline.submit()
    job = pipeline.wait_for(job_id, timeout=60)

    assert job["status"] == "FAILED" and job["error"]["code"] == "RETRIES_EXHAUSTED"
    assert pipeline.event_types(job_id).count("RETRY_SCHEDULED") == 2  # 3ª entrega esgota
    dead = pipeline.dlq_messages_for(job_id)
    assert len(dead) == 1 and json.loads(dead[0]["Body"])["job_id"] == job_id
    assert pipeline.wait_queue_empty()


def test_g_second_run_hits_in_memory_cache(pipeline: Pipeline) -> None:
    first = pipeline.submit()
    pipeline.wait_for(first)
    second = pipeline.submit()
    job = pipeline.wait_for(second)

    assert job["status"] == "SUCCEEDED"
    hits = [e for e in pipeline.events(second) if e.type.value == "CACHE_HIT"]
    assert len(hits) == 3 and {e.payload["layer"] for e in hits} == {"memory"}
    assert {e.payload["layer"] for e in pipeline.events(first) if e.type.value == "CACHE_HIT"} == {"dynamodb"}
    assert "CACHE_MISS" not in pipeline.event_types(second)
    item = selector_item(pipeline.clients.dynamodb(), SELECTORS, pipeline.demo.domain, "price")
    assert item["success_count"] == 2 and item["failure_count"] == 0


def test_h_poison_message_goes_straight_to_dlq(pipeline: Pipeline) -> None:
    marker = "mensagem-venenosa-integracao"
    pipeline.clients.sqs.send_message(QueueUrl=pipeline.settings.queue_url, MessageBody=json.dumps({"x": marker}))
    dead = pipeline.dlq_messages_for(marker)
    assert len(dead) == 1 and dead[0]["MessageAttributes"]["poison_reason"]["StringValue"] == "INVALID_MESSAGE"
    assert pipeline.wait_queue_empty()
