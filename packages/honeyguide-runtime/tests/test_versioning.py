"""Versioning: runs stay on the version they started with unless migrated explicitly."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError, GraphError, VersionUnavailableError
from honeyguide.runtime import GraphRegistry, Runtime, RuntimeSettings

SCOPE = Scope.system("tenant-a")


class V1(BaseModel):
    lead: str = ""
    log: list[str] = []


class V2(BaseModel):
    lead_id: str = ""
    log: list[str] = []
    priority: int = 0


def build_v1() -> Graph[V1]:
    async def wait(ctx: Context, state: V1) -> dict[str, Any]:
        await ctx.wait_signal("go")
        return {"log": [*state.log, "v1-wait"]}

    async def finish(ctx: Context, state: V1) -> dict[str, Any]:
        return {"log": [*state.log, "v1-finish"]}

    graph = Graph("flow", V1, version="1")
    graph.add_node("wait", wait)
    graph.add_node("finish", finish)
    graph.add_edge(START, "wait")
    graph.add_edge("wait", "finish")
    graph.add_edge("finish", END)
    return graph


def build_v2() -> Graph[V2]:
    async def hold(ctx: Context, state: V2) -> dict[str, Any]:
        await ctx.wait_signal("go")
        return {"log": [*state.log, "v2-hold"]}

    async def finish(ctx: Context, state: V2) -> dict[str, Any]:
        return {"log": [*state.log, "v2-finish"], "priority": 1}

    graph = Graph("flow", V2, version="2")
    graph.add_node("hold", hold)
    graph.add_node("finish", finish)
    graph.add_edge(START, "hold")
    graph.add_edge("hold", "finish")
    graph.add_edge("finish", END)
    return graph


async def test_in_flight_run_finishes_on_its_original_version(runtime: Runtime) -> None:
    runtime.register(build_v1())
    old = await runtime.run("flow", {"lead": "L1"}, scope=SCOPE)
    assert old.status is RunStatus.WAITING and old.workflow_version == "1"

    runtime.register(build_v2())
    new = await runtime.run("flow", {"lead_id": "L2"}, scope=SCOPE)
    assert new.workflow_version == "2"

    await runtime.signal(old.run_id, "go")
    await runtime.signal(new.run_id, "go")
    old_final = await runtime.drive(old.run_id)
    new_final = await runtime.drive(new.run_id)

    assert old_final.result is not None and old_final.result["log"] == ["v1-wait", "v1-finish"]
    assert new_final.result is not None and new_final.result["log"] == ["v2-hold", "v2-finish"]


async def test_explicit_migration_moves_a_parked_run(runtime: Runtime) -> None:
    runtime.register(build_v1())
    runtime.register(build_v2())
    parked = await runtime.run("flow", {"lead": "L1"}, scope=SCOPE, version="1")
    assert parked.status is RunStatus.WAITING

    with pytest.raises(GraphError, match="node_map"):
        await runtime.migrate_run(
            parked.run_id, "2", transform=lambda s: {"lead_id": s["lead"], "log": s["log"]}
        )

    migrated = await runtime.migrate_run(
        parked.run_id,
        "2",
        transform=lambda s: {"lead_id": s["lead"], "log": s["log"]},
        node_map={"wait": "hold"},
    )
    assert migrated.workflow_version == "2"
    assert migrated.state == {"lead_id": "L1", "log": [], "priority": 0}

    await runtime.signal(parked.run_id, "go")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"lead_id": "L1", "log": ["v2-hold", "v2-finish"], "priority": 1}
    types = [e.type for e in (await runtime.trace(parked.run_id)).events]
    assert "run.migrated" in types


async def test_a_migrated_run_receives_the_signals_of_its_unfinished_step_again(runtime: Runtime) -> None:
    """The step in flight is done again under the new version. The signal it had received
    was marked as used, so the run waited for one that had already come."""

    def build(version: str) -> Graph[V1]:
        async def wait(ctx: Context, state: V1) -> dict[str, Any]:
            go = await ctx.wait_signal("go")
            await ctx.wait_signal("confirm")
            return {"log": [f"v{version}", go]}

        graph = Graph("two-waits", V1, version=version)
        graph.add_node("wait", wait)
        graph.add_edge(START, "wait")
        graph.add_edge("wait", END)
        return graph

    runtime.register(build("1"))
    parked = await runtime.run("two-waits", {}, scope=SCOPE)
    await runtime.signal(parked.run_id, "go", "first")
    assert (await runtime.drive(parked.run_id)).waiting_on == ["confirm"]

    runtime.register(build("2"))
    await runtime.migrate_run(parked.run_id, "2")
    assert (await runtime.drive(parked.run_id)).waiting_on == ["confirm"]
    await runtime.signal(parked.run_id, "confirm")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state["log"] == ["v2", "first"]


async def test_worker_without_the_version_gives_the_run_back(
    db: Any, fake_clock: FakeClock, runtime: Runtime
) -> None:
    runtime.register(build_v1())
    runtime.register(build_v2())
    record = await runtime.start("flow", {"lead_id": "L9"}, scope=SCOPE)
    assert record.workflow_version == "2"

    # A worker that still runs the old deployment only knows version 1.
    old_deploy = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="allow"))
    old_deploy.register(build_v1())
    after = await old_deploy.drive(record.run_id)

    assert after.status is RunStatus.QUEUED
    assert after.wake_at is not None and after.wake_at > fake_clock.now()
    fake_clock.advance(10)
    assert (await runtime.drive(record.run_id)).status is RunStatus.WAITING


async def test_registry_rules() -> None:
    registry = GraphRegistry()
    registry.register(build_v1())
    registry.register(build_v2())
    assert registry.default_version("flow") == "2"
    assert registry.versions("flow") == ["1", "2"]
    assert registry.get("flow").version == "2"
    assert registry.get("flow", "1").version == "1"
    with pytest.raises(VersionUnavailableError):
        registry.get("flow", "3")
    with pytest.raises(VersionUnavailableError):
        registry.get("unknown")

    pinned = GraphRegistry()
    pinned.register(build_v1())
    pinned.register(build_v2(), default=False)
    assert pinned.default_version("flow") == "1"

    # A version that was chosen stays the default, also when a higher one is registered later.
    chosen = GraphRegistry()
    chosen.register(build_v1(), default=True)
    chosen.register(build_v2())
    assert chosen.default_version("flow") == "1"
    chosen.register(build_v2(), default=True)
    assert chosen.default_version("flow") == "2"

    # The same version with different code is refused.
    changed = build_v1()

    async def extra(ctx: Context, state: V1) -> None:
        return None

    changed.add_node("extra", extra)
    changed.add_edge("finish", "extra")
    with pytest.raises(ConfigurationError, match="new version"):
        registry.register(changed)


def build_v1_changed() -> Graph[V1]:
    """Version 1 with different code, as if it had been edited without a version bump."""
    changed = build_v1()

    async def extra(ctx: Context, state: V1) -> None:
        return None

    changed.add_node("extra", extra)
    changed.add_edge("finish", "extra")
    return changed


async def test_code_change_without_version_bump_is_reported(db: Any, fake_clock: FakeClock) -> None:
    first = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="error"))
    await first.migrate()
    first.register(build_v1())
    assert await first.verify_versions() == []
    parked = await first.run("flow", {"lead": "L1"}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING

    strict = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="error"))
    strict.register(build_v1_changed())
    with pytest.raises(ConfigurationError, match="1 run of that version has not finished"):
        await strict.verify_versions()

    lenient = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="warn"))
    lenient.register(build_v1_changed())
    assert len(await lenient.verify_versions()) == 1
    assert await lenient.verify_versions() == []


async def test_code_change_with_every_run_finished_is_recorded_quietly(
    db: Any, fake_clock: FakeClock
) -> None:
    """Editing a workflow and running it again, with no run left waiting, is how workflows are written."""
    first = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="error"))
    await first.migrate()
    first.register(build_v1())
    done = await first.run("flow", {"lead": "L1"}, scope=SCOPE)
    await first.signal(done.run_id, "go")
    assert (await first.drive(done.run_id)).status is RunStatus.COMPLETED

    edited = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="error"))
    edited.register(build_v1_changed())
    assert await edited.verify_versions() == []

    # The new code is now the recorded one: a run waiting on it makes the next change unsafe.
    await edited.run("flow", {"lead": "L2"}, scope=SCOPE)
    again = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="error"))
    again.register(build_v1())
    with pytest.raises(ConfigurationError, match="different code"):
        await again.verify_versions()
