"""A durable run with nothing set up: no database URL, no migration step and no scope."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import DEFAULT_TENANT, END, START, Context, Graph, RunStatus, Scope, step
from honeyguide.core.db import Database, applied_versions
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import PG_DSN_ENV
from honeyguide.runtime import Runtime, RuntimeSettings


class Order(BaseModel):
    order_id: str
    total: float = 0.0
    approved: bool = False


@step
async def price_order(order_id: str) -> float:
    return 42.5


async def price(ctx: Context, state: Order) -> dict[str, Any]:
    return {"total": await price_order(ctx, state.order_id)}


async def approve(ctx: Context, state: Order) -> dict[str, Any]:
    answer = await ctx.wait_signal("approval")
    return {"approved": bool(answer["approved"])}


def order_graph() -> Graph[Order]:
    graph = Graph("order", Order)
    graph.add_node("price", price)
    graph.add_node("approve", approve)
    graph.add_edge(START, "price")
    graph.add_edge("price", "approve")
    graph.add_edge("approve", END)
    return graph


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working folder, with no database named in the environment."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HONEYGUIDE_DATABASE_URL", raising=False)
    return tmp_path


async def test_open_with_nothing_keeps_the_runs_in_a_file_that_is_set_up(folder: Path) -> None:
    runtime = await Runtime.open()
    runtime.register(order_graph())
    run = await runtime.run("order", {"order_id": "A-100"})
    assert run.status is RunStatus.WAITING
    assert (run.tenant_id, run.principal.id) == (DEFAULT_TENANT, "system")
    await runtime.close()
    assert (folder / "honeyguide.db").is_file()

    # Another process, later: the run waited in the file and finishes there.
    later = await Runtime.open()
    later.register(order_graph())
    assert await later.signal(run.run_id, "approval", {"approved": True})
    done = await later.drive(run.run_id)
    assert done.status is RunStatus.COMPLETED
    assert done.result == {"order_id": "A-100", "total": 42.5, "approved": True}
    assert [r.run_id for r in await later.list_runs()] == [run.run_id]
    await later.close()


async def test_open_uses_the_database_the_environment_names(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HONEYGUIDE_DATABASE_URL", f"sqlite:///{folder / 'elsewhere.db'}")
    runtime = await Runtime.open()
    runtime.register(order_graph())
    await runtime.run("order", {"order_id": "A-1"})
    await runtime.close()
    assert (folder / "elsewhere.db").is_file()
    assert not (folder / "honeyguide.db").exists()


async def test_a_named_sqlite_database_is_migrated_unless_told_not_to(folder: Path) -> None:
    runtime = await Runtime.open("sqlite:///named.db")
    assert await applied_versions(runtime.db, "runtime")
    await runtime.close()

    bare = await Runtime.open("sqlite:///bare.db", migrate=False)
    bare.register(order_graph())
    with pytest.raises(ConfigurationError, match="honeyguide db migrate"):
        await bare.run("order", {"order_id": "A-1"})
    await bare.close()


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set")
async def test_a_postgres_database_is_only_migrated_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    migrated: list[str] = []

    async def record(self: Runtime) -> None:
        migrated.append(self.db.dialect)

    monkeypatch.setattr(Runtime, "migrate", record)
    dsn = os.environ[PG_DSN_ENV]
    runtime = await Runtime.open(dsn)
    await runtime.close()
    assert migrated == []
    runtime = await Runtime.open(dsn, migrate=True)
    await runtime.close()
    assert migrated == ["postgres"]


async def test_a_database_that_was_never_migrated_says_what_to_do(db: Database) -> None:
    runtime = Runtime(db)
    runtime.register(order_graph())
    with pytest.raises(ConfigurationError, match=r"table hg_\w+ does not exist.*honeyguide db migrate"):
        await runtime.run("order", {"order_id": "A-1"}, scope=Scope.system("acme"))
    with pytest.raises(ConfigurationError, match=r"runtime\.migrate"):
        await runtime.list_runs()


async def test_a_run_without_a_scope_belongs_to_the_default_tenant(runtime: Runtime) -> None:
    runtime.register(order_graph())
    mine = await runtime.run("order", {"order_id": "A-1"})
    theirs = await runtime.run("order", {"order_id": "B-1"}, scope=Scope.system("acme"))

    assert mine.tenant_id == "default" and theirs.tenant_id == "acme"
    assert runtime.default_scope() == Scope.system("default")
    assert [r.run_id for r in await runtime.list_runs()] == [mine.run_id]
    assert [r.run_id for r in await runtime.list_runs(scope=Scope.system("acme"))] == [theirs.run_id]
    # A look-up with the default tenant's scope does not reach another tenant's run.
    with pytest.raises(Exception, match="not found"):
        await runtime.get(theirs.run_id, scope=runtime.default_scope())


async def test_a_runtime_without_a_default_tenant_needs_a_scope(db: Database) -> None:
    runtime = Runtime(db, settings=RuntimeSettings(default_tenant=None))
    await runtime.migrate()
    runtime.register(order_graph())
    for call in (
        runtime.run("order", {"order_id": "A-1"}),
        runtime.start("order", {"order_id": "A-1"}),
        runtime.list_runs(),
        runtime.publish("order.placed", {"order_id": "A-1"}),
        runtime.schedule("nightly", "order", every=3600, input={"order_id": "A-1"}),
    ):
        with pytest.raises(ConfigurationError, match="pass scope="):
            await call
    run = await runtime.run("order", {"order_id": "A-1"}, scope=Scope.system("acme"))
    assert run.tenant_id == "acme"


async def test_events_and_schedules_without_a_scope_start_runs_in_the_default_tenant(
    runtime: Runtime,
) -> None:
    runtime.register(order_graph())
    runtime.on_event("order.placed", "order")
    (started,) = await runtime.publish("order.placed", {"order_id": "A-1"})
    assert started.tenant_id == "default"

    schedule = await runtime.schedule("nightly", "order", every=3600, input={"order_id": "A-2"})
    assert schedule.tenant_id == "default"
