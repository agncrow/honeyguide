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
