"""Provenance labels: where a piece of data came from and how far it can be trusted.

Every value that enters a run from outside (a retrieved document, a CRM field, a tool
result, the user's request) gets a :class:`Label`. Labels accumulate into a
:class:`Provenance` set that follows the data through steps and handoffs and is attached
to any action proposal the data influenced. The write-back policy can then say "no
outbound email if any input came from an external document" and enforce it in code.

This is containment by design, in the spirit of CaMeL (Debenedetti et al., 2025): the
framework assumes a model can be manipulated by text it reads and makes sure a
manipulated model still cannot cause harm.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["Label", "Labeled", "Provenance", "TrustLevel"]

T = TypeVar("T")


class TrustLevel(enum.IntEnum):
    """How far a source can be trusted. Higher is more trusted."""

    EXTERNAL = 0
    """Content authored outside the tenant: inbound email, web pages, uploaded documents,
    free-text fields that anyone can fill in. Assume an attacker wrote it."""

    USER = 1
    """Input from the authenticated principal of this run."""

    TENANT_VERIFIED = 2
    """Structured data from the tenant's system of record, or content the tenant has reviewed."""

    SYSTEM = 3
    """Framework and application configuration: prompts, playbooks, policies."""

    @classmethod
    def parse(cls, value: TrustLevel | int | str) -> TrustLevel:
        if isinstance(value, TrustLevel):
            return value
        if isinstance(value, int):
            return cls(value)
        return cls[value.strip().upper()]


class Label(BaseModel):
    """One source that influenced a value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(min_length=1)
    """Where the data came from, for example ``crm:Lead/00Q1#Description`` or ``doc:kb/42``."""

    trust: TrustLevel
    constrained: bool = False
    """True when the data passed through a constrained extraction (an enum, a number, a
    validated id) and therefore cannot carry free-text instructions."""

    flags: tuple[str, ...] = ()
    """Extra markers, for example ``injection_suspected`` set by a detector."""

    @field_validator("trust", mode="before")
    @classmethod
    def _parse_trust(cls, value: Any) -> Any:
        if isinstance(value, str):
            return TrustLevel.parse(value)
        return value

    @field_validator("flags", mode="before")
    @classmethod
    def _normalize_flags(cls, value: Any) -> Any:
        if isinstance(value, list | tuple | set | frozenset):
            return tuple(sorted({str(v) for v in value}))
        return value

    def sort_key(self) -> tuple[str, int, bool, tuple[str, ...]]:
        return (self.source, int(self.trust), self.constrained, self.flags)

    def as_constrained(self) -> Label:
        return self if self.constrained else self.model_copy(update={"constrained": True})


class Provenance(BaseModel):
    """An immutable, order-independent set of :class:`Label`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    labels: tuple[Label, ...] = ()

    @field_validator("labels", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        if value is None:
            return ()
        items: list[Label] = []
        for item in value:
            items.append(item if isinstance(item, Label) else Label.model_validate(item))
        unique = {label.sort_key(): label for label in items}
        return tuple(unique[key] for key in sorted(unique))

    # -- construction -----------------------------------------------------------------

    @classmethod
    def empty(cls) -> Provenance:
        return _EMPTY

    @classmethod
    def of(cls, *labels: Label) -> Provenance:
        return cls(labels=labels)

    @classmethod
    def single(
        cls, source: str, trust: TrustLevel | str, *, constrained: bool = False, flags: Iterable[str] = ()
    ) -> Provenance:
        return cls(
            labels=(
                Label(
                    source=source, trust=TrustLevel.parse(trust), constrained=constrained, flags=tuple(flags)
                ),
            )
        )

    @classmethod
    def merge(cls, *items: Provenance | None) -> Provenance:
        labels: list[Label] = []
        for item in items:
            if item is not None:
                labels.extend(item.labels)
        if not labels:
            return _EMPTY
        return cls(labels=tuple(labels))

    def union(self, other: Provenance | None) -> Provenance:
        if other is None or not other.labels:
            return self
        if not self.labels:
            return other
        return Provenance(labels=(*self.labels, *other.labels))

    def __or__(self, other: Provenance) -> Provenance:
        return self.union(other)

    def __bool__(self) -> bool:
        return bool(self.labels)

    def __len__(self) -> int:
        return len(self.labels)

    # -- queries ----------------------------------------------------------------------

    @property
    def min_trust(self) -> TrustLevel:
        """The lowest trust level present. An empty set is fully trusted (``SYSTEM``)."""
        if not self.labels:
            return TrustLevel.SYSTEM
        return min(label.trust for label in self.labels)

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(label.source for label in self.labels)

    @property
    def flags(self) -> frozenset[str]:
        return frozenset(flag for label in self.labels for flag in label.flags)

    def with_trust(self, trust: TrustLevel | str) -> tuple[Label, ...]:
        level = TrustLevel.parse(trust)
        return tuple(label for label in self.labels if label.trust == level)

    def has(self, trust: TrustLevel | str, *, constrained: bool | None = None) -> bool:
        """True if any label has exactly this trust level (optionally also matching ``constrained``)."""
        for label in self.with_trust(trust):
            if constrained is None or label.constrained == constrained:
                return True
        return False

    def has_untrusted_text(self) -> bool:
        """True if free text from an external source is present.

        This is the condition most injection policies care about: external content that was
        *not* reduced to a constrained value could contain instructions.
        """
        return self.has(TrustLevel.EXTERNAL, constrained=False)

    def has_flag(self, flag: str) -> bool:
        return flag in self.flags

    def constrained(self) -> Provenance:
        """The same sources, marked as having passed through a constrained extraction."""
        if not self.labels:
            return self
        return Provenance(labels=tuple(label.as_constrained() for label in self.labels))

    def flagged(self, flag: str) -> Provenance:
        if not self.labels:
            return self
        return Provenance(
            labels=tuple(label.model_copy(update={"flags": (*label.flags, flag)}) for label in self.labels)
        )

    def summary(self) -> dict[str, Any]:
        """A compact description for policies, logs and traces."""
        return {
            "min_trust": self.min_trust.name.lower(),
            "has_untrusted_text": self.has_untrusted_text(),
            "flags": sorted(self.flags),
            "sources": list(self.sources),
        }


_EMPTY = Provenance()


class Labeled(BaseModel, Generic[T]):
    """A value together with the provenance of the data it was derived from."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    value: T
    provenance: Provenance = Field(default_factory=Provenance.empty)

    def map(self, value: Any) -> Labeled[Any]:
        """Wrap a value derived from this one, keeping the labels."""
        return Labeled[Any](value=value, provenance=self.provenance)
