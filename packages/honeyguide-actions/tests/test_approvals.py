"""The approval store: requests, decisions, quorum, delegation, timeouts and batches."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from honeyguide.actions import (
    ACTION_MIGRATIONS,
    ApprovalError,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
)
from honeyguide.actions.testing import approver
from honeyguide.core import ActionDiff, FieldChange, Principal, RiskClass, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, migrate
from honeyguide.core.errors import NotFoundError

DIFF = ActionDiff(
    connector="crm",
    object_type="Lead",
    record_id="L1",
    record_version="7",
    changes=(FieldChange(field="Region", before="emea", after="apac"),),
)
DANA = approver("tenant-a", "dana", "approver")
ERIN = approver("tenant-a", "erin", "approver")


@pytest.fixture
async def store(db: Database, fake_clock: FakeClock) -> ApprovalStore:
    await migrate(db, ACTION_MIGRATIONS)
    return ApprovalStore(db, fake_clock)


@pytest.fixture
def heard(store: ApprovalStore) -> list[tuple[str, str, str]]:
    events: list[tuple[str, str, str]] = []

    async def listen(event: str, request: ApprovalRequest) -> None:
        events.append((event, request.approval_id, request.status.value))

    store.subscribe(listen)
    store.subscribe(listen)  # subscribing twice does not notify twice
    return events


async def ask(store: ApprovalStore, approval_id: str = "apr_1", **options: Any) -> ApprovalRequest:
    options.setdefault("approvers", ["role:approver"])
    options.setdefault("action_id", f"act_{approval_id}")
    options.setdefault("tenant_id", "tenant-a")
    options.setdefault("action", "lead.move_region")
    options.setdefault("diff", DIFF)
    options.setdefault("requested_by", "user:agent")
    return await store.request(approval_id=approval_id, **options)


# -- requests --------------------------------------------------------------------------------------------


async def test_a_request_is_created_once_and_holds_what_the_approver_needs(
    store: ApprovalStore, heard: list[tuple[str, str, str]], fake_clock: FakeClock
) -> None:
    first = await ask(
        store,
        approvers=["role:approver", "user:mona", "role:approver"],
        required=2,
        summary=DIFF.describe(),
        rationale="HQ moved.",
        risk=RiskClass.HIGH,
        reasons=["high-risk actions need a person's approval"],
        provenance={"has_untrusted_text": False, "sources": ["crm:Lead/L1#Region"]},
        batch_key="region-moves",
        run_id="run-1",
        timeout_seconds=3600,
    )
    again = await ask(store, approvers=["user:someone-else"], required=5)

    assert again == first
    assert first.status is ApprovalStatus.PENDING and not first.status.final
    assert first.approvers == ["role:approver", "user:mona"]
    assert (first.required, first.approvals, first.remaining) == (2, 0, 2)
    assert (first.diff, first.diff_hash, first.record_version) == (DIFF, DIFF.hash, "7")
    assert first.summary == "update Lead/L1 (Region: 'emea' -> 'apac')"
    assert (first.rationale, first.risk, first.batch_key, first.run_id) == (
        "HQ moved.",
        RiskClass.HIGH,
        "region-moves",
        "run-1",
    )
    assert first.provenance["sources"] == ["crm:Lead/L1#Region"]
    assert first.requested_at == fake_clock.now() and first.expires_at == fake_clock.now() + 3600
    assert first.decisions == [] and first.revision == 0
    assert heard == [("requested", "apr_1", "pending")]


async def test_a_request_needs_at_least_one_approval_and_may_never_expire(store: ApprovalStore) -> None:
    request = await ask(store, required=0)

    assert request.required == 1 and request.expires_at is None and request.timeout_seconds is None


async def test_requests_are_found_by_id_action_and_tenant(
    store: ApprovalStore, fake_clock: FakeClock
) -> None:
    await ask(store, "apr_1", action_id="act_1")
    fake_clock.advance(1)
    await ask(store, "apr_2", action_id="act_1", batch_key="moves")
    await ask(store, "apr_b", tenant_id="tenant-b")
    await store.reject("apr_1", scope=DANA)

    assert [r.approval_id for r in await store.for_action("act_1")] == ["apr_1", "apr_2"]
    assert await store.find("apr_404") is None
    with pytest.raises(NotFoundError):
        await store.get("apr_404")
    with pytest.raises(NotFoundError):
        await store.get("apr_1", tenant_id="tenant-b")

    async def ids(**filters: Any) -> list[str]:
        return [r.approval_id for r in await store.list_requests(tenant_id="tenant-a", **filters)]

    assert await ids() == ["apr_2"]  # pending by default
    assert await ids(status=None) == ["apr_1", "apr_2"]
    assert await ids(status="rejected") == ["apr_1"]
    assert await ids(batch_key="moves") == ["apr_2"] and await ids(batch_key="other") == []
    assert await ids(status=None, limit=1) == ["apr_1"]


# -- decisions -------------------------------------------------------------------------------------------


async def test_one_approval_approves_a_request_that_needs_one(
    store: ApprovalStore, heard: list[tuple[str, str, str]], fake_clock: FakeClock
) -> None:
    await ask(store)
    fake_clock.advance(10)

    request = await store.approve("apr_1", scope=DANA, comment="fine")

    assert request.status is ApprovalStatus.APPROVED and request.decided_at == fake_clock.now()
    assert request.revision == 1 and request.remaining == 0
    (vote,) = request.decisions
    assert (vote.approver, vote.identity, vote.on_behalf_of, vote.decision, vote.comment, vote.ts) == (
        "dana",
        "role:approver",
        None,
        "approve",
        "fine",
        fake_clock.now(),
    )
    assert heard[-1] == ("approved", "apr_1", "approved")


async def test_one_rejection_rejects_whatever_the_quorum(
    store: ApprovalStore, heard: list[tuple[str, str, str]]
) -> None:
    await ask(store, required=3)
    await store.approve("apr_1", scope=DANA)

    request = await store.reject("apr_1", scope=ERIN, comment="no")

    assert request.status is ApprovalStatus.REJECTED
    assert [(vote.approver, vote.decision) for vote in request.decisions] == [
        ("dana", "approve"),
        ("erin", "reject"),
    ]
    assert [event for event, _, _ in heard] == [
        "requested",
        "rejected",
    ]  # a partial approval is not announced


async def test_a_quorum_counts_people_not_votes(store: ApprovalStore) -> None:
    await ask(store, required=2)

    partial = await store.approve("apr_1", scope=DANA)
    assert partial.status is ApprovalStatus.PENDING and partial.remaining == 1 and partial.decided_at is None
    assert await store.inbox(DANA) == [], "it waits for someone else now"
    assert [r.approval_id for r in await store.inbox(ERIN)] == ["apr_1"]
    with pytest.raises(ApprovalError, match="dana has already decided"):
        await store.approve("apr_1", scope=DANA)
    with pytest.raises(ApprovalError, match="dana has already decided"):
        await store.reject("apr_1", scope=DANA)

    final = await store.approve("apr_1", scope=ERIN)
    assert final.status is ApprovalStatus.APPROVED and final.approvals == 2


async def test_two_people_deciding_at_the_same_moment_are_both_recorded(store: ApprovalStore) -> None:
    await ask(store, required=2)

    await asyncio.gather(store.approve("apr_1", scope=DANA), store.approve("apr_1", scope=ERIN))

    request = await store.get("apr_1")
    assert request.status is ApprovalStatus.APPROVED
    assert sorted(vote.approver for vote in request.decisions) == ["dana", "erin"]


async def test_a_closed_request_cannot_be_decided_again(store: ApprovalStore) -> None:
    await ask(store)
    await store.approve("apr_1", scope=DANA)

    with pytest.raises(ApprovalError, match="apr_1 is already approved"):
        await store.reject("apr_1", scope=ERIN)
    with pytest.raises(NotFoundError):
        await store.approve("apr_404", scope=DANA)


async def test_a_failing_listener_does_not_undo_a_decision(store: ApprovalStore) -> None:
    async def broken(event: str, request: ApprovalRequest) -> None:
        raise RuntimeError("pager is down")

    store.subscribe(broken)
    await ask(store)

    request = await store.approve("apr_1", scope=DANA)

    assert request.status is ApprovalStatus.APPROVED
    assert (await store.get("apr_1")).status is ApprovalStatus.APPROVED


# -- who may decide ----------------------------------------------------------------------------------------


async def test_a_person_is_eligible_by_user_role_or_group(store: ApprovalStore) -> None:
    await ask(store, "by_user", approvers=["user:sam"])
    await ask(store, "by_role", approvers=["role:sales-ops"])
    await ask(store, "by_group", approvers=["group:emea-leads"])
    sam = Scope(
        tenant_id="tenant-a", principal=Principal(id="sam", roles=("sales-ops",), groups=("emea-leads",))
    )
    pat = Scope(tenant_id="tenant-a", principal=Principal(id="pat", roles=("support",)))

    identities = [
        (await store.approve(name, scope=sam)).decisions[0].identity
        for name in ("by_user", "by_role", "by_group")
    ]
    assert identities == ["user:sam", "role:sales-ops", "group:emea-leads"]
    await ask(store, "again", approvers=["role:sales-ops"])
    with pytest.raises(ApprovalError, match="user:pat is not an approver of this request"):
        await store.approve("again", scope=pat)
    assert await store.inbox(pat) == []


async def test_the_requester_is_not_eligible_unless_self_approval_is_allowed(
    db: Database, store: ApprovalStore, fake_clock: FakeClock
) -> None:
    await ask(store, requested_by="user:dana")

    with pytest.raises(ApprovalError, match="the requester of a change cannot approve it"):
        await store.approve("apr_1", scope=DANA)
    assert await store.inbox(DANA) == []
    assert [r.approval_id for r in await store.inbox(ERIN)] == ["apr_1"]

    relaxed = ApprovalStore(db, fake_clock, allow_self_approval=True)
    assert [r.approval_id for r in await relaxed.inbox(DANA)] == ["apr_1"]
    assert (await relaxed.approve("apr_1", scope=DANA)).status is ApprovalStatus.APPROVED


async def test_the_inbox_shows_pending_requests_the_caller_may_decide_oldest_first(
    store: ApprovalStore, fake_clock: FakeClock
) -> None:
    await ask(store, "apr_old")
    fake_clock.advance(1)
    await ask(store, "apr_other_role", approvers=["role:finance"])
    await ask(store, "apr_done")
    await ask(store, "apr_b", tenant_id="tenant-b")
    fake_clock.advance(1)
    await ask(store, "apr_new", batch_key="moves")
    await store.approve("apr_done", scope=ERIN)

    assert [r.approval_id for r in await store.inbox(DANA)] == ["apr_old", "apr_new"]
    assert [r.approval_id for r in await store.inbox(DANA, limit=1)] == ["apr_old"]
    assert [r.approval_id for r in await store.inbox(DANA, batch_key="moves")] == ["apr_new"]
    assert [r.approval_id for r in await store.inbox(approver("tenant-b"))] == ["apr_b"]


async def test_requests_for_other_people_do_not_fill_the_inbox(store: ApprovalStore) -> None:
    for number in range(205):
        await ask(store, f"apr_finance_{number:03}", approvers=["role:finance"], batch_key="moves")
    for number in range(205):
        await ask(store, f"apr_own_{number:03}", requested_by="user:dana", batch_key="moves")
    await ask(store, "apr_x", batch_key="moves")
    await ask(store, "apr_y", approvers=["user:erin", "user:dana"], batch_key="moves")

    assert [r.approval_id for r in await store.inbox(DANA)] == ["apr_x", "apr_y"]
    assert [r.approval_id for r in await store.inbox(DANA, limit=1)] == ["apr_x"]
    assert len(await store.inbox(ERIN, limit=300)) == 207
    assert await store.inbox(approver("tenant-a", "nobody", "sales"), limit=0) == []

    decided = await store.decide_batch("moves", scope=ERIN, approve=True)
    assert len(decided) == 207 and all(r.status is ApprovalStatus.APPROVED for r in decided)
    assert await store.inbox(DANA) == []


# -- delegation ----------------------------------------------------------------------------------------------


async def test_a_delegate_may_decide_until_the_delegation_ends(
    store: ApprovalStore, fake_clock: FakeClock
) -> None:
    sam = Scope(tenant_id="tenant-a", principal=Principal(id="sam"))
    await ask(store, "apr_1")
    await ask(store, "apr_2")
    await ask(store, "apr_3")
    with pytest.raises(ApprovalError, match="not an approver"):
        await store.approve("apr_1", scope=sam)

    await store.delegate(
        tenant_id="tenant-a",
        from_identity="role:approver",
        to_identity="user:sam",
        expires_at=fake_clock.now() + 3600,
        by="user:dana",
    )
    (delegation,) = await store.delegations("tenant-a")
    assert (delegation.from_identity, delegation.to_identity, delegation.created_by) == (
        "role:approver",
        "user:sam",
        "user:dana",
    )
    assert await store.delegations("tenant-b") == []
    assert len(await store.inbox(sam)) == 3

    vote = (await store.approve("apr_1", scope=sam)).decisions[0]
    assert (vote.approver, vote.identity, vote.on_behalf_of) == ("sam", "user:sam", "role:approver")

    fake_clock.advance(3600)
    assert await store.delegations("tenant-a") == []
    with pytest.raises(ApprovalError, match="not an approver"):
        await store.approve("apr_2", scope=sam)


async def test_a_delegation_can_be_withdrawn_and_is_per_tenant(store: ApprovalStore) -> None:
    sam = Scope(tenant_id="tenant-a", principal=Principal(id="sam"))
    await ask(store)
    await store.delegate(tenant_id="tenant-b", from_identity="role:approver", to_identity="user:sam")
    with pytest.raises(ApprovalError, match="not an approver"):
        await store.approve("apr_1", scope=sam)  # a delegation in another tenant means nothing here

    await store.delegate(tenant_id="tenant-a", from_identity="role:approver", to_identity="user:sam")
    assert len(await store.inbox(sam)) == 1
    assert (
        await store.revoke_delegation(
            tenant_id="tenant-a", from_identity="role:approver", to_identity="user:sam"
        )
        == 1
    )
    assert (
        await store.revoke_delegation(
            tenant_id="tenant-a", from_identity="role:approver", to_identity="user:sam"
        )
        == 0
    )

    assert await store.inbox(sam) == []
    with pytest.raises(ApprovalError, match="cannot delegate to itself"):
        await store.delegate(tenant_id="tenant-a", from_identity="user:sam", to_identity="user:sam")


async def test_a_role_can_be_delegated_to_a_role(store: ApprovalStore) -> None:
    await ask(store)
    await store.delegate(tenant_id="tenant-a", from_identity="role:approver", to_identity="role:deputy")
    deputy = approver("tenant-a", "dee", "deputy")

    vote = (await store.approve("apr_1", scope=deputy)).decisions[0]

    assert (vote.identity, vote.on_behalf_of) == ("role:deputy", "role:approver")


# -- timeouts ------------------------------------------------------------------------------------------------


async def test_a_request_expires_when_its_time_is_up(
    store: ApprovalStore, heard: list[tuple[str, str, str]], fake_clock: FakeClock
) -> None:
    request = await ask(store, timeout_seconds=600)

    fake_clock.advance(599)
    assert (await store.process_timeout(request)).status is ApprovalStatus.PENDING
    assert await store.sweep() == []
    fake_clock.advance(1)
    (expired,) = await store.sweep()

    assert expired.status is ApprovalStatus.EXPIRED and expired.decided_at == fake_clock.now()
    assert heard[-1] == ("expired", "apr_1", "expired")
    assert await store.sweep() == []
    with pytest.raises(ApprovalError, match="already expired"):
        await store.approve("apr_1", scope=DANA)


async def test_deciding_on_a_request_that_is_past_its_time_expires_it_instead(
    store: ApprovalStore, fake_clock: FakeClock
) -> None:
    await ask(store, timeout_seconds=600)
    fake_clock.advance(601)

    with pytest.raises(ApprovalError, match="already expired"):
        await store.approve("apr_1", scope=DANA)
    assert (await store.get("apr_1")).status is ApprovalStatus.EXPIRED


async def test_a_request_escalates_once_and_then_expires(
    store: ApprovalStore, heard: list[tuple[str, str, str]], fake_clock: FakeClock
) -> None:
    await ask(
        store, timeout_seconds=600, on_timeout="escalate", escalate_to=["role:manager", "role:approver"]
    )
    manager = approver("tenant-a", "mona", "manager")
    assert await store.inbox(manager) == []

    fake_clock.advance(600)
    (escalated,) = await store.sweep()

    assert escalated.status is ApprovalStatus.PENDING and escalated.escalated
    assert escalated.approvers == ["role:approver", "role:manager"]
    assert escalated.expires_at == fake_clock.now() + 600
    assert heard[-1] == ("escalated", "apr_1", "pending")
    assert [r.approval_id for r in await store.inbox(manager)] == ["apr_1"]

    fake_clock.advance(600)
    (expired,) = await store.sweep()
    assert expired.status is ApprovalStatus.EXPIRED


async def test_escalation_without_anyone_to_escalate_to_expires(
    store: ApprovalStore, fake_clock: FakeClock
) -> None:
    await ask(store, timeout_seconds=600, on_timeout="escalate")
    fake_clock.advance(600)

    (expired,) = await store.sweep()

    assert expired.status is ApprovalStatus.EXPIRED and not expired.escalated


# -- void and batches ------------------------------------------------------------------------------------------


async def test_only_a_pending_request_can_be_voided(
    store: ApprovalStore, heard: list[tuple[str, str, str]]
) -> None:
    await ask(store, "apr_1")
    await ask(store, "apr_2")
    await store.approve("apr_2", scope=DANA)

    voided = await store.void("apr_1", "the record changed")
    untouched = await store.void("apr_2", "too late")

    assert voided is not None and voided.status is ApprovalStatus.VOID and voided.status.final
    assert untouched is not None and untouched.status is ApprovalStatus.APPROVED
    assert await store.void("apr_404") is None
    assert [event for event in heard if event[0] == "void"] == [("void", "apr_1", "void")]
    with pytest.raises(ApprovalError, match="already void"):
        await store.approve("apr_1", scope=DANA)


async def test_a_batch_is_decided_for_every_request_the_caller_may_decide(store: ApprovalStore) -> None:
    for number in range(3):
        await ask(store, f"apr_{number}", batch_key="moves")
    await ask(store, "apr_own", batch_key="moves", requested_by="user:dana")
    await ask(store, "apr_finance", batch_key="moves", approvers=["role:finance"])
    await ask(store, "apr_elsewhere", batch_key="other")

    decided = await store.decide_batch("moves", scope=DANA, approve=True, comment="bulk")

    assert sorted(request.approval_id for request in decided) == ["apr_0", "apr_1", "apr_2"]
    assert all(request.status is ApprovalStatus.APPROVED for request in decided)
    assert all(request.decisions[0].comment == "bulk" for request in decided)
    still_pending = [r.approval_id for r in await store.list_requests(tenant_id="tenant-a")]
    assert sorted(still_pending) == ["apr_elsewhere", "apr_finance", "apr_own"]
    assert await store.decide_batch("moves", scope=DANA, approve=False) == []
