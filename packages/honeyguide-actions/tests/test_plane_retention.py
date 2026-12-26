"""Retention in the action plane: finished actions go whole, with their stage log and approvals."""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionPruneReport, ActionState, ApprovalStatus, SimulatedCrm
from honeyguide.actions.testing import approver
from honeyguide.core import (
    END,
    START,
    ActionOrigin,
    ActionProposal,
    ActionStatus,
    Context,
    Graph,
    Scope,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import NotFoundError
from honeyguide.runtime import Runtime

DAY = 86_400.0
OLGA = approver("tenant-a", "olga", "ops")


class Work(BaseModel):
    answer: str = ""


async def done(ctx: Context, state: Work) -> dict[str, str]:
    return {"answer": "done"}


async def entries(db: Database, action_id: str) -> int:
    return int(
        await db.fetch_val("SELECT COUNT(*) FROM hg_action_events WHERE action_id = :id", {"id": action_id})
    )


async def gone(plane: ActionPlane, action_id: str) -> bool:
    try:
        await plane.get(action_id)
    except NotFoundError:
        return True
    return False


async def test_finished_actions_go_with_their_history_and_open_ones_stay(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, db: Database, fake_clock: FakeClock
) -> None:
    done = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="a"
    )
    asked = await plane.propose(
        "lead.move_region", {"lead_id": "L1", "region": "apac"}, scope=scope, idempotency_key="b"
    )
    assert asked.approval_id is not None
    await plane.approvals.reject(asked.approval_id, scope=approver(), comment="wrong region")
    rejected = await plane.resume(asked.action_id)
    waiting = await plane.propose(
        "lead.move_region", {"lead_id": "L2", "region": "emea"}, scope=scope, idempotency_key="c"
    )
    await world.inject("partial_failure", operation="update", fields=["Status"])
    open_case = await plane.propose(
        "lead.qualify",
        {"lead_id": "L1", "status": "qualified", "score": 80},
        scope=scope,
        idempotency_key="d",
    )
    await world.inject("partial_failure", operation="update", fields=["Status"])
    settled = await plane.propose(
        "lead.qualify",
        {"lead_id": "L2", "status": "qualified", "score": 70},
        scope=scope,
        idempotency_key="e",
    )
    await plane.resolve(settled.action_id, scope=OLGA, applied=False, note="Nothing was written.")
    assert [result.status for result in (done, rejected, waiting, open_case, settled)] == [
        ActionStatus.SUCCEEDED,
        ActionStatus.REJECTED,
        ActionStatus.AWAITING_APPROVAL,
        ActionStatus.NEEDS_HUMAN,
        ActionStatus.NEEDS_HUMAN,
    ]
    finished = [done.action_id, rejected.action_id, settled.action_id]
    history = sum([await entries(db, action_id) for action_id in finished])
    fake_clock.advance(30 * DAY)

    preview = await plane.prune(dt.timedelta(days=7), dry_run=True)
    assert preview == ActionPruneReport(
        cutoff=fake_clock.now() - 7 * DAY, dry_run=True, actions=3, events=history, approvals=1
    )
    assert not any([await gone(plane, action_id) for action_id in finished])
    assert (await plane.prune(7 * DAY, tenant="tenant-b")).actions == 0

    report = await plane.prune(7 * DAY)
    assert (report.actions, report.events, report.approvals, report.dry_run) == (3, history, 1, False)
    assert all([await gone(plane, action_id) for action_id in finished])
    assert sum([await entries(db, action_id) for action_id in finished]) == 0
    with pytest.raises(NotFoundError):
        await plane.approvals.get(asked.approval_id)
    # Still open: the request nobody has answered, and the case nobody has looked at.
    assert (await plane.get(waiting.action_id)).state is ActionState.AWAITING_APPROVAL
    assert waiting.approval_id is not None
    assert (await plane.approvals.get(waiting.approval_id)).status is ApprovalStatus.PENDING
    assert (await plane.get(open_case.action_id)).resolution is None
    assert await entries(db, open_case.action_id) > 0
    # Outside a prune the stage log still refuses deletes.
    with pytest.raises(Exception, match="append-only"):
        await db.execute("DELETE FROM hg_action_events WHERE action_id = :id", {"id": open_case.action_id})


async def test_a_legal_hold_counts_for_a_plane_that_is_older_than_the_runs(
    plane: ActionPlane, scope: Scope, db: Database, fake_clock: FakeClock
) -> None:
    async def write(action_id: str, run_id: str) -> None:
        proposal = ActionProposal(
            action="lead.set_rating", params={"lead_id": "L1", "rating": action_id[-3:]}
        )
        result = await plane.submit(
            proposal, scope=scope, action_id=action_id, origin=ActionOrigin(run_id=run_id)
        )
        assert result.terminal

    await write("act_hot", "run-of-another-system")
    fake_clock.advance(DAY)
    assert (await plane.prune(0)).actions == 1  # the database has no runs so far

    runtime = Runtime(db, clock=fake_clock)
    await runtime.migrate()
    runtime.register(Graph("work", Work).add_node("done", done).add_edge(START, "done").add_edge("done", END))
    held = await runtime.start("work", {}, scope=scope, tags={"legal_hold": "case 42"})
    await write("act_old", held.run_id)
    fake_clock.advance(DAY)

    report = await plane.prune(0)

    assert (report.actions, report.held) == (0, 1)
    assert not await gone(plane, "act_old")


async def test_an_action_plane_prune_refuses_what_it_cannot_do(plane: ActionPlane) -> None:
    with pytest.raises(ValueError, match="negative"):
        await plane.prune(-1)
    with pytest.raises(ValueError, match="batch_size"):
        await plane.prune(0, batch_size=0)
