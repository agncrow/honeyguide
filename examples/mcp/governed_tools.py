"""An agent uses an MCP server's tools. Reads run; a refund waits for a person.

The shop's MCP server (``servers/shop.py``) runs in its own process. Its read tools become
the agent's tools: every call is journaled, and what they return counts as text from
outside, because the server could return anything. Its other tools become actions, so a
refund goes through the action plane like any other write. The default policy sees that the
order details came from outside and asks a person, who approves the exact call. The refund
then runs once, and its answer goes back to the agent and into the ledger.

Run it from the repository root::

    uv run python examples/mcp/governed_tools.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from pydantic import BaseModel

from honeyguide.actions import ActionPlane
from honeyguide.actions.mcp import MCPServer
from honeyguide.core import (
    END,
    START,
    Agent,
    Graph,
    ModelRequest,
    ModelResponse,
    Principal,
    Scope,
)
from honeyguide.core.db import connect
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import Runtime

SERVER = Path(__file__).resolve().parent / "servers" / "shop.py"
SCOPE = Scope.system("acme")
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))


class Ticket(BaseModel):
    order_id: str
    answer: str = ""


def model(request: ModelRequest) -> ModelResponse:
    """What a model would do: look the order up, refund the second charge, then report."""
    said = [message for message in request.messages if message.role != "system"]
    if len(said) == 1:
        return ModelResponse(tool_calls=[tool_call("find_order", {"order_id": "A-100"})])
    if len(said) == 3:
        order = json.loads(said[-1].text())
        refund = {
            "order_id": order["order_id"],
            "amount_cents": order["amount_cents"],
            "rationale": "The card was charged twice; this refunds the second charge.",
        }
        return ModelResponse(tool_calls=[tool_call("propose_shop__refund_order", refund)])
    # The action's result comes first, then what the server answered.
    answer = said[-1].text().split("\n", 1)[1]
    refund = json.loads(answer)
    return ModelResponse(content=f"Refunded {refund['amount_cents']} cents as {refund['refund_id']}.")


async def main() -> None:
    # --8<-- [start:connect]
    shop = MCPServer("shop", command=[sys.executable, str(SERVER)])
    async with shop:
        support = Agent(
            "support",
            instructions="Fix billing problems. Refund a double charge.",
            tools=shop.tools(),  # the read tools
            actions=shop.action_names("refund_order"),  # the write tools this agent may ask for
            input=lambda ticket, handoff: f"Order {ticket.order_id} was charged twice.",
            output_key="answer",
        )
        # --8<-- [end:connect]
        print("== The shop's MCP server ==")
        print(f"read tools, for the agent: {', '.join(tool.name for tool in shop.tools())}")
        actions = shop.actions()
        writes = [f"{spec.name} ({spec.risk.name.lower()} risk)" for spec in actions]
        print(f"write tools, as actions: {', '.join(writes)}")

        db = connect("sqlite://")
        await db.open()
        # --8<-- [start:plane]
        plane = ActionPlane(db, registry=actions, connectors={"shop": shop})
        runtime = Runtime(db, model=ScriptedModel(model), actions=plane)
        plane.connect(runtime)
        # --8<-- [end:plane]
        await runtime.migrate()
        await plane.migrate()
        graph = Graph("support", Ticket)
        graph.add_node(support)
        graph.add_edge(START, "support")
        graph.add_edge("support", END)
        runtime.register(graph)

        print("\n== The agent handles a double charge ==")
        parked = await runtime.run("support", {"order_id": "A-100"}, scope=SCOPE)
        print(f"run {parked.status.value}")
        (request,) = await plane.approvals.inbox(DANA)
        print(f"dana is asked to approve: {request.summary}")
        print(f"  because: {request.reasons[0]}")
        print(f"  the agent's reason: {request.rationale}")
        await plane.approvals.approve(request.approval_id, scope=DANA)

        done = await runtime.drive(parked.run_id)
        assert done.result is not None
        print(f"run {done.status.value}")
        print(f"the agent says: {done.result['answer']}")

        (refund,) = await plane.list_actions(scope=SCOPE)
        assert refund.receipt is not None
        print(f"ledger: {refund.action} {refund.state.value}, the server answered {refund.receipt.output}")
        print(
            f"what the agent read counts as outside text: {refund.proposal.provenance.has_untrusted_text()}"
        )
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
