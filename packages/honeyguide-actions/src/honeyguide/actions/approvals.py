"""Approvals: a person's decision on one exact change.

An approval request is bound to the hash of the diff the approver was shown and to the
version the record had at that moment. If the record changes before the write, the diff
hash changes, the request is voided and a new one is raised: nobody's "yes" is ever
applied to a change they did not see.

Requests support a quorum (``required`` distinct approvers), delegation ("while I am
away, Dana approves for me"), timeouts that expire or escalate, and batches so that many
small, similar changes can be decided together.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.actions import ActionDiff, RiskClass
from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database, expand_in
from honeyguide.core.errors import HoneyguideError, NotFoundError
from honeyguide.core.scope import Principal, Scope

__all__ = [
    "ApprovalError",
    "ApprovalListener",
    "ApprovalRequest",
    "ApprovalStatus",
    "ApprovalStore",
    "ApprovalVote",
    "Delegation",
]

log = logging.getLogger("honeyguide.actions.approvals")


class ApprovalError(HoneyguideError):
    """A decision could not be recorded: the person may not decide, or the request is closed."""


class ApprovalStatus(enum.StrEnum):
    """Where an approval request stands."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    VOID = "void"
    """The change the approver was shown no longer exists (the record changed)."""

    @property
    def final(self) -> bool:
        return self is not ApprovalStatus.PENDING


class ApprovalVote(BaseModel):
    """One person's decision on a request."""

    model_config = ConfigDict(extra="forbid")

    approver: str
    """Principal id of the person who decided."""
    identity: str
    """The identity that made them eligible, for example ``role:sales-ops``."""
    on_behalf_of: str | None = None
    """The identity that delegated to them, when they decided as a delegate."""
    decision: Literal["approve", "reject"]
    comment: str = ""
    ts: float = 0.0


class ApprovalRequest(BaseModel):
    """A request for a person to approve one exact diff."""

    model_config = ConfigDict(extra="forbid")

    approval_id: str
    action_id: str
    tenant_id: str
    status: ApprovalStatus
    action: str
    summary: str = ""
    rationale: str = ""
    """The agent's stated reason. Shown to approvers; never used to make a decision."""
    risk: RiskClass = RiskClass.LOW
    diff: ActionDiff
    diff_hash: str
    record_version: str | None = None
    reasons: list[str] = Field(default_factory=list)
    """Why policy asked for approval."""
    provenance: dict[str, Any] = Field(default_factory=dict)
    """Summary of the data that influenced the proposal (trust level, flags, sources)."""
    approvers: list[str] = Field(default_factory=list)
    required: int = 1
    decisions: list[ApprovalVote] = Field(default_factory=list)
    batch_key: str | None = None
    requested_by: str = ""
    run_id: str | None = None
    requested_at: float = 0.0
    timeout_seconds: float | None = None
    expires_at: float | None = None
    decided_at: float | None = None
    on_timeout: Literal["expire", "escalate"] = "expire"
    escalate_to: list[str] = Field(default_factory=list)
    escalated: bool = False
    revision: int = 0

    @property
    def approvals(self) -> int:
        return len({vote.approver for vote in self.decisions if vote.decision == "approve"})

    @property
    def remaining(self) -> int:
        """Approvals still needed."""
        return max(0, self.required - self.approvals)


class Delegation(BaseModel):
    """One identity letting another decide in its place."""

    model_config = ConfigDict(extra="forbid")

    id: int
    tenant_id: str
    from_identity: str
    to_identity: str
    expires_at: float | None = None
    created_by: str = ""
    created_at: float = 0.0


ApprovalListener = Callable[[str, ApprovalRequest], Awaitable[None]]
"""Called with an event name (``requested``, ``escalated``, ``approved``, ``rejected``,
``expired`` or ``void``) and the request. Use it to notify people or to wake a run."""

_SELECT = "SELECT * FROM hg_approvals"
_PAGE = 200


class ApprovalStore:
    """Creates approval requests and records decisions on them."""

    def __init__(
        self, db: Database, clock: Clock | None = None, *, allow_self_approval: bool = False
    ) -> None:
        self.db = db
        self.clock: Clock = clock or SystemClock()
        self.allow_self_approval = allow_self_approval
        self._listeners: list[ApprovalListener] = []

    def subscribe(self, listener: ApprovalListener) -> None:
        """Register a callback for approval events."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    async def _announce(self, event: str, request: ApprovalRequest) -> None:
        for listener in list(self._listeners):
            try:
                await listener(event, request)
            except Exception:
                # A failing notification must not undo a recorded decision. Sweeps notify again.
                log.exception("approval listener failed for %s (%s)", request.approval_id, event)

    # -- requests -------------------------------------------------------------------------------

    async def request(
        self,
        *,
        approval_id: str,
        action_id: str,
        tenant_id: str,
        action: str,
        diff: ActionDiff,
        approvers: Sequence[str],
        required: int = 1,
        summary: str = "",
        rationale: str = "",
        risk: RiskClass = RiskClass.LOW,
        reasons: Sequence[str] = (),
        provenance: dict[str, Any] | None = None,
        batch_key: str | None = None,
        requested_by: str = "",
        run_id: str | None = None,
        timeout_seconds: float | None = None,
        on_timeout: Literal["expire", "escalate"] = "expire",
        escalate_to: Sequence[str] = (),
    ) -> ApprovalRequest:
        """Create the request unless it exists. The id is derived from the action and the diff hash,
        so asking twice for the same change returns the same request."""
        now = self.clock.now()
        unique_approvers = list(dict.fromkeys(approvers))
        created = await self.db.execute(
            """
            INSERT INTO hg_approvals (
                approval_id, action_id, tenant_id, status, action, summary, rationale, risk, diff, diff_hash,
                record_version, reasons, provenance, approvers, required, decisions, batch_key, requested_by,
                run_id, requested_at, timeout_seconds, expires_at, on_timeout, escalate_to
            ) VALUES (
                :approval_id, :action_id, :tenant_id, 'pending', :action, :summary, :rationale, :risk, :diff,
                :diff_hash, :record_version, :reasons, :provenance, :approvers, :required, :decisions,
                :batch_key, :requested_by, :run_id, :requested_at, :timeout_seconds, :expires_at, :on_timeout,
                :escalate_to
            )
            ON CONFLICT (approval_id) DO NOTHING
            """,
            {
                "approval_id": approval_id,
                "action_id": action_id,
                "tenant_id": tenant_id,
                "action": action,
                "summary": summary,
                "rationale": rationale,
                "risk": int(risk),
                "diff": to_json(diff),
                "diff_hash": diff.hash,
                "record_version": diff.record_version,
                "reasons": to_json(list(reasons)),
                "provenance": to_json(provenance or {}),
                "approvers": to_json(unique_approvers),
                "required": max(1, int(required)),
                "decisions": "[]",
                "batch_key": batch_key,
                "requested_by": requested_by,
                "run_id": run_id,
                "requested_at": now,
                "timeout_seconds": timeout_seconds,
                "expires_at": now + timeout_seconds if timeout_seconds is not None else None,
                "on_timeout": on_timeout,
                "escalate_to": to_json(list(dict.fromkeys(escalate_to))),
            },
        )
        request = await self.get(approval_id)
        if created:
            await self._announce("requested", request)
        return request

    async def find(self, approval_id: str) -> ApprovalRequest | None:
        """The request with this id, or ``None``."""
        row = await self.db.fetch_one(f"{_SELECT} WHERE approval_id = :id", {"id": approval_id})
        return self._request(row) if row is not None else None

    async def get(self, approval_id: str, *, tenant_id: str | None = None) -> ApprovalRequest:
        """Load a request. With ``tenant_id``, a request of another tenant is reported as not found."""
        request = await self.find(approval_id)
        if request is None or (tenant_id is not None and request.tenant_id != tenant_id):
            raise NotFoundError(f"no approval request {approval_id!r}")
        return request

    async def for_action(self, action_id: str) -> list[ApprovalRequest]:
        """Every request that was raised for an action, oldest first."""
        rows = await self.db.fetch_all(
            f"{_SELECT} WHERE action_id = :action_id ORDER BY requested_at, approval_id",
            {"action_id": action_id},
        )
        return [self._request(row) for row in rows]

    async def list_requests(
        self,
        *,
        tenant_id: str,
        status: ApprovalStatus | str | None = ApprovalStatus.PENDING,
        batch_key: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        """A tenant's requests, oldest first. ``status=None`` lists them in every status."""
        clauses = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": tenant_id, "limit": int(limit)}
        if status is not None:
            clauses.append("status = :status")
            params["status"] = ApprovalStatus(status).value
        if batch_key is not None:
            clauses.append("batch_key = :batch_key")
            params["batch_key"] = batch_key
        rows = await self.db.fetch_all(
            f"{_SELECT} WHERE {' AND '.join(clauses)} ORDER BY requested_at, approval_id LIMIT :limit",
            params,
        )
        return [self._request(row) for row in rows]

    async def inbox(
        self, scope: Scope, *, batch_key: str | None = None, limit: int = 100
    ) -> list[ApprovalRequest]:
        """Pending requests the caller may decide, oldest first.

        A request the caller has already decided on is left out: when it needs more than
        one approval, it waits for the others, not for them.
        """
        delegated = await self._delegated_identities(scope)
        found: list[ApprovalRequest] = []
        after: tuple[float, str] | None = None
        while len(found) < limit:
            page = await self._pending_for(scope, delegated, batch_key=batch_key, after=after)
            found.extend(request for request in page if self._may_decide(request, scope, delegated))
            if len(page) < _PAGE:
                break
            after = (page[-1].requested_at, page[-1].approval_id)
        return found[:limit]

    def _may_decide(self, request: ApprovalRequest, scope: Scope, delegated: dict[str, str]) -> bool:
        identity, _, _ = self._eligibility(request, scope.principal, delegated, check_self=True)
        voted = any(vote.approver == scope.principal.id for vote in request.decisions)
        return identity is not None and not voted

    async def _pending_for(
        self,
        scope: Scope,
        delegated: dict[str, str],
        *,
        batch_key: str | None = None,
        after: tuple[float, str] | None = None,
    ) -> list[ApprovalRequest]:
        """A page of the pending requests that name one of the caller's identities as an approver."""
        clause, params = expand_in("identity", [*scope.principal.identities(), *delegated])
        elements = "jsonb_array_elements_text" if self.db.dialect == "postgres" else "json_each"
        names_caller = f"{elements}(hg_approvals.approvers) AS approver WHERE approver.value IN ({clause})"
        clauses = [
            "tenant_id = :tenant_id",
            "status = 'pending'",
            f"EXISTS (SELECT 1 FROM {names_caller})",  # noqa: S608
        ]
        params.update(tenant_id=scope.tenant_id, limit=_PAGE)
        if batch_key is not None:
            clauses.append("batch_key = :batch_key")
            params["batch_key"] = batch_key
        if after is not None:
            clauses.append(
                "(requested_at > :after_ts OR (requested_at = :after_ts AND approval_id > :after_id))"
            )
            params.update(after_ts=after[0], after_id=after[1])
        rows = await self.db.fetch_all(
            f"{_SELECT} WHERE {' AND '.join(clauses)} ORDER BY requested_at, approval_id LIMIT :limit",
            params,
        )
        return [self._request(row) for row in rows]

    # -- delegation -----------------------------------------------------------------------------

    async def delegate(
        self,
        *,
        tenant_id: str,
        from_identity: str,
        to_identity: str,
        expires_at: float | None = None,
        by: str = "",
    ) -> None:
        """Let ``to_identity`` approve wherever ``from_identity`` may, until ``expires_at``."""
        if from_identity == to_identity:
            raise ApprovalError("an identity cannot delegate to itself")
        await self.db.execute(
            """
            INSERT INTO hg_approval_delegations (tenant_id, from_identity, to_identity, expires_at, created_by, created_at)
            VALUES (:tenant_id, :from_identity, :to_identity, :expires_at, :created_by, :created_at)
            """,
            {
                "tenant_id": tenant_id,
                "from_identity": from_identity,
                "to_identity": to_identity,
                "expires_at": expires_at,
                "created_by": by,
                "created_at": self.clock.now(),
            },
        )

    async def revoke_delegation(self, *, tenant_id: str, from_identity: str, to_identity: str) -> int:
        """Withdraw a delegation. Returns how many delegations were revoked."""
        return await self.db.execute(
            """
            UPDATE hg_approval_delegations SET revoked = 1
            WHERE tenant_id = :tenant_id AND from_identity = :from_identity
              AND to_identity = :to_identity AND revoked = 0
            """,
            {"tenant_id": tenant_id, "from_identity": from_identity, "to_identity": to_identity},
        )

    async def delegations(self, tenant_id: str) -> list[Delegation]:
        """Delegations that are in force now."""
        rows = await self.db.fetch_all(
            """
            SELECT id, tenant_id, from_identity, to_identity, expires_at, created_by, created_at
            FROM hg_approval_delegations
            WHERE tenant_id = :tenant_id AND revoked = 0 AND (expires_at IS NULL OR expires_at > :now)
            ORDER BY id
            """,
            {"tenant_id": tenant_id, "now": self.clock.now()},
        )
        return [
            Delegation(
                id=int(row["id"]),
                tenant_id=str(row["tenant_id"]),
                from_identity=str(row["from_identity"]),
                to_identity=str(row["to_identity"]),
                expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
                created_by=str(row["created_by"] or ""),
                created_at=float(row["created_at"]),
            )
            for row in rows
        ]

    async def _delegated_identities(self, scope: Scope) -> dict[str, str]:
        """Identities delegated to the caller, each mapped to the caller's identity that received it."""
        identities = list(scope.principal.identities())
        clause, params = expand_in("i", identities)
        rows = await self.db.fetch_all(
            f"SELECT from_identity, to_identity FROM hg_approval_delegations "  # noqa: S608
            f"WHERE tenant_id = :tenant_id AND revoked = 0 AND (expires_at IS NULL OR expires_at > :now) "
            f"AND to_identity IN ({clause}) ORDER BY id",
            {**params, "tenant_id": scope.tenant_id, "now": self.clock.now()},
        )
        return {str(row["from_identity"]): str(row["to_identity"]) for row in rows}

    def _eligibility(
        self,
        request: ApprovalRequest,
        principal: Principal,
        delegated: dict[str, str],
        *,
        check_self: bool,
    ) -> tuple[str | None, str | None, str]:
        """Return ``(identity, on_behalf_of, problem)``. ``identity`` is ``None`` when not eligible."""
        own = f"user:{principal.id}"
        if check_self and not self.allow_self_approval and request.requested_by == own:
            return None, None, "the requester of a change cannot approve it"
        identities = principal.identities()
        for identity in identities:
            if identity in request.approvers:
                return identity, None, ""
        for source, receiver in delegated.items():
            if source in request.approvers:
                return receiver, source, ""
        return None, None, f"{own} is not an approver of this request"

    # -- decisions --------------------------------------------------------------------------------

    async def approve(self, approval_id: str, *, scope: Scope, comment: str = "") -> ApprovalRequest:
        """Record the caller's approval. See :meth:`decide`."""
        return await self.decide(approval_id, scope=scope, approve=True, comment=comment)

    async def reject(self, approval_id: str, *, scope: Scope, comment: str = "") -> ApprovalRequest:
        """Record the caller's rejection. See :meth:`decide`."""
        return await self.decide(approval_id, scope=scope, approve=False, comment=comment)

    async def decide(
        self, approval_id: str, *, scope: Scope, approve: bool, comment: str = ""
    ) -> ApprovalRequest:
        """Record the caller's decision.

        One rejection rejects the request. It is approved once ``required`` distinct people
        have approved. Raises :class:`ApprovalError` if the caller may not decide or the
        request is no longer pending.
        """
        delegated = await self._delegated_identities(scope)
        for _ in range(8):
            request = await self.get(approval_id, tenant_id=scope.tenant_id)
            request = await self.process_timeout(request)
            if request.status is not ApprovalStatus.PENDING:
                raise ApprovalError(f"approval request {approval_id} is already {request.status.value}")
            identity, on_behalf_of, problem = self._eligibility(
                request, scope.principal, delegated, check_self=True
            )
            if identity is None:
                raise ApprovalError(problem)
            if any(vote.approver == scope.principal.id for vote in request.decisions):
                raise ApprovalError(f"{scope.principal.id} has already decided on this request")
            now = self.clock.now()
            vote = ApprovalVote(
                approver=scope.principal.id,
                identity=identity,
                on_behalf_of=on_behalf_of,
                decision="approve" if approve else "reject",
                comment=comment,
                ts=now,
            )
            decisions = [*request.decisions, vote]
            if not approve:
                status = ApprovalStatus.REJECTED
            elif len({v.approver for v in decisions if v.decision == "approve"}) >= request.required:
                status = ApprovalStatus.APPROVED
            else:
                status = ApprovalStatus.PENDING
            updated = await self.db.execute(
                """
                UPDATE hg_approvals
                SET decisions = :decisions, status = :status, decided_at = :decided_at, revision = revision + 1
                WHERE approval_id = :approval_id AND revision = :revision AND status = 'pending'
                """,
                {
                    "decisions": to_json([v.model_dump(mode="json") for v in decisions]),
                    "status": status.value,
                    "decided_at": now if status.final else None,
                    "approval_id": approval_id,
                    "revision": request.revision,
                },
            )
            if updated:
                result = await self.get(approval_id)
                if status.final:
                    await self._announce(status.value, result)
                return result
        raise ApprovalError(f"approval request {approval_id} is being decided by someone else; try again")

    async def decide_batch(
        self, batch_key: str, *, scope: Scope, approve: bool, comment: str = ""
    ) -> list[ApprovalRequest]:
        """Decide every pending request of a batch that the caller may decide."""
        delegated = await self._delegated_identities(scope)
        decided: list[ApprovalRequest] = []
        after: tuple[float, str] | None = None
        while True:
            page = await self._pending_for(scope, delegated, batch_key=batch_key, after=after)
            for request in page:
                if not self._may_decide(request, scope, delegated):
                    continue
                try:
                    decided.append(
                        await self.decide(request.approval_id, scope=scope, approve=approve, comment=comment)
                    )
                except ApprovalError as exc:
                    log.info("skipped %s in batch %s: %s", request.approval_id, batch_key, exc)
            if len(page) < _PAGE:
                return decided
            after = (page[-1].requested_at, page[-1].approval_id)

    async def void(self, approval_id: str, reason: str = "") -> ApprovalRequest | None:
        """Close a pending request because the change it describes no longer exists."""
        updated = await self.db.execute(
            """
            UPDATE hg_approvals SET status = 'void', decided_at = :now, revision = revision + 1
            WHERE approval_id = :approval_id AND status = 'pending'
            """,
            {"approval_id": approval_id, "now": self.clock.now()},
        )
        request = await self.find(approval_id)
        if updated and request is not None:
            log.info("approval %s voided: %s", approval_id, reason)
            await self._announce("void", request)
        return request

    # -- timeouts ---------------------------------------------------------------------------------

    async def process_timeout(self, request: ApprovalRequest) -> ApprovalRequest:
        """Expire or escalate ``request`` if its time is up. Returns the current request."""
        if request.status is not ApprovalStatus.PENDING or request.expires_at is None:
            return request
        now = self.clock.now()
        if request.expires_at > now:
            return request
        if request.on_timeout == "escalate" and not request.escalated and request.escalate_to:
            approvers = list(dict.fromkeys([*request.approvers, *request.escalate_to]))
            timeout = request.timeout_seconds
            updated = await self.db.execute(
                """
                UPDATE hg_approvals
                SET approvers = :approvers, escalated = 1, expires_at = :expires_at, revision = revision + 1
                WHERE approval_id = :approval_id AND revision = :revision AND status = 'pending'
                """,
                {
                    "approvers": to_json(approvers),
                    "expires_at": now + timeout if timeout is not None else None,
                    "approval_id": request.approval_id,
                    "revision": request.revision,
                },
            )
            current = await self.get(request.approval_id)
            if updated:
                await self._announce("escalated", current)
            return current
        updated = await self.db.execute(
            """
            UPDATE hg_approvals SET status = 'expired', decided_at = :now, revision = revision + 1
            WHERE approval_id = :approval_id AND revision = :revision AND status = 'pending'
            """,
            {"now": now, "approval_id": request.approval_id, "revision": request.revision},
        )
        current = await self.get(request.approval_id)
        if updated:
            await self._announce("expired", current)
        return current

    async def sweep(self, *, limit: int = 200) -> list[ApprovalRequest]:
        """Expire or escalate every request whose time is up. Returns the requests that changed."""
        rows = await self.db.fetch_all(
            f"{_SELECT} WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= :now "
            "ORDER BY expires_at LIMIT :limit",
            {"now": self.clock.now(), "limit": int(limit)},
        )
        changed: list[ApprovalRequest] = []
        for row in rows:
            before = self._request(row)
            after = await self.process_timeout(before)
            if after.revision != before.revision:
                changed.append(after)
        return changed

    # -- rows ---------------------------------------------------------------------------------------

    @staticmethod
    def _request(row: dict[str, Any]) -> ApprovalRequest:
        def optional_float(name: str) -> float | None:
            value = row[name]
            return float(value) if value is not None else None

        return ApprovalRequest(
            approval_id=str(row["approval_id"]),
            action_id=str(row["action_id"]),
            tenant_id=str(row["tenant_id"]),
            status=ApprovalStatus(str(row["status"])),
            action=str(row["action"]),
            summary=str(row["summary"] or ""),
            rationale=str(row["rationale"] or ""),
            risk=RiskClass(int(row["risk"])),
            diff=ActionDiff.model_validate(from_json(row["diff"])),
            diff_hash=str(row["diff_hash"]),
            record_version=row["record_version"],
            reasons=[str(r) for r in from_json(row["reasons"]) or []],
            provenance=from_json(row["provenance"]) or {},
            approvers=[str(a) for a in from_json(row["approvers"]) or []],
            required=int(row["required"]),
            decisions=[ApprovalVote.model_validate(v) for v in from_json(row["decisions"]) or []],
            batch_key=row["batch_key"],
            requested_by=str(row["requested_by"] or ""),
            run_id=row["run_id"],
            requested_at=float(row["requested_at"]),
            timeout_seconds=optional_float("timeout_seconds"),
            expires_at=optional_float("expires_at"),
            decided_at=optional_float("decided_at"),
            on_timeout="escalate" if row["on_timeout"] == "escalate" else "expire",
            escalate_to=[str(a) for a in from_json(row["escalate_to"]) or []],
            escalated=bool(row["escalated"]),
            revision=int(row["revision"]),
        )
