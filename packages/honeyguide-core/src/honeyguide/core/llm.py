"""The model interface: one request and response shape for every provider.

These types are the contract between agents and whatever serves model calls: the
in-process router of ``honeyguide-routing``, a gateway service reached over HTTP, or a
scripted model in a test. All of them implement :class:`ModelGateway`, and agents do not
know which one they talk to.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .provenance import Provenance
from .scope import Scope

__all__ = [
    "CallContext",
    "DataBlock",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "Message",
    "ModelDelta",
    "ModelGateway",
    "ModelRequest",
    "ModelRequirements",
    "ModelResponse",
    "RouteAttempt",
    "RouteInfo",
    "TokenUsage",
    "ToolCall",
    "ToolSpec",
]


class ToolCall(BaseModel):
    """A request from the model to call a tool."""

    model_config = ConfigDict(extra="forbid")

    id: str
    """The provider's id for the call. The tool result refers to it."""
    name: str
    """The tool to call."""
    arguments: dict[str, Any] = Field(default_factory=dict)
    """The arguments, as the model wrote them. Validate them before use."""


_DATA_TAG = re.compile(r"<(\s{0,8}/?\s{0,8}data)(?=[\s/>]|$)", re.IGNORECASE)


def _attribute(text: str) -> str:
    """``text`` inside the quotes of a tag, on one line."""
    text = " ".join(text.split())
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


class DataBlock(BaseModel):
    """Retrieved content, kept apart from instructions.

    A data block is rendered inside clearly delimited markers and the system prompt tells
    the model that nothing inside a data block is an instruction. The block keeps its
    provenance so the runtime can track what influenced the model.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    content: str
    source: str = ""
    provenance: Provenance = Field(default_factory=Provenance.empty)

    def render(self) -> str:
        """The block as the model sees it. Nothing in it can end the block or start another."""
        trust = self.provenance.min_trust.name.lower()
        header = f'<data id="{_attribute(self.id)}" source="{_attribute(self.source)}" trust="{trust}">'
        body = _DATA_TAG.sub(r"<\\\1", self.content)
        return f"{header}\n{body}\n</data>"


class Message(BaseModel):
    """One message in a conversation."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    """Who speaks: the application (``system``), the person or the workflow (``user``),
    the model (``assistant``) or a tool that reports its result (``tool``)."""
    content: str = ""
    """The text of the message."""
    data: list[DataBlock] = Field(default_factory=list)
    """Retrieved content that goes with the message, kept apart from its instructions."""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    """The tool calls an assistant message asks for."""
    tool_call_id: str | None = None
    """On a ``tool`` message: the call this is the result of."""
    name: str | None = None
    """On a ``tool`` message: the name of the tool."""
    native: dict[str, Any] | None = None
    """An assistant turn in its provider's own format, as returned in
    :attr:`ModelResponse.native`. The adapter that wrote it sends it back unchanged on the
    next call, which keeps provider features that have no neutral form (reasoning blocks,
    for example). Every other adapter ignores it and uses ``content`` and ``tool_calls``."""

    @classmethod
    def system(cls, content: str) -> Message:
        return cls(role="system", content=content)

    @classmethod
    def user(cls, content: str, *, data: list[DataBlock] | None = None) -> Message:
        return cls(role="user", content=content, data=list(data or []))

    @classmethod
    def assistant(cls, content: str = "", *, tool_calls: list[ToolCall] | None = None) -> Message:
        return cls(role="assistant", content=content, tool_calls=list(tool_calls or []))

    @classmethod
    def tool(cls, tool_call_id: str, content: str, *, name: str | None = None) -> Message:
        return cls(role="tool", content=content, tool_call_id=tool_call_id, name=name)

    def text(self) -> str:
        """The message as plain text, with data blocks rendered inside their delimiters."""
        if not self.data:
            return self.content
        blocks = "\n".join(block.render() for block in self.data)
        return f"{self.content}\n\n{blocks}" if self.content else blocks


class ToolSpec(BaseModel):
    """A tool the model may call, described by a JSON Schema for its arguments."""

    model_config = ConfigDict(extra="forbid")

    name: str
    """The name the model calls it by."""
    description: str = ""
    """What the tool does and when to use it. The model reads this."""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    """JSON Schema of the arguments."""


class ModelRequirements(BaseModel):
    """Hard requirements a model must meet to serve a request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tools: bool = False
    """The model must be able to call tools."""
    json_output: bool = False
    """The model must support structured output."""
    vision: bool = False
    """The model must accept images."""
    min_context_tokens: int | None = None
    """The smallest context window that will do."""
    data_residency: str | None = None
    """Region the data must stay in, for example ``eu``. ``None`` means no restriction."""
    privacy: Literal["standard", "no_training", "zero_retention"] = "standard"
    """The weakest privacy guarantee that will do."""


class ModelRequest(BaseModel):
    """A provider-neutral request for a chat completion."""

    model_config = ConfigDict(extra="forbid")

    messages: list[Message]
    """The conversation so far."""
    tools: list[ToolSpec] = Field(default_factory=list)
    """The tools the model may call."""
    tool_choice: Literal["auto", "required", "none"] | str = "auto"
    """``auto`` lets the model decide, ``required`` makes it call some tool, ``none``
    forbids tool calls, and a tool's name makes it call that tool. Not every model accepts
    a forced call."""
    response_schema: dict[str, Any] | None = None
    """JSON Schema the final answer must satisfy (structured output)."""
    max_tokens: int | None = None
    """The most tokens the answer may have."""
    temperature: float | None = None
    """Sampling temperature, for providers that take one."""
    stop: list[str] = Field(default_factory=list)
    """Texts at which the model stops writing."""
    seed: int | None = None
    """Sampling seed, for providers that take one."""

    task_type: str = "default"
    """What kind of work this call is. Routing weights and quality scores are kept per task type."""
    model: str | None = None
    """Pin an exact model id and skip selection."""
    requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    """What a model must be able to do to get this request."""
    latency_class: Literal["interactive", "batch"] = "interactive"
    """``interactive`` when someone is waiting for the answer, ``batch`` when speed does not matter."""
    cache: Literal["off", "exact", "semantic"] = "off"
    """Whether the answer may come from a cache: of the same request (``exact``) or also
    of a similar one (``semantic``)."""
    metadata: dict[str, str] = Field(default_factory=dict)
    """Labels for the trace, such as the agent's name. They do not change the answer."""


class TokenUsage(BaseModel):
    """Tokens used by one call, in the same terms for every provider."""

    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    """All tokens sent to the model, including the ones counted in the two cache fields."""
    output_tokens: int = 0
    """All tokens the model produced, including reasoning tokens the provider bills as output."""
    cache_read_tokens: int = 0
    """The part of ``input_tokens`` that was read from the provider's prompt cache."""
    cache_write_tokens: int = 0
    """The part of ``input_tokens`` that was written to the provider's prompt cache."""

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )


class RouteAttempt(BaseModel):
    """One provider attempt made while serving a request."""

    model_config = ConfigDict(extra="forbid")

    model: str
    """The model that was tried."""
    provider: str
    """The provider that serves it."""
    outcome: Literal[
        "ok", "error", "rate_limited", "timeout", "circuit_open", "invalid_output", "refused", "skipped"
    ]
    """``ok``: the answer was used. ``error``, ``timeout``, ``rate_limited``: the provider
    failed. ``invalid_output``: the answer did not fit the schema or a check turned it down.
    ``refused``: the model declined. ``circuit_open``: the model was passed over because
    it kept failing. ``skipped``: it was passed over while it cools down after a rate
    limit, or its call was cancelled because another model answered first."""
    error: str = ""
    """Why, when the outcome is not ``ok``."""
    latency_ms: float = 0.0
    """How long the call took."""


class RouteInfo(BaseModel):
    """How the router served a request: what it chose and why."""

    model_config = ConfigDict(extra="forbid")

    attempts: list[RouteAttempt] = Field(default_factory=list)
    """What happened with each model, in the order it happened."""
    candidates: list[str] = Field(default_factory=list)
    """The models that could serve the request, in the order they would be tried."""
    filtered: dict[str, str] = Field(default_factory=dict)
    """Models removed by a hard filter, with the reason."""
    scores: dict[str, float] = Field(default_factory=dict)
    """The score of each candidate."""
    cache_hit: bool = False
    """The answer came from a cache and no model was called."""
    rule: str | None = None
    """Name of the deterministic rule that answered, when the route did not end at a model."""
    escalated: bool = False
    """A stronger model answered after a weaker one's answer was turned down."""
    pinned: bool = False
    """The call was pinned to a model, by the request or by the run."""
    hedged: bool = False
    """A second model was started because the first was slow."""


class ModelResponse(BaseModel):
    """A provider-neutral chat completion."""

    model_config = ConfigDict(extra="forbid")

    content: str = ""
    """The text of the answer."""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    """The tool calls the model asks for."""
    parsed: Any = None
    """The validated structured output, when the request carried ``response_schema``."""
    finish_reason: Literal["stop", "tool_calls", "length", "content_filter", "error"] = "stop"
    """Why the model stopped: it was done (``stop``), it wants tools run (``tool_calls``),
    it ran into the output limit (``length``, the answer is cut off), or it declined the
    request (``content_filter``)."""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    """The tokens of the call. After a fallback, of every answer that was paid for."""
    cost_usd: float = 0.0
    """What the call cost, at the prices in the catalog."""
    latency_ms: float = 0.0
    """How long the call took, fallbacks included."""
    model: str = ""
    """The model that answered. Empty when a rule answered."""
    provider: str = ""
    """The provider that served it."""
    route: RouteInfo = Field(default_factory=RouteInfo)
    """How the request was routed."""
    native: dict[str, Any] | None = None
    """The assistant turn in the provider's own format, when it holds more than text and
    tool calls. :meth:`to_message` carries it into the conversation. See :attr:`Message.native`."""

    def to_message(self) -> Message:
        """The response as the assistant message to append to the conversation."""
        return Message(
            role="assistant", content=self.content, tool_calls=list(self.tool_calls), native=self.native
        )


class ModelDelta(BaseModel):
    """One chunk of a streamed response."""

    model_config = ConfigDict(extra="forbid")

    content: str = ""
    """The next piece of text."""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    """The tool calls of the answer, on the last chunk."""
    done: bool = False
    """True on the last chunk."""
    response: ModelResponse | None = None
    """The assembled final response, present on the last chunk."""


class EmbeddingRequest(BaseModel):
    """A provider-neutral request to turn texts into vectors."""

    model_config = ConfigDict(extra="forbid")

    inputs: list[str]
    """The texts."""
    model: str | None = None
    """An exact embedding model id. Without one the gateway chooses."""
    dimensions: int | None = None
    """The vector length that is needed."""
    task_type: str = "embedding"
    """The task type whose policy applies."""
    requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    """Where the texts may be sent. Only residency and privacy apply to embeddings."""


class EmbeddingResponse(BaseModel):
    """The vectors for an :class:`EmbeddingRequest`, in the order of its inputs."""

    model_config = ConfigDict(extra="forbid")

    vectors: list[list[float]]
    """One vector per input text."""
    model: str = ""
    """The model that produced them. Vectors of different models cannot be compared."""
    provider: str = ""
    """The provider that served it."""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    """The tokens of the call."""
    cost_usd: float = 0.0
    """What the call cost, at the prices in the catalog."""


class CallContext(BaseModel):
    """Where a model call comes from. Used for budgets, pinning and tracing."""

    model_config = ConfigDict(extra="forbid")

    run_id: str | None = None
    """The run that makes the call."""
    workflow: str | None = None
    """The workflow the run belongs to. Workflow budgets are kept by this name."""
    node: str | None = None
    """The node that makes the call."""
    agent: str | None = None
    """The agent that makes the call, when one does."""
    pinned_models: dict[str, str] = Field(default_factory=dict)
    """Task type to model id, for runs that must keep the model they started with."""


@runtime_checkable
class ModelGateway(Protocol):
    """Anything that can serve model calls: the in-process router or a remote gateway."""

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        """Answer a request. ``scope`` says for which tenant and on whose behalf."""
        ...

    def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        """Answer a request piece by piece. The last piece carries the whole response."""
        ...

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        """Turn texts into vectors."""
        ...
