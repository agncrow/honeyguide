"""Wire the application up: one database, and every part of Honeyguide on it.

:func:`build_app` is the entry point. It takes a database and returns an :class:`App`
with the runtime, the action plane, the simulated CRM, memory and the model router. The
``honeyguide`` command, the eval suite and the tests all start here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from honeyguide.actions import ActionPlane, PlaneSettings, SimulatedCrm
from honeyguide.context import Memory
from honeyguide.core import Clock, DbQualityStore, ModelGateway, SystemClock
from honeyguide.core.db import Database, connect
from honeyguide.routing import ROUTING_MIGRATIONS, DbSpendLedger, Router
from honeyguide.runtime import Runtime, RuntimeSettings

from .actions import actions
from .models import CATALOG, POLICY, scripted_provider
from .workflow import build_graph

__all__ = ["App", "build_app", "build_router"]


@dataclass
class App:
    """The parts of the running application."""

    runtime: Runtime
    plane: ActionPlane
    crm: SimulatedCrm
    memory: Memory
    model: ModelGateway
    """The model gateway: the router, unless another one was passed in."""
    router: Router | None = None

    @property
    def db(self) -> Database:
        return self.runtime.db

    async def close(self) -> None:
        if self.router is not None:
            await self.router.aclose()
        await self.runtime.db.close()


def build_router(db: Database, clock: Clock | None = None) -> Router:
    """The model router of the application, on its scripted provider.

    :func:`build_app` uses it unless it is given another model gateway. It is a function
    of its own for whoever wants to put something around the router, for example a
    gateway that counts calls, and pass that to :func:`build_app` as ``model``. Its
    tables are created by :func:`build_app`.
    """
    clock = clock or SystemClock()
    return Router(
        CATALOG,
        [scripted_provider(clock)],
        policy=POLICY,
        quality=DbQualityStore(db, clock),  # pass rates from eval runs
        ledger=DbSpendLedger(db),  # spending, shared by every worker
        clock=clock,
    )


async def build_app(
    db: Database | str = "sqlite://",
    *,
    clock: Clock | None = None,
    model: ModelGateway | None = None,
    policy: Any = None,
    runtime_settings: RuntimeSettings | None = None,
    plane_settings: PlaneSettings | None = None,
) -> App:
    """Build the application on a database and create its tables.

    * ``db``: an open database or a URL such as ``postgresql://...`` or ``sqlite:///leads.db``.
    * ``model``: a model gateway to use in place of the router with its scripted provider.
    * ``policy``: a write policy in place of the action plane's default.
    """
    if isinstance(db, str):
        db = connect(db)
        await db.open()
    clock = clock or SystemClock()

    # --8<-- [start:wiring]
    crm = SimulatedCrm(db, clock=clock)
    plane = ActionPlane(
        db, registry=actions, connectors={"crm": crm}, policy=policy, clock=clock, settings=plane_settings
    )
    memory = Memory(db, connectors={"crm": crm}, clock=clock)

    router = None
    if model is None:
        router = build_router(db, clock)
        model = router

    runtime = Runtime(
        db,
        model=model,
        actions=plane,
        memory=memory,
        connectors={"crm": crm},
        clock=clock,
        settings=runtime_settings,
        migrations=[ROUTING_MIGRATIONS],
    )
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    await memory.migrate()
    runtime.register(build_graph())
    # --8<-- [end:wiring]
    return App(runtime=runtime, plane=plane, crm=crm, memory=memory, model=model, router=router)
