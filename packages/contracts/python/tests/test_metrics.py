from typing import Any

import pytest
from selfheal_contracts.metrics import summarize

T0 = "2026-01-01T00:00:00Z"


def e(job: str, type_: str, ts: str = T0, **payload: Any) -> dict[str, Any]:
    return {"job_id": job, "type": type_, "ts": ts, "payload": payload}


def sec(n: int) -> str:
    return f"2026-01-01T00:00:{n:02d}Z"


def test_empty_input_has_no_ratios() -> None:
    out = summarize([], [])
    assert out["jobs"] == {"total": 0, "by_status": {}}
    assert out["cache"] == {"hits": 0, "misses": 0, "hit_rate": None}
    assert out["tokens"]["dom_reduction_ratio"] is None and out["tokens"]["llm_total"] == 0
    assert out["selector_healing"]["success_rate"] is None and out["selector_healing"]["mttr_seconds"]["mean"] is None


def test_mttr_mean_and_p95_nearest_rank() -> None:
    events = []
    for i, secs in enumerate(range(1, 21)):  # 20 pairs, MTTR = 1..20 s
        events += [
            e(f"j{i}", "SELECTOR_BROKEN", T0, field="price"),
            e(f"j{i}", "SELECTOR_PROMOTED", sec(secs), field="price"),
        ]
    events.append(e("jx", "SELECTOR_BROKEN", field="title"))  # never repaired
    healing = summarize(["HEALED"] * 20 + ["FAILED"], events)["selector_healing"]
    assert (healing["broken"], healing["resolved"], healing["promoted"]) == (21, 20, 20)
    assert healing["success_rate"] == round(20 / 21, 4)
    assert healing["mttr_seconds"] == {"mean": 10.5, "p95": 19.0, "samples": 20}


def test_resolution_kinds_and_ai_avoided_ratio() -> None:
    events = [
        e("a", "SELECTOR_BROKEN", T0, field="price"), e("a", "SELECTOR_PROMOTED", sec(4), field="price"),
        e("b", "SELECTOR_BROKEN", T0, field="price"), e("b", "HEAL_DEDUPED", sec(5), field="price"),
        e("c", "SELECTOR_BROKEN", T0, field="price"), e("c", "CACHE_HIT", sec(1), field="price", reason="healed_by_peer"),
        e("d", "SELECTOR_BROKEN", T0, field="price"),  # exhausted
    ]  # fmt: skip
    h = summarize([], events)["selector_healing"]
    assert (h["broken"], h["resolved"], h["promoted"], h["deduped"], h["reused"]) == (4, 3, 1, 1, 1)
    assert h["success_rate"] == 0.75 and h["ai_avoided_ratio"] == round(2 / 3, 4)
    assert h["mttr_seconds"] == {"mean": round((4 + 5 + 1) / 3, 3), "p95": 5.0, "samples": 3}


def test_retries_of_the_same_job_do_not_inflate_counts() -> None:
    events = [
        e("a", "SELECTOR_BROKEN", sec(1), field="price"),
        e("a", "SELECTOR_BROKEN", sec(9), field="price"),  # retry of the same job
        e("a", "SELECTOR_PROMOTED", sec(12), field="price"),
    ]
    h = summarize([], events)["selector_healing"]
    assert (h["broken"], h["resolved"]) == (1, 1) and h["mttr_seconds"]["mean"] == 11.0  # counted from the 1st break


def test_cache_hit_rate_counts_lookups_not_peer_reuse() -> None:
    events = [e("a", "CACHE_HIT", field="t")] * 3 + [e("a", "CACHE_MISS", field="p")]
    events.append(e("b", "CACHE_HIT", field="p", reason="healed_by_peer"))  # repair reuse: not a lookup
    cache = summarize([], events)["cache"]
    assert cache == {"hits": 3, "misses": 1, "hit_rate": 0.75}


def test_token_reduction_and_llm_usage_use_real_numbers() -> None:
    events = [
        e("a", "DOM_PRUNED", field="p", dom_tokens_raw=10000, dom_tokens_pruned=240),
        e("b", "DOM_PRUNED", field="t", dom_tokens_raw=10000, dom_tokens_pruned=260),
        e("a", "HEAL_ATTEMPT", field="p", tokens_in=700, tokens_out=60),
        e("a", "HEAL_ATTEMPT", field="p", tokens_in=720, tokens_out=50, outcome="invalid_output"),
        e("a", "SELECTOR_PROMOTED", field="p"),
    ]
    out = summarize([], events)
    assert out["tokens"]["dom_reduction_ratio"] == 0.975  # 1 - 500/20000, aggregate (not a mean of ratios)
    assert (out["tokens"]["dom_raw"], out["tokens"]["dom_pruned"]) == (20000, 500)
    assert (out["tokens"]["llm_in"], out["tokens"]["llm_out"], out["tokens"]["llm_total"]) == (1420, 110, 1530)
    assert out["tokens"]["llm_per_promotion"] == 1530.0 and out["selector_healing"]["llm_attempts"] == 2


def test_bytes_fallback_and_non_numeric_payloads_are_ignored() -> None:
    events = [
        e("a", "DOM_PRUNED", dom_bytes_raw=1000, dom_bytes_pruned=100),
        e("a", "HEAL_ATTEMPT", tokens_in="n/a", tokens_out=True),
    ]
    out = summarize(["HEALED"], events)
    assert out["tokens"]["dom_reduction_ratio"] == 0.9 and out["tokens"]["llm_total"] == 0


@pytest.mark.parametrize("truncated", [True, False])
def test_scan_metadata(truncated: bool) -> None:
    assert summarize(["QUEUED"], [e("a", "CACHE_HIT")], truncated=truncated)["scan"] == {
        "items": 2,
        "truncated": truncated,
    }
