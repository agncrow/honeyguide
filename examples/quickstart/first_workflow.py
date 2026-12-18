"""A first durable workflow: two nodes, one step, and a journal in a SQLite file.

Run it from the repository root::

    uv run python examples/quickstart/first_workflow.py
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Scope, append, step
from honeyguide.runtime import Runtime


class OrderState(BaseModel):
    """The state every node of the workflow reads and updates."""

    order_id: str
    total: float = 0.0
    log: Annotated[list[str], append] = []


@step
async def price_order(order_id: str) -> float:
    """A step is a unit of durable work. Its result is journaled before the run moves on."""
    return 42.50


async def price(ctx: Context, state: OrderState) -> dict[str, Any]:
    total = await price_order(ctx, state.order_id)
    return {"total": total, "log": [f"priced at {total:.2f}"]}


async def confirm(ctx: Context, state: OrderState) -> dict[str, Any]:
    return {"log": [f"confirmed order {state.order_id}"]}


def build_graph() -> Graph[OrderState]:
    graph = Graph("order", OrderState)
    graph.add_node("price", price)
    graph.add_node("confirm", confirm)
    graph.add_edge(START, "price")
    graph.add_edge("price", "confirm")
    graph.add_edge("confirm", END)
    return graph


async def main(database_url: str = "sqlite:///quickstart.db") -> None:
    runtime = await Runtime.open(database_url)
    await runtime.migrate()
    runtime.register(build_graph())

    # The scope says which tenant the run belongs to and who it acts for.
    scope = Scope.system("acme")
    record = await runtime.run("order", {"order_id": "A-100"}, scope=scope)
    print(f"status: {record.status.value}")
    print(f"result: {record.result}")

    # Everything the run did is in the journal.
    trace = await runtime.trace(record.run_id)
    print(f"nodes:  {' -> '.join(trace.node_path())}")
    for event in trace.events:
        print(f"  {event.seq:>2}  {event.type}")

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
