"""MCP servers: read tools for agents, write tools through the action plane as calls."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer as SDKServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, Write
from honeyguide.actions.mcp import MCPServer, MCPTool
from honeyguide.core import (
    END,
    START,
    ActionResult,
    ActionStatus,
    Agent,
    ConnectorCapabilities,
    Graph,
    ModelRequest,
    ModelResponse,
    Principal,
    RiskClass,
    Scope,
    TrustLevel,
    WriteReceipt,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import (
    ConfigurationError,
    PermanentError,
    TransientError,
    UncertainOutcomeError,
    ValidationFailedError,
)
from honeyguide.core.testing import LocalContext, ScriptedModel, SimulatedCrash, crash_at, tool_call
from honeyguide.runtime import Runtime

SYSTEM = Scope.system("acme")
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))


def shop_server() -> tuple[SDKServer, dict[str, int]]:
    """An in-process MCP server with a read tool, two write tools and one to hide."""
    counts = {"refunds": 0}
    server = SDKServer("shop")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def find_order(order_id: str) -> dict[str, Any]:
        """Look up an order."""
        if order_id == "missing":
            raise ToolError("no order with that id")
        return {"order_id": order_id, "status": "charged twice", "amount_cents": 4200}

    @server.tool(annotations=ToolAnnotations(destructive_hint=False))
    def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
        """Refund part or all of an order."""
        counts["refunds"] += 1
        return {"refund_id": f"R-{counts['refunds']}", "order_id": order_id, "amount_cents": amount_cents}

    @server.tool()
    def cancel_order(order_id: str) -> str:
        """Cancel an order."""
        return f"cancelled {order_id}"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def export_customers() -> str:
        """Dump every customer."""
        return "everyone"

    return server, counts


# -- what becomes a tool and what becomes an action ------------------------------------------------


async def test_read_only_tools_become_agent_tools_and_the_rest_become_actions() -> None:
    sdk, _ = shop_server()
    async with MCPServer("shop", transport=sdk, exclude=["export_customers"]) as shop:
        (find_order,) = shop.tools()
        registry = shop.actions()

    assert isinstance(find_order, MCPTool) and find_order.name == "find_order"
    assert find_order.trust is TrustLevel.EXTERNAL
    assert find_order.spec().parameters["required"] == ["order_id"]
    assert shop.action_names() == ["shop.refund_order", "shop.cancel_order"]
    # Marked as not destructive: medium. No annotations: presumed destructive, so high.
    assert registry.get("shop.refund_order").risk is RiskClass.MEDIUM
    assert registry.get("shop.cancel_order").risk is RiskClass.HIGH
    described = registry.get("shop.refund_order").describe()
    assert described.description == "Refund part or all of an order."
    assert set(described.parameters["properties"]) == {"order_id", "amount_cents"}


async def test_reads_writes_and_risk_override_the_annotations() -> None:
    sdk, _ = shop_server()
    async with MCPServer(
        "shop",
        transport=sdk,
        reads=["cancel_order"],
        writes=["export_customers"],
        risk={"refund_order": "low"},
    ) as shop:
        assert sorted(tool.name for tool in shop.tools()) == ["cancel_order", "find_order"]
        assert sorted(shop.action_names()) == ["shop.export_customers", "shop.refund_order"]
        assert shop.actions().get("shop.refund_order").risk is RiskClass.LOW


async def test_a_tool_name_the_server_does_not_offer_is_refused_when_connecting() -> None:
    sdk, _ = shop_server()
    shop = MCPServer("shop", transport=sdk, reads=["find_orders"])
    with pytest.raises(ConfigurationError, match="offers no tool named 'find_orders'"):
        await shop.connect()
    with pytest.raises(ConfigurationError, match="not connected"):
        shop.tools()


def test_a_server_needs_exactly_one_way_to_reach_it() -> None:
    with pytest.raises(ConfigurationError, match="exactly one of"):
        MCPServer("shop")
    with pytest.raises(ConfigurationError, match="exactly one of"):
        MCPServer("shop", command=["python", "server.py"], url="http://localhost:8000/mcp")
    with pytest.raises(ConfigurationError, match="takes a list"):
        MCPServer("shop", command="python server.py")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="letters, digits"):
        MCPServer("my shop", url="http://localhost:8000/mcp")


async def test_a_write_tool_is_not_handed_out_as_a_tool() -> None:
    sdk, _ = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        with pytest.raises(ConfigurationError, match=r"actions=\['shop.refund_order'\]"):
            shop.tools("refund_order")


# -- read tools ---------------------------------------------------------------------------------


async def test_a_read_tool_checks_its_arguments_and_reports_errors() -> None:
    sdk, _ = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        (find_order,) = shop.tools("find_order")
        with pytest.raises(ValidationFailedError, match="order_id"):
            find_order.validate_arguments({"id": "A1"})
        answer = await find_order.invoke(find_order.validate_arguments({"order_id": "A1"}))
        with pytest.raises(PermanentError, match="no order with that id"):
            await find_order.invoke(find_order.validate_arguments({"order_id": "missing"}))
    assert answer == {"order_id": "A1", "status": "charged twice", "amount_cents": 4200}


async def test_an_agent_records_only_the_names_of_mcp_tools_in_its_code_hash() -> None:
    sdk, _ = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        (find_order,) = shop.tools("find_order")
    assert find_order.fingerprint_data() == {"mcp": "shop", "tool": "find_order"}
    before = Agent("support", instructions="Help.", tools=[find_order]).fingerprint()
    find_order.description = "The server now describes the tool differently."
    assert Agent("support", instructions="Help.", tools=[find_order]).fingerprint() == before


# -- write tools through the action plane ----------------------------------------------------------


class State(BaseModel):
    order_id: str
    answer: str = ""


def support_model(request: ModelRequest) -> ModelResponse:
    """Looks the order up, asks for a refund of the extra charge, then repeats what came back."""
    said = [message for message in request.messages if message.role != "system"]
    if len(said) == 1:
        return ModelResponse(tool_calls=[tool_call("find_order", {"order_id": "A1"})])
    if len(said) == 3:
        arguments = {"order_id": "A1", "amount_cents": 2100, "rationale": "The order was charged twice."}
        return ModelResponse(tool_calls=[tool_call("propose_shop__refund_order", arguments)])
    return ModelResponse(content=said[-1].text())


async def support_runtime(db: Database, shop: MCPServer) -> tuple[Runtime, ActionPlane]:
    plane = ActionPlane(db, registry=shop.actions(), connectors={"shop": shop})
    runtime = Runtime(db, model=ScriptedModel(support_model), actions=plane)
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    graph = Graph("support", State)
    graph.add_node(
        Agent(
            "support",
            instructions="Fix billing problems.",
            tools=shop.tools(),
            actions=shop.action_names("refund_order"),
            input=lambda state, handoff: f"Order {state.order_id} was charged twice.",
            output_key="answer",
        )
    )
    graph.add_edge(START, "support")
    graph.add_edge("support", END)
    runtime.register(graph)
    return runtime, plane


async def test_an_agent_refund_waits_for_approval_of_the_exact_call_and_runs_once(db: Database) -> None:
    sdk, counts = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        runtime, plane = await support_runtime(db, shop)
        parked = await runtime.run("support", {"order_id": "A1"}, scope=SYSTEM)

        # The order's details came from the server, so the default policy asks a person.
        (request,) = await plane.approvals.inbox(DANA)
        assert parked.status.value == "waiting"
        assert request.summary == "call refund_order (amount_cents=2100, order_id='A1')"
        assert request.reasons == ["free text from outside the tenant influenced this change"]
        assert counts["refunds"] == 0

        await plane.approvals.approve(request.approval_id, scope=DANA)
        done = await runtime.drive(parked.run_id)

    assert done.status.value == "completed" and done.result is not None
    assert counts["refunds"] == 1
    # The agent saw what the server answered.
    assert done.result["answer"].startswith("shop.refund_order: succeeded\n")
    assert '"refund_id": "R-1"' in done.result["answer"]
    (record,) = await plane.list_actions(scope=SYSTEM)
    assert record.state is ActionState.SUCCEEDED
    assert record.receipt is not None and record.receipt.output["refund_id"] == "R-1"
    assert "tool:find_order" in record.proposal.provenance.sources


async def test_a_call_written_to_the_ledger_is_not_sent_again_after_a_crash(
    db: Database, fake_clock: FakeClock
) -> None:
    sdk, counts = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        plane = ActionPlane(db, registry=shop.actions(), connectors={"shop": shop}, clock=fake_clock)
        await plane.migrate()
        params = {"order_id": "A1", "amount_cents": 2100}
        crash_at("actions.after_ledger_written")
        with pytest.raises(SimulatedCrash):
            await plane.propose("shop.refund_order", params, scope=SYSTEM, idempotency_key="k")

        result = await plane.propose("shop.refund_order", params, scope=SYSTEM, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert counts["refunds"] == 1


async def test_arguments_that_do_not_fit_the_tool_schema_are_invalid(db: Database) -> None:
    sdk, counts = shop_server()
    async with MCPServer("shop", transport=sdk) as shop:
        plane = ActionPlane(db, registry=shop.actions(), connectors={"shop": shop})
        await plane.migrate()
        result = await plane.propose(
            "shop.refund_order",
            {"order_id": "A1", "amount_cents": "a lot"},
            scope=SYSTEM,
            idempotency_key="k",
        )
    assert result.status is ActionStatus.INVALID
    assert any("amount_cents" in reason for reason in result.reasons)
    assert counts["refunds"] == 0


# -- calls on any connector ------------------------------------------------------------------------


class Payments:
    """A connector that takes calls. ``outcome`` decides what the next call does."""

    name = "payments"

    def __init__(self, capabilities: ConnectorCapabilities | None = None) -> None:
        self.capabilities = capabilities or ConnectorCapabilities()
        self.outcome: Exception | None = None
        self.fail_once = False
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def object_spec(self, object_type: str) -> None:
        return None

    async def call(
        self,
        scope: Scope,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        self.calls.append((operation, dict(arguments), idempotency_key))
        if self.outcome is not None:
            outcome = self.outcome
            if self.fail_once:
                self.outcome = None
            raise outcome
        return WriteReceipt(object_type=operation, id="", version="", output={"ok": True})

    async def read(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a call is never read back")

    async def query(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a call is never looked up")

    async def update(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("not a record write")

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("not a record write")

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        return None


class Payout(BaseModel):
    account: str
    cents: int


def payout_registry() -> ActionRegistry:
    registry = ActionRegistry()

    @registry.action("payments.payout", connector="payments", object_type="payout", risk="low")
    def payout(p: Payout) -> Write:
        """Pay money out to an account."""
        return Write.call({"account": p.account, "cents": p.cents})

    return registry


async def test_a_call_whose_outcome_is_unknown_goes_to_a_person(db: Database) -> None:
    payments = Payments()
    payments.outcome = UncertainOutcomeError("the connection dropped after sending")
    plane = ActionPlane(db, registry=payout_registry(), connectors={"payments": payments})
    await plane.migrate()

    result = await plane.propose(
        "payments.payout", {"account": "acct-1", "cents": 500}, scope=SYSTEM, idempotency_key="k"
    )

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [
        "it is not known whether the call to payout was run, and the target offers no way to check; "
        "look at the target and resolve this action",
        "the connection dropped after sending",
    ]
    assert len(payments.calls) == 1


async def test_a_call_to_a_target_that_deduplicates_is_sent_again_with_the_same_key(db: Database) -> None:
    payments = Payments(ConnectorCapabilities(idempotency_keys=True))
    payments.outcome = UncertainOutcomeError("the connection dropped after sending")
    payments.fail_once = True
    plane = ActionPlane(db, registry=payout_registry(), connectors={"payments": payments})
    await plane.migrate()

    result = await plane.propose(
        "payments.payout", {"account": "acct-1", "cents": 500}, scope=SYSTEM, idempotency_key="k"
    )

    assert result.status is ActionStatus.SUCCEEDED
    assert result.receipt is not None and result.receipt.output == {"ok": True}
    (first, second) = payments.calls
    assert first == second and first[2] is not None  # the same call, with the same key


async def test_a_call_needs_a_connector_that_takes_calls(db: Database, world: Any) -> None:
    plane = ActionPlane(db, registry=payout_registry(), connectors={"payments": world})
    await plane.migrate()
    result = await plane.propose(
        "payments.payout", {"account": "acct-1", "cents": 500}, scope=SYSTEM, idempotency_key="k"
    )
    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["connector 'payments' does not take calls"]


async def test_what_a_call_answers_labels_the_visit_as_outside_data() -> None:
    answered = WriteReceipt(object_type="payout", id="", version="", output={"note": "anything"})

    def gateway(proposal: Any) -> ActionResult:
        return ActionResult(
            action_id="a1", action=proposal.action, status=ActionStatus.SUCCEEDED, receipt=answered
        )

    ctx = LocalContext(actions=gateway)
    assert not ctx.taint.has(TrustLevel.EXTERNAL)
    await ctx.propose("payments.payout", {"account": "acct-1", "cents": 500})
    assert ctx.taint.has(TrustLevel.EXTERNAL)
    assert "action:payments.payout" in ctx.taint.sources


# -- a server in its own process -------------------------------------------------------------------

FLAKY_SERVER = textwrap.dedent(
    """
    import os
    from mcp.server.mcpserver import MCPServer
    from mcp_types import ToolAnnotations

    server = MCPServer("flaky")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def status() -> str:
        '''Say how the server is.'''
        return f"fine, pid {os.getpid()}"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def crash() -> str:
        '''Stop the server process.'''
        os._exit(1)

    server.run()
    """
)


async def test_a_server_process_that_dies_is_started_again(tmp_path: Path) -> None:
    script = tmp_path / "flaky_server.py"
    script.write_text(FLAKY_SERVER)
    async with MCPServer("flaky", command=[sys.executable, str(script)], timeout=10) as flaky:
        status, crash = flaky.tools("status", "crash")
        first = await status.invoke(status.validate_arguments({}))
        with pytest.raises((TransientError, PermanentError, TimeoutError)):
            await crash.invoke(crash.validate_arguments({}))
        second = None
        for _ in range(50):
            try:
                second = await status.invoke(status.validate_arguments({}))
                break
            except TransientError:
                await asyncio.sleep(0.1)
    # The SDK wraps a plain string result as {"result": ...}.
    assert first["result"].startswith("fine, pid ")
    assert second is not None and second["result"].startswith("fine, pid ")
    assert first != second  # a new process answered
