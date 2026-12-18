"""Pause a run until a person answers, then route on the answer.

While the run waits it is parked in the database. No worker and no process is held, and
the wait survives restarts.

Run it from the repository root::

    uv run python examples/quickstart/wait_for_a_person.py
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Escalate, Graph, Scope, append
from honeyguide.runtime import Runtime

THREE_DAYS = 3 * 24 * 3600


# --8<-- [start:workflow]
class RefundState(BaseModel):
    order_id: str
    amount: float
    decision: str = "pending"
    log: Annotated[list[str], append] = []


async def review(ctx: Context, state: RefundState) -> dict[str, Any] | Escalate:
    # The run parks here until the "review" signal arrives or three days pass.
    answer = await ctx.wait_signal("review", timeout=THREE_DAYS)
    if answer is None:
        return Escalate(reason="nobody reviewed the refund within three days")
    decision = "approved" if answer["approved"] else "rejected"
    return {"decision": decision, "log": [f"{decision} by {answer['by']}"]}


async def pay(ctx: Context, state: RefundState) -> dict[str, Any]:
    return {"log": [f"refunded {state.amount:.2f} for order {state.order_id}"]}


async def decline(ctx: Context, state: RefundState) -> dict[str, Any]:
    return {"log": [f"told the customer that the refund for {state.order_id} was declined"]}


def build_graph() -> Graph[RefundState]:
    graph = Graph("refund", RefundState)
    graph.add_node("review", review)
    graph.add_node("pay", pay)
    graph.add_node("decline", decline)
    graph.add_edge(START, "review")
    # After the review, the decision in the state picks the next node.
    graph.add_conditional_edges(
        "review", lambda state: state.decision, {"approved": "pay", "rejected": "decline"}
    )
    graph.add_edge("pay", END)
    graph.add_edge("decline", END)
    return graph


# --8<-- [end:workflow]


async def main(database_url: str = "sqlite://") -> None:
    runtime = await Runtime.open(database_url)
    await runtime.migrate()
    runtime.register(build_graph())
    scope = Scope.system("acme")

    parked = await runtime.run("refund", {"order_id": "A-100", "amount": 120.0}, scope=scope)
    print(f"status: {parked.status.value}, waiting on {parked.waiting_on}")

    # Later, from a web handler, a chat bot or the command line: deliver the person's answer.
    await runtime.signal(parked.run_id, "review", {"approved": True, "by": "dana"})

    # A worker would pick the run up by itself. Without one, drive it by hand.
    final = await runtime.drive(parked.run_id)
    print(f"status: {final.status.value}")
    for line in (final.result or {}).get("log", []):
        print(f"  {line}")

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
