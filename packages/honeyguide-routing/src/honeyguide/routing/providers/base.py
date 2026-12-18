"""The provider interface: what the router needs from a model API."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from honeyguide.core.errors import PermanentError
from honeyguide.core.llm import (
    EmbeddingRequest,
    EmbeddingResponse,
    Message,
    ModelDelta,
    ModelRequest,
    ModelResponse,
)

from ..catalog import ModelSpec

__all__ = ["BaseProvider", "Provider", "estimate_tokens", "request_tokens", "schema_instruction"]


def estimate_tokens(text: str) -> int:
    """A rough token count: one token for every four characters, at least one."""
    return max(1, (len(text) + 3) // 4)


def request_tokens(request: ModelRequest) -> int:
    """A rough count of the input tokens of a request: messages, tool definitions and schema."""
    total = sum(estimate_tokens(message.text()) + 4 for message in request.messages)
    for message in request.messages:
        for call in message.tool_calls:
            total += estimate_tokens(call.name) + estimate_tokens(json.dumps(call.arguments))
    if request.tools:
        total += sum(
            estimate_tokens(tool.name + tool.description + json.dumps(tool.parameters))
            for tool in request.tools
        )
    if request.response_schema is not None:
        total += estimate_tokens(json.dumps(request.response_schema))
    return total


def schema_instruction(request: ModelRequest) -> str | None:
    """The sentence that asks for JSON, for providers that cannot enforce a schema themselves."""
    if request.response_schema is None:
        return None
    schema = json.dumps(request.response_schema, sort_keys=True)
    return (
        "Reply with a single JSON value that matches this JSON Schema, and nothing else. "
        f"No code fence, no explanation.\n{schema}"
    )


def system_text(messages: list[Message]) -> str:
    """All system messages of a conversation as one text."""
    return "\n\n".join(message.text() for message in messages if message.role == "system" and message.text())


@runtime_checkable
class Provider(Protocol):
    """A model API the router can send requests to.

    An adapter translates the neutral request into the provider's format and the answer
    back. It reports failures with four exception types, which is how the router knows
    what to do next:

    * :class:`~honeyguide.core.errors.RateLimitedError`: the provider asked to slow down.
      Give ``retry_after`` when the provider says how long.
    * :class:`TimeoutError`: no answer in time.
    * :class:`~honeyguide.core.errors.TransientError`: a failure that may pass (a server
      error, a dropped connection).
    * :class:`~honeyguide.core.errors.PermanentError`: the provider rejected this request
      and would reject it again. Use
      :class:`~honeyguide.routing.ProviderAccessError` when it rejects the account.

    The adapter leaves ``cost_usd``, ``latency_ms`` and ``route`` alone. The router fills them in.
    """

    name: str

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        """Send one request and return the whole answer."""
        ...

    def stream(self, model: ModelSpec, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        """Send one request and yield the answer in pieces. The last piece has
        ``done=True`` and the assembled response."""
        ...

    async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
        """Return one vector per input text."""
        ...

    async def health(self) -> None:
        """Check that the provider is reachable. Raise if it is not."""
        ...

    async def aclose(self) -> None:
        """Release connections."""
        ...


class BaseProvider:
    """A starting point for your own adapter: implement :meth:`complete` and inherit the rest.

    The inherited ``stream`` delivers the complete answer as one piece, ``embed`` refuses,
    and ``health`` and ``aclose`` do nothing.
    """

    name: str = "provider"

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError

    async def stream(self, model: ModelSpec, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        response = await self.complete(model, request)
        if response.content:
            yield ModelDelta(content=response.content)
        yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))

    async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
        raise PermanentError(f"provider {self.name!r} does not serve embeddings")

    async def health(self) -> None:
        return None

    async def aclose(self) -> None:
        return None
