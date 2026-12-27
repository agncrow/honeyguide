"""The action ledger: one row per proposed write, and an append-only log of its stages.

The ledger is what makes a write exactly-once. An action's id is derived from the run,
the node visit and the call position, so a retried step proposes the *same* action id and
finds the row that already exists. Every state change is a compare-and-set on that row
(``UPDATE ... WHERE state = :expected``) written together with a stage event in one
transaction, so two workers can never both move an action forward, and the log shows every
step that was taken and why.
"""

from __future__ import annotations

import enum
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.actions import (
    ActionDiff,
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
    PolicyDecision,
    RiskClass,
)
from honeyguide.core.canonical import content_hash, from_json, to_json, to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import WriteReceipt
from honeyguide.core.db import Database, Row, expand_in
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.scope import Principal, Scope

from .chain import (
    CHAIN_VARIABLE,
    KEY_VARIABLE,
    ChainHead,
    ChainReport,
    LedgerChain,
    describe_key,
    digest,
    event_digest,
    link_fields,
    read_heads,
    verify_chains,
)

__all__ = ["ActionEvent", "ActionPruneReport", "ActionRecord", "ActionState", "Ledger"]


class ActionState(enum.StrEnum):
    """Where an action stands in the ledger."""

    PROPOSED = "proposed"
    """Recorded. Not yet validated, previewed or decided."""
    AWAITING_APPROVAL = "awaiting_approval"
    READY = "ready"
    """Allowed (by policy or by an approver). Not yet reserved."""
    RESERVED = "reserved"
    """Counted against the blast-radius caps and holding its idempotency key."""
    EXECUTING = "executing"
    """A worker claimed the write and may be sending it right now."""
    WRITTEN = "written"
    """The target acknowledged the write. Not yet read back."""
    UNCERTAIN = "uncertain"
    """The write may or may not have been applied. Reconciliation decides."""

    INVALID = "invalid"
    DENIED = "denied"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SHADOWED = "shadowed"
    NOOP = "noop"
    SUCCEEDED = "succeeded"
    CONFLICT = "conflict"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"
    CANCELLED = "cancelled"
    """Set aside because its run ended before anything was written. Reopened if the run is retried."""

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL

    @property
    def status(self) -> ActionStatus:
        """The outcome as the agent sees it."""
        if self is ActionState.AWAITING_APPROVAL:
            return ActionStatus.AWAITING_APPROVAL
        if self in _TERMINAL:
            return ActionStatus(self.value)
        return ActionStatus.PENDING_RETRY


_TERMINAL = frozenset(
    {
        ActionState.INVALID,
        ActionState.DENIED,
        ActionState.BLOCKED,
        ActionState.REJECTED,
        ActionState.EXPIRED,
        ActionState.SHADOWED,
        ActionState.NOOP,
        ActionState.SUCCEEDED,
        ActionState.CONFLICT,
        ActionState.FAILED,
        ActionState.NEEDS_HUMAN,
        ActionState.CANCELLED,
    }
)

# States that count against the blast-radius caps: a write was made, is being made, or may have been made.
COUNTED = (
    ActionState.RESERVED,
    ActionState.EXECUTING,
    ActionState.WRITTEN,
    ActionState.UNCERTAIN,
    ActionState.SUCCEEDED,
    ActionState.NEEDS_HUMAN,
)

_JSON_COLUMNS = frozenset({"diff", "decision", "receipt", "reasons", "resolution"})
_COLUMNS = frozenset(
    {
        "record_id",
        "operation",
        "writes",
        "diff",
        "diff_hash",
        "decision",
        "approval_id",
        "idempotency_key",
        "receipt",
        "reasons",
        "attempts",
        "conflicts",
        "retry_after",
        "claim_owner",
        "claim_expires_at",
        "previewed_at",
        "ready_at",
        "reserved_at",
        "wrote_at",
        "compensates",
        "compensated_by",
        "resolution",
        "completed_at",
    }
)


class ActionRecord(BaseModel):
    """One row of the ledger."""

    model_config = ConfigDict(extra="forbid")

    action_id: str
    tenant_id: str
    principal: Principal
    account_id: str | None = None
    action: str
    connector: str = ""
    object_type: str = ""
    record_id: str | None = None
    operation: str = "update"
    writes: int = 1
    """How many records the action changes: more than one for an action that writes several,
    and for one that stopped halfway, those it changed."""
    state: ActionState
    proposal: ActionProposal
    proposal_hash: str
    origin: ActionOrigin = Field(default_factory=ActionOrigin)
    run_id: str | None = None
    workflow: str | None = None
    mode: str = "live"
    risk: RiskClass = RiskClass.LOW
    diff: ActionDiff | None = None
    diff_hash: str | None = None
    decision: PolicyDecision | None = None
    approval_id: str | None = None
    idempotency_key: str | None = None
    receipt: WriteReceipt | None = None
    reasons: list[str] = Field(default_factory=list)
    attempts: int = 0
    conflicts: int = 0
    retry_after: float | None = None
    claim_owner: str | None = None
    claim_expires_at: float | None = None
    previewed_at: float | None = None
    ready_at: float | None = None
    reserved_at: float | None = None
    wrote_at: float | None = None
    compensates: str | None = None
    compensated_by: str | None = None
    resolution: dict[str, Any] | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    completed_at: float | None = None

    @property
    def scope(self) -> Scope:
        return Scope(tenant_id=self.tenant_id, principal=self.principal, account_id=self.account_id)

    @property
    def terminal(self) -> bool:
        return self.state.terminal

    def result(self, *, status: ActionStatus | None = None, retry_after: float | None = None) -> ActionResult:
        """The ledger row as the :class:`~honeyguide.core.actions.ActionResult` an agent receives."""
        effective = status or self.state.status
        return ActionResult(
            action_id=self.action_id,
            action=self.action,
            status=effective,
            reasons=list(self.reasons),
            diff=self.diff,
            decision=self.decision,
            receipt=self.receipt,
            approval_id=self.approval_id,
            retry_after=retry_after if retry_after is not None else self.retry_after,
            attempts=self.attempts,
            shadow=self.state is ActionState.SHADOWED,
        )


class ActionEvent(BaseModel):
    """One entry of an action's stage log."""

    model_config = ConfigDict(extra="forbid")

    id: int
    action_id: str
    ts: float
    stage: str
    data: dict[str, Any] = Field(default_factory=dict)


def proposal_fingerprint(proposal: ActionProposal) -> str:
    """Hash of what was asked for. Provenance is left out: it is context, not the request."""
    return content_hash({"action": proposal.action, "params": proposal.params})


class ActionPruneReport(BaseModel):
    """What a prune of the action plane deleted, or with ``dry_run`` what it would delete."""

    model_config = ConfigDict(frozen=True)

    cutoff: float
    """Actions that finished before this moment (seconds since the epoch) were pruned."""
    dry_run: bool = False
    """Whether nothing was deleted and the counts say what would be."""
    actions: int = 0
    """Actions deleted from the ledger."""
    events: int = 0
    """Entries of their stage logs deleted with them."""
    approvals: int = 0
    """Approval requests for them deleted with them."""
    held: int = 0
    """Actions old enough to prune that were kept because their run carries the hold tag."""


_INSERT_EVENT = (
    "INSERT INTO hg_action_events (action_id, ts, stage, data) VALUES (:action_id, :ts, :stage, :data)"
)
_INSERT_LINK = (
    "INSERT INTO hg_ledger_chain (tenant_id, seq, kind, ts, event_id, action_id, entry_hash, chain_hash, key_id, "
    "detail) VALUES (:tenant_id, :seq, :kind, :ts, :event_id, :action_id, :entry_hash, :chain_hash, :key_id, :detail)"
)
_MOVE_HEAD = "UPDATE hg_ledger_heads SET chain_hash = :chain_hash WHERE tenant_id = :tenant_id"


class Ledger:
    """Reads and writes ``hg_actions`` and ``hg_action_events``.

    With a ``chain``, every stage entry is also linked into its tenant's hash chain, in the
    same transaction (see :mod:`honeyguide.actions.chain`).
    """

    def __init__(self, db: Database, clock: Clock | None = None, *, chain: LedgerChain | None = None) -> None:
        self.db = db
        self.clock: Clock = clock or SystemClock()
        self.chain = chain
        self._has_runs = False

    # -- creating and loading ---------------------------------------------------------------

    async def create(
        self,
        *,
        action_id: str,
        scope: Scope,
        proposal: ActionProposal,
        origin: ActionOrigin,
        connector: str = "",
        object_type: str = "",
        risk: RiskClass = RiskClass.LOW,
        state: ActionState = ActionState.PROPOSED,
        reasons: Sequence[str] = (),
        compensates: str | None = None,
    ) -> tuple[ActionRecord, bool]:
        """Insert the row for ``action_id`` unless it exists. Returns the row and whether it was created."""
        now = self.clock.now()
        async with self.db.transaction():
            inserted = await self.db.execute(
                """
                INSERT INTO hg_actions (
                    action_id, tenant_id, principal, account_id, action, connector, object_type, state,
                    proposal, proposal_hash, origin, run_id, workflow, mode, risk, reasons, compensates,
                    created_at, updated_at, completed_at
                ) VALUES (
                    :action_id, :tenant_id, :principal, :account_id, :action, :connector, :object_type, :state,
                    :proposal, :proposal_hash, :origin, :run_id, :workflow, :mode, :risk, :reasons, :compensates,
                    :now, :now, :completed_at
                )
                ON CONFLICT (action_id) DO NOTHING
                """,
                {
                    "action_id": action_id,
                    "tenant_id": scope.tenant_id,
                    "principal": to_json(scope.principal),
                    "account_id": scope.account_id,
                    "action": proposal.action,
                    "connector": connector,
                    "object_type": object_type,
                    "state": state.value,
                    "proposal": to_json(proposal.model_dump(mode="json")),
                    "proposal_hash": proposal_fingerprint(proposal),
                    "origin": to_json(origin),
                    "run_id": origin.run_id,
                    "workflow": origin.workflow,
                    "mode": origin.mode,
                    "risk": int(risk),
                    "reasons": to_json(list(reasons)),
                    "compensates": compensates,
                    "now": now,
                    "completed_at": now if state.terminal else None,
                },
            )
            created = inserted > 0
            if created:
                await self._append(
                    action_id,
                    "proposed" if state is ActionState.PROPOSED else state.value,
                    {
                        "action": proposal.action,
                        "params": proposal.params,
                        "rationale": proposal.rationale,
                        "proposed_by": proposal.proposed_by,
                        "provenance": proposal.provenance.summary(),
                        "origin": origin.model_dump(mode="json"),
                        "reasons": list(reasons),
                    },
                    now,
                    tenant_id=scope.tenant_id,
                )
        record = await self.get(action_id)
        return record, created

    async def find(self, action_id: str) -> ActionRecord | None:
        """The action with this id, or ``None``."""
        row = await self.db.fetch_one(
            "SELECT * FROM hg_actions WHERE action_id = :action_id", {"action_id": action_id}
        )
        return self._record(row) if row is not None else None

    async def get(self, action_id: str, *, tenant_id: str | None = None) -> ActionRecord:
        """Load an action. With ``tenant_id``, an action of another tenant is reported as not found."""
        record = await self.find(action_id)
        if record is None or (tenant_id is not None and record.tenant_id != tenant_id):
            raise NotFoundError(f"no action {action_id!r}")
        return record

    async def list_actions(
        self,
        *,
        tenant_id: str,
        state: ActionState | str | None = None,
        run_id: str | None = None,
        action: str | None = None,
        limit: int = 50,
    ) -> list[ActionRecord]:
        """A tenant's actions, newest first."""
        clauses = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": tenant_id, "limit": int(limit)}
        if state is not None:
            clauses.append("state = :state")
            params["state"] = ActionState(state).value
        if run_id is not None:
            clauses.append("run_id = :run_id")
            params["run_id"] = run_id
        if action is not None:
            clauses.append("action = :action")
            params["action"] = action
        rows = await self.db.fetch_all(
            f"SELECT * FROM hg_actions WHERE {' AND '.join(clauses)} "  # noqa: S608
            "ORDER BY created_at DESC, action_id LIMIT :limit",
            params,
        )
        return [self._record(row) for row in rows]

    async def in_states(
        self,
        states: Sequence[ActionState],
        *,
        in_a_run: bool | None = None,
        updated_before: float | None = None,
        actions: Collection[str] | None = None,
        due: float | None = None,
        after: tuple[float, str] | None = None,
        limit: int = 200,
    ) -> list[ActionRecord]:
        """Actions in any of ``states``, oldest update first. Used by sweepers.

        ``in_a_run`` keeps only actions that belong to a run (``True``) or to none (``False``),
        and ``actions`` only those with one of these names. ``due`` is a moment: actions that
        wait until later are left out, and so are writes that a worker holds a claim on then.
        ``after`` continues a scan: pass ``(updated_at, action_id)`` of the last record of the
        previous page.
        """
        if actions is not None and not actions:
            return []
        clause, params = expand_in("s", [state.value for state in states])
        conditions = [f"state IN ({clause})"]
        if actions is not None:
            names, name_params = expand_in("action", sorted(actions))
            conditions.append(f"action IN ({names})")
            params = {**params, **name_params}
        if due is not None:
            conditions.append("(retry_after IS NULL OR retry_after <= :due)")
            conditions.append(
                "(state <> 'executing' OR claim_expires_at IS NULL OR claim_expires_at <= :due)"
            )
            params = {**params, "due": float(due)}
        if in_a_run is not None:
            conditions.append("run_id IS NOT NULL" if in_a_run else "run_id IS NULL")
        if updated_before is not None:
            conditions.append("updated_at < :updated_before")
            params = {**params, "updated_before": float(updated_before)}
        if after is not None:
            conditions.append(
                "(updated_at > :after_ts OR (updated_at = :after_ts AND action_id > :after_id))"
            )
            params = {**params, "after_ts": float(after[0]), "after_id": after[1]}
        rows = await self.db.fetch_all(
            f"SELECT * FROM hg_actions WHERE {' AND '.join(conditions)} "  # noqa: S608
            "ORDER BY updated_at, action_id LIMIT :limit",
            {**params, "limit": int(limit)},
        )
        return [self._record(row) for row in rows]

    async def same_proposals(
        self,
        *,
        tenant_id: str,
        proposal_hash: str,
        states: Sequence[ActionState],
        updated_after: float | None = None,
    ) -> list[tuple[str, float]]:
        """A tenant's actions that ask for exactly the same (:func:`proposal_fingerprint`).

        The id of each and when it was created, newest first. Only those in one of ``states``, and
        with ``updated_after`` those that moved since then.
        """
        clause, params = expand_in("s", [state.value for state in states])
        conditions = ["tenant_id = :tenant_id", "proposal_hash = :proposal_hash", f"state IN ({clause})"]
        if updated_after is not None:
            conditions.append("updated_at > :updated_after")
            params = {**params, "updated_after": float(updated_after)}
        # Sorted here: to spare itself the sorting, a database may read all of the tenant's actions instead.
        rows = await self.db.fetch_all(
            f"SELECT action_id, created_at FROM hg_actions WHERE {' AND '.join(conditions)}",  # noqa: S608
            {**params, "tenant_id": tenant_id, "proposal_hash": proposal_hash},
        )
        found = [(str(row["action_id"]), float(row["created_at"])) for row in rows]
        return sorted(found, key=lambda action: (-action[1], action[0]))

    async def decided_while_waiting(
        self, *, after: tuple[float, str] | None = None, limit: int = 200
    ) -> list[ActionRecord]:
        """Actions still marked as awaiting approval whose request has been decided, voided or expired.

        Oldest update first. ``after`` continues a scan, as in :meth:`in_states`.
        """
        since, since_id = after if after is not None else (-1.0, "")
        rows = await self.db.fetch_all(
            """
            SELECT a.* FROM hg_actions a
            JOIN hg_approvals p ON p.approval_id = a.approval_id
            WHERE a.state = 'awaiting_approval' AND p.status <> 'pending'
              AND (a.updated_at > :after_ts OR (a.updated_at = :after_ts AND a.action_id > :after_id))
            ORDER BY a.updated_at, a.action_id
            LIMIT :limit
            """,
            {"after_ts": float(since), "after_id": since_id, "limit": int(limit)},
        )
        return [self._record(row) for row in rows]

    async def compensations(self, action_id: str) -> list[ActionRecord]:
        """The actions that were started to undo ``action_id``, oldest first."""
        rows = await self.db.fetch_all(
            "SELECT * FROM hg_actions WHERE compensates = :action_id ORDER BY created_at, action_id",
            {"action_id": action_id},
        )
        return [self._record(row) for row in rows]

    # -- state changes ------------------------------------------------------------------------

    async def transition(
        self,
        record: ActionRecord,
        to: ActionState,
        *,
        stage: str | None = None,
        data: Mapping[str, Any] | None = None,
        guard: Mapping[str, Any] | None = None,
        notes: Sequence[tuple[str, Mapping[str, Any]]] = (),
        **changes: Any,
    ) -> ActionRecord | None:
        """Move an action from the state ``record`` has to ``to``, if nobody moved it first.

        Returns the updated record, or ``None`` when the row was no longer in the expected
        state (another worker advanced it). ``guard`` adds equality conditions, for example
        on ``claim_owner``, so that only the worker holding the claim can finish a write.
        The stage event is appended in the same transaction, after ``notes``: stage events
        for the work that led to this move, which are recorded only if the move happens.
        """
        unknown = set(changes) - _COLUMNS
        if unknown:
            raise ValueError(f"unknown ledger columns: {sorted(unknown)}")
        now = self.clock.now()
        assignments = ["state = :to_state", "updated_at = :now"]
        params: dict[str, Any] = {
            "to_state": to.value,
            "now": now,
            "action_id": record.action_id,
            "expected": record.state.value,
        }
        if to.terminal and "completed_at" not in changes:
            changes = {**changes, "completed_at": now}
        for column, value in changes.items():
            assignments.append(f"{column} = :set_{column}")
            if column in _JSON_COLUMNS and value is not None:
                value = to_json(value)
            params[f"set_{column}"] = value
        conditions = ["action_id = :action_id", "state = :expected"]
        for column, value in (guard or {}).items():
            if column not in _COLUMNS:
                raise ValueError(f"unknown ledger column in guard: {column}")
            conditions.append(f"{column} = :guard_{column}")
            params[f"guard_{column}"] = value
        async with self.db.transaction():
            updated = await self.db.execute(
                f"UPDATE hg_actions SET {', '.join(assignments)} WHERE {' AND '.join(conditions)}",  # noqa: S608
                params,
            )
            if updated == 0:
                return None
            for note_stage, note_data in notes:
                await self._append(
                    record.action_id,
                    note_stage,
                    to_jsonable(dict(note_data)),
                    now,
                    tenant_id=record.tenant_id,
                )
            body = {"from": record.state.value, "to": to.value, **to_jsonable(dict(data or {}))}
            await self._append(record.action_id, stage or to.value, body, now, tenant_id=record.tenant_id)
        return await self.get(record.action_id)

    async def renew_claim(self, action_id: str, owner: str, until: float) -> bool:
        """Keep the claim that ``owner`` holds on a write in flight until ``until``.

        Returns ``False`` when the claim is no longer theirs.
        """
        renewed = await self.db.execute(
            "UPDATE hg_actions SET claim_expires_at = :until "
            "WHERE action_id = :action_id AND state = 'executing' AND claim_owner = :owner",
            {"action_id": action_id, "owner": owner, "until": float(until)},
        )
        return renewed > 0

    async def note(self, action_id: str, stage: str, data: Mapping[str, Any] | None = None) -> None:
        """Append a stage event without changing the action's state."""
        body = to_jsonable(dict(data or {}))
        if self.chain is None:
            await self._append(action_id, stage, body, self.clock.now())
            return
        async with self.db.transaction():
            tenant_id = await self.db.fetch_val(
                "SELECT tenant_id FROM hg_actions WHERE action_id = :action_id", {"action_id": action_id}
            )
            if tenant_id is None:
                raise NotFoundError(f"action {action_id!r} not found")
            await self._append(action_id, stage, body, self.clock.now(), tenant_id=str(tenant_id))

    async def set_fields(self, action_id: str, **changes: Any) -> None:
        """Update bookkeeping columns without a state change (for example ``compensated_by``)."""
        unknown = set(changes) - _COLUMNS
        if unknown:
            raise ValueError(f"unknown ledger columns: {sorted(unknown)}")
        if not changes:
            return
        params: dict[str, Any] = {"action_id": action_id, "now": self.clock.now()}
        assignments = ["updated_at = :now"]
        for column, value in changes.items():
            assignments.append(f"{column} = :set_{column}")
            if column in _JSON_COLUMNS and value is not None:
                value = to_json(value)
            params[f"set_{column}"] = value
        await self.db.execute(
            f"UPDATE hg_actions SET {', '.join(assignments)} WHERE action_id = :action_id",  # noqa: S608
            params,
        )

    # -- retention --------------------------------------------------------------------------------

    async def prune(
        self,
        *,
        cutoff: float,
        tenant_id: str | None = None,
        keep_tag: str | None = None,
        dry_run: bool = False,
        batch_size: int = 500,
    ) -> ActionPruneReport:
        """Delete actions that finished before ``cutoff``, with their stage log and approvals.

        An action that needs a person and has not been resolved is kept, however old, and
        so is one whose run carries ``keep_tag``. Actions go ``batch_size`` at a time, each
        batch in its own transaction. With a chain, each batch adds a link per tenant that
        names the actions it removed, so that :meth:`verify` tells a prune from a deletion.
        A ledger without a chain refuses to prune a tenant whose stage log has one.
        """
        from .schema import SQLITE_NO_DELETE_TRIGGER

        state_clause, params = expand_in("state", [state.value for state in _TERMINAL])
        clauses = [
            f"state IN ({state_clause})",
            "completed_at IS NOT NULL",
            "completed_at < :cutoff",
            "(state <> 'needs_human' OR resolution IS NOT NULL)",
        ]
        params["cutoff"] = cutoff
        if tenant_id is not None:
            clauses.append("tenant_id = :tenant_id")
            params["tenant_id"] = tenant_id
        where = " AND ".join(clauses)
        actions = events = approvals = held = 0
        after = ""
        while True:
            rows = await self.db.fetch_all(
                f"SELECT action_id, run_id, tenant_id FROM hg_actions WHERE {where} AND action_id > :after "  # noqa: S608
                "ORDER BY action_id LIMIT :limit",
                {**params, "after": after, "limit": batch_size},
            )
            if not rows:
                break
            after = str(rows[-1]["action_id"])
            on_hold = await self._runs_on_hold(
                {str(row["run_id"]) for row in rows if row["run_id"]}, keep_tag
            )
            chosen = [str(row["action_id"]) for row in rows if row["run_id"] not in on_hold]
            tenant_of = {str(row["action_id"]): str(row["tenant_id"]) for row in rows}
            held += len(rows) - len(chosen)
            if not chosen:
                continue
            if self.chain is None and not dry_run:
                chained = await self._chained_tenants({tenant_of[action_id] for action_id in chosen})
                if chained:
                    raise ConfigurationError(
                        f"the stage log of tenant {chained[0]!r} has a hash chain, and this process has none: "
                        f"set {KEY_VARIABLE} (or {CHAIN_VARIABLE}=on, for a chain without a key) where the "
                        "prune runs, so that the chain records what was pruned"
                    )
            chosen_clause, chosen_params = expand_in("action", chosen)
            if dry_run:
                actions += len(chosen)
                for table in ("hg_action_events", "hg_approvals"):
                    count = await self.db.fetch_val(
                        f"SELECT COUNT(*) FROM {table} WHERE action_id IN ({chosen_clause})",  # noqa: S608
                        chosen_params,
                    )
                    if table == "hg_approvals":
                        approvals += int(count or 0)
                    else:
                        events += int(count or 0)
                continue
            async with self.db.transaction():
                # The stage log is append-only. Postgres lets a transaction that says it is a
                # retention job delete; SQLite has no such setting, so its trigger is put
                # back before the transaction commits.
                if self.db.dialect == "postgres":
                    await self.db.execute("SELECT set_config('honeyguide.allow_journal_delete', 'on', true)")
                else:
                    await self.db.execute("DROP TRIGGER IF EXISTS hg_action_events_no_delete")
                deleted = await self.db.fetch_all(
                    f"DELETE FROM hg_actions WHERE action_id IN ({chosen_clause}) AND {where} "  # noqa: S608
                    "RETURNING action_id",
                    {**params, **chosen_params},
                )
                gone = [str(row["action_id"]) for row in deleted]
                if gone:
                    gone_clause, gone_params = expand_in("gone", gone)
                    events += await self.db.execute(
                        f"DELETE FROM hg_action_events WHERE action_id IN ({gone_clause})",  # noqa: S608
                        gone_params,
                    )
                    approvals += await self.db.execute(
                        f"DELETE FROM hg_approvals WHERE action_id IN ({gone_clause})",  # noqa: S608
                        gone_params,
                    )
                    if self.chain is not None:
                        removed: dict[str, list[str]] = {}
                        for action_id in gone:
                            removed.setdefault(tenant_of[action_id], []).append(action_id)
                        now = self.clock.now()
                        for tenant in sorted(removed):
                            detail = {"actions": sorted(removed[tenant]), "cutoff": cutoff}
                            await self._link(
                                tenant, kind="prune", ts=now, entry_hash=digest(detail), detail=detail
                            )
                if self.db.dialect != "postgres":
                    await self.db.execute(SQLITE_NO_DELETE_TRIGGER)
                actions += len(gone)
        return ActionPruneReport(
            cutoff=cutoff, dry_run=dry_run, actions=actions, events=events, approvals=approvals, held=held
        )

    async def _runs_on_hold(self, run_ids: set[str], keep_tag: str | None) -> set[str]:
        """Which of these runs carry ``keep_tag``. Without the runtime's tables, none do."""
        if not keep_tag or not run_ids:
            return set()
        if not self._has_runs:
            self._has_runs = await self.db.has_table("hg_runs")
            if not self._has_runs:
                return set()
        clause, params = expand_in("run", sorted(run_ids))
        rows = await self.db.fetch_all(
            f"SELECT run_id, tags FROM hg_runs WHERE run_id IN ({clause})",  # noqa: S608
            params,
        )
        return {str(row["run_id"]) for row in rows if keep_tag in (from_json(row["tags"]) or {})}

    async def _append(
        self, action_id: str, stage: str, data: Mapping[str, Any], ts: float, *, tenant_id: str | None = None
    ) -> None:
        text = to_json(dict(data))
        params = {"action_id": action_id, "ts": ts, "stage": stage, "data": text}
        if self.chain is None:
            await self.db.execute(_INSERT_EVENT, params)
            return
        if tenant_id is None:
            raise ValueError("a stage entry needs its tenant to be linked into the chain")
        async with self.db.transaction():
            event_id = int(await self.db.fetch_val(f"{_INSERT_EVENT} RETURNING id", params))
            await self._link(
                tenant_id,
                kind="event",
                ts=ts,
                entry_hash=event_digest(event_id, action_id, ts, stage, from_json(text)),
                event_id=event_id,
                action_id=action_id,
            )

    # -- the hash chain ---------------------------------------------------------------------------

    async def _link(
        self,
        tenant_id: str,
        *,
        kind: str,
        ts: float,
        entry_hash: str,
        event_id: int | None = None,
        action_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """Add a link to the tenant's chain, inside the caller's transaction.

        Moving the head locks its row until the transaction ends, so the links of one tenant
        are made one at a time, in the order their transactions commit.
        """
        chain = self.chain
        if chain is None:
            raise ConfigurationError("this ledger has no chain")
        head = await self._advance(tenant_id, ts)
        if head is None:
            await self.db.execute(
                "INSERT INTO hg_ledger_heads (tenant_id, seq, chain_hash, key_id, updated_at) "
                "VALUES (:tenant_id, 0, '', :key_id, :ts) ON CONFLICT (tenant_id) DO NOTHING",
                {"tenant_id": tenant_id, "key_id": chain.key_id, "ts": ts},
            )
            head = await self._advance(tenant_id, ts)
            if head is None:
                raise ConfigurationError(f"could not start the ledger chain of tenant {tenant_id!r}")
        if head["key_id"] != chain.key_id:
            raise ConfigurationError(
                f"the ledger chain of tenant {tenant_id!r} was made with {describe_key(str(head['key_id']))}, "
                f"and this process has {chain.describe()}: give every process that writes actions the same "
                f"{KEY_VARIABLE}"
            )
        seq, previous = int(head["seq"]), str(head["chain_hash"])
        if seq == 1:
            # This link starts the chain. Stage entries from before it are not covered.
            if event_id is not None:
                covers_from = event_id
            else:
                covers_from = int(
                    await self.db.fetch_val("SELECT COALESCE(MAX(id), 0) + 1 FROM hg_action_events")
                )
            start = {"covers_from": covers_from}
            previous = await self._insert_link(
                tenant_id, 1, "start", ts, digest(start), previous, detail=start
            )
            head = await self._advance(tenant_id, ts)
            if head is None:  # pragma: no cover - the row was locked a moment ago
                raise ConfigurationError(f"the ledger chain of tenant {tenant_id!r} lost its head")
            seq = int(head["seq"])
        await self._insert_link(
            tenant_id,
            seq,
            kind,
            ts,
            entry_hash,
            previous,
            event_id=event_id,
            action_id=action_id,
            detail=detail,
            move_head=True,
        )

    async def _advance(self, tenant_id: str, ts: float) -> Row | None:
        return await self.db.fetch_one(
            "UPDATE hg_ledger_heads SET seq = seq + 1, updated_at = :ts WHERE tenant_id = :tenant_id "
            "RETURNING seq, chain_hash, key_id",
            {"tenant_id": tenant_id, "ts": ts},
        )

    async def _insert_link(
        self,
        tenant_id: str,
        seq: int,
        kind: str,
        ts: float,
        entry_hash: str,
        previous: str,
        *,
        event_id: int | None = None,
        action_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
        move_head: bool = False,
    ) -> str:
        """Insert a link and return its hash. ``move_head`` also makes it the head's hash,
        in the same statement on Postgres, while the head's row is locked."""
        chain = self.chain
        if chain is None:
            raise ConfigurationError("this ledger has no chain")
        fields = link_fields(
            tenant_id=tenant_id,
            seq=seq,
            kind=kind,
            ts=ts,
            event_id=event_id,
            action_id=action_id,
            entry_hash=entry_hash,
            key_id=chain.key_id,
        )
        chain_hash = chain.link(previous, fields)
        params = {
            **fields,
            "chain_hash": chain_hash,
            "detail": None if detail is None else to_json(dict(detail)),
        }
        if move_head and self.db.dialect == "postgres":
            await self.db.execute(f"WITH link AS ({_INSERT_LINK} RETURNING seq) {_MOVE_HEAD}", params)
            return chain_hash
        await self.db.execute(_INSERT_LINK, params)
        if move_head:
            await self.db.execute(_MOVE_HEAD, params)
        return chain_hash

    async def heads(self, *, tenant_id: str | None = None) -> list[ChainHead]:
        """Where each tenant's chain ends. Keep these outside the database to check against later."""
        return await read_heads(self.db, tenant_id)

    async def verify(
        self, *, tenant_id: str | None = None, heads: Sequence[ChainHead] = (), limit: int = 100
    ) -> list[ChainReport]:
        """Check the chains against the stage log: what was changed, removed or added afterwards.

        Uses this ledger's chain for the key; a ledger without one checks chains made
        without a key. ``heads`` are heads kept outside the database earlier, each of which
        must still be in its chain.
        """
        return await verify_chains(self.db, self.chain, tenant_id=tenant_id, heads=heads, limit=limit)

    async def _chained_tenants(self, tenants: set[str]) -> list[str]:
        """Which of these tenants have a chain. None, where the chain's tables do not exist."""
        if not tenants:
            return []
        clause, params = expand_in("tenant", sorted(tenants))
        try:
            rows = await self.db.fetch_all(
                f"SELECT tenant_id FROM hg_ledger_heads WHERE tenant_id IN ({clause})",  # noqa: S608
                params,
            )
        except ConfigurationError:
            return []
        return sorted(str(row["tenant_id"]) for row in rows)

    async def events(self, action_id: str) -> list[ActionEvent]:
        """The stage log of an action, oldest first."""
        rows = await self.db.fetch_all(
            "SELECT id, action_id, ts, stage, data FROM hg_action_events WHERE action_id = :action_id ORDER BY id",
            {"action_id": action_id},
        )
        return [
            ActionEvent(
                id=int(row["id"]),
                action_id=str(row["action_id"]),
                ts=float(row["ts"]),
                stage=str(row["stage"]),
                data=from_json(row["data"]) or {},
            )
            for row in rows
        ]

    # -- blast radius ---------------------------------------------------------------------------

    async def blast_radius(
        self, *, tenant_id: str, workflow: str | None, run_id: str | None, window_seconds: float = 3600.0
    ) -> dict[str, int]:
        """How many writes were made, or are in flight, for this tenant, workflow and run.

        ``tenant_last_hour`` and ``workflow_last_hour`` count the records of reservations
        within the window; ``run`` counts the records of every reservation of the run. An
        action that writes several records counts once for each of them. One that stopped
        halfway, or waits to go on, counts for the records it has changed.
        """
        states, params = expand_in("s", [state.value for state in COUNTED])
        # Outside those states only an action that writes several records has a receipt:
        # of the writes it made before it stopped. ``writes`` is then the number of these.
        counted = f"(state IN ({states}) OR receipt IS NOT NULL)"
        cutoff = self.clock.now() - window_seconds
        counts = {"tenant_last_hour": 0, "workflow_last_hour": 0, "run": 0}
        counts["tenant_last_hour"] = int(
            await self.db.fetch_val(
                f"SELECT COALESCE(SUM(writes), 0) FROM hg_actions WHERE tenant_id = :tenant_id "  # noqa: S608
                f"AND reserved_at >= :cutoff AND {counted}",
                {**params, "tenant_id": tenant_id, "cutoff": cutoff},
            )
            or 0
        )
        if workflow:
            counts["workflow_last_hour"] = int(
                await self.db.fetch_val(
                    f"SELECT COALESCE(SUM(writes), 0) FROM hg_actions WHERE tenant_id = :tenant_id AND workflow = :workflow "  # noqa: S608
                    f"AND reserved_at >= :cutoff AND {counted}",
                    {**params, "tenant_id": tenant_id, "workflow": workflow, "cutoff": cutoff},
                )
                or 0
            )
        if run_id:
            counts["run"] = int(
                await self.db.fetch_val(
                    f"SELECT COALESCE(SUM(writes), 0) FROM hg_actions WHERE tenant_id = :tenant_id AND run_id = :run_id "  # noqa: S608
                    f"AND reserved_at IS NOT NULL AND {counted}",
                    {**params, "tenant_id": tenant_id, "run_id": run_id},
                )
                or 0
            )
        return counts

    # -- throttles --------------------------------------------------------------------------------

    async def throttled_until(self, key: str) -> float | None:
        """When the throttle for ``key`` ends, or ``None`` if it is not throttled now."""
        until = await self.db.fetch_val(
            "SELECT until_ts FROM hg_action_throttles WHERE throttle_key = :key", {"key": key}
        )
        if until is None or float(until) <= self.clock.now():
            return None
        return float(until)

    async def throttle(self, key: str, until: float, reason: str = "") -> None:
        """Hold writes for ``key`` back until ``until``. A later time never shortens an existing throttle."""
        await self.db.execute(
            """
            INSERT INTO hg_action_throttles (throttle_key, until_ts, reason)
            VALUES (:key, :until, :reason)
            ON CONFLICT (throttle_key) DO UPDATE
            SET until_ts = CASE WHEN excluded.until_ts > hg_action_throttles.until_ts
                                THEN excluded.until_ts ELSE hg_action_throttles.until_ts END,
                reason = excluded.reason
            """,
            {"key": key, "until": float(until), "reason": reason},
        )

    async def clear_throttle(self, key: str) -> None:
        await self.db.execute("DELETE FROM hg_action_throttles WHERE throttle_key = :key", {"key": key})

    # -- rows -------------------------------------------------------------------------------------

    @staticmethod
    def _record(row: Mapping[str, Any]) -> ActionRecord:
        def optional_float(name: str) -> float | None:
            value = row[name]
            return float(value) if value is not None else None

        diff = from_json(row["diff"])
        decision = from_json(row["decision"])
        receipt = from_json(row["receipt"])
        return ActionRecord(
            action_id=str(row["action_id"]),
            tenant_id=str(row["tenant_id"]),
            principal=Principal.model_validate(from_json(row["principal"])),
            account_id=row["account_id"],
            action=str(row["action"]),
            connector=str(row["connector"] or ""),
            object_type=str(row["object_type"] or ""),
            record_id=row["record_id"],
            operation=str(row["operation"] or "update"),
            writes=int(row["writes"] or 1),
            state=ActionState(str(row["state"])),
            proposal=ActionProposal.model_validate(from_json(row["proposal"])),
            proposal_hash=str(row["proposal_hash"]),
            origin=ActionOrigin.model_validate(from_json(row["origin"]) or {}),
            run_id=row["run_id"],
            workflow=row["workflow"],
            mode=str(row["mode"] or "live"),
            risk=RiskClass(int(row["risk"])),
            diff=ActionDiff.model_validate(diff) if diff is not None else None,
            diff_hash=row["diff_hash"],
            decision=PolicyDecision.model_validate(decision) if decision is not None else None,
            approval_id=row["approval_id"],
            idempotency_key=row["idempotency_key"],
            receipt=WriteReceipt.model_validate(receipt) if receipt is not None else None,
            reasons=[str(r) for r in from_json(row["reasons"]) or []],
            attempts=int(row["attempts"] or 0),
            conflicts=int(row["conflicts"] or 0),
            retry_after=optional_float("retry_after"),
            claim_owner=row["claim_owner"],
            claim_expires_at=optional_float("claim_expires_at"),
            previewed_at=optional_float("previewed_at"),
            ready_at=optional_float("ready_at"),
            reserved_at=optional_float("reserved_at"),
            wrote_at=optional_float("wrote_at"),
            compensates=row["compensates"],
            compensated_by=row["compensated_by"],
            resolution=from_json(row["resolution"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            completed_at=optional_float("completed_at"),
        )
