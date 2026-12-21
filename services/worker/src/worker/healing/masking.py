"""Masking of personal data in page excerpts (snapshot jobs only).

Snapshot pages come from logged-in sessions and the LLM provider is external, so whatever leaves the worker
(prompt, feedback, event payloads, error messages, logs) goes through these functions first.

Rules (formatting is kept, so the LLM still sees the SHAPE of a value, e.g. ``R$ 1.234,56`` -> ``R$ 9.999,99``):
* every digit becomes ``9``;
* e-mail addresses become :data:`EMAIL_PLACEHOLDER`;
* attributes that selectors are built from (``id``, ``class``, ``name``, ``data-testid`` ...) keep their digits,
  except runs of :data:`LONG_DIGIT_RUN` or more, which look like account numbers or identifiers.

Known limit: names, addresses and other free text are NOT masked.
"""

import re
from typing import Final
from urllib.parse import unquote

EMAIL_PLACEHOLDER: Final = "user@example.invalid"
LONG_DIGIT_RUN: Final = 6
# Attributes whose value is a selector building block: digits are kept unless the run is long.
IDENTIFIER_ATTRS: Final = frozenset(
    {"id", "class", "name", "role", "itemprop", "type", "for", "data-testid", "data-test", "data-qa", "data-cy"}
)
_DIGIT: Final = re.compile(r"\d")
_LONG_DIGITS: Final = re.compile(rf"\d{{{LONG_DIGIT_RUN},}}")
_DOMAIN_CHARS: Final = frozenset("-.")
_LOCAL_CHARS: Final = frozenset("._%+-")


def _is_local(ch: str) -> bool:
    return ch.isalnum() or ch in _LOCAL_CHARS


def _is_domain(ch: str) -> bool:
    return ch.isalnum() or ch in _DOMAIN_CHARS


def mask_emails(text: str) -> str:
    """Replaces every e-mail address with the placeholder. Single pass, linear time (no regex backtracking)."""
    if "@" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    at = text.find("@")
    while at != -1:
        start = at
        while start > cursor and _is_local(text[start - 1]):
            start -= 1
        end = at + 1
        while end < len(text) and _is_domain(text[end]):
            end += 1
        domain = text[at + 1 : end].rstrip(".-")
        if start < at and domain[:1].isalnum() and "." in domain:
            parts.append(text[cursor:start])
            parts.append(EMAIL_PLACEHOLDER)
            cursor = at + 1 + len(domain)
            at = text.find("@", cursor)
        else:
            at = text.find("@", at + 1)
    parts.append(text[cursor:])
    return "".join(parts)


def mask_text(text: str) -> str:
    """Page text or value-like attribute: e-mails replaced, every digit becomes ``9``."""
    return _DIGIT.sub("9", mask_emails(text))


def mask_identifier(text: str) -> str:
    """Selector building block (id, class, ...): e-mails replaced and long digit runs masked, short digits kept."""
    return _LONG_DIGITS.sub(lambda m: "9" * len(m.group()), mask_emails(text))


def looks_like_url(value: str) -> bool:
    return value.lower().startswith(("http://", "https://", "//", "/", "./", "../", "mailto:"))


def mask_url(value: str) -> str:
    """Keeps the path only: the query string and the fragment can carry tokens or (percent-encoded) e-mail addresses."""
    path = value.split("?", 1)[0].split("#", 1)[0]
    if "%" in path:
        path = unquote(path)  # a percent-encoded e-mail (``joao%40example.com``) must be recognized
    return mask_text(path)


def mask_attribute(name: str, value: str) -> str:
    """Masks an attribute value according to what the attribute is for (URLs lose query and fragment)."""
    if name in IDENTIFIER_ATTRS:
        return mask_identifier(value)
    if name == "href" or looks_like_url(value):
        return mask_url(value)
    return mask_text(value)
