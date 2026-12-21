"""Entrypoint: builds the dependencies from the environment and runs the consumer until SIGTERM/SIGINT."""

import os
import signal
import sys
from collections.abc import Mapping
from types import FrameType

from worker.aws import AwsClients
from worker.cache.selector_cache import SelectorCache
from worker.config import Settings
from worker.consumer import Consumer
from worker.handler import MessageHandler
from worker.healing.graph import HealDeps, build_heal_graph
from worker.healing.lock import HealLock
from worker.healing.promote import SelectorPromoter
from worker.healing.service import Healer
from worker.llm.base import LLMProvider
from worker.llm.factory import LLMConfigError, build_provider
from worker.logging_utils import get_logger
from worker.observability.events import EventWriter
from worker.processor import JobProcessor
from worker.repo.snapshots import SnapshotStore
from worker.repo.state import JobStateRepository
from worker.scraper.fetcher import CompositeFetcher, HttpFetcher, PlaywrightRenderer

log = get_logger()


def build_healer(
    settings: Settings, clients: AwsClients, cache: SelectorCache, provider: LLMProvider | None
) -> Healer | None:
    """Healing only exists with an LLM provider (LLM_PROVIDER). Without it the worker behaves as in Sprint 2."""
    if provider is None:
        return None
    promoter = SelectorPromoter(clients.dynamodb, settings.selectors_table, cache)
    graph = build_heal_graph(HealDeps(provider=provider, promoter=promoter, max_dom_chars=settings.heal_max_dom_chars))
    return Healer(settings, cache, HealLock(clients.dynamodb, settings.selectors_table), graph, promoter=promoter)


def build_consumer(settings: Settings, env: Mapping[str, str], *, provider: LLMProvider | None = None) -> Consumer:
    """`provider` allows injecting an LLM (tests); by default it is chosen via LLM_PROVIDER."""
    clients = AwsClients()
    llm = provider if provider is not None else build_provider(env)
    fetcher = CompositeFetcher(
        HttpFetcher(
            user_agent=settings.user_agent,
            retries=settings.fetch_retries,
            retry_base_seconds=settings.fetch_retry_base_seconds,
            max_bytes=settings.max_page_bytes,
        ),
        PlaywrightRenderer(user_agent=settings.user_agent, no_sandbox=env.get("BROWSER_NO_SANDBOX") == "1"),
    )
    cache = SelectorCache(clients.dynamodb, settings.selectors_table, ttl_seconds=settings.selector_cache_ttl_seconds)
    processor = JobProcessor(
        settings,
        JobStateRepository(clients.dynamodb, settings.jobs_table),
        cache,
        fetcher,
        EventWriter(clients.dynamodb, settings.jobs_table, event_ttl_days=settings.event_ttl_days),
        healer=build_healer(settings, clients, cache, llm),
        snapshots=SnapshotStore(clients.dynamodb, settings.jobs_table),
    )
    return Consumer(settings, clients.sqs, MessageHandler(settings, clients.sqs, processor))


def main(env: Mapping[str, str] | None = None) -> int:
    environ = os.environ if env is None else env
    try:
        settings = Settings.from_env(environ)
    except (RuntimeError, ValueError) as exc:
        print(f"configuração inválida: {exc}", file=sys.stderr)
        return 2
    try:
        consumer = build_consumer(settings, environ)
    except LLMConfigError as exc:
        print(f"configuração inválida: {exc}", file=sys.stderr)
        return 2
    log.info("worker_started", extra={"healing": environ.get("LLM_PROVIDER", "").strip().lower() not in ("", "none")})

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("signal_received", extra={"signal": signal.Signals(signum).name})
        consumer.stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    consumer.run()
    return 0
