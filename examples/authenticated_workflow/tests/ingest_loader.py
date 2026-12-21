"""Loads the ingest Lambda's ``app`` package next to the demo-target's ``app`` module (same name, two services)."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

_INGEST_DIR = Path(__file__).resolve().parents[3] / "services" / "ingest_lambda"
_LAMBDA_MODULES = ("config", "errors", "auth", "http", "repo", "publisher", "routes")


def load_ingest() -> dict[str, ModuleType]:
    """Its submodules register as ``app.<name>``; the demo-target module is put back as ``sys.modules["app"]``."""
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
