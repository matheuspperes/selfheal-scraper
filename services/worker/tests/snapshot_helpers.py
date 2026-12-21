"""Shared pieces of the snapshot-mode tests: the ingest Lambda loaded next to the worker, and a bank-like page."""

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

BALANCE = "7.654.321,09"
BALANCE_DIGITS = "765432109"
EMAIL = "maria.souza.77@example.com"
ACCOUNT = "000123456789"
REFERENCE = "20261221"
DOMAIN = "bank.example.com"
KEY = "test-api-key-0123456789"
_INGEST_DIR = Path(__file__).resolve().parents[2] / "ingest_lambda"
_LAMBDA_MODULES = ("config", "errors", "auth", "http", "repo", "publisher", "routes")

NEW_LAYOUT = f"""<html><head><title>Account {ACCOUNT}</title></head><body>
<header><nav><a href="/home">Home</a> <a href="/cards">Cards</a></nav></header>
<main>
  <section class="holder">
    <span data-testid="holder-name">Maria Souza</span>
    <span data-testid="holder-email">{EMAIL}</span>
  </section>
  <section id="acct-{ACCOUNT}" class="summary" aria-label="Account {ACCOUNT}">
    <div class="row"><span class="lbl">Ref. {REFERENCE} Limite</span><span data-testid="credit-limit">R$ 5.000,00</span></div>
    <dl><dt>Saldo</dt><dd data-testid="account-balance">R$ {BALANCE}</dd></dl>
  </section>
</main></body></html>"""


def load_ingest() -> dict[str, ModuleType]:
    """The ingest Lambda's ``app`` package, loaded without disturbing the demo-target's ``app`` module.

    Both are called ``app``: the Lambda's submodules are imported eagerly (they register as ``app.<name>`` in
    ``sys.modules``) and the demo-target module is put back as ``sys.modules["app"]`` afterwards.
    """
    demo = sys.modules.pop("app", None)
    sys.path.insert(0, str(_INGEST_DIR))
    try:
        return {name: importlib.import_module(f"app.{name}") for name in _LAMBDA_MODULES}
    finally:
        sys.path.remove(str(_INGEST_DIR))
        if demo is not None:
            sys.modules["app"] = demo
        else:
            sys.modules.pop("app", None)


def submission(
    html: str | None = NEW_LAYOUT,
    *,
    key: str = "snapshot-job-0123456789",
    spec: dict[str, Any] | None = None,
    max_heal_attempts: int = 2,
) -> dict[str, Any]:
    from selfheal_contracts import encode_snapshot

    body: dict[str, Any] = {
        "schema_version": "1.0",
        "idempotency_key": key,
        "target": {
            "url": f"https://{DOMAIN}/account",
            "domain": DOMAIN,
            "page_type": "account",
            "render_mode": "snapshot",
        },
        "extraction_spec": spec
        or {
            "fields": [
                {
                    "name": "balance",
                    "type": "decimal",
                    "description": "Current account balance, not the credit limit",
                    "expect": {"near_text": "Saldo", "pattern": r"^R\$ [0-9.]+,[0-9]{2}$"},
                }
            ]
        },
        "options": {"max_heal_attempts": max_heal_attempts, "timeout_s": 30, "force_heal": False},
    }
    if html is not None:
        body["snapshot"] = encode_snapshot(html)
    return body
