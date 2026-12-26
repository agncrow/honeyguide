"""Governed write-back on the durable runtime.

The runtime makes a run survive a crash; the ledger makes a write happen once. These tests
run real workflows against the real action plane and the simulated CRM, kill the "worker"
at every point where a write could be lost or repeated, and count what reached the CRM.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar

import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ACTION_MIGRATIONS,
    ActionPlane,
    ActionRegistry,
    ActionState,
    ApprovalStatus,
    SimulatedCrm,
)
from honeyguide.actions.testing import approver
from honeyguide.core import (
    END,
    START,
    ActionStatus,
    Agent,
    Command,
    ConnectorCapabilities,
    Context,
    Graph,
    Handoff,
    ModelResponse,
    PermanentError,
    RunStatus,
    Scope,
    Send,
    append,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import NotFoundError
from honeyguide.core.testing import ScriptedModel, SimulatedCrash, crash_at, tool_call
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.testing import resume_after_crash

A = Scope.system("tenant-a")
B = Scope.system("tenant-b")
DAY = 86_400.0

STAGES_OF_A_WRITE = [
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


class State(BaseModel):
    lead_id: str = "L1"
    rating: str = "hot"
    region: str = "apac"
    owner_id: str = "u1"
    read: list[str] = []
    outcome: str = ""
    reasons: list[str] = []
    result: Any = None


async def rate(ctx: Context, state: State) -> dict[str, Any]:
    """A low-risk change: policy allows it without asking anyone."""
    result = await ctx.propose(
        "lead.set_rating", {"lead_id": state.lead_id, "rating": state.rating}, rationale="Asked for pricing."
    )
    return {"outcome": result.status.value, "reasons": result.reasons}


async def move(ctx: Context, state: State) -> dict[str, Any]:
    """A high-risk change: policy asks for a person's approval."""
    result = await ctx.propose("lead.move_region", {"lead_id": state.lead_id, "region": state.region})
    return {"outcome": result.status.value, "reasons": result.reasons}


async def read_then_assign(ctx: Context, state: State) -> dict[str, Any]:
    """A medium-risk change, proposed after reading some fields of the lead."""
    await ctx.lookup("crm", "Lead", state.lead_id, fields=state.read)
    result = await ctx.propose("lead.assign_owner", {"lead_id": state.lead_id, "owner_id": state.owner_id})
    return {"outcome": result.status.value, "reasons": result.reasons}


def flow(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


@dataclass
class Stack:
    runtime: Runtime
    plane: ActionPlane
    crm: SimulatedCrm


StackFactory = Callable[..., Awaitable[Stack]]


@pytest.fixture
def make_stack(
    db: Database, fake_clock: FakeClock, world: SimulatedCrm, registry: ActionRegistry
) -> StackFactory:
    """A runtime, an action plane and the simulated CRM on one database, wired together."""

    async def make(
        *,
        model: Any = None,
        capabilities: ConnectorCapabilities | None = None,
        max_run_restarts: int = 5,
        **plane_options: Any,
    ) -> Stack:
        crm = world if capabilities is None else SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
        plane = ActionPlane(db, registry=registry, connectors={"crm": crm}, clock=fake_clock, **plane_options)
        runtime = Runtime(
            db,
            clock=fake_clock,
            settings=RuntimeSettings(on_code_change="allow", max_run_restarts=max_run_restarts),
            model=model,
            actions=plane,
            connectors={"crm": crm},
            migrations=[ACTION_MIGRATIONS],
        )
        await runtime.migrate()
        plane.connect(runtime)
        for name, node in (("rate", rate), ("move", move), ("assign", read_then_assign)):
            runtime.register(flow(name, node))
        return Stack(runtime, plane, crm)

    return make


@pytest.fixture
async def stack(make_stack: StackFactory) -> Stack:
    return await make_stack()


async def rating(crm: SimulatedCrm, lead: str = "L1", tenant: str = "tenant-a") -> Any:
    record = await crm.get(tenant, "Lead", lead)
    assert record is not None
    return record.get("Rating")


# -- the plain path --------------------------------------------------------------------------------------


async def test_a_node_proposes_and_the_plane_writes_once(stack: Stack) -> None:
    record = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["outcome"] == "succeeded"
    assert await rating(stack.crm) == "hot" and await stack.crm.write_count() == 1

    trace = await stack.runtime.trace(record.run_id)
    (action,) = trace.actions()
    assert action.status is ActionStatus.SUCCEEDED and action.ok and action.attempts == 1
    assert action.diff is not None and action.diff.describe() == "update Lead/L1 (Rating: 'cold' -> 'hot')"
    assert action.receipt is not None and action.receipt.version == "2"
    # Every stage the plane went through is in the run's journal, next to the model and tool calls.
    assert [event.payload["stage"] for event in trace.action_stages()] == STAGES_OF_A_WRITE
    assert trace.trajectory() == ["work/action:lead.set_rating"]

    # And the ledger knows which run, node and call the write came from.
    ledger = await stack.plane.get(action.action_id)
    origin = ledger.origin
    assert (origin.run_id, origin.workflow, origin.node, origin.call_seq, origin.mode) == (
        record.run_id,
        "rate",
        "work",
        1,
        "live",
    )
    assert ledger.proposal.rationale == "Asked for pricing." and ledger.proposal.proposed_by == "work"
    (write,) = await stack.crm.writes("tenant-a")
    assert write.idempotency_key == ledger.idempotency_key and write.actor == "api:system"


async def test_the_run_writes_for_its_own_tenant_only(stack: Stack) -> None:
    record = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=B)

    assert record.result is not None and record.result["outcome"] == "succeeded"
    assert await rating(stack.crm, tenant="tenant-b") == "hot"
    assert await rating(stack.crm, tenant="tenant-a") == "cold"
    (action,) = (await stack.runtime.trace(record.run_id)).actions()
    assert await stack.plane.list_actions(scope=A) == []
    with pytest.raises(NotFoundError):
        await stack.plane.get(action.action_id, scope=A)
    missing = await stack.runtime.run("rate", {"lead_id": "L2"}, scope=B)  # L2 exists only in tenant-a
    assert missing.result is not None and missing.result["outcome"] == "invalid"


async def test_what_the_plane_refuses_comes_back_to_the_node_as_a_result(stack: Stack) -> None:
    invalid = await stack.runtime.run("rate", {"rating": "scorching"}, scope=A)
    noop = await stack.runtime.run("rate", {"rating": "cold"}, scope=A)
    await stack.plane.controls.engage("workflow:rate", reason="incident 42", by="user:oncall")
    blocked = await stack.runtime.run("rate", {"rating": "hot"}, scope=A)

    assert all(run.status is RunStatus.COMPLETED for run in (invalid, noop, blocked))
    assert invalid.result is not None and noop.result is not None and blocked.result is not None
    assert invalid.result["outcome"] == "invalid"
    assert invalid.result["reasons"] == ["'scorching' is not a valid value for Lead.Rating"]
    assert (noop.result["outcome"], noop.result["reasons"]) == (
        "noop",
        ["the record already has these values"],
    )
    assert blocked.result["outcome"] == "blocked"
    assert blocked.result["reasons"] == ["kill switch workflow:rate is engaged: incident 42"]
    assert await stack.crm.write_count() == 0


async def test_the_mode_of_the_run_decides_whether_anything_is_written(stack: Stack) -> None:
    shadow = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A, mode="shadow")
    evaluated = await stack.runtime.run("rate", {"lead_id": "L2"}, scope=A, mode="eval")

    assert shadow.result is not None and evaluated.result is not None
    assert shadow.result["outcome"] == "shadowed"
    assert shadow.result["reasons"] == ["shadow mode: would be written"]
    assert await rating(stack.crm, "L1") == "cold"
    # An evaluation run may write to a simulated system, and only to a simulated one.
    assert evaluated.result["outcome"] == "succeeded" and await rating(stack.crm, "L2") == "hot"
    (action,) = (await stack.runtime.trace(evaluated.run_id)).actions()
    assert (await stack.plane.get(action.action_id)).mode == "eval"


# -- approval ----------------------------------------------------------------------------------------------


async def test_a_run_parks_for_an_approval_and_the_decision_wakes_it(
    stack: Stack, fake_clock: FakeClock
) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)

    (request,) = await stack.plane.approvals.inbox(approver())
    assert parked.status is RunStatus.WAITING
    assert parked.waiting_on == [f"approval:{request.action_id}"] and parked.wake_at == request.expires_at
    assert (request.run_id, request.summary) == (parked.run_id, "update Lead/L1 (Region: 'emea' -> 'apac')")
    assert await stack.runtime.drain() == 0  # no worker is held while a person thinks
    assert await stack.crm.write_count() == 0

    fake_clock.advance(3 * 3600)
    await stack.plane.approvals.approve(request.approval_id, scope=approver(), comment="ok")

    assert await stack.crm.write_count() == 0  # the approver does not write; the run does
    assert await stack.runtime.drain() == 1  # the decision made the run runnable for any worker
    final = await stack.runtime.get(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    region = await stack.crm.get("tenant-a", "Lead", "L1")
    assert region is not None and region.get("Region") == "apac"
    assert await stack.crm.write_count() == 1
    trace = await stack.runtime.trace(parked.run_id)
    assert [event.payload["stage"] for event in trace.action_stages()] == [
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
    assert len(trace.actions()) == 1


class Moves(BaseModel):
    leads: list[str]
    region: str = "apac"
    outcomes: Annotated[list[str], append] = []


class OneLead(Handoff):
    schema_version: ClassVar[str] = "1"
    lead_id: str


async def fan_out(ctx: Context, state: Moves) -> Command:
    return Command(goto=[Send("move_one", OneLead(lead_id=lead)) for lead in state.leads])


async def move_one(ctx: Context, state: Moves) -> dict[str, Any]:
    assert isinstance(ctx.handoff, OneLead)
    lead = ctx.handoff.lead_id
    result = await ctx.propose("lead.move_region", {"lead_id": lead, "region": state.region})
    return {"outcomes": [f"{lead}:{result.status.value}"]}


def moves_graph() -> Graph[Moves]:
    graph = Graph("moves", Moves)
    graph.add_node("fan_out", fan_out, destinations=["move_one"])
    graph.add_node("move_one", move_one, accepts=OneLead)
    graph.add_edge(START, "fan_out")
    graph.add_edge("move_one", END)
    return graph


async def test_branches_of_one_run_wait_for_their_approvals_side_by_side(stack: Stack) -> None:
    for lead in ("L7", "L8", "L9"):
        await stack.crm.seed("tenant-a", "Lead", lead, {"Region": "emea", "Status": "new"})
    stack.runtime.register(moves_graph())
    parked = await stack.runtime.run("moves", {"leads": ["L7", "L8", "L9"]}, scope=A)

    inbox = {request.summary.split()[1]: request for request in await stack.plane.approvals.inbox(approver())}
    assert parked.status is RunStatus.WAITING
    assert sorted(inbox) == ["Lead/L7", "Lead/L8", "Lead/L9"]
    assert sorted(parked.waiting_on) == sorted(f"approval:{request.action_id}" for request in inbox.values())

    # The decisions arrive in any order. Each branch goes on when its own decision is in.
    await stack.plane.approvals.approve(inbox["Lead/L9"].approval_id, scope=approver())
    still = await stack.runtime.drive(parked.run_id)
    assert still.status is RunStatus.WAITING and len(still.waiting_on) == 2
    assert await stack.crm.write_count("tenant-a", "Lead", "L9") == 1

    await stack.plane.approvals.reject(inbox["Lead/L7"].approval_id, scope=approver(), comment="stays")
    still = await stack.runtime.drive(parked.run_id)
    assert still.status is RunStatus.WAITING and len(still.waiting_on) == 1

    await stack.plane.approvals.approve(inbox["Lead/L8"].approval_id, scope=approver())
    final = await stack.runtime.drive(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert sorted(final.state["outcomes"]) == ["L7:rejected", "L8:succeeded", "L9:succeeded"]
    assert await stack.crm.write_count("tenant-a", "Lead", "L7") == 0
    assert await stack.crm.write_count("tenant-a", "Lead", "L8") == 1
    assert await stack.crm.write_count("tenant-a", "Lead", "L9") == 1


async def test_one_decision_for_a_batch_lets_every_branch_go_on(stack: Stack) -> None:
    for lead in ("L7", "L8", "L9"):
        await stack.crm.seed("tenant-a", "Lead", lead, {"Region": "emea", "Status": "new"})
    stack.runtime.register(moves_graph())
    parked = await stack.runtime.run("moves", {"leads": ["L7", "L8", "L9"]}, scope=A)

    decided = await stack.plane.approvals.decide_batch("region-moves", scope=approver(), approve=True)

    assert len(decided) == 3
    assert await stack.runtime.drain() == 1  # one execution continues all three branches
    final = await stack.runtime.get(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert sorted(final.state["outcomes"]) == ["L7:succeeded", "L8:succeeded", "L9:succeeded"]
    assert sum([await stack.crm.write_count("tenant-a", "Lead", lead) for lead in ("L7", "L8", "L9")]) == 3


async def test_a_rejection_wakes_the_run_with_the_reason(stack: Stack) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)
    (request,) = await stack.plane.approvals.inbox(approver())

    await stack.plane.approvals.reject(request.approval_id, scope=approver(), comment="wrong region")
    await stack.runtime.drain()

    final = await stack.runtime.get(parked.run_id)
    assert final.status is RunStatus.COMPLETED and final.result is not None
    assert (final.result["outcome"], final.result["reasons"]) == (
        "rejected",
        ["rejected by dana: wrong region"],
    )
    assert await stack.crm.write_count() == 0


@pytest.mark.parametrize("noticed_by", ["the run's own timer", "the sweeper"])
async def test_an_approval_nobody_answers_expires_and_the_run_goes_on(
    stack: Stack, fake_clock: FakeClock, noticed_by: str
) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)
    (request,) = await stack.plane.approvals.inbox(approver())

    fake_clock.advance(DAY + 1)
    if noticed_by == "the sweeper":
        assert (await stack.plane.tick())["approvals_changed"] == 1
    await stack.runtime.drain()

    final = await stack.runtime.get(parked.run_id)
    assert final.status is RunStatus.COMPLETED and final.result is not None
    assert final.result["outcome"] == "expired"
    assert final.result["reasons"] == ["nobody decided on the approval request in time"]
    assert (await stack.plane.approvals.get(request.approval_id)).status is ApprovalStatus.EXPIRED
    assert await stack.crm.write_count() == 0


async def test_the_record_changing_while_a_person_thinks_asks_again(stack: Stack) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)
    (first,) = await stack.plane.approvals.inbox(approver())
    await stack.crm.human_edit("tenant-a", "Lead", "L1", {"Region": "amer"})

    await stack.plane.approvals.approve(first.approval_id, scope=approver())
    await stack.runtime.drain()

    # The yes was for emea -> apac. The run wakes, sees amer -> apac, and parks for a new decision.
    again = await stack.runtime.get(parked.run_id)
    (second,) = await stack.plane.approvals.inbox(approver())
    assert again.status is RunStatus.WAITING and second.approval_id != first.approval_id
    assert second.summary == "update Lead/L1 (Region: 'amer' -> 'apac')"
    assert await stack.crm.write_count() == 0

    await stack.plane.approvals.approve(second.approval_id, scope=approver())
    await stack.runtime.drain()

    final = await stack.runtime.get(parked.run_id)
    assert final.result is not None and final.result["outcome"] == "succeeded"
    assert await stack.crm.write_count() == 1


@pytest.mark.parametrize(
    ("fields", "outcome"),
    [(["Region", "Rating"], RunStatus.COMPLETED), (["Region", "Description"], RunStatus.WAITING)],
)
async def test_free_text_from_outside_the_tenant_puts_a_person_in_the_loop(
    stack: Stack, fields: list[str], outcome: RunStatus
) -> None:
    """The node does nothing special: the runtime tracks what it read, and policy sees it."""
    run = await stack.runtime.run("assign", {"lead_id": "L1", "read": fields}, scope=A)

    assert run.status is outcome
    inbox = await stack.plane.approvals.inbox(approver())
    if outcome is RunStatus.COMPLETED:
        assert inbox == [] and await stack.crm.write_count() == 1
        return
    (request,) = inbox
    assert request.reasons == ["free text from outside the tenant influenced this change"]
    assert request.provenance["has_untrusted_text"] is True
    assert "crm:Lead/L1#Description" in request.provenance["sources"]
    assert await stack.crm.write_count() == 0


# -- crashes ---------------------------------------------------------------------------------------------------

CRASH_POINTS = [
    "actions.after_reserve",  # holds its place under the caps; nothing sent
    "actions.before_write",  # claimed the write; nothing sent
    "actions.after_write",  # the CRM has the write; the ledger does not know
    "actions.after_ledger_written",  # the ledger knows; not yet read back
    "runtime.after_action_submitted",  # the plane is done; the run's journal does not know
    "runtime.after_call_completed",  # the journal knows; the step was not finished
]

TARGETS = {
    "keys and lookup": ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
    ),
    "keys, no lookup": ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=True, version_kind="counter"
    ),
    "versions only": ConnectorCapabilities(conditional_writes=True, version_kind="counter"),
    "no safety features": ConnectorCapabilities(version_kind="counter"),
}


@pytest.mark.crash
@pytest.mark.parametrize("target", list(TARGETS))
@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_crash_mid_run_resume_exactly_one_write(
    make_stack: StackFactory, point: str, target: str
) -> None:
    stack = await make_stack(capabilities=TARGETS[target])
    record = await stack.runtime.start("rate", {"lead_id": "L1"}, scope=A)

    crash_at(point)
    with pytest.raises(SimulatedCrash):
        await stack.runtime.drive(record.run_id)
    final = await resume_after_crash(stack.runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    assert await rating(stack.crm) == "hot"
    assert len(await stack.crm.writes("tenant-a", "Lead", "L1")) == 1
    trace = await stack.runtime.trace(record.run_id)
    (action,) = trace.actions()
    ledger = await stack.plane.get(action.action_id)
    assert ledger.state is ActionState.SUCCEEDED
    # An attempt that died before it sent anything still counts, so a write that keeps
    # killing its worker runs out of attempts instead of looping for ever.
    assert ledger.attempts == (2 if point == "actions.before_write" else 1)
    assert len(await stack.plane.list_actions(scope=A)) == 1


@pytest.mark.crash
@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_crash_after_an_approval_resume_exactly_one_write(stack: Stack, point: str) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)
    (request,) = await stack.plane.approvals.inbox(approver())
    await stack.plane.approvals.approve(request.approval_id, scope=approver())

    crash_at(point)
    with pytest.raises(SimulatedCrash):
        await stack.runtime.drive(parked.run_id)
    final = await resume_after_crash(stack.runtime, parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    assert len(await stack.crm.writes("tenant-a", "Lead", "L1")) == 1
    assert len(await stack.plane.approvals.for_action(request.action_id)) == 1  # nobody was asked twice


@pytest.mark.crash
async def test_a_worker_that_keeps_dying_still_writes_once(stack: Stack) -> None:
    record = await stack.runtime.start("rate", {"lead_id": "L1"}, scope=A)

    for point in CRASH_POINTS:
        crash_at(point)
        try:
            await resume_after_crash_armed(stack.runtime, record.run_id)
        except SimulatedCrash:
            continue
    final = await resume_after_crash(stack.runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    assert len(await stack.crm.writes("tenant-a", "Lead", "L1")) == 1


@pytest.mark.crash
async def test_a_write_that_keeps_killing_its_worker_runs_out_of_attempts(make_stack: StackFactory) -> None:
    """A write has its own limit, and the node hears of it. The limit of the run is not reached."""
    stack = await make_stack(max_run_restarts=2)
    record = await stack.runtime.start("rate", {"lead_id": "L1"}, scope=A)

    for _ in range(stack.plane.settings.max_attempts):
        crash_at("actions.before_write")
        with pytest.raises(SimulatedCrash):
            await resume_after_crash_armed(stack.runtime, record.run_id)
    final = await resume_after_crash(stack.runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "failed"
    assert final.result["reasons"] == ["the write did not go through in 4 attempts"]
    assert await stack.crm.writes("tenant-a", "Lead", "L1") == []


@pytest.mark.crash
async def test_a_policy_that_keeps_killing_its_worker_fails_the_run(stack: Stack) -> None:
    class DeadlyPolicy:
        name = "deadly"
        asked = 0

        async def decide(self, request: Any) -> Any:
            self.asked += 1
            raise SimulatedCrash("in the policy")

    policy = stack.plane.policy = DeadlyPolicy()  # type: ignore[assignment]
    record = await stack.runtime.start("rate", {"lead_id": "L1"}, scope=A)

    for _ in range(stack.runtime.settings.max_run_restarts):
        with pytest.raises(SimulatedCrash):
            await resume_after_crash(stack.runtime, record.run_id)
    final = await resume_after_crash(stack.runtime, record.run_id)

    assert final.status is RunStatus.FAILED
    assert final.error is not None and final.error["type"] == "WorkerCrashLoop"
    assert policy.asked == 5
    assert await stack.crm.writes("tenant-a", "Lead", "L1") == []


async def resume_after_crash_armed(runtime: Runtime, run_id: str) -> Any:
    """Like ``resume_after_crash``, but leaves the next crash point armed."""
    clock = runtime.clock
    assert isinstance(clock, FakeClock)
    clock.advance(runtime.settings.lease_seconds + 1)
    return await runtime.drive(run_id)


@pytest.mark.crash
async def test_two_writes_in_one_step_are_each_made_once(make_stack: StackFactory) -> None:
    stack = await make_stack()

    async def rate_two(ctx: Context, state: State) -> dict[str, Any]:
        first = await ctx.propose("lead.set_rating", {"lead_id": "L1", "rating": "hot"})
        second = await ctx.propose("lead.set_rating", {"lead_id": "L2", "rating": "hot"})
        return {"reasons": [first.status.value, second.status.value]}

    stack.runtime.register(flow("rate_two", rate_two))
    record = await stack.runtime.start("rate_two", {}, scope=A)

    crash_at("actions.after_write", on_hit=2)  # the first write is done and journaled, the second half done
    with pytest.raises(SimulatedCrash):
        await stack.runtime.drive(record.run_id)
    final = await resume_after_crash(stack.runtime, record.run_id)

    assert final.result is not None and final.result["reasons"] == ["succeeded", "succeeded"]
    assert await stack.crm.write_count("tenant-a", "Lead", "L1") == 1
    assert await stack.crm.write_count("tenant-a", "Lead", "L2") == 1
    assert len(await stack.plane.list_actions(scope=A)) == 2


# -- failures of the target ----------------------------------------------------------------------------------


async def test_a_short_outage_is_ridden_out_inside_the_step(stack: Stack, fake_clock: FakeClock) -> None:
    await stack.crm.inject("transient_error", operation="update")
    started = fake_clock.now()

    record = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["outcome"] == "succeeded"
    assert 0.5 < fake_clock.now() - started <= 2.0  # one short backoff, slept in place
    trace = await stack.runtime.trace(record.run_id)
    assert trace.events_of("run.parked") == []
    (action,) = trace.actions()
    assert action.attempts == 2 and await stack.crm.write_count() == 1
    assert "transient_error" in [event.payload["stage"] for event in trace.action_stages()]


async def test_a_rate_limit_parks_the_run_until_the_target_is_ready(
    stack: Stack, fake_clock: FakeClock
) -> None:
    await stack.crm.inject("rate_limit", operation="update", retry_after=120)

    parked = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A)

    assert parked.status is RunStatus.WAITING and parked.wake_at == fake_clock.now() + 120
    assert await stack.runtime.drain() == 0 and await stack.crm.write_count() == 0

    fake_clock.advance(121)
    assert await stack.runtime.drain() == 1

    final = await stack.runtime.get(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    (action,) = (await stack.runtime.trace(parked.run_id)).actions()
    assert action.attempts == 1 and await stack.crm.write_count() == 1  # a refused request is not an attempt


async def test_a_lost_response_is_looked_up_not_repeated(stack: Stack, fake_clock: FakeClock) -> None:
    await stack.crm.inject("lost_response", operation="update")

    record = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["outcome"] == "succeeded"
    assert len(await stack.crm.writes("tenant-a", "Lead", "L1", include_replays=True)) == 1
    stages = [event.payload["stage"] for event in (await stack.runtime.trace(record.run_id)).action_stages()]
    assert stages[-3:] == ["uncertain", "reconciled", "verified"]


async def test_a_write_the_target_rejects_fails_the_action_not_the_run(make_stack: StackFactory) -> None:
    stack = await make_stack()
    await stack.crm.inject("permanent_error", operation="update", message="record is locked")

    record = await stack.runtime.run("rate", {"lead_id": "L1"}, scope=A)

    assert record.status is RunStatus.COMPLETED and record.result is not None
    assert record.result["outcome"] == "failed"
    assert record.result["reasons"] == ["the target rejected the write: crm: simulated 400, record is locked"]
    assert await stack.crm.write_count() == 0


# -- agents ----------------------------------------------------------------------------------------------------


async def test_an_agent_proposes_through_a_typed_tool_and_learns_from_a_refusal(
    make_stack: StackFactory,
) -> None:
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=[
                    tool_call(
                        "propose_lead__set_rating",
                        {"lead_id": "L1", "rating": "scorching", "rationale": "They asked for pricing."},
                        id="call_1",
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    tool_call(
                        "propose_lead__set_rating",
                        {"lead_id": "L1", "rating": "hot", "rationale": "They asked for pricing."},
                        id="call_2",
                    )
                ]
            ),
            "Rated hot.",
        ]
    )
    stack = await make_stack(model=model)
    agent = Agent("rater", instructions="Rate the lead.", actions=["lead.set_rating"], output_key="result")
    graph = Graph("rate_by_agent", State)
    graph.add_node(agent)
    graph.add_edge(START, "rater")
    graph.add_edge("rater", END)
    stack.runtime.register(graph)

    record = await stack.runtime.run("rate_by_agent", {"lead_id": "L1"}, scope=A)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["result"] == "Rated hot."
    assert await rating(stack.crm) == "hot" and await stack.crm.write_count() == 1

    # The model was offered the action as a tool, with the schema of its parameters.
    (offered,) = [tool for tool in model.calls[0].tools if tool.name == "propose_lead__set_rating"]
    assert "Rate the lead hot, warm or cold." in offered.description
    assert {"lead_id", "rating"} <= set(offered.parameters["properties"])
    # It was told why its first proposal was refused, and tried again.
    refusal = model.calls[1].messages[-1]
    assert "invalid" in str(refusal.content) and "scorching" in str(refusal.content)
    statuses = [action.status for action in (await stack.runtime.trace(record.run_id)).actions()]
    assert statuses == [ActionStatus.INVALID, ActionStatus.SUCCEEDED]
    written = [a for a in await stack.plane.list_actions(scope=A) if a.state is ActionState.SUCCEEDED]
    assert [a.proposal.rationale for a in written] == ["They asked for pricing."]
    assert written[0].proposal.proposed_by == "rater"


# -- runs that end while an action waits -------------------------------------------------------------------------


async def test_cancelling_a_run_takes_its_request_out_of_the_inbox(
    stack: Stack, fake_clock: FakeClock
) -> None:
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A)
    (request,) = await stack.plane.approvals.inbox(approver())

    assert await stack.runtime.cancel(parked.run_id)
    assert (await stack.runtime.get(parked.run_id)).status is RunStatus.CANCELLED
    fake_clock.advance(301)
    report = await stack.plane.tick()

    assert report["actions_cancelled"] == 1
    assert await stack.plane.approvals.inbox(approver()) == []
    assert (await stack.plane.approvals.get(request.approval_id)).status is ApprovalStatus.VOID
    ledger = await stack.plane.get(request.action_id)
    assert ledger.state is ActionState.CANCELLED
    assert ledger.reasons == ["the run that proposed this action ended (cancelled); nothing was written"]
    assert await stack.crm.write_count() == 0


async def test_a_failed_run_that_is_retried_picks_its_action_up_again(
    make_stack: StackFactory, fake_clock: FakeClock
) -> None:
    stack = await make_stack()
    broken = {"on": True}

    async def split(ctx: Context, state: State) -> dict[str, Any]:
        return {}

    async def check(ctx: Context, state: State) -> dict[str, Any]:
        if broken["on"]:
            raise PermanentError("the enrichment service is down")
        return {}

    async def join(ctx: Context, state: State) -> dict[str, Any]:
        return {"result": "done"}

    graph = Graph("move_and_check", State)
    graph.add_node("split", split)
    graph.add_node("move", move)
    graph.add_node("check", check)
    graph.add_node("join", join)
    graph.add_edge(START, "split")
    graph.add_edge("split", "move")
    graph.add_edge("split", "check")
    graph.add_edge(["move", "check"], "join")
    graph.add_edge("join", END)
    stack.runtime.register(graph)

    failed = await stack.runtime.run("move_and_check", {"lead_id": "L1"}, scope=A)
    assert failed.status is RunStatus.FAILED and failed.error is not None and failed.error["node"] == "check"
    (request,) = await stack.plane.approvals.inbox(approver())

    # The approver says yes to a change whose run has failed. Nothing is written for a dead run.
    await stack.plane.approvals.approve(request.approval_id, scope=approver())
    fake_clock.advance(301)
    assert (await stack.plane.tick())["actions_cancelled"] == 1
    assert await stack.runtime.drain() == 0 and await stack.crm.write_count() == 0

    # An operator fixes the other branch and retries the run. The yes still stands for the same diff.
    broken["on"] = False
    assert await stack.runtime.retry(failed.run_id)
    final = await stack.runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["outcome"] == "succeeded"
    assert await stack.crm.write_count("tenant-a", "Lead", "L1") == 1
    assert len(await stack.plane.approvals.for_action(request.action_id)) == 1
    assert len(await stack.plane.list_actions(scope=A)) == 1


async def test_a_run_moved_to_a_version_that_renames_its_node_asks_again_and_writes_once(
    stack: Stack, fake_clock: FakeClock
) -> None:
    renamed = Graph("move", State, version="2")
    renamed.add_node("move_region", move)
    renamed.add_edge(START, "move_region")
    renamed.add_edge("move_region", END)
    stack.runtime.register(renamed)
    parked = await stack.runtime.run("move", {"lead_id": "L1"}, scope=A, version="1")
    (first,) = await stack.plane.approvals.inbox(approver())

    await stack.runtime.migrate_run(parked.run_id, "2", node_map={"work": "move_region"})
    await stack.plane.approvals.approve(first.approval_id, scope=approver())
    waiting = await stack.runtime.drive(parked.run_id)

    # The calls of a node are filed under its name, so under a new name it proposes again.
    (second,) = await stack.plane.approvals.inbox(approver())
    assert waiting.status is RunStatus.WAITING and second.action_id != first.action_id
    assert await stack.crm.write_count() == 0

    await stack.plane.approvals.approve(second.approval_id, scope=approver())
    final = await stack.runtime.drive(parked.run_id)
    assert final.status is RunStatus.COMPLETED and await stack.crm.write_count() == 1

    # The first action has a yes, but no run comes back for it. It is set aside, not written.
    fake_clock.advance(301)
    assert (await stack.plane.tick())["actions_cancelled"] == 1
    ledger = await stack.plane.get(first.action_id)
    assert ledger.state is ActionState.CANCELLED
    assert ledger.reasons == ["the run that proposed this action ended (completed); nothing was written"]
    assert await stack.crm.write_count() == 1
