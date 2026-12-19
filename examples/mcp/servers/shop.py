"""A small shop's MCP server. ``governed_tools.py`` starts it; it is not an example on its own.

It is written with the MCP Python SDK, as any MCP server could be. Two tools only read and
say so in their annotations. The other two change things: one is marked as not
destructive, the other carries no annotations, so a client has to presume the worst.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

server = MCPServer("shop")

ORDERS = {"A-100": {"order_id": "A-100", "customer": "Ada", "amount_cents": 4200, "times_charged": 2}}
REFUNDS: list[dict[str, Any]] = []


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def find_order(order_id: str) -> dict[str, Any]:
    """Look up an order: its amount and how many times the card was charged."""
    order = ORDERS.get(order_id)
    if order is None:
        raise ToolError(f"there is no order {order_id}")
    return order


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_refunds() -> list[dict[str, Any]]:
    """Every refund made so far."""
    return REFUNDS


@server.tool(annotations=ToolAnnotations(destructive_hint=False))
def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of an order to the customer's card."""
    refund = {"refund_id": f"R-{len(REFUNDS) + 1}", "order_id": order_id, "amount_cents": amount_cents}
    REFUNDS.append(refund)
    return refund


@server.tool()
def delete_customer(customer: str) -> str:
    """Delete a customer and all of their orders."""
    return f"deleted {customer}"


if __name__ == "__main__":
    server.run()
