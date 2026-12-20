"""Provider adapters."""

from __future__ import annotations

from .base import BaseProvider, Provider, estimate_tokens, request_tokens
from .mock import MockCall, MockProvider
from .openai_compatible import GEMINI_BASE_URL, OpenAICompatibleProvider

__all__ = [
    "GEMINI_BASE_URL",
    "AnthropicProvider",
    "BaseProvider",
    "MockCall",
    "MockProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "estimate_tokens",
    "request_tokens",
]


def __getattr__(name: str) -> object:
    # The Anthropic adapter needs the optional `anthropic` package, so it is imported on first use.
    if name == "AnthropicProvider":
        from .anthropic import AnthropicProvider

        return AnthropicProvider
    raise AttributeError(name)
