"""The governed MCP proxy: an MCP client calls the tools of MCP servers, and the action plane governs the writes."""

from __future__ import annotations

import asyncio
import socket
import sys
import textwrap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import mcp
import pytest
import uvicorn
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer as SDKServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, SimulatedCrm, Write
from honeyguide.actions.mcp import MCPServer
from honeyguide.core import END, START, Context, Graph, Principal, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.runtime import Runtime
from honeyguide.server import ApiKey
from honeyguide.server.mcp_proxy import IDEMPOTENCY_META, RUN_STATUS_TOOL, STATUS_TOOL, MCPProxy, WorkflowTool

ANN = Scope(tenant_id="default", principal=Principal(id="ann", roles=("approver",)))
SYSTEM = Scope.system("default")


class Rating(BaseModel):
    lead_id: str
    rating: str


def shop_server() -> tuple[SDKServer, dict[str, int]]:
    """An in-process MCP server: a read tool, a write marked as not destructive, and a write without hints."""
    counts = {"refunds": 0, "cancels": 0}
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
        counts["cancels"] += 1
        return f"cancelled {order_id}"

    return server, counts


class Shop:
    def __init__(self, db: Database, **options: Any) -> None:
        self.sdk, self.counts = shop_server()
        self.proxy = MCPProxy([MCPServer("shop", transport=self.sdk)], user="dana", **options)
        self.db = db

    @asynccontextmanager
    async def client(self) -> AsyncIterator[mcp.Client]:
        async with self.proxy.running(self.db), mcp.Client(self.proxy.server) as client:
            yield client

    async def approval_of(self, result: CallToolResult) -> str:
        assert result.structured_content is not None, result
        approval_id = result.structured_content["approval_id"]
        assert isinstance(approval_id, str)
        return approval_id

    @property
    def plane(self) -> Any:
        assert self.proxy.plane is not None
        return self.proxy.plane


def text(result: CallToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def action_id(result: CallToolResult) -> str:
    assert result.meta is not None, result
    value = result.meta["honeyguide/action-id"]
    assert isinstance(value, str)
    return value


REFUND = {"order_id": "A-1", "amount_cents": 4200}


async def test_the_client_sees_every_tool_and_reads_pass_through(db: Database) -> None:
    shop = Shop(db, wait=0)
    async with shop.client() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        found = await client.call_tool("shop__find_order", {"order_id": "A-1"})
        missing = await client.call_tool("shop__find_order", {"order_id": "missing"})

    assert sorted(tools) == [STATUS_TOOL, "shop__cancel_order", "shop__find_order", "shop__refund_order"]
    assert (
        tools["shop__find_order"].annotations is not None
        and tools["shop__find_order"].annotations.read_only_hint
    )
    assert tools["shop__find_order"].description == "Look up an order."
    assert "Honeyguide governs this tool" in (tools["shop__refund_order"].description or "")
    assert tools["shop__refund_order"].input_schema["required"] == ["order_id", "amount_cents"]
    assert found.structured_content == {"order_id": "A-1", "status": "charged twice", "amount_cents": 4200}
    assert missing.is_error and "no order with that id" in text(missing)  # the server's own answer


async def test_a_write_goes_through_the_plane_and_is_sent_once(db: Database) -> None:
    shop = Shop(db, wait=0)
    async with shop.client() as client:
        first = await client.call_tool("shop__refund_order", REFUND)
        again = await client.call_tool("shop__refund_order", REFUND)  # a client that tries again
        record = await shop.plane.get(action_id(first))

    assert not first.is_error and first.structured_content == {"refund_id": "R-1", **REFUND}
    assert action_id(again) == action_id(first) and again.structured_content == first.structured_content
    assert shop.counts["refunds"] == 1
    assert record.action == "shop.refund_order" and record.proposal.proposed_by == "user:dana"


async def test_after_a_read_from_outside_a_medium_write_waits_for_a_person(
    db: Database, fake_clock: FakeClock
) -> None:
    shop = Shop(db, wait=0, remember_reads=3600, clock=fake_clock)
    async with shop.client() as client:
        # The server's trust is EXTERNAL: outsiders may have written what it answers.
        await client.call_tool("shop__find_order", {"order_id": "A-1"})
        waiting = await client.call_tool("shop__refund_order", REFUND)
        before = shop.counts["refunds"]
        await shop.plane.approvals.approve(await shop.approval_of(waiting), scope=ANN)
        done = await client.call_tool(STATUS_TOOL, {"action_id": action_id(waiting)})
        fake_clock.advance(3601)  # an hour later the read no longer counts
        later = await client.call_tool("shop__refund_order", {**REFUND, "amount_cents": 100})

    assert not waiting.is_error and "waits for a person's approval" in text(waiting)
    assert (
        waiting.structured_content is not None and waiting.structured_content["status"] == "awaiting_approval"
    )
    assert before == 0 and done.structured_content == {"refund_id": "R-1", **REFUND}
    assert later.structured_content == {"refund_id": "R-2", **REFUND, "amount_cents": 100}


async def test_a_client_with_outside_tools_of_its_own_is_never_trusted(db: Database) -> None:
    shop = Shop(db, wait=0, untrusted_client=True)
    async with shop.client() as client:
        waiting = await client.call_tool("shop__refund_order", REFUND)

    assert (
        waiting.structured_content is not None and waiting.structured_content["status"] == "awaiting_approval"
    )
    assert shop.counts["refunds"] == 0


async def test_a_destructive_call_approved_while_it_waits_answers_with_the_result(db: Database) -> None:
    shop = Shop(db, wait=10, poll_interval=0.05)

    async def approve_when_asked() -> None:
        while True:
            requests = await shop.plane.approvals.list_requests(tenant_id="default")
            if requests:
                await shop.plane.approvals.approve(requests[0].approval_id, scope=ANN)
                return
            await asyncio.sleep(0.02)

    async with shop.client() as client:
        result, _ = await asyncio.gather(
            client.call_tool("shop__cancel_order", {"order_id": "A-1"}), approve_when_asked()
        )

    # A write answers with the tool's structured content; this SDK puts a returned string under "result".
    assert result.structured_content == {"result": "cancelled A-1"} and shop.counts["cancels"] == 1


async def test_a_rejected_call_is_an_error_and_calling_again_asks_again(db: Database) -> None:
    shop = Shop(db, wait=0)
    async with shop.client() as client:
        waiting = await client.call_tool("shop__cancel_order", {"order_id": "A-1"})
        await shop.plane.approvals.reject(await shop.approval_of(waiting), scope=ANN, comment="not this one")
        rejected = await client.call_tool(STATUS_TOOL, {"action_id": action_id(waiting)})
        again = await client.call_tool("shop__cancel_order", {"order_id": "A-1"})

    assert rejected.is_error and "the call was rejected: rejected by ann: not this one" in text(rejected)
    assert action_id(again) != action_id(waiting) and "waits for a person's approval" in text(again)
    assert shop.counts["cancels"] == 0


async def test_an_application_on_the_same_database_leaves_the_proxys_calls_alone(db: Database) -> None:
    """Each plane's housekeeping skips the actions it does not declare.

    So the proxy can share a database with an application, and a person can decide on the
    proxy's calls on the application's approvals page.
    """
    crm = SimulatedCrm(db)
    registry = ActionRegistry()

    @registry.action("lead.rate", connector="crm", object_type="Lead", fields=["Rating"], risk="high")
    def rate(p: Rating) -> Write:
        return Write.update(p.lead_id, {"Rating": p.rating})

    application = ActionPlane(db, registry=registry, connectors={"crm": crm})
    await application.migrate()
    await crm.migrate()
    await crm.seed("default", "Lead", "L1", {"Rating": "cold"})
    await crm.seed("default", "Lead", "L2", {"Rating": "cold"})

    async def rated(lead_id: str) -> str:
        proposed = await application.propose(
            "lead.rate",
            {"lead_id": lead_id, "rating": "hot"},
            scope=SYSTEM,
            idempotency_key=f"rate-{lead_id}",
        )
        await application.approvals.approve(proposed.approval_id or "", scope=ANN)
        return proposed.action_id

    shop = Shop(db, wait=0)
    async with shop.client() as client:
        waiting = await client.call_tool("shop__cancel_order", {"order_id": "A-1"})
        await application.approvals.approve(await shop.approval_of(waiting), scope=ANN)
        first = await rated("L1")
        await application.tick()  # what the approvals page and the application's worker do
        proxied = await shop.plane.ledger.get(action_id(waiting))
        second = await rated("L2")
        await shop.plane.tick()  # the proxy's own housekeeping, every few seconds
        done = await client.call_tool(STATUS_TOOL, {"action_id": action_id(waiting)})

    assert proxied.state is ActionState.AWAITING_APPROVAL  # decided, and left to the proxy
    assert done.structured_content == {"result": "cancelled A-1"} and shop.counts["cancels"] == 1
    assert (await application.ledger.get(first)).state is ActionState.SUCCEEDED
    assert (await application.ledger.get(second)).state is ActionState.AWAITING_APPROVAL
    await application.tick()
    assert (await application.ledger.get(second)).state is ActionState.SUCCEEDED


async def test_the_same_call_after_the_window_is_a_new_one(db: Database, fake_clock: FakeClock) -> None:
    shop = Shop(db, wait=0, repeat_window=600, clock=fake_clock)
    async with shop.client() as client:
        first = await client.call_tool("shop__refund_order", REFUND)
        fake_clock.advance(590)
        retried = await client.call_tool("shop__refund_order", REFUND)  # within ten minutes, across a period
        fake_clock.advance(700)
        later = await client.call_tool("shop__refund_order", REFUND)

    assert action_id(retried) == action_id(first) and action_id(later) != action_id(first)
    assert shop.counts["refunds"] == 2


async def test_a_client_can_name_the_action_itself(db: Database) -> None:
    shop = Shop(db, wait=0)
    async with shop.client() as client:
        first = await client.call_tool("shop__refund_order", REFUND, meta={IDEMPOTENCY_META: "refund-A-1"})
        same = await client.call_tool("shop__refund_order", REFUND, meta={IDEMPOTENCY_META: "refund-A-1"})
        other = await client.call_tool(
            "shop__refund_order", {**REFUND, "amount_cents": 1}, meta={IDEMPOTENCY_META: "refund-A-1"}
        )

    assert action_id(same) == action_id(first) and shop.counts["refunds"] == 1
    assert other.is_error and "was already used for a different proposal" in text(other)


async def test_unknown_tools_and_actions_are_refused(db: Database) -> None:
    shop = Shop(db, wait=0)
    async with shop.client() as client:
        with pytest.raises(mcp.MCPError, match="unknown tool: shop__nope"):
            await client.call_tool("shop__nope", {})
        missing = await client.call_tool(STATUS_TOOL, {"action_id": "act_nothing"})
        bad = await client.call_tool("shop__refund_order", {"order_id": "A-1"})  # no amount

    assert missing.is_error and "there is no action 'act_nothing'" in text(missing)
    assert bad.is_error and "the call was invalid" in text(bad) and shop.counts["refunds"] == 0


def test_a_proxy_that_is_set_up_wrongly_says_so() -> None:
    with pytest.raises(ConfigurationError, match="needs MCP servers, or an app"):
        MCPProxy([])
    with pytest.raises(ConfigurationError, match="give app as well"):
        MCPProxy(workflows=["refund"])
    sdk, _ = shop_server()
    twice = [MCPServer("shop", transport=sdk), MCPServer("shop", transport=sdk)]
    with pytest.raises(ConfigurationError, match="two MCP servers are named shop"):
        MCPProxy(twice)
    with pytest.raises(ConfigurationError, match="needs api_keys"):
        MCPProxy([MCPServer("shop", transport=sdk)]).http_app()


async def test_tools_with_the_same_name_need_the_prefix(db: Database) -> None:
    one, _ = shop_server()
    two, _ = shop_server()
    proxy = MCPProxy([MCPServer("a", transport=one), MCPServer("b", transport=two)], prefix=False)

    with pytest.raises(ConfigurationError, match="two tools would be listed as 'find_order'"):
        async with proxy.running(db):
            pass


# -- workflows as tools -----------------------------------------------------------------------------


class Refund(BaseModel):
    order_id: str
    amount_cents: int
    reason: str = ""
    refund_id: str = ""


def workflows() -> list[Graph[Any]]:
    async def issue(ctx: Context, state: Refund) -> dict[str, Any]:
        if state.order_id == "broken":
            raise RuntimeError("the payment service is down")
        # A large refund waits for a person's go-ahead before it is issued.
        if state.amount_cents > 10_000 and await ctx.wait_signal("go-ahead") is None:
            return {"refund_id": ""}
        number = ctx.uuid()
        return {"refund_id": f"R-{number[:8]}"}

    refund = Graph("refund", Refund, description="Refund part or all of an order.")
    refund.add_node("issue", issue)
    refund.add_edge(START, "issue")
    refund.add_edge("issue", END)

    async def look(ctx: Context, state: Refund) -> dict[str, Any]:
        return {"reason": f"order {state.order_id} looks fine"}

    check = Graph("check-order", Refund)
    check.add_node("look", look)
    check.add_edge(START, "look")
    check.add_edge("look", END)
    return [refund, check]


def build(db: Database) -> Runtime:
    runtime = Runtime(db)
    for graph in workflows():
        runtime.register(graph)
    return runtime


@asynccontextmanager
async def flows(db: Database, **options: Any) -> AsyncIterator[tuple[MCPProxy, mcp.Client]]:
    options.setdefault("user", "dana")
    options.setdefault("poll_interval", 0.02)
    proxy = MCPProxy(app=build, **options)
    async with proxy.running(db), mcp.Client(proxy.server) as client:
        yield proxy, client


def run_id(result: CallToolResult) -> str:
    assert result.meta is not None, result
    value = result.meta["honeyguide/run-id"]
    assert isinstance(value, str)
    return value


async def test_a_workflow_is_a_tool_whose_call_answers_with_the_result(db: Database) -> None:
    async with flows(
        db, workflows=[WorkflowTool("refund", fields=["order_id", "amount_cents", "reason"])]
    ) as (
        proxy,
        client,
    ):
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        done = await client.call_tool("refund", {"order_id": "A-1", "amount_cents": 4200})
        again = await client.call_tool("refund", {"order_id": "A-1", "amount_cents": 4200})
        assert proxy.runtime is not None
        record = await proxy.runtime.get(run_id(done))

    assert sorted(tools) == [RUN_STATUS_TOOL, "refund"]
    schema = tools["refund"].input_schema
    assert sorted(schema["properties"]) == ["amount_cents", "order_id", "reason"]
    assert schema["required"] == ["order_id", "amount_cents"]
    assert (tools["refund"].description or "").startswith("Refund part or all of an order.")
    assert not done.is_error, text(done)
    assert done.structured_content is not None and done.structured_content["refund_id"].startswith("R-")
    assert run_id(again) == run_id(done)
    assert (record.principal.id, record.tags) == ("dana", {"mcp_proxy": "honeyguide"})


async def test_a_run_that_has_to_wait_answers_with_its_run_id(db: Database) -> None:
    async with flows(db, workflows=["refund"], wait=0.5) as (proxy, client):
        waiting = await client.call_tool("refund", {"order_id": "A-2", "amount_cents": 50_000})
        assert proxy.runtime is not None
        await proxy.runtime.signal(run_id(waiting), "go-ahead", {"by": "ops"})
        for _ in range(100):
            status = await client.call_tool(RUN_STATUS_TOOL, {"run_id": run_id(waiting)})
            if status.structured_content and status.structured_content.get("refund_id"):
                break
            await asyncio.sleep(0.02)
        unknown = await client.call_tool(RUN_STATUS_TOOL, {"run_id": "run_nothing"})

    assert not waiting.is_error
    assert text(waiting).startswith("Not done yet: the run is waiting, waiting for go-ahead")
    assert waiting.structured_content == {
        "status": "waiting",
        "run_id": run_id(waiting),
        "waiting_on": ["go-ahead"],
    }
    assert status.structured_content is not None and status.structured_content["refund_id"].startswith("R-")
    assert unknown.is_error and "there is no run 'run_nothing'" in text(unknown)


async def test_a_failed_run_is_an_error_and_calling_again_starts_a_new_one(db: Database) -> None:
    async with flows(db) as (_, client):
        tools = sorted(tool.name for tool in (await client.list_tools()).tools)
        first = await client.call_tool("refund", {"order_id": "broken", "amount_cents": 100})
        second = await client.call_tool("refund", {"order_id": "broken", "amount_cents": 100})
        bad = await client.call_tool("refund", {"order_id": "A-3"})
        narrowed = await client.call_tool("check-order", {"order_id": "A-3", "amount_cents": 1})

    assert tools == ["check-order", RUN_STATUS_TOOL, "refund"]
    assert first.is_error and "Not done: the run failed: the payment service is down" in text(first)
    assert run_id(second) != run_id(first)
    assert bad.is_error and "does not satisfy Refund" in text(bad)
    assert narrowed.structured_content is not None
    assert narrowed.structured_content["reason"] == "order A-3 looks fine"


async def test_fields_a_workflow_tool_does_not_take_are_refused(db: Database) -> None:
    async with flows(
        db, workflows=[WorkflowTool("refund", name="refund_order", fields=["order_id", "amount_cents"])]
    ) as (
        _,
        client,
    ):
        refused = await client.call_tool(
            "refund_order", {"order_id": "A-4", "amount_cents": 1, "refund_id": "R-mine"}
        )

    assert refused.is_error and text(refused) == "refund_order: refund_id cannot be given"


async def test_a_workflow_tool_set_up_wrongly_says_so(db: Database) -> None:
    with pytest.raises(ConfigurationError, match="needs amount_cents: add them to fields"):
        async with flows(db, workflows=[WorkflowTool("refund", fields=["order_id"])]):
            pass
    with pytest.raises(ConfigurationError, match="the app has no workflow 'payout'"):
        async with flows(db, workflows=["payout"]):
            pass


async def test_workflows_and_mcp_tools_side_by_side(db: Database) -> None:
    sdk, counts = shop_server()
    proxy = MCPProxy([MCPServer("shop", transport=sdk)], app=build, workflows=["check-order"], user="dana")
    async with proxy.running(db), mcp.Client(proxy.server) as client:
        tools = sorted(tool.name for tool in (await client.list_tools()).tools)
        checked = await client.call_tool("check-order", {"order_id": "A-5", "amount_cents": 1})

    assert tools == [
        "check-order",
        STATUS_TOOL,
        RUN_STATUS_TOOL,
        "shop__cancel_order",
        "shop__find_order",
        "shop__refund_order",
    ]
    assert not checked.is_error and counts == {"refunds": 0, "cancels": 0}


# -- over HTTP ---------------------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def test_over_http_a_request_needs_a_key_and_acts_for_its_owner(db: Database) -> None:
    import httpx2

    shop = Shop(db, wait=0)
    port = free_port()
    keys = [ApiKey("key-ops", tenant="acme", principal="ops-bot"), ApiKey("key-other", tenant="globex")]
    app = shop.proxy.http_app(api_keys=keys)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on", log_level="warning")
    )
    url = f"http://127.0.0.1:{port}/mcp"
    async with shop.proxy.running(db):
        serving = asyncio.create_task(server.serve())
        try:
            while not server.started:  # noqa: ASYNC110 - uvicorn offers no event to wait on
                await asyncio.sleep(0.02)
            async with httpx.AsyncClient() as plain:
                refused = await plain.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            transport = streamable_http_client(
                url, http_client=httpx2.AsyncClient(headers={"Authorization": "Bearer key-ops"})
            )
            async with mcp.Client(transport) as client:
                listed = await client.list_tools()
                done = await client.call_tool("shop__refund_order", REFUND)
            record = await shop.plane.get(action_id(done))
        finally:
            server.should_exit = True
            await serving

    assert refused.status_code == 401 and refused.headers["www-authenticate"] == "Bearer"
    assert STATUS_TOOL in {tool.name for tool in listed.tools}
    assert done.structured_content == {"refund_id": "R-1", **REFUND}
    assert (record.tenant_id, record.proposal.proposed_by) == ("acme", "user:ops-bot")


# -- the command ------------------------------------------------------------------------------------

SHOP_SCRIPT = '''
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

server = MCPServer("shop")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def find_order(order_id: str) -> dict[str, Any]:
    """Look up an order."""
    return {"order_id": order_id, "amount_cents": 4200}


@server.tool(annotations=ToolAnnotations(destructive_hint=False))
def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of an order."""
    return {"refund_id": "R-1", "order_id": order_id, "amount_cents": amount_cents}


server.run()
'''

PROXY_SCRIPT = """
import sys

from honeyguide.actions.mcp import MCPServer
from honeyguide.server.mcp_proxy import MCPProxy

proxy = MCPProxy([MCPServer("shop", command=[sys.executable, "shop.py"])], user="dana", wait=0)
"""


async def test_the_command_serves_the_proxy_over_stdio(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text(textwrap.dedent(SHOP_SCRIPT))
    (tmp_path / "governed.py").write_text(textwrap.dedent(PROXY_SCRIPT))
    command = [
        sys.executable,
        "-c",
        "from honeyguide.cli.main import cli; cli()",
        "mcp-proxy",
        "--proxy",
        "governed:proxy",
        "--db",
        f"sqlite:///{tmp_path / 'proxy.db'}",
    ]
    # The proxy is itself an MCP server, so Honeyguide's own client can talk to it.
    async with MCPServer("governed", command=command, cwd=tmp_path, timeout=60) as governed:
        names = [tool.name for tool, _ in governed.tool_definitions()]
        found = await governed.forward("shop__find_order", {"order_id": "A-1"})

    assert sorted(names) == [STATUS_TOOL, "shop__find_order", "shop__refund_order"]
    assert found.structured_content == {"order_id": "A-1", "amount_cents": 4200}


FLOWS_SCRIPT = """
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph
from honeyguide.runtime import Runtime
from honeyguide.server.mcp_proxy import MCPProxy, WorkflowTool


class Greeting(BaseModel):
    name: str
    text: str = ""


async def greet(ctx: Context, state: Greeting) -> dict[str, Any]:
    return {"text": f"Hello, {state.name}."}


def build(db):
    graph = Graph("greet", Greeting, description="Greet someone by name.")
    graph.add_node("greet", greet)
    graph.add_edge(START, "greet")
    graph.add_edge("greet", END)
    runtime = Runtime(db)
    runtime.register(graph)
    return runtime


proxy = MCPProxy(app=build, workflows=[WorkflowTool("greet", fields=["name"])], user="dana")
"""


async def test_the_command_serves_workflows_over_stdio(tmp_path: Path) -> None:
    (tmp_path / "flows.py").write_text(textwrap.dedent(FLOWS_SCRIPT))
    command = [
        sys.executable,
        "-c",
        "from honeyguide.cli.main import cli; cli()",
        "mcp-proxy",
        "--proxy",
        "flows:proxy",
        "--db",
        f"sqlite:///{tmp_path / 'flows.db'}",
    ]
    async with MCPServer("flows", command=command, cwd=tmp_path, timeout=60, reads=["greet"]) as flows:
        names = [tool.name for tool, _ in flows.tool_definitions()]
        greeted = await flows.forward("greet", {"name": "Ada"})

    assert sorted(names) == ["greet", RUN_STATUS_TOOL]
    assert greeted.structured_content == {"name": "Ada", "text": "Hello, Ada."}
