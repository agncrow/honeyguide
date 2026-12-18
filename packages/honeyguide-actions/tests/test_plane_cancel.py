"""Actions whose run has ended: set aside without a write, and reopened if the run is retried."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

import honeyguide.actions.plane as plane_module
from honeyguide.actions import (
    ActionPlane,
    ActionState,
    ApprovalStatus,
    BlastRadius,
    PlaneSettings,
    SimulatedCrm,
)
from honeyguide.actions.testing import approver
from honeyguide.core import ActionOrigin, ActionProposal, ActionResult, ActionStatus, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.testing import SimulatedCrash, crash_at

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

MOVE = ActionProposal(action="lead.move_region", params={"lead_id": "L1", "region": "apac"})
HOT = ActionProposal(action="lead.set_rating", params={"lead_id": "L1", "rating": "hot"})
ORPHAN = 301.0


def run(run_id: str = "run-1") -> ActionOrigin:
    return ActionOrigin(run_id=run_id, workflow="routing")


async def stages(plane: ActionPlane, action_id: str) -> list[str]:
    return [event.stage for event in await plane.history(action_id)]


@pytest.fixture
async def waiting(plane: ActionPlane, scope: Scope, signaller: Any) -> ActionResult:
    """A high-risk change of run-1 that waits for approval, on a plane connected to the runtime."""
    plane.connect(signaller)
    result = await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())
    assert result.status is ActionStatus.AWAITING_APPROVAL and result.approval_id is not None
    return result


async def test_an_action_that_waits_for_a_run_that_ended_is_cancelled(
    plane: ActionPlane,
    world: SimulatedCrm,
    signaller: Any,
    waiting: ActionResult,
    fake_clock: FakeClock,
) -> None:
    signaller.ended["run-1"] = RunStatus.CANCELLED
    fake_clock.advance(60)
    assert (await plane.tick())["actions_cancelled"] == 0  # not yet: a run may be retried right away

    fake_clock.advance(ORPHAN)
    report = await plane.tick()

    assert report == {
        "approvals_changed": 0,
        "runs_woken": 0,
        "actions_resumed": 0,
        "writes_settled": 0,
        "actions_cancelled": 1,
    }
    record = await plane.get("act_1")
    assert record.state is ActionState.CANCELLED and record.terminal
    assert record.completed_at == fake_clock.now()
    result = record.result()
    assert result.status is ActionStatus.CANCELLED and result.terminal and not result.ok
    assert result.reasons == ["the run that proposed this action ended (cancelled); nothing was written"]
    assert (await stages(plane, "act_1"))[-1] == "cancelled"
    # Nobody is asked to decide on a change that will not happen.
    assert waiting.approval_id is not None
    assert (await plane.approvals.get(waiting.approval_id)).status is ApprovalStatus.VOID
    assert await plane.approvals.inbox(approver()) == []
    assert await world.write_count() == 0
    assert (await plane.tick())["actions_cancelled"] == 0


async def test_a_run_that_can_still_continue_keeps_its_actions(
    plane: ActionPlane, signaller: Any, waiting: ActionResult, fake_clock: FakeClock
) -> None:
    fake_clock.advance(3600)

    report = await plane.tick()

    assert report["actions_cancelled"] == 0 and signaller.lookups == ["run-1"]
    assert (await plane.get("act_1")).state is ActionState.AWAITING_APPROVAL
    assert len(await plane.approvals.inbox(approver())) == 1


async def test_a_run_that_no_longer_exists_counts_as_ended(
    plane: ActionPlane, signaller: Any, waiting: ActionResult, fake_clock: FakeClock
) -> None:
    signaller.deleted.add("run-1")
    fake_clock.advance(ORPHAN)

    assert (await plane.tick())["actions_cancelled"] == 1
    assert (await plane.get("act_1")).reasons == [
        "the run that proposed this action no longer exists; nothing was written"
    ]


async def test_nothing_is_cancelled_while_the_runtime_cannot_be_asked(
    plane: ActionPlane, signaller: Any, waiting: ActionResult, fake_clock: FakeClock
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    signaller.fail = True
    fake_clock.advance(ORPHAN)

    assert (await plane.tick())["actions_cancelled"] == 0
    assert (await plane.get("act_1")).state is ActionState.AWAITING_APPROVAL

    signaller.fail = False
    assert (await plane.tick())["actions_cancelled"] == 1


async def test_without_a_connected_runtime_nothing_is_cancelled(
    plane: ActionPlane, scope: Scope, fake_clock: FakeClock
) -> None:
    await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())
    fake_clock.advance(3600)

    assert (await plane.tick())["actions_cancelled"] == 0
    assert (await plane.get("act_1")).state is ActionState.AWAITING_APPROVAL


async def test_an_action_outside_a_run_is_never_cancelled(
    plane: ActionPlane, scope: Scope, signaller: Any, fake_clock: FakeClock
) -> None:
    plane.connect(signaller)
    waiting = await plane.propose(
        "lead.move_region", MOVE.params, scope=scope, idempotency_key="move-L1", workflow="routing"
    )
    fake_clock.advance(3600)

    assert (await plane.tick())["actions_cancelled"] == 0
    assert signaller.lookups == []
    assert (await plane.get(waiting.action_id)).state is ActionState.AWAITING_APPROVAL


@pytest.mark.parametrize("decision", ["rejected", "expired"])
async def test_a_no_the_run_never_came_back_for_stays_a_no(
    plane: ActionPlane, signaller: Any, waiting: ActionResult, fake_clock: FakeClock, decision: str
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    assert waiting.approval_id is not None
    if decision == "rejected":
        await plane.approvals.reject(waiting.approval_id, scope=approver(), comment="wrong region")
        fake_clock.advance(ORPHAN)
    else:
        fake_clock.advance(86_401)

    report = await plane.tick()

    assert report["actions_cancelled"] == 0
    record = await plane.get("act_1")
    assert record.state.value == decision
    assert signaller.signals == []  # the run has ended: there is nobody to wake


async def test_a_yes_for_a_run_that_ended_writes_nothing(
    plane: ActionPlane,
    world: SimulatedCrm,
    signaller: Any,
    waiting: ActionResult,
    fake_clock: FakeClock,
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    fake_clock.advance(ORPHAN)

    report = await plane.tick()

    assert report["actions_cancelled"] == 1 and report["actions_resumed"] == 0
    assert (await plane.get("act_1")).state is ActionState.CANCELLED
    assert (await plane.approvals.get(waiting.approval_id)).status is ApprovalStatus.APPROVED
    assert await world.write_count() == 0
    assert (await plane.resume("act_1")).status is ActionStatus.CANCELLED  # only its run can bring it back


async def test_a_retried_run_reopens_its_action_and_an_approval_of_the_same_diff_stands(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    signaller: Any,
    waiting: ActionResult,
    fake_clock: FakeClock,
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    fake_clock.advance(ORPHAN)
    await plane.tick()

    signaller.ended.clear()  # an operator retried the run, and its node proposes again
    done = await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())

    assert done.status is ActionStatus.SUCCEEDED and done.approval_id == waiting.approval_id
    record = await plane.get("act_1")
    assert record.state is ActionState.SUCCEEDED and record.completed_at == fake_clock.now()
    assert await world.write_count("tenant-a", "Lead", "L1") == 1
    assert (await world.read(scope, "Lead", "L1")).get("Region") == "apac"
    history = await stages(plane, "act_1")
    assert history[history.index("approved") :] == [
        "approved",  # the yes was recorded although the run had ended,
        "cancelled",  # and the action was set aside without a write.
        "reopened",
        "validated",
        "previewed",
        "decided",
        "approval_requested",  # the same request,
        "approved",  # which already has its yes
        "reserved",
        "executing",
        "written",
        "verified",
    ]
    assert len(await plane.approvals.for_action("act_1")) == 1


async def test_a_reopened_action_asks_again_when_nobody_had_decided(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    signaller: Any,
    waiting: ActionResult,
    fake_clock: FakeClock,
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    fake_clock.advance(ORPHAN)
    await plane.tick()
    signaller.ended.clear()

    again = await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())

    assert again.status is ActionStatus.AWAITING_APPROVAL
    assert again.approval_id is not None and again.approval_id != waiting.approval_id
    statuses = [request.status for request in await plane.approvals.for_action("act_1")]
    assert statuses == [ApprovalStatus.VOID, ApprovalStatus.PENDING]
    await plane.approvals.approve(again.approval_id, scope=approver())
    done = await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())
    assert done.status is ActionStatus.SUCCEEDED and await world.write_count() == 1


async def test_a_reopened_action_is_decided_again_on_the_record_as_it_is_now(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    signaller: Any,
    waiting: ActionResult,
    fake_clock: FakeClock,
) -> None:
    signaller.ended["run-1"] = RunStatus.FAILED
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    fake_clock.advance(ORPHAN)
    await plane.tick()
    await world.human_edit("tenant-a", "Lead", "L1", {"Region": "amer"})  # after the approval
    signaller.ended.clear()

    again = await plane.submit(MOVE, scope=scope, action_id="act_1", origin=run())

    # The approval was for emea -> apac. The change is now amer -> apac, so a person is asked again.
    assert again.status is ActionStatus.AWAITING_APPROVAL and again.approval_id != waiting.approval_id
    assert again.diff is not None and again.diff.describe() == "update Lead/L1 (Region: 'amer' -> 'apac')"
    assert await world.write_count() == 0


async def test_a_cancelled_action_gives_its_place_under_the_caps_back(
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    signaller: Any,
    fake_clock: FakeClock,
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=1)))
    plane.connect(signaller)
    await world.inject("transient_error", operation="update")
    parked = await plane.submit(HOT, scope=scope, action_id="act_1", origin=run())
    assert parked.status is ActionStatus.PENDING_RETRY
    assert (await plane.get("act_1")).state is ActionState.RESERVED
    other = ActionProposal(action="lead.set_rating", params={"lead_id": "L2", "rating": "hot"})
    blocked = await plane.submit(other, scope=scope, action_id="act_2", origin=run("run-2"))
    assert blocked.status is ActionStatus.BLOCKED

    signaller.ended["run-1"] = RunStatus.CANCELLED
    fake_clock.advance(ORPHAN)
    assert (await plane.tick())["actions_cancelled"] == 1

    free = await plane.submit(other, scope=scope, action_id="act_3", origin=run("run-3"))
    assert free.status is ActionStatus.SUCCEEDED
    assert await world.write_count("tenant-a", "Lead", "L1") == 0


async def test_a_write_in_flight_is_settled_first_and_cancelled_only_if_it_was_not_made(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    signaller: Any,
    fake_clock: FakeClock,
) -> None:
    plane.connect(signaller)
    crash_at("actions.before_write")
    with pytest.raises(SimulatedCrash):
        await plane.submit(HOT, scope=scope, action_id="act_lost", origin=run("run-1"))
    crash_at("actions.after_write")
    other = ActionProposal(action="lead.set_rating", params={"lead_id": "L2", "rating": "hot"})
    with pytest.raises(SimulatedCrash):
        await plane.submit(other, scope=scope, action_id="act_made", origin=run("run-2"))
    signaller.ended.update({"run-1": RunStatus.FAILED, "run-2": RunStatus.FAILED})

    fake_clock.advance(ORPHAN)
    first = await plane.tick()

    assert (first["writes_settled"], first["actions_cancelled"]) == (2, 0)
    assert (await plane.get("act_lost")).state is ActionState.READY
    assert (await plane.get("act_made")).state is ActionState.SUCCEEDED

    fake_clock.advance(ORPHAN)
    second = await plane.tick()

    assert (second["writes_settled"], second["actions_cancelled"]) == (0, 1)
    assert (await plane.get("act_lost")).state is ActionState.CANCELLED
    assert (await plane.get("act_made")).state is ActionState.SUCCEEDED  # a write that was made is a fact
    assert await world.write_count("tenant-a", "Lead", "L1") == 0
    assert await world.write_count("tenant-a", "Lead", "L2") == 1


async def test_many_waiting_actions_of_living_runs_do_not_hide_one_of_a_dead_run(
    plane: ActionPlane,
    scope: Scope,
    signaller: Any,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plane_module, "_SCAN_PAGE", 2)
    plane.connect(signaller)
    for number, lead in enumerate(["L1", "L2", "L1", "L2", "L1"]):
        proposal = ActionProposal(action="lead.move_region", params={"lead_id": lead, "region": "apac"})
        await plane.submit(proposal, scope=scope, action_id=f"act_{number}", origin=run(f"run-{number}"))
        fake_clock.advance(1)
    signaller.ended["run-4"] = RunStatus.CANCELLED  # the newest, behind two full pages of living runs
    fake_clock.advance(ORPHAN)

    reports = [(await plane.tick())["actions_cancelled"] for _ in range(4)]

    assert reports == [0, 0, 1, 0]
    assert (await plane.get("act_4")).state is ActionState.CANCELLED
    assert signaller.lookups[:5] == ["run-0", "run-1", "run-2", "run-3", "run-4"]
    assert signaller.lookups[5:7] == ["run-0", "run-1"]  # then the walk starts again from the oldest
