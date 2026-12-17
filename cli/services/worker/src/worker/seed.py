"""Seed dos seletores iniciais (layout v1 do demo-target).

Uso:  python -m worker.seed [--domain demo-target --domain localhost] [--file seeds.json] [--force]

`seeds.json`: lista de {"domain","page_type","field","selector"[, "strategy"]}.
Idempotente. Depois de um layout quebrar os seletores (BROKEN), rodar de novo cria a versão seguinte.
"""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
from selfheal_contracts import SelectorRecord, SelectorSource, SelectorStatus, SelectorStrategy

from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache

DEMO_V1_SELECTORS = {"title": "h1.product-title", "price": "span.price", "in_stock": "span.stock"}
DEFAULT_DOMAINS = ("demo-target", "localhost", "127.0.0.1")


def build_templates(entries: list[dict[str, Any]]) -> list[SelectorRecord]:
    now = datetime.now(UTC)
    return [
        SelectorRecord(
            domain=e["domain"],
            page_type=e["page_type"],
            field=e["field"],
            version=1,
            strategy=SelectorStrategy(e.get("strategy", "css")),
            selector=e["selector"],
            status=SelectorStatus.ACTIVE,
            source=SelectorSource.SEED,
            confidence=1.0,
            created_at=now,
        )
        for e in entries
    ]


def demo_entries(domains: list[str]) -> list[dict[str, Any]]:
    return [
        {"domain": d, "page_type": "product_detail", "field": f, "selector": s}
        for d in domains
        for f, s in DEMO_V1_SELECTORS.items()
    ]


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--domain", action="append", help="domínio do demo-target (repetível)")
    parser.add_argument("--file", type=Path, help="JSON com seletores customizados")
    parser.add_argument("--force", action="store_true", help="cria nova versão mesmo se já houver uma utilizável")
    args = parser.parse_args(argv)
    environ = os.environ if env is None else env
    table = environ.get("SELECTORS_TABLE", "").strip()
    if not table:
        print("SELECTORS_TABLE não definida", file=sys.stderr)
        return 2

    entries = (
        json.loads(args.file.read_text(encoding="utf-8"))
        if args.file
        else demo_entries(args.domain or list(DEFAULT_DOMAINS))
    )
    clients = AwsClients()
    cache = SelectorCache(clients.dynamodb, table, ttl_seconds=0)
    created = exists = 0
    for template in build_templates(entries):
        outcome = cache.seed(template, force=args.force)
        created += outcome == "created"
        exists += outcome == "exists"
        print(f"{outcome:8} {template.domain}/{template.page_type}/{template.field} -> {template.selector}")
    print(f"seed concluído: {created} criado(s), {exists} já existente(s)")
    return 0


if __name__ == "__main__":
    _ = boto3  # garante a dependência mesmo em execução como módulo
    raise SystemExit(main())
