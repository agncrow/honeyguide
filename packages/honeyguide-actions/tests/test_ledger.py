"""The ledger: one row per action, moved only by compare-and-set, with an append-only stage log."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from honeyguide.actions import (
    ACTION_MIGRATIONS,
    ActionRecord,
    ActionState,
    Ledger,
    proposal_fingerprint,
)
from honeyguide.core import (
    ActionDiff,
    ActionOrigin,
    ActionProposal,
    ActionStatus,
    FieldChange,
    PolicyDecision,
    PolicyEffect,
    Provenance,
    RiskClass,
    Scope,
    TrustLevel,
    WriteReceipt,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, migrate
from honeyguide.core.errors import NotFoundError

DIFF = ActionDiff(
    connector="crm",
    object_type="Lead",
    record_id="L1",
    record_version="1",
    changes=(FieldChange(field="OwnerId", before=None, after="u1"),),
)


@pytest.fixture
async def ledger(db: Database, fake_clock: FakeClock) -> Ledger:
    await migrate(db, ACTION_MIGRATIONS)
    return Ledger(db, fake_clock)


def proposal(owner: str = "u1", **extra: Any) -> ActionProposal:
    return ActionProposal(action="lead.assign_owner", params={"lead_id": "L1", "owner_id": owner}, **extra)


async def new_action(
    ledger: Ledger, action_id: str = "act_1", *, scope: Scope | None = None, **options: Any
) -> ActionRecord:
    options.setdefault("origin", ActionOrigin(run_id="run-1", workflow="routing"))
    options.setdefault("proposal", proposal())
    record, _ = await ledger.create(
        action_id=action_id,
        scope=scope or Scope.system("tenant-a"),
        connector="crm",
        object_type="Lead",
        risk=RiskClass.MEDIUM,
        **options,
    )
    return record


async def reserve(ledger: Ledger, record: ActionRecord) -> ActionRecord:
    ready = await ledger.transition(record, ActionState.READY)
    assert ready is not None
    reserved = await ledger.transition(ready, ActionState.RESERVED, reserved_at=ledger.clock.now())
    assert reserved is not None
    return reserved


# -- creating --------------------------------------------------------------------------------------------


async def test_an_action_is_recorded_once_under_its_id(ledger: Ledger, fake_clock: FakeClock) -> None:
    web_form = Provenance.single("crm:Lead/L1#Description", TrustLevel.EXTERNAL)
    first, created = await ledger.create(
        action_id="act_1",
        scope=Scope.system("tenant-a").for_account("acct-9"),
        proposal=proposal(rationale="Best fit.", provenance=web_form, proposed_by="assigner"),
        origin=ActionOrigin(run_id="run-1", workflow="routing", node="assigner", mode="shadow"),
        connector="crm",
        object_type="Lead",
        risk=RiskClass.MEDIUM,
    )
    again, created_again = await ledger.create(
        action_id="act_1", scope=Scope.system("tenant-a"), proposal=proposal("u2"), origin=ActionOrigin()
    )

    assert created and not created_again
    assert again == first
    assert first.state is ActionState.PROPOSED and not first.terminal
    assert (first.tenant_id, first.account_id, first.principal.id) == ("tenant-a", "acct-9", "system")
    assert (first.action, first.connector, first.object_type, first.risk) == (
        "lead.assign_owner",
        "crm",
        "Lead",
        RiskClass.MEDIUM,
    )
    assert (first.run_id, first.workflow, first.mode, first.origin.node) == (
        "run-1",
        "routing",
        "shadow",
        "assigner",
    )
    assert first.proposal.provenance == web_form and first.proposal.rationale == "Best fit."
    assert first.created_at == first.updated_at == fake_clock.now() and first.completed_at is None
    assert first.scope == Scope.system("tenant-a").for_account("acct-9")

    (event,) = await ledger.events("act_1")
    assert event.stage == "proposed" and event.ts == fake_clock.now()
    assert event.data["params"] == {"lead_id": "L1", "owner_id": "u1"}
    assert event.data["proposed_by"] == "assigner" and event.data["rationale"] == "Best fit."
    assert event.data["provenance"]["has_untrusted_text"] is True


async def test_an_action_can_be_recorded_as_already_finished(ledger: Ledger, fake_clock: FakeClock) -> None:
    record = await new_action(ledger, state=ActionState.INVALID, reasons=["no such action"])

    assert record.terminal and record.completed_at == fake_clock.now()
    assert record.reasons == ["no such action"]
    assert [event.stage for event in await ledger.events("act_1")] == ["invalid"]


async def test_only_one_of_two_workers_creates_the_row(ledger: Ledger) -> None:
    results = await asyncio.gather(*(new_action(ledger, "act_race") for _ in range(6)))

    assert len({record.created_at for record in results}) == 1
    assert len(await ledger.events("act_race")) == 1


def test_the_fingerprint_covers_the_request_and_not_its_context() -> None:
    plain = proposal()
    with_context = proposal(
        rationale="Because.", provenance=Provenance.single("doc:1", TrustLevel.EXTERNAL), proposed_by="agent"
    )

    assert proposal_fingerprint(plain) == proposal_fingerprint(with_context)
    assert proposal_fingerprint(plain) != proposal_fingerprint(proposal("u2"))
    other_action = ActionProposal(action="lead.other", params=plain.params)
    assert proposal_fingerprint(plain) != proposal_fingerprint(other_action)


# -- reading ---------------------------------------------------------------------------------------------


async def test_an_action_of_another_tenant_is_not_found(ledger: Ledger) -> None:
    await new_action(ledger)

    assert (await ledger.get("act_1", tenant_id="tenant-a")).action_id == "act_1"
    assert await ledger.find("act_404") is None
    with pytest.raises(NotFoundError):
        await ledger.get("act_1", tenant_id="tenant-b")
    with pytest.raises(NotFoundError):
        await ledger.get("act_404")


async def test_actions_are_listed_newest_first_with_filters(ledger: Ledger, fake_clock: FakeClock) -> None:
    first = await new_action(ledger, "act_1")
    fake_clock.advance(1)
    await new_action(ledger, "act_2", origin=ActionOrigin(run_id="run-2"))
    fake_clock.advance(1)
    await new_action(ledger, "act_3", proposal=ActionProposal(action="lead.set_rating", params={}))
    await new_action(ledger, "act_b", scope=Scope.system("tenant-b"))
    await ledger.transition(first, ActionState.DENIED)

    async def ids(**filters: Any) -> list[str]:
        return [record.action_id for record in await ledger.list_actions(tenant_id="tenant-a", **filters)]

    assert await ids() == ["act_3", "act_2", "act_1"]
    assert await ids(limit=2) == ["act_3", "act_2"]
    assert await ids(state="denied") == ["act_1"] and await ids(state=ActionState.PROPOSED) == [
        "act_3",
        "act_2",
    ]
    assert await ids(run_id="run-2") == ["act_2"]
    assert await ids(action="lead.set_rating") == ["act_3"]
    assert [r.action_id for r in await ledger.list_actions(tenant_id="tenant-b")] == ["act_b"]


# -- moving ----------------------------------------------------------------------------------------------


async def test_a_move_changes_the_row_and_logs_the_stage_together(
    ledger: Ledger, fake_clock: FakeClock
) -> None:
    record = await new_action(ledger)
    decision = PolicyDecision(effect=PolicyEffect.ALLOW, rule_ids=["leads"], engine="default")
    receipt = WriteReceipt(object_type="Lead", id="L1", version="2", changed_fields=["OwnerId"])
    fake_clock.advance(5)

    moved = await ledger.transition(
        record,
        ActionState.READY,
        data={"diff_hash": DIFF.hash},
        notes=[("validated", {"fields": ["OwnerId"]}), ("decided", {"effect": "allow"})],
        diff=DIFF,
        diff_hash=DIFF.hash,
        decision=decision,
        receipt=receipt,
        reasons=["checked"],
        resolution={"note": "n/a"},
        record_id="L1",
        attempts=2,
        ready_at=fake_clock.now(),
    )

    assert moved is not None and moved.state is ActionState.READY
    assert (moved.diff, moved.diff_hash, moved.decision, moved.receipt) == (
        DIFF,
        DIFF.hash,
        decision,
        receipt,
    )
    assert (moved.reasons, moved.resolution, moved.record_id, moved.attempts) == (
        ["checked"],
        {"note": "n/a"},
        "L1",
        2,
    )
    assert moved.updated_at == fake_clock.now() and moved.created_at == fake_clock.now() - 5
    assert moved.completed_at is None
    events = await ledger.events("act_1")
    assert [event.stage for event in events] == ["proposed", "validated", "decided", "ready"]
    assert events[-1].data == {"from": "proposed", "to": "ready", "diff_hash": DIFF.hash}
    assert [event.id for event in events] == sorted(event.id for event in events)


async def test_only_the_first_of_two_moves_from_the_same_state_happens(ledger: Ledger) -> None:
    record = await new_action(ledger)

    won = await ledger.transition(record, ActionState.READY, notes=[("decided", {"by": "first"})])
    lost = await ledger.transition(record, ActionState.DENIED, notes=[("decided", {"by": "second"})])

    assert won is not None and lost is None
    assert (await ledger.get("act_1")).state is ActionState.READY
    decided = [event.data for event in await ledger.events("act_1") if event.stage == "decided"]
    assert decided == [{"by": "first"}]  # the loser left no trace


async def test_concurrent_claims_are_won_by_exactly_one_worker(ledger: Ledger, fake_clock: FakeClock) -> None:
    reserved = await reserve(ledger, await new_action(ledger))

    claims = await asyncio.gather(
        *(
            ledger.transition(
                reserved,
                ActionState.EXECUTING,
                claim_owner=f"worker-{n}",
                claim_expires_at=fake_clock.now() + 30,
                attempts=1,
            )
            for n in range(8)
        )
    )

    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    assert (await ledger.get("act_1")).claim_owner == winners[0].claim_owner


async def test_a_guard_lets_only_the_owner_of_the_claim_finish_the_write(ledger: Ledger) -> None:
    reserved = await reserve(ledger, await new_action(ledger))
    executing = await ledger.transition(reserved, ActionState.EXECUTING, claim_owner="worker-a")
    assert executing is not None

    stranger = await ledger.transition(
        executing, ActionState.WRITTEN, guard={"claim_owner": "worker-b"}, claim_owner=None
    )
    owner = await ledger.transition(
        executing, ActionState.WRITTEN, guard={"claim_owner": "worker-a"}, claim_owner=None
    )

    assert stranger is None
    assert owner is not None and owner.state is ActionState.WRITTEN and owner.claim_owner is None


async def test_a_final_state_stamps_the_completion_time(ledger: Ledger, fake_clock: FakeClock) -> None:
    record = await new_action(ledger)
    fake_clock.advance(7)

    done = await ledger.transition(record, ActionState.NOOP)

    assert done is not None and done.terminal and done.completed_at == fake_clock.now()


async def test_unknown_columns_are_refused(ledger: Ledger) -> None:
    record = await new_action(ledger)

    with pytest.raises(ValueError, match="unknown ledger columns: \\['state_secret'\\]"):
        await ledger.transition(record, ActionState.READY, state_secret=1)
    with pytest.raises(ValueError, match="unknown ledger column in guard: tenant_id"):
        await ledger.transition(record, ActionState.READY, guard={"tenant_id": "tenant-a"})
    with pytest.raises(ValueError, match="unknown ledger columns"):
        await ledger.set_fields("act_1", tenant_id="tenant-b")


async def test_bookkeeping_fields_and_notes_do_not_change_the_state(
    ledger: Ledger, fake_clock: FakeClock
) -> None:
    record = await new_action(ledger)
    fake_clock.advance(3)

    await ledger.note("act_1", "resolved", {"by": "user:olga"})
    untouched = await ledger.get("act_1")
    await ledger.set_fields("act_1", compensated_by="act_2", resolution={"applied": True})
    await ledger.set_fields("act_1")
    updated = await ledger.get("act_1")

    assert untouched.updated_at == record.updated_at  # a note is not an update
    assert updated.state is ActionState.PROPOSED and updated.updated_at == fake_clock.now()
    assert (updated.compensated_by, updated.resolution) == ("act_2", {"applied": True})
    assert [event.stage for event in await ledger.events("act_1")] == ["proposed", "resolved"]


async def test_the_stage_log_cannot_be_rewritten(ledger: Ledger, db: Database) -> None:
    await new_action(ledger)

    with pytest.raises(Exception, match="append-only"):
        await db.execute("UPDATE hg_action_events SET stage = 'forged' WHERE action_id = 'act_1'")
    with pytest.raises(Exception, match="append-only"):
        await db.execute("DELETE FROM hg_action_events WHERE action_id = 'act_1'")
    assert [event.stage for event in await ledger.events("act_1")] == ["proposed"]


def test_ledger_states_map_to_what_the_agent_is_told() -> None:
    assert ActionState.AWAITING_APPROVAL.status is ActionStatus.AWAITING_APPROVAL
    for state in (
        ActionState.PROPOSED,
        ActionState.READY,
        ActionState.RESERVED,
        ActionState.EXECUTING,
        ActionState.WRITTEN,
        ActionState.UNCERTAIN,
    ):
        assert not state.terminal and state.status is ActionStatus.PENDING_RETRY
    for state in ActionState:
        if state.terminal:
            assert state.status.value == state.value and state.status.terminal
    assert sum(1 for state in ActionState if state.terminal) == 12


async def test_a_record_is_reported_to_the_agent_as_a_result(ledger: Ledger) -> None:
    record = await new_action(ledger)
    ready = await ledger.transition(record, ActionState.READY, diff=DIFF, retry_after=50.0, attempts=1)
    assert ready is not None

    as_is = ready.result()
    waiting = ready.result(status=ActionStatus.PENDING_RETRY, retry_after=99.0)

    assert (as_is.status, as_is.retry_after, as_is.attempts, as_is.diff) == (
        ActionStatus.PENDING_RETRY,
        50.0,
        1,
        DIFF,
    )
    assert waiting.retry_after == 99.0 and not waiting.shadow and waiting.action == "lead.assign_owner"


# -- sweeper queries -------------------------------------------------------------------------------------


async def test_the_sweeper_finds_actions_by_state_run_and_age(ledger: Ledger, fake_clock: FakeClock) -> None:
    old = await new_action(ledger, "act_old")
    await ledger.transition(old, ActionState.READY)
    fake_clock.advance(100)
    loose = await new_action(ledger, "act_loose", origin=ActionOrigin())
    await ledger.transition(loose, ActionState.READY)
    await new_action(ledger, "act_proposed")

    async def ids(**filters: Any) -> list[str]:
        return [r.action_id for r in await ledger.in_states([ActionState.READY], **filters)]

    assert await ids() == ["act_old", "act_loose"]  # oldest update first
    assert await ids(in_a_run=True) == ["act_old"] and await ids(in_a_run=False) == ["act_loose"]
    assert await ids(updated_before=fake_clock.now()) == ["act_old"]
    assert await ids(limit=1) == ["act_old"]


async def test_compensations_of_an_action_are_listed_oldest_first(
    ledger: Ledger, fake_clock: FakeClock
) -> None:
    await new_action(ledger, "act_1")
    await new_action(ledger, "undo_1", compensates="act_1")
    fake_clock.advance(1)
    await new_action(ledger, "undo_2", compensates="act_1")
    await new_action(ledger, "undo_other", compensates="act_9")

    assert [r.action_id for r in await ledger.compensations("act_1")] == ["undo_1", "undo_2"]
    assert await ledger.compensations("act_404") == []


# -- blast radius ----------------------------------------------------------------------------------------


async def test_the_blast_radius_counts_writes_made_or_possibly_made(
    ledger: Ledger, fake_clock: FakeClock
) -> None:
    async def action_in(state: ActionState, action_id: str, **options: Any) -> None:
        record = await reserve(ledger, await new_action(ledger, action_id, **options))
        if state is not ActionState.RESERVED:
            await ledger.transition(record, state)

    counted = [
        ActionState.RESERVED,
        ActionState.EXECUTING,
        ActionState.WRITTEN,
        ActionState.UNCERTAIN,
        ActionState.SUCCEEDED,
        ActionState.NEEDS_HUMAN,
    ]
    for number, state in enumerate(counted):
        await action_in(state, f"counted_{number}")
    for number, state in enumerate(
        [ActionState.FAILED, ActionState.CONFLICT, ActionState.BLOCKED, ActionState.READY]
    ):
        await action_in(state, f"not_counted_{number}")
    await new_action(ledger, "never_reserved")
    await action_in(
        ActionState.SUCCEEDED, "other_run", origin=ActionOrigin(run_id="run-2", workflow="routing")
    )
    await action_in(
        ActionState.SUCCEEDED, "other_workflow", origin=ActionOrigin(run_id="run-3", workflow="billing")
    )
    await action_in(ActionState.SUCCEEDED, "no_run", origin=ActionOrigin())
    await action_in(ActionState.SUCCEEDED, "other_tenant", scope=Scope.system("tenant-b"))

    radius = await ledger.blast_radius(tenant_id="tenant-a", workflow="routing", run_id="run-1")
    assert radius == {"tenant_last_hour": 9, "workflow_last_hour": 7, "run": 6}
    without_origin = await ledger.blast_radius(tenant_id="tenant-a", workflow=None, run_id=None)
    assert without_origin == {"tenant_last_hour": 9, "workflow_last_hour": 0, "run": 0}

    fake_clock.advance(3601)
    later = await ledger.blast_radius(tenant_id="tenant-a", workflow="routing", run_id="run-1")
    assert later == {"tenant_last_hour": 0, "workflow_last_hour": 0, "run": 6}  # a run's count never ages out
    short = await ledger.blast_radius(
        tenant_id="tenant-a", workflow="routing", run_id=None, window_seconds=7200
    )
    assert short["tenant_last_hour"] == 9


# -- throttles -------------------------------------------------------------------------------------------


async def test_a_throttle_holds_until_its_time_and_is_never_shortened(
    ledger: Ledger, fake_clock: FakeClock
) -> None:
    now = fake_clock.now()
    assert await ledger.throttled_until("tenant-a:crm") is None

    await ledger.throttle("tenant-a:crm", now + 30, "429")
    await ledger.throttle("tenant-a:crm", now + 10, "429 again")
    assert await ledger.throttled_until("tenant-a:crm") == now + 30
    assert await ledger.throttled_until("tenant-b:crm") is None

    await ledger.throttle("tenant-a:crm", now + 60, "429 once more")
    assert await ledger.throttled_until("tenant-a:crm") == now + 60
    fake_clock.advance(60)
    assert await ledger.throttled_until("tenant-a:crm") is None

    await ledger.throttle("tenant-a:crm", fake_clock.now() + 600)
    await ledger.clear_throttle("tenant-a:crm")
    assert await ledger.throttled_until("tenant-a:crm") is None
