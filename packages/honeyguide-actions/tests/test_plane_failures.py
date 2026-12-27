"""What the plane does when the target fails, disagrees or does not answer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    ActionState,
    ApprovalStatus,
    PlaneSettings,
    SimulatedCrm,
    Write,
)
from honeyguide.actions.testing import approver
from honeyguide.core import ActionStatus, ConnectorCapabilities, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import NotFoundError, TransientError

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

HOT = {"lead_id": "L1", "rating": "hot"}
TASK = {"subject": "Call Acme", "owner_id": "u1", "who_id": "L1"}

FULL = ConnectorCapabilities(
    conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
)
KEYS_ONLY = ConnectorCapabilities(conditional_writes=True, idempotency_keys=True, version_kind="counter")
CONDITIONAL_ONLY = ConnectorCapabilities(conditional_writes=True, version_kind="counter")
ETAG = ConnectorCapabilities(conditional_writes=True, version_kind="etag")
TIMESTAMP = ConnectorCapabilities(
    conditional_writes=True, version_kind="timestamp", version_resolution_seconds=1.0
)
VERSION_ONLY = ConnectorCapabilities(version_kind="counter")
BARE = ConnectorCapabilities()


class Rating(BaseModel):
    lead_id: str
    rating: str


class Meddling(SimulatedCrm):
    """A CRM in which a person edits the lead at a chosen moment."""

    def __init__(self, *args: Any, when: str, changes: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.when = when
        self.changes = changes
        self.lead_reads = 0
        self.done = False

    async def _meddle(self) -> None:
        if not self.done:
            self.done = True
            await self.human_edit("tenant-a", "Lead", "L1", self.changes)

    async def read(self, scope: Any, object_type: str, *args: Any, **kwargs: Any) -> Any:
        record = await super().read(scope, object_type, *args, **kwargs)
        if object_type == "Lead":
            self.lead_reads += 1
            if self.when == "after_first_read":
                await self._meddle()
        return record

    async def update(self, *args: Any, **kwargs: Any) -> Any:
        if self.when == "before_write":
            await self._meddle()
        try:
            return await super().update(*args, **kwargs)
        finally:
            if self.when == "after_write":
                await self._meddle()


class FailsOnce(SimulatedCrm):
    """A CRM whose first update raises the given exception instead of doing anything."""

    def __init__(self, *args: Any, error: BaseException, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.error: BaseException | None = error

    async def update(self, *args: Any, **kwargs: Any) -> Any:
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return await super().update(*args, **kwargs)


async def stages(plane: ActionPlane, action_id: str) -> list[str]:
    return [event.stage for event in await plane.history(action_id)]


async def reconciliation(plane: ActionPlane, action_id: str) -> list[tuple[str, str]]:
    events = [event for event in await plane.history(action_id) if event.stage == "reconciled"]
    return [(str(event.data["outcome"]), str(event.data.get("how", ""))) for event in events]


async def settle(plane: ActionPlane, result: Any, clock: FakeClock, *, step: float, limit: int = 20) -> Any:
    """Resume the action, moving the clock forward, until it reaches a final state."""
    for _ in range(limit):
        if result.terminal:
            return result
        clock.advance(step)
        result = await plane.resume(result.action_id)
    return result


# -- errors the target reports -------------------------------------------------------------------------


async def test_a_transient_failure_is_retried_after_a_pause(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("transient_error", operation="update")
    start = fake_clock.now()

    failed = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert failed.status is ActionStatus.PENDING_RETRY and failed.attempts == 1
    assert failed.retry_after is not None and start + 0.9 <= failed.retry_after <= start + 1.1
    assert (await plane.get(failed.action_id)).state is ActionState.RESERVED
    assert await world.write_count() == 0
    assert (await plane.resume(failed.action_id)).status is ActionStatus.PENDING_RETRY  # too early

    fake_clock.advance(2)
    done = await plane.resume(failed.action_id)

    assert done.status is ActionStatus.SUCCEEDED and done.attempts == 2
    assert await world.write_count() == 1
    assert "transient_error" in await stages(plane, failed.action_id)


async def test_a_write_that_keeps_failing_is_given_up_after_the_last_attempt(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("transient_error", operation="update", times=50)

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    result = await settle(plane, result, fake_clock, step=120)

    assert result.status is ActionStatus.FAILED and result.attempts == 4
    assert result.reasons == ["the write failed 4 times, last with: crm: simulated 503, service unavailable"]
    assert await world.write_count() == 0
    assert len(await world.faults()) == 1 and (await world.faults())[0].remaining == 46


async def test_an_action_can_set_its_own_number_of_attempts(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.rate", connector="crm", object_type="Lead", max_attempts=2)
    def set_rating(p: Rating) -> Write:
        return Write.update(p.lead_id, {"Rating": p.rating})

    plane = await make_plane(registry=registry)
    await world.inject("transient_error", operation="update", times=50)

    result = await plane.propose("lead.rate", HOT, scope=scope, idempotency_key="k")
    result = await settle(plane, result, fake_clock, step=120)

    assert result.status is ActionStatus.FAILED and result.attempts == 2


async def test_a_write_the_target_rejects_is_not_retried(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.inject("permanent_error", operation="update", message="the lead is locked")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.FAILED and result.attempts == 1
    assert result.reasons == ["the target rejected the write: crm: simulated 400, the lead is locked"]
    assert await world.write_count() == 0
    assert (await plane.resume(result.action_id)).status is ActionStatus.FAILED
    assert len(await stages(plane, result.action_id)) == 8


async def test_a_reference_the_target_does_not_know_fails_the_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    result = await plane.propose(
        "task.create", {**TASK, "owner_id": "u404"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.FAILED
    assert result.reasons == [
        "the target rejected the write: crm: Task.OwnerId refers to a User that does not exist"
    ]
    assert await world.write_count() == 0


async def test_a_record_that_disappeared_fails_the_write(
    db: Database, make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = FailsOnce(db, clock=fake_clock, error=NotFoundError("crm: no Lead with id 'L1'"))
    plane = await make_plane(connectors={"crm": crm})

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.FAILED
    assert result.reasons == ["the target rejected the write: crm: no Lead with id 'L1'"]


# -- reads that fail -------------------------------------------------------------------------------------


async def test_a_flaky_read_is_retried_on_the_spot(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.inject("transient_error", operation="read", object_type="Lead", times=2)

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert await world.faults() == []


async def test_a_record_that_cannot_be_read_is_tried_again_later(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("transient_error", operation="read", object_type="Lead", times=3)

    waiting = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert waiting.status is ActionStatus.PENDING_RETRY
    assert (await plane.get(waiting.action_id)).state is ActionState.PROPOSED
    assert await stages(plane, waiting.action_id) == ["proposed"]
    fake_clock.advance(2)
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_record_that_can_never_be_read_fails_the_action(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("transient_error", operation="read", object_type="Lead", times=1000)

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")
    result = await settle(plane, result, fake_clock, step=400)

    assert result.status is ActionStatus.FAILED
    assert result.reasons[0].startswith("gave up after waiting")
    assert result.reasons[0].endswith("the record could not be read (TransientError)")
    assert await world.write_count() == 0


async def test_a_read_the_target_rejects_makes_the_proposal_invalid(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.inject("permanent_error", operation="read", object_type="Lead", message="no access")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["the record could not be read: crm: simulated 400, no access"]


# -- the record changes underneath the action --------------------------------------------------------------


async def test_a_change_between_preview_and_write_is_refused_by_the_target_and_previewed_again(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = Meddling(db, clock=fake_clock, when="before_write", changes={"Score": 55})
    plane = await make_plane(connectors={"crm": crm})

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert result.diff is not None and result.diff.record_version == "2"
    record = await plane.get(result.action_id)
    assert (record.conflicts, record.attempts) == (1, 1)
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and (lead.fields["Rating"], lead.fields["Score"]) == ("hot", 55)
    assert await world.write_count() == 1
    assert await stages(plane, result.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "version_conflict",
        "diff_changed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "written",
        "verified",
    ]


async def test_a_conflict_with_someone_who_made_the_same_change_is_a_noop(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = Meddling(db, clock=fake_clock, when="before_write", changes={"Rating": "hot"})
    plane = await make_plane(connectors={"crm": crm})

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.NOOP
    assert result.reasons == ["the record already has the intended values"]
    assert await world.write_count() == 0


async def test_a_conflict_voids_the_approval_and_asks_again(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = Meddling(db, clock=fake_clock, when="before_write", changes={"Score": 55})
    plane = await make_plane(connectors={"crm": crm})
    move = {"lead_id": "L1", "region": "apac"}
    waiting = await plane.propose("lead.move_region", move, scope=scope, idempotency_key="k")
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=approver())

    again = await plane.resume(waiting.action_id)

    assert again.status is ActionStatus.AWAITING_APPROVAL
    assert again.approval_id is not None and again.approval_id != waiting.approval_id
    assert again.diff is not None and again.diff.record_version == "2"
    assert await world.write_count() == 0
    requests = await plane.approvals.for_action(waiting.action_id)
    assert sorted(request.status for request in requests) == [
        ApprovalStatus.APPROVED,
        ApprovalStatus.PENDING,
    ]
    await plane.approvals.approve(again.approval_id, scope=approver())
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_record_that_conflicts_every_time_ends_in_conflict(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.inject("version_conflict", operation="update", times=50)

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.CONFLICT and not result.ok
    assert result.reasons == ["the record changed 4 times while this action was in flight"]
    assert await world.write_count() == 0
    assert (await world.faults())[0].remaining == 46


async def test_a_stale_read_is_caught_by_the_conditional_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})
    await world.inject("stale_read", operation="read", object_type="Lead")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert result.diff is not None
    assert result.diff.before_values() == {"Rating": "warm"}  # not the stale 'cold' it saw first
    assert (await plane.get(result.action_id)).conflicts == 1
    assert await world.write_count() == 1


@pytest.mark.parametrize("capabilities", [VERSION_ONLY, BARE], ids=["versions", "nothing"])
async def test_without_conditional_writes_the_record_is_read_again_right_before_the_write(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: ConnectorCapabilities,
) -> None:
    crm = Meddling(
        db, clock=fake_clock, capabilities=capabilities, when="after_first_read", changes={"Rating": "warm"}
    )
    plane = await make_plane(connectors={"crm": crm})

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert result.diff is not None and result.diff.before_values() == {"Rating": "warm"}
    assert "diff_changed" in await stages(plane, result.action_id)
    assert await world.write_count() == 1


# -- outcomes nobody reported ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("capabilities", "how"),
    [
        (FULL, "the target has a write with this idempotency key"),
        (KEYS_ONLY, "the record has the written values"),
        (CONDITIONAL_ONLY, "the record has the written values"),
        (ETAG, "the record has the written values"),
        (TIMESTAMP, "the record has the written values"),
        (VERSION_ONLY, "the record has the written values"),
        (BARE, "the record has the written values"),
    ],
    ids=["full", "keys", "conditional", "etag", "timestamp", "versions", "nothing"],
)
async def test_a_write_whose_response_was_lost_is_found_and_not_sent_again(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: ConnectorCapabilities,
    how: str,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="update")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 1
    assert await reconciliation(plane, result.action_id) == [("applied", how)]
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    assert await stages(plane, result.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "uncertain",
        "reconciled",
        "verified",
    ]


@pytest.mark.parametrize(
    ("capabilities", "how"),
    [
        (FULL, "the target has no write with this idempotency key"),
        (KEYS_ONLY, "the record still has the values from before the write"),
        (CONDITIONAL_ONLY, "the record still has the values from before the write"),
        (ETAG, "the record still has the values from before the write"),
        (TIMESTAMP, "the record still has the values from before the write"),
        (VERSION_ONLY, "the record still has the values from before the write"),
        (BARE, "the record still has the values from before the write"),
    ],
    ids=["full", "keys", "conditional", "etag", "timestamp", "versions", "nothing"],
)
async def test_a_write_that_never_arrived_is_sent_again_after_checking(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: ConnectorCapabilities,
    how: str,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("dropped_request", operation="update")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 2
    assert await reconciliation(plane, result.action_id) == [("not_applied", how)]
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Rating"] == "hot"


@pytest.mark.parametrize("error", [ValueError("bad gateway page"), ConnectionResetError("reset")])
async def test_an_error_nobody_planned_for_is_treated_as_an_unknown_outcome(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    error: Any,
) -> None:
    plane = await make_plane(connectors={"crm": FailsOnce(db, clock=fake_clock, error=error)})

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 2
    assert "uncertain" in await stages(plane, result.action_id)
    assert await world.write_count() == 1


async def test_a_write_that_takes_too_long_is_treated_as_an_unknown_outcome(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    class Slow(SimulatedCrm):
        slept = False

        async def update(self, *args: Any, **kwargs: Any) -> Any:
            if not self.slept:
                self.slept = True
                await asyncio.sleep(5)
            return await super().update(*args, **kwargs)

    plane = await make_plane(
        connectors={"crm": Slow(db, clock=fake_clock)}, settings=PlaneSettings(write_timeout=0.05)
    )

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 2
    uncertain = next(e for e in await plane.history(result.action_id) if e.stage == "uncertain")
    assert uncertain.data["error"].startswith("TimeoutError")
    assert await world.write_count() == 1


async def test_a_lost_write_that_someone_overwrote_is_settled_by_the_idempotency_key(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = Meddling(
        db, clock=fake_clock, capabilities=KEYS_ONLY, when="after_write", changes={"Rating": "warm"}
    )
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="update")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    # The write was applied, then a person changed the field. The retry carries the same
    # key, so the target answers with the original receipt instead of writing again.
    assert result.status is ActionStatus.SUCCEEDED
    assert result.reasons == ["written; changed again afterwards by someone else: Rating"]
    assert result.receipt is not None and result.receipt.idempotent_replay
    assert len(await world.writes("tenant-a", "Lead", "L1")) == 1
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 2
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Rating"] == "warm"  # the person's change stands


async def test_a_lost_write_that_someone_overwrote_needs_a_human_without_idempotency_keys(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = Meddling(
        db, clock=fake_clock, capabilities=CONDITIONAL_ONLY, when="after_write", changes={"Rating": "warm"}
    )
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="update")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [
        "the fields this action writes were changed by someone else, and it is not known "
        "whether the write was applied before that; check the record and resolve this action",
        "the write raised TimeoutError: crm: simulated timeout, the response was lost after the write was applied",
    ]
    assert await reconciliation(plane, result.action_id) == [("unknown", "")]
    assert len(await world.writes("tenant-a", "Lead", "L1")) == 1  # never sent a second time


@pytest.mark.parametrize(
    ("capabilities", "writes"), [(CONDITIONAL_ONLY, 2), (KEYS_ONLY, 1)], ids=["conditional", "keys"]
)
async def test_a_lost_write_that_someone_put_back_looks_like_a_write_that_never_arrived(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: ConnectorCapabilities,
    writes: int,
) -> None:
    """A limit of comparing field values, stated in the guide and pinned here.

    The write arrived, its response was lost, and a person then set the field back to
    exactly its old value. The record now looks as if nothing had been written.
    """
    crm = Meddling(
        db, clock=fake_clock, capabilities=capabilities, when="after_write", changes={"Rating": "cold"}
    )
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="update")

    result = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert await reconciliation(plane, result.action_id) == [
        ("not_applied", "the record still has the values from before the write")
    ]
    # The plane does not write on top of a record it has not looked at: the change is
    # previewed and decided again first, against the record as it is now.
    seen = await stages(plane, result.action_id)
    after = seen[seen.index("reconciled") :]
    assert after[:5] == ["reconciled", "diff_changed", "validated", "previewed", "decided"]
    # Without idempotency keys the write is made a second time. With them, the target
    # recognises the key and answers with the first receipt.
    assert len(await world.writes("tenant-a", "Lead", "L1")) == writes
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None
    assert lead.fields["Rating"] == ("hot" if writes == 2 else "cold")


async def test_an_outcome_that_cannot_be_checked_is_tried_again_and_then_handed_to_a_human(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    class BlindAfterTheWrite(SimulatedCrm):
        wrote = False

        async def update(self, *args: Any, **kwargs: Any) -> Any:
            self.wrote = True
            return await super().update(*args, **kwargs)

        async def read(self, *args: Any, **kwargs: Any) -> Any:
            if self.wrote:
                raise TransientError("503")
            return await super().read(*args, **kwargs)

    crm = BlindAfterTheWrite(db, clock=fake_clock, capabilities=CONDITIONAL_ONLY)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="update")

    waiting = await plane.propose("lead.set_rating", HOT, scope=scope, idempotency_key="k")

    assert waiting.status is ActionStatus.PENDING_RETRY
    assert (await plane.get(waiting.action_id)).state is ActionState.UNCERTAIN
    result = await settle(plane, waiting, fake_clock, step=400)
    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons[0].endswith("the outcome of the write could not be checked (TransientError)")
    assert len(await world.writes("tenant-a", "Lead", "L1")) == 1


# -- creates -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("capabilities", "fault", "attempts"),
    [
        (FULL, "lost_response", 1),
        (FULL, "dropped_request", 2),
        (KEYS_ONLY, "lost_response", 2),  # sent again with the same key; the target answers from memory
        (KEYS_ONLY, "dropped_request", 2),
    ],
    ids=["full-lost", "full-dropped", "keys-lost", "keys-dropped"],
)
async def test_a_record_is_created_exactly_once_whatever_happens_to_the_response(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    capabilities: ConnectorCapabilities,
    fault: Any,
    attempts: int,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject(fault, operation="create")

    result = await plane.propose("task.create", TASK, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == attempts
    tasks = await world.writes("tenant-a", "Task")
    assert len(tasks) == 1 and result.receipt is not None and tasks[0].record_id == result.receipt.id


@pytest.mark.parametrize("fault", ["lost_response", "dropped_request"])
async def test_a_create_with_a_chosen_id_is_checked_by_reading_it(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    scope: Scope,
    fake_clock: FakeClock,
    fault: Any,
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=CONDITIONAL_ONLY)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject(fault, operation="create")

    result = await plane.propose("task.create", {**TASK, "task_id": "T1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert len(await world.writes("tenant-a", "Task", "T1")) == 1
    outcome = "applied" if fault == "lost_response" else "not_applied"
    assert [o for o, _ in await reconciliation(plane, result.action_id)] == [outcome]


async def test_a_create_that_cannot_be_checked_needs_a_human(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = SimulatedCrm(db, clock=fake_clock, capabilities=CONDITIONAL_ONLY)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("lost_response", operation="create")

    result = await plane.propose("task.create", TASK, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [
        "it is not known whether the Task was created, and the target offers no way to check; "
        "look for it and resolve this action",
        "the write raised TimeoutError: crm: simulated timeout, the response was lost after the record was created",
    ]
    assert len(await world.writes("tenant-a", "Task")) == 1  # and it was not sent again
