"""Construtores de chaves do DynamoDB. Única fonte de verdade para Lambda, Worker e testes."""

from datetime import UTC, datetime

JOB_META_SK = "META"
EVENT_SK_PREFIX = "EVT#"
IDEM_SK = "META"


def job_pk(job_id: str) -> str:
    return f"JOB#{job_id}"


def idem_pk(idempotency_key: str) -> str:
    return f"IDEM#{idempotency_key}"


def format_ts(ts: datetime) -> str:
    """ISO-8601 UTC com microssegundos e sufixo Z; ordenável lexicograficamente."""
    if ts.tzinfo is None:
        raise ValueError("datetime deve ser timezone-aware")
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def event_sk(ts: datetime, seq: int) -> str:
    if seq < 0:
        raise ValueError("seq deve ser >= 0")
    return f"{EVENT_SK_PREFIX}{format_ts(ts)}#{seq:06d}"


def selector_pk(domain: str, page_type: str) -> str:
    return f"SEL#{domain}#{page_type}"


def selector_sk(field: str, version: int) -> str:
    if version < 1:
        raise ValueError("version deve ser >= 1")
    return f"FIELD#{field}#V{version:06d}"
