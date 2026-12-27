"""Writes whose answer is lost or slow: what the ledger says about them, and who holds them meanwhile."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, PlaneSettings, Write
from honeyguide.actions.plane import IN_FLIGHT, BlastRadius
from honeyguide.actions.testing import approver
from honeyguide.core import ActionStatus, ConnectorCapabilities, RunStatus, Scope, WriteReceipt
from honeyguide.core.actions import ActionOrigin, ActionProposal
from honeyguide.core.clock import FakeClock, SystemClock
from honeyguide.core.db import Database
from honeyguide.core.errors import PermanentError, TransientError, UncertainOutcomeError

LOST = UncertainOutcomeError("the connection dropped after sending")
MAYBE = (
    "an earlier attempt may have gone through all the same: its answer was lost, and the target offers no way "
    "to check; look at the target and resolve this action"
)
PAYOUT = {"account": "acct-1", "cents": 500}


class Payout(BaseModel):
    account: str
    cents: int


class Payments:
    """An API that takes calls with an idempotency key and answers them as told, one after the other."""

    name = "payments"

    def __init__(self, *outcomes: Exception | Callable[[], Any] | None, keys: bool = True) -> None:
        self.capabilities = ConnectorCapabilities(idempotency_keys=keys)
        self.outcomes = list(outcomes)
        self.keys: list[str | None] = []

    async def call(
        self, scope: Scope, operation: str, arguments: Any, *, idempotency_key: str | None = None
    ) -> WriteReceipt:
        self.keys.append(idempotency_key)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            await outcome()
        return WriteReceipt(object_type=operation, id="", version="", output={"ok": True})

    def object_spec(self, object_type: str) -> None:
        return None

    async def read(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a call is never read back")

    query = update = create = find_by_idempotency_key = read


async def payments_plane(
    db: Database, payments: Payments, *, risk: str = "low", clock: Any = None, **settings: Any
) -> ActionPlane:
    registry = ActionRegistry()

    @registry.action("payments.payout", connector="payments", object_type="payout", risk=risk)
    def payout(p: Payout) -> Write:
        """Pay money out to an account."""
        return Write.call({"account": p.account, "cents": p.cents})

    plane = ActionPlane(
        db,
        registry=registry,
        connectors={"payments": payments},  # type: ignore[dict-item]
        clock=clock or FakeClock(),
        settings=PlaneSettings(**settings),
    )
    await plane.migrate()
    return plane


async def pay(plane: ActionPlane, scope: Scope, key: str = "k") -> Any:
    return await plane.propose("payments.payout", PAYOUT, scope=scope, idempotency_key=key)


async def settle(plane: ActionPlane, result: Any) -> Any:
    clock = plane.clock
    assert isinstance(clock, FakeClock)
    for _ in range(20):
        if result.terminal:
            return result
        clock.advance(60)
        result = await plane.resume(result.action_id)
    return result


# -- an attempt that may have gone through ---------------------------------------------------------------


async def test_a_call_whose_answers_are_all_lost_ends_with_a_person_not_as_failed(
    db: Database, scope: Scope
) -> None:
    payments = Payments(LOST, LOST, LOST, LOST)
    plane = await payments_plane(db, payments)

    result = await settle(plane, await pay(plane, scope))

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == ["the call did not go through in 4 attempts", MAYBE]
    assert payments.keys == [result.action_id] * 4  # the same key each time


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PermanentError("the account is closed"), "the target rejected the call: the account is closed"),
        (TransientError("503"), "the call failed 2 times, last with: 503"),
    ],
    ids=["refused", "not made"],
)
async def test_a_later_attempt_that_was_not_made_says_nothing_about_the_first(
    db: Database, scope: Scope, error: Exception, reason: str
) -> None:
    plane = await payments_plane(db, Payments(LOST, error), max_attempts=2)

    result = await pay(plane, scope)

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [reason, MAYBE]


async def test_a_kill_switch_does_not_turn_a_lost_answer_into_a_write_that_was_not_made(
    db: Database, scope: Scope
) -> None:
    plane = await payments_plane(db, payments := Payments())

    async def engage_and_drop() -> None:
        await plane.controls.engage("global", reason="incident")
        raise LOST

    payments.outcomes = [engage_and_drop]

    result = await pay(plane, scope)

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == ["kill switch global is engaged: incident", MAYBE]
    assert len(payments.keys) == 1


async def test_a_cap_does_not_turn_a_lost_answer_into_a_write_that_was_not_made(
    db: Database, scope: Scope
) -> None:
    plane = await payments_plane(db, Payments(LOST, LOST), blast_radius=BlastRadius(tenant_per_hour=1))
    assert isinstance(plane.clock, FakeClock)
    waiting = await pay(plane, scope)
    assert waiting.status is ActionStatus.PENDING_RETRY  # and gave its place under the cap back
    assert (await pay(plane, scope, "another")).status is ActionStatus.SUCCEEDED

    plane.clock.advance(2)
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [
        "blast-radius cap: the tenant made 1 writes in the last hour (limit 1)",
        MAYBE,
    ]


async def test_an_action_of_a_run_that_ended_is_not_set_aside_while_it_may_have_been_made(
    db: Database, scope: Scope, signaller: Any
) -> None:
    payments = Payments(LOST, LOST)
    plane = await payments_plane(db, payments)
    plane.connect(signaller)
    assert isinstance(plane.clock, FakeClock)
    proposal = ActionProposal(action="payments.payout", params=PAYOUT)
    result = await plane.submit(
        proposal, scope=scope, action_id="act-1", origin=ActionOrigin(run_id="run-1", workflow="w")
    )
    assert result.status is ActionStatus.PENDING_RETRY  # the third attempt has to wait a little

    signaller.ended["run-1"] = RunStatus.FAILED
    plane.clock.advance(plane.settings.orphan_seconds + 1)
    await plane.tick()

    record = await plane.get("act-1")
    assert record.state is ActionState.NEEDS_HUMAN
    assert record.reasons == ["the run that proposed this action ended (failed)", MAYBE]


async def test_a_call_that_goes_through_after_lost_answers_is_made_and_keeps_no_error(
    db: Database, scope: Scope
) -> None:
    plane = await payments_plane(db, Payments(LOST, LOST))

    result = await settle(plane, await pay(plane, scope))

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 3
    assert result.reasons == []


async def test_the_first_lost_answer_is_tried_again_at_once_and_later_ones_after_a_pause(
    db: Database, scope: Scope
) -> None:
    plane = await payments_plane(db, payments := Payments(LOST, LOST, LOST))
    assert isinstance(plane.clock, FakeClock)
    start = plane.clock.now()

    waiting = await pay(plane, scope)

    assert waiting.status is ActionStatus.PENDING_RETRY and len(payments.keys) == 2
    assert waiting.retry_after is not None and start + 0.9 <= waiting.retry_after <= start + 1.1
    assert waiting.reasons == [
        "it may have been made already: waiting to retry after attempts that got no answer"
    ]
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.PENDING_RETRY
    assert await plane.tick() and len(payments.keys) == 2  # the housekeeping waits as well
    plane.clock.advance(1.2)
    await plane.tick()
    assert len(payments.keys) == 3


async def test_a_person_is_told_what_went_wrong(db: Database, scope: Scope) -> None:
    """The error of the attempt is in the action's reasons, not only in its history."""
    unknown = (
        "it is not known whether the call to payout was run, and the target offers no way to check; "
        "look at the target and resolve this action"
    )

    async def too_slow() -> None:
        await asyncio.sleep(5)

    for number, (outcome, why) in enumerate(
        [
            (LOST, "the connection dropped after sending"),
            (OSError("no route to host"), "the call raised OSError: no route to host"),
            (KeyError("id"), "the call raised KeyError: 'id'"),
            (too_slow, "the call got no answer within 0.05 seconds"),
        ]
    ):
        plane = await payments_plane(db, Payments(outcome, keys=False), write_timeout=0.05)
        result = await pay(plane, scope, f"k{number}")
        assert result.status is ActionStatus.NEEDS_HUMAN
        assert result.reasons == [unknown, why]


# -- writes that take long ---------------------------------------------------------------------------------


async def test_a_write_without_a_time_limit_keeps_its_claim_for_as_long_as_it_takes(
    db: Database, scope: Scope
) -> None:
    async def slow() -> None:
        await asyncio.sleep(1.2)

    payments = Payments(slow)
    settings = {"claim_seconds": 0.3, "write_timeout": None}
    plane = await payments_plane(db, payments, clock=SystemClock(), **settings)
    other = await payments_plane(db, payments, clock=SystemClock(), **settings)

    writing = asyncio.create_task(pay(plane, scope))
    seen = []
    for _ in range(10):
        await asyncio.sleep(0.1)
        await other.tick()
        seen.append(await pay(other, scope))  # the same request, in another process
    result = await writing

    assert result.status is ActionStatus.SUCCEEDED and result.attempts == 1
    assert payments.keys == [result.action_id]
    assert {(waiting.status, tuple(waiting.reasons)) for waiting in seen} == {
        (ActionStatus.PENDING_RETRY, (IN_FLIGHT,))
    }
    assert "claim_expired" not in [event.stage for event in await plane.history(result.action_id)]


async def test_a_claim_is_renewed_only_by_the_worker_that_holds_it(db: Database, scope: Scope) -> None:
    plane = await payments_plane(db, payments := Payments(), write_timeout=None)
    held: list[bool] = []

    async def look() -> None:
        (record,) = await plane.ledger.in_states([ActionState.EXECUTING])
        assert record.claim_owner is not None and record.claim_expires_at is not None
        later = record.claim_expires_at + 60
        held.append(await plane.ledger.renew_claim(record.action_id, "someone else", later))
        held.append(await plane.ledger.renew_claim(record.action_id, record.claim_owner, later))
        assert (await plane.get(record.action_id)).claim_expires_at == later

    payments.outcomes = [look]
    result = await pay(plane, scope)
    held.append(await plane.ledger.renew_claim(result.action_id, "someone else", 0.0))

    assert result.status is ActionStatus.SUCCEEDED
    assert held == [False, True, False]


# -- shadow mode that is turned on later ---------------------------------------------------------------------


async def test_an_approved_action_is_not_written_once_shadow_mode_is_on(db: Database, scope: Scope) -> None:
    clock = FakeClock()
    live = await payments_plane(db, payments := Payments(), risk="high", clock=clock)
    waiting = await pay(live, scope)
    assert waiting.approval_id is not None
    await live.approvals.approve(waiting.approval_id, scope=approver())

    shadow = await payments_plane(db, payments, risk="high", clock=clock, shadow=True)
    await shadow.tick()

    record = await shadow.get(waiting.action_id)
    assert record.state is ActionState.SHADOWED
    assert record.reasons == ["shadow mode: would be written"]
    assert payments.keys == []


async def test_a_write_waiting_to_be_sent_again_is_not_sent_once_shadow_mode_is_on(
    db: Database, scope: Scope
) -> None:
    clock = FakeClock()
    live = await payments_plane(db, payments := Payments(TransientError("503")), clock=clock)
    waiting = await pay(live, scope)
    assert (await live.get(waiting.action_id)).state is ActionState.RESERVED

    clock.advance(60)
    shadow = await payments_plane(db, payments, clock=clock, shadow=True)
    result = await shadow.resume(waiting.action_id)

    assert result.status is ActionStatus.SHADOWED
    assert len(payments.keys) == 1


# -- finding the same request ---------------------------------------------------------------------------------


async def test_the_ledger_finds_the_actions_that_ask_for_exactly_the_same(db: Database, scope: Scope) -> None:
    clock = FakeClock()
    plane = await payments_plane(db, Payments(), risk="high", clock=clock)
    first = await pay(plane, scope, "one")
    clock.advance(10)
    second = await pay(plane, scope, "two")
    await pay(plane, Scope(tenant_id="tenant-b", principal=scope.principal), "three")
    await plane.propose("payments.payout", {**PAYOUT, "cents": 1}, scope=scope, idempotency_key="four")
    same = (await plane.get(first.action_id)).proposal_hash
    waiting = [ActionState.AWAITING_APPROVAL]

    found = await plane.ledger.same_proposals(tenant_id=scope.tenant_id, proposal_hash=same, states=waiting)
    recent = await plane.ledger.same_proposals(
        tenant_id=scope.tenant_id, proposal_hash=same, states=waiting, updated_after=clock.now() - 5
    )
    made = await plane.ledger.same_proposals(
        tenant_id=scope.tenant_id, proposal_hash=same, states=[ActionState.SUCCEEDED]
    )

    now = clock.now()
    assert found == [(second.action_id, now), (first.action_id, now - 10)]
    assert recent == [(second.action_id, now)]
    assert made == []


async def test_looking_for_the_same_request_reads_no_others(
    db: Database, scope: Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many actions the ledger holds."""
    if db.dialect != "sqlite":
        pytest.skip("it asks SQLite how it runs the query")
    plane = await payments_plane(db, Payments())
    asked: list[tuple[str, Any]] = []
    fetch_all = db.fetch_all

    async def spy(sql: str, params: Any = None) -> Any:
        asked.append((sql, params))
        return await fetch_all(sql, params)

    monkeypatch.setattr(db, "fetch_all", spy)
    for since in (None, 1.0):
        await plane.ledger.same_proposals(
            tenant_id=scope.tenant_id, proposal_hash="h", states=list(ActionState), updated_after=since
        )
    for sql, params in asked:
        (step,) = await fetch_all(f"EXPLAIN QUERY PLAN {sql}", params)
        assert "USING INDEX hg_actions_proposal (tenant_id=? AND proposal_hash=?)" in step["detail"]
    assert len(asked) == 2
