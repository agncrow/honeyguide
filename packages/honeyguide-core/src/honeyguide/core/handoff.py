"""The handoff contract: typed messages between agents.

When one agent hands work to another it sends a :class:`Handoff` subclass: a pydantic
model with a schema version that carries references to context, not copies of it.

Two things never travel in a handoff: the tenant and the principal. The runtime injects
both from the authenticated request that started the run. A handoff type that declares
such a field is rejected when the class is defined.

A handoff type can be declared ``constrained``: it then carries numbers, booleans, enums
and pattern-checked strings only. Free text that the sender read cannot travel in it, so
the receiver starts with the sender's sources marked as constrained. That is how an agent
that reads text from strangers passes its findings to an agent that may write.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.errors import PydanticUserError

from .errors import ConfigurationError, ValidationFailedError
from .provenance import Provenance
from .refs import ContextRef

__all__ = ["FORBIDDEN_HANDOFF_FIELDS", "MAX_CONSTRAINED_STRING", "Handoff", "HandoffEnvelope"]

MAX_CONSTRAINED_STRING = 128
"""The longest string that counts as a constrained value."""

_CONSTRAINED_FORMATS = frozenset({"date", "date-time", "time", "duration", "uuid"})
_BASE_FIELDS = ("context_refs", "reason")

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

    constrained: ClassVar[bool] = False
    """Set to ``True`` for a handoff that carries constrained values only::

        class QualifiedLead(Handoff):
            constrained: ClassVar[bool] = True
            lead_id: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=40)
            segment: Literal["smb", "mid_market", "enterprise"]
            score: int = Field(ge=0, le=100)

    Every field has to be a number, a boolean, an enum, a ``Literal`` or a string with an
    anchored ``pattern`` and a ``max_length`` of at most :data:`MAX_CONSTRAINED_STRING`,
    or a list or model made of those. ``reason`` and ``context_refs`` stay empty. The
    class is rejected when it is defined if a field can hold free text.

    In return the receiver's provenance marks the sender's sources as constrained: text
    written by a stranger that the sender read cannot have come along, so a write the
    receiver proposes does not count as influenced by free text from outside."""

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
        if cls.constrained:
            # A field may refer to a type that is defined further down. The check runs
            # again when the first handoff of this type is sent.
            with contextlib.suppress(PydanticUserError):
                cls.check_constrained()

    @classmethod
    def check_constrained(cls) -> None:
        """Raise unless every field of a constrained handoff type is a constrained value."""
        schema = cls.model_json_schema()
        free: list[str] = []
        for name, field_schema in schema.get("properties", {}).items():
            if name not in _BASE_FIELDS:
                free.extend(_free_text(field_schema, schema.get("$defs", {}), name))
        if free:
            raise ConfigurationError(
                f"handoff type {cls.__name__} is declared constrained, but {', '.join(free)} can hold "
                "free text. Use a number, a boolean, an enum, a Literal, or a string with an anchored "
                f"pattern and a max_length of at most {MAX_CONSTRAINED_STRING}"
            )

    @model_validator(mode="after")
    def _constrained_handoffs_carry_no_text(self) -> Handoff:
        if type(self).constrained and (self.reason or self.context_refs):
            raise ValueError("a constrained handoff carries no reason and no context references")
        return self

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
        provenance = provenance or Provenance.empty()
        if type(self).constrained:
            type(self).check_constrained()
            # Only constrained values are in the payload, so whatever the sender had read
            # reaches the receiver as constrained too.
            provenance = provenance.constrained()
        return HandoffEnvelope(
            schema_name=type(self).schema_name(),
            schema_version=type(self).schema_version,
            source=source,
            target=target,
            payload=self.model_dump(mode="json"),
            provenance=provenance,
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


def _free_text(schema: Any, defs: Mapping[str, Any], path: str) -> list[str]:
    """The paths in a JSON Schema at which a value could hold free text."""
    if not isinstance(schema, Mapping):
        return [path]
    if "$ref" in schema:
        return _free_text(defs.get(str(schema["$ref"]).rsplit("/", 1)[-1]), defs, path)
    if "enum" in schema or "const" in schema:
        return []
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return [found for option in schema[key] for found in _free_text(option, defs, path)]
    kind = schema.get("type")
    if kind in ("integer", "number", "boolean", "null"):
        return []
    if kind == "string":
        pattern = schema.get("pattern")
        anchored = isinstance(pattern, str) and pattern.startswith("^") and pattern.endswith("$")
        length = schema.get("maxLength")
        bounded = isinstance(length, int) and length <= MAX_CONSTRAINED_STRING
        return [] if (anchored and bounded) or schema.get("format") in _CONSTRAINED_FORMATS else [path]
    if kind == "array":
        found = [
            item for entry in schema.get("prefixItems", ()) for item in _free_text(entry, defs, f"{path}[]")
        ]
        if "items" in schema:
            found.extend(_free_text(schema["items"], defs, f"{path}[]"))
        elif "prefixItems" not in schema:
            found.append(f"{path}[]")
        return found
    if kind == "object":
        properties = schema.get("properties")
        if not isinstance(properties, Mapping) or schema.get("additionalProperties") not in (None, False):
            return [path]  # a table with keys of its own: the keys are free text
        return [
            found for name, entry in properties.items() for found in _free_text(entry, defs, f"{path}.{name}")
        ]
    return [path]
