"""The guards in front of every write: kill switches, blast-radius caps, throttles and the circuit breaker."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from honeyguide.actions import ActionPlane, ActionState, BlastRadius, PlaneSettings, SimulatedCrm
from honeyguide.core import ActionOrigin, ActionProposal, ActionStatus, BreakerConfig, ControlStore, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.controls import ControlRecord
from honeyguide.core.db import Database
from honeyguide.core.errors import RateLimitedError

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

HOT = {"lead_id": "L1", "rating": "hot"}


class CountingCrm(SimulatedCrm):
    """Counts the writes that reach the target, including those it rejects."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.update_calls = 0

    async def update(self, *args: Any, **kwargs: Any) -> Any:
        self.update_calls += 1
        return await super().update(*args, **kwargs)


class LateSwitch(ControlStore):
    """A kill switch that somebody engages just before the ``engage_on``-th check."""

    def __init__(self, db: Database, engage_on: int) -> None:
        super().__init__(db)
        self.engage_on = engage_on
        self.checks = 0

    async def engaged(self, keys: Sequence[str]) -> list[ControlRecord]:
        self.checks += 1
        if self.checks == self.engage_on:
            await self.engage("global", reason="stop everything", by="user:oncall")
        return await super().engaged(keys)


async def rate(plane: ActionPlane, scope: Scope, lead: str, rating: str, **options: Any) -> Any:
    options.setdefault("idempotency_key", f"rate-{lead}-{rating}")
    return await plane.propose("lead.set_rating", {"lead_id": lead, "rating": rating}, scope=scope, **options)


# -- kill switches ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "switch", ["global", "tenant:tenant-a", "connector:crm", "workflow:routing", "action:lead.set_rating"]
)
async def test_an_engaged_kill_switch_blocks_the_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, switch: str
) -> None:
    await plane.controls.engage(switch, reason="incident 42", by="user:oncall")

    result = await rate(plane, scope, "L1", "hot", workflow="routing")

    assert result.status is ActionStatus.BLOCKED and not result.ok
    assert result.reasons == [f"kill switch {switch} is engaged: incident 42"]
    assert result.diff is not None  # what would have been written is on record
    assert await world.write_count() == 0


async def test_a_kill_switch_for_something_else_does_not_block(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    for switch in ("tenant:tenant-b", "connector:erp", "workflow:billing", "action:lead.assign_owner"):
        await plane.controls.engage(switch)

    result = await rate(plane, scope, "L1", "hot", workflow="routing")

    assert result.status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


async def test_a_released_kill_switch_lets_new_actions_through(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await plane.controls.engage()
    blocked = await rate(plane, scope, "L1", "hot")
    await plane.controls.release()

    again = await plane.resume(blocked.action_id)
    fresh = await rate(plane, scope, "L1", "hot", idempotency_key="after-the-incident")

    assert again.status is ActionStatus.BLOCKED  # a blocked action stays blocked; the workflow decides
    assert fresh.status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 1


@pytest.mark.parametrize(("engage_on", "attempts"), [(2, 0), (3, 1)])
async def test_a_kill_switch_engaged_at_the_last_moment_still_stops_the_write(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, engage_on: int, attempts: int
) -> None:
    # The switch is checked when the action is ready, when it is reserved and right before the write.
    plane = await make_plane()
    plane.controls = LateSwitch(db, engage_on)

    result = await rate(plane, scope, "L1", "hot")

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == ["kill switch global is engaged: stop everything"]
    assert await world.write_count() == 0
    record = await plane.get(result.action_id)
    assert record.attempts == attempts and record.claim_owner is None


# -- blast radius -------------------------------------------------------------------------------------


async def test_a_run_cannot_change_more_records_than_its_cap(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(per_run=2)))

    async def in_run(run_id: str, number: int, lead: str, rating: str) -> Any:
        proposal = ActionProposal(action="lead.set_rating", params={"lead_id": lead, "rating": rating})
        origin = ActionOrigin(run_id=run_id, workflow="routing")
        return await plane.submit(proposal, scope=scope, action_id=f"{run_id}-{number}", origin=origin)

    first = await in_run("run-1", 0, "L1", "hot")
    second = await in_run("run-1", 1, "L2", "hot")
    third = await in_run("run-1", 2, "L1", "warm")
    other_run = await in_run("run-2", 0, "L1", "warm")

    assert [first.status, second.status] == [ActionStatus.SUCCEEDED, ActionStatus.SUCCEEDED]
    assert third.status is ActionStatus.BLOCKED
    assert third.reasons == ["blast-radius cap: this run has already made 2 writes (limit 2)"]
    assert other_run.status is ActionStatus.SUCCEEDED
    assert await world.write_count() == 3


async def test_a_tenant_cap_counts_the_last_hour_only(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=2)))

    assert (await rate(plane, scope, "L1", "hot")).status is ActionStatus.SUCCEEDED
    fake_clock.advance(1800)
    assert (await rate(plane, scope, "L2", "hot")).status is ActionStatus.SUCCEEDED
    blocked = await rate(plane, scope, "L1", "warm")
    assert blocked.status is ActionStatus.BLOCKED
    assert blocked.reasons == ["blast-radius cap: the tenant made 2 writes in the last hour (limit 2)"]
    other_tenant = await plane.propose(
        "lead.assign_owner",
        {"lead_id": "L1", "owner_id": "u1"},
        scope=Scope.system("tenant-b"),
        idempotency_key="k",
    )
    assert other_tenant.status is ActionStatus.SUCCEEDED

    fake_clock.advance(1801)  # the first write is now more than an hour old
    assert (await rate(plane, scope, "L1", "warm", idempotency_key="later")).status is ActionStatus.SUCCEEDED
    assert await world.write_count("tenant-a") == 3


async def test_a_workflow_cap_applies_to_that_workflow_only(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(workflow_per_hour=1)))

    first = await rate(plane, scope, "L1", "hot", workflow="routing")
    second = await rate(plane, scope, "L2", "hot", workflow="routing")
    elsewhere = await rate(plane, scope, "L2", "cold", workflow="enrichment")
    no_workflow = await rate(plane, scope, "L1", "warm")

    assert first.status is ActionStatus.SUCCEEDED
    assert second.status is ActionStatus.BLOCKED
    assert second.reasons == ["blast-radius cap: workflow routing made 1 writes in the last hour (limit 1)"]
    assert elsewhere.status is ActionStatus.SUCCEEDED and no_workflow.status is ActionStatus.SUCCEEDED


async def test_a_tenant_can_have_its_own_caps(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    settings = PlaneSettings(
        blast_radius=BlastRadius(tenant_per_hour=100),
        tenant_blast_radius={"tenant-b": BlastRadius(tenant_per_hour=0)},
    )
    plane = await make_plane(settings=settings)

    ours = await rate(plane, scope, "L1", "hot")
    theirs = await plane.propose(
        "lead.assign_owner",
        {"lead_id": "L1", "owner_id": "u1"},
        scope=Scope.system("tenant-b"),
        idempotency_key="k",
    )

    assert ours.status is ActionStatus.SUCCEEDED
    assert theirs.status is ActionStatus.BLOCKED
    assert await world.write_count("tenant-b") == 0


async def test_only_writes_count_against_a_cap(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=1)))

    noop = await rate(plane, scope, "L2", "warm")
    invalid = await rate(plane, scope, "L1", "boiling")
    denied = await plane.propose("lead.purge", {"lead_id": "L1"}, scope=scope, idempotency_key="p")
    waiting = await plane.propose(
        "lead.move_region", {"lead_id": "L1", "region": "apac"}, scope=scope, idempotency_key="m"
    )
    written = await rate(plane, scope, "L1", "hot")

    assert [noop.status, invalid.status, denied.status, waiting.status] == [
        ActionStatus.NOOP,
        ActionStatus.INVALID,
        ActionStatus.DENIED,
        ActionStatus.AWAITING_APPROVAL,
    ]
    assert written.status is ActionStatus.SUCCEEDED


async def test_concurrent_proposals_cannot_slip_past_a_cap(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=3)))
    leads = {f"C{n}": {"Company": f"Co {n}", "Rating": "cold"} for n in range(8)}
    await world.seed_many("tenant-a", "Lead", leads)

    results = await asyncio.gather(*(rate(plane, scope, lead, "hot") for lead in leads))

    statuses = sorted(result.status.value for result in results)
    assert statuses == ["blocked"] * 5 + ["succeeded"] * 3
    assert await world.write_count("tenant-a") == 3


# -- rate limits --------------------------------------------------------------------------------------


async def test_a_rate_limited_write_waits_as_long_as_the_target_asked(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    await world.inject("rate_limit", operation="update", retry_after=30)
    start = fake_clock.now()

    limited = await rate(plane, scope, "L1", "hot")

    assert limited.status is ActionStatus.PENDING_RETRY and not limited.terminal
    assert limited.retry_after == start + 30
    record = await plane.get(limited.action_id)
    assert record.state is ActionState.RESERVED
    assert record.attempts == 0  # being told to slow down does not use up an attempt
    assert "rate_limited" in [event.stage for event in await plane.history(limited.action_id)]
    assert await world.write_count() == 0

    fake_clock.advance(29)
    assert (await plane.resume(limited.action_id)).status is ActionStatus.PENDING_RETRY
    fake_clock.advance(1)
    done = await plane.resume(limited.action_id)

    assert done.status is ActionStatus.SUCCEEDED and done.attempts == 1
    assert await world.write_count() == 1


async def test_a_rate_limit_holds_back_other_writes_to_the_same_system_for_that_tenant(
    db: Database, make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = CountingCrm(db, clock=fake_clock)
    plane = await make_plane(connectors={"crm": crm})
    await crm.inject("rate_limit", tenant_id="tenant-a", operation="update", retry_after=30)
    start = fake_clock.now()

    limited = await rate(plane, scope, "L1", "hot")
    held_back = await rate(plane, scope, "L2", "hot")
    other_tenant = await plane.propose(
        "lead.assign_owner",
        {"lead_id": "L1", "owner_id": "u1"},
        scope=Scope.system("tenant-b"),
        idempotency_key="k",
    )

    assert limited.status is held_back.status is ActionStatus.PENDING_RETRY
    assert held_back.retry_after == start + 30
    assert (await plane.get(held_back.action_id)).state is ActionState.READY
    assert other_tenant.status is ActionStatus.SUCCEEDED
    assert crm.update_calls == 2  # the held-back write was never sent

    fake_clock.advance(30)
    assert (await plane.resume(limited.action_id)).status is ActionStatus.SUCCEEDED
    assert (await plane.resume(held_back.action_id)).status is ActionStatus.SUCCEEDED
    assert crm.update_calls == 4


async def test_a_rate_limit_without_a_hint_uses_the_configured_backoff(
    db: Database, make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    class Unhelpful(SimulatedCrm):
        limited = False

        async def update(self, *args: Any, **kwargs: Any) -> Any:
            if not self.limited:
                self.limited = True
                raise RateLimitedError("429")
            return await super().update(*args, **kwargs)

    plane = await make_plane(
        connectors={"crm": Unhelpful(db, clock=fake_clock)}, settings=PlaneSettings(rate_limit_backoff=45)
    )
    start = fake_clock.now()

    limited = await rate(plane, scope, "L1", "hot")

    assert limited.status is ActionStatus.PENDING_RETRY and limited.retry_after == start + 45
    fake_clock.advance(45)
    assert (await plane.resume(limited.action_id)).status is ActionStatus.SUCCEEDED


async def test_an_action_that_is_held_back_for_too_long_is_blocked(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    plane = await make_plane(settings=PlaneSettings(pending_deadline_seconds=900))
    await world.inject("rate_limit", operation="update", retry_after=600, times=100)

    result = await rate(plane, scope, "L1", "hot")
    for _ in range(3):
        if result.terminal:
            break
        fake_clock.advance(600)
        result = await plane.resume(result.action_id)

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == ["gave up after waiting 1200s: waiting to retry after an earlier attempt"]
    assert await world.write_count() == 0


async def test_the_planes_own_write_rate_limit_spreads_writes_out(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    plane = await make_plane(settings=PlaneSettings(writes_per_second=1))
    start = fake_clock.now()

    first = await rate(plane, scope, "L1", "hot")
    second = await rate(plane, scope, "L2", "hot")

    assert first.status is ActionStatus.SUCCEEDED
    assert second.status is ActionStatus.PENDING_RETRY and second.retry_after == start + 1
    assert await world.write_count() == 1
    fake_clock.advance(1)
    assert (await plane.resume(second.action_id)).status is ActionStatus.SUCCEEDED


# -- circuit breaker ----------------------------------------------------------------------------------


async def test_the_breaker_opens_after_repeated_failures_and_stops_sending(
    db: Database, make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = CountingCrm(db, clock=fake_clock)
    settings = PlaneSettings(max_attempts=10, breaker=BreakerConfig(failure_threshold=2, cooldown_seconds=60))
    plane = await make_plane(connectors={"crm": crm}, settings=settings)
    await crm.inject("transient_error", operation="update", times=2)

    failing = await rate(plane, scope, "L1", "hot")
    fake_clock.advance(5)
    failing = await plane.resume(failing.action_id)  # the second failure opens the breaker
    assert crm.update_calls == 2
    opened_at = fake_clock.now()

    fake_clock.advance(5)
    still = await plane.resume(failing.action_id)
    newcomer = await rate(plane, scope, "L2", "hot")

    assert still.status is newcomer.status is ActionStatus.PENDING_RETRY
    assert still.retry_after == opened_at + 60 and newcomer.retry_after == opened_at + 60
    assert (await plane.get(newcomer.action_id)).state is ActionState.READY
    assert crm.update_calls == 2  # nothing was sent while the breaker was open

    fake_clock.advance(55)  # the cool-down is over: one trial write goes through and closes the breaker
    assert (await plane.resume(failing.action_id)).status is ActionStatus.SUCCEEDED
    assert (await plane.resume(newcomer.action_id)).status is ActionStatus.SUCCEEDED
    assert crm.update_calls == 4


async def test_a_failed_trial_write_opens_the_breaker_again(
    db: Database, make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = CountingCrm(db, clock=fake_clock)
    settings = PlaneSettings(max_attempts=10, breaker=BreakerConfig(failure_threshold=1, cooldown_seconds=60))
    plane = await make_plane(connectors={"crm": crm}, settings=settings)
    await crm.inject("transient_error", operation="update", times=2)

    failing = await rate(plane, scope, "L1", "hot")
    assert failing.status is ActionStatus.PENDING_RETRY
    fake_clock.advance(60)
    trial = await plane.resume(failing.action_id)
    reopened_at = fake_clock.now()
    fake_clock.advance(10)
    waiting = await plane.resume(failing.action_id)

    assert trial.status is waiting.status is ActionStatus.PENDING_RETRY
    assert waiting.retry_after == reopened_at + 60
    assert crm.update_calls == 2
    fake_clock.advance(50)
    assert (await plane.resume(failing.action_id)).status is ActionStatus.SUCCEEDED


async def test_an_open_breaker_that_never_recovers_blocks_the_action(
    db: Database, make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    crm = CountingCrm(db, clock=fake_clock)
    settings = PlaneSettings(
        max_attempts=100,
        pending_deadline_seconds=300,
        breaker=BreakerConfig(failure_threshold=1, cooldown_seconds=120),
    )
    plane = await make_plane(connectors={"crm": crm}, settings=settings)
    await crm.inject("transient_error", operation="update", times=100)

    result = await rate(plane, scope, "L1", "hot")
    for _ in range(10):
        if result.terminal:
            break
        fake_clock.advance(120)
        result = await plane.resume(result.action_id)

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons[0].startswith("gave up after waiting")
    assert crm.update_calls <= 4
