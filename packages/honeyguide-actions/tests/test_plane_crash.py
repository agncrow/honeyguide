"""Crashes and races: whatever dies and whoever retries, a change is applied exactly once."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from honeyguide.actions import ActionPlane, ActionState, SimulatedCrm
from honeyguide.actions.testing import approver
from honeyguide.core import ActionStatus, ConnectorCapabilities, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.ids import stable_id
from honeyguide.core.testing import SimulatedCrash, crash_at

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

HOT = {"lead_id": "L1", "rating": "hot"}
TASK = {"subject": "Call Acme", "owner_id": "u1", "who_id": "L1"}
CLAIM = 30.0

CAPABILITIES = {
    "full": ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
    ),
    "keys": ConnectorCapabilities(conditional_writes=True, idempotency_keys=True, version_kind="counter"),
    "conditional": ConnectorCapabilities(conditional_writes=True, version_kind="counter"),
    "etag": ConnectorCapabilities(conditional_writes=True, version_kind="etag"),
    "timestamp": ConnectorCapabilities(
        conditional_writes=True, version_kind="timestamp", version_resolution_seconds=1.0
    ),
    "versions": ConnectorCapabilities(version_kind="counter"),
    "nothing": ConnectorCapabilities(),
}

CRASH_POINTS = [
    # where the worker dies, the ledger state it leaves, writes at the target, attempts in the end
    ("actions.after_reserve", ActionState.RESERVED, 0, 1),
    ("actions.before_write", ActionState.EXECUTING, 0, 2),
    ("actions.after_write", ActionState.EXECUTING, 1, 1),
    ("actions.after_ledger_written", ActionState.WRITTEN, 1, 1),
]


async def crash(plane: ActionPlane, scope: Scope, point: str, action: str = "lead.set_rating") -> str:
    """Propose until the worker "dies" at ``point``. Returns the id of the action it left behind."""
    params = HOT if action == "lead.set_rating" else TASK
    crash_at(point)
    with pytest.raises(SimulatedCrash):
        await plane.propose(action, params, scope=scope, idempotency_key="k")
    (record,) = await plane.list_actions(scope=scope)
    return record.action_id


@pytest.mark.parametrize(("point", "state", "written", "attempts"), CRASH_POINTS)
async def test_a_crash_at_any_point_of_the_write_still_gives_exactly_one_write(
    plane: ActionPlane,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    point: str,
    state: ActionState,
    written: int,
    attempts: int,
) -> None:
    action_id = await crash(plane, scope, point)

    record = await plane.get(action_id)
    assert record.state is state
    assert await world.write_count("tenant-a", "Lead", "L1") == written

    fake_clock.advance(CLAIM + 1)  # the dead worker's claim on the write runs out
    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    again = await plane.resume(action_id)

    assert result.status is ActionStatus.SUCCEEDED and again.status is ActionStatus.SUCCEEDED
    assert result.action_id == action_id and result.attempts == attempts
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Rating"] == "hot" and lead.version == "2"


@pytest.mark.parametrize("point", ["actions.before_write", "actions.after_write"])
async def test_nobody_touches_a_write_while_its_worker_may_still_be_sending_it(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock, point: str
) -> None:
    dead = await make_plane()
    survivor = await make_plane()
    crashed_at = fake_clock.now()
    action_id = await crash(dead, scope, point)
    writes = await world.write_count()

    fake_clock.advance(CLAIM - 1)
    waiting = await survivor.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert waiting.status is ActionStatus.PENDING_RETRY
    assert waiting.retry_after == crashed_at + CLAIM
    assert (await survivor.get(action_id)).state is ActionState.EXECUTING
    assert await world.write_count() == writes

    fake_clock.advance(1)
    done = await survivor.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert done.status is ActionStatus.SUCCEEDED
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    assert "claim_expired" in [event.stage for event in await survivor.history(action_id)]


@pytest.mark.parametrize("point", ["actions.before_write", "actions.after_write"])
@pytest.mark.parametrize("capabilities", list(CAPABILITIES), ids=list(CAPABILITIES))
async def test_exactly_one_write_whatever_the_target_can_do(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    point: str,
    capabilities: str,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=CAPABILITIES[capabilities])
    plane = await make_plane(connectors={"crm": crm})
    action_id = await crash(plane, scope, point)

    fake_clock.advance(CLAIM + 1)
    result = await plane.resume(action_id)

    assert result.status is ActionStatus.SUCCEEDED
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1


@pytest.mark.parametrize("point", [p[0] for p in CRASH_POINTS])
@pytest.mark.parametrize("capabilities", ["full", "keys"])
async def test_a_record_is_created_exactly_once_across_a_crash(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    point: str,
    capabilities: str,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=CAPABILITIES[capabilities])
    plane = await make_plane(connectors={"crm": crm})
    action_id = await crash(plane, scope, point, action="task.create")

    fake_clock.advance(CLAIM + 1)
    result = await plane.resume(action_id)

    assert result.status is ActionStatus.SUCCEEDED
    created = await world.writes("tenant-a", "Task")
    assert len(created) == 1 and result.receipt is not None and created[0].record_id == result.receipt.id


async def test_a_create_that_cannot_be_checked_after_a_crash_is_never_sent_twice(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=CAPABILITIES["conditional"])
    plane = await make_plane(connectors={"crm": crm})
    action_id = await crash(plane, scope, "actions.after_write", action="task.create")

    fake_clock.advance(CLAIM + 1)
    result = await plane.resume(action_id)

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert len(await world.writes("tenant-a", "Task")) == 1


async def test_a_crash_while_writing_an_approved_change_does_not_ask_or_write_twice(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    move = {"lead_id": "L1", "region": "apac"}
    waiting = await plane.propose("lead.move_region", move, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    crash_at("actions.after_write")
    with pytest.raises(SimulatedCrash):
        await plane.resume(waiting.action_id)
    fake_clock.advance(CLAIM + 1)
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.SUCCEEDED and result.approval_id == waiting.approval_id
    assert len(await plane.approvals.for_action(waiting.action_id)) == 1
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1


# -- races ------------------------------------------------------------------------------------------------


async def test_many_submissions_of_the_same_action_at_once_write_once(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    results = await asyncio.gather(
        *(plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k") for _ in range(8))
    )

    assert {result.action_id for result in results} == {results[0].action_id}
    assert {result.status for result in results} <= {ActionStatus.SUCCEEDED, ActionStatus.PENDING_RETRY}
    final = await plane.resume(results[0].action_id)
    assert final.status is ActionStatus.SUCCEEDED and final.attempts == 1
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    stages = [event.stage for event in await plane.history(final.action_id)]
    assert stages == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "written",
        "verified",
    ]


async def test_many_approved_resumes_at_once_write_once(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    move = {"lead_id": "L1", "region": "apac"}
    waiting = await plane.propose("lead.move_region", move, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    await asyncio.gather(*(plane.resume(waiting.action_id) for _ in range(8)), plane.tick())

    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1


class Stalling(SimulatedCrm):
    """The first write stalls past its claim, and another worker finishes the action meanwhile."""

    def __init__(self, *args: Any, clock: FakeClock, **kwargs: Any) -> None:
        super().__init__(*args, clock=clock, **kwargs)
        self.fake = clock
        self.other: ActionPlane | None = None
        self.action_id = ""
        self.stalled = False
        self.other_result: Any = None

    async def update(self, *args: Any, **kwargs: Any) -> Any:
        if not self.stalled and self.other is not None:
            self.stalled = True
            self.fake.advance(CLAIM + 1)
            self.other_result = await self.other.resume(self.action_id)
        return await super().update(*args, **kwargs)


@pytest.mark.parametrize(("capabilities", "sent"), [("full", 2), ("keys", 2), ("conditional", 1)])
async def test_a_writer_that_stalls_past_its_claim_cannot_write_a_second_time(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: str,
    sent: int,
) -> None:
    crm = Stalling(db, clock=fake_clock, capabilities=CAPABILITIES[capabilities])
    slow = await make_plane(connectors={"crm": crm})
    crm.other = await make_plane(connectors={"crm": crm})
    crm.action_id = stable_id("act", scope.tenant_id, "k")

    result = await slow.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert crm.other_result.status is ActionStatus.SUCCEEDED  # the second worker finished the action
    assert result.status is ActionStatus.SUCCEEDED  # and the stalled one sees that, not its own late answer
    assert len(await world.writes("tenant-a", "Lead", "L1")) == 1
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == sent
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.version == "2"


async def test_a_target_without_any_safety_feature_can_get_the_same_values_twice_from_a_stalled_writer(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    # This is the limit of what the plane can promise: with no conditional writes and no
    # idempotency keys, nothing at the target can refuse the late write of a stalled worker.
    # The values are the same, so the record ends up right, but it is written twice.
    crm = Stalling(db, clock=fake_clock, capabilities=CAPABILITIES["nothing"])
    slow = await make_plane(connectors={"crm": crm})
    crm.other = await make_plane(connectors={"crm": crm})
    crm.action_id = stable_id("act", scope.tenant_id, "k")

    result = await slow.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    writes = await world.writes("tenant-a", "Lead", "L1")
    assert [write.changes for write in writes] == [{"Rating": "hot"}, {"Rating": "hot"}]
