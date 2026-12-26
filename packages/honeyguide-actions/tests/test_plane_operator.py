"""What an operator can do: undo a change, settle an unknown outcome, and keep the plane tidy."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import BaseModel

import honeyguide.actions.plane as plane_module
from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, SimulatedCrm, Write
from honeyguide.actions.testing import approver
from honeyguide.core import ActionOrigin, ActionProposal, ActionStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError, NotFoundError, ValidationFailedError
from honeyguide.core.testing import SimulatedCrash, crash_at

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

HOT = {"lead_id": "L1", "rating": "hot"}
MOVE = {"lead_id": "L1", "region": "apac"}
OLGA = approver("tenant-a", "olga", "ops")


class Rating(BaseModel):
    lead_id: str
    rating: str


# -- compensation -----------------------------------------------------------------------------------------


async def test_a_succeeded_change_is_undone_by_a_new_governed_action(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    done = await plane.propose(
        "lead.assign_owner", {"lead_id": "L1", "owner_id": "u1"}, scope=scope, idempotency_key="k"
    )

    undo = await plane.compensate(done.action_id, scope=OLGA, reason="Assigned to the wrong team.")

    assert undo.status is ActionStatus.SUCCEEDED and undo.action_id != done.action_id
    assert undo.diff is not None and undo.diff.describe() == "update Lead/L1 (OwnerId: 'u1' -> None)"
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["OwnerId"] is None
    compensation = await plane.get(undo.action_id)
    assert compensation.compensates == done.action_id
    assert compensation.proposal.rationale == f"Compensates {done.action_id}. Assigned to the wrong team."
    assert compensation.proposal.proposed_by == "user:olga" and compensation.principal.id == "olga"
    original = await plane.get(done.action_id)
    assert original.state is ActionState.SUCCEEDED and original.compensated_by == undo.action_id
    assert [event.stage for event in await plane.history(done.action_id)][-1] == "compensated"
    assert await world.write_count("tenant-a", "Lead", "L1") == 2


async def test_compensating_twice_does_not_undo_twice(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    done = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    first = await plane.compensate(done.action_id, scope=OLGA)
    second = await plane.compensate(done.action_id, scope=OLGA)

    assert second.action_id == first.action_id and second.status is ActionStatus.SUCCEEDED
    assert len(await plane.ledger.compensations(done.action_id)) == 1
    assert await world.write_count("tenant-a", "Lead", "L1") == 2


async def test_only_fields_that_still_hold_the_written_value_are_reverted(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    done = await plane.propose(
        "lead.qualify",
        {"lead_id": "L1", "status": "qualified", "score": 80, "reason": "fit"},
        scope=scope,
        idempotency_key="k",
    )
    await world.human_edit("tenant-a", "Lead", "L1", {"Score": 95})

    undo = await plane.compensate(done.action_id, scope=OLGA)

    assert undo.status is ActionStatus.SUCCEEDED
    assert undo.diff is not None and undo.diff.after_values() == {"Status": "new", "RoutingReason": None}
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None
    assert (lead.fields["Status"], lead.fields["Score"], lead.fields.get("RoutingReason")) == (
        "new",
        95,
        None,
    )
    rationale = (await plane.get(undo.action_id)).proposal.rationale
    assert rationale.endswith("not reverted, changed by someone else since: Score")


async def test_nothing_is_written_when_there_is_nothing_left_to_revert(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    done = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "cold"})

    undo = await plane.compensate(done.action_id, scope=OLGA)
    again = await plane.compensate(done.action_id, scope=OLGA)

    assert undo.status is ActionStatus.NOOP
    assert undo.reasons == ["nothing to revert: the record already holds the previous values"]
    assert again.action_id == undo.action_id
    assert len(await plane.ledger.compensations(done.action_id)) == 1
    assert await world.write_count("tenant-a", "Lead", "L1") == 1
    assert (await plane.get(done.action_id)).compensated_by is None


async def test_a_change_that_someone_else_has_overwritten_is_left_alone(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    done = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})

    undo = await plane.compensate(done.action_id, scope=OLGA)

    assert undo.status is ActionStatus.INVALID
    assert undo.reasons == ["not reverted, changed by someone else since: Rating"]
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Rating"] == "warm"


async def test_a_compensation_is_governed_like_any_other_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    done = await plane.resume(waiting.action_id)
    assert done.status is ActionStatus.SUCCEEDED

    undo = await plane.compensate(done.action_id, scope=OLGA, reason="Wrong region.")
    same = await plane.compensate(done.action_id, scope=OLGA)

    assert undo.status is ActionStatus.AWAITING_APPROVAL  # undoing a high-risk change is high-risk too
    assert same.action_id == undo.action_id and same.approval_id == undo.approval_id
    assert undo.approval_id is not None
    request = await plane.approvals.get(undo.approval_id)
    assert request.requested_by == "user:olga"
    assert request.summary == "update Lead/L1 (Region: 'apac' -> 'emea')"
    assert request.rationale == f"Compensates {done.action_id}. Wrong region."
    assert await world.write_count("tenant-a", "Lead", "L1") == 1

    await plane.approvals.approve(undo.approval_id, scope=approver())
    report = await plane.tick()

    assert report["actions_resumed"] == 1
    assert (await plane.get(undo.action_id)).state is ActionState.SUCCEEDED
    assert (await plane.get(done.action_id)).compensated_by == undo.action_id
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Region"] == "emea"


async def test_a_compensation_that_ended_without_writing_can_be_started_again(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    done = await plane.resume(waiting.action_id)

    first = await plane.compensate(done.action_id, scope=OLGA)
    assert first.approval_id is not None
    await plane.approvals.reject(first.approval_id, scope=approver(), comment="not yet")
    rejected = await plane.compensate(done.action_id, scope=OLGA)
    second = await plane.compensate(done.action_id, scope=OLGA)

    assert rejected.action_id == first.action_id and rejected.status is ActionStatus.REJECTED
    assert second.action_id != first.action_id and second.status is ActionStatus.AWAITING_APPROVAL
    assert second.approval_id is not None
    await plane.approvals.approve(second.approval_id, scope=approver())
    assert (await plane.compensate(done.action_id, scope=OLGA)).status is ActionStatus.SUCCEEDED
    assert (await plane.get(done.action_id)).compensated_by == second.action_id
    assert await world.write_count("tenant-a", "Lead", "L1") == 2


async def test_what_cannot_be_compensated_says_so(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.rate_for_good", connector="crm", object_type="Lead", reversible=False)
    def rate_for_good(p: Rating) -> Write:
        return Write.update(p.lead_id, {"Rating": p.rating})

    plane = await make_plane(registry=registry)
    final = await plane.propose("lead.rate_for_good", HOT, scope=scope, idempotency_key="a")
    with pytest.raises(ValidationFailedError, match="declared as not reversible"):
        await plane.compensate(final.action_id, scope=OLGA)

    plane = await make_plane()
    denied = await plane.propose("lead.purge", {"lead_id": "L1"}, scope=scope, idempotency_key="b")
    with pytest.raises(ValidationFailedError, match="only a succeeded action can be compensated"):
        await plane.compensate(denied.action_id, scope=OLGA)

    task = {"subject": "Call Acme", "owner_id": "u1", "who_id": "L1"}
    created = await plane.propose("task.create", task, scope=scope, idempotency_key="c")
    with pytest.raises(ValidationFailedError, match="a created record is not deleted"):
        await plane.compensate(created.action_id, scope=OLGA)

    rated = await plane.propose(
        "lead.set_rating", {"lead_id": "L2", "rating": "hot"}, scope=scope, idempotency_key="d"
    )
    with pytest.raises(NotFoundError):
        await plane.compensate(rated.action_id, scope=approver("tenant-b"))
    assert await world.write_count("tenant-a", "Lead", "L2") == 1


# -- outcomes a person has to settle ------------------------------------------------------------------------


async def test_a_person_records_what_they_found_for_an_action_that_needs_a_human(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("partial_failure", operation="update", fields=["Status"])
    stuck = await plane.propose(
        "lead.qualify",
        {"lead_id": "L1", "status": "qualified", "score": 80, "reason": "fit"},
        scope=scope,
        idempotency_key="k",
    )
    assert stuck.status is ActionStatus.NEEDS_HUMAN

    record = await plane.resolve(stuck.action_id, scope=OLGA, applied=True, note="Set the score by hand.")

    assert record.state is ActionState.NEEDS_HUMAN  # the outcome stays on record as it happened
    assert record.resolution == {
        "applied": True,
        "by": "user:olga",
        "note": "Set the score by hand.",
        "at": fake_clock.now(),
    }
    events = await plane.history(stuck.action_id)
    assert events[-1].stage == "resolved" and events[-1].data["by"] == "user:olga"
    needing = await plane.list_actions(scope=scope, state=ActionState.NEEDS_HUMAN)
    assert [r.action_id for r in needing] == [stuck.action_id]


async def test_only_an_action_that_needs_a_human_can_be_resolved(plane: ActionPlane, scope: Scope) -> None:
    done = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    with pytest.raises(ValidationFailedError, match="only an action that needs a human can be resolved"):
        await plane.resolve(done.action_id, scope=OLGA, applied=True)
    with pytest.raises(NotFoundError):
        await plane.resolve(done.action_id, scope=approver("tenant-b"), applied=True)


# -- housekeeping -------------------------------------------------------------------------------------------


async def test_the_sweeper_retries_actions_that_no_run_is_driving(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("transient_error", operation="update")
    failed = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    assert failed.status is ActionStatus.PENDING_RETRY

    assert (await plane.tick())["actions_resumed"] == 0  # not before the pause is over
    fake_clock.advance(2)
    report = await plane.tick()

    assert report == {
        "approvals_changed": 0,
        "runs_woken": 0,
        "actions_resumed": 1,
        "writes_settled": 0,
        "actions_cancelled": 0,
    }
    assert (await plane.get(failed.action_id)).state is ActionState.SUCCEEDED
    assert await world.write_count() == 1
    assert (await plane.tick())["actions_resumed"] == 0


async def test_the_sweeper_finishes_what_a_dead_worker_left_behind(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crash_at("actions.after_write")
    with pytest.raises(SimulatedCrash):
        await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    (left,) = await plane.list_actions(scope=scope)

    assert (await plane.tick())["actions_resumed"] == 0  # the worker's claim is still running
    fake_clock.advance(31)
    report = await plane.tick()

    assert report["actions_resumed"] == 1
    assert (await plane.get(left.action_id)).state is ActionState.SUCCEEDED
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1


async def run_action_that_dies(
    plane: ActionPlane, scope: Scope, point: str
) -> tuple[ActionProposal, ActionOrigin]:
    proposal = ActionProposal(action="lead.set_rating", params=HOT)
    origin = ActionOrigin(run_id="run-1", workflow="routing")
    crash_at(point)
    with pytest.raises(SimulatedCrash):
        await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)
    return proposal, origin


async def test_a_write_left_in_flight_by_a_dead_run_is_settled_by_the_sweeper(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await run_action_that_dies(plane, scope, "actions.after_write")

    fake_clock.advance(60)
    early = await plane.tick()
    assert early["writes_settled"] == 0  # a run gets time to come back and finish its own action
    assert (await plane.get("act_1")).state is ActionState.EXECUTING

    fake_clock.advance(300)
    report = await plane.tick()

    assert report == {
        "approvals_changed": 0,
        "runs_woken": 0,
        "actions_resumed": 0,
        "writes_settled": 1,
        "actions_cancelled": 0,
    }
    record = await plane.get("act_1")
    assert record.state is ActionState.SUCCEEDED and record.receipt is not None
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    assert (await plane.tick())["writes_settled"] == 0


async def test_the_sweeper_finds_out_what_happened_but_never_writes_for_a_run(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    proposal, origin = await run_action_that_dies(plane, scope, "actions.before_write")

    fake_clock.advance(400)
    report = await plane.tick()

    assert report["writes_settled"] == 1
    record = await plane.get("act_1")
    assert record.state is ActionState.READY  # known not to be written, and left for the run
    assert await world.write_count() == 0
    assert (await plane.tick())["writes_settled"] == 0

    done = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin)  # the run is back
    assert done.status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_one_action_that_cannot_be_continued_does_not_stop_the_sweep(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    registry = ActionRegistry()
    calls = 0

    @registry.action("lead.flaky", connector="crm", object_type="Lead", risk="high")
    def flaky(p: Rating) -> Any:
        nonlocal calls
        calls += 1
        return Write.update(p.lead_id, {"Rating": p.rating}) if calls == 1 else None

    @registry.action("lead.rate", connector="crm", object_type="Lead", risk="high")
    def rate(p: Rating) -> Write:
        return Write.update(p.lead_id, {"Rating": p.rating})

    plane = await make_plane(registry=registry)
    broken = await plane.propose("lead.flaky", HOT, scope=scope, idempotency_key="a")
    fine = await plane.propose(
        "lead.rate", {"lead_id": "L2", "rating": "hot"}, scope=scope, idempotency_key="b"
    )
    assert broken.approval_id is not None and fine.approval_id is not None
    await plane.approvals.approve(broken.approval_id, scope=approver())
    await plane.approvals.approve(fine.approval_id, scope=approver())

    report = await plane.tick()

    assert report["actions_resumed"] == 1
    assert (await plane.get(fine.action_id)).state is ActionState.SUCCEEDED
    assert (await plane.get(broken.action_id)).state is not ActionState.SUCCEEDED
    assert await world.write_count() == 1


async def test_the_sweeper_goes_on_with_a_proposal_whose_record_could_not_be_read(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    for _ in range(3):
        await world.inject("transient_error", operation="read")
    held_up = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    assert held_up.status is ActionStatus.PENDING_RETRY
    assert (await plane.get(held_up.action_id)).state is ActionState.PROPOSED

    assert (await plane.tick())["actions_resumed"] == 0  # the call that proposed it may still be at it
    fake_clock.advance(31)
    assert (await plane.tick())["actions_resumed"] == 1

    assert (await plane.get(held_up.action_id)).state is ActionState.SUCCEEDED
    assert await world.write_count() == 1


async def test_an_action_that_only_raises_errors_is_given_up(
    make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.broken", connector="crm", object_type="Lead")
    def broken(p: Rating) -> Any:
        """Forgets to return its write."""

    plane = await make_plane(registry=registry)
    with pytest.raises(ConfigurationError, match="must return Write"):
        await plane.propose("lead.broken", HOT, scope=scope, idempotency_key="k")
    (left,) = await plane.list_actions(scope=scope)

    fake_clock.advance(60)
    assert (await plane.tick())["actions_resumed"] == 0
    assert (await plane.get(left.action_id)).state is ActionState.PROPOSED
    fake_clock.advance(900)
    await plane.tick()

    record = await plane.get(left.action_id)
    assert record.state is ActionState.FAILED
    assert record.reasons[0].startswith(
        "gave up after waiting 960s: ConfigurationError: action 'lead.broken'"
    )


async def test_actions_of_another_application_do_not_hide_the_ones_of_this_one(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock, db: Database
) -> None:
    for number in range(205):
        await plane.ledger.create(
            action_id=f"act_other_{number}",
            scope=scope,
            proposal=ActionProposal(action="other.sync", params={}),
            origin=ActionOrigin(),
        )
    await db.execute("UPDATE hg_actions SET state = 'ready'")
    fake_clock.advance(1)
    await world.inject("transient_error", operation="update")
    mine = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    assert mine.status is ActionStatus.PENDING_RETRY

    fake_clock.advance(5)

    assert (await plane.tick())["actions_resumed"] == 1
    assert (await plane.get(mine.action_id)).state is ActionState.SUCCEEDED


async def test_actions_that_cannot_go_on_do_not_hide_the_ones_behind_them(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plane_module, "_SCAN_PAGE", 2)
    waiting = []
    for key in ("a", "b", "c"):
        result = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key=key)
        assert result.approval_id is not None
        waiting.append(result)
        fake_clock.advance(1)
    for result in waiting:
        await plane.approvals.approve(result.approval_id or "", scope=approver())
    resume = plane.resume

    async def run_is_busy(action_id: str, **options: Any) -> bool:
        return False if action_id != waiting[2].action_id else bool(await resume(action_id))

    monkeypatch.setattr(plane, "_resume_quietly", run_is_busy)

    assert (await plane.tick())["actions_resumed"] == 0  # the oldest two, which do not get anywhere
    assert (await plane.tick())["actions_resumed"] == 1  # then the third
    assert (await plane.get(waiting[2].action_id)).state is ActionState.SUCCEEDED


async def test_a_slow_target_does_not_hold_up_the_rest_of_the_housekeeping(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = []
    for lead in ("L1", "L2", "L3"):
        result = await plane.propose(
            "lead.move_region", {"lead_id": lead, "region": "apac"}, scope=scope, idempotency_key=lead
        )
        assert result.approval_id is not None, result.reasons
        waiting.append(result.action_id)
        await plane.approvals.approve(result.approval_id, scope=approver())
        fake_clock.advance(1)
    read = world.read

    async def slow_read(*args: Any, **options: Any) -> Any:
        fake_clock.advance(9)
        return await read(*args, **options)

    monkeypatch.setattr(world, "read", slow_read)

    # Two reads for each action: 18 seconds. A round stops after 30 seconds, and the next one goes on.
    assert (await plane.tick())["actions_resumed"] == 2
    assert (await plane.get(waiting[2])).state is ActionState.AWAITING_APPROVAL
    assert (await plane.tick())["actions_resumed"] == 1
    assert {(await plane.get(action_id)).state for action_id in waiting} == {ActionState.SUCCEEDED}


async def test_the_sweeper_can_run_in_the_background(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    waiting = await plane.propose("lead.move_region", MOVE, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    sweeper = asyncio.create_task(plane.sweep_forever(interval=5))
    try:
        await plane.approvals.approve(waiting.approval_id, scope=approver())
        for _ in range(400):
            if (await plane.get(waiting.action_id)).state is ActionState.SUCCEEDED:
                break
            await asyncio.sleep(0.005)
    finally:
        sweeper.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweeper

    assert (await plane.get(waiting.action_id)).state is ActionState.SUCCEEDED
    assert await world.write_count() == 1
