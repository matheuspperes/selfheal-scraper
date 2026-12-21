"""Linear-time regex matching for client-supplied ``expect.pattern`` values.

Patterns come from API clients, so they are compiled AND matched with pydantic's Rust regex engine
(``regex_engine="rust-regex"``), which guarantees linear-time matching (no catastrophic backtracking / ReDoS).
Python's ``re`` is never used. Lookaround and backreferences are not supported by that engine and are rejected
as invalid patterns.

Semantics: unanchored search (``re.search``-like) over the text as given by the caller.
"""

from functools import lru_cache
from typing import Annotated

from pydantic import ConfigDict, StringConstraints, TypeAdapter, ValidationError
from pydantic_core import SchemaError


class InvalidPatternError(ValueError):
    """The pattern does not compile with the Rust regex engine."""


@lru_cache(maxsize=256)
def _compiled(pattern: str) -> TypeAdapter[str]:
    try:
        return TypeAdapter(
            Annotated[str, StringConstraints(pattern=pattern)], config=ConfigDict(regex_engine="rust-regex")
        )
    except SchemaError as exc:
        reason = str(exc).strip().splitlines()[-1] if str(exc).strip() else "invalid regular expression"
        raise InvalidPatternError(f"pattern does not compile: {reason}") from exc


def check_pattern(pattern: str) -> str:
    """Returns ``pattern`` if it compiles; raises :class:`InvalidPatternError` (a ``ValueError``) otherwise."""
    _compiled(pattern)
    return pattern


def matches_pattern(pattern: str, text: str) -> bool:
    """True if ``pattern`` is found anywhere in ``text`` (unanchored search, linear time)."""
    try:
        _compiled(pattern).validate_python(text)
    except ValidationError:
        return False
    return True
