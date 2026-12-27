"""The action plane: the only path from an agent's decision to a live system.

An agent proposes; the plane disposes. :meth:`ActionPlane.submit` takes a typed proposal
through these stages, recording each one in the ledger:

1. **validate**: the parameters match the action's schema, the fields are on the
   action's allowlist and writable, and the business invariants hold;
2. **preview**: read the record and compute the exact field-level diff;
3. **decide**: deterministic policy sees the diff, the risk class, the blast radius so far
   and the provenance of the data that influenced the proposal;
4. **approve** (when policy asks): a person approves that exact diff;
5. **guard**: kill switches, blast-radius caps, throttles and the circuit breaker;
6. **reserve**: the action takes its idempotency key and its place under the caps;
7. **execute**: a conditional write that the target refuses if the record changed;
8. **verify**: read the record back;
9. **reconcile**: when the outcome of a write is unknown, find out before trying again.

``submit`` is re-entrant. Each stage is a compare-and-set on the ledger row, so calling
``submit`` again with the same action id (after a crash, a timeout or an approval)
continues where the action stands and never applies the write twice.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.actions import (
    ActionDescription,
    ActionDiff,
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
    FieldChange,
    PolicyDecision,
    PolicyEffect,
    StageEmitter,
)
from honeyguide.core.breaker import BreakerConfig, BreakerRegistry, BreakerState, CircuitBreaker, TokenBucket
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import (
    CallConnector,
    Connector,
    DeleteConnector,
    ObjectSpec,
    Record,
    WriteReceipt,
)
from honeyguide.core.controls import CORE_MIGRATIONS, ControlStore, control_keys
from honeyguide.core.crashpoints import crashpoint
from honeyguide.core.db import Database, migrate
from honeyguide.core.errors import (
    ConfigurationError,
    HoneyguideError,
    NotFoundError,
    PermanentError,
    RateLimitedError,
    TenantIsolationError,
    TransientError,
    UncertainOutcomeError,
    ValidationFailedError,
    VersionConflictError,
)
from honeyguide.core.ids import new_id, stable_id
from honeyguide.core.journal import HOLD_TAG, RunRecord
from honeyguide.core.provenance import Provenance
from honeyguide.core.refs import ContextRef
from honeyguide.core.scope import Scope
from honeyguide.core.step import RetryPolicy

from .approvals import ApprovalRequest, ApprovalStatus, ApprovalStore
from .chain import LedgerChain
from .ledger import (
    COUNTED,
    ActionEvent,
    ActionPruneReport,
    ActionRecord,
    ActionState,
    Ledger,
    proposal_fingerprint,
)
from .policy import PolicyEngine, PolicyInput, default_policy
from .registry import MAX_WRITES, ActionRegistry, ActionSpec, Check, Write
from .schema import ACTION_MIGRATIONS

__all__ = ["ActionPlane", "BlastRadius", "PlaneSettings", "RunSignaller"]

log = logging.getLogger("honeyguide.actions")

_MAX_TRANSITIONS = 64
_SCAN_PAGE = 200
_ROUND_SECONDS = 30.0
"""How long one round of the housekeeping goes on continuing actions before it leaves the rest to the next."""

# Why an action ends in ``noop``, by operation (an update says it in its own words).
_NOTHING_TO_DO = {
    "delete": "the record does not exist",
    "several": "nothing to write: every record is already as this action would leave it",
}

# Why an action that has made some of its writes cannot go on after its code was changed.
_OTHER_WRITES = "the action's code changed halfway: it no longer starts with the writes it has already made"

# States in which an action waits and no write is in flight.
_WAITING = (
    ActionState.PROPOSED,
    ActionState.AWAITING_APPROVAL,
    ActionState.READY,
    ActionState.RESERVED,
)

# The endings that say that nothing was written.
_NOT_WRITTEN = frozenset(
    {
        ActionState.INVALID,
        ActionState.DENIED,
        ActionState.BLOCKED,
        ActionState.REJECTED,
        ActionState.EXPIRED,
        ActionState.SHADOWED,
        ActionState.CONFLICT,
        ActionState.FAILED,
        ActionState.CANCELLED,
    }
)

# How reconciliation begins to say that it could not find out, and that the write is sent again
# because the target makes it at most once.
_UNCLEAR = "unclear; "
_MAYBE_WRITTEN = (
    "an earlier attempt may have gone through all the same: its answer was lost, and the target offers no way "
    "to check; look at the target and resolve this action"
)

IN_FLIGHT = "it is being made right now"
"""The reason of a ``pending_retry`` result while a worker holds the claim on the write."""

UNSETTLED = "it may have been made already"
"""How the reason begins of a ``pending_retry`` result while it is being found out what became of a write."""

REFUSED = "the target rejected "
"""How the reason begins of an action that failed because its target refused it."""


class BlastRadius(BaseModel):
    """Caps on how many records may be changed. ``None`` disables a cap."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_per_hour: int | None = Field(default=None, ge=0)
    workflow_per_hour: int | None = Field(default=None, ge=0)
    per_run: int | None = Field(default=None, ge=0)


class PlaneSettings(BaseModel):
    """Tunable behaviour of the action plane."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_attempts: int = Field(default=4, ge=1)
    """How many times a write is sent before the action fails."""
    max_conflicts: int = Field(default=3, ge=0)
    """How many times the record may change underneath an action before it ends in ``conflict``."""
    claim_seconds: float = Field(default=30.0, gt=0)
    """How long a worker owns a write in flight. Must be longer than ``write_timeout``."""
    write_timeout: float | None = Field(default=20.0, gt=0)
    """Seconds before a write is given up. ``None`` lets a write take as long as it takes, and the
    worker that makes it renews its claim meanwhile."""
    read_timeout: float | None = Field(default=20.0, gt=0)
    """Seconds before a read, or a question whether a write was made, is given up. ``None`` for no limit."""
    retry: RetryPolicy = RetryPolicy(max_attempts=4, initial_delay=1.0, max_delay=60.0)
    """Backoff between attempts after a transient failure."""
    read_retry: RetryPolicy = RetryPolicy(max_attempts=3, initial_delay=0.2, max_delay=2.0)
    pending_deadline_seconds: float = Field(default=900.0, gt=0)
    """How long an action may wait on throttles, an open circuit breaker or failing reads, and how
    long :meth:`ActionPlane.tick` goes on trying one that only raises errors."""
    orphan_seconds: float = Field(default=300.0, gt=0)
    """How long a write in flight may sit untouched before :meth:`ActionPlane.tick` finds out
    what happened to it, even though it belongs to a run. Covers runs that died or were cancelled."""
    rate_limit_backoff: float = Field(default=30.0, gt=0)
    """Wait after a rate-limit response that does not say how long to wait."""
    blast_radius: BlastRadius = BlastRadius()
    tenant_blast_radius: dict[str, BlastRadius] = Field(default_factory=dict)
    """Per-tenant caps that replace ``blast_radius`` for those tenants."""
    default_approvers: tuple[str, ...] = ("role:approver",)
    """Who may approve when neither the policy nor the action names anyone."""
    approval_timeout: float | None = Field(default=86_400.0, gt=0)
    approval_binding: Literal["version", "fields"] = "version"
    """``version``: any change to the record voids an approval. ``fields``: an approval
    survives changes to *other* fields, as long as the approved field changes are identical."""
    allow_self_approval: bool = False
    shadow: bool = False
    """Record what would be written and why, and write nothing."""
    shadow_tenants: frozenset[str] = frozenset()
    writes_in_eval: bool = False
    """Let evaluation and replay runs write to connectors that are not simulated."""
    verify: bool = True
    """Read every write back."""
    writes_per_second: float | None = Field(default=None, gt=0)
    """Per-connector rate limit on writes, per process."""
    breaker: BreakerConfig = BreakerConfig()


class RunSignaller(Protocol):
    """What the plane needs from a runtime: wake a run that waits for an approval, and see
    whether a run has ended. :class:`honeyguide.runtime.Runtime` is one."""

    async def signal(
        self, run_id: str, name: str, payload: Any = None, *, dedupe_key: str | None = None
    ) -> bool: ...

    async def get(self, run_id: str) -> RunRecord:
        """Load a run. Raises ``NotFoundError`` if there is no such run."""
        ...


class _CompensationPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_type: str
    record_id: str
    changes: dict[str, Any]


class _CompensationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: str | None = None
    changes: dict[str, Any] = Field(default_factory=dict)
    parts: list[_CompensationPart] = Field(default_factory=list)
    """For an action that wrote several records: the updates to write back, in order."""


@dataclass(frozen=True)
class _Reconciled:
    """What reconciliation found out about one write: made (``True``), not made (``False``)
    or unknown (``None``)."""

    applied: bool | None
    how: str
    receipt: WriteReceipt | None = None


def _bound(diff: ActionDiff) -> tuple[Any, ...]:
    """What an approval with ``approval_binding="fields"`` is bound to: the changes of each write."""
    return tuple(
        (part.operation, part.object_type, part.record_id, part.changes) for part in diff.each_write()
    )


def _unchanged(part: ActionDiff) -> WriteReceipt:
    """The receipt of a write that had nothing to change, so it was not sent."""
    return WriteReceipt(
        object_type=part.object_type, id=part.record_id or "", version=part.record_version or ""
    )


def _made(diff: ActionDiff | None, receipt: WriteReceipt | None) -> list[tuple[int, ActionDiff]]:
    """The writes of an action that writes several records that were made: (index, diff) pairs."""
    if diff is None or diff.operation != "several" or receipt is None:
        return []
    return [
        (index, diff.parts[index])
        for index in range(min(len(receipt.parts), len(diff.parts)))
        if not diff.parts[index].is_empty
    ]


def _partly_written(diff: ActionDiff | None, receipt: WriteReceipt | None) -> str | None:
    """Says which writes stay in place when an action that writes several records ends early."""
    made = _made(diff, receipt)
    if not made or diff is None:
        return None
    return (
        f"{len(made)} of {len(diff.parts)} writes were made before the action stopped, "
        f"and stay in place: {_listed(made)}"
    )


def _what(diff: ActionDiff | None) -> str:
    """What an action does, for a sentence about it."""
    return "the call" if diff is not None and diff.operation == "call" else "the write"


def _listed(made: Sequence[tuple[int, ActionDiff]]) -> str:
    return "; ".join(f"{index + 1}. {part.describe()}" for index, part in made)


def _account_for_writes(record: ActionRecord, to: ActionState, changes: dict[str, Any]) -> None:
    """Keep the ledger's count of writes right when an action moves to the state ``to``.

    An action that has made some of its writes goes on counting against the blast-radius
    caps for those, from when it reserved its place, while it waits to go on and after it
    has ended early. In that case its reasons name them as well.
    """
    diff = changes.get("diff") or record.diff
    receipt = changes.get("receipt") or record.receipt
    if changes.get("diff") is not None:
        changes["writes"] = changes["diff"].writes
    made = _made(diff, receipt)
    if not made:
        return
    if to not in COUNTED:
        changes["writes"] = len(made)
        if "reserved_at" in changes and changes["reserved_at"] is None:
            del changes["reserved_at"]
    if to.terminal and to is not ActionState.SUCCEEDED:
        changes["reasons"] = [*(changes.get("reasons") or []), _partly_written(diff, receipt)]


@dataclass
class _Plan:
    spec: ActionSpec | None
    connector: Connector
    object_type: str
    write: Write
    params: BaseModel


@dataclass
class _Submission:
    proposal: ActionProposal
    scope: Scope
    origin: ActionOrigin
    emit: StageEmitter | None
    claim: str
    plan: _Plan | None = None
    fresh_preview: bool = False
    conflict_counted: bool = False


def _from_ledger(record: ActionRecord, emit: StageEmitter | None = None) -> _Submission:
    """The submission of an action, from what the ledger holds about it."""
    return _Submission(
        proposal=record.proposal,
        scope=record.scope,
        origin=record.origin,
        emit=emit,
        claim=new_id("claim"),
    )


def _jitter(action_id: str, attempt: int) -> float:
    """A stable pseudo-random number in ``[0, 1)`` per action and attempt, to spread retries."""
    digest = hashlib.sha256(f"{action_id}:{attempt}".encode()).digest()
    return int.from_bytes(digest[:4], "big") / 2**32


class ActionPlane:
    """Validates, decides, executes, verifies and records every write an agent proposes."""

    def __init__(
        self,
        db: Database,
        *,
        registry: ActionRegistry,
        connectors: Mapping[str, Connector],
        policy: PolicyEngine | None = None,
        clock: Clock | None = None,
        settings: PlaneSettings | None = None,
        controls: ControlStore | None = None,
        ledger_chain: LedgerChain | None = None,
    ) -> None:
        """``ledger_chain`` links the stage log into a hash chain per tenant. Without one,
        :meth:`LedgerChain.from_environment` decides: ``HONEYGUIDE_LEDGER_KEY`` turns a chain
        with a key on, ``HONEYGUIDE_LEDGER_CHAIN=on`` one without, and neither leaves it off."""
        self.db = db
        self.registry = registry
        self.connectors: dict[str, Connector] = dict(connectors)
        self.policy: PolicyEngine = policy or default_policy()
        self.clock: Clock = clock or SystemClock()
        self.settings = settings or PlaneSettings()
        if (
            self.settings.write_timeout is not None
            and self.settings.write_timeout >= self.settings.claim_seconds
        ):
            raise ConfigurationError("claim_seconds must be longer than write_timeout")
        self.ledger = Ledger(
            db, self.clock, chain=ledger_chain if ledger_chain is not None else LedgerChain.from_environment()
        )
        self.approvals = ApprovalStore(db, self.clock, allow_self_approval=self.settings.allow_self_approval)
        self.controls = controls or ControlStore(db, self.clock)
        self.breakers = BreakerRegistry(self.settings.breaker, self.clock)
        self._buckets: dict[str, TokenBucket] = {}
        self._signaller: RunSignaller | None = None
        self._scans: dict[str, tuple[float, str] | None] = {}  # where each scan of tick() goes on
        self.approvals.subscribe(self._on_approval_event)
        self._handlers: dict[
            ActionState, Callable[[ActionRecord, _Submission], Awaitable[ActionRecord | ActionResult]]
        ] = {
            ActionState.PROPOSED: self._on_proposed,
            ActionState.AWAITING_APPROVAL: self._on_awaiting_approval,
            ActionState.READY: self._on_ready,
            ActionState.RESERVED: self._on_reserved,
            ActionState.EXECUTING: self._on_executing,
            ActionState.UNCERTAIN: self._on_uncertain,
            ActionState.WRITTEN: self._on_written,
        }

    # -- setup --------------------------------------------------------------------------------

    async def migrate(self) -> None:
        """Create or upgrade the ledger and approval tables."""
        await migrate(self.db, CORE_MIGRATIONS, ACTION_MIGRATIONS)

    def connect(self, runtime: RunSignaller) -> None:
        """Connect the runtime whose runs propose through this plane.

        The plane wakes a run when the approval it waits for is decided or expires, and
        :meth:`tick` cancels actions that wait for a run that has ended.
        """
        self._signaller = runtime

    def describe(self, action: str) -> ActionDescription:
        """What a model is told about an action: its name, description, parameters and risk."""
        return self.registry.get(action).describe()

    # -- the entry points -----------------------------------------------------------------------

    async def propose(
        self,
        action: str,
        params: Mapping[str, Any] | BaseModel,
        *,
        scope: Scope,
        idempotency_key: str,
        rationale: str = "",
        provenance: Provenance | None = None,
        evidence: Sequence[ContextRef] = (),
        mode: Literal["live", "shadow", "eval", "replay"] = "live",
        workflow: str | None = None,
        node: str | None = None,
        visit: str | None = None,
    ) -> ActionResult:
        """Propose a write from outside a Honeyguide run.

        This is the entry point for code that does not run on the Honeyguide runtime, for
        example an agent built on another framework. ``idempotency_key`` identifies the
        intent: calling again with the same key continues the same action. Pass the
        ``provenance`` of the data that influenced the proposal so that policy can use it.
        ``workflow``, ``node`` and ``visit`` say where the proposal came from, and the
        ledger keeps them with the action: for an agent framework, the agent, the tool and
        the id of the tool call.
        """
        body = params.model_dump(mode="json") if isinstance(params, BaseModel) else dict(params)
        proposal = ActionProposal(
            action=action,
            params=body,
            rationale=rationale,
            evidence=tuple(evidence),
            provenance=provenance or Provenance.empty(),
            proposed_by=f"user:{scope.principal.id}",
        )
        return await self.submit(
            proposal,
            scope=scope,
            action_id=stable_id("act", scope.tenant_id, idempotency_key),
            origin=ActionOrigin(workflow=workflow, node=node, visit=visit, mode=mode),
        )

    async def submit(
        self,
        proposal: ActionProposal,
        *,
        scope: Scope,
        action_id: str,
        origin: ActionOrigin,
        emit: StageEmitter | None = None,
    ) -> ActionResult:
        """Advance the action as far as it can go and report where it stands."""
        sub = _Submission(proposal=proposal, scope=scope, origin=origin, emit=emit, claim=new_id("claim"))
        record = await self.ledger.find(action_id)
        if record is None:
            record = await self._open(action_id, sub)
        else:
            if record.tenant_id != scope.tenant_id:
                raise TenantIsolationError(f"action {action_id} belongs to another tenant")
            if record.proposal_hash != proposal_fingerprint(proposal):
                raise ValidationFailedError(
                    f"action id {action_id} was already used for a different proposal; "
                    "an action id must identify one intent"
                )
            if record.state is ActionState.CANCELLED and record.compensated_by is None:
                # The run ended, the action was set aside, and now the run is back (it was
                # retried). The action starts over from the record as it is today. An action
                # that writes several records keeps the writes it has made.
                record = await self._move(
                    record,
                    ActionState.PROPOSED,
                    sub,
                    stage="reopened",
                    approval_id=None,
                    reasons=[],
                    retry_after=None,
                    ready_at=None,
                    reserved_at=None,
                    completed_at=None,
                )
        return await self._advance(record, sub)

    async def resume(self, action_id: str, *, emit: StageEmitter | None = None) -> ActionResult:
        """Continue an action from the ledger alone, using the proposal and scope stored there."""
        record = await self.ledger.get(action_id)
        return await self._advance(record, _from_ledger(record, emit))

    async def _advance(
        self, record: ActionRecord, sub: _Submission, *, only: frozenset[ActionState] | None = None
    ) -> ActionResult:
        """Run stage handlers until the action is terminal or has to wait.

        With ``only``, stop as soon as the action is in a state outside that set.
        """
        for _ in range(_MAX_TRANSITIONS):
            if record.terminal:
                return await self._finish(record)
            if only is not None and record.state not in only:
                return record.result()
            outcome = await self._handlers[record.state](record, sub)
            if isinstance(outcome, ActionResult):
                return outcome
            record = outcome
        raise HoneyguideError(f"action {record.action_id} did not settle after {_MAX_TRANSITIONS} stages")

    async def _open(self, action_id: str, sub: _Submission) -> ActionRecord:
        spec = self.registry.find(sub.proposal.action)
        if spec is None:
            known = ", ".join(self.registry.names()) or "none"
            record, created = await self.ledger.create(
                action_id=action_id,
                scope=sub.scope,
                proposal=sub.proposal,
                origin=sub.origin,
                state=ActionState.INVALID,
                reasons=[f"no action named {sub.proposal.action!r} is registered (registered: {known})"],
            )
        else:
            record, created = await self.ledger.create(
                action_id=action_id,
                scope=sub.scope,
                proposal=sub.proposal,
                origin=sub.origin,
                connector=spec.connector,
                object_type=spec.object_type,
                risk=spec.risk,
            )
        if created:
            await self._emit(
                sub,
                record,
                "proposed",
                {"action": record.action, "risk": record.risk.name.lower(), "reasons": record.reasons},
            )
        return record

    async def _finish(self, record: ActionRecord) -> ActionResult:
        if record.compensates and record.state is ActionState.SUCCEEDED:
            original = await self.ledger.find(record.compensates)
            if original is not None and original.compensated_by is None:
                await self.ledger.set_fields(original.action_id, compensated_by=record.action_id)
                await self.ledger.note(original.action_id, "compensated", {"by": record.action_id})
        return record.result()

    # -- small helpers ---------------------------------------------------------------------------

    async def _emit(
        self, sub: _Submission, record: ActionRecord, stage: str, data: Mapping[str, Any]
    ) -> None:
        if sub.emit is not None:
            await sub.emit(stage, {"state": record.state.value, **data})

    async def _move(
        self,
        record: ActionRecord,
        to: ActionState,
        sub: _Submission,
        *,
        stage: str | None = None,
        data: Mapping[str, Any] | None = None,
        guard: Mapping[str, Any] | None = None,
        notes: Sequence[tuple[str, Mapping[str, Any]]] = (),
        **changes: Any,
    ) -> ActionRecord:
        """Compare-and-set the action's state. If someone else moved it first, return what is there now.

        ``notes`` are the stages that led here (validated, previewed, decided). They are
        recorded with the move or not at all, so two workers racing through the same stage
        leave one set of entries.
        """
        to = await self._ending(record, to, changes)
        _account_for_writes(record, to, changes)
        payload = dict(data or {})
        if changes.get("reasons"):
            payload["reasons"] = list(changes["reasons"])
        moved = await self.ledger.transition(
            record, to, stage=stage, data=payload, guard=guard, notes=notes, **changes
        )
        if moved is None:
            return await self.ledger.get(record.action_id)
        for note_stage, note_data in notes:
            await self._emit(sub, record, note_stage, note_data)
        await self._emit(sub, moved, stage or to.value, payload)
        return moved

    async def _ending(self, record: ActionRecord, to: ActionState, changes: dict[str, Any]) -> ActionState:
        """The state in which an action ends that is about to end in ``to``.

        An action does not end as not written while an earlier attempt may have gone through:
        a person finds out. That is so when the answer of an attempt was lost, the target could
        not say whether the write had arrived, and it was going to be sent again.
        """
        if to not in _NOT_WRITTEN or record.attempts == 0:
            return to
        unclear = False
        for event in await self.ledger.events(record.action_id):
            if event.stage == "reconciled":
                unclear = str(event.data.get("how", "")).startswith(_UNCLEAR)
            elif event.stage == "part_written":
                unclear = False
        if not unclear:
            return to
        changes["reasons"] = [*(changes.get("reasons") or []), _MAYBE_WRITTEN]
        return ActionState.NEEDS_HUMAN

    async def _defer(
        self,
        record: ActionRecord,
        sub: _Submission,
        why: str,
        *,
        retry_at: float,
        give_up: ActionState,
    ) -> ActionRecord | ActionResult:
        """Report ``pending_retry``, or end the action if it has waited past the deadline."""
        now = self.clock.now()
        since = record.ready_at if record.ready_at is not None else record.updated_at
        waited = now - since
        if waited > self.settings.pending_deadline_seconds:
            return await self._move(
                record,
                give_up,
                sub,
                reasons=[f"gave up after waiting {waited:.0f}s: {why}", *record.reasons],
            )
        waiting = record.result(status=ActionStatus.PENDING_RETRY, retry_after=max(retry_at, now))
        if await self._ending(record, give_up, {}) is not ActionState.NEEDS_HUMAN:
            return waiting
        return waiting.model_copy(update={"reasons": [f"{UNSETTLED}: {why}", *record.reasons]})

    def _connector(self, name: str) -> Connector | None:
        return self.connectors.get(name)

    def _caps(self, tenant_id: str) -> BlastRadius:
        return self.settings.tenant_blast_radius.get(tenant_id, self.settings.blast_radius)

    def _max_attempts(self, record: ActionRecord) -> int:
        spec = self.registry.find(record.action)
        if spec is not None and spec.max_attempts is not None:
            return spec.max_attempts
        return self.settings.max_attempts

    def _throttle_key(self, record: ActionRecord) -> str:
        return f"{record.tenant_id}:{record.connector}"

    def _bucket(self, connector: str) -> TokenBucket | None:
        rate = self.settings.writes_per_second
        if rate is None:
            return None
        bucket = self._buckets.get(connector)
        if bucket is None:
            bucket = self._buckets[connector] = TokenBucket(rate, clock=self.clock)
        return bucket

    async def _kill_switches(self, record: ActionRecord) -> list[str]:
        engaged = await self.controls.engaged(
            control_keys(
                tenant_id=record.tenant_id,
                connector=record.connector or None,
                workflow=record.workflow,
                action=record.action,
            )
        )
        return [
            f"kill switch {switch.scope_key} is engaged" + (f": {switch.reason}" if switch.reason else "")
            for switch in engaged
        ]

    def _shadow(self, record: ActionRecord, connector: Connector) -> bool:
        if (
            record.mode == "shadow"
            or self.settings.shadow
            or record.tenant_id in self.settings.shadow_tenants
        ):
            return True
        return (
            record.mode in ("eval", "replay")
            and not self.settings.writes_in_eval
            and not getattr(connector, "simulated", False)
        )

    async def _shadowed(self, record: ActionRecord, sub: _Submission) -> ActionRecord:
        """End an action that was going to be written when shadow mode was turned on."""
        return await self._move(
            record, ActionState.SHADOWED, sub, reasons=["shadow mode: would be written"], retry_after=None
        )

    async def _read(self, connector: Connector, scope: Scope, object_type: str, record_id: str) -> Record:
        """Read a record with a timeout and a few quick retries on transient failures."""
        policy = self.settings.read_retry
        timeout = self.settings.read_timeout
        failures = 0
        while True:
            try:
                call = connector.read(scope, object_type, record_id)
                return await asyncio.wait_for(call, timeout) if timeout is not None else await call
            except (NotFoundError, PermanentError):
                raise
            except Exception as exc:
                failures += 1
                if failures >= policy.max_attempts or not RetryPolicy.is_retryable(exc):
                    raise
                await self.clock.sleep(policy.delay(failures))

    # -- validate and preview --------------------------------------------------------------------

    async def _plan(self, record: ActionRecord, sub: _Submission) -> _Plan | list[str]:
        """Turn the proposal into the write it asks for, or say why it is not acceptable."""
        if sub.plan is not None:
            return sub.plan
        spec = self.registry.find(record.action)
        connector_name = spec.connector if spec is not None else record.connector
        object_type = spec.object_type if spec is not None else record.object_type
        connector = self._connector(connector_name)
        if connector is None:
            known = ", ".join(sorted(self.connectors)) or "none"
            return [f"no connector named {connector_name!r} is configured (configured: {known})"]

        params: BaseModel
        if record.compensates is not None:
            try:
                compensation = _CompensationParams.model_validate(record.proposal.params)
            except Exception as exc:
                return [f"invalid compensation: {exc}"]
            params = compensation
            if compensation.parts:
                write = Write.several(
                    *(
                        Write.update(p.record_id, p.changes, object_type=p.object_type)
                        for p in compensation.parts
                    )
                )
            elif compensation.record_id is not None:
                write = Write.update(compensation.record_id, compensation.changes)
            else:
                return ["invalid compensation: it names no record"]
        else:
            if spec is None:
                return [f"no action named {record.action!r} is registered"]
            validated, errors = spec.validate_params(record.proposal.params)
            if validated is None:
                return [f"invalid parameters: {error}" for error in errors]
            params = validated
            try:
                write = await spec.make_write(validated)
            except ConfigurationError:
                raise
            except Exception as exc:
                return [f"the action could not plan its write: {type(exc).__name__}: {exc}"]

        problems = self._check_write(spec, connector, connector_name, object_type, write)
        if problems:
            return problems
        sub.plan = _Plan(spec=spec, connector=connector, object_type=object_type, write=write, params=params)
        return sub.plan

    def _check_write(
        self,
        spec: ActionSpec | None,
        connector: Connector,
        connector_name: str,
        object_type: str,
        write: Write,
    ) -> list[str]:
        if write.operation != "several":
            return self._check_one(spec, connector, connector_name, object_type, write)
        if not write.parts:
            return ["the action asks for several writes and gives none"]
        if len(write.parts) > MAX_WRITES:
            return [f"the action asks for {len(write.parts)} writes; one action makes at most {MAX_WRITES}"]
        problems: list[str] = []
        first: dict[tuple[str, str], int] = {}
        for number, part in enumerate(write.parts, 1):
            if part.operation == "several":
                problems.append(
                    f"write {number} is several writes itself: list them all in one Write.several(...)"
                )
                continue
            if part.record_id is not None:
                # The diffs are made, and approved, before anything is written. The second
                # write would be for the record as it was before the first one.
                kind = part.object_type or object_type
                before = first.setdefault((kind, part.record_id), number)
                if before != number:
                    problems.append(
                        f"write {number} is for {kind}/{part.record_id}, as write {before} is: "
                        "an action writes a record once, so put its changes into one write"
                    )
                    continue
            problems.extend(
                f"write {number}: {problem}"
                for problem in self._check_one(spec, connector, connector_name, object_type, part)
            )
        return problems

    def _check_one(
        self,
        spec: ActionSpec | None,
        connector: Connector,
        connector_name: str,
        object_type: str,
        write: Write,
    ) -> list[str]:
        if write.operation == "call" and not isinstance(connector, CallConnector):
            return [f"connector {connector_name!r} does not take calls"]
        if write.operation == "delete" and not isinstance(connector, DeleteConnector):
            return [f"connector {connector_name!r} does not delete records"]
        kind = write.object_type or object_type
        return self._check_fields(spec, connector.object_spec(kind), write, kind, object_type)

    @staticmethod
    def _check_fields(
        spec: ActionSpec | None, schema: ObjectSpec | None, write: Write, kind: str, own_type: str
    ) -> list[str]:
        problems: list[str] = []
        if write.operation == "call":
            # The arguments of a call are checked against the operation's own schema when
            # the action validates its parameters; they are not fields of a record.
            return problems
        if write.operation == "update" and not write.record_id:
            problems.append("an update needs a record id")
        if write.operation == "delete":
            if not write.record_id:
                problems.append("a delete needs a record id")
            if write.changes:
                problems.append("a delete takes no field changes")
            return problems
        if not write.changes:
            problems.append("the action asks for no field changes")
        allowed = spec.fields if spec is not None else None
        for name, value in write.changes.items():
            # A plain name on the allowlist is a field of the action's own object type; a field
            # of another object type is listed as "Type.Field".
            listed = f"{kind}.{name}"
            if allowed is not None and listed not in allowed and (kind != own_type or name not in allowed):
                shown = name if kind == own_type else listed
                problems.append(f"field {shown!r} is not on this action's allowlist")
                continue
            if schema is None:
                continue
            field = schema.fields.get(name)
            if field is None:
                problems.append(f"{schema.name} has no field {name!r}")
                continue
            if write.operation == "update" and not field.writable:
                problems.append(f"{schema.name}.{name} is not writable")
                continue
            if value is None:
                if field.required:
                    problems.append(f"{schema.name}.{name} is required")
                continue
            if field.type == "enum" and field.values and value not in field.values:
                problems.append(f"{value!r} is not a valid value for {schema.name}.{name}")
            elif field.type == "number" and (isinstance(value, bool) or not isinstance(value, int | float)):
                problems.append(f"{schema.name}.{name} must be a number")
            elif field.type == "boolean" and not isinstance(value, bool):
                problems.append(f"{schema.name}.{name} must be true or false")
            elif field.type in ("string", "text", "email", "id", "datetime") and not isinstance(value, str):
                problems.append(f"{schema.name}.{name} must be a string")
            if field.max_length is not None and isinstance(value, str) and len(value) > field.max_length:
                problems.append(f"{schema.name}.{name} is longer than {field.max_length} characters")
        if write.operation == "create" and schema is not None:
            for field in schema.fields.values():
                if field.required and write.changes.get(field.name) is None:
                    problems.append(f"{schema.name}.{field.name} is required")
        return problems

    async def _preview(
        self, plan: _Plan, scope: Scope, *, keep: Sequence[ActionDiff] = ()
    ) -> tuple[ActionDiff, Record | None, list[Record | None]]:
        """Read the records and compute the exact change the write would make.

        Returns the diff, the record of a write to one record, and the record of each write.
        For an action that writes several records, ``keep`` holds the diffs of the writes
        that were already made: those records are not read again.
        """
        write = plan.write
        if write.operation != "several":
            diff, current = await self._preview_one(plan.connector, scope, plan.object_type, write)
            return diff, current, [current]
        parts = list(keep)
        records: list[Record | None] = [None] * len(parts)
        for part in write.parts[len(parts) :]:
            part_diff, current = await self._preview_one(plan.connector, scope, plan.object_type, part)
            parts.append(part_diff)
            records.append(current)
        diff = ActionDiff(
            connector=plan.connector.name,
            object_type=plan.object_type,
            record_id=None,
            operation="several",
            parts=tuple(parts),
        )
        return diff, None, records

    @staticmethod
    def _writes_made(record: ActionRecord, plan: _Plan) -> tuple[ActionDiff, ...] | None:
        """The diffs of the writes that an action that writes several records has made so far.

        ``None`` when the action's code has changed since, and no longer starts with those writes.
        """
        if record.diff is None or record.receipt is None:
            return ()
        made = record.diff.parts[: len(record.receipt.parts)]
        planned = [
            (write.operation, write.object_type or plan.object_type, write.record_id)
            for write in plan.write.parts[: len(made)]
        ]
        if planned != [(part.operation, part.object_type, part.record_id) for part in made]:
            return None
        return made

    async def _preview_one(
        self, connector: Connector, scope: Scope, own_type: str, write: Write
    ) -> tuple[ActionDiff, Record | None]:
        kind = write.object_type or own_type
        if write.operation in ("create", "call"):
            changes = tuple(
                FieldChange(field=name, before=None, after=value)
                for name, value in sorted(write.changes.items())
            )
            diff = ActionDiff(
                connector=connector.name,
                object_type=kind,
                record_id=write.record_id,
                operation=write.operation,
                changes=changes,
            )
            return diff, None
        assert write.record_id is not None
        if write.operation == "delete":
            try:
                current = await self._read(connector, scope, kind, write.record_id)
            except NotFoundError:
                # Already gone: a delete without a version has nothing left to do.
                return ActionDiff(
                    connector=connector.name, object_type=kind, record_id=write.record_id, operation="delete"
                ), None
            gone = tuple(
                FieldChange(field=name, before=value, after=None)
                for name, value in sorted(current.fields.items())
            )
            diff = ActionDiff(
                connector=connector.name,
                object_type=kind,
                record_id=write.record_id,
                operation="delete",
                record_version=current.version,
                changes=gone,
            )
            return diff, current
        current = await self._read(connector, scope, kind, write.record_id)
        changes = tuple(
            FieldChange(field=name, before=current.fields.get(name), after=value)
            for name, value in sorted(write.changes.items())
            if current.fields.get(name) != value
        )
        diff = ActionDiff(
            connector=connector.name,
            object_type=kind,
            record_id=write.record_id,
            operation="update",
            record_version=current.version,
            changes=changes,
        )
        return diff, current

    async def _invariants(
        self,
        record: ActionRecord,
        plan: _Plan,
        sub: _Submission,
        target: Record | None,
        records: Sequence[Record | None] = (),
    ) -> list[str]:
        if plan.spec is None or record.compensates is not None:
            return []
        check: Check[Any] = Check(
            params=plan.params,
            write=plan.write,
            record=target,
            scope=sub.scope,
            proposal=record.proposal,
            connector=plan.connector,
            object_type=plan.object_type,
            records=list(records),
        )
        problems: list[str] = []
        for invariant in plan.spec.invariants:
            name = getattr(invariant, "__name__", "invariant")
            try:
                outcome = invariant(check)
                if isinstance(outcome, Awaitable):
                    outcome = await outcome
            except Exception as exc:
                # An invariant that cannot be evaluated must not pass.
                log.exception("invariant %s of %s raised", name, record.action)
                problems.append(f"invariant {name} could not be evaluated: {type(exc).__name__}")
                continue
            if outcome:
                problems.append(str(outcome))
        return problems

    async def _decide(
        self,
        record: ActionRecord,
        sub: _Submission,
        diff: ActionDiff,
        target: Record | None,
        radius: dict[str, int],
    ) -> PolicyDecision:
        request = PolicyInput(
            tenant_id=record.tenant_id,
            principal=sub.scope.principal,
            action=record.action,
            risk=record.risk,
            connector=diff.connector,
            object_type=diff.object_type,
            record_id=diff.record_id,
            operation=diff.operation,
            params=record.proposal.params,
            diff=diff,
            record=dict(target.fields) if target is not None else {},
            provenance=record.proposal.provenance,
            origin=record.origin,
            blast_radius=radius,
            compensates=record.compensates,
            now=self.clock.now(),
        )
        try:
            return await self.policy.decide(request)
        except Exception as exc:
            # A policy engine that fails must not become permission to write.
            log.exception("policy engine failed for %s", record.action_id)
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reasons=[f"the policy engine failed: {type(exc).__name__}"],
                engine=getattr(self.policy, "name", "policy"),
            )

    def _approvers(self, decision: PolicyDecision, spec: ActionSpec | None) -> list[str]:
        """Who may approve: whom policy names, else whom the action names, else the default."""
        return (
            list(decision.approvers)
            or (list(spec.approvers) if spec is not None else [])
            or list(self.settings.default_approvers)
        )

    async def _still_approved(self, record: ActionRecord, decision: PolicyDecision) -> bool:
        """Whether the people who approved the action are the ones, and as many, as policy asks for now."""
        approval = await self.approvals.find(record.approval_id) if record.approval_id else None
        if approval is None:
            return False
        allowed = set(self._approvers(decision, self.registry.find(record.action)))
        if approval.escalated:
            allowed.update(approval.escalate_to)
        approved_by = {
            vote.approver
            for vote in approval.decisions
            if vote.decision == "approve"
            and allowed.intersection({vote.identity, vote.on_behalf_of, f"user:{vote.approver}"})
        }
        return len(approved_by) >= decision.required_approvals

    async def _request_approval(
        self,
        record: ActionRecord,
        plan: _Plan,
        sub: _Submission,
        diff: ActionDiff,
        decision: PolicyDecision,
        reasons: Sequence[str],
    ) -> ApprovalRequest:
        spec = plan.spec
        approvers = self._approvers(decision, spec)
        timeout = self.settings.approval_timeout
        if spec is not None and spec.approval_timeout is not None:
            timeout = spec.approval_timeout
        earlier = await self.approvals.for_action(record.action_id)
        for request in earlier:
            if request.diff_hash == diff.hash and request.status in (
                ApprovalStatus.PENDING,
                ApprovalStatus.APPROVED,
            ):
                # Asked before a crash or by a concurrent submit. An approval that was given
                # for exactly this diff stands, also when the action was reopened since.
                return request
        for request in earlier:
            if request.status is ApprovalStatus.PENDING:
                await self.approvals.void(request.approval_id, "replaced by a request for the current diff")
        # Numbered, so that a request that was closed is never reopened by asking again.
        approval_id = stable_id("apr", record.action_id, diff.hash, str(len(earlier)))
        return await self.approvals.request(
            approval_id=approval_id,
            action_id=record.action_id,
            tenant_id=record.tenant_id,
            action=record.action,
            diff=diff,
            approvers=approvers,
            required=decision.required_approvals,
            summary=diff.describe(),
            rationale=record.proposal.rationale,
            risk=record.risk,
            reasons=reasons,
            provenance=record.proposal.provenance.summary(),
            batch_key=spec.batch_key_for(record.proposal) if spec is not None else None,
            requested_by=f"user:{sub.scope.principal.id}",
            run_id=record.run_id,
            timeout_seconds=timeout,
            on_timeout=spec.on_timeout if spec is not None else "expire",
            escalate_to=spec.escalate_to if spec is not None else (),
        )

    # -- stage handlers --------------------------------------------------------------------------

    async def _on_proposed(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        plan = await self._plan(record, sub)
        if isinstance(plan, list):
            return await self._move(record, ActionState.INVALID, sub, reasons=plan)
        # An action that writes several records comes back here when the record of a write it
        # has not made yet changed, or after its run was retried. It keeps the writes it has
        # made: what is previewed and decided again is the rest.
        made = self._writes_made(record, plan)
        if made is None:
            return await self._move(record, ActionState.FAILED, sub, reasons=[_OTHER_WRITES])
        try:
            diff, target, records = await self._preview(plan, sub.scope, keep=made)
        except NotFoundError as exc:
            return await self._move(
                record,
                ActionState.FAILED if made else ActionState.INVALID,
                sub,
                reasons=[f"the record does not exist: {exc}"],
            )
        except PermanentError as exc:
            return await self._move(
                record,
                ActionState.FAILED if made else ActionState.INVALID,
                sub,
                reasons=[f"the record could not be read: {exc}"],
            )
        except Exception as exc:
            return await self._defer(
                record,
                sub,
                f"the record could not be read ({type(exc).__name__})",
                retry_at=self.clock.now() + self.settings.retry.delay(1),
                give_up=ActionState.FAILED,
            )

        notes: list[tuple[str, Mapping[str, Any]]] = [
            ("validated", {"operation": plan.write.operation, "fields": sorted(plan.write.changes)})
        ]
        now = self.clock.now()
        seen: dict[str, Any] = {
            "record_id": diff.record_id,
            "operation": diff.operation,
            "diff": diff,
            "diff_hash": diff.hash,
            "previewed_at": now,
        }
        if diff.is_empty:
            return await self._move(
                record,
                ActionState.NOOP,
                sub,
                notes=notes,
                reasons=[_NOTHING_TO_DO.get(diff.operation, "the record already has these values")],
                **seen,
            )
        if made and all(part.is_empty for part in diff.parts[len(made) :]):
            return await self._already_there(record, sub, diff, target)
        if not made:
            # Business rules are for the records as they were before the first write.
            problems = await self._invariants(record, plan, sub, target, records)
            if problems:
                return await self._move(
                    record, ActionState.INVALID, sub, notes=notes, reasons=problems, **seen
                )
        notes.append(
            (
                "previewed",
                {"diff": diff.describe(), "diff_hash": diff.hash, "record_version": diff.record_version},
            )
        )

        radius = await self.ledger.blast_radius(
            tenant_id=record.tenant_id, workflow=record.workflow, run_id=record.run_id
        )
        decision = await self._decide(record, sub, diff, target, radius)
        notes.append(
            (
                "decided",
                {
                    "effect": decision.effect.value,
                    "reasons": decision.reasons,
                    "rule_ids": decision.rule_ids,
                    "engine": decision.engine,
                    "provenance": record.proposal.provenance.summary(),
                },
            )
        )
        seen["decision"] = decision

        if self._shadow(record, plan.connector):
            verdict = {
                PolicyEffect.ALLOW: "would be written",
                PolicyEffect.DENY: "would be denied",
                PolicyEffect.REQUIRE_APPROVAL: "would need approval",
            }[decision.effect]
            return await self._move(
                record,
                ActionState.SHADOWED,
                sub,
                notes=notes,
                reasons=[f"shadow mode: {verdict}", *decision.reasons],
                **seen,
            )
        if decision.effect is PolicyEffect.DENY:
            return await self._move(
                record,
                ActionState.DENIED,
                sub,
                notes=notes,
                reasons=decision.reasons or ["denied by policy"],
                **seen,
            )
        if decision.effect is PolicyEffect.REQUIRE_APPROVAL:
            reasons = list(decision.reasons)
            if done := _made(diff, record.receipt):
                reasons.append(
                    f"{len(done)} of {len(diff.parts)} writes are made already, and this is about the rest: "
                    f"{_listed(done)}"
                )
            approval = await self._request_approval(record, plan, sub, diff, decision, reasons)
            return await self._move(
                record,
                ActionState.AWAITING_APPROVAL,
                sub,
                stage="approval_requested",
                data={
                    "approval_id": approval.approval_id,
                    "approvers": approval.approvers,
                    "required": approval.required,
                    "expires_at": approval.expires_at,
                },
                notes=notes,
                approval_id=approval.approval_id,
                reasons=reasons,
                **seen,
            )
        sub.fresh_preview = True
        return await self._move(record, ActionState.READY, sub, notes=notes, ready_at=now, reasons=[], **seen)

    async def _on_awaiting_approval(
        self, record: ActionRecord, sub: _Submission
    ) -> ActionRecord | ActionResult:
        approval = await self.approvals.find(record.approval_id) if record.approval_id else None
        if approval is None:
            return await self._move(
                record, ActionState.PROPOSED, sub, stage="approval_missing", approval_id=None
            )
        approval = await self.approvals.process_timeout(approval)
        if approval.status is ApprovalStatus.PENDING:
            return record.result(status=ActionStatus.AWAITING_APPROVAL, retry_after=approval.expires_at)
        if approval.status is ApprovalStatus.APPROVED:
            sub.fresh_preview = False
            return await self._move(
                record,
                ActionState.READY,
                sub,
                stage="approved",
                data={
                    "approval_id": approval.approval_id,
                    "approved_by": [v.approver for v in approval.decisions if v.decision == "approve"],
                },
                ready_at=self.clock.now(),
                reasons=[],
            )
        if approval.status is ApprovalStatus.REJECTED:
            rejections = [v for v in approval.decisions if v.decision == "reject"]
            reasons = [
                f"rejected by {vote.approver}" + (f": {vote.comment}" if vote.comment else "")
                for vote in rejections
            ]
            return await self._move(record, ActionState.REJECTED, sub, reasons=reasons or ["rejected"])
        if approval.status is ApprovalStatus.EXPIRED:
            return await self._move(
                record, ActionState.EXPIRED, sub, reasons=["nobody decided on the approval request in time"]
            )
        # Void: the diff this request was for no longer exists. Start again from the record as it is now.
        return await self._move(record, ActionState.PROPOSED, sub, stage="approval_void", approval_id=None)

    async def _on_ready(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        if record.retry_after is not None and record.retry_after > self.clock.now():
            return await self._defer(
                record,
                sub,
                "waiting to retry after attempts that got no answer",
                retry_at=record.retry_after,
                give_up=ActionState.BLOCKED,
            )
        plan = await self._plan(record, sub)
        if isinstance(plan, list):
            return await self._move(record, ActionState.INVALID, sub, reasons=plan)
        if self._shadow(record, plan.connector):
            return await self._shadowed(record, sub)
        fresh = sub.fresh_preview and plan.connector.capabilities.conditional_writes
        sub.fresh_preview = False
        if not fresh:
            # Time has passed since the preview (an approval, a retry, a restart). Look again.
            # The writes an action that writes several records has already made are not
            # looked at again: the action goes on from the first write it has not made.
            keep = self._writes_made(record, plan)
            if keep is None:
                return await self._move(record, ActionState.FAILED, sub, reasons=[_OTHER_WRITES])
            try:
                diff, target, records = await self._preview(plan, sub.scope, keep=keep)
            except NotFoundError:
                return await self._move(
                    record, ActionState.FAILED, sub, reasons=["the record no longer exists"]
                )
            except PermanentError as exc:
                return await self._move(
                    record, ActionState.FAILED, sub, reasons=[f"the record could not be read: {exc}"]
                )
            except Exception as exc:
                return await self._defer(
                    record,
                    sub,
                    f"the record could not be read ({type(exc).__name__})",
                    retry_at=self.clock.now() + self.settings.retry.delay(1),
                    give_up=ActionState.FAILED,
                )
            left = diff.parts[len(keep) :] if diff.operation == "several" else (diff,)
            if all(part.is_empty for part in left):
                return await self._already_there(record, sub, diff, target)
            if diff.hash != record.diff_hash:
                outcome = await self._diff_changed(record, sub, diff, target)
                if outcome.state is not ActionState.READY:
                    return outcome
                record = outcome
            if not keep:
                # Business rules are checked before anything is written. Once some writes of
                # the action are made, the rest is checked against the approved diff only.
                problems = await self._invariants(record, plan, sub, target, records)
                if problems:
                    return await self._move(record, ActionState.INVALID, sub, reasons=problems)
        sub.conflict_counted = False

        engaged = await self._kill_switches(record)
        if engaged:
            return await self._move(record, ActionState.BLOCKED, sub, reasons=engaged)
        now = self.clock.now()
        until = await self.ledger.throttled_until(self._throttle_key(record))
        if until is not None:
            return await self._defer(
                record,
                sub,
                "the target asked for fewer requests",
                retry_at=until,
                give_up=ActionState.BLOCKED,
            )
        breaker = self.breakers.get(f"connector:{record.connector}")
        if breaker.state is BreakerState.OPEN:
            return await self._defer(
                record,
                sub,
                f"the circuit breaker for {record.connector} is open",
                retry_at=now + breaker.retry_after,
                give_up=ActionState.BLOCKED,
            )

        caps = self._caps(record.tenant_id)
        async with self.db.transaction():
            await self.db.advisory_lock(f"honeyguide.blast:{record.tenant_id}")
            radius = await self.ledger.blast_radius(
                tenant_id=record.tenant_id, workflow=record.workflow, run_id=record.run_id
            )
            exceeded = self._cap_exceeded(record, caps, radius)
            if exceeded is not None:
                changes: dict[str, Any] = {"reasons": [exceeded]}
                ending = await self._ending(record, ActionState.BLOCKED, changes)
                _account_for_writes(record, ending, changes)
                moved = await self.ledger.transition(
                    record,
                    ending,
                    data={"blast_radius": radius, "reasons": changes["reasons"]},
                    **changes,
                )
            else:
                moved = await self.ledger.transition(
                    record,
                    ActionState.RESERVED,
                    data={"blast_radius": radius, "idempotency_key": record.action_id},
                    idempotency_key=record.action_id,
                    writes=record.diff.writes if record.diff is not None else 1,
                    reserved_at=now,
                    retry_after=None,
                )
        if moved is None:
            return await self.ledger.get(record.action_id)
        await self._emit(sub, moved, moved.state.value, {"blast_radius": radius, "reasons": moved.reasons})
        if moved.state is ActionState.RESERVED:
            crashpoint("actions.after_reserve")
        return moved

    async def _already_there(
        self, record: ActionRecord, sub: _Submission, diff: ActionDiff, target: Record | None
    ) -> ActionRecord:
        """The record holds the intended values before this attempt wrote anything."""
        sent = record.diff
        now = self.clock.now()
        receipt: WriteReceipt | None = None
        changes: dict[str, Any] = {}
        how = "the record holds the values an earlier attempt sent"
        if sent is not None and sent.operation == "several":
            made = list(record.receipt.parts) if record.receipt is not None else []
            if record.attempts > 0 or made:
                # The writes not made yet are in place already: by an earlier attempt that
                # nobody could tell had arrived, or by someone else.
                rest = [_unchanged(part) for part in diff.parts[len(made) :]]
                receipt = WriteReceipt(object_type=sent.object_type, id="", version="", parts=[*made, *rest])
                how = "the records hold the values this action writes"
                # What is in place without this action is not one of its writes. Only the
                # first write that is not recorded as made can have been sent before.
                parts = list(diff.parts)
                if record.attempts > 0:
                    unsure = next(
                        (i for i, part in enumerate(sent.parts) if i >= len(made) and not part.is_empty), None
                    )
                    if unsure is not None and unsure < len(parts):
                        parts[unsure] = sent.parts[unsure]
                as_made = diff.model_copy(update={"parts": tuple(parts)})
                changes = {"diff": as_made, "diff_hash": as_made.hash}
        elif record.attempts > 0 and sent is not None and sent.operation == "delete":
            # A delete was sent before and nobody could tell whether it arrived. It did.
            receipt = WriteReceipt(object_type=sent.object_type, id=sent.record_id or "", version="")
            how = "the record is gone after an earlier attempt sent the delete"
        elif record.attempts > 0 and sent is not None and target is not None:
            # A write was sent before and nobody could tell whether it arrived. It did.
            receipt = WriteReceipt(
                object_type=sent.object_type,
                id=target.id,
                version=target.version,
                changed_fields=sorted(sent.after_values()),
            )
        if receipt is not None:
            return await self._move(
                record,
                ActionState.WRITTEN,
                sub,
                stage="reconciled",
                data={"outcome": "applied", "how": how},
                receipt=receipt,
                record_id=receipt.id or None,
                reserved_at=record.reserved_at if record.reserved_at is not None else now,
                wrote_at=record.wrote_at if record.wrote_at is not None else now,
                reasons=[],
                **changes,
            )
        return await self._move(
            record,
            ActionState.NOOP,
            sub,
            reasons=[_NOTHING_TO_DO.get(diff.operation, "the record already has the intended values")],
            diff=diff,
            diff_hash=diff.hash,
        )

    async def _diff_changed(
        self, record: ActionRecord, sub: _Submission, diff: ActionDiff, target: Record | None
    ) -> ActionRecord:
        """The record is not as it was when the change was previewed, decided on and approved.

        Returns the action in ``ready`` only when what was decided still stands. Otherwise
        the action goes back to ``proposed`` to be previewed and decided again, or ends.
        """
        old = record.diff
        counted, sub.conflict_counted = sub.conflict_counted, False
        if self.settings.approval_binding == "fields" and old is not None and _bound(diff) == _bound(old):
            # Only other fields changed. Policy looks at the record as it is now. An approval of
            # exactly these field changes stands unless policy has become stricter.
            radius = await self.ledger.blast_radius(
                tenant_id=record.tenant_id, workflow=record.workflow, run_id=record.run_id
            )
            decision = await self._decide(record, sub, diff, target, radius)
            if decision.effect is PolicyEffect.DENY:
                if record.approval_id:
                    await self.approvals.void(record.approval_id, "policy now denies the change")
                return await self._move(
                    record,
                    ActionState.DENIED,
                    sub,
                    reasons=decision.reasons or ["denied by policy"],
                    diff=diff,
                    diff_hash=diff.hash,
                    decision=decision,
                )
            if decision.effect is PolicyEffect.ALLOW or await self._still_approved(record, decision):
                return await self._move(
                    record,
                    ActionState.READY,
                    sub,
                    stage="rebased",
                    data={"record_version": diff.record_version, "diff_hash": diff.hash},
                    diff=diff,
                    diff_hash=diff.hash,
                )
        if record.approval_id:
            await self.approvals.void(record.approval_id, "the record changed after the preview")
        conflicts = record.conflicts + (0 if counted else 1)
        data = {
            "was": old.describe() if old is not None else None,
            "now": diff.describe(),
            "record_version": diff.record_version,
        }
        if conflicts > self.settings.max_conflicts:
            return await self._move(
                record,
                ActionState.CONFLICT,
                sub,
                data=data,
                conflicts=conflicts,
                reasons=[f"the record changed {conflicts} times while this action was in flight"],
            )
        return await self._move(
            record,
            ActionState.PROPOSED,
            sub,
            stage="diff_changed",
            data=data,
            conflicts=conflicts,
            approval_id=None,
            decision=None,
            ready_at=None,
        )

    @staticmethod
    def _cap_exceeded(record: ActionRecord, caps: BlastRadius, radius: Mapping[str, int]) -> str | None:
        # The writes that are made already are in the radius.
        weight = (
            record.diff.writes - len(_made(record.diff, record.receipt)) if record.diff is not None else 1
        )
        more = f", and this action writes {weight} records" if weight > 1 else ""
        if caps.per_run is not None and record.run_id and radius["run"] + weight > caps.per_run:
            return (
                f"blast-radius cap: this run has already made {radius['run']} writes{more} "
                f"(limit {caps.per_run})"
            )
        if (
            caps.workflow_per_hour is not None
            and record.workflow
            and radius["workflow_last_hour"] + weight > caps.workflow_per_hour
        ):
            return (
                f"blast-radius cap: workflow {record.workflow} made {radius['workflow_last_hour']} writes "
                f"in the last hour{more} (limit {caps.workflow_per_hour})"
            )
        if caps.tenant_per_hour is not None and radius["tenant_last_hour"] + weight > caps.tenant_per_hour:
            return (
                f"blast-radius cap: the tenant made {radius['tenant_last_hour']} writes in the last hour{more} "
                f"(limit {caps.tenant_per_hour})"
            )
        return None

    async def _on_reserved(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        now = self.clock.now()
        if record.retry_after is not None and record.retry_after > now:
            return await self._defer(
                record,
                sub,
                "waiting to retry after an earlier attempt",
                retry_at=record.retry_after,
                give_up=ActionState.BLOCKED,
            )
        limit = self._max_attempts(record)
        if record.attempts >= limit:
            return await self._move(
                record,
                ActionState.FAILED,
                sub,
                reasons=[f"{_what(record.diff)} did not go through in {record.attempts} attempts"],
            )
        connector = self._connector(record.connector)
        if connector is not None and self._shadow(record, connector):
            return await self._shadowed(record, sub)
        engaged = await self._kill_switches(record)
        if engaged:
            return await self._move(record, ActionState.BLOCKED, sub, reasons=engaged)
        until = await self.ledger.throttled_until(self._throttle_key(record))
        if until is not None:
            return await self._defer(
                record,
                sub,
                "the target asked for fewer requests",
                retry_at=until,
                give_up=ActionState.BLOCKED,
            )
        bucket = self._bucket(record.connector)
        if bucket is not None:
            wait = bucket.acquire()
            if wait > 0:
                return await self._defer(
                    record,
                    sub,
                    "the write rate limit was reached",
                    retry_at=now + wait,
                    give_up=ActionState.BLOCKED,
                )
        breaker = self.breakers.get(f"connector:{record.connector}")
        if not breaker.allow():
            return await self._defer(
                record,
                sub,
                f"the circuit breaker for {record.connector} is open",
                retry_at=now + max(breaker.retry_after, 1.0),
                give_up=ActionState.BLOCKED,
            )
        claimed = await self.ledger.transition(
            record,
            ActionState.EXECUTING,
            data={"attempt": record.attempts + 1},
            claim_owner=sub.claim,
            claim_expires_at=now + self.settings.claim_seconds,
            attempts=record.attempts + 1,
            retry_after=None,
        )
        if claimed is None:
            breaker.release()
            return await self.ledger.get(record.action_id)
        await self._emit(sub, claimed, "executing", {"attempt": claimed.attempts})
        return await self._execute(claimed, sub)

    async def _send(
        self,
        connector: Connector,
        record: ActionRecord,
        diff: ActionDiff,
        scope: Scope,
        *,
        claim: str,
        key: str | None = None,
    ) -> WriteReceipt:
        """Send one write, on which the caller holds ``claim``, and return the target's answer."""
        caps = connector.capabilities
        key = (key or record.idempotency_key) if caps.idempotency_keys else None
        call: Awaitable[WriteReceipt]
        if diff.operation == "call":
            if not isinstance(connector, CallConnector):
                raise PermanentError(f"connector {connector.name!r} does not take calls")
            call = connector.call(scope, diff.object_type, diff.after_values(), idempotency_key=key)
        elif diff.operation == "delete":
            if not isinstance(connector, DeleteConnector):
                raise PermanentError(f"connector {connector.name!r} does not delete records")
            assert diff.record_id is not None
            call = connector.delete(
                scope,
                diff.object_type,
                diff.record_id,
                expected_version=diff.record_version if caps.conditional_writes else None,
                idempotency_key=key,
            )
        elif diff.operation == "create":
            call = connector.create(
                scope, diff.object_type, diff.after_values(), record_id=diff.record_id, idempotency_key=key
            )
        else:
            assert diff.record_id is not None
            call = connector.update(
                scope,
                diff.object_type,
                diff.record_id,
                diff.after_values(),
                expected_version=diff.record_version if caps.conditional_writes else None,
                idempotency_key=key,
            )
        timeout = self.settings.write_timeout
        if timeout is not None:
            return await asyncio.wait_for(call, timeout)
        renewal = asyncio.create_task(self._renew_claim(record.action_id, claim))
        try:
            return await call
        finally:
            renewal.cancel()
            await asyncio.wait({renewal})

    async def _renew_claim(self, action_id: str, claim: str) -> None:
        """Keep the claim on a write for as long as the write takes, until cancelled."""
        while True:
            await asyncio.sleep(self.settings.claim_seconds / 3)
            try:
                until = self.clock.now() + self.settings.claim_seconds
                if not await self.ledger.renew_claim(action_id, claim, until):
                    return  # it ran out while this process stood still, and someone else took over
            except Exception:
                log.exception("could not renew the claim on action %s", action_id)

    async def _execute(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        """Send the write. The caller holds the claim on ``record``."""
        diff = record.diff
        connector = self._connector(record.connector)
        guard = {"claim_owner": sub.claim}
        release: dict[str, Any] = {"claim_owner": None, "claim_expires_at": None}
        breaker = self.breakers.get(f"connector:{record.connector}")
        if diff is None or connector is None:
            breaker.release()
            return await self._move(
                record,
                ActionState.FAILED,
                sub,
                guard=guard,
                reasons=["the action has no previewed diff or its connector is gone"],
                **release,
            )
        # The last check before anything leaves the system.
        engaged = await self._kill_switches(record)
        if engaged:
            breaker.release()
            return await self._move(record, ActionState.BLOCKED, sub, guard=guard, reasons=engaged, **release)
        if diff.operation == "several":
            return await self._execute_parts(record, sub, connector, diff, breaker)
        crashpoint("actions.before_write")
        try:
            receipt = await self._send(connector, record, diff, sub.scope, claim=sub.claim)
        except Exception as exc:
            if diff.operation == "delete" and isinstance(exc, NotFoundError):
                breaker.record_success()
                return await self._move(
                    record,
                    ActionState.NOOP,
                    sub,
                    guard=guard,
                    reasons=["someone else deleted the record before this action did"],
                    **release,
                )
            return await self._write_failed(record, sub, exc, breaker, _what(diff))
        breaker.record_success()
        crashpoint("actions.after_write")
        written = await self._move(
            record,
            ActionState.WRITTEN,
            sub,
            guard=guard,
            data={"version": receipt.version, "idempotent_replay": receipt.idempotent_replay},
            receipt=receipt,
            record_id=receipt.id or None,
            wrote_at=self.clock.now(),
            **release,
        )
        crashpoint("actions.after_ledger_written")
        return written

    async def _write_failed(
        self,
        record: ActionRecord,
        sub: _Submission,
        exc: Exception,
        breaker: CircuitBreaker,
        what: str,
    ) -> ActionRecord:
        """Move an action whose write raised ``exc``. The caller holds the claim on ``record``."""
        guard = {"claim_owner": sub.claim}
        release: dict[str, Any] = {"claim_owner": None, "claim_expires_at": None}
        if isinstance(exc, VersionConflictError):
            breaker.record_success()
            conflicts = record.conflicts + 1
            data = {"expected": exc.expected, "actual": exc.actual}
            if conflicts > self.settings.max_conflicts:
                return await self._move(
                    record,
                    ActionState.CONFLICT,
                    sub,
                    guard=guard,
                    data=data,
                    conflicts=conflicts,
                    reasons=[f"the record changed {conflicts} times while this action was in flight"],
                    **release,
                )
            sub.conflict_counted = True
            sub.fresh_preview = False
            return await self._move(
                record,
                ActionState.READY,
                sub,
                guard=guard,
                stage="version_conflict",
                data=data,
                conflicts=conflicts,
                # The target refused this write, so it does not count as an attempt that may have landed.
                attempts=max(0, record.attempts - 1),
                reserved_at=None,
                **release,
            )
        if isinstance(exc, RateLimitedError):
            breaker.record_success()
            delay = exc.retry_after if exc.retry_after is not None else self.settings.rate_limit_backoff
            until = self.clock.now() + delay
            await self.ledger.throttle(self._throttle_key(record), until, str(exc))
            return await self._move(
                record,
                ActionState.RESERVED,
                sub,
                guard=guard,
                stage="rate_limited",
                data={"retry_after": until, "error": str(exc)},
                attempts=max(0, record.attempts - 1),
                retry_after=until,
                **release,
            )
        if isinstance(exc, PermanentError | NotFoundError | ValidationFailedError):
            breaker.record_success()  # the target answered; it is the request that is wrong
            return await self._move(
                record,
                ActionState.FAILED,
                sub,
                guard=guard,
                reasons=[f"{REFUSED}{what}: {exc}"],
                **release,
            )
        if isinstance(exc, TransientError):
            breaker.record_failure()
            if record.attempts >= self._max_attempts(record):
                return await self._move(
                    record,
                    ActionState.FAILED,
                    sub,
                    guard=guard,
                    reasons=[f"{what} failed {record.attempts} times, last with: {exc}"],
                    **release,
                )
            delay = self.settings.retry.delay(record.attempts, _jitter(record.action_id, record.attempts))
            return await self._move(
                record,
                ActionState.RESERVED,
                sub,
                guard=guard,
                stage="transient_error",
                data={"error": str(exc), "retry_in": delay},
                retry_after=self.clock.now() + delay,
                **release,
            )
        if not isinstance(exc, UncertainOutcomeError | TimeoutError | ConnectionError | OSError):
            # An error nobody planned for says nothing about whether the write was applied.
            log.error("write for %s failed in an unexpected way", record.action_id, exc_info=exc)
        breaker.record_failure()
        return await self._move(
            record,
            ActionState.UNCERTAIN,
            sub,
            guard=guard,
            data={"error": f"{type(exc).__name__}: {exc}"},
            reasons=[self._unanswered(exc, what)],
            **release,
        )

    def _unanswered(self, exc: Exception, what: str) -> str:
        """Why nobody knows whether a write arrived, for the person who has to find out."""
        text = str(exc)[:500]
        if isinstance(exc, UncertainOutcomeError) and text:
            return text
        if isinstance(exc, TimeoutError) and not text:
            limit = self.settings.write_timeout
            return f"{what} got no answer" + (f" within {limit:g} seconds" if limit is not None else "")
        return f"{what} raised {type(exc).__name__}" + (f": {text}" if text else "")

    def _part_key(self, record: ActionRecord, index: int) -> str:
        """The idempotency key of one write of an action that writes several records."""
        return f"{record.idempotency_key or record.action_id}:{index + 1}"

    async def _execute_parts(
        self,
        record: ActionRecord,
        sub: _Submission,
        connector: Connector,
        diff: ActionDiff,
        breaker: CircuitBreaker,
    ) -> ActionRecord | ActionResult:
        """Make the writes of an action that writes several records, from the first one not made.

        Each write is recorded in the ledger before the next one is sent, so that at most one
        write is in flight: after a crash, reconciliation has one write to find out about.
        """
        guard = {"claim_owner": sub.claim}
        release: dict[str, Any] = {"claim_owner": None, "claim_expires_at": None}
        made = list(record.receipt.parts) if record.receipt is not None else []
        total = len(diff.parts)
        changed: dict[str, Any] = {}
        sent_one = False
        for index in range(len(made), total):
            part = diff.parts[index]
            if part.is_empty:
                made.append(_unchanged(part))
                continue
            if sent_one:
                # A kill switch engaged while the earlier writes were made stops the rest.
                engaged = await self._kill_switches(record)
                if engaged:
                    breaker.release()
                    return await self._move(
                        record, ActionState.BLOCKED, sub, guard=guard, reasons=engaged, **release
                    )
            what = f"write {index + 1} of {total} ({part.describe()})"
            crashpoint("actions.before_write")
            try:
                receipt = await self._send(
                    connector, record, part, sub.scope, claim=sub.claim, key=self._part_key(record, index)
                )
            except Exception as exc:
                if part.operation == "delete" and isinstance(exc, NotFoundError):
                    # The record is gone: what this write was for holds.
                    receipt = WriteReceipt(object_type=part.object_type, id=part.record_id or "", version="")
                    if record.attempts <= 1:
                        # This was the first attempt, so someone else deleted it.
                        gone = part.model_copy(update={"record_version": None, "changes": ()})
                        parts = (*diff.parts[:index], gone, *diff.parts[index + 1 :])
                        diff = diff.model_copy(update={"parts": parts})
                        changed = {"diff": diff, "diff_hash": diff.hash, "writes": diff.writes}
                else:
                    return await self._write_failed(record, sub, exc, breaker, what)
            else:
                crashpoint("actions.after_write")
            breaker.record_success()
            sent_one = True
            made.append(receipt)
            if index + 1 == total:
                break
            data = {"write": index + 1, "of": total, "record_id": receipt.id, "version": receipt.version}
            moved = await self.ledger.transition(
                record,
                ActionState.EXECUTING,
                stage="part_written",
                data=data,
                guard=guard,
                receipt=WriteReceipt(object_type=diff.object_type, id="", version="", parts=made),
                # The next write has its own attempts, and the claim lasts for it as well.
                attempts=1,
                claim_expires_at=self.clock.now() + self.settings.claim_seconds,
                **changed,
            )
            if moved is None:
                # The claim expired and someone else took over. They find out what happened
                # to this write from the target, as after a crash.
                return await self.ledger.get(record.action_id)
            await self._emit(sub, moved, "part_written", data)
            record = moved
        written = await self._move(
            record,
            ActionState.WRITTEN,
            sub,
            guard=guard,
            data={"writes": diff.writes},
            receipt=WriteReceipt(object_type=diff.object_type, id="", version="", parts=made),
            wrote_at=self.clock.now(),
            **release,
            **changed,
        )
        crashpoint("actions.after_ledger_written")
        return written

    async def _on_executing(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        """Someone claimed this write. Wait for their claim to end, then find out what happened."""
        now = self.clock.now()
        if record.claim_expires_at is not None and record.claim_expires_at > now:
            waiting = record.result(status=ActionStatus.PENDING_RETRY, retry_after=record.claim_expires_at)
            return waiting.model_copy(update={"reasons": [IN_FLIGHT, *record.reasons]})
        return await self._move(
            record,
            ActionState.UNCERTAIN,
            sub,
            stage="claim_expired",
            guard={"claim_owner": record.claim_owner} if record.claim_owner is not None else None,
            data={"claim_owner": record.claim_owner},
            reasons=["the worker that was making the write stopped before it recorded an answer"],
            claim_owner=None,
            claim_expires_at=None,
        )

    async def _on_uncertain(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        """Reconcile: decide from the target's state whether the write was applied.

        Never by sending the write again and seeing what happens. A write that turns out
        not to have been applied goes back to ``ready``, so the record is looked at once
        more before anything is sent.
        """
        diff = record.diff
        connector = self._connector(record.connector)
        if diff is None or connector is None:
            return await self._move(
                record,
                ActionState.NEEDS_HUMAN,
                sub,
                reasons=["the action cannot be reconciled: its diff or connector is gone"],
            )
        if diff.operation == "several":
            return await self._reconcile_parts(record, sub, connector, diff)
        now = self.clock.now()
        try:
            found = await self._reconcile_one(connector, sub.scope, diff, record.idempotency_key)
        except NotFoundError:
            return await self._move(record, ActionState.FAILED, sub, reasons=["the record no longer exists"])
        except Exception as exc:
            return await self._defer(
                record,
                sub,
                f"the outcome of {_what(diff)} could not be checked ({type(exc).__name__})",
                retry_at=now + self.settings.retry.delay(1),
                give_up=ActionState.NEEDS_HUMAN,
            )
        if found.applied and found.receipt is not None:
            return await self._move(
                record,
                ActionState.WRITTEN,
                sub,
                stage="reconciled",
                data={"outcome": "applied", "how": found.how},
                receipt=found.receipt,
                record_id=found.receipt.id,
                wrote_at=record.wrote_at or now,
                reasons=[],
            )
        if found.applied is False:
            sub.fresh_preview = False
            return await self._move(
                record,
                ActionState.READY,
                sub,
                stage="reconciled",
                data={"outcome": "not_applied", "how": found.how},
                retry_after=self._try_again_at(record),
                reserved_at=None,
                reasons=[],
            )
        return await self._move(
            record,
            ActionState.NEEDS_HUMAN,
            sub,
            stage="reconciled",
            data={"outcome": "unknown"},
            reasons=[found.how, *record.reasons],
        )

    def _try_again_at(self, record: ActionRecord) -> float | None:
        """When a write whose answer was lost is sent again. ``None`` for at once.

        A single lost answer is tried again at once. When answers go on getting lost, the
        target needs time: attempts are then as far apart as after any other transient error.
        """
        if record.attempts <= 1 or record.reserved_at is None:
            return None
        lost = record.attempts - 1
        due = record.reserved_at + self.settings.retry.delay(lost, _jitter(record.action_id, lost))
        return due if due > self.clock.now() else None

    async def _reconcile_one(
        self, connector: Connector, scope: Scope, diff: ActionDiff, key: str | None
    ) -> _Reconciled:
        """Find out from the target whether one write was made.

        Raises ``NotFoundError`` when the record an update was for no longer exists.
        """
        caps = connector.capabilities
        if caps.idempotency_lookup and key:
            lookup = connector.find_by_idempotency_key(scope, key)
            timeout = self.settings.read_timeout
            found = await asyncio.wait_for(lookup, timeout) if timeout is not None else await lookup
            if found is not None:
                return _Reconciled(True, "the target has a write with this idempotency key", found)
            if caps.idempotency_keys:
                return _Reconciled(False, "the target has no write with this idempotency key")
        if diff.operation == "call":
            if caps.idempotency_keys:
                return _Reconciled(
                    False, f"{_UNCLEAR}the target runs a call with this idempotency key at most once"
                )
            return _Reconciled(
                None,
                f"it is not known whether the call to {diff.object_type} was run, and the target "
                "offers no way to check; look at the target and resolve this action",
            )
        if diff.operation == "create":
            if diff.record_id is None:
                if caps.idempotency_keys:
                    return _Reconciled(
                        False, f"{_UNCLEAR}the target creates a record with this idempotency key at most once"
                    )
                return _Reconciled(
                    None,
                    f"it is not known whether the {diff.object_type} was created, "
                    "and the target offers no way to check; look for it and resolve this action",
                )
            try:
                created = await self._read(connector, scope, diff.object_type, diff.record_id)
            except NotFoundError:
                return _Reconciled(False, "the record does not exist")
            receipt = WriteReceipt(
                object_type=diff.object_type,
                id=created.id,
                version=created.version,
                changed_fields=sorted(diff.after_values()),
                created=True,
            )
            return _Reconciled(True, "the record exists", receipt)
        assert diff.record_id is not None
        if diff.operation == "delete":
            try:
                await self._read(connector, scope, diff.object_type, diff.record_id)
            except NotFoundError:
                gone = WriteReceipt(object_type=diff.object_type, id=diff.record_id, version="")
                return _Reconciled(True, "the record is gone", gone)
            return _Reconciled(False, "the record still exists")
        current = await self._read(connector, scope, diff.object_type, diff.record_id)
        # Compare field values, not versions: a version says that something changed, not what.
        holds_new = all(current.fields.get(name) == value for name, value in diff.after_values().items())
        holds_old = all(current.fields.get(name) == value for name, value in diff.before_values().items())
        if holds_new:
            receipt = WriteReceipt(
                object_type=diff.object_type,
                id=current.id,
                version=current.version,
                changed_fields=sorted(diff.after_values()),
            )
            return _Reconciled(True, "the record has the written values", receipt)
        if holds_old:
            return _Reconciled(False, "the record still has the values from before the write")
        # The fields hold something else: someone changed them, before or after our write.
        if caps.idempotency_keys:
            return _Reconciled(
                False, f"{_UNCLEAR}the target applies a write with this idempotency key at most once"
            )
        return _Reconciled(
            None,
            "the fields this action writes were changed by someone else, and it is not known "
            "whether the write was applied before that; check the record and resolve this action",
        )

    async def _reconcile_parts(
        self, record: ActionRecord, sub: _Submission, connector: Connector, diff: ActionDiff
    ) -> ActionRecord | ActionResult:
        """Reconcile an action that writes several records: find out about the one write that
        may have been in flight, the first one the ledger does not hold as made."""
        now = self.clock.now()
        made = list(record.receipt.parts) if record.receipt is not None else []
        index = len(made)
        # Writes with nothing to change are not sent, and recorded only with the next write.
        while index < len(diff.parts) and diff.parts[index].is_empty:
            made.append(_unchanged(diff.parts[index]))
            index += 1
        total = len(diff.parts)
        if index == total:
            return await self._move(
                record,
                ActionState.WRITTEN,
                sub,
                stage="reconciled",
                data={"outcome": "applied", "how": "the ledger holds every write as made"},
                receipt=WriteReceipt(object_type=diff.object_type, id="", version="", parts=made),
                wrote_at=record.wrote_at or now,
                reasons=[],
            )
        part = diff.parts[index]
        what = f"write {index + 1} of {total} ({part.describe()})"
        try:
            found = await self._reconcile_one(connector, sub.scope, part, self._part_key(record, index))
        except NotFoundError:
            return await self._move(
                record, ActionState.FAILED, sub, reasons=[f"the record of {what} no longer exists"]
            )
        except Exception as exc:
            return await self._defer(
                record,
                sub,
                f"the outcome of {what} could not be checked ({type(exc).__name__})",
                retry_at=now + self.settings.retry.delay(1),
                give_up=ActionState.NEEDS_HUMAN,
            )
        data = {"outcome": "unknown", "write": index + 1, "of": total}
        if found.applied and found.receipt is not None:
            made.append(found.receipt)
            receipt = WriteReceipt(object_type=diff.object_type, id="", version="", parts=made)
            data.update(outcome="applied", how=found.how)
            if all(rest.is_empty for rest in diff.parts[index + 1 :]):
                rest = [_unchanged(later) for later in diff.parts[index + 1 :]]
                return await self._move(
                    record,
                    ActionState.WRITTEN,
                    sub,
                    stage="reconciled",
                    data=data,
                    receipt=receipt.model_copy(update={"parts": [*made, *rest]}),
                    wrote_at=record.wrote_at or now,
                    reasons=[],
                )
            # Look at the records of the writes not made yet again before going on.
            sub.fresh_preview = False
            return await self._move(
                record,
                ActionState.READY,
                sub,
                stage="reconciled",
                data=data,
                receipt=receipt,
                attempts=0,
                retry_after=None,
                reserved_at=None,
                reasons=[],
            )
        if found.applied is False:
            sub.fresh_preview = False
            data.update(outcome="not_applied", how=found.how)
            return await self._move(
                record,
                ActionState.READY,
                sub,
                stage="reconciled",
                data=data,
                retry_after=self._try_again_at(record),
                reserved_at=None,
                reasons=[],
            )
        return await self._move(
            record,
            ActionState.NEEDS_HUMAN,
            sub,
            stage="reconciled",
            data=data,
            reasons=[f"{what}: {found.how}", *record.reasons],
        )

    async def _on_written(self, record: ActionRecord, sub: _Submission) -> ActionRecord | ActionResult:
        """Verify: read the record back and compare it with what was written."""
        diff = record.diff
        connector = self._connector(record.connector)
        receipt = record.receipt
        record_id = receipt.id if receipt is not None else (diff.record_id if diff is not None else None)
        if (
            self.settings.verify
            and diff is not None
            and diff.operation in ("several", "delete")
            and connector is not None
        ):
            return await self._verify_writes(record, sub, connector, diff)
        if (
            not self.settings.verify
            or diff is None
            or diff.operation == "call"  # a call leaves no record to read back
            or connector is None
            or not record_id
        ):
            return await self._move(record, ActionState.SUCCEEDED, sub, data={"verified": False})
        try:
            current = await self._read(connector, sub.scope, diff.object_type, record_id)
        except Exception as exc:
            return await self._move(
                record,
                ActionState.SUCCEEDED,
                sub,
                data={"verified": False},
                reasons=[f"the target acknowledged the write; reading it back failed ({type(exc).__name__})"],
            )
        after = diff.after_values()
        wrong = sorted(name for name, value in after.items() if current.fields.get(name) != value)
        if not wrong:
            return await self._move(
                record, ActionState.SUCCEEDED, sub, stage="verified", data={"verified": True}
            )
        if receipt is not None and current.version == receipt.version:
            return await self._move(
                record,
                ActionState.NEEDS_HUMAN,
                sub,
                stage="verification_failed",
                data={"fields": wrong},
                reasons=[
                    f"the target acknowledged the write but these fields do not hold it: {', '.join(wrong)}"
                ],
            )
        return await self._move(
            record,
            ActionState.SUCCEEDED,
            sub,
            stage="verified",
            data={"verified": True, "changed_since": wrong},
            reasons=[f"written; changed again afterwards by someone else: {', '.join(wrong)}"],
        )

    async def _verify_one(
        self, connector: Connector, scope: Scope, part: ActionDiff, receipt: WriteReceipt | None
    ) -> tuple[str, str]:
        """Read one write back. Returns a verdict (``ok``, ``changed``, ``wrong``, ``unread``
        or ``skipped``) and what was found."""
        if part.is_empty or part.operation == "call":
            return "skipped", ""
        record_id = (receipt.id if receipt is not None and receipt.id else None) or part.record_id
        if not record_id:
            return "skipped", ""
        try:
            current = await self._read(connector, scope, part.object_type, record_id)
        except NotFoundError:
            if part.operation == "delete":
                return "ok", ""
            return "changed", f"{part.object_type}/{record_id} was deleted by someone else since"
        except Exception as exc:
            return "unread", f"reading {part.object_type}/{record_id} back failed ({type(exc).__name__})"
        if part.operation == "delete":
            return (
                "wrong",
                f"the target acknowledged the delete, but {part.object_type}/{record_id} is still there",
            )
        wrong = sorted(
            name for name, value in part.after_values().items() if current.fields.get(name) != value
        )
        if not wrong:
            return "ok", ""
        if receipt is not None and receipt.version and current.version == receipt.version:
            return "wrong", (
                f"the target acknowledged the write but these fields of {part.object_type}/{record_id} "
                f"do not hold it: {', '.join(wrong)}"
            )
        return "changed", f"{part.object_type}/{record_id} changed again afterwards: {', '.join(wrong)}"

    async def _verify_writes(
        self, record: ActionRecord, sub: _Submission, connector: Connector, diff: ActionDiff
    ) -> ActionRecord | ActionResult:
        """Verify a delete, or each write of an action that writes several records."""
        if diff.operation == "several":
            receipts: list[WriteReceipt | None] = (
                list(record.receipt.parts) if record.receipt is not None else []
            )
            writes = list(zip(diff.parts, receipts + [None] * (len(diff.parts) - len(receipts)), strict=True))
        else:
            writes = [(diff, record.receipt)]
        verdicts = []
        for number, (part, receipt) in enumerate(writes, 1):
            verdict, found = await self._verify_one(connector, sub.scope, part, receipt)
            prefix = f"write {number}: " if diff.operation == "several" else ""
            verdicts.append((verdict, prefix + found))
        wrong = [found for verdict, found in verdicts if verdict == "wrong"]
        if wrong:
            return await self._move(
                record,
                ActionState.NEEDS_HUMAN,
                sub,
                stage="verification_failed",
                data={"problems": wrong},
                reasons=wrong,
            )
        unread = [found for verdict, found in verdicts if verdict == "unread"]
        changed = [found for verdict, found in verdicts if verdict == "changed"]
        if unread:
            return await self._move(
                record,
                ActionState.SUCCEEDED,
                sub,
                data={"verified": False},
                reasons=[f"the target acknowledged the writes; {found}" for found in unread] + changed,
            )
        data: dict[str, Any] = {"verified": True}
        if changed:
            data["changed_since"] = changed
        return await self._move(
            record,
            ActionState.SUCCEEDED,
            sub,
            stage="verified",
            data=data,
            reasons=[f"written; {found}" for found in changed],
        )

    # -- approvals and sweeps ---------------------------------------------------------------------

    async def _on_approval_event(self, event: str, request: ApprovalRequest) -> None:
        if event not in ("approved", "rejected", "expired"):
            return
        await self._wake(request, dedupe=f"{request.approval_id}:{event}")

    async def _wake(self, request: ApprovalRequest, *, dedupe: str) -> bool:
        if not request.run_id:
            return False
        if self._signaller is None:
            log.warning(
                "approval %s was decided, but run %s is not woken: this action plane has no runtime. "
                "Call plane.connect(runtime) where the application is put together",
                request.approval_id,
                request.run_id,
            )
            return False
        return await self._signaller.signal(
            request.run_id,
            f"approval:{request.action_id}",
            {"approval_id": request.approval_id, "status": request.status.value},
            dedupe_key=dedupe,
        )

    async def tick(self) -> dict[str, int]:
        """Housekeeping, to be called periodically by a worker or a scheduler.

        Expires or escalates approval requests whose time is up, wakes runs whose approval
        was decided while they were parked, continues actions that no run is driving, finds
        out what happened to writes that a dead or cancelled run left in flight, and cancels
        actions that still wait for a run that has ended.

        Actions this plane does not declare are left to the plane that does, so planes with
        different actions can share a database: an application and a governed MCP proxy,
        say.
        """
        changed = await self.approvals.sweep()
        just_announced = {request.approval_id for request in changed}
        woken = 0
        now = self.clock.now()

        decided = await self._scan("decided", self.ledger.decided_while_waiting)
        for record in decided:
            if not record.run_id:
                continue
            if record.approval_id in just_announced or self._signaller is None:
                continue  # the sweep above has just signalled the run
            approval = await self.approvals.find(record.approval_id) if record.approval_id else None
            if approval is None:
                continue
            try:
                # The first signal may have been lost with a crashed process. Signal again, once a minute.
                dedupe = f"{approval.approval_id}:{approval.status.value}:{int(now // 60)}"
                if await self._wake(approval, dedupe=dedupe):
                    woken += 1
            except Exception:
                log.exception("could not wake run %s for action %s", record.run_id, record.action_id)

        # The actions that no run is driving.
        mine = self.registry.names()
        resumed = await self._continue(
            "decided", [record for record in decided if not record.run_id and self._declares(record)]
        )
        in_flight = [ActionState.EXECUTING, ActionState.UNCERTAIN, ActionState.WRITTEN]
        for scan, states, untouched_for in (
            ("on their own", [ActionState.READY, ActionState.RESERVED, *in_flight], 0.0),
            # A proposal is looked at in the call that made it. One that is still here a while
            # later lost that call, or the record could not be read.
            ("proposed", [ActionState.PROPOSED], self.settings.claim_seconds),
        ):
            page = await self._scan(
                scan,
                functools.partial(
                    self.ledger.in_states,
                    states,
                    in_a_run=False,
                    actions=mine,
                    due=now,
                    updated_before=now - untouched_for if untouched_for else None,
                ),
            )
            resumed += await self._continue(scan, page)

        # A run drives its own actions. If it died or was cancelled mid-write, only find out
        # whether the write was applied. Sending a new write is left to the run.
        orphans = await self._scan(
            "orphans",
            functools.partial(
                self.ledger.in_states,
                in_flight,
                in_a_run=True,
                actions=mine,
                due=now,
                updated_before=now - self.settings.orphan_seconds,
            ),
        )
        settled = await self._continue("orphans", orphans, only=frozenset(in_flight))
        cancelled = await self._cancel_for_ended_runs(now)
        return {
            "approvals_changed": len(changed),
            "runs_woken": woken,
            "actions_resumed": resumed,
            "writes_settled": settled,
            "actions_cancelled": cancelled,
        }

    async def _scan(
        self, name: str, read: Callable[..., Awaitable[list[ActionRecord]]]
    ) -> list[ActionRecord]:
        """The next page of a scan over the ledger, which starts over once it has reached the end.

        Actions stay in a scan while their run is busy or their target is down. Reading only
        the oldest ones in every round would never get past them to the others.
        """
        page = await read(after=self._scans.get(name), limit=_SCAN_PAGE)
        self._scans[name] = (page[-1].updated_at, page[-1].action_id) if len(page) == _SCAN_PAGE else None
        return page

    async def _continue(
        self, scan: str, records: Sequence[ActionRecord], *, only: frozenset[ActionState] | None = None
    ) -> int:
        """Continue the actions of a page one by one, and return how many went without an error.

        A target that does not answer takes its time with every action. The page is given up
        after :data:`_ROUND_SECONDS`, so that the rest of the housekeeping gets its turn, and
        the next round goes on from there.
        """
        started = self.clock.now()
        continued = 0
        for position, record in enumerate(records):
            if position and self.clock.now() - started >= _ROUND_SECONDS:
                last = records[position - 1]
                self._scans[scan] = (last.updated_at, last.action_id)
                break
            if await self._resume_quietly(record.action_id, only=only):
                continued += 1
        return continued

    async def _cancel_for_ended_runs(self, now: float) -> int:
        """Set aside the actions that wait for a run that has ended.

        A run that fails or is cancelled leaves its unfinished actions behind: an approval
        request nobody should spend time on, a place under the blast-radius caps. No write
        is in flight in these states, so they can be closed. If the run is retried,
        :meth:`submit` reopens them.
        """
        signaller = self._signaller
        if signaller is None:
            return 0
        page = await self._scan(
            "waiting",
            functools.partial(
                self.ledger.in_states,
                _WAITING,
                in_a_run=True,
                updated_before=now - self.settings.orphan_seconds,
            ),
        )
        endings: dict[str, str | None] = {}
        cancelled = 0
        for record in page:
            run_id = record.run_id or ""
            if run_id not in endings:
                endings[run_id] = await self._run_ending(signaller, run_id)
            ending = endings[run_id]
            if ending is None:
                continue
            try:
                if await self._cancel(record, ending):
                    cancelled += 1
            except Exception:
                log.exception("could not cancel action %s", record.action_id)
        return cancelled

    @staticmethod
    async def _run_ending(signaller: RunSignaller, run_id: str) -> str | None:
        """How the run ended, or ``None`` while it can still continue."""
        try:
            run = await signaller.get(run_id)
        except NotFoundError:
            return "no longer exists"
        except Exception:
            log.exception("could not look up run %s", run_id)
            return None
        return f"ended ({run.status.value})" if run.status.terminal else None

    async def _cancel(self, record: ActionRecord, ending: str) -> bool:
        if record.state is ActionState.AWAITING_APPROVAL:
            # A decision the run never came back for still counts: a rejection stays a rejection.
            await self._advance(record, _from_ledger(record), only=frozenset({ActionState.AWAITING_APPROVAL}))
            record = await self.ledger.get(record.action_id)
            if record.state not in _WAITING:
                return False
        changes: dict[str, Any] = {
            "reasons": [f"the run that proposed this action {ending}"],
            "retry_after": None,
        }
        to = await self._ending(record, ActionState.CANCELLED, changes)
        if to is ActionState.CANCELLED and not _made(record.diff, record.receipt):
            changes["reasons"] = [f"{changes['reasons'][0]}; nothing was written"]
        _account_for_writes(record, to, changes)
        moved = await self.ledger.transition(record, to, data={"reasons": changes["reasons"]}, **changes)
        if moved is None:
            return False
        for request in await self.approvals.for_action(record.action_id):
            if request.status is ApprovalStatus.PENDING:
                await self.approvals.void(request.approval_id, "the run that asked for it has ended")
        return True

    def _declares(self, record: ActionRecord) -> bool:
        """Whether this plane declares the action. Another application's are left to its own plane."""
        return self.registry.find(record.action) is not None

    async def _resume_quietly(self, action_id: str, *, only: frozenset[ActionState] | None = None) -> bool:
        """Continue an action for the sweeper. One action that fails must not stop the sweep."""
        try:
            await self._advance(record := await self.ledger.get(action_id), _from_ledger(record), only=only)
        except Exception as exc:
            log.exception("could not continue action %s", action_id)
            if only is None and not self.db.is_outage(exc):
                await self._give_up_on(action_id, exc)
            return False
        return True

    async def _give_up_on(self, action_id: str, problem: Exception) -> None:
        """End an action that has raised an error for too long, for example one in its own code.

        Nobody else would: the sweeper would meet the same error in every round, for ever.
        Only an action that waits is ended. What happened to a write in flight has to be found out.
        """
        try:
            record = await self.ledger.get(action_id)
            if record.state in _WAITING:
                await self._defer(
                    record,
                    _from_ledger(record),
                    f"{type(problem).__name__}: {problem}",
                    retry_at=self.clock.now(),
                    give_up=ActionState.FAILED,
                )
        except Exception:
            log.exception("could not give up on action %s", action_id)

    async def sweep_forever(self, *, interval: float = 5.0) -> None:
        """Call :meth:`tick` every ``interval`` seconds until the task is cancelled."""
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("action plane housekeeping failed")
            await self.clock.sleep(interval)

    # -- operator API -------------------------------------------------------------------------------

    async def get(self, action_id: str, *, scope: Scope | None = None) -> ActionRecord:
        """The ledger row of an action. With ``scope``, an action of another tenant is reported as not found."""
        return await self.ledger.get(action_id, tenant_id=scope.tenant_id if scope is not None else None)

    async def list_actions(
        self,
        *,
        scope: Scope,
        state: ActionState | str | None = None,
        run_id: str | None = None,
        action: str | None = None,
        limit: int = 50,
    ) -> list[ActionRecord]:
        """The actions of the scope's tenant, newest first, filtered by state, run or action name."""
        return await self.ledger.list_actions(
            tenant_id=scope.tenant_id, state=state, run_id=run_id, action=action, limit=limit
        )

    async def history(self, action_id: str, *, scope: Scope | None = None) -> list[ActionEvent]:
        """The stage log of an action, oldest first."""
        await self.get(action_id, scope=scope)
        return await self.ledger.events(action_id)

    async def prune(
        self,
        older_than: float | dt.timedelta,
        *,
        tenant: str | None = None,
        keep_tag: str | None = HOLD_TAG,
        dry_run: bool = False,
        batch_size: int = 500,
    ) -> ActionPruneReport:
        """Delete the actions that finished more than ``older_than`` ago.

        ::

            report = await plane.prune(dt.timedelta(days=365 * 2), dry_run=True)

        An action goes with its stage log and its approval requests, all or nothing. Only
        finished actions are pruned, and not one that ended needing a person until someone
        records what they found (:meth:`resolve`), nor one made by a run tagged
        ``keep_tag`` (``legal_hold`` unless you name another, ``None`` for none).
        ``older_than`` is a :class:`~datetime.timedelta` or seconds; ``tenant`` narrows it;
        with ``dry_run`` nothing is deleted and the report counts what would be.

        The ledger is the record of what was written to other systems and who allowed it,
        so it is usually kept longer than runs (see :meth:`Runtime.prune
        <honeyguide.runtime.Runtime.prune>`).
        """
        seconds = older_than.total_seconds() if isinstance(older_than, dt.timedelta) else float(older_than)
        if seconds < 0:
            raise ValueError("older_than cannot be negative")
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        cutoff = self.clock.now() - seconds
        report = await self.ledger.prune(
            cutoff=cutoff, tenant_id=tenant, keep_tag=keep_tag, dry_run=dry_run, batch_size=batch_size
        )
        if not dry_run:
            log.info(
                "pruned %d actions that finished before %s (%d stage entries, %d approvals; %d held)%s",
                report.actions,
                dt.datetime.fromtimestamp(cutoff, dt.UTC).isoformat(timespec="seconds"),
                report.events,
                report.approvals,
                report.held,
                f" in tenant {tenant}" if tenant is not None else "",
            )
        return report

    async def resolve(self, action_id: str, *, scope: Scope, applied: bool, note: str = "") -> ActionRecord:
        """Record what a person found for an action that ended in ``needs_human``."""
        record = await self.get(action_id, scope=scope)
        if record.state is not ActionState.NEEDS_HUMAN:
            raise ValidationFailedError(
                f"action {action_id} is {record.state.value}; only an action that needs a human can be resolved"
            )
        resolution = {
            "applied": applied,
            "by": f"user:{scope.principal.id}",
            "note": note,
            "at": self.clock.now(),
        }
        await self.ledger.set_fields(action_id, resolution=resolution)
        await self.ledger.note(action_id, "resolved", resolution)
        return await self.get(action_id)

    async def compensate(self, action_id: str, *, scope: Scope, reason: str = "") -> ActionResult:
        """Undo a succeeded update by writing the previous values back, as a new governed action.

        Only fields that still hold the value this action wrote are reverted. A field that
        someone has changed since is left alone and named in the compensation's rationale.
        The compensation goes through policy, approval and the ledger like any other write.
        Calling again continues a compensation that is under way, and starts a new one if
        the last one ended without writing.

        An action that writes several records is compensated when every write it made is an
        update, also when it stopped before making all of them: the updates are written
        back in the reverse order. A created record is not deleted, and a delete or a call
        cannot be undone.
        """
        original = await self.get(action_id, scope=scope)
        if original.compensated_by:
            return (await self.get(original.compensated_by)).result()
        diff = original.diff
        made = _made(diff, original.receipt)
        if diff is not None and diff.operation == "several":
            if original.state is not ActionState.SUCCEEDED and not (original.terminal and made):
                raise ValidationFailedError(
                    f"action {action_id} is {original.state.value}; it can be compensated once it has ended"
                    if made
                    else f"action {action_id} is {original.state.value} and made none of its writes; "
                    "there is nothing to compensate"
                )
            stuck = [f"{index + 1}. {part.describe()}" for index, part in made if part.operation != "update"]
            if stuck:
                raise ValidationFailedError(
                    "only updates can be compensated, and this action also made writes that cannot be "
                    f"undone: {'; '.join(stuck)}"
                )
        elif original.state is not ActionState.SUCCEEDED:
            raise ValidationFailedError(
                f"action {action_id} is {original.state.value}; only a succeeded action can be compensated"
            )
        elif diff is not None and diff.operation == "delete":
            raise ValidationFailedError("a delete cannot be compensated: the record is gone")
        elif diff is None or diff.operation != "update" or diff.record_id is None:
            raise ValidationFailedError("only updates can be compensated; a created record is not deleted")
        assert diff is not None
        spec = self.registry.find(original.action)
        if spec is not None and not spec.reversible:
            raise ValidationFailedError(f"action {original.action!r} is declared as not reversible")
        connector = self._connector(original.connector)
        if connector is None:
            raise ConfigurationError(f"no connector named {original.connector!r} is configured")

        earlier = await self.ledger.compensations(action_id)
        for attempt in earlier:
            if not attempt.terminal or attempt.state is ActionState.SUCCEEDED:
                return await self.resume(attempt.action_id)

        revert: dict[str, Any] = {}
        kept: list[str] = []
        params: dict[str, Any]
        if diff.operation == "several":
            parts: list[dict[str, Any]] = []
            for _index, part in reversed(made):
                assert part.record_id is not None
                try:
                    current = await self._read(connector, scope, part.object_type, part.record_id)
                except NotFoundError:
                    kept.append(f"{part.object_type}/{part.record_id} (deleted since)")
                    continue
                undo: dict[str, Any] = {}
                for change in part.changes:
                    value = current.fields.get(change.field)
                    if value == change.after:
                        undo[change.field] = change.before
                    elif value != change.before:
                        kept.append(f"{part.object_type}/{part.record_id} {change.field}")
                if undo:
                    parts.append(
                        {"object_type": part.object_type, "record_id": part.record_id, "changes": undo}
                    )
                    revert.update(
                        {f"{part.object_type}/{part.record_id} {name}": v for name, v in undo.items()}
                    )
            params = {"parts": parts}
        else:
            assert diff.record_id is not None
            current = await self._read(connector, scope, diff.object_type, diff.record_id)
            for change in diff.changes:
                value = current.fields.get(change.field)
                if value == change.after:
                    revert[change.field] = change.before
                elif value != change.before:
                    kept.append(change.field)
            params = {"record_id": diff.record_id, "changes": revert}
        left_alone = f"not reverted, changed by someone else since: {', '.join(sorted(kept))}" if kept else ""
        rationale = " ".join(part for part in (f"Compensates {action_id}.", reason, left_alone) if part)
        proposal = ActionProposal(
            action=original.action,
            params=params,
            rationale=rationale,
            proposed_by=f"user:{scope.principal.id}",
        )
        origin = ActionOrigin(workflow=original.workflow, mode="live")
        if not revert:
            last = earlier[-1] if earlier else None
            if (
                last is not None
                and last.state in (ActionState.NOOP, ActionState.INVALID)
                and last.proposal_hash == proposal_fingerprint(proposal)
            ):
                return last.result()
        record, _ = await self.ledger.create(
            action_id=stable_id("act", "compensate", action_id, str(len(earlier))),
            scope=scope,
            proposal=proposal,
            origin=origin,
            connector=original.connector,
            object_type=original.object_type,
            risk=original.risk,
            state=ActionState.PROPOSED if revert else (ActionState.INVALID if kept else ActionState.NOOP),
            reasons=[]
            if revert
            else [left_alone or "nothing to revert: the record already holds the previous values"],
            compensates=action_id,
        )
        sub = _Submission(proposal=proposal, scope=scope, origin=origin, emit=None, claim=new_id("claim"))
        return await self._advance(record, sub)
