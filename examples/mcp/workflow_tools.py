"""Your workflows as tools of the MCP proxy: a call starts a durable run, and the client gets its result.

The proxy offers a workflow of the application, ``refund``, to MCP clients as a tool. The
client here is the MCP SDK's, in the same process, standing in for Claude Desktop, Claude
Code or Cursor. A small refund ends at once, and the call answers with the run's result.
The same call again is the same run, not a second refund. A large refund waits for a
person's go-ahead, so the call answers with the run's id, and the proxy's
``honeyguide_run_status`` tool tells the client later how the run ended.

Run it from the repository root::

    uv run python examples/mcp/workflow_tools.py
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import mcp
from mcp_types import CallToolResult
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph
from honeyguide.core.db import Database, connect
from honeyguide.runtime import Runtime
from honeyguide.server.mcp_proxy import RUN_STATUS_TOOL, MCPProxy, WorkflowTool


class Refund(BaseModel):
    order_id: str
    amount_cents: int
    refund_id: str = ""


async def issue(ctx: Context, state: Refund) -> dict[str, Any]:
    if state.amount_cents > 10_000:  # above 100 USD, a person gives the go-ahead first
        await ctx.wait_signal("go-ahead")
    return {"refund_id": f"R-{state.order_id}"}


# --8<-- [start:proxy]
def build_app(db: Database) -> Runtime:
    refund = Graph("refund", Refund, description="Refund part or all of an order.")
    refund.add_node("issue", issue)
    refund.add_edge(START, "issue")
    refund.add_edge("issue", END)
    runtime = Runtime(db)
    runtime.register(refund)
    return runtime


proxy = MCPProxy(
    app=build_app,
    workflows=[WorkflowTool("refund", name="refund_order", fields=["order_id", "amount_cents"])],
    tenant="acme",
    user="sam",  # whom calls over stdio act for
    wait=1,  # seconds a call waits for its run to end; the default is 30
)
# --8<-- [end:proxy]


def said(result: CallToolResult) -> str:
    """The text of an answer, without the run ids that differ from run to run."""
    text = " ".join(getattr(block, "text", "") for block in result.content)
    return re.sub(r"\brun_[0-9a-f]+", "run_...", text)


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    async with proxy.running(db), mcp.Client(proxy.server) as client:
        print("== What the client sees ==")
        for tool in (await client.list_tools()).tools:
            print(f"{tool.name}: takes {', '.join(sorted(tool.input_schema['properties']))}")

        print("\n== A small refund ==")
        refund = {"order_id": "A-100", "amount_cents": 4200}
        done = await client.call_tool("refund_order", refund)
        print(f"refund_order answers: {done.structured_content}")
        again = await client.call_tool("refund_order", refund)
        assert done.meta is not None
        assert again.meta is not None
        print(
            f"the same call again is the same run: {again.meta['honeyguide/run-id'] == done.meta['honeyguide/run-id']}"
        )

        print("\n== A large refund waits for a person ==")
        waiting = await client.call_tool("refund_order", {"order_id": "A-200", "amount_cents": 50_000})
        print(f"refund_order answers: {said(waiting)}")
        assert waiting.structured_content is not None
        assert proxy.runtime is not None
        run_id = waiting.structured_content["run_id"]
        await proxy.runtime.signal(run_id, "go-ahead", {"by": "dana"})
        await proxy.runtime.wait(run_id, timeout=10)
        status = await client.call_tool(RUN_STATUS_TOOL, {"run_id": run_id})
        print(f"{RUN_STATUS_TOOL} answers: {status.structured_content}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
