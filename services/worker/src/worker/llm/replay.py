"""OFFLINE provider for the demo: returns recorded selectors for the demo-target's v2 layout.

NOT AI: it is a fixed table that makes `make demo-offline` deterministic, with no key and no network. It proves the
flow (break -> prune -> proposal -> validation -> promotion -> cache), not a model's quality. The token/latency
metrics it produces must not be cited as LLM measurements.
"""

import json
import re
from collections.abc import Mapping
from types import MappingProxyType

from worker.healing.heuristics import estimate_tokens
from worker.llm.base import LLMPermanentError, LLMUsage, T, parse_structured

DEMO_V2_SELECTORS: Mapping[str, str] = MappingProxyType(
    {
        "title": '[data-testid="name"]',
        "price": '[data-testid="price"]',
        "in_stock": '[data-testid="availability"]',
    }
)
_FIELD = re.compile(r"Field: `(\w+)`")


class ReplayProvider:
    name = "replay"
    model = "replay-demo-v2"

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        match = _FIELD.search(prompt)
        field = match.group(1) if match else ""
        selector = DEMO_V2_SELECTORS.get(field)
        if selector is None:
            raise LLMPermanentError(f"replay não tem resposta gravada para o campo {field!r}")
        text = json.dumps(
            {"selector": selector, "strategy": "css", "rationale": "resposta gravada (replay)", "confidence": 0.9}
        )
        usage = LLMUsage(estimate_tokens(prompt) + estimate_tokens(system or ""), estimate_tokens(text), 1, self.model)
        return parse_structured(text, schema, usage), usage
