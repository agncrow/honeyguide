"""How to test a durable workflow.

This file is the example for the testing guide in the documentation. It defines a small
workflow and tests it four ways: a normal run, a run that waits a week, a run whose worker
dies, and one node on its own.

The ``runtime`` and ``fake_clock`` fixtures come from Honeyguide's pytest plugins, which
the repository's ``conftest.py`` enables::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.runtime.testing"]

Run the tests from the repository root::

    uv run pytest examples/testing
"""

from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope, append, step
from honeyguide.core.clock import FakeClock
from honeyguide.core.testing import LocalContext
from honeyguide.runtime import Runtime
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("acme")
WEEK = 7 * 86_400

outbox: list[str] = []
"""Stands in for an email service, so that the tests can see what was sent."""


# --8<-- [start:workflow]
class InvoiceState(BaseModel):
    invoice_id: str
    paid: bool = False
    log: Annotated[list[str], append] = []


@step
async def send_email(invoice_id: str, kind: str) -> str:
    outbox.append(f"{kind}:{invoice_id}")
    return kind


async def send_invoice(ctx: Context, state: InvoiceState) -> dict[str, Any]:
    await send_email(ctx, state.invoice_id, "invoice")
    return {"log": ["invoice sent"]}


async def wait_for_payment(ctx: Context, state: InvoiceState) -> dict[str, Any]:
    payment = await ctx.wait_signal("paid", timeout=WEEK)
    if payment is not None:
        return {"paid": True, "log": ["paid"]}
    await send_email(ctx, state.invoice_id, "reminder")
    return {"log": ["reminder sent"]}


def build_graph() -> Graph[InvoiceState]:
    graph = Graph("invoice", InvoiceState)
    graph.add_node("send_invoice", send_invoice)
    graph.add_node("wait_for_payment", wait_for_payment)
    graph.add_edge(START, "send_invoice")
    graph.add_edge("send_invoice", "wait_for_payment")
    graph.add_edge("wait_for_payment", END)
    return graph


# --8<-- [end:workflow]


@pytest.fixture(autouse=True)
def _empty_outbox() -> None:
    outbox.clear()


# --8<-- [start:run]
async def test_a_paid_invoice_gets_no_reminder(runtime: Runtime) -> None:
    runtime.register(build_graph())

    parked = await runtime.run("invoice", {"invoice_id": "INV-1"}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    assert parked.waiting_on == ["paid"]

    await runtime.signal(parked.run_id, "paid", {"amount": 120})
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None
    assert final.result["paid"] is True
    assert outbox == ["invoice:INV-1"]


# --8<-- [end:run]


# --8<-- [start:clock]
async def test_an_unpaid_invoice_gets_a_reminder_after_a_week(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    runtime.register(build_graph())
    parked = await runtime.run("invoice", {"invoice_id": "INV-1"}, scope=SCOPE)

    fake_clock.advance(WEEK + 1)  # a week passes at once
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None
    assert final.result["log"] == ["invoice sent", "reminder sent"]
    assert outbox == ["invoice:INV-1", "reminder:INV-1"]


# --8<-- [end:clock]


# --8<-- [start:crash]
async def test_a_crash_does_not_send_the_invoice_twice(runtime: Runtime) -> None:
    runtime.register(build_graph())
    record = await runtime.start("invoice", {"invoice_id": "INV-1"}, scope=SCOPE)

    # The worker dies right after the result of the email step reached the journal.
    crash_at("runtime.after_call_completed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)

    # Another worker takes the run over once the dead worker's lease has expired.
    resumed = await resume_after_crash(runtime, record.run_id)

    assert resumed.status is RunStatus.WAITING
    assert outbox == ["invoice:INV-1"]
    trace = await runtime.trace(record.run_id)
    assert trace.trajectory() == ["send_invoice/step:send_email", "wait_for_payment/signal:paid"]


# --8<-- [end:crash]


# --8<-- [start:node]
async def test_one_node_without_a_database() -> None:
    ctx = LocalContext(signals={"paid": {"amount": 120}})

    update = await wait_for_payment(ctx, InvoiceState(invoice_id="INV-1"))

    assert update == {"paid": True, "log": ["paid"]}
    assert outbox == []


# --8<-- [end:node]
