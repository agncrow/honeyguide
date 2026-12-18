"""Who decides whether a memory write is stored.

A memory write is a proposal, like an action. Deterministic code looks at what is being
written, by whom, and where the data behind it came from, and then accepts it, holds it
for review, or refuses it. This is the defence against memory poisoning: text that an
agent read from an untrusted place cannot quietly become something every later run trusts.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.memory import MemoryLayer, MemoryWrite
from honeyguide.core.provenance import Provenance, TrustLevel
from honeyguide.core.scope import Scope

from .detect import Detection

__all__ = [
    "DefaultWritePolicy",
    "WriteDecision",
    "WriteEffect",
    "WritePolicy",
    "WriteRequest",
    "free_text_trust",
]


class WriteEffect(enum.StrEnum):
    ACCEPT = "accept"
    """Store the item and make it retrievable."""
    QUARANTINE = "quarantine"
    """Store the item but keep it out of retrieval until a reviewer releases it."""
    REJECT = "reject"
    """Do not store the item."""


class WriteRequest(BaseModel):
    """Everything a policy may look at when it decides about a write."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    write: MemoryWrite
    scope: Scope
    provenance: Provenance
    """Labels of the data that influenced the content."""
    detection: Detection = Field(default_factory=Detection)
    origin: str = ""
    replaces_version: int | None = None
    """The version this write would replace, when the key already exists."""


class WriteDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    effect: WriteEffect
    reasons: tuple[str, ...] = ()

    @classmethod
    def accept(cls) -> WriteDecision:
        return cls(effect=WriteEffect.ACCEPT)

    @classmethod
    def quarantine(cls, *reasons: str) -> WriteDecision:
        return cls(effect=WriteEffect.QUARANTINE, reasons=reasons)

    @classmethod
    def reject(cls, *reasons: str) -> WriteDecision:
        return cls(effect=WriteEffect.REJECT, reasons=reasons)


def free_text_trust(provenance: Provenance) -> TrustLevel:
    """The lowest trust among the labels that can carry free text.

    A label marked ``constrained`` went through an extraction that only lets an enum, a
    number or a validated id through, so it cannot carry instructions and is left out.
    Data with no free-text label at all counts as fully trusted.
    """
    levels = [label.trust for label in provenance.labels if not label.constrained]
    return min(levels) if levels else TrustLevel.SYSTEM


@runtime_checkable
class WritePolicy(Protocol):
    """Decides about one memory write. Must be deterministic and must not call a model."""

    def decide(self, request: WriteRequest) -> WriteDecision: ...


class DefaultWritePolicy:
    """A conservative starting policy for memory writes.

    * A write whose content a detector flagged is held for review.
    * With ``quarantine_untrusted`` every write influenced by free text from outside the
      tenant is held for review.
    * ``min_trust`` sets a floor per layer: a write influenced by free text below that
      trust level is held for review. Use it for layers that many later runs read, for
      example ``{MemoryLayer.PRECOMPUTED: TrustLevel.USER}``.
    * A layer in ``read_only_layers`` refuses every write.

    Anything else is accepted. An accepted item keeps the labels of the data behind it, so
    storing something never makes it more trusted.
    """

    def __init__(
        self,
        *,
        quarantine_flagged: bool = True,
        quarantine_untrusted: bool = False,
        min_trust: Mapping[MemoryLayer, TrustLevel] | None = None,
        read_only_layers: tuple[MemoryLayer, ...] = (),
    ) -> None:
        self.quarantine_flagged = quarantine_flagged
        self.quarantine_untrusted = quarantine_untrusted
        self.min_trust: dict[MemoryLayer, TrustLevel] = dict(min_trust or {})
        self.read_only_layers = tuple(read_only_layers)

    def decide(self, request: WriteRequest) -> WriteDecision:
        layer = request.write.layer
        if layer in self.read_only_layers:
            return WriteDecision.reject(f"the {layer.value} layer does not accept writes here")
        reasons: list[str] = []
        if self.quarantine_flagged and request.detection.suspected:
            rules = ", ".join(request.detection.rules)
            reasons.append(f"the content looks like a prompt injection ({rules})")
        if self.quarantine_untrusted and request.provenance.has_untrusted_text():
            reasons.append("free text from outside the tenant influenced this content")
        floor = self.min_trust.get(layer)
        if floor is not None:
            lowest = free_text_trust(request.provenance)
            if lowest < floor:
                reasons.append(
                    f"the {layer.value} layer needs {floor.name.lower()} trust or better, and "
                    f"{lowest.name.lower()} free text influenced this content"
                )
        if reasons:
            return WriteDecision.quarantine(*reasons)
        return WriteDecision.accept()
