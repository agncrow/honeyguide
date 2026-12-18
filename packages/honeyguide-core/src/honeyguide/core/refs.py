"""References to context that travel in handoffs and proposals instead of copies."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["ContextRef"]


class ContextRef(BaseModel):
    """A pointer to a piece of context: a memory item, a record, a blob or an earlier run.

    Handoffs and action proposals carry references so that large or sensitive context is
    read again, under the receiver's own access checks, and never copied around.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(min_length=1)
    """What is referenced, for example ``memory``, ``record``, ``run`` or ``document``."""
    ref: str = Field(min_length=1)
    """The identifier, for example ``mem_...`` or ``crm:Lead/00Q1``."""
    note: str = ""

    def __str__(self) -> str:
        return f"{self.kind}:{self.ref}"
