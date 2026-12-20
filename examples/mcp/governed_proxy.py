"""Any MCP client, through the governed proxy: reads pass, a refund waits for a person, a retry is not a second refund.

The proxy stands between an MCP client and the shop's MCP server (``servers/shop.py``, in a
process of its own). The client here is the MCP SDK's, in the same process, standing in for
Claude Desktop, Claude Code or Cursor. It looks an order up, which passes through, and asks
for a refund. The refund is an action: the default policy sees that the order came from a
server whose answers anyone could have written and asks a person, who approves the exact
call. When the client sends the same call again, as clients do after a timeout, it gets the
first refund back instead of a second one.

Run it from the repository root::

    uv run python examples/mcp/governed_proxy.py
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import mcp
from mcp_types import CallToolResult

from honeyguide.actions.mcp import MCPServer
from honeyguide.core import Principal, Scope
from honeyguide.core.db import connect
from honeyguide.server.mcp_proxy import STATUS_TOOL, MCPProxy

SERVER = Path(__file__).resolve().parent / "servers" / "shop.py"
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))

# --8<-- [start:proxy]
proxy = MCPProxy(
    [MCPServer("shop", command=[sys.executable, str(SERVER)])],
    tenant="acme",
    user="sam",  # whom calls over stdio act for
    wait=0,  # answer at once when a call needs approval; the default waits 30 seconds
)
# --8<-- [end:proxy]


def said(result: CallToolResult) -> str:
    """The text of an answer, without the ids that differ from run to run."""
    text = " ".join(getattr(block, "text", "") for block in result.content)
    return re.sub(r"\b(apr|act)_[0-9a-f]+", r"\1_...", text)


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    # --8<-- [start:run]
    async with proxy.running(db) as plane, mcp.Client(proxy.server) as client:
        # --8<-- [end:run]
        print("== What the client sees ==")
        for tool in (await client.list_tools()).tools:
            reads = tool.annotations is not None and tool.annotations.read_only_hint
            print(f"{tool.name}: {'reads' if reads else 'changes things'}")

        print("\n== A refund of a double charge ==")
        order = await client.call_tool("shop__find_order", {"order_id": "A-100"})
        print(f"shop__find_order answers: {order.structured_content}")
        refund = {"order_id": "A-100", "amount_cents": 4200}
        waiting = await client.call_tool("shop__refund_order", refund)
        print(f"shop__refund_order answers: {said(waiting)}")

        (request,) = await plane.approvals.inbox(DANA)
        print(f"dana is asked to approve: {request.summary}")
        print(f"  because: {request.reasons[0]}")
        await plane.approvals.approve(request.approval_id, scope=DANA)
        assert waiting.structured_content is not None
        done = await client.call_tool(STATUS_TOOL, {"action_id": waiting.structured_content["action_id"]})
        print(f"{STATUS_TOOL} answers: {done.structured_content}")

        print("\n== The client sends the same call again ==")
        again = await client.call_tool("shop__refund_order", refund)
        print(f"shop__refund_order answers: {again.structured_content}")
        refunds = await client.call_tool("shop__list_refunds", {})
        assert refunds.structured_content is not None
        print(f"refunds made: {len(refunds.structured_content['result'])}")

        print("\n== A tool that says nothing about itself ==")
        deleted = await client.call_tool("shop__delete_customer", {"customer": "Ada"})
        print(f"shop__delete_customer answers: {said(deleted)}")
        (request,) = await plane.approvals.inbox(DANA)
        print(f"  because: {request.reasons[0]}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
