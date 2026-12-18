"""The handoff contract: typed messages between agents.

When one agent hands work to another it sends a :class:`Handoff` subclass: a pydantic
model with a schema version that carries references to context, not copies of it.

Two things never travel in a handoff: the tenant and the principal. The runtime injects
both from the authenticated request that started the run. A handoff type that declares
such a field is rejected when the class is defined.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from .errors import ConfigurationError, ValidationFailedError
from .provenance import Provenance
from .refs import ContextRef

__all__ = ["FORBIDDEN_HANDOFF_FIELDS", "Handoff", "HandoffEnvelope"]

FORBIDDEN_HANDOFF_FIELDS = frozenset(
    {
        "tenant",
        "tenant_id",
        "principal",
        "principal_id",
        "scope",
        "acting_as",
        "on_behalf_of",
        "impersonate",
    }
)


class Handoff(BaseModel):
    """Base class for typed handoff payloads.

    Subclass it and add the fields the receiving agent needs::

        class QualifiedLead(Handoff):
            schema_version: ClassVar[str] = "1"
            lead_id: str
            score: int
            segment: Literal["smb", "mid_market", "enterprise"]

    Change ``schema_version`` whenever the meaning or shape of the payload changes, and
    override :meth:`upgrade` to accept payloads written by older versions.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: ClassVar[str] = "1"

    context_refs: tuple[ContextRef, ...] = ()
    """References to the context the receiver should load. Never inline large context."""
    reason: str = ""

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        forbidden = FORBIDDEN_HANDOFF_FIELDS.intersection(cls.model_fields)
        if forbidden:
            raise ConfigurationError(
                f"handoff type {cls.__name__} declares {sorted(forbidden)}: tenant and principal never "
                "travel in a handoff, the runtime injects them from the authenticated request"
            )

    @classmethod
    def schema_name(cls) -> str:
        return f"{cls.__module__}.{cls.__qualname__}"

    @classmethod
    def upgrade(cls, payload: dict[str, Any], from_version: str) -> dict[str, Any]:
        """Convert a payload written with an older ``schema_version``. Override to support migration."""
        raise ValidationFailedError(
            f"handoff {cls.__name__} has schema version {cls.schema_version} "
            f"but the payload was written with version {from_version}"
        )

    def envelope(self, *, source: str, target: str, provenance: Provenance | None = None) -> HandoffEnvelope:
        return HandoffEnvelope(
            schema_name=type(self).schema_name(),
            schema_version=type(self).schema_version,
            source=source,
            target=target,
            payload=self.model_dump(mode="json"),
            provenance=provenance or Provenance.empty(),
        )


class HandoffEnvelope(BaseModel):
    """A handoff as it is stored in the journal and delivered to the receiving node."""

    model_config = ConfigDict(extra="forbid")

    schema_name: str
    schema_version: str
    source: str
    target: str
    payload: dict[str, Any] = Field(default_factory=dict)
    provenance: Provenance = Field(default_factory=Provenance.empty)

    def open(self, expected: type[Handoff]) -> Handoff:
        """Validate the payload against the type the receiver declared."""
        payload = dict(self.payload)
        if self.schema_name != expected.schema_name():
            raise ValidationFailedError(
                f"node {self.target!r} accepts {expected.schema_name()} but received {self.schema_name}"
            )
        if self.schema_version != expected.schema_version:
            payload = expected.upgrade(payload, self.schema_version)
        try:
            return expected.model_validate(payload)
        except Exception as exc:
            raise ValidationFailedError(f"invalid handoff payload for {expected.__name__}: {exc}") from exc
