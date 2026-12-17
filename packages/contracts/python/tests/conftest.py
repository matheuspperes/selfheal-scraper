import json
from pathlib import Path
from typing import Any

import pytest

CONTRACTS_DIR = Path(__file__).resolve().parents[2]
SCHEMAS_DIR = CONTRACTS_DIR / "schemas"
VALID_DIR = CONTRACTS_DIR / "examples" / "valid"
INVALID_DIR = CONTRACTS_DIR / "examples" / "invalid"


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def job_request() -> dict[str, Any]:
    return dict(load(VALID_DIR / "job_request.json"))
