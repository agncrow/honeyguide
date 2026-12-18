"""A small application for the ``honeyguide`` command: a refund that a person reviews.

The command needs one thing from an application: a function that takes the opened
database and returns a runtime with the workflows registered. Here it is
:func:`build_app`. From this folder::

    export HONEYGUIDE_APP=refunds:build_app
    export HONEYGUIDE_DATABASE_URL=sqlite:///refunds.db
    honeyguide db migrate
    honeyguide run refund --tenant acme --input '{"order_id": "A-100", "amount": 120}'
    honeyguide worker --once
"""

from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, step
from honeyguide.core.db import Database
from honeyguide.runtime import Runtime


# --8<-- [start:workflow]
class Refund(BaseModel):
    order_id: str
    amount: float
    reviewed_by: str = ""
    receipt: str = ""


@step
async def send_payment(order_id: str, amount: float) -> str:
    # Stands in for a payment service that is sometimes down.
    if os.environ.get("PAYMENTS_DOWN"):
        raise RuntimeError("the payment service does not answer")
    return f"refunded {amount:.2f} for order {order_id}"


async def review(ctx: Context, state: Refund) -> dict[str, Any]:
    # The run is parked in the database until somebody sends the signal.
    answer = await ctx.wait_signal("reviewed")
    return {"reviewed_by": answer["by"]}


async def pay(ctx: Context, state: Refund) -> dict[str, Any]:
    return {"receipt": await send_payment(ctx, state.order_id, state.amount)}


def build_graph() -> Graph[Refund]:
    graph = Graph("refund", Refund)
    graph.add_node("review", review)
    graph.add_node("pay", pay)
    graph.add_edge(START, "review")
    graph.add_edge("review", "pay")
    graph.add_edge("pay", END)
    return graph


# --8<-- [end:workflow]


# --8<-- [start:app]
def build_app(db: Database) -> Runtime:
    """What ``--app refunds:build_app`` names: the runtime on the database the command opened."""
    runtime = Runtime(db)
    runtime.register(build_graph())
    return runtime


# --8<-- [end:app]
