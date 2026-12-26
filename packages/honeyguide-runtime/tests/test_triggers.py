"""Schedules and event triggers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.runtime import CronExpression, Runtime, next_fire_time
from honeyguide.runtime.testing import SimulatedCrash

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    account: str = ""
    done: bool = False


async def refresh(ctx: Context, state: State) -> dict[str, Any]:
    return {"done": True}


@pytest.fixture
async def rt(runtime: Runtime) -> Runtime:
    graph = Graph("refresh", State)
    graph.add_node("refresh", refresh)
    graph.add_edge(START, "refresh")
    graph.add_edge("refresh", END)
    runtime.register(graph)
    return runtime


def ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def test_cron_expressions() -> None:
    every_15 = CronExpression.parse("*/15 * * * *")
    assert every_15.next_after(ts("2026-03-01T10:07:30")) == ts("2026-03-01T10:15:00")
    assert every_15.next_after(ts("2026-03-01T10:45:00")) == ts("2026-03-01T11:00:00")

    weekdays_9 = CronExpression.parse("0 9 * * 1-5")
    assert weekdays_9.next_after(ts("2026-03-06T09:00:00")) == ts("2026-03-09T09:00:00")  # Fri -> Mon

    first_of_month = CronExpression.parse("30 2 1 * *")
    assert first_of_month.next_after(ts("2026-01-31T23:00:00")) == ts("2026-02-01T02:30:00")

    sunday = CronExpression.parse("0 0 * * 7")
    assert sunday.next_after(ts("2026-03-02T00:00:00")) == ts("2026-03-08T00:00:00")

    either = CronExpression.parse("0 12 13 * 5")  # the 13th OR a Friday
    assert either.next_after(ts("2026-03-07T00:00:00")) == ts("2026-03-13T12:00:00")
    assert either.next_after(ts("2026-03-13T12:00:00")) == ts("2026-03-20T12:00:00")

    leap = CronExpression.parse("0 0 29 2 *")
    assert leap.next_after(ts("2026-01-01T00:00:00")) == ts("2028-02-29T00:00:00")

    for bad in ("* * * *", "61 * * * *", "*/0 * * * *", "a * * * *", "5-1 * * * *"):
        with pytest.raises(ConfigurationError):
            CronExpression.parse(bad)
    assert next_fire_time(after=100.0, interval_seconds=60) == 160.0
    with pytest.raises(ConfigurationError):
        next_fire_time(after=0.0)


async def test_interval_schedule_fires_once_per_period(rt: Runtime, fake_clock: FakeClock) -> None:
    await rt.schedule("nightly", "refresh", scope=SCOPE, input={"account": "A1"}, every=3600)

    assert await rt.tick_schedules() == []
    fake_clock.advance(3601)
    first = await rt.tick_schedules()
    again = await rt.tick_schedules()

    assert len(first) == 1 and again == []
    assert first[0].input == {"account": "A1"}
    assert first[0].tags == {"trigger": "schedule:nightly"}
    await rt.drain()
    assert (await rt.get(first[0].run_id)).status is RunStatus.COMPLETED

    # Several missed periods fire once, not once per missed period.
    fake_clock.advance(5 * 3600)
    assert len(await rt.tick_schedules()) == 1
    assert await rt.tick_schedules() == []


async def test_an_interval_counts_from_the_time_the_schedule_was_due(
    rt: Runtime, fake_clock: FakeClock
) -> None:
    """A worker looks for due schedules once a second. The next time counted from that look, so an
    hourly job wandered off by minutes within weeks."""
    begin = fake_clock.now()

    async def next_time() -> float:
        return float(await rt.db.fetch_val("SELECT next_fire_at FROM hg_schedules")) - begin

    await rt.schedule("hourly", "refresh", scope=SCOPE, input={"account": "A1"}, every=3600)
    for hour in range(1, 6):
        fake_clock.advance(3600.7 - (0.7 if hour > 1 else 0))
        assert len(await rt.tick_schedules()) == 1
        assert await next_time() == 3600 * (hour + 1)

    fake_clock.advance(3600 * 7.5)  # no worker for a while: one run now, and the next one on the hour
    assert len(await rt.tick_schedules()) == 1
    assert await rt.tick_schedules() == []
    assert await next_time() == 3600 * 13

    assert next_fire_time(after=100.0, interval_seconds=60, last=100.0) == 160.0
    assert next_fire_time(after=100.0, interval_seconds=60, last=130.0) == 160.0  # not due yet
    for after in (0.1 * 3, 0.7, 1e9 + 0.3):  # whatever the rounding, the time is still to come
        upcoming = next_fire_time(after=after, interval_seconds=0.1, last=0.0)
        assert after < upcoming <= after + 0.1 + 1e-6


async def test_cron_schedule_and_unschedule(rt: Runtime, fake_clock: FakeClock) -> None:
    fake_clock.set(ts("2026-03-01T10:07:00"))
    record = await rt.schedule("quarter", "refresh", scope=SCOPE, cron="*/15 * * * *")
    assert record.next_fire_at == ts("2026-03-01T10:15:00")

    fake_clock.set(ts("2026-03-01T10:15:05"))
    assert len(await rt.tick_schedules()) == 1
    schedules = await rt.store.list_schedules(tenant_id=SCOPE.tenant_id)
    assert schedules[0].next_fire_at == ts("2026-03-01T10:30:00")
    assert schedules[0].last_run_id is not None

    await rt.unschedule("quarter")
    fake_clock.set(ts("2026-03-01T11:00:00"))
    assert await rt.tick_schedules() == []
    with pytest.raises(ConfigurationError):
        await rt.schedule("bad", "refresh", scope=SCOPE)


async def test_two_schedulers_do_not_double_fire(rt: Runtime, fake_clock: FakeClock) -> None:
    import asyncio

    await rt.schedule("shared", "refresh", scope=SCOPE, every=60)
    fake_clock.advance(61)

    results = await asyncio.gather(*(rt.tick_schedules() for _ in range(4)))

    assert sum(len(started) for started in results) == 1


async def test_event_triggers_start_workflows_once_per_event(rt: Runtime) -> None:
    rt.on_event(
        "account.updated",
        "refresh",
        input=lambda event: {"account": event["id"]},
        when=lambda event: event.get("kind") == "customer",
    )

    started = await rt.publish(
        "account.updated", {"id": "A7", "kind": "customer"}, scope=SCOPE, dedupe_key="e1"
    )
    duplicate = await rt.publish(
        "account.updated", {"id": "A7", "kind": "customer"}, scope=SCOPE, dedupe_key="e1"
    )
    filtered = await rt.publish(
        "account.updated", {"id": "A8", "kind": "partner"}, scope=SCOPE, dedupe_key="e2"
    )
    unknown = await rt.publish("something.else", {}, scope=SCOPE)

    assert len(started) == 1 and started[0].input == {"account": "A7"}
    assert [r.run_id for r in duplicate] == [started[0].run_id]
    assert filtered == [] and unknown == []
    await rt.drain()
    assert (await rt.get(started[0].run_id)).status is RunStatus.COMPLETED


async def test_a_day_field_with_steps_narrows_the_other_day_field() -> None:
    """As in cron: a field that starts with * is not a restriction of its own, so both have
    to match. ``*/2`` counted as one, and the schedule also ran on every other day."""
    odd_mondays = CronExpression.parse("0 9 */2 * 1")
    fires = []
    after = ts("2026-03-01T00:00:00")
    for _ in range(3):
        after = odd_mondays.next_after(after)
        fires.append(datetime.fromtimestamp(after, UTC).strftime("%a %d %b"))
    assert fires == ["Mon 09 Mar", "Mon 23 Mar", "Mon 13 Apr"]

    weekdays_every_other = CronExpression.parse("0 9 1 * */3")  # the 1st, when a Sun, Wed or Sat
    assert weekdays_every_other.next_after(ts("2026-03-02T00:00:00")) == ts("2026-04-01T09:00:00")


async def test_registering_a_schedule_again_does_not_put_it_off(rt: Runtime, fake_clock: FakeClock) -> None:
    """An application registers its schedules each time it starts. An hourly schedule of one
    that restarts every 50 minutes never ran, and a time missed while it was down was lost."""

    async def deploy() -> float:
        return (await rt.schedule("hourly", "refresh", scope=SCOPE, every=3600)).next_fire_at

    first = await deploy()
    fake_clock.advance(3000)
    assert await deploy() == first
    fake_clock.advance(3000)
    assert await deploy() == first
    assert len(await rt.tick_schedules()) == 1

    # Other timing, or a time that is named, takes effect at once.
    now = fake_clock.now()
    assert (await rt.schedule("hourly", "refresh", scope=SCOPE, every=60)).next_fire_at == now + 60
    assert (
        await rt.schedule("hourly", "refresh", scope=SCOPE, every=60, start_at=now + 5)
    ).next_fire_at == now + 5
    # So does switching a schedule on again: the times it missed while it was off are gone.
    await rt.schedule("hourly", "refresh", scope=SCOPE, every=60, enabled=False)
    fake_clock.advance(500)
    assert (
        await rt.schedule("hourly", "refresh", scope=SCOPE, every=60)
    ).next_fire_at == fake_clock.now() + 60


async def test_a_schedule_of_another_tenant_is_not_replaced(rt: Runtime) -> None:
    await rt.schedule("nightly", "refresh", scope=SCOPE, every=3600)

    with pytest.raises(ConfigurationError, match="taken by another tenant"):
        await rt.schedule("nightly", "refresh", scope=Scope.system("tenant-b"), every=60)

    (kept,) = await rt.store.list_schedules()
    assert (kept.tenant_id, kept.interval_seconds) == ("tenant-a", 3600)


async def test_a_schedule_that_cannot_start_does_not_hold_up_the_others(
    rt: Runtime, fake_clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    await rt.schedule("broken", "refresh", scope=SCOPE, input={"account": ["not", "text"]}, every=60)
    fake_clock.advance(1)
    await rt.schedule("fine", "refresh", scope=SCOPE, input={"account": "A1"}, every=60)
    fake_clock.advance(61)

    started = await rt.tick_schedules()

    assert [record.input for record in started] == [{"account": "A1"}]
    assert "schedule broken: could not start its run" in caplog.text
    assert await rt.tick_schedules() == []  # it is tried again at its next time


async def test_a_fire_time_is_not_lost_when_the_worker_stops_in_the_middle(
    rt: Runtime, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The schedule moved on before its run was created, so a worker that died between the
    two skipped that time."""
    await rt.schedule("nightly", "refresh", scope=SCOPE, every=3600)
    fake_clock.advance(3601)
    advance, create = rt.store.advance_schedule, rt.store.create_run

    async def dies(*args: Any, **kwargs: Any) -> Any:
        raise SimulatedCrash("the worker died here")

    for name in ("create_run", "advance_schedule"):
        monkeypatch.setattr(rt.store, name, dies)
        with pytest.raises(SimulatedCrash):
            await rt.tick_schedules()
        monkeypatch.setattr(rt.store, "advance_schedule", advance)
        monkeypatch.setattr(rt.store, "create_run", create)

    (record,) = await rt.tick_schedules()

    assert await rt.tick_schedules() == []
    assert [run.run_id for run in await rt.list_runs(scope=SCOPE)] == [record.run_id]


async def test_a_worker_is_not_held_up_by_schedules_of_workflows_it_does_not_have(
    rt: Runtime, fake_clock: FakeClock
) -> None:
    for n in range(100):
        record = await rt.schedule(f"other-{n}", "refresh", scope=SCOPE, every=60)
        await rt.store.upsert_schedule(record.model_copy(update={"workflow": "elsewhere"}))
    fake_clock.advance(1)
    await rt.schedule("mine", "refresh", scope=SCOPE, every=60)
    fake_clock.advance(61)

    assert len(await rt.tick_schedules()) == 1


async def test_a_workflow_can_subscribe_to_an_event_more_than_once(rt: Runtime) -> None:
    """With a dedupe key the second subscription got the run of the first one."""
    for side in ("buyer", "seller"):
        rt.on_event("deal.closed", "refresh", input=lambda event, side=side: {"account": event[side]})

    deal = {"buyer": "A1", "seller": "B2"}
    started = await rt.publish("deal.closed", deal, scope=SCOPE, dedupe_key="d1")
    again = await rt.publish("deal.closed", deal, scope=SCOPE, dedupe_key="d1")

    assert [record.input["account"] for record in started] == ["A1", "B2"]
    assert [record.run_id for record in again] == [record.run_id for record in started]
