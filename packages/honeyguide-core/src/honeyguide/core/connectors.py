"""The connector contract: how Honeyguide reads from and writes to an external system.

Agents never hold a connector. Reads go through ``ctx.lookup`` (journaled, labelled) and
writes go through the action plane, which is the only component that calls
:meth:`Connector.update`, :meth:`Connector.create`, :meth:`DeleteConnector.delete` or
:meth:`CallConnector.call`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .provenance import Label, Provenance, TrustLevel
from .scope import Scope

__all__ = [
    "CallConnector",
    "Connector",
    "ConnectorCapabilities",
    "DeleteConnector",
    "FieldSpec",
    "ObjectSpec",
    "Record",
    "WriteReceipt",
]


class FieldSpec(BaseModel):
    """Schema of one field of an external object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    type: Literal["string", "text", "number", "boolean", "id", "datetime", "enum", "email"] = "string"
    writable: bool = False
    trust: TrustLevel = TrustLevel.TENANT_VERIFIED
    """Trust of the field's *content*. Free-text fields that outsiders can fill in (a web
    form's description box) should be ``EXTERNAL``."""
    values: tuple[str, ...] = ()
    """Allowed values for ``enum`` fields."""
    references: str | None = None
    """Object type an ``id`` field points to."""
    required: bool = False
    max_length: int | None = None


class ObjectSpec(BaseModel):
    """Schema of one external object type."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    fields: dict[str, FieldSpec] = Field(default_factory=dict)

    @classmethod
    def of(cls, name: str, *fields: FieldSpec) -> ObjectSpec:
        return cls(name=name, fields={f.name: f for f in fields})

    def writable_fields(self) -> frozenset[str]:
        return frozenset(name for name, spec in self.fields.items() if spec.writable)

    def field_trust(self, field: str) -> TrustLevel:
        spec = self.fields.get(field)
        return spec.trust if spec is not None else TrustLevel.EXTERNAL


class Record(BaseModel):
    """A record read from an external system, with the version it had when it was read."""

    model_config = ConfigDict(extra="forbid")

    object_type: str
    id: str
    fields: dict[str, Any] = Field(default_factory=dict)
    version: str
    """Opaque version token (a counter, an ETag or a modification stamp). Conditional
    writes send it back so the target can refuse the write if the record changed."""
    updated_at: float | None = None

    def get(self, field: str, default: Any = None) -> Any:
        return self.fields.get(field, default)

    def provenance(
        self, connector: str, spec: ObjectSpec | None = None, fields: Iterable[str] | None = None
    ) -> Provenance:
        """Labels for the given fields (all fields by default), using the schema's trust levels."""
        names = list(fields) if fields is not None else list(self.fields)
        labels = []
        for name in names:
            trust = spec.field_trust(name) if spec is not None else TrustLevel.TENANT_VERIFIED
            labels.append(Label(source=f"{connector}:{self.object_type}/{self.id}#{name}", trust=trust))
        return Provenance(labels=tuple(labels))


class WriteReceipt(BaseModel):
    """What the target reported after a write."""

    model_config = ConfigDict(extra="forbid")

    object_type: str
    id: str
    version: str
    changed_fields: list[str] = Field(default_factory=list)
    created: bool = False
    idempotent_replay: bool = False
    """True when the target recognised the idempotency key and returned the original result."""
    output: Any = None
    """What the target answered to a call, as JSON. ``None`` for record writes."""
    parts: list[WriteReceipt] = Field(default_factory=list)
    """For an action that writes several records: the receipt of each write made so far, in
    the order of the action's writes. Empty for an action that writes one record."""


class ConnectorCapabilities(BaseModel):
    """What safety mechanisms the target system offers. The action plane adapts to these."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    conditional_writes: bool = False
    """The target can refuse a write when the record version no longer matches."""
    idempotency_keys: bool = False
    """The target de-duplicates writes that carry the same idempotency key."""
    idempotency_lookup: bool = False
    """The target can report whether a given idempotency key was already applied."""
    version_kind: Literal["counter", "etag", "timestamp", "none"] = "none"
    version_resolution_seconds: float = 0.0
    """For timestamp versions: two edits closer together than this cannot be told apart."""


@runtime_checkable
class Connector(Protocol):
    """An adapter to one external system."""

    name: str
    capabilities: ConnectorCapabilities

    def object_spec(self, object_type: str) -> ObjectSpec | None:
        """Schema of an object type, or ``None`` if unknown."""
        ...

    async def read(
        self, scope: Scope, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        """Read one record. Raises ``NotFoundError`` if it does not exist."""
        ...

    async def query(
        self,
        scope: Scope,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        """Find records whose fields equal the given values."""
        ...

    async def update(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Apply field changes.

        Raises ``VersionConflictError`` if ``expected_version`` no longer matches,
        ``RateLimitedError``/``TransientError`` for retryable failures,
        ``UncertainOutcomeError`` when the outcome is unknown, and ``PermanentError`` when
        the target rejects the write.
        """
        ...

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Create a record. ``record_id`` lets the caller choose a deterministic id where supported."""
        ...

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        """Return the receipt of the write that carried ``key``, if the target remembers it."""
        ...


@runtime_checkable
class DeleteConnector(Connector, Protocol):
    """A connector that can also delete records.

    The action plane previews a delete like any other write: it reads the record, shows the
    values that will be gone, and binds the approval to that version of the record. After a
    lost response it reads the record again: a record that is gone was deleted.
    """

    async def delete(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Delete one record.

        Raises ``NotFoundError`` if the record does not exist, ``VersionConflictError`` if
        ``expected_version`` no longer matches, ``RateLimitedError``/``TransientError`` for
        retryable failures, ``UncertainOutcomeError`` when the outcome is unknown, and
        ``PermanentError`` when the target refuses the delete.
        """
        ...


@runtime_checkable
class CallConnector(Connector, Protocol):
    """A connector that also takes calls: writes that leave no record to read back.

    A tool on an MCP server is a call. The action plane governs a call like any other write
    (policy, approval of the exact arguments, guards, the ledger), but it cannot read the
    result back, so a call whose outcome is unknown goes to a person unless the target
    de-duplicates by idempotency key.
    """

    async def call(
        self,
        scope: Scope,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Run ``operation`` with ``arguments``. The receipt's ``output`` holds the answer.

        Raises ``RateLimitedError``/``TransientError`` only when the call was certainly not
        run, ``UncertainOutcomeError`` when it may have been, and ``PermanentError`` when
        the target refused it.
        """
        ...
