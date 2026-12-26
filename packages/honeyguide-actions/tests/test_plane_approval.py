"""Approval: a person's yes applies to one exact diff, and to nothing else."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    ActionState,
    ApprovalError,
    ApprovalStatus,
    PlaneSettings,
    RulePolicy,
    SimulatedCrm,
    Write,
    default_policy,
)
from honeyguide.actions.testing import approver
from honeyguide.core import (
    ActionOrigin,
    ActionProposal,
    ActionStatus,
    Principal,
    Provenance,
    RiskClass,
    Scope,
    TrustLevel,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import NotFoundError

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

MOVE = {"lead_id": "L1", "region": "apac"}
DAY = 86_400.0


class Move(BaseModel):
    lead_id: str
    region: str


async def stages(plane: ActionPlane, action_id: str) -> list[str]:
    return [event.stage for event in await plane.history(action_id)]


async def waiting_move(plane: ActionPlane, scope: Scope, key: str = "move-L1", **options: Any) -> Any:
    result = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key=key, **options)
    assert result.status is ActionStatus.AWAITING_APPROVAL
    assert result.approval_id is not None
    return result


# -- asking -------------------------------------------------------------------------------------------


async def test_a_high_risk_change_waits_for_a_person_and_writes_nothing(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    result = await plane.propose(
        "lead.move_region", MOVE, scope=scope, idempotency_key="move-L1", rationale="HQ moved to Singapore."
    )

    assert result.status is ActionStatus.AWAITING_APPROVAL and not result.terminal and not result.ok
    assert result.reasons == ["high-risk actions need a person's approval"]
    assert result.retry_after == fake_clock.now() + DAY
    assert result.approval_id is not None and result.diff is not None

    request = await plane.approvals.get(result.approval_id)
    assert request.status is ApprovalStatus.PENDING
    assert request.summary == "update Lead/L1 (Region: 'emea' -> 'apac')"
    assert request.rationale == "HQ moved to Singapore."
    assert request.approvers == ["role:approver"] and request.required == 1 and request.remaining == 1
    assert request.risk is RiskClass.HIGH
    assert request.requested_by == "user:system"
    assert request.batch_key == "region-moves"
    assert (request.diff_hash, request.record_version) == (result.diff.hash, "1")
    assert request.reasons == ["high-risk actions need a person's approval"]
    assert request.expires_at == fake_clock.now() + DAY
    assert await world.write_count() == 0
    assert (await plane.get(result.action_id)).state is ActionState.AWAITING_APPROVAL


async def test_asking_again_while_waiting_changes_nothing(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    first = await waiting_move(plane, scope)
    again = await waiting_move(plane, scope)

    assert again.approval_id == first.approval_id
    assert len(await plane.approvals.for_action(first.action_id)) == 1
    assert (await stages(plane, first.action_id)).count("approval_requested") == 1
    assert await world.write_count() == 0


async def test_an_approved_change_is_written_once(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)

    request = await plane.approvals.approve(waiting.approval_id, scope=approver(), comment="makes sense")
    assert request.status is ApprovalStatus.APPROVED and request.remaining == 0
    done = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key="move-L1")
    again = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.SUCCEEDED and again.status is ActionStatus.SUCCEEDED
    assert done.action_id == waiting.action_id and done.approval_id == waiting.approval_id
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Region"] == "apac"
    assert await world.write_count() == 1
    assert await stages(plane, waiting.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "approval_requested",
        "approved",
        "reserved",
        "executing",
        "written",
        "verified",
    ]
    approved = next(e for e in await plane.history(waiting.action_id) if e.stage == "approved")
    assert approved.data["approved_by"] == ["dana"]


async def test_a_rejected_change_is_never_written(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)

    await plane.approvals.reject(waiting.approval_id, scope=approver(), comment="wrong region")
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.REJECTED
    assert result.reasons == ["rejected by dana: wrong region"]
    assert await world.write_count() == 0
    with pytest.raises(ApprovalError, match="already rejected"):
        await plane.approvals.approve(waiting.approval_id, scope=approver(user="erin"))


async def test_a_request_nobody_answers_expires(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    waiting = await waiting_move(plane, scope)

    fake_clock.advance(DAY - 1)
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.AWAITING_APPROVAL
    fake_clock.advance(1)
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.EXPIRED
    assert result.reasons == ["nobody decided on the approval request in time"]
    assert await world.write_count() == 0
    with pytest.raises(ApprovalError, match="already expired"):
        await plane.approvals.approve(waiting.approval_id, scope=approver())


# -- who may decide -----------------------------------------------------------------------------------------


async def test_only_an_approver_of_the_same_tenant_may_decide(plane: ActionPlane, scope: Scope) -> None:
    waiting = await waiting_move(plane, scope)

    with pytest.raises(ApprovalError, match="user:sam is not an approver"):
        await plane.approvals.approve(waiting.approval_id, scope=approver("tenant-a", "sam", "sales"))
    with pytest.raises(NotFoundError):
        await plane.approvals.approve(waiting.approval_id, scope=approver("tenant-b"))
    assert await plane.approvals.inbox(approver("tenant-b")) == []
    assert [r.approval_id for r in await plane.approvals.inbox(approver())] == [waiting.approval_id]


async def test_the_requester_cannot_approve_their_own_change(
    make_plane: PlaneFactory, world: SimulatedCrm
) -> None:
    dana = approver()
    strict = await make_plane()
    waiting = await waiting_move(strict, dana)

    with pytest.raises(ApprovalError, match="the requester of a change cannot approve it"):
        await strict.approvals.approve(waiting.approval_id, scope=dana)
    assert await strict.approvals.inbox(dana) == []

    relaxed = await make_plane(settings=PlaneSettings(allow_self_approval=True))
    await relaxed.approvals.approve(waiting.approval_id, scope=dana)
    assert (await relaxed.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_quorum_needs_that_many_different_people(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    policy = RulePolicy()
    policy.require_approval(
        "two-people",
        when=lambda request: request.action == "lead.move_region",
        reason="region moves need two people",
        approvers=["role:approver"],
        required_approvals=2,
    )
    plane = await make_plane(policy=policy)
    waiting = await waiting_move(plane, scope)

    first = await plane.approvals.approve(waiting.approval_id, scope=approver(user="dana"))
    assert first.status is ApprovalStatus.PENDING and first.remaining == 1
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.AWAITING_APPROVAL
    with pytest.raises(ApprovalError, match="dana has already decided"):
        await plane.approvals.approve(waiting.approval_id, scope=approver(user="dana"))
    assert await world.write_count() == 0

    second = await plane.approvals.approve(waiting.approval_id, scope=approver(user="erin"))
    assert second.status is ApprovalStatus.APPROVED
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_delegate_decides_on_behalf_of_the_approver(
    plane: ActionPlane, scope: Scope, fake_clock: FakeClock
) -> None:
    waiting = await waiting_move(plane, scope)
    sam = Scope(tenant_id="tenant-a", principal=Principal(id="sam"))
    await plane.approvals.delegate(
        tenant_id="tenant-a",
        from_identity="role:approver",
        to_identity="user:sam",
        expires_at=fake_clock.now() + 3600,
        by="user:dana",
    )

    request = await plane.approvals.approve(waiting.approval_id, scope=sam)

    vote = request.decisions[0]
    assert (vote.approver, vote.identity, vote.on_behalf_of) == ("sam", "user:sam", "role:approver")
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED


async def test_approvers_come_from_policy_then_the_action_then_the_settings(
    make_plane: PlaneFactory, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.move", connector="crm", object_type="Lead", risk="high", approvers=["role:lead"])
    def move(p: Move) -> Write:
        return Write.update(p.lead_id, {"Region": p.region})

    @registry.action("lead.move_plain", connector="crm", object_type="Lead", risk="high")
    def move_plain(p: Move) -> Write:
        return Write.update(p.lead_id, {"Region": p.region})

    async def approvers_for(plane: ActionPlane, action: str, key: str) -> list[str]:
        result = await plane.propose(action, MOVE, scope=scope, idempotency_key=key)
        assert result.approval_id is not None
        return (await plane.approvals.get(result.approval_id)).approvers

    named_by_policy = await make_plane(registry=registry, policy=default_policy(approvers=["group:ops"]))
    assert await approvers_for(named_by_policy, "lead.move", "a") == ["group:ops"]

    silent_policy = default_policy(approvers=[])
    settings = PlaneSettings(default_approvers=("role:fallback",))
    plane = await make_plane(registry=registry, policy=silent_policy, settings=settings)
    assert await approvers_for(plane, "lead.move", "b") == ["role:lead"]
    assert await approvers_for(plane, "lead.move_plain", "c") == ["role:fallback"]


# -- provenance ---------------------------------------------------------------------------------------------


async def test_untrusted_text_behind_a_medium_risk_change_needs_approval(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    web_form = Provenance.single("crm:Lead/L1#Description", TrustLevel.EXTERNAL)
    params = {"lead_id": "L1", "owner_id": "u1"}

    tainted = await plane.propose(
        "lead.assign_owner", params, scope=scope, idempotency_key="a", provenance=web_form
    )
    assert tainted.status is ActionStatus.AWAITING_APPROVAL
    assert tainted.reasons == ["free text from outside the tenant influenced this change"]
    assert tainted.approval_id is not None
    request = await plane.approvals.get(tainted.approval_id)
    assert request.provenance["has_untrusted_text"] is True
    assert request.provenance["sources"] == ["crm:Lead/L1#Description"]
    assert await world.write_count() == 0

    constrained = await plane.propose(
        "lead.assign_owner", params, scope=scope, idempotency_key="b", provenance=web_form.constrained()
    )
    assert constrained.status is ActionStatus.SUCCEEDED


async def test_untrusted_text_behind_a_low_risk_change_is_allowed(plane: ActionPlane, scope: Scope) -> None:
    web_form = Provenance.single("crm:Lead/L1#Description", TrustLevel.EXTERNAL)
    result = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=scope,
        idempotency_key="k",
        provenance=web_form,
    )
    assert result.status is ActionStatus.SUCCEEDED


async def test_a_suspected_injection_needs_approval_whatever_the_risk(
    plane: ActionPlane, scope: Scope
) -> None:
    flagged = Provenance.single("doc:kb/42", TrustLevel.TENANT_VERIFIED, flags=["injection_suspected"])
    result = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=scope,
        idempotency_key="k",
        provenance=flagged,
    )

    assert result.status is ActionStatus.AWAITING_APPROVAL
    assert result.reasons == ["the data behind this proposal was flagged as a suspected prompt injection"]


# -- the approval is bound to the diff -------------------------------------------------------------------


async def test_an_approval_does_not_carry_over_to_a_record_that_changed(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    again = await plane.resume(waiting.action_id)

    assert again.status is ActionStatus.AWAITING_APPROVAL
    assert again.approval_id is not None and again.approval_id != waiting.approval_id
    assert await world.write_count() == 0
    fresh = await plane.approvals.get(again.approval_id)
    assert fresh.status is ApprovalStatus.PENDING and fresh.record_version == "2"
    record = await plane.get(waiting.action_id)
    assert record.conflicts == 1
    changed = next(e for e in await plane.history(waiting.action_id) if e.stage == "diff_changed")
    assert changed.data["record_version"] == "2"

    await plane.approvals.approve(again.approval_id, scope=approver())
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_change_that_someone_else_already_made_becomes_a_noop(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)
    await world.human_edit("tenant-a", "Lead", "L1", {"Region": "apac"})
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.NOOP
    assert result.reasons == ["the record already has the intended values"]
    assert await world.write_count() == 0


async def test_a_record_that_keeps_changing_ends_in_conflict(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(max_conflicts=1))
    waiting = await waiting_move(plane, scope)

    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    second = await plane.resume(waiting.action_id)
    assert second.status is ActionStatus.AWAITING_APPROVAL and second.approval_id is not None
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})
    await plane.approvals.approve(second.approval_id, scope=approver())
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.CONFLICT
    assert result.reasons == ["the record changed 2 times while this action was in flight"]
    assert await world.write_count() == 0


async def test_binding_to_fields_lets_an_approval_survive_unrelated_changes(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(approval_binding="fields"))
    waiting = await waiting_move(plane, scope)
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.SUCCEEDED
    assert result.approval_id == waiting.approval_id
    assert result.diff is not None and result.diff.record_version == "2"
    assert "rebased" in await stages(plane, waiting.action_id)
    assert (await plane.get(waiting.action_id)).conflicts == 0
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and (lead.fields["Region"], lead.fields["Rating"]) == ("apac", "hot")


async def test_binding_to_fields_still_voids_an_approval_when_the_approved_field_changed(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(approval_binding="fields"))
    waiting = await waiting_move(plane, scope)
    await world.human_edit("tenant-a", "Lead", "L1", {"Region": "amer"})
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    again = await plane.resume(waiting.action_id)

    assert again.status is ActionStatus.AWAITING_APPROVAL and again.approval_id != waiting.approval_id
    assert again.diff is not None and again.diff.before_values() == {"Region": "amer"}
    assert await world.write_count() == 0


async def test_binding_to_fields_asks_policy_again_about_the_record_as_it_is_now(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    policy = default_policy()
    policy.deny(
        "do-not-contact",
        when=lambda request: request.record.get("DoNotContact") is True,
        reason="leads marked do-not-contact are frozen",
    )
    plane = await make_plane(policy=policy, settings=PlaneSettings(approval_binding="fields"))
    waiting = await waiting_move(plane, scope)
    await world.human_edit("tenant-a", "Lead", "L1", {"DoNotContact": True})
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.DENIED
    assert result.reasons == ["leads marked do-not-contact are frozen"]
    assert await world.write_count() == 0


async def test_binding_to_fields_asks_for_approval_when_policy_became_stricter(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    class ReadTwice(SimulatedCrm):
        """Without conditional writes the plane looks at the record again right before it writes."""

    policy = RulePolicy()
    policy.require_approval(
        "hot-leads",
        when=lambda request: request.record.get("Rating") == "hot",
        reason="changes to hot leads need a person",
        approvers=["role:approver"],
    )
    crm = ReadTwice(world.db, clock=world.clock)
    edited = False
    original_read = crm.read

    async def read_then_edit(*args: Any, **kwargs: Any) -> Any:
        nonlocal edited
        record = await original_read(*args, **kwargs)
        if not edited:
            edited = True
            await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})
        return record

    crm.read = read_then_edit  # type: ignore[method-assign]
    crm.capabilities = crm.capabilities.model_copy(update={"conditional_writes": False})
    plane = await make_plane(
        connectors={"crm": crm}, policy=policy, settings=PlaneSettings(approval_binding="fields")
    )

    result = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.AWAITING_APPROVAL
    assert result.reasons == ["changes to hot leads need a person"]
    assert await world.write_count() == 0


@pytest.mark.parametrize(
    ("for_hot_leads", "stands"),
    [
        ({"approvers": ["role:approver"]}, True),
        ({"approvers": ["user:dana", "role:finance"]}, True),
        ({"approvers": ["role:finance"]}, False),
        ({"approvers": ["role:approver"], "required_approvals": 2}, False),
    ],
    ids=["same-people", "named-otherwise", "other-people", "more-people"],
)
async def test_binding_to_fields_asks_again_when_policy_wants_other_or_more_approvals(
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    for_hot_leads: dict[str, Any],
    stands: bool,
) -> None:
    policy = RulePolicy()
    policy.require_approval(
        "moves", when=lambda r: r.record.get("Rating") != "hot", reason="a move", approvers=["role:approver"]
    )
    policy.require_approval(
        "hot-moves", when=lambda r: r.record.get("Rating") == "hot", reason="a hot lead", **for_hot_leads
    )
    plane = await make_plane(policy=policy, settings=PlaneSettings(approval_binding="fields"))
    waiting = await waiting_move(plane, scope)
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})

    result = await plane.resume(waiting.action_id)

    if stands:
        assert result.status is ActionStatus.SUCCEEDED and result.approval_id == waiting.approval_id
        return
    assert result.status is ActionStatus.AWAITING_APPROVAL and result.approval_id != waiting.approval_id
    assert result.reasons == ["a hot lead"] and await world.write_count() == 0
    for person in ("erin", "finn"):
        inbox = await plane.approvals.inbox(approver("tenant-a", person, "approver", "finance"))
        for request in inbox:
            await plane.approvals.approve(
                request.approval_id, scope=approver("tenant-a", person, "approver", "finance")
            )
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED


# -- timeouts and escalation ----------------------------------------------------------------------------------


async def test_an_unanswered_request_escalates_once_and_then_expires(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    registry = ActionRegistry()

    @registry.action(
        "lead.move",
        connector="crm",
        object_type="Lead",
        risk="high",
        approvers=["role:lead"],
        approval_timeout=3600,
        on_timeout="escalate",
        escalate_to=["role:manager"],
    )
    def move(p: Move) -> Write:
        return Write.update(p.lead_id, {"Region": p.region})

    plane = await make_plane(registry=registry, policy=default_policy(approvers=[]))
    manager = approver("tenant-a", "mona", "manager")
    waiting = await plane.propose("lead.move", MOVE, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None and waiting.retry_after == fake_clock.now() + 3600
    with pytest.raises(ApprovalError, match="not an approver"):
        await plane.approvals.approve(waiting.approval_id, scope=manager)

    fake_clock.advance(3601)
    report = await plane.tick()

    assert report["approvals_changed"] == 1
    request = await plane.approvals.get(waiting.approval_id)
    assert request.status is ApprovalStatus.PENDING and request.escalated
    assert request.approvers == ["role:lead", "role:manager"]
    assert request.expires_at == fake_clock.now() + 3600
    still = await plane.resume(waiting.action_id)
    assert still.status is ActionStatus.AWAITING_APPROVAL and still.retry_after == request.expires_at

    fake_clock.advance(3601)
    report = await plane.tick()

    assert report == {
        "approvals_changed": 1,
        "runs_woken": 0,
        "actions_resumed": 1,
        "writes_settled": 0,
        "actions_cancelled": 0,
    }
    assert (await plane.get(waiting.action_id)).state is ActionState.EXPIRED
    assert await world.write_count() == 0


async def test_the_person_a_request_escalated_to_can_approve_it(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    registry = ActionRegistry()

    @registry.action(
        "lead.move",
        connector="crm",
        object_type="Lead",
        risk="high",
        approval_timeout=600,
        on_timeout="escalate",
        escalate_to=["user:mona"],
    )
    def move(p: Move) -> Write:
        return Write.update(p.lead_id, {"Region": p.region})

    plane = await make_plane(registry=registry)
    waiting = await plane.propose("lead.move", MOVE, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    fake_clock.advance(601)
    await plane.tick()

    await plane.approvals.approve(waiting.approval_id, scope=approver("tenant-a", "mona", "manager"))
    report = await plane.tick()

    assert report["actions_resumed"] == 1
    assert (await plane.get(waiting.action_id)).state is ActionState.SUCCEEDED
    assert await world.write_count() == 1


# -- batches --------------------------------------------------------------------------------------------------


async def test_similar_requests_can_be_decided_together(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    first = await waiting_move(plane, scope, key="a")
    second = await plane.propose(
        "lead.move_region", {"lead_id": "L2", "region": "emea"}, scope=scope, idempotency_key="b"
    )
    other = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=scope,
        idempotency_key="c",
        provenance=Provenance.single("doc:1", TrustLevel.EXTERNAL, flags=["injection_suspected"]),
    )
    assert other.status is ActionStatus.AWAITING_APPROVAL

    inbox = await plane.approvals.inbox(approver(), batch_key="region-moves")
    assert {request.action_id for request in inbox} == {first.action_id, second.action_id}
    decided = await plane.approvals.decide_batch("region-moves", scope=approver(), approve=True)
    report = await plane.tick()

    assert len(decided) == 2 and report["actions_resumed"] == 2
    assert (await plane.get(first.action_id)).state is ActionState.SUCCEEDED
    assert (await plane.get(second.action_id)).state is ActionState.SUCCEEDED
    assert (await plane.get(other.action_id)).state is ActionState.AWAITING_APPROVAL
    assert await world.write_count() == 2


# -- waking the run ---------------------------------------------------------------------------------------------


async def test_a_decision_wakes_the_run_that_is_waiting_for_it(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, signaller: Any
) -> None:
    plane.connect(signaller)
    proposal = ActionProposal(action="lead.move_region", params=MOVE)
    origin = ActionOrigin(run_id="run-1", workflow="routing")
    waiting = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert waiting.approval_id is not None and signaller.signals == []

    await plane.approvals.approve(waiting.approval_id, scope=approver())

    assert signaller.signals == [
        (
            "run-1",
            "approval:act_1",
            {"approval_id": waiting.approval_id, "status": "approved"},
            f"{waiting.approval_id}:approved",
        )
    ]
    assert await world.write_count() == 0  # the run writes when it resubmits, not the approver
    done = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert done.status is ActionStatus.SUCCEEDED


async def test_a_decision_that_can_wake_nobody_says_so(
    plane: ActionPlane, scope: Scope, caplog: pytest.LogCaptureFixture
) -> None:
    """Without ``plane.connect(runtime)`` the run went on waiting, and nothing said why."""
    proposal = ActionProposal(action="lead.move_region", params=MOVE)
    waiting = await plane.submit(
        proposal, scope=scope, action_id="act_1", origin=ActionOrigin(run_id="run-1")
    )
    assert waiting.approval_id is not None

    await plane.approvals.approve(waiting.approval_id, scope=approver())

    [record] = [record for record in caplog.records if record.levelname == "WARNING"]
    assert "run run-1 is not woken" in record.getMessage()
    assert "plane.connect(runtime)" in record.getMessage()


@pytest.mark.parametrize("outcome", ["rejected", "expired"])
async def test_a_rejection_or_an_expiry_also_wakes_the_run(
    plane: ActionPlane, scope: Scope, signaller: Any, fake_clock: FakeClock, outcome: str
) -> None:
    plane.connect(signaller)
    proposal = ActionProposal(action="lead.move_region", params=MOVE)
    origin = ActionOrigin(run_id="run-1")
    waiting = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert waiting.approval_id is not None

    if outcome == "rejected":
        await plane.approvals.reject(waiting.approval_id, scope=approver())
    else:
        fake_clock.advance(DAY + 1)
        await plane.tick()

    assert [(s[0], s[1], s[2]["status"]) for s in signaller.signals] == [("run-1", "approval:act_1", outcome)]
    result = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert result.status.value == outcome


async def test_a_lost_wake_up_is_sent_again_by_the_sweeper(
    plane: ActionPlane, scope: Scope, signaller: Any, fake_clock: FakeClock
) -> None:
    plane.connect(signaller)
    proposal = ActionProposal(action="lead.move_region", params=MOVE)
    origin = ActionOrigin(run_id="run-1")
    waiting = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert waiting.approval_id is not None

    signaller.fail = True  # the runtime cannot be reached when the approver decides
    request = await plane.approvals.approve(waiting.approval_id, scope=approver())
    assert request.status is ApprovalStatus.APPROVED and signaller.signals == []

    assert (await plane.tick())["runs_woken"] == 0  # still unreachable, and the sweep carries on
    signaller.fail = False
    assert (await plane.tick())["runs_woken"] == 1
    assert (await plane.tick())["runs_woken"] == 0  # once a minute is enough
    fake_clock.advance(60)
    assert (await plane.tick())["runs_woken"] == 1
    assert len(signaller.signals) == 2

    done = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    assert done.status is ActionStatus.SUCCEEDED
    fake_clock.advance(60)
    assert (await plane.tick())["runs_woken"] == 0


async def test_an_action_outside_a_run_is_continued_by_the_sweeper(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)
    assert (await plane.tick())["actions_resumed"] == 0

    await plane.approvals.approve(waiting.approval_id, scope=approver())
    report = await plane.tick()

    assert report["actions_resumed"] == 1
    assert (await plane.get(waiting.action_id)).state is ActionState.SUCCEEDED
    assert await world.write_count() == 1
    assert (await plane.tick())["actions_resumed"] == 0


# -- requests that are closed from outside ---------------------------------------------------------------------


async def test_a_voided_request_is_replaced_by_a_new_one(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)
    await plane.approvals.void(waiting.approval_id, "raised by mistake")
    with pytest.raises(ApprovalError, match="already void"):
        await plane.approvals.approve(waiting.approval_id, scope=approver())

    again = await plane.resume(waiting.action_id)

    assert again.status is ActionStatus.AWAITING_APPROVAL
    assert again.approval_id is not None and again.approval_id != waiting.approval_id
    statuses = [request.status for request in await plane.approvals.for_action(waiting.action_id)]
    assert statuses == [ApprovalStatus.VOID, ApprovalStatus.PENDING]
    await plane.approvals.approve(again.approval_id, scope=approver())
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_kill_switch_engaged_while_waiting_blocks_the_approved_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await waiting_move(plane, scope)
    await plane.controls.engage("connector:crm", reason="incident 42", by="user:oncall")
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == ["kill switch connector:crm is engaged: incident 42"]
    assert await world.write_count() == 0
