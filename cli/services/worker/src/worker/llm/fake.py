"""Provider determinístico para testes: respostas roteirizadas, chamadas registradas, tokens calculados."""

import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from worker.healing.heuristics import estimate_tokens
from worker.llm.base import LLMUsage, T, parse_structured


@dataclass(frozen=True)
class FakeCall:
    prompt: str
    system: str | None
    schema: type[BaseModel]


Scripted = (
    BaseModel | dict[str, Any] | str | Exception | Callable[[FakeCall], "BaseModel | dict[str, Any] | str | Exception"]
)


class FakeProvider:
    """A N-ésima chamada devolve `responses[N]`; depois da última, repete a última."""

    name = "fake"
    model = "fake-1"

    def __init__(self, *responses: Scripted, delay_s: float = 0.0, latency_ms: int = 1) -> None:
        if not responses:
            raise ValueError("informe ao menos uma resposta")
        self._responses: Sequence[Scripted] = responses
        self._delay = delay_s
        self._latency_ms = latency_ms
        self._lock = threading.Lock()
        self.calls: list[FakeCall] = []

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.calls)

    def generate_structured(self, prompt: str, schema: type[T], *, system: str | None = None) -> tuple[T, LLMUsage]:
        call = FakeCall(prompt, system, schema)
        with self._lock:
            index = len(self.calls)
            self.calls.append(call)
        if self._delay:
            time.sleep(self._delay)
        item = self._responses[min(index, len(self._responses) - 1)]
        if callable(item) and not isinstance(item, BaseModel | Exception):
            item = item(call)
        if isinstance(item, Exception):
            raise item
        text = item if isinstance(item, str) else json.dumps(item.model_dump() if isinstance(item, BaseModel) else item)
        usage = LLMUsage(
            estimate_tokens(prompt) + estimate_tokens(system or ""), estimate_tokens(text), self._latency_ms, self.model
        )
        return parse_structured(text, schema, usage), usage
