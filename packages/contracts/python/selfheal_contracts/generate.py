"""Generates (or verifies) the draft 2020-12 JSON Schemas from the Pydantic models.

Usage:  python -m selfheal_contracts.generate [--check]
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from selfheal_contracts.models import (
    JobEvent,
    JobMessage,
    JobRecord,
    JobRequest,
    JobSubmission,
    SelectorRecord,
)

DIALECT = "https://json-schema.org/draft/2020-12/schema"
ID_BASE = "https://selfheal.dev/schemas/"
MODELS: dict[str, type[BaseModel]] = {
    "job_request": JobRequest,
    "job_submission": JobSubmission,
    "job_message": JobMessage,
    "job_record": JobRecord,
    "job_event": JobEvent,
    "selector_record": SelectorRecord,
}
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "schemas"


def build_schema(name: str, model: type[BaseModel]) -> dict[str, Any]:
    body = model.model_json_schema()
    return {"$schema": DIALECT, "$id": f"{ID_BASE}{name}.schema.json", **body}


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def all_schemas() -> dict[str, str]:
    return {f"{n}.schema.json": render(build_schema(n, m)) for n, m in MODELS.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="falha se houver drift")
    parser.add_argument("--out", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args(argv)
    drift: list[str] = []
    for filename, content in all_schemas().items():
        path = args.out / filename
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                drift.append(filename)
        else:
            args.out.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    if drift:
        print(f"DRIFT em: {', '.join(drift)} — rode `make schemas`", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
