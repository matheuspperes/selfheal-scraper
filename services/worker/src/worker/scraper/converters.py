"""Conversion of text extracted from the page into the contract types (string|integer|decimal|boolean)."""

import re
from decimal import Decimal, InvalidOperation

_WS = re.compile(r"\s+")
_NUMBER = re.compile(r"-?\d[\d.,]*")
_CURRENCY = re.compile(r"R\$|US\$|[$€£¥]|\b(?:BRL|USD|EUR)\b", re.IGNORECASE)
_GROUPED = re.compile(r"^\d{1,3}(?:[.,]\d{3})+$")

_TRUE = frozenset(
    {"true", "sim", "yes", "1", "s", "y", "em estoque", "disponivel", "disponível", "in stock", "available"}
)
_FALSE = frozenset(
    {
        "false", "nao", "não", "no", "0", "n",
        "indisponivel", "indisponível", "esgotado", "sem estoque",
        "out of stock", "sold out", "unavailable", "sold-out",
    }
)  # fmt: skip


class ValueConversionError(ValueError):
    """The text found does not represent a value of the requested type."""


def normalize_text(text: str) -> str:
    """Collapses whitespace (including NBSP) and strips the ends."""
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


def to_string(text: str) -> str:
    value = normalize_text(text)
    if not value:
        raise ValueConversionError("texto vazio")
    return value


def to_decimal(text: str) -> Decimal:
    """Accepts pt-BR ("R$ 3.499,90") and en-US ("$3,499.90"); rejects ambiguous text.

    Strict on purpose: besides the currency symbol there may only be the number. Extra text usually means the
    selector matched the wrong element (semantic breakage) and must not become a "plausible" value.

    Rules: with `.` and `,` together, the LAST one is the decimal separator. With a single separator type,
    repeated => thousands; once => decimal, except the `N.NNN`/`N,NNN` pattern (1-3 digits, then
    exactly 3), treated as thousands ("1.234" -> 1234).
    """
    cleaned = normalize_text(_CURRENCY.sub(" ", text))
    if not any(ch.isdigit() for ch in cleaned):
        raise ValueConversionError(f"sem número em {text!r}")
    if not _NUMBER.fullmatch(cleaned):
        # stray text next to the number (e.g. "Notebook Aurora 14", "12x R$ 29,90") => wrong/ambiguous element
        raise ValueConversionError(f"esperava só um número (e moeda), veio {text!r}")
    token = cleaned.rstrip(".,")
    negative = token.startswith("-")
    digits = token.lstrip("-")

    last_dot, last_comma = digits.rfind("."), digits.rfind(",")
    if last_dot >= 0 and last_comma >= 0:
        decimal_sep = "." if last_dot > last_comma else ","
        thousands_sep = "," if decimal_sep == "." else "."
        integer_part, _, fraction = digits.rpartition(decimal_sep)
        if thousands_sep not in integer_part or decimal_sep in integer_part:
            raise ValueConversionError(f"separadores inconsistentes em {cleaned!r}")
        if not _GROUPED.match(integer_part) or not fraction.isdigit():
            raise ValueConversionError(f"agrupamento inválido em {cleaned!r}")
        normalized = integer_part.replace(thousands_sep, "") + "." + fraction
    elif last_dot >= 0 or last_comma >= 0:
        sep = "." if last_dot >= 0 else ","
        if digits.count(sep) > 1:
            if not _GROUPED.match(digits):
                raise ValueConversionError(f"agrupamento inválido em {cleaned!r}")
            normalized = digits.replace(sep, "")
        else:
            integer_part, _, fraction = digits.partition(sep)
            is_thousands = len(fraction) == 3 and 1 <= len(integer_part) <= 3 and integer_part != "0"
            normalized = integer_part + fraction if is_thousands else f"{integer_part}.{fraction}"
    else:
        normalized = digits
    try:
        value = Decimal(normalized)
    except InvalidOperation as exc:
        raise ValueConversionError(f"número inválido em {cleaned!r}") from exc
    return -value if negative else value


def to_integer(text: str) -> int:
    value = to_decimal(text)
    if value != value.to_integral_value():
        raise ValueConversionError(f"{text!r} não é inteiro")
    return int(value)


def to_boolean(text: str) -> bool:
    value = normalize_text(text).casefold()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueConversionError(f"não reconheço {text!r} como booleano")
