"""Contracts for memory and retrieval.

The implementation lives in ``honeyguide-context``. These types are in the core package so
that agents and the runtime can ask for context without depending on a particular store.
"""

from __future__ import annotations

import enum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .llm import DataBlock
from .provenance import Provenance, TrustLevel
from .refs import ContextRef
from .scope import Scope

__all__ = [
    "ContextBundle",
    "ContextItem",
    "ContextProvider",
    "ContextQuery",
    "LookupSpec",
    "MemoryLayer",
    "MemoryWrite",
    "MemoryWriteResult",
]


class MemoryLayer(enum.StrEnum):
    """The six kinds of memory. Each changes at a different speed and lives in a different place."""

    WORKING = "working"
    """The current run's state. Lives in the journal."""
    EPISODIC = "episodic"
    """Past runs, decisions and outcomes. Append-only."""
    SEMANTIC = "semantic"
    """Documents and notes, searchable by keyword and by embedding."""
    PRECOMPUTED = "precomputed"
    """Summaries computed ahead of time, with a TTL and invalidation on source events."""
    PROCEDURAL = "procedural"
    """Playbooks, policies and prompts. Versioned and released like code."""
    JUST_IN_TIME = "just_in_time"
    """Volatile facts read live from the system of record right before a decision."""


class LookupSpec(BaseModel):
    """A live structured lookup to include in assembled context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector: str
    object_type: str
    record_id: str
    fields: tuple[str, ...] = ()


class ContextQuery(BaseModel):
    """What an agent wants to know before it decides."""

    model_config = ConfigDict(extra="forbid")

    text: str = ""
    layers: tuple[MemoryLayer, ...] = (MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED, MemoryLayer.EPISODIC)
    account_id: str | None = None
    subject_id: str | None = None
    top_k: int = Field(default=8, ge=1, le=200)
    token_budget: int = Field(default=2000, ge=1)
    min_trust: TrustLevel | None = None
    """Drop items below this trust level before they reach the model."""
    filters: dict[str, str] = Field(default_factory=dict)
    lookups: tuple[LookupSpec, ...] = ()
    include_stale: bool = False


class ContextItem(BaseModel):
    """One piece of context, with its source, age and provenance."""

    model_config = ConfigDict(extra="forbid")

    id: str
    layer: MemoryLayer
    content: str
    source: str = ""
    """Citation: where this came from, for example a document URI or ``crm:Account/001``."""
    title: str = ""
    score: float = 0.0
    tokens: int = 0
    created_at: float | None = None
    stale: bool = False
    provenance: Provenance = Field(default_factory=Provenance.empty)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def ref(self) -> ContextRef:
        return ContextRef(
            kind="memory" if self.layer is not MemoryLayer.JUST_IN_TIME else "record", ref=self.id
        )

    def to_data_block(self) -> DataBlock:
        return DataBlock(id=self.id, content=self.content, source=self.source, provenance=self.provenance)


class ContextBundle(BaseModel):
    """The context assembled for one model call: ranked, trimmed to a token budget, cited."""

    model_config = ConfigDict(extra="forbid")

    items: list[ContextItem] = Field(default_factory=list)
    tokens: int = 0
    truncated: bool = False
    dropped: int = 0
    """Items removed by the token budget or by de-duplication."""
    diagnostics: dict[str, Any] = Field(default_factory=dict)

    @property
    def provenance(self) -> Provenance:
        return Provenance.merge(*(item.provenance for item in self.items))

    def to_data_blocks(self) -> list[DataBlock]:
        return [item.to_data_block() for item in self.items]

    def refs(self) -> list[ContextRef]:
        return [item.ref() for item in self.items]

    def citations(self) -> list[str]:
        return [item.source for item in self.items if item.source]


class MemoryWrite(BaseModel):
    """A proposal to add or replace a memory item. Memory writes are governed like actions."""

    model_config = ConfigDict(extra="forbid")

    layer: Literal[MemoryLayer.EPISODIC, MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED] = MemoryLayer.SEMANTIC
    content: str = Field(min_length=1)
    key: str | None = None
    """Stable key. Writing the same key again creates a new version of the item."""
    title: str = ""
    source: str = ""
    account_id: str | None = None
    subject_id: str | None = None
    """The person or entity this item is about, for per-subject erasure."""
    acl: tuple[str, ...] = ()
    """Identities allowed to read the item (``user:..``, ``role:..``, ``group:..``). Empty means the whole tenant."""
    ttl_seconds: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemoryWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted: bool
    item_id: str | None = None
    version: int | None = None
    quarantined: bool = False
    """True when the item was stored but held back from retrieval until reviewed."""
    reasons: list[str] = Field(default_factory=list)


@runtime_checkable
class ContextProvider(Protocol):
    """What the runtime needs from a memory system."""

    async def assemble(self, query: ContextQuery, *, scope: Scope) -> ContextBundle:
        """Assemble context for one model call, applying access filters before retrieval."""
        ...

    async def remember(
        self, write: MemoryWrite, *, scope: Scope, provenance: Provenance, origin: str = ""
    ) -> MemoryWriteResult:
        """Validate and store a memory item, attributed to ``origin`` and labelled with ``provenance``."""
        ...
