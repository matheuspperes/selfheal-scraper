"""Camada de LLM: interface estruturada, providers (Gemini/Groq/Fake), rate limit, retry e fábrica por env."""

from worker.llm.base import (
    LLMError,
    LLMOutputError,
    LLMPermanentError,
    LLMProvider,
    LLMTransientError,
    LLMUsage,
)

__all__ = ["LLMError", "LLMOutputError", "LLMPermanentError", "LLMProvider", "LLMTransientError", "LLMUsage"]
