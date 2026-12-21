"""Field-by-field extraction with CSS selectors (BeautifulSoup/soupsieve) + validation via a dynamic Pydantic model.

Distinguishes two breakage signals, both become SelectorBrokenError:
* the selector found nothing (``not_found``) or is not even valid (``invalid_selector``);
* it found something whose content does not convert to the requested type or does not match the field's
  ``expect.pattern`` (``invalid_value``): *semantic* breakage.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Any

from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, create_model
from selfheal_contracts import ExtractionSpec, FieldSpec, FieldType, matches_pattern

from worker.errors import FieldFailure, SelectorBrokenError
from worker.healing.masking import mask_text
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
    data: dict[str, str | int | bool | None]  # decimal becomes a string ("3499.90"): no precision loss in JSON
    selectors_used: dict[str, str]


@lru_cache(maxsize=256)
def _model_for(signature: tuple[tuple[str, FieldType, bool], ...]) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for name, type_, required in signature:
        py_type = _PY_TYPES[type_]
        fields[name] = (py_type, ...) if required else (py_type | None, None)
    return create_model("Extracted", __config__=ConfigDict(extra="forbid"), **fields)


def build_model(spec: ExtractionSpec) -> type[BaseModel]:
    """Pydantic model generated from the extraction_spec (cached by signature)."""
    return _model_for(tuple((f.name, f.type, f.required) for f in spec.fields))


def pattern_mismatch(field: FieldSpec, text: str) -> str | None:
    """Why the whitespace-normalized raw ``text`` violates ``expect.pattern`` (None if it holds or is not set).

    The single place where the pattern is enforced: ``extract`` calls it, and the healing validator reuses it
    through ``extract``. Linear-time matching (see ``selfheal_contracts.textmatch``).
    """
    pattern = field.expect.pattern if field.expect is not None else None
    if pattern is None or matches_pattern(pattern, text):
        return None
    return f"the text does not match the expected pattern `{' '.join(pattern.split())}`"


def extract(html: str, spec: ExtractionSpec, selectors: Mapping[str, str], *, mask: bool = False) -> ExtractionOutcome:
    """Extracts every field. ``mask=True`` (snapshot jobs): failure details never quote the page's text.

    Converter errors quote the offending text (``veio 'R$ 1.234'``), so with ``mask`` that detail is masked before
    it can reach events, error messages, logs or the LLM feedback. Nothing else in a failure quotes the page.
    """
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
        except Exception as exc:  # soupsieve.SelectorSyntaxError and the like
            failures.append(FieldFailure(field.name, selector, "invalid_selector", str(exc).splitlines()[0]))
            continue
        text = normalize_text(element.get_text(" ")) if element is not None else ""
        if not text:
            if field.required:
                failures.append(FieldFailure(field.name, selector, "not_found", "elemento ausente ou vazio"))
            continue
        mismatch = pattern_mismatch(field, text)
        if mismatch is not None:
            failures.append(FieldFailure(field.name, selector, "invalid_value", mismatch))
            continue
        try:
            raw[field.name] = _CONVERTERS[field.type](text)
        except ValueConversionError as exc:
            failures.append(
                FieldFailure(field.name, selector, "invalid_value", mask_text(str(exc)) if mask else str(exc))
            )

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
