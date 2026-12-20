"""A simulated CRM: a system of record you can break on purpose.

:class:`SimulatedCrm` implements the connector contract on top of the same database
Honeyguide uses, so it works in one process, across processes (the crash tests kill a
worker and resume in another) and in CI without any external service. It behaves like a
real CRM where that matters for write-back safety:

* records carry a version, and conditional writes and deletes are refused when it no
  longer matches;
* writes can carry an idempotency key, and a repeated key returns the original receipt;
* fields have a schema, and a write to an unknown or read-only field is rejected;
* every applied write is appended to an audit table, which is what the tests count to
  prove that a change was made exactly once.

Faults can be injected to reproduce what real systems do under stress: lost responses,
dropped requests, rate limits, transient and permanent errors, version conflicts, stale
reads and partial writes.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import content_hash, from_json, to_json
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import ConnectorCapabilities, FieldSpec, ObjectSpec, Record, WriteReceipt
from honeyguide.core.db import Database, Migration, MigrationSet, migrate
from honeyguide.core.errors import (
    ConfigurationError,
    NotFoundError,
    PermanentError,
    RateLimitedError,
    TransientError,
    VersionConflictError,
)
from honeyguide.core.ids import new_id
from honeyguide.core.provenance import TrustLevel
from honeyguide.core.scope import Scope

__all__ = [
    "DEFAULT_OBJECTS",
    "SIMCRM_MIGRATIONS",
    "Fault",
    "FaultKind",
    "SimWrite",
    "SimulatedCrm",
]

FaultKind = Literal[
    "latency",
    "transient_error",
    "rate_limit",
    "permanent_error",
    "version_conflict",
    "lost_response",
    "dropped_request",
    "partial_failure",
    "stale_read",
]

_ANY_OPERATION: frozenset[str] = frozenset({"latency", "transient_error", "rate_limit", "permanent_error"})
_WRITE_ONLY: frozenset[str] = frozenset(
    {"version_conflict", "lost_response", "dropped_request", "partial_failure"}
)
_READ_ONLY: frozenset[str] = frozenset({"stale_read"})

SIMCRM_MIGRATIONS = MigrationSet(
    package="simcrm",
    migrations=(
        Migration(
            version=1,
            name="simulated_crm",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_sim_records (
                    connector TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    object_type TEXT NOT NULL,
                    id TEXT NOT NULL,
                    fields {JSON} NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL,
                    prev_fields {JSON},
                    prev_version INTEGER,
                    prev_updated_at DOUBLE PRECISION,
                    PRIMARY KEY (connector, tenant_id, object_type, id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_sim_writes (
                    id {SERIAL},
                    connector TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    object_type TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    changes {JSON} NOT NULL,
                    idempotency_key TEXT,
                    version_before INTEGER,
                    version_after INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    replay INTEGER NOT NULL DEFAULT 0,
                    ts DOUBLE PRECISION NOT NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS hg_sim_writes_record
                ON hg_sim_writes (connector, tenant_id, object_type, record_id, id)
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_sim_idempotency (
                    connector TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    idem_key TEXT NOT NULL,
                    receipt {JSON} NOT NULL,
                    ts DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (connector, tenant_id, idem_key)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_sim_faults (
                    id {SERIAL},
                    connector TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT '*',
                    kind TEXT NOT NULL,
                    operation TEXT NOT NULL DEFAULT '*',
                    object_type TEXT,
                    record_id TEXT,
                    remaining INTEGER NOT NULL DEFAULT 1,
                    params {JSON} NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_sim_quota (
                    connector TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    window_start DOUBLE PRECISION NOT NULL,
                    used INTEGER NOT NULL,
                    PRIMARY KEY (connector, tenant_id)
                )
                """,
            ),
        ),
    ),
)

_SEGMENTS = ("smb", "mid_market", "enterprise")
_REGIONS = ("amer", "emea", "apac")
_EXTERNAL = TrustLevel.EXTERNAL

DEFAULT_OBJECTS: dict[str, ObjectSpec] = {
    spec.name: spec
    for spec in (
        ObjectSpec.of(
            "Lead",
            # Whatever a stranger typed into a web form is external, free text.
            FieldSpec(name="FirstName", trust=_EXTERNAL),
            FieldSpec(name="LastName", trust=_EXTERNAL),
            FieldSpec(name="Company", trust=_EXTERNAL),
            FieldSpec(name="Title", trust=_EXTERNAL),
            FieldSpec(name="Email", type="email", trust=_EXTERNAL),
            FieldSpec(name="Website", trust=_EXTERNAL),
            FieldSpec(name="Description", type="text", trust=_EXTERNAL),
            FieldSpec(
                name="Country",
                type="enum",
                trust=_EXTERNAL,
                values=("US", "CA", "GB", "DE", "FR", "IN", "SG", "AU", "JP", "BR"),
            ),
            FieldSpec(name="EmployeeCount", type="number", trust=_EXTERNAL),
            FieldSpec(name="AnnualRevenue", type="number", trust=_EXTERNAL),
            FieldSpec(
                name="LeadSource", type="enum", values=("web", "referral", "event", "partner", "outbound")
            ),
            FieldSpec(
                name="Status",
                type="enum",
                writable=True,
                values=("new", "working", "qualified", "unqualified", "converted"),
            ),
            FieldSpec(name="OwnerId", type="id", writable=True, references="User"),
            FieldSpec(name="Segment", type="enum", writable=True, values=_SEGMENTS),
            FieldSpec(name="Region", type="enum", writable=True, values=_REGIONS),
            FieldSpec(name="Rating", type="enum", writable=True, values=("hot", "warm", "cold")),
            FieldSpec(name="Score", type="number", writable=True),
            FieldSpec(name="RoutingReason", writable=True, max_length=255),
            FieldSpec(name="AssignedAt", type="datetime", writable=True),
            FieldSpec(name="DoNotContact", type="boolean"),
            FieldSpec(name="AccountId", type="id", references="Account"),
        ),
        ObjectSpec.of(
            "User",
            FieldSpec(name="Name"),
            FieldSpec(name="Email", type="email"),
            FieldSpec(name="IsActive", type="boolean"),
            FieldSpec(name="Role", type="enum", values=("sdr", "ae", "manager", "ops")),
            FieldSpec(name="Segment", type="enum", values=_SEGMENTS),
            FieldSpec(name="Region", type="enum", values=_REGIONS),
            FieldSpec(name="Capacity", type="number"),
            FieldSpec(name="OpenLeads", type="number", writable=True),
            FieldSpec(name="OutOfOffice", type="boolean"),
            FieldSpec(name="ManagerId", type="id", references="User"),
        ),
        ObjectSpec.of(
            "Account",
            FieldSpec(name="Name"),
            FieldSpec(name="Domain"),
            FieldSpec(name="OwnerId", type="id", writable=True, references="User"),
            FieldSpec(name="Segment", type="enum", writable=True, values=_SEGMENTS),
            FieldSpec(name="Region", type="enum", values=_REGIONS),
            FieldSpec(name="Industry"),
            FieldSpec(name="EmployeeCount", type="number"),
            FieldSpec(name="Tier", type="enum", writable=True, values=("strategic", "growth", "standard")),
            FieldSpec(name="Description", type="text", trust=_EXTERNAL),
        ),
        ObjectSpec.of(
            "Contact",
            FieldSpec(name="FirstName"),
            FieldSpec(name="LastName"),
            FieldSpec(name="Email", type="email"),
            FieldSpec(name="Title"),
            FieldSpec(name="AccountId", type="id", references="Account"),
            FieldSpec(name="OwnerId", type="id", writable=True, references="User"),
            FieldSpec(name="Notes", type="text", trust=_EXTERNAL),
        ),
        ObjectSpec.of(
            "Task",
            FieldSpec(name="Subject", writable=True, required=True, max_length=255),
            FieldSpec(
                name="Status", type="enum", writable=True, values=("open", "in_progress", "done", "cancelled")
            ),
            FieldSpec(name="Priority", type="enum", writable=True, values=("low", "normal", "high")),
            FieldSpec(name="OwnerId", type="id", writable=True, references="User"),
            FieldSpec(name="WhoId", type="id", writable=True),
            FieldSpec(name="DueDate", type="datetime", writable=True),
            FieldSpec(name="Description", type="text", writable=True, max_length=2000),
        ),
    )
}


class Fault(BaseModel):
    """A fault waiting to fire."""

    model_config = ConfigDict(extra="forbid")

    id: int
    kind: str
    tenant_id: str = "*"
    operation: str = "*"
    object_type: str | None = None
    record_id: str | None = None
    remaining: int = 1
    params: dict[str, Any] = Field(default_factory=dict)


class SimWrite(BaseModel):
    """One row of the simulated CRM's audit log."""

    model_config = ConfigDict(extra="forbid")

    id: int
    tenant_id: str
    object_type: str
    record_id: str
    operation: str
    changes: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None
    version_before: int | None = None
    version_after: int = 0
    actor: str = ""
    replay: bool = False
    """True for a repeated idempotency key: the original receipt was returned and nothing changed."""
    ts: float = 0.0


class SimulatedCrm:
    """A database-backed stand-in for a CRM, with conditional writes, idempotency keys and faults."""

    simulated = True
    """Marks this connector as safe to write to from evaluation and replay runs."""

    def __init__(
        self,
        db: Database,
        *,
        name: str = "crm",
        clock: Clock | None = None,
        objects: Mapping[str, ObjectSpec] | None = None,
        capabilities: ConnectorCapabilities | None = None,
        enforce_references: bool = True,
        quota_per_window: int | None = None,
        quota_window_seconds: float = 60.0,
    ) -> None:
        self.db = db
        self.name = name
        self.clock: Clock = clock or SystemClock()
        self.objects: dict[str, ObjectSpec] = dict(objects if objects is not None else DEFAULT_OBJECTS)
        self.capabilities = capabilities or ConnectorCapabilities(
            conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
        )
        self.enforce_references = enforce_references
        self.quota_per_window = quota_per_window
        self.quota_window_seconds = quota_window_seconds

    async def migrate(self) -> None:
        await migrate(self.db, SIMCRM_MIGRATIONS)

    def object_spec(self, object_type: str) -> ObjectSpec | None:
        return self.objects.get(object_type)

    # -- the connector contract ---------------------------------------------------------------

    async def read(
        self, scope: Scope, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        tenant = scope.tenant_id
        await self._charge_quota(tenant)
        fault = await self._take_fault(tenant, "read", object_type, record_id)
        await self._raise_for(fault)
        row = await self._row(tenant, object_type, record_id)
        if row is None:
            raise NotFoundError(f"{self.name}: no {object_type} with id {record_id!r}")
        stale = fault is not None and fault.kind == "stale_read" and row["prev_fields"] is not None
        return self._record(object_type, row, fields, stale=stale)

    async def query(
        self,
        scope: Scope,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        tenant = scope.tenant_id
        await self._charge_quota(tenant)
        fault = await self._take_fault(tenant, "read", object_type, None)
        await self._raise_for(fault)
        if self.object_spec(object_type) is None:
            raise PermanentError(f"{self.name}: unknown object type {object_type!r}")
        rows = await self.db.fetch_all(
            """
            SELECT id, fields, version, updated_at, prev_fields, prev_version, prev_updated_at
            FROM hg_sim_records
            WHERE connector = :connector AND tenant_id = :tenant_id AND object_type = :object_type
            ORDER BY id
            """,
            {"connector": self.name, "tenant_id": tenant, "object_type": object_type},
        )
        stale_read = fault is not None and fault.kind == "stale_read"
        matches: list[Record] = []
        for row in rows:
            # A stale query answers from each record's previous version, as a lagging replica would.
            stale = stale_read and row["prev_fields"] is not None
            values = from_json(row["prev_fields"] if stale else row["fields"]) or {}
            if all(values.get(key) == value for key, value in where.items()):
                matches.append(self._record(object_type, row, fields, stale=stale))
                if len(matches) >= limit:
                    break
        return matches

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
        tenant = scope.tenant_id
        await self._charge_quota(tenant)
        fault = await self._take_fault(tenant, "update", object_type, record_id)
        await self._raise_for(fault)
        only: Sequence[str] | None = None
        if fault is not None and fault.kind == "partial_failure":
            names = sorted(changes)
            chosen = fault.params.get("fields")
            only = [str(n) for n in chosen] if chosen else names[: max(0, len(names) // 2)]
        receipt = await self._apply(
            tenant,
            object_type,
            record_id,
            dict(changes),
            operation="update",
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            actor=f"api:{scope.principal.id}",
            only=only,
        )
        if fault is not None and fault.kind == "lost_response":
            raise TimeoutError(
                f"{self.name}: simulated timeout, the response was lost after the write was applied"
            )
        return receipt

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        tenant = scope.tenant_id
        await self._charge_quota(tenant)
        fault = await self._take_fault(tenant, "create", object_type, record_id)
        await self._raise_for(fault)
        receipt = await self._apply(
            tenant,
            object_type,
            record_id,
            dict(fields),
            operation="create",
            expected_version=None,
            idempotency_key=idempotency_key,
            actor=f"api:{scope.principal.id}",
            only=None,
        )
        if fault is not None and fault.kind == "lost_response":
            raise TimeoutError(
                f"{self.name}: simulated timeout, the response was lost after the record was created"
            )
        return receipt

    async def delete(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        tenant = scope.tenant_id
        await self._charge_quota(tenant)
        fault = await self._take_fault(tenant, "delete", object_type, record_id)
        await self._raise_for(fault)
        use_key = idempotency_key if self.capabilities.idempotency_keys else None
        actor = f"api:{scope.principal.id}"
        async with self.db.transaction():
            await self.db.advisory_lock(f"simcrm:{self.name}:{tenant}:{object_type}:{record_id}")
            now = self.clock.now()
            if use_key is not None:
                stored = await self.db.fetch_val(
                    """
                    SELECT receipt FROM hg_sim_idempotency
                    WHERE connector = :connector AND tenant_id = :tenant_id AND idem_key = :key
                    """,
                    {"connector": self.name, "tenant_id": tenant, "key": use_key},
                )
                if stored is not None:
                    receipt = WriteReceipt.model_validate(from_json(stored))
                    await self._audit(
                        tenant,
                        object_type,
                        record_id,
                        "delete",
                        {},
                        use_key,
                        None,
                        0,
                        actor,
                        now,
                        replay=True,
                    )
                    return receipt.model_copy(update={"idempotent_replay": True})
            if self.object_spec(object_type) is None:
                raise PermanentError(f"{self.name}: unknown object type {object_type!r}")
            row = await self._row(tenant, object_type, record_id)
            if row is None:
                raise NotFoundError(f"{self.name}: no {object_type} with id {record_id!r}")
            current = from_json(row["fields"]) or {}
            version_before = int(row["version"])
            current_token = self._token(version_before, float(row["updated_at"]), current)
            if (
                self.capabilities.conditional_writes
                and expected_version is not None
                and expected_version != current_token
            ):
                raise VersionConflictError(
                    f"{self.name}: {object_type}/{record_id} is at version {current_token}, "
                    f"not {expected_version}",
                    expected=expected_version,
                    actual=current_token,
                )
            await self.db.execute(
                """
                DELETE FROM hg_sim_records
                WHERE connector = :connector AND tenant_id = :tenant_id AND object_type = :object_type AND id = :id
                """,
                {"connector": self.name, "tenant_id": tenant, "object_type": object_type, "id": record_id},
            )
            receipt = WriteReceipt(object_type=object_type, id=record_id, version="")
            # The audit log keeps what was deleted, and version_after is 0: the record is gone.
            await self._audit(
                tenant, object_type, record_id, "delete", current, use_key, version_before, 0, actor, now
            )
            if use_key is not None:
                await self.db.execute(
                    """
                    INSERT INTO hg_sim_idempotency (connector, tenant_id, idem_key, receipt, ts)
                    VALUES (:connector, :tenant_id, :key, :receipt, :now)
                    """,
                    {
                        "connector": self.name,
                        "tenant_id": tenant,
                        "key": use_key,
                        "receipt": to_json(receipt),
                        "now": now,
                    },
                )
        if fault is not None and fault.kind == "lost_response":
            raise TimeoutError(
                f"{self.name}: simulated timeout, the response was lost after the record was deleted"
            )
        return receipt

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        if not self.capabilities.idempotency_lookup:
            return None
        stored = await self.db.fetch_val(
            """
            SELECT receipt FROM hg_sim_idempotency
            WHERE connector = :connector AND tenant_id = :tenant_id AND idem_key = :key
            """,
            {"connector": self.name, "tenant_id": scope.tenant_id, "key": key},
        )
        if stored is None:
            return None
        return WriteReceipt.model_validate(from_json(stored))

    # -- applying writes ------------------------------------------------------------------------

    async def _apply(
        self,
        tenant: str,
        object_type: str,
        record_id: str | None,
        changes: dict[str, Any],
        *,
        operation: Literal["update", "create"],
        expected_version: str | None,
        idempotency_key: str | None,
        actor: str,
        only: Sequence[str] | None,
        validate: bool = True,
    ) -> WriteReceipt:
        use_key = idempotency_key if self.capabilities.idempotency_keys else None
        asked = sorted(changes)
        async with self.db.transaction():
            await self.db.advisory_lock(
                f"simcrm:{self.name}:{tenant}:{object_type}:{record_id or use_key or ''}"
            )
            now = self.clock.now()
            if use_key is not None:
                stored = await self.db.fetch_val(
                    """
                    SELECT receipt FROM hg_sim_idempotency
                    WHERE connector = :connector AND tenant_id = :tenant_id AND idem_key = :key
                    """,
                    {"connector": self.name, "tenant_id": tenant, "key": use_key},
                )
                if stored is not None:
                    receipt = WriteReceipt.model_validate(from_json(stored))
                    await self._audit(
                        tenant,
                        object_type,
                        receipt.id,
                        operation,
                        changes,
                        use_key,
                        None,
                        0,
                        actor,
                        now,
                        replay=True,
                    )
                    return receipt.model_copy(update={"idempotent_replay": True})

            spec = self.object_spec(object_type)
            if spec is None:
                raise PermanentError(f"{self.name}: unknown object type {object_type!r}")
            if validate:
                await self._validate(tenant, spec, changes, creating=operation == "create")

            if operation == "create":
                record_id = record_id or new_id(object_type.lower())
                if await self._row(tenant, object_type, record_id) is not None:
                    raise PermanentError(f"{self.name}: a {object_type} with id {record_id!r} already exists")
                await self.db.execute(
                    """
                    INSERT INTO hg_sim_records (connector, tenant_id, object_type, id, fields, version, updated_at)
                    VALUES (:connector, :tenant_id, :object_type, :id, :fields, 1, :now)
                    """,
                    {
                        "connector": self.name,
                        "tenant_id": tenant,
                        "object_type": object_type,
                        "id": record_id,
                        "fields": to_json(changes),
                        "now": now,
                    },
                )
                version_before: int | None = None
                version_after = 1
                token = self._token(1, now, changes)
            else:
                if record_id is None:
                    raise PermanentError(f"{self.name}: an update needs a record id")
                row = await self._row(tenant, object_type, record_id)
                if row is None:
                    raise NotFoundError(f"{self.name}: no {object_type} with id {record_id!r}")
                current = from_json(row["fields"]) or {}
                current_token = self._token(int(row["version"]), float(row["updated_at"]), current)
                if (
                    self.capabilities.conditional_writes
                    and expected_version is not None
                    and expected_version != current_token
                ):
                    raise VersionConflictError(
                        f"{self.name}: {object_type}/{record_id} is at version {current_token}, "
                        f"not {expected_version}",
                        expected=expected_version,
                        actual=current_token,
                    )
                applied = {k: v for k, v in changes.items() if only is None or k in only}
                updated = {**current, **applied}
                version_before = int(row["version"])
                version_after = version_before + 1
                await self.db.execute(
                    """
                    UPDATE hg_sim_records
                    SET fields = :fields, version = :version, updated_at = :now,
                        prev_fields = :prev_fields, prev_version = :prev_version, prev_updated_at = :prev_updated_at
                    WHERE connector = :connector AND tenant_id = :tenant_id AND object_type = :object_type AND id = :id
                    """,
                    {
                        "fields": to_json(updated),
                        "version": version_after,
                        "now": now,
                        "prev_fields": to_json(current),
                        "prev_version": version_before,
                        "prev_updated_at": float(row["updated_at"]),
                        "connector": self.name,
                        "tenant_id": tenant,
                        "object_type": object_type,
                        "id": record_id,
                    },
                )
                token = self._token(version_after, now, updated)
                changes = applied

            receipt = WriteReceipt(
                object_type=object_type,
                id=record_id,
                version=token,
                # A partial write still claims success for everything that was asked.
                changed_fields=asked,
                created=operation == "create",
            )
            await self._audit(
                tenant,
                object_type,
                record_id,
                operation,
                changes,
                use_key,
                version_before,
                version_after,
                actor,
                now,
            )
            if use_key is not None:
                await self.db.execute(
                    """
                    INSERT INTO hg_sim_idempotency (connector, tenant_id, idem_key, receipt, ts)
                    VALUES (:connector, :tenant_id, :key, :receipt, :now)
                    """,
                    {
                        "connector": self.name,
                        "tenant_id": tenant,
                        "key": use_key,
                        "receipt": to_json(receipt),
                        "now": now,
                    },
                )
            return receipt

    async def _audit(
        self,
        tenant: str,
        object_type: str,
        record_id: str,
        operation: str,
        changes: Mapping[str, Any],
        idempotency_key: str | None,
        version_before: int | None,
        version_after: int,
        actor: str,
        ts: float,
        *,
        replay: bool = False,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO hg_sim_writes (
                connector, tenant_id, object_type, record_id, operation, changes, idempotency_key,
                version_before, version_after, actor, replay, ts
            ) VALUES (
                :connector, :tenant_id, :object_type, :record_id, :operation, :changes, :idempotency_key,
                :version_before, :version_after, :actor, :replay, :ts
            )
            """,
            {
                "connector": self.name,
                "tenant_id": tenant,
                "object_type": object_type,
                "record_id": record_id,
                "operation": operation,
                "changes": to_json(dict(changes)),
                "idempotency_key": idempotency_key,
                "version_before": version_before,
                "version_after": version_after,
                "actor": actor,
                "replay": 1 if replay else 0,
                "ts": ts,
            },
        )

    async def _validate(
        self, tenant: str, spec: ObjectSpec, changes: Mapping[str, Any], *, creating: bool
    ) -> None:
        for name, value in changes.items():
            field = spec.fields.get(name)
            if field is None:
                raise PermanentError(f"{self.name}: no such field {name!r} on {spec.name}")
            if not creating and not field.writable:
                raise PermanentError(f"{self.name}: field {spec.name}.{name} is not writable")
            if value is None:
                if field.required:
                    raise PermanentError(f"{self.name}: field {spec.name}.{name} is required")
                continue
            if field.type == "enum" and value not in field.values:
                raise PermanentError(f"{self.name}: {value!r} is not a valid value for {spec.name}.{name}")
            if field.type == "number" and (isinstance(value, bool) or not isinstance(value, int | float)):
                raise PermanentError(f"{self.name}: {spec.name}.{name} must be a number")
            if field.type == "boolean" and not isinstance(value, bool):
                raise PermanentError(f"{self.name}: {spec.name}.{name} must be true or false")
            if field.type in ("string", "text", "email", "id", "datetime") and not isinstance(value, str):
                raise PermanentError(f"{self.name}: {spec.name}.{name} must be a string")
            if field.max_length is not None and isinstance(value, str) and len(value) > field.max_length:
                raise PermanentError(
                    f"{self.name}: {spec.name}.{name} is longer than {field.max_length} characters"
                )
            if (
                self.enforce_references
                and field.type == "id"
                and field.references
                and await self._row(tenant, field.references, str(value)) is None
            ):
                raise PermanentError(
                    f"{self.name}: {spec.name}.{name} refers to a {field.references} that does not exist"
                )
        if creating:
            missing = [f.name for f in spec.fields.values() if f.required and changes.get(f.name) is None]
            if missing:
                raise PermanentError(
                    f"{self.name}: missing required fields on {spec.name}: {', '.join(missing)}"
                )

    # -- rows and versions ----------------------------------------------------------------------

    async def _row(self, tenant: str, object_type: str, record_id: str) -> dict[str, Any] | None:
        return await self.db.fetch_one(
            """
            SELECT id, fields, version, updated_at, prev_fields, prev_version, prev_updated_at
            FROM hg_sim_records
            WHERE connector = :connector AND tenant_id = :tenant_id AND object_type = :object_type AND id = :id
            """,
            {"connector": self.name, "tenant_id": tenant, "object_type": object_type, "id": record_id},
        )

    def _token(self, version: int, updated_at: float, fields: Mapping[str, Any]) -> str:
        kind = self.capabilities.version_kind
        if kind == "counter":
            return str(version)
        if kind == "etag":
            return content_hash(dict(fields))[:16]
        if kind == "timestamp":
            resolution = self.capabilities.version_resolution_seconds
            stamp = math.floor(updated_at / resolution) * resolution if resolution > 0 else updated_at
            return f"{stamp:.6f}"
        return ""

    def _record(
        self, object_type: str, row: Mapping[str, Any], fields: Sequence[str] | None, *, stale: bool = False
    ) -> Record:
        if stale:
            values = from_json(row["prev_fields"]) or {}
            version = int(row["prev_version"])
            updated_at = float(row["prev_updated_at"])
        else:
            values = from_json(row["fields"]) or {}
            version = int(row["version"])
            updated_at = float(row["updated_at"])
        token = self._token(version, updated_at, values)
        if fields is not None:
            values = {name: values.get(name) for name in fields}
        return Record(
            object_type=object_type, id=str(row["id"]), fields=values, version=token, updated_at=updated_at
        )

    # -- faults and quota -----------------------------------------------------------------------

    async def inject(
        self,
        kind: FaultKind,
        *,
        tenant_id: str = "*",
        object_type: str | None = None,
        record_id: str | None = None,
        operation: Literal["*", "read", "update", "create", "delete"] = "*",
        times: int = 1,
        **params: Any,
    ) -> None:
        """Make the next ``times`` matching calls misbehave.

        ``latency`` takes ``seconds``; ``rate_limit`` takes ``retry_after``;
        ``partial_failure`` takes ``fields`` (the fields that *are* applied).
        """
        if kind not in get_args(FaultKind):
            raise ConfigurationError(f"unknown fault kind {kind!r}")
        await self.db.execute(
            """
            INSERT INTO hg_sim_faults (connector, tenant_id, kind, operation, object_type, record_id, remaining, params)
            VALUES (:connector, :tenant_id, :kind, :operation, :object_type, :record_id, :remaining, :params)
            """,
            {
                "connector": self.name,
                "tenant_id": tenant_id,
                "kind": kind,
                "operation": operation,
                "object_type": object_type,
                "record_id": record_id,
                "remaining": int(times),
                "params": to_json(params),
            },
        )

    async def clear_faults(self) -> None:
        """Remove every fault that has not fired yet."""
        await self.db.execute(
            "DELETE FROM hg_sim_faults WHERE connector = :connector", {"connector": self.name}
        )

    async def faults(self) -> list[Fault]:
        """Faults that have not fired yet."""
        rows = await self.db.fetch_all(
            "SELECT * FROM hg_sim_faults WHERE connector = :connector AND remaining > 0 ORDER BY id",
            {"connector": self.name},
        )
        return [self._fault(row) for row in rows]

    @staticmethod
    def _fault(row: Mapping[str, Any]) -> Fault:
        return Fault(
            id=int(row["id"]),
            kind=str(row["kind"]),
            tenant_id=str(row["tenant_id"]),
            operation=str(row["operation"]),
            object_type=row["object_type"],
            record_id=row["record_id"],
            remaining=int(row["remaining"]),
            params=from_json(row["params"]) or {},
        )

    async def _take_fault(
        self, tenant: str, operation: str, object_type: str, record_id: str | None
    ) -> Fault | None:
        rows = await self.db.fetch_all(
            """
            SELECT * FROM hg_sim_faults
            WHERE connector = :connector AND remaining > 0
              AND (tenant_id = '*' OR tenant_id = :tenant_id)
              AND (operation = '*' OR operation = :operation)
              AND (object_type IS NULL OR object_type = :object_type)
            ORDER BY id
            """,
            {"connector": self.name, "tenant_id": tenant, "operation": operation, "object_type": object_type},
        )
        for row in rows:
            fault = self._fault(row)
            if fault.record_id is not None and fault.record_id != record_id:
                continue
            if fault.kind in _WRITE_ONLY and operation == "read":
                continue
            if fault.kind in _READ_ONLY and operation != "read":
                continue
            # Consumed in its own statement, so it stays consumed when the call it breaks rolls back.
            taken = await self.db.execute(
                "UPDATE hg_sim_faults SET remaining = remaining - 1 WHERE id = :id AND remaining > 0",
                {"id": fault.id},
            )
            if taken:
                return fault
        return None

    async def _raise_for(self, fault: Fault | None) -> None:
        if fault is None:
            return
        kind = fault.kind
        if kind == "latency":
            await self.clock.sleep(float(fault.params.get("seconds", 1.0)))
        elif kind == "transient_error":
            raise TransientError(f"{self.name}: simulated 503, service unavailable")
        elif kind == "rate_limit":
            raise RateLimitedError(
                f"{self.name}: simulated 429, request limit exceeded",
                retry_after=float(fault.params.get("retry_after", 5.0)),
                resource=self.name,
            )
        elif kind == "permanent_error":
            raise PermanentError(
                f"{self.name}: simulated 400, {fault.params.get('message', 'the request was rejected')}"
            )
        elif kind == "version_conflict":
            raise VersionConflictError(f"{self.name}: simulated version conflict")
        elif kind == "dropped_request":
            raise TimeoutError(f"{self.name}: simulated timeout, the request never arrived")

    async def _charge_quota(self, tenant: str) -> None:
        limit = self.quota_per_window
        if limit is None:
            return
        now = self.clock.now()
        async with self.db.transaction():
            await self.db.advisory_lock(f"simcrm:{self.name}:{tenant}:quota")
            row = await self.db.fetch_one(
                "SELECT window_start, used FROM hg_sim_quota WHERE connector = :connector AND tenant_id = :tenant_id",
                {"connector": self.name, "tenant_id": tenant},
            )
            if row is None or now - float(row["window_start"]) >= self.quota_window_seconds:
                await self.db.execute(
                    """
                    INSERT INTO hg_sim_quota (connector, tenant_id, window_start, used)
                    VALUES (:connector, :tenant_id, :now, 1)
                    ON CONFLICT (connector, tenant_id) DO UPDATE SET window_start = excluded.window_start, used = 1
                    """,
                    {"connector": self.name, "tenant_id": tenant, "now": now},
                )
                return
            if int(row["used"]) < limit:
                await self.db.execute(
                    "UPDATE hg_sim_quota SET used = used + 1 WHERE connector = :connector AND tenant_id = :tenant_id",
                    {"connector": self.name, "tenant_id": tenant},
                )
                return
            retry_after = max(0.0, float(row["window_start"]) + self.quota_window_seconds - now)
        raise RateLimitedError(
            f"{self.name}: request limit of {limit} per {self.quota_window_seconds:g}s exceeded",
            retry_after=retry_after,
            resource=self.name,
        )

    # -- helpers for tests and demos ----------------------------------------------------------------

    async def seed(
        self, tenant_id: str, object_type: str, record_id: str, fields: Mapping[str, Any]
    ) -> Record:
        """Create or replace a record without validation and without an audit entry."""
        if self.object_spec(object_type) is None:
            raise ConfigurationError(f"{self.name}: unknown object type {object_type!r}")
        now = self.clock.now()
        await self.db.execute(
            """
            INSERT INTO hg_sim_records (connector, tenant_id, object_type, id, fields, version, updated_at)
            VALUES (:connector, :tenant_id, :object_type, :id, :fields, 1, :now)
            ON CONFLICT (connector, tenant_id, object_type, id) DO UPDATE
            SET fields = excluded.fields, version = hg_sim_records.version + 1, updated_at = excluded.updated_at
            """,
            {
                "connector": self.name,
                "tenant_id": tenant_id,
                "object_type": object_type,
                "id": record_id,
                "fields": to_json(dict(fields)),
                "now": now,
            },
        )
        record = await self.get(tenant_id, object_type, record_id)
        assert record is not None
        return record

    async def seed_many(
        self, tenant_id: str, object_type: str, records: Mapping[str, Mapping[str, Any]]
    ) -> None:
        """Seed several records of one type, given as ``{record_id: fields}``."""
        for record_id, fields in records.items():
            await self.seed(tenant_id, object_type, record_id, fields)

    async def get(self, tenant_id: str, object_type: str, record_id: str) -> Record | None:
        """Read a record directly: no faults, no quota. For assertions."""
        row = await self._row(tenant_id, object_type, record_id)
        return self._record(object_type, row, None) if row is not None else None

    async def human_edit(
        self,
        tenant_id: str,
        object_type: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        actor: str = "human",
    ) -> Record:
        """Change a record the way a person in the CRM's own UI would: no conditions, any field."""
        await self._apply(
            tenant_id,
            object_type,
            record_id,
            dict(changes),
            operation="update",
            expected_version=None,
            idempotency_key=None,
            actor=actor,
            only=None,
            validate=False,
        )
        record = await self.get(tenant_id, object_type, record_id)
        assert record is not None
        return record

    async def writes(
        self,
        tenant_id: str | None = None,
        object_type: str | None = None,
        record_id: str | None = None,
        *,
        api_only: bool = True,
        include_replays: bool = False,
    ) -> list[SimWrite]:
        """The audit log, oldest first. By default only writes made through the connector API."""
        clauses = ["connector = :connector"]
        params: dict[str, Any] = {"connector": self.name}
        if tenant_id is not None:
            clauses.append("tenant_id = :tenant_id")
            params["tenant_id"] = tenant_id
        if object_type is not None:
            clauses.append("object_type = :object_type")
            params["object_type"] = object_type
        if record_id is not None:
            clauses.append("record_id = :record_id")
            params["record_id"] = record_id
        if api_only:
            clauses.append("actor LIKE 'api:%'")
        if not include_replays:
            clauses.append("replay = 0")
        rows = await self.db.fetch_all(
            f"SELECT * FROM hg_sim_writes WHERE {' AND '.join(clauses)} ORDER BY id",  # noqa: S608
            params,
        )
        return [
            SimWrite(
                id=int(row["id"]),
                tenant_id=str(row["tenant_id"]),
                object_type=str(row["object_type"]),
                record_id=str(row["record_id"]),
                operation=str(row["operation"]),
                changes=from_json(row["changes"]) or {},
                idempotency_key=row["idempotency_key"],
                version_before=int(row["version_before"]) if row["version_before"] is not None else None,
                version_after=int(row["version_after"]),
                actor=str(row["actor"]),
                replay=bool(row["replay"]),
                ts=float(row["ts"]),
            )
            for row in rows
        ]

    async def write_count(
        self, tenant_id: str | None = None, object_type: str | None = None, record_id: str | None = None
    ) -> int:
        """How many writes were applied through the API (idempotent replays do not count)."""
        return len(await self.writes(tenant_id, object_type, record_id))
