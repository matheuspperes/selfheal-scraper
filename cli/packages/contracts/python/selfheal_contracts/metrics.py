"""Agregação de métricas a partir de eventos de job (funções puras, sem I/O). Fórmulas em docs/metrics.md.

Fonte única: a Lambda (`/metrics/summary`) e qualquer outro consumidor usam esta função, então os números não divergem.

Vocabulário (todas as contagens por *par* (job_id, campo), para que retentativas do mesmo job não inflem os números):
  broken      pares com evento SELECTOR_BROKEN
  resolved    pares quebrados que receberam uma resolução: SELECTOR_PROMOTED (IA), HEAL_DEDUPED (esperou o líder) ou
              CACHE_HIT com `reason` (reutilizou o seletor curado por outro worker)
"""

import math
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

_RESOLUTION_TYPES = ("SELECTOR_PROMOTED", "HEAL_DEDUPED")


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _ratio(numerator: float, denominator: float) -> float | None:
    return round(numerator / denominator, 4) if denominator > 0 else None


def _p95(sorted_values: list[float]) -> float:
    """Percentil 95 por nearest-rank."""
    rank = max(1, math.ceil(0.95 * len(sorted_values)))
    return sorted_values[rank - 1]


def _number(payload: dict[str, Any], key: str) -> float:
    value = payload.get(key)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _pair(event: dict[str, Any]) -> tuple[str, str]:
    return str(event["job_id"]), str(event.get("payload", {}).get("field", ""))


def _is_peer_reuse(event: dict[str, Any]) -> bool:
    return event["type"] == "CACHE_HIT" and bool(event.get("payload", {}).get("reason"))


def _healing(events: list[dict[str, Any]]) -> dict[str, Any]:
    broken: dict[tuple[str, str], datetime] = {}
    resolved: dict[tuple[str, str], datetime] = {}
    kinds: Counter[str] = Counter()
    for event in sorted(events, key=lambda e: str(e["ts"])):
        key = _pair(event)
        kind = event["type"]
        if kind == "SELECTOR_BROKEN":
            broken.setdefault(key, _parse_ts(event["ts"]))
        elif kind in _RESOLUTION_TYPES or _is_peer_reuse(event):
            kinds["reused" if kind == "CACHE_HIT" else kind] += 1
            resolved.setdefault(key, _parse_ts(event["ts"]))
    pairs = [k for k in broken if k in resolved and resolved[k] >= broken[k]]
    durations = sorted((resolved[k] - broken[k]).total_seconds() for k in pairs)
    promoted, deduped, reused = kinds["SELECTOR_PROMOTED"], kinds["HEAL_DEDUPED"], kinds["reused"]
    return {
        "broken": len(broken),
        "resolved": len(pairs),
        "promoted": promoted,
        "deduped": deduped,
        "reused": reused,
        "success_rate": _ratio(len(pairs), len(broken)),
        "ai_avoided_ratio": _ratio(deduped + reused, promoted + deduped + reused),
        "mttr_seconds": {
            "mean": round(sum(durations) / len(durations), 3) if durations else None,
            "p95": round(_p95(durations), 3) if durations else None,
            "samples": len(durations),
        },
    }


def summarize(statuses: list[str], events: Iterable[dict[str, Any]], *, truncated: bool = False) -> dict[str, Any]:
    events = list(events)
    by_type = Counter(str(e["type"]) for e in events)

    def payloads(kind: str) -> list[dict[str, Any]]:
        return [e.get("payload", {}) for e in events if e["type"] == kind]

    pruned = payloads("DOM_PRUNED")
    raw = sum(_number(p, "dom_tokens_raw") for p in pruned)
    cut = sum(_number(p, "dom_tokens_pruned") for p in pruned)
    if raw == 0:  # fallback: bytes quando não há estimativa de tokens
        raw = sum(_number(p, "dom_bytes_raw") for p in pruned)
        cut = sum(_number(p, "dom_bytes_pruned") for p in pruned)

    attempts = payloads("HEAL_ATTEMPT")
    tokens_in = sum(_number(p, "tokens_in") for p in attempts)
    tokens_out = sum(_number(p, "tokens_out") for p in attempts)

    healing = _healing(events)
    lookups_hit = sum(1 for e in events if e["type"] == "CACHE_HIT" and not _is_peer_reuse(e))
    lookups_miss = by_type["CACHE_MISS"]
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "scan": {"items": len(statuses) + len(events), "truncated": truncated},
        "jobs": {"total": len(statuses), "by_status": dict(Counter(statuses))},
        "selector_healing": {**healing, "llm_attempts": len(attempts)},
        "tokens": {
            "dom_raw": int(raw),
            "dom_pruned": int(cut),
            "dom_reduction_ratio": None if raw == 0 else round(1 - cut / raw, 4),
            "llm_in": int(tokens_in),
            "llm_out": int(tokens_out),
            "llm_total": int(tokens_in + tokens_out),
            "llm_per_promotion": _ratio(tokens_in + tokens_out, healing["promoted"]),
        },
        "cache": {
            "hits": lookups_hit,
            "misses": lookups_miss,
            "hit_rate": _ratio(lookups_hit, lookups_hit + lookups_miss),
        },
    }
