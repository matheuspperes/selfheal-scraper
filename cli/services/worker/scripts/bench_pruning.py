"""Benchmark da poda de DOM: mede a redução de tokens (bruto vs podado) nas páginas do demo-target.

Uso (a partir de services/worker):
    python scripts/bench_pruning.py                       # v1 e v2, produtos 1..3
    python scripts/bench_pruning.py --html pagina.html    # páginas reais salvas em disco (repetível)
    python scripts/bench_pruning.py --min-reduction 0.85  # sai com código 1 se a média ficar abaixo da meta

A estimativa de tokens é chars/4 (a mesma usada nos eventos DOM_PRUNED). O campo-alvo usado como dica de proteção é
`--field` (padrão: price).
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(_ROOT / "src"),
    str(_ROOT.parent / "demo_target"),
    str(_ROOT.parent.parent / "packages/contracts/python"),
]

from worker.healing.pruner import prune_dom  # noqa: E402


@dataclass(frozen=True)
class Row:
    name: str
    bytes_before: int
    bytes_after: int
    tokens_before: int
    tokens_after: int
    fingerprint: str

    @property
    def reduction(self) -> float:
        return 1 - self.tokens_after / self.tokens_before if self.tokens_before else 0.0


def measure(name: str, html: str, field: str) -> Row:
    pruned = prune_dom(html, field_hints=[field])
    return Row(
        name, pruned.bytes_before, pruned.bytes_after, pruned.tokens_before, pruned.tokens_after, pruned.fingerprint
    )


def demo_pages(products: int) -> list[tuple[str, str]]:
    from app import create_app  # services/demo_target/app.py
    from fastapi.testclient import TestClient

    pages: list[tuple[str, str]] = []
    for layout in ("v1", "v2"):
        with TestClient(create_app(layout)) as client:
            pages += [(f"demo {layout} /product/{n}", client.get(f"/product/{n}").text) for n in range(1, products + 1)]
    return pages


def render(rows: list[Row]) -> str:
    head = (
        f"{'página':<26}{'bytes':>8}{'→':>3}{'bytes':>7}{'tokens':>9}{'→':>3}{'tokens':>7}{'redução':>9}  fingerprint"
    )
    lines = [head, "-" * len(head)]
    lines += [
        f"{r.name:<26}{r.bytes_before:>8}{'→':>3}{r.bytes_after:>7}{r.tokens_before:>9}{'→':>3}{r.tokens_after:>7}"
        f"{r.reduction * 100:>8.1f}%  {r.fingerprint[:12]}"
        for r in rows
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--html", action="append", type=Path, default=[], help="arquivo HTML real (repetível)")
    parser.add_argument("--field", default="price", help="campo-alvo (dica de proteção)")
    parser.add_argument("--products", type=int, default=3, help="produtos do demo-target por layout")
    parser.add_argument("--min-reduction", type=float, default=None, help="meta de redução média (0..1)")
    args = parser.parse_args(argv)

    pages = [(p.name, p.read_text(encoding="utf-8")) for p in args.html] or demo_pages(args.products)
    rows = [measure(name, html, args.field) for name, html in pages]
    print(render(rows))
    total_before = sum(r.tokens_before for r in rows)
    total_after = sum(r.tokens_after for r in rows)
    overall = 1 - total_after / total_before if total_before else 0.0
    mean = sum(r.reduction for r in rows) / len(rows)
    print(
        f"\nredução agregada (Σ tokens): {overall * 100:.1f}%   média por página: {mean * 100:.1f}%   mínima: "
        f"{min(r.reduction for r in rows) * 100:.1f}%"
    )
    if args.min_reduction is not None and overall < args.min_reduction:
        print(f"FALHOU: redução {overall * 100:.1f}% < meta {args.min_reduction * 100:.1f}%", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
