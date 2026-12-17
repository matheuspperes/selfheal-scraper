"""Detecção de drift e paridade modelo <-> JSON Schema."""

from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel
from selfheal_contracts.generate import MODELS, all_schemas

from tests.conftest import INVALID_DIR, SCHEMAS_DIR, VALID_DIR, load

SCHEMA_NAMES = sorted(MODELS)


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(load(SCHEMAS_DIR / f"{name}.schema.json"))


def test_every_model_has_a_schema_file_and_no_orphans() -> None:
    on_disk = {p.name for p in SCHEMAS_DIR.glob("*.schema.json")}
    assert on_disk == {f"{n}.schema.json" for n in SCHEMA_NAMES}


@pytest.mark.parametrize("filename", sorted(all_schemas()))
def test_schema_files_match_models_exactly(filename: str) -> None:
    expected = all_schemas()[filename]
    actual = (SCHEMAS_DIR / filename).read_text(encoding="utf-8")
    assert actual == expected, f"DRIFT em {filename}: rode `make schemas` e commite o resultado"


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_schemas_are_valid_draft_2020_12(name: str) -> None:
    schema = load(SCHEMAS_DIR / f"{name}.schema.json")
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("path", sorted(VALID_DIR.glob("*.json")), ids=lambda p: p.stem)
def test_valid_examples_accepted_by_schema_and_model(path: Path) -> None:
    payload = load(path)
    errors = list(_validator(path.stem).iter_errors(payload))
    assert not errors, [e.message for e in errors]
    model: type[BaseModel] = MODELS[path.stem]
    assert model.model_validate(payload).model_dump(mode="json", exclude_none=True) == _strip_nones(payload)


@pytest.mark.parametrize("path", sorted(INVALID_DIR.glob("*.json")), ids=lambda p: p.stem)
def test_invalid_examples_rejected_by_schema_and_model(path: Path) -> None:
    name = path.stem.split(".")[0]
    payload = load(path)
    assert not Draft202012Validator(load(SCHEMAS_DIR / f"{name}.schema.json")).is_valid(payload)
    with pytest.raises(ValueError):
        MODELS[name].model_validate(payload)


def test_every_schema_has_valid_and_invalid_examples() -> None:
    invalid_prefixes = {p.stem.split(".")[0] for p in INVALID_DIR.glob("*.json")}
    assert invalid_prefixes == set(SCHEMA_NAMES)
    assert {p.stem for p in VALID_DIR.glob("*.json")} == set(SCHEMA_NAMES)


def _strip_nones(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_nones(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_nones(v) for v in value]
    return value
