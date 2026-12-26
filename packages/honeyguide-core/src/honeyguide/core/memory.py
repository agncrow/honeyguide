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
    """The name of the connector, as given to the memory component."""
    object_type: str
    record_id: str
    fields: tuple[str, ...] = ()
    """The fields to read. Empty means every field."""


class ContextQuery(BaseModel):
    """What an agent wants to know before it decides."""

    model_config = ConfigDict(extra="forbid")

    text: str = ""
    """What to look for. Without text the newest matching items are returned."""
    layers: tuple[MemoryLayer, ...] = (MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED, MemoryLayer.EPISODIC)
    """Where to look. Add ``MemoryLayer.PROCEDURAL`` to include playbooks."""
    account_id: str | None = None
    """Limit the search to one customer account. Defaults to the account of the scope."""
    subject_id: str | None = None
    """Only items about this person or entity."""
    top_k: int = Field(default=8, ge=1, le=200)
    """The most items to retrieve. Live lookups do not count."""
    token_budget: int = Field(default=2000, ge=1)
    """The most tokens the bundle may hold."""
    min_trust: TrustLevel | None = None
    """Drop items below this trust level before they reach the model."""
    filters: dict[str, str] = Field(default_factory=dict)
    """Values an item must have: ``key``, ``source``, or any name from its metadata."""
    lookups: tuple[LookupSpec, ...] = ()
    """Records to read live from a system of record and place first in the bundle."""
    include_stale: bool = False
    """Also return items past their time to live or invalidated, marked ``stale``."""


class ContextItem(BaseModel):
    """One piece of context, with its source, age and provenance."""

    model_config = ConfigDict(extra="forbid")

    id: str
    layer: MemoryLayer
    content: str
    """The passage: one chunk of a document, a whole playbook, or a rendered record."""
    source: str = ""
    """Citation: where this came from, for example a document URI or ``crm:Account/001``."""
    title: str = ""
    score: float = 0.0
    """The rank score. Comparable within one bundle only."""
    tokens: int = 0
    created_at: float | None = None
    stale: bool = False
    """True when the item is past its time to live or was invalidated."""
    provenance: Provenance = Field(default_factory=Provenance.empty)
    """Every source that influenced the content, each with its trust level."""
    metadata: dict[str, Any] = Field(default_factory=dict)
    """The item's own metadata, plus a ``memory`` entry with its id, version, key and ranks."""

    def ref(self) -> ContextRef:
        """A reference to this item, for the evidence of a proposal or a handoff."""
        return ContextRef(
            kind="memory" if self.layer is not MemoryLayer.JUST_IN_TIME else "record", ref=self.id
        )

    def to_data_block(self) -> DataBlock:
        """The item as a data block for a model call, with its source and labels."""
        return DataBlock(id=self.id, content=self.content, source=self.source, provenance=self.provenance)


class ContextBundle(BaseModel):
    """The context assembled for one model call: ranked, trimmed to a token budget, cited."""

    model_config = ConfigDict(extra="forbid")

    items: list[ContextItem] = Field(default_factory=list)
    """Live lookups first, then the retrieved items, best first."""
    tokens: int = 0
    """The tokens the items use."""
    truncated: bool = False
    """True when at least one item did not fit the token budget."""
    dropped: int = 0
    """Items removed by the token budget or by de-duplication."""
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    """What the retrieval did: search engines, candidate counts, flagged items, missing lookups."""

    @property
    def provenance(self) -> Provenance:
        """The labels of everything in the bundle."""
        return Provenance.merge(*(item.provenance for item in self.items))

    def to_data_blocks(self) -> list[DataBlock]:
        """The items as data blocks for a model call."""
        return [item.to_data_block() for item in self.items]

    def refs(self) -> list[ContextRef]:
        """References to the items, for the evidence of a proposal."""
        return [item.ref() for item in self.items]

    def citations(self) -> list[str]:
        """The sources of the items, in order."""
        return [item.source for item in self.items if item.source]


class MemoryWrite(BaseModel):
    """A proposal to add or replace a memory item. Memory writes are governed like actions."""

    model_config = ConfigDict(extra="forbid")

    layer: Literal[MemoryLayer.EPISODIC, MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED] = MemoryLayer.SEMANTIC
    content: str = Field(min_length=1)
    key: str | None = None
    """Stable key. Writing the same key again creates a new version of the item.

    Every account has items of its own: a write for one account does not replace what
    another account, or the whole tenant, has under the same key.
    """
    title: str = ""
    source: str = ""
    """The citation shown with the item, for example ``kb:refunds`` or ``crm:Lead/L1``."""
    account_id: str | None = None
    """The customer account the item belongs to. Defaults to the account of the scope."""
    subject_id: str | None = None
    """The person or entity this item is about, for per-subject erasure."""
    acl: tuple[str, ...] = ()
    """Identities allowed to read the item (``user:..``, ``role:..``, ``group:..``). Empty means the whole tenant."""
    ttl_seconds: float | None = None
    """After this many seconds the item is stale and no longer retrieved."""
    metadata: dict[str, Any] = Field(default_factory=dict)
    """Your own values. A query can filter on them. The name ``memory`` is reserved."""


class MemoryWriteResult(BaseModel):
    """What became of a memory write. A refused write is a result, not an exception."""

    model_config = ConfigDict(extra="forbid")

    accepted: bool
    """False when the write was invalid or refused. Nothing was stored then."""
    item_id: str | None = None
    version: int | None = None
    """The version the write created under its key."""
    quarantined: bool = False
    """True when the item was stored but held back from retrieval until reviewed."""
    reasons: list[str] = Field(default_factory=list)
    """Why the write was refused or held back."""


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
