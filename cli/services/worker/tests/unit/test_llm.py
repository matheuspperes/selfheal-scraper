import threading
from types import SimpleNamespace
from typing import Any

import groq
import httpx
import pytest
from google.genai import errors as genai_errors
from pydantic import BaseModel
from worker.healing.models import SelectorProposal
from worker.llm.base import (
    LLMOutputError,
    LLMPermanentError,
    LLMTransientError,
    LLMUsage,
    parse_structured,
)
from worker.llm.factory import LLMConfigError, LLMSettings, build_provider
from worker.llm.fake import FakeProvider
from worker.llm.gemini import GeminiProvider
from worker.llm.groq_provider import GroqProvider
from worker.llm.managed import ManagedProvider
from worker.llm.ratelimit import RateLimiter, RateLimitTimeout, TokenBucket


class Pong(BaseModel):
    answer: str


USAGE = LLMUsage(1, 1, 1, "m")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


# ------------------------------------------------------------------ parse
@pytest.mark.parametrize(
    "text",
    ['{"answer": "ok"}', '```json\n{"answer": "ok"}\n```', 'Claro! {"answer": "ok"} espero ter ajudado'],
)
def test_parse_structured_tolerates_fences_and_chatter(text: str) -> None:
    assert parse_structured(text, Pong, USAGE).answer == "ok"


@pytest.mark.parametrize(
    "text", [None, "", "   ", "sem json", '{"answer": 1, "extra": 2}', '{"outro": "x"}', "{quebrado"]
)
def test_parse_structured_rejects_bad_output_keeping_usage(text: str | None) -> None:
    with pytest.raises(LLMOutputError) as exc:
        parse_structured(text, Pong, USAGE)
    assert exc.value.usage == USAGE


def test_proposal_schema_is_strict() -> None:
    ok = {"selector": "span.price", "strategy": "css", "rationale": "r", "confidence": 0.9}
    assert SelectorProposal.model_validate(ok).selector == "span.price"
    for bad in ({**ok, "strategy": "xpath"}, {**ok, "confidence": 1.5}, {**ok, "selector": ""}, {**ok, "x": 1}):
        with pytest.raises(ValueError):
            SelectorProposal.model_validate(bad)


# ------------------------------------------------------------------ token bucket
def test_token_bucket_refills_over_time_and_waits() -> None:
    clock = Clock()
    bucket = TokenBucket(10, 1, clock=clock, sleep=clock.sleep)  # 10 tokens, +1/s
    assert bucket.acquire(10, max_wait=0) == 0
    assert bucket.acquire(3, max_wait=10) == pytest.approx(3)  # esperou 3 s
    assert clock.slept == [pytest.approx(3)]
    clock.now += 100
    assert bucket.level == 10  # nunca passa da capacidade


def test_token_bucket_refuses_waits_beyond_max_and_clamps_big_requests() -> None:
    clock = Clock()
    bucket = TokenBucket(5, 1, clock=clock, sleep=clock.sleep)
    bucket.acquire(5, max_wait=0)
    with pytest.raises(RateLimitTimeout) as exc:
        bucket.acquire(5, max_wait=2)
    assert exc.value.wait_s == pytest.approx(5)
    clock.now += 5
    bucket.acquire(500, max_wait=0)  # pedido maior que a capacidade é limitado a ela (não trava para sempre)
    with pytest.raises(ValueError):
        TokenBucket(0, 1)


def test_token_bucket_adjust_refunds_or_charges() -> None:
    clock = Clock()
    bucket = TokenBucket(100, 1, clock=clock, sleep=clock.sleep)
    bucket.acquire(100, max_wait=0)
    bucket.adjust(40)
    assert bucket.level == 40
    bucket.adjust(-100)
    assert bucket.level == -60  # excedente real cobrado: a próxima chamada espera


def test_rate_limiter_enforces_rpm_and_tpm_and_settles_real_usage() -> None:
    clock = Clock()
    limiter = RateLimiter(rpm=2, tpm=1000, clock=clock, sleep=clock.sleep)
    limiter.acquire(100, max_wait=0)
    limiter.acquire(100, max_wait=0)
    with pytest.raises(RateLimitTimeout):
        limiter.acquire(100, max_wait=1)  # 3ª requisição no mesmo minuto: RPM
    limiter.settle(100, 900)  # a API reportou muito mais tokens do que o estimado
    clock.now += 30  # +1 requisição de RPM
    with pytest.raises(RateLimitTimeout):
        limiter.acquire(600, max_wait=1)  # TPM: 0 + 30 s * 16,7 = 500 < 600


def test_rate_limiter_with_zero_limits_is_disabled() -> None:
    limiter = RateLimiter(0, 0)
    assert limiter.acquire(10**9, max_wait=0) == 0
    limiter.settle(10, 20)


# ------------------------------------------------------------------ managed
class Scripted:
    name, model = "scripted", "s-1"

    def __init__(self, *steps: Exception | Pong) -> None:
        self.steps = list(steps)
        self.calls = 0

    def generate_structured(self, prompt: str, schema: type[Any], *, system: str | None = None) -> tuple[Any, LLMUsage]:
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step, LLMUsage(100, 20, 5, "s-1")


def managed(inner: Scripted, clock: Clock, **kw: Any) -> ManagedProvider:
    return ManagedProvider(
        inner, RateLimiter(10, 10_000, clock=clock, sleep=clock.sleep), sleep=clock.sleep, rng=lambda: 1.0, **kw
    )


def test_managed_retries_transient_errors_with_backoff_then_succeeds() -> None:
    clock, inner = (
        Clock(),
        Scripted(LLMTransientError("429"), LLMTransientError("503", retry_after_s=9), Pong(answer="ok")),
    )
    parsed, usage = managed(inner, clock, retries=2, backoff_base_s=1, backoff_cap_s=20).generate_structured("p", Pong)
    assert parsed.answer == "ok" and usage.total == 120 and inner.calls == 3
    assert clock.slept == [pytest.approx(1.0), pytest.approx(9.0)]  # 1ª: base*2^0; 2ª: respeita Retry-After


def test_managed_gives_up_after_retries_and_does_not_retry_permanent_or_output_errors() -> None:
    clock = Clock()
    inner = Scripted(LLMTransientError("a"), LLMTransientError("b"))
    with pytest.raises(LLMTransientError):
        managed(inner, clock, retries=1).generate_structured("p", Pong)
    assert inner.calls == 2

    for error in (LLMPermanentError("401"), LLMOutputError("json ruim", usage=LLMUsage(50, 5, 1, "s"))):
        inner = Scripted(error)
        with pytest.raises(type(error)):
            managed(inner, clock, retries=3).generate_structured("p", Pong)
        assert inner.calls == 1


def test_managed_turns_local_rate_limit_into_transient_error() -> None:
    clock = Clock()
    provider = ManagedProvider(
        Scripted(Pong(answer="x")), RateLimiter(1, 0, clock=clock, sleep=clock.sleep), max_wait_s=1.0, sleep=clock.sleep
    )
    provider._limiter.acquire(0, max_wait=0)  # esgota o RPM
    with pytest.raises(LLMTransientError) as exc:
        provider.generate_structured("p", Pong)
    assert exc.value.retry_after_s == pytest.approx(60)


# ------------------------------------------------------------------ fake
def test_fake_provider_is_scripted_deterministic_and_thread_safe() -> None:
    fake = FakeProvider({"answer": "um"}, Pong(answer="dois"), lambda call: {"answer": f"eco:{call.prompt}"})
    assert [fake.generate_structured("p", Pong)[0].answer for _ in range(3)] == ["um", "dois", "eco:p"]
    assert fake.generate_structured("q", Pong)[0].answer == "eco:q"  # repete a última
    parsed, usage = fake.generate_structured("x" * 40, Pong, system="s" * 8)
    assert usage.tokens_in == 12 and usage.tokens_out > 0 and parsed.answer.startswith("eco:")

    shared = FakeProvider({"answer": "ok"}, delay_s=0.01)
    threads = [threading.Thread(target=lambda: shared.generate_structured("p", Pong)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert shared.call_count == 8


def test_fake_provider_raises_scripted_errors_and_validates_output() -> None:
    fake = FakeProvider(LLMTransientError("x"), "texto sem json")
    with pytest.raises(LLMTransientError):
        fake.generate_structured("p", Pong)
    with pytest.raises(LLMOutputError):
        fake.generate_structured("p", Pong)
    with pytest.raises(ValueError):
        FakeProvider()


# ------------------------------------------------------------------ gemini
class FakeGenaiModels:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.kwargs: dict[str, Any] = {}

    def generate_content(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def gemini(result: Any) -> tuple[GeminiProvider, FakeGenaiModels]:
    models = FakeGenaiModels(result)
    return GeminiProvider(
        "k", "gemini-test", timeout_s=7, max_output_tokens=99, client=SimpleNamespace(models=models)
    ), models


def test_gemini_sends_structured_request_and_reports_real_tokens() -> None:
    meta = SimpleNamespace(prompt_token_count=321, candidates_token_count=40, thoughts_token_count=9)
    provider, models = gemini(SimpleNamespace(text='{"answer": "ok"}', usage_metadata=meta))
    parsed, usage = provider.generate_structured("pergunta", Pong, system="sistema")
    assert parsed.answer == "ok" and (usage.tokens_in, usage.tokens_out, usage.model) == (321, 49, "gemini-test")
    config = models.kwargs["config"]
    assert models.kwargs["contents"] == "pergunta" and models.kwargs["model"] == "gemini-test"
    assert config.system_instruction == "sistema" and config.temperature == 0.0 and config.max_output_tokens == 99
    assert config.response_mime_type == "application/json" and config.response_json_schema["properties"]["answer"]
    assert config.http_options.timeout == 7000


def test_gemini_invalid_json_is_output_error_with_usage() -> None:
    meta = SimpleNamespace(prompt_token_count=10, candidates_token_count=3, thoughts_token_count=None)
    provider, _ = gemini(SimpleNamespace(text="não é json", usage_metadata=meta))
    with pytest.raises(LLMOutputError) as exc:
        provider.generate_structured("p", Pong)
    assert exc.value.usage is not None and exc.value.usage.total == 13


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (genai_errors.ClientError(429, {"error": {"message": "quota"}}), LLMTransientError),
        (genai_errors.ServerError(503, {"error": {"message": "overloaded"}}), LLMTransientError),
        (genai_errors.ClientError(401, {"error": {"message": "bad key"}}), LLMPermanentError),
        (genai_errors.ClientError(400, {"error": {"message": "bad request"}}), LLMPermanentError),
        (httpx.ReadTimeout("t"), LLMTransientError),
        (httpx.ConnectError("c"), LLMTransientError),
    ],
)
def test_gemini_error_mapping(error: Exception, kind: type[Exception]) -> None:
    provider, _ = gemini(error)
    with pytest.raises(kind):
        provider.generate_structured("p", Pong)


# ------------------------------------------------------------------ groq
REQ = httpx.Request("POST", "https://api.groq.com/x")


class FakeGroqCompletions:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def groq_provider(result: Any) -> tuple[GroqProvider, FakeGroqCompletions]:
    completions = FakeGroqCompletions(result)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return GroqProvider("k", "llama-test", max_output_tokens=77, client=client), completions


def test_groq_sends_json_mode_with_schema_and_reports_real_tokens() -> None:
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"answer": "ok"}'))],
        usage=SimpleNamespace(prompt_tokens=250, completion_tokens=12),
    )
    provider, completions = groq_provider(response)
    parsed, usage = provider.generate_structured("pergunta", Pong, system="sistema")
    assert parsed.answer == "ok" and (usage.tokens_in, usage.tokens_out) == (250, 12)
    kwargs = completions.kwargs
    assert kwargs["response_format"] == {"type": "json_object"} and kwargs["max_completion_tokens"] == 77
    assert kwargs["temperature"] == 0 and kwargs["model"] == "llama-test"
    assert kwargs["messages"][0]["content"].startswith("sistema") and "JSON Schema" in kwargs["messages"][0]["content"]
    assert kwargs["messages"][1] == {"role": "user", "content": "pergunta"}


def test_groq_empty_choices_is_output_error() -> None:
    provider, _ = groq_provider(
        SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=5, completion_tokens=0))
    )
    with pytest.raises(LLMOutputError):
        provider.generate_structured("p", Pong)


def status_error(
    cls: type[groq.APIStatusError], code: int, headers: dict[str, str] | None = None
) -> groq.APIStatusError:
    return cls("erro", response=httpx.Response(code, headers=headers or {}, request=REQ), body=None)


def test_groq_error_mapping_and_retry_after() -> None:
    provider, _ = groq_provider(status_error(groq.RateLimitError, 429, {"retry-after": "7"}))
    with pytest.raises(LLMTransientError) as exc:
        provider.generate_structured("p", Pong)
    assert exc.value.retry_after_s == 7.0

    provider, _ = groq_provider(status_error(groq.RateLimitError, 429, {"retry-after": "x"}))
    with pytest.raises(LLMTransientError) as exc2:
        provider.generate_structured("p", Pong)
    assert exc2.value.retry_after_s is None

    transient = [
        groq.APITimeoutError(request=REQ),
        groq.APIConnectionError(request=REQ),
        status_error(groq.InternalServerError, 500),
    ]
    for error in transient:
        with pytest.raises(LLMTransientError):
            groq_provider(error)[0].generate_structured("p", Pong)
    for error in (status_error(groq.AuthenticationError, 401), status_error(groq.BadRequestError, 400)):
        with pytest.raises(LLMPermanentError):
            groq_provider(error)[0].generate_structured("p", Pong)


# ------------------------------------------------------------------ factory
def test_factory_disabled_without_provider() -> None:
    assert build_provider({}) is None and build_provider({"LLM_PROVIDER": " none "}) is None


def test_factory_builds_each_provider_with_defaults_and_overrides() -> None:
    gem = LLMSettings.from_env({"LLM_PROVIDER": "Gemini", "GEMINI_API_KEY": "k"})
    assert gem is not None and (gem.model, gem.rpm, gem.tpm, gem.timeout_s) == (
        "gemini-3.5-flash-lite",
        10,
        200_000,
        30.0,
    )
    grq = LLMSettings.from_env(
        {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "LLM_MODEL": "m", "LLM_RPM": "5", "LLM_TPM": "0"}
    )
    assert grq is not None and (grq.model, grq.rpm, grq.tpm) == ("m", 5, 0)
    provider = build_provider({"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "k"})
    assert provider is not None and (provider.name, provider.model) == ("gemini", "gemini-3.5-flash-lite")
    other = build_provider({"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k"})
    assert other is not None and other.name == "groq"


@pytest.mark.parametrize(
    "env",
    [
        {"LLM_PROVIDER": "openai"},
        {"LLM_PROVIDER": "gemini"},
        {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "  "},
        {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "LLM_RPM": "abc"},
        {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "LLM_TPM": "-1"},
    ],
)
def test_factory_rejects_invalid_configuration(env: dict[str, str]) -> None:
    with pytest.raises(LLMConfigError):
        build_provider(env)
