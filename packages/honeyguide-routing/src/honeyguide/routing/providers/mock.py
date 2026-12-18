"""A provider that needs no network: for tests, examples and load tests.

:class:`MockProvider` serves any model of the catalog that names it. What it answers,
how long it takes and when it fails are all scripted, so a test can put the router in
front of a slow model, a rate limit or an outage and see what it does.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.llm import (
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    TokenUsage,
)

from ..catalog import ModelSpec
from .base import BaseProvider, estimate_tokens, request_tokens

__all__ = ["MockCall", "MockProvider", "Reply", "Responder"]

Reply = ModelResponse | str | dict[str, Any]
"""What a scripted answer may be: a full response, the answer text, or a JSON value that
is returned as text."""

Responder = Callable[[ModelRequest, ModelSpec], "Reply | Awaitable[Reply]"]
"""A function that answers a request. It also receives the model that was asked."""


@dataclass(frozen=True)
class MockCall:
    """One call the mock provider received."""

    model: str
    kind: Literal["complete", "stream", "embed"]
    request: ModelRequest | None = None
    """The chat request. ``None`` for an embedding call."""


@dataclass
class _Failure:
    error: BaseException | Callable[[], BaseException]
    remaining: int | None

    def make(self) -> BaseException:
        return self.error() if callable(self.error) else self.error


def _sample(schema: Any, root: Any, depth: int = 0) -> Any:
    """The smallest value that fits a JSON Schema, for default answers to structured requests."""
    if not isinstance(schema, dict) or depth > 16:
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        node: Any = root
        for part in ref[2:].split("/"):
            node = node.get(part) if isinstance(node, dict) else None
        return _sample(node, root, depth + 1)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    if "default" in schema:
        return schema["default"]
    for key in ("anyOf", "oneOf", "allOf"):
        if schema.get(key):
            return _sample(schema[key][0], root, depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    if kind == "object" or "properties" in schema:
        properties = schema.get("properties") or {}
        return {
            name: _sample(properties.get(name, {}), root, depth + 1) for name in schema.get("required") or ()
        }
    if kind == "array":
        count = int(schema.get("minItems") or 0)
        return [_sample(schema.get("items") or {}, root, depth + 1) for _ in range(count)]
    if kind == "string":
        return "x" * int(schema.get("minLength") or 0)
    if kind in ("integer", "number"):
        low = schema.get("minimum", schema.get("exclusiveMinimum"))
        value = 0 if low is None else low + (1 if "exclusiveMinimum" in schema else 0)
        return int(value) if kind == "integer" else value
    if kind == "boolean":
        return False
    return None


class MockProvider(BaseProvider):
    """A scripted provider.

    ::

        provider = MockProvider("mock")
        provider.reply("small", "It is a billing question.")  # the next answer of one model
        provider.on("large", lambda request, model: {"priority": "high"})  # every answer of another
        provider.fail("small", RateLimitedError(retry_after=30), times=2)  # the next two calls fail
        provider.latency("large", 800)  # every call takes 800 ms on the clock
        provider.hold("large")  # calls hang until provider.release("large")

    A model with nothing scripted answers with a short text that names the model, or with
    the smallest JSON value that fits the request's schema. Token counts are estimated at
    four characters per token. Every call is recorded in :attr:`calls`.

    Latency passes on the clock you pass in: with a :class:`~honeyguide.core.FakeClock` a
    slow model takes no real time, and the router still measures the latency you set. The
    router's timeouts and hedge delays are real time, so to test those, :meth:`hold` a
    model: its calls hang until you release them.

    With ``catalog_latency=True`` a call takes as long as the model's catalog entry says
    (``latency_ms``), unless a latency is scripted for the model. Use it when the router
    should measure what the catalog promises, so its choices do not drift once it has
    timed a few calls.
    """

    def __init__(
        self,
        name: str = "mock",
        *,
        clock: Clock | None = None,
        latency_ms: float = 0.0,
        catalog_latency: bool = False,
        respond: Responder | None = None,
        chunk_chars: int = 16,
    ) -> None:
        self.name = name
        self._clock = clock or SystemClock()
        self._default_latency = latency_ms
        self._catalog_latency = catalog_latency
        self._default_responder = respond
        self._chunk_chars = max(1, chunk_chars)
        self._queues: dict[str, list[Reply]] = {}
        self._responders: dict[str, Responder] = {}
        self._failures: dict[str, list[_Failure]] = {}
        self._latency: dict[str, float] = {}
        self._stream_breaks: dict[str, tuple[int, BaseException]] = {}
        self._holds: dict[str, asyncio.Event] = {}
        self._healthy = True
        self.calls: list[MockCall] = []
        """Every call received, oldest first."""

    # -- scripting --------------------------------------------------------------------------

    def reply(self, model_id: str, *replies: Reply) -> None:
        """Queue answers for a model. They are used in order, before any responder."""
        self._queues.setdefault(model_id, []).extend(replies)

    def on(self, model_id: str, responder: Responder) -> None:
        """Answer every request to a model with a function."""
        self._responders[model_id] = responder

    def fail(
        self,
        model_id: str,
        error: BaseException | Callable[[], BaseException],
        *,
        times: int | None = 1,
    ) -> None:
        """Make the next ``times`` calls to a model raise ``error``. ``times=None`` means
        every call until :meth:`recover`."""
        self._failures.setdefault(model_id, []).append(_Failure(error, times))

    def recover(self, model_id: str | None = None) -> None:
        """Stop the scripted failures of one model, or of all models."""
        if model_id is None:
            self._failures.clear()
            self._stream_breaks.clear()
            self._healthy = True
        else:
            self._failures.pop(model_id, None)
            self._stream_breaks.pop(model_id, None)

    def latency(self, model_id: str, milliseconds: float) -> None:
        """Make every call to a model take this long on the clock."""
        self._latency[model_id] = milliseconds

    def hold(self, model_id: str) -> None:
        """Make calls to a model wait, without answering, until :meth:`release`.

        This is a model that hangs: use it to test a timeout or hedging without real waiting.
        """
        self._holds.setdefault(model_id, asyncio.Event())

    def release(self, model_id: str | None = None) -> None:
        """Let the held calls of one model, or of all models, go on."""
        names = [model_id] if model_id is not None else list(self._holds)
        for name in names:
            event = self._holds.pop(name, None)
            if event is not None:
                event.set()

    def interrupt_stream(self, model_id: str, *, after_chunks: int, error: BaseException) -> None:
        """Make the next stream of a model fail after it has delivered ``after_chunks`` pieces."""
        self._stream_breaks[model_id] = (after_chunks, error)

    def set_healthy(self, healthy: bool) -> None:
        """Choose what :meth:`health` reports."""
        self._healthy = healthy

    def calls_to(self, model_id: str) -> int:
        """How many calls a model has received."""
        return sum(1 for call in self.calls if call.model == model_id)

    # -- the provider interface -------------------------------------------------------------

    async def _wait(self, model: ModelSpec) -> None:
        held = self._holds.get(model.id)
        if held is not None:
            await held.wait()
        delay = self._latency.get(model.id)
        if delay is None:
            from_catalog = model.latency_ms if self._catalog_latency else None
            delay = self._default_latency if from_catalog is None else from_catalog
        if delay > 0:
            await self._clock.sleep(delay / 1000)

    def _next_failure(self, model: ModelSpec) -> BaseException | None:
        failures = self._failures.get(model.id)
        if not failures:
            return None
        failure = failures[0]
        if failure.remaining is not None:
            failure.remaining -= 1
            if failure.remaining <= 0:
                failures.pop(0)
        return failure.make()

    async def _answer(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        queue = self._queues.get(model.id)
        reply: Reply
        if queue:
            reply = queue.pop(0)
        else:
            responder = self._responders.get(model.id) or self._default_responder
            if responder is not None:
                result = responder(request, model)
                reply = await result if inspect.isawaitable(result) else result
            elif request.response_schema is not None:
                reply = json.dumps(_sample(request.response_schema, request.response_schema), sort_keys=True)
            else:
                asked = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
                reply = f"{model.id}: {asked[:60]}" if asked else f"{model.id}: ok"
        if isinstance(reply, ModelResponse):
            response = reply
        elif isinstance(reply, str):
            response = ModelResponse(content=reply)
        else:
            response = ModelResponse(content=json.dumps(reply, sort_keys=True))
        updates: dict[str, Any] = {"model": model.id, "provider": self.name}
        if response.tool_calls and response.finish_reason == "stop":
            updates["finish_reason"] = "tool_calls"
        if response.usage.total == 0:
            output = response.content + "".join(json.dumps(call.arguments) for call in response.tool_calls)
            updates["usage"] = TokenUsage(
                input_tokens=request_tokens(request), output_tokens=estimate_tokens(output)
            )
        return response.model_copy(update=updates)

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        self.calls.append(MockCall(model=model.id, kind="complete", request=request))
        await self._wait(model)
        failure = self._next_failure(model)
        if failure is not None:
            raise failure
        return await self._answer(model, request)

    async def stream(self, model: ModelSpec, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        self.calls.append(MockCall(model=model.id, kind="stream", request=request))
        await self._wait(model)
        failure = self._next_failure(model)
        if failure is not None:
            raise failure
        response = await self._answer(model, request)
        broken = self._stream_breaks.pop(model.id, None)
        text = response.content
        pieces = [text[start : start + self._chunk_chars] for start in range(0, len(text), self._chunk_chars)]
        for index, piece in enumerate(pieces):
            if broken is not None and index >= broken[0]:
                raise broken[1]
            yield ModelDelta(content=piece)
        if broken is not None:
            raise broken[1]
        yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))

    async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls.append(MockCall(model=model.id, kind="embed"))
        await self._wait(model)
        failure = self._next_failure(model)
        if failure is not None:
            raise failure
        dimensions = request.dimensions or model.dimensions or 8
        vectors: list[list[float]] = []
        tokens = 0
        for text in request.inputs:
            tokens += estimate_tokens(text)
            values: list[float] = []
            counter = 0
            while len(values) < dimensions:
                digest = hashlib.sha256(f"{model.space}:{counter}:{text}".encode()).digest()
                values.extend((byte - 127.5) / 127.5 for byte in digest)
                counter += 1
            values = values[:dimensions]
            norm = math.sqrt(sum(value * value for value in values)) or 1.0
            vectors.append([value / norm for value in values])
        return EmbeddingResponse(
            vectors=vectors, model=model.id, provider=self.name, usage=TokenUsage(input_tokens=tokens)
        )

    async def health(self) -> None:
        if not self._healthy:
            raise ConnectionError(f"provider {self.name!r} is down")
