"""The model interface: one request and response shape for every provider.

These types are the contract between agents and whatever serves model calls. In phase 1
that is the in-process router from ``honeyguide-routing``; in phase 2 it can be a gateway
service. Both implement :class:`ModelGateway`, and agents do not know which one they talk to.
"""

from __future__ import annotations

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
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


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
        trust = self.provenance.min_trust.name.lower()
        header = f'<data id="{self.id}" source="{self.source}" trust="{trust}">'
        body = self.content.replace("</data>", "<\\/data>")
        return f"{header}\n{body}\n</data>"


class Message(BaseModel):
    """One message in a conversation."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    data: list[DataBlock] = Field(default_factory=list)
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None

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
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class ModelRequirements(BaseModel):
    """Hard requirements a model must meet to serve a request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tools: bool = False
    json_output: bool = False
    vision: bool = False
    min_context_tokens: int | None = None
    data_residency: str | None = None
    """Region the data must stay in, for example ``eu``. ``None`` means no restriction."""
    privacy: Literal["standard", "no_training", "zero_retention"] = "standard"


class ModelRequest(BaseModel):
    """A provider-neutral request for a chat completion."""

    model_config = ConfigDict(extra="forbid")

    messages: list[Message]
    tools: list[ToolSpec] = Field(default_factory=list)
    tool_choice: Literal["auto", "required", "none"] | str = "auto"
    response_schema: dict[str, Any] | None = None
    """JSON Schema the final answer must satisfy (structured output)."""
    max_tokens: int | None = None
    temperature: float | None = None
    stop: list[str] = Field(default_factory=list)
    seed: int | None = None

    task_type: str = "default"
    """What kind of work this call is. Routing weights and quality scores are kept per task type."""
    model: str | None = None
    """Pin an exact model id and skip selection."""
    requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    latency_class: Literal["interactive", "batch"] = "interactive"
    cache: Literal["off", "exact", "semantic"] = "off"
    metadata: dict[str, str] = Field(default_factory=dict)


class TokenUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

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
    provider: str
    outcome: Literal["ok", "error", "rate_limited", "timeout", "circuit_open", "invalid_output", "skipped"]
    error: str = ""
    latency_ms: float = 0.0


class RouteInfo(BaseModel):
    """How the router served a request: what it chose and why."""

    model_config = ConfigDict(extra="forbid")

    attempts: list[RouteAttempt] = Field(default_factory=list)
    candidates: list[str] = Field(default_factory=list)
    filtered: dict[str, str] = Field(default_factory=dict)
    """Models removed by a hard filter, with the reason."""
    scores: dict[str, float] = Field(default_factory=dict)
    cache_hit: bool = False
    rule: str | None = None
    """Name of the deterministic rule that answered, when the route did not end at a model."""
    escalated: bool = False
    pinned: bool = False
    hedged: bool = False


class ModelResponse(BaseModel):
    """A provider-neutral chat completion."""

    model_config = ConfigDict(extra="forbid")

    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    parsed: Any = None
    """The validated structured output, when the request carried ``response_schema``."""
    finish_reason: Literal["stop", "tool_calls", "length", "content_filter", "error"] = "stop"
    usage: TokenUsage = Field(default_factory=TokenUsage)
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    model: str = ""
    provider: str = ""
    route: RouteInfo = Field(default_factory=RouteInfo)

    def to_message(self) -> Message:
        return Message.assistant(self.content, tool_calls=list(self.tool_calls))


class ModelDelta(BaseModel):
    """One chunk of a streamed response."""

    model_config = ConfigDict(extra="forbid")

    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    done: bool = False
    response: ModelResponse | None = None
    """The assembled final response, present on the last chunk."""


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: list[str]
    model: str | None = None
    dimensions: int | None = None
    task_type: str = "embedding"
    requirements: ModelRequirements = Field(default_factory=ModelRequirements)


class EmbeddingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vectors: list[list[float]]
    model: str = ""
    provider: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    cost_usd: float = 0.0


class CallContext(BaseModel):
    """Where a model call comes from. Used for budgets, pinning and tracing."""

    model_config = ConfigDict(extra="forbid")

    run_id: str | None = None
    workflow: str | None = None
    node: str | None = None
    agent: str | None = None
    pinned_models: dict[str, str] = Field(default_factory=dict)
    """Task type to model id, for runs that must keep the model they started with."""


@runtime_checkable
class ModelGateway(Protocol):
    """Anything that can serve model calls: the in-process router or a remote gateway."""

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse: ...

    def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]: ...

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse: ...
