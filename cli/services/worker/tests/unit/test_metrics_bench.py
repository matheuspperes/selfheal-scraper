"""HealMetrics (contadores do processo) e o script de benchmark de poda."""

import importlib.util
import sys
from pathlib import Path

import pytest
from worker.observability.metrics import HealMetrics

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bench_pruning.py"


def test_empty_snapshot_has_no_ratios() -> None:
    snap = HealMetrics().snapshot()
    assert snap["success_rate"] is None and snap["ai_avoided_ratio"] is None and snap["tokens_total"] == 0


def test_snapshot_formulas() -> None:
    m = HealMetrics()
    m.record_healed("llm", 700, 60)
    m.record_healed("reused")
    m.record_healed("deduped")
    m.record_exhausted(tokens=300)
    m.record_error()
    snap = m.snapshot()
    assert (snap["llm"], snap["reused"], snap["deduped"], snap["exhausted"], snap["errors"]) == (1, 1, 1, 1, 1)
    assert snap["success_rate"] == 0.75  # 3 curados / 4 desfechos (erros transitórios ficam fora)
    assert snap["ai_avoided_ratio"] == round(2 / 3, 4)
    assert snap["tokens_total"] == 1060


def test_log_snapshot_emits_structured_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    HealMetrics().log_snapshot()
    assert any(r.getMessage() == "heal_metrics" for r in caplog.records)


def _bench() -> object:
    spec = importlib.util.spec_from_file_location("bench_pruning", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_pruning"] = module
    spec.loader.exec_module(module)
    return module


def test_bench_meets_the_85_percent_goal(capsys: pytest.CaptureFixture[str]) -> None:
    bench = _bench()
    assert bench.main(["--min-reduction", "0.85"]) == 0  # type: ignore[attr-defined]
    out = capsys.readouterr().out
    assert "redução agregada" in out and "demo v2 /product/1" in out


def test_bench_fails_below_goal(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    page = tmp_path / "tiny.html"
    page.write_text("<html><body><span class='price'>1</span></body></html>", encoding="utf-8")
    bench = _bench()
    assert bench.main(["--html", str(page), "--min-reduction", "0.99"]) == 1  # type: ignore[attr-defined]
    assert "FALHOU" in capsys.readouterr().err
