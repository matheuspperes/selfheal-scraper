"""Heurísticas puras compartilhadas pelo pruner e pelo validador."""

import math
import re
from itertools import pairwise

_PREFIXED_HASH = re.compile(r"^(?:css|sc|jsx|svelte|emotion|styled|chakra|mui|tw)-[a-z0-9]{4,}$", re.IGNORECASE)
_CSS_MODULE_HASH = re.compile(r"^[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9]+__[A-Za-z0-9_-]{4,}$")
_UNDERSCORE_HASH = re.compile(r"^_[A-Za-z0-9]{5,}$")
_HEX_HASH = re.compile(r"^[0-9a-f]{8,}$", re.IGNORECASE)
_PLAIN = re.compile(r"^[A-Za-z0-9]{6,}$")
_CHARS_PER_TOKEN = 4


def is_hash_like(token: str) -> bool:
    """True para nomes de classe gerados por build/CSS-in-JS (instáveis entre deploys): css-1x9fa2, _3fKx9z, ..."""
    token = token.strip()
    if len(token) < 5:
        return False
    if _PREFIXED_HASH.match(token) or _CSS_MODULE_HASH.match(token) or _UNDERSCORE_HASH.match(token):
        return True
    if _HEX_HASH.match(token) and any(c.isdigit() for c in token):
        return True
    if _PLAIN.match(token):  # sem separadores: muitas trocas letra<->dígito indicam hash (a1b2c3)
        transitions = sum(1 for a, b in pairwise(token) if a.isdigit() != b.isdigit())
        return transitions >= 3
    return False


def estimate_tokens(text: str) -> int:
    """Estimativa barata (≈ 4 caracteres por token). Usada de forma idêntica para o DOM bruto e o podado."""
    return math.ceil(len(text) / _CHARS_PER_TOKEN) if text else 0
