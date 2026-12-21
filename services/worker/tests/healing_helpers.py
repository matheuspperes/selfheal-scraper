"""Assembly of a worker with healing for tests (moto + FakeProvider)."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from selfheal_contracts import ExtractionSpec, FieldSpec, SelectorRecord
from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.healing.graph import HealDeps, build_heal_graph
from worker.healing.lock import HealLock
from worker.healing.models import HealContext
from worker.healing.promote import SelectorPromoter
from worker.healing.service import Healer
from worker.llm.fake import FakeCall, FakeProvider
from worker.observability.events import EventWriter, JobEventLog
from worker.processor import JobProcessor
from worker.repo.state import JobStateRepository
from worker.scraper.fetcher import PageFetcher

from tests.conftest import JOBS, SELECTORS
from tests.helpers import FakeClock, seed_selectors

V2_SELECTORS = {
    "title": '[data-testid="name"]',
    "price": '[data-testid="price"]',
    "in_stock": '[data-testid="availability"]',
}
_FIELD_RE = re.compile(r"Field: `(\w+)`")


def proposal(selector: str, confidence: float = 0.9, rationale: str = "elemento estável") -> dict[str, Any]:
    return {"selector": selector, "strategy": "css", "rationale": rationale, "confidence": confidence}


def field_router(mapping: Mapping[str, str | dict[str, Any]]) -> Callable[[FakeCall], dict[str, Any]]:
    """Answers according to the field requested in the prompt (for jobs with several broken fields)."""

    def respond(call: FakeCall) -> dict[str, Any]:
        match = _FIELD_RE.search(call.prompt)
        assert match is not None, "the prompt must name the field"
        answer = mapping[match.group(1)]
        return proposal(answer) if isinstance(answer, str) else answer

    return respond


def v2_router() -> Callable[[FakeCall], dict[str, Any]]:
    return field_router(V2_SELECTORS)


def field_spec(name: str = "price", type_: str = "decimal", required: bool = True) -> FieldSpec:
    return ExtractionSpec.model_validate({"fields": [{"name": name, "type": type_, "required": required}]}).fields[0]


@dataclass
class Rig:
    clients: AwsClients
    settings: Settings
    cache: SelectorCache
    writer: EventWriter
    states: JobStateRepository
    provider: FakeProvider
    locks: HealLock
    promoter: SelectorPromoter
    healer: Healer
    clock: FakeClock

    def processor(self, fetcher: PageFetcher, *, healer: Healer | None = None) -> JobProcessor:
        return JobProcessor(
            self.settings, self.states, self.cache, fetcher, self.writer, healer=healer or self.healer,
            sleep=lambda _s: None,
        )  # fmt: skip

    def healer_for(self, cache: SelectorCache) -> Healer:
        return make_healer(self.clients, self.settings, cache, self.provider)

    def ctx(
        self, html: str, field: FieldSpec, *, broken: SelectorRecord | None = None, attempts: int = 2
    ) -> HealContext:
        return HealContext(
            job_id="01JD8Z3Q5R7T9V1W2X3Y4Z5A6B",
            trace_id="ab" * 16,
            domain="demo-target",
            page_type="product_detail",
            field=field,
            html=html,
            max_attempts=attempts,
            events=JobEventLog(self.writer, "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", "ab" * 16, 1),
            broken=broken,
        )


def make_healer(
    clients: AwsClients,
    settings: Settings,
    cache: SelectorCache,
    provider: FakeProvider,
    *,
    clock: FakeClock | None = None,
    sleep: Callable[[float], None] = lambda _s: None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Healer:
    when = clock or FakeClock()
    promoter = SelectorPromoter(clients.dynamodb, SELECTORS, cache, clock=when)
    graph = build_heal_graph(HealDeps(provider, promoter, settings.heal_max_dom_chars))
    locks = HealLock(clients.dynamodb, SELECTORS, clock=when)
    return Healer(settings, cache, locks, graph, sleep=sleep, monotonic=monotonic, clock=when, promoter=promoter)


def make_rig(
    clients: AwsClients,
    settings: Settings,
    cache: SelectorCache,
    states: JobStateRepository,
    writer: EventWriter,
    provider: FakeProvider,
    *,
    sleep: Callable[[float], None] = lambda _s: None,
    monotonic: Callable[[], float] = time.monotonic,
    **overrides: Any,
) -> Rig:
    values: dict[str, Any] = {"heal_poll_seconds": 0.01, "heal_wait_timeout_seconds": 5.0, **overrides}
    settings = replace(settings, **values)
    clock = FakeClock()
    return Rig(
        clients=clients,
        settings=settings,
        cache=cache,
        writer=writer,
        states=states,
        provider=provider,
        locks=HealLock(clients.dynamodb, SELECTORS, clock=clock),
        promoter=SelectorPromoter(clients.dynamodb, SELECTORS, cache, clock=clock),
        healer=make_healer(clients, settings, cache, provider, clock=clock, sleep=sleep, monotonic=monotonic),
        clock=clock,
    )


def break_v1(
    cache: SelectorCache, fields: tuple[str, ...] = ("title", "price", "in_stock")
) -> dict[str, SelectorRecord]:
    """Seeds the v1 selectors and takes them to BROKEN (like the Sprint 2 two-failure flow). Returns the v1 records."""
    seed_selectors(cache)
    records: dict[str, SelectorRecord] = {}
    for name in fields:
        found = cache.lookup("demo-target", "product_detail", name)
        assert found is not None
        records[name] = found.record
        cache.record_failure(found.record)
        cache.record_failure(found.record)
    return records


__all__ = [
    "JOBS",
    "V2_SELECTORS",
    "Rig",
    "break_v1",
    "field_router",
    "field_spec",
    "make_healer",
    "make_rig",
    "proposal",
    "v2_router",
]
