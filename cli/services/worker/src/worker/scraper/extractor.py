"""Extração campo a campo com seletores CSS (BeautifulSoup/soupsieve) + validação por modelo Pydantic dinâmico.

Distingue dois sinais de quebra, ambos viram SelectorBrokenError:
* o seletor não encontrou nada (``not_found``) ou nem é válido (``invalid_selector``);
* encontrou algo cujo conteúdo não converte para o tipo pedido (``invalid_value``): quebra *semântica*.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Any

from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, create_model
from selfheal_contracts import ExtractionSpec, FieldType

from worker.errors import FieldFailure, SelectorBrokenError
from worker.scraper.converters import (
    ValueConversionError,
    normalize_text,
    to_boolean,
    to_decimal,
    to_integer,
    to_string,
)

_CONVERTERS: dict[FieldType, Callable[[str], Any]] = {
    FieldType.STRING: to_string,
    FieldType.INTEGER: to_integer,
    FieldType.DECIMAL: to_decimal,
    FieldType.BOOLEAN: to_boolean,
}
_PY_TYPES: dict[FieldType, Any] = {
    FieldType.STRING: Annotated[str, StringConstraints(min_length=1)],
    FieldType.INTEGER: int,
    FieldType.DECIMAL: Decimal,
    FieldType.BOOLEAN: bool,
}


@dataclass(frozen=True)
class ExtractionOutcome:
    data: dict[str, str | int | bool | None]  # decimal vira string ("3499.90"): sem perda de precisão no JSON
    selectors_used: dict[str, str]


@lru_cache(maxsize=256)
def _model_for(signature: tuple[tuple[str, FieldType, bool], ...]) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for name, type_, required in signature:
        py_type = _PY_TYPES[type_]
        fields[name] = (py_type, ...) if required else (py_type | None, None)
    return create_model("Extracted", __config__=ConfigDict(extra="forbid"), **fields)


def build_model(spec: ExtractionSpec) -> type[BaseModel]:
    """Modelo Pydantic gerado a partir do extraction_spec (em cache por assinatura)."""
    return _model_for(tuple((f.name, f.type, f.required) for f in spec.fields))


def extract(html: str, spec: ExtractionSpec, selectors: Mapping[str, str]) -> ExtractionOutcome:
    soup = BeautifulSoup(html, "html.parser")
    raw: dict[str, Any] = {}
    used: dict[str, str] = {}
    failures: list[FieldFailure] = []

    for field in spec.fields:
        selector = selectors.get(field.name)
        if selector is None:
            if field.required:
                failures.append(FieldFailure(field.name, None, "no_selector", "sem seletor utilizável"))
            continue
        used[field.name] = selector
        try:
            element = soup.select_one(selector)
        except Exception as exc:  # soupsieve.SelectorSyntaxError e afins
            failures.append(FieldFailure(field.name, selector, "invalid_selector", str(exc).splitlines()[0]))
            continue
        text = normalize_text(element.get_text(" ")) if element is not None else ""
        if not text:
            if field.required:
                failures.append(FieldFailure(field.name, selector, "not_found", "elemento ausente ou vazio"))
            continue
        try:
            raw[field.name] = _CONVERTERS[field.type](text)
        except ValueConversionError as exc:
            failures.append(FieldFailure(field.name, selector, "invalid_value", str(exc)))

    failed = {f.field for f in failures}
    if not failures:
        try:
            validated = build_model(spec).model_validate(raw)
        except ValidationError as exc:
            for err in exc.errors():
                name = str(err["loc"][0]) if err["loc"] else "?"
                if name not in failed:
                    failed.add(name)
                    failures.append(FieldFailure(name, selectors.get(name), "invalid_value", err["msg"]))
        else:
            data = {
                name: (format(value, "f") if isinstance(value, Decimal) else value)
                for name, value in validated.model_dump().items()
            }
            return ExtractionOutcome(data=data, selectors_used=used)
    raise SelectorBrokenError(failures)
