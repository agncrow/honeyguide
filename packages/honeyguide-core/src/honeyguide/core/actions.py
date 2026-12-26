"""The action contract: how an agent asks for a change to a live system.

An agent never writes to an external system. It returns an :class:`ActionProposal`, and
the action plane (``honeyguide-actions``) validates it, asks policy, previews the exact
diff, obtains approval if needed, reserves a ledger entry, executes a conditional write,
verifies it and reconciles anything uncertain. The agent gets back an
:class:`ActionResult`.
"""

from __future__ import annotations

import enum
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .canonical import content_hash
from .connectors import WriteReceipt
from .llm import ToolSpec
from .provenance import Provenance
from .refs import ContextRef
from .scope import Scope

__all__ = [
    "ACTION_SCHEMA_VERSION",
    "ActionDescription",
    "ActionDiff",
    "ActionGateway",
    "ActionOrigin",
    "ActionProposal",
    "ActionResult",
    "ActionStatus",
    "FieldChange",
    "PolicyDecision",
    "PolicyEffect",
    "RiskClass",
    "StageEmitter",
]

ACTION_SCHEMA_VERSION = "honeyguide.action/v1"


class RiskClass(enum.IntEnum):
    """How much damage an action could do. Policies key off this."""

    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CRITICAL = 4

    @classmethod
    def parse(cls, value: RiskClass | int | str) -> RiskClass:
        if isinstance(value, RiskClass):
            return value
        if isinstance(value, int):
            return cls(value)
        return cls[value.strip().upper()]


class ActionProposal(BaseModel):
    """A typed request to change something in an external system.

    ``provenance`` and ``proposed_by`` are filled in by the runtime from what it observed.
    Values supplied by a model for those fields are discarded.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["honeyguide.action/v1"] = "honeyguide.action/v1"
    action: str = Field(min_length=1)
    """Name of a registered action, for example ``crm.assign_lead_owner``."""
    params: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    """Why the agent wants this. Shown to approvers. Never used to make a decision."""
    evidence: tuple[ContextRef, ...] = ()
    provenance: Provenance = Field(default_factory=Provenance.empty)
    proposed_by: str | None = None


class FieldChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field: str
    before: Any = None
    after: Any = None


class ActionDiff(BaseModel):
    """The exact field-level change an action would make, bound to a record version.

    A human approval is given for one diff hash. If the record changes after the preview,
    the diff (and its hash) changes and the approval no longer applies.

    A ``call`` is a write that leaves no record to read, such as a tool on an MCP server:
    ``object_type`` names the operation and ``changes`` hold its arguments.

    A ``delete`` lists every field of the record as it was previewed, each going to
    ``None``, so that an approver sees what will be gone. A delete whose record no longer
    exists has no ``record_version`` and no changes: there is nothing left to do.

    ``several`` is an action that writes several records, one after the other: ``parts``
    holds the diff of each write, in order, and the approval covers all of them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector: str
    object_type: str
    record_id: str | None
    operation: Literal["update", "create", "call", "delete", "several"] = "update"
    record_version: str | None = None
    changes: tuple[FieldChange, ...] = ()
    parts: tuple[ActionDiff, ...] = ()

    @property
    def hash(self) -> str:
        return content_hash(_hashable(self.model_dump(mode="json")))

    @property
    def is_empty(self) -> bool:
        """True when the write would change nothing."""
        if self.operation == "several":
            return all(part.is_empty for part in self.parts)
        if self.operation == "delete":
            return self.record_version is None
        return self.operation == "update" and not self.changes

    @property
    def writes(self) -> int:
        """How many records the action changes: one, or for ``several`` each part that changes something."""
        if self.operation == "several":
            return max(1, sum(1 for part in self.parts if not part.is_empty))
        return 1

    def each_write(self) -> tuple[ActionDiff, ...]:
        """The single writes of this diff: its parts for ``several``, else the diff itself."""
        return self.parts if self.operation == "several" else (self,)

    def after_values(self) -> dict[str, Any]:
        return {change.field: change.after for change in self.changes}

    def before_values(self) -> dict[str, Any]:
        return {change.field: change.before for change in self.changes}

    def describe(self) -> str:
        if self.operation == "several":
            return f"{len(self.parts)} writes: " + "; ".join(part.describe() for part in self.parts)
        if self.operation == "delete":
            gone = " (already gone)" if self.record_version is None else ""
            return f"delete {self.object_type}/{self.record_id}{gone}"
        if self.operation in ("create", "call"):
            fields = ", ".join(f"{c.field}={c.after!r}" for c in self.changes)
            return f"{self.operation} {self.object_type} ({fields})"
        if not self.changes:
            return f"update {self.object_type}/{self.record_id} (no change)"
        parts = ", ".join(f"{c.field}: {c.before!r} -> {c.after!r}" for c in self.changes)
        return f"update {self.object_type}/{self.record_id} ({parts})"


def _hashable(dumped: dict[str, Any]) -> dict[str, Any]:
    """A diff as it is hashed: without ``parts`` where it has none, so that the hash of a
    diff that writes one record is the same as before diffs could have parts."""
    parts = dumped.pop("parts", None)
    if parts:
        dumped["parts"] = [_hashable(part) for part in parts]
    return dumped


class PolicyEffect(enum.StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class PolicyDecision(BaseModel):
    """What the policy engine decided, and why."""

    model_config = ConfigDict(extra="forbid")

    effect: PolicyEffect
    reasons: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)
    approvers: list[str] = Field(default_factory=list)
    """Identities or groups that may approve, when the effect is ``require_approval``."""
    required_approvals: int = 1
    engine: str = "python"


class ActionStatus(enum.StrEnum):
    """Outcome of a proposal as seen by the agent."""

    INVALID = "invalid"
    """Failed schema, allowlist or invariant checks. Nothing was written."""
    DENIED = "denied"
    """Policy refused it. Nothing was written."""
    BLOCKED = "blocked"
    """A kill switch, a blast-radius cap or an open circuit breaker stopped it."""
    AWAITING_APPROVAL = "awaiting_approval"
    REJECTED = "rejected"
    """An approver said no."""
    EXPIRED = "expired"
    """The approval request timed out."""
    PENDING_RETRY = "pending_retry"
    """Rate limited or transiently failing; it will be retried after ``retry_after``."""
    SHADOWED = "shadowed"
    """Shadow mode: the diff was recorded and nothing was written."""
    NOOP = "noop"
    """The record already had the intended values."""
    SUCCEEDED = "succeeded"
    """Written, read back and verified."""
    CONFLICT = "conflict"
    """The record changed after the preview and the write was refused."""
    FAILED = "failed"
    """The target rejected the write."""
    NEEDS_HUMAN = "needs_human"
    """The outcome is uncertain and could not be resolved by reading state."""
    CANCELLED = "cancelled"
    """The run that proposed it ended before anything was written. A node never sees this
    status: if the run is retried, the action starts over."""

    @property
    def terminal(self) -> bool:
        return self not in (ActionStatus.AWAITING_APPROVAL, ActionStatus.PENDING_RETRY)

    @property
    def wrote(self) -> bool:
        return self is ActionStatus.SUCCEEDED


class ActionResult(BaseModel):
    """What the action plane reports back for a proposal."""

    model_config = ConfigDict(extra="forbid")

    action_id: str
    action: str
    status: ActionStatus
    reasons: list[str] = Field(default_factory=list)
    diff: ActionDiff | None = None
    decision: PolicyDecision | None = None
    receipt: WriteReceipt | None = None
    approval_id: str | None = None
    retry_after: float | None = None
    """Epoch seconds before which a pending action should not be resubmitted."""
    attempts: int = 0
    shadow: bool = False

    @property
    def ok(self) -> bool:
        return self.status in (ActionStatus.SUCCEEDED, ActionStatus.NOOP, ActionStatus.SHADOWED)

    @property
    def output(self) -> Any:
        """What the target answered to a call, as JSON. ``None`` until a call was made, and for record writes."""
        return self.receipt.output if self.receipt is not None else None

    @property
    def terminal(self) -> bool:
        return self.status.terminal

    def summary(self) -> str:
        """A short description that is safe to show to a model."""
        base = f"{self.action}: {self.status.value}"
        if self.reasons:
            base += " (" + "; ".join(self.reasons[:3]) + ")"
        return base


class ActionOrigin(BaseModel):
    """Where a proposal came from. Recorded in the ledger and used for blast-radius caps."""

    model_config = ConfigDict(extra="forbid")

    run_id: str | None = None
    workflow: str | None = None
    workflow_version: str | None = None
    node: str | None = None
    visit: str | None = None
    call_seq: int | None = None
    mode: Literal["live", "shadow", "eval", "replay"] = "live"


class ActionDescription(BaseModel):
    """How an action is presented to a model as a tool."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    risk: RiskClass = RiskClass.LOW

    def tool_name(self) -> str:
        return "propose_" + self.name.replace(".", "__").replace("-", "_")

    def tool_spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_name(),
            description=(
                f"Propose the action '{self.name}'. {self.description} "
                "The proposal is checked by policy before anything is written."
            ).strip(),
            parameters=self.parameters,
        )


StageEmitter = Callable[[str, Mapping[str, Any]], Awaitable[None]]
"""Callback the action plane uses to add stage events (validated, decided, ...) to the trace."""


@runtime_checkable
class ActionGateway(Protocol):
    """What the runtime needs from an action plane."""

    def describe(self, action: str) -> ActionDescription:
        """Describe a registered action so it can be offered to a model as a tool."""
        ...

    async def submit(
        self,
        proposal: ActionProposal,
        *,
        scope: Scope,
        action_id: str,
        origin: ActionOrigin,
        emit: StageEmitter | None = None,
    ) -> ActionResult:
        """Advance the action as far as it can go and report where it stands.

        ``submit`` is re-entrant: calling it again with the same ``action_id`` continues
        from the ledger entry and never applies a write twice.
        """
        ...
