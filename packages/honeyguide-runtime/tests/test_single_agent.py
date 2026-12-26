"""One agent run in one call, and a runtime whose model is named by a string."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, ClassVar, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, computed_field

from honeyguide.core import (
    Agent,
    AgentResult,
    Budget,
    Handoff,
    HandoffTarget,
    ModelRequest,
    ModelResponse,
    RunStatus,
    Scope,
    tool,
)
from honeyguide.core.db import Database
from honeyguide.core.errors import CallFailedError, ConfigurationError, PermanentError, RateLimitedError
from honeyguide.core.memory import ContextQuery
from honeyguide.core.state import STORED
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.routing import Router
from honeyguide.routing.testing import mock_router
from honeyguide.runtime import Runtime


class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    order_id: str
    refund: float


class Assign(Handoff):
    schema_version: ClassVar[str] = "1"
    lead_id: str


threads: list[str] = []


def order_status(order_id: str) -> dict[str, Any]:
    """Look up the status of an order."""
    threads.append(threading.current_thread().name)
    return {"order_id": order_id, "status": "charged twice", "amount": 42.5}


def triager(**options: Any) -> Agent:
    return Agent(
        "triage",
        instructions="You triage support tickets. Look up the order first.",
        tools=[order_status],
        output_type=Triage,
        **options,
    )


def triage_script() -> ScriptedModel:
    return ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
            {"category": "billing", "order_id": "A-100", "refund": 42.5},
        ],
        cost_per_call_usd=0.002,
    )


async def test_an_agent_answers_in_one_call() -> None:
    threads.clear()
    model = triage_script()

    result = await triager().run("I was charged twice for order A-100.", model=model)

    assert isinstance(result, AgentResult)
    assert result.status is RunStatus.COMPLETED
    assert result.output == Triage(category="billing", order_id="A-100", refund=42.5)
    assert result.reason is None
    assert result.trace.trajectory() == [
        "triage/model:default",
        "triage/tool:order_status",
        "triage/model:default",
    ]
    assert (result.usage.model_calls, result.usage.tool_calls) == (2, 1)
    assert result.usage.cost_usd == pytest.approx(0.004)
    assert result.run_id == result.trace.run.run_id
    assert result.trace.run.tenant_id == "default"
    # The model is given the text as it is, not a state as JSON.
    assert model.calls[0].messages[1].content == "I was charged twice for order A-100."
    # A plain function is a tool, and it runs in a worker thread.
    assert threads and threads[0] != threading.current_thread().name


@pytest.mark.parametrize("name", ["Support desk", "billing/refunds", "prüfer:1", "(-)"])
async def test_an_agent_can_have_any_name(name: str) -> None:
    """The name also named the workflow, which allows letters, digits, '_', '-' and '.' only."""
    agent = Agent(name, instructions="Say hello.")

    result = await agent.run("hi", model=ScriptedModel(["hello"]))

    assert result.output == "hello"
    assert (await agent.run("hi", model=ScriptedModel(["hello"]))).status is RunStatus.COMPLETED


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    net: float = Field(alias="netPrice")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def gross(self) -> float:
        return round(self.net * 1.2, 2)


@pytest.mark.skipif(not STORED, reason="reading by field name needs pydantic 2.11")
async def test_an_answer_with_aliases_and_computed_fields_is_read_back() -> None:
    agent = Agent("quote", instructions="Quote a price.", output_type=Quote)

    result = await agent.run("hi", model=ScriptedModel([{"netPrice": 10.0}]))

    assert isinstance(result.output, Quote)
    assert (result.output.net, result.output.gross) == (10.0, 12.0)


def test_run_sync_runs_the_agent_from_code_that_is_not_async() -> None:
    result = triager().run_sync("I was charged twice for order A-100.", model=triage_script())
    assert result.status is RunStatus.COMPLETED
    assert isinstance(result.output, Triage)


async def test_run_sync_refuses_to_run_inside_an_event_loop() -> None:
    with pytest.raises(RuntimeError, match=r"await agent\.run"):
        triager().run_sync("hello", model=triage_script())


async def test_an_agent_without_an_output_type_answers_with_text() -> None:
    agent = Agent("greeter", instructions="Greet the person.")
    result = await agent.run("Hello", model=ScriptedModel(["Hi there."]))
    assert result.output == "Hi there."


async def test_a_run_that_runs_out_of_budget_says_why_and_has_no_answer() -> None:
    agent = triager(budget=Budget(max_iterations=2))
    calls = [ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})])] * 3

    result = await agent.run("Keep looking.", model=ScriptedModel(calls))

    assert result.status is RunStatus.STOPPED
    assert result.output is None
    assert result.reason == "agent 'triage' exhausted its budget (max_iterations)"


async def test_a_budget_for_the_run_applies_on_top_of_the_agent_s_own() -> None:
    calls = [ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})])] * 3

    result = await triager().run(
        "Keep looking.", model=ScriptedModel(calls), budget=Budget(max_model_calls=1)
    )

    assert result.status is RunStatus.STOPPED
    # The limit is checked after each call, so the call that passes it is the last one.
    assert result.usage.model_calls == 2
    assert result.reason == "budget exhausted in 'triage': run budget exceeded: max_model_calls used 2 of 1"


async def test_a_run_that_fails_raises_with_the_error() -> None:
    class Broken:
        async def complete(self, request: ModelRequest, **_: Any) -> ModelResponse:
            raise PermanentError("the key is not valid")

    with pytest.raises(
        CallFailedError, match="triage failed: PermanentError: the key is not valid"
    ) as caught:
        await triager().run("Hello", model=Broken())  # type: ignore[arg-type]
    assert caught.value.error_type == "PermanentError"
    assert caught.value.details["run_id"].startswith("run_")


async def test_a_model_that_asks_for_a_pause_is_waited_for() -> None:
    answers: list[ModelResponse | str] = []

    def answer(request: ModelRequest) -> str:
        if not answers:
            answers.append("rate limited")
            # Longer than the runtime waits inline, so the run is parked until it is over.
            raise RateLimitedError("slow down", retry_after=2.1)
        return "Here you are."

    agent = Agent("greeter", instructions="Greet the person.")
    started = asyncio.get_running_loop().time()

    result = await agent.run("Hello", model=ScriptedModel(answer))

    assert result.output == "Here you are."
    assert asyncio.get_running_loop().time() - started >= 2.0


async def test_the_agent_s_own_model_name_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []

    def for_model(cls: type[Router], name: str, **options: Any) -> Router:
        built.append(name)
        router, _ = mock_router([{"id": name}], **options)
        return router

    monkeypatch.setattr(Router, "for_model", classmethod(for_model))
    agent = Agent("greeter", instructions="Greet the person.", model="openai:some-model")

    result = await agent.run("Hello")

    assert built == ["openai:some-model"]
    assert result.output == "openai:some-model: Hello"
    (call,) = result.trace.model_calls()
    assert call.output is not None and call.output["route"]["pinned"] is True


async def test_a_model_passed_to_run_wins_over_the_agent_s_own(monkeypatch: pytest.MonkeyPatch) -> None:
    def for_model(cls: type[Router], name: str, **options: Any) -> Router:
        router, _ = mock_router([{"id": name}], **options)
        return router

    monkeypatch.setattr(Router, "for_model", classmethod(for_model))
    agent = Agent("greeter", instructions="Greet the person.", model="openai:some-model")

    result = await agent.run("Hello", model="openai:another-model")

    assert result.output == "openai:another-model: Hello"


async def test_an_agent_needs_a_model_to_run_on() -> None:
    with pytest.raises(ConfigurationError, match="has no model to run on"):
        await triager().run("Hello")
    with pytest.raises(ConfigurationError, match="has no model to run on"):
        await triager(model="small").run("Hello")


async def test_an_agent_takes_text() -> None:
    with pytest.raises(ConfigurationError, match="takes text"):
        await triager().run({"ticket": "Hello"}, model=triage_script())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"handoffs": [HandoffTarget("assigner", Assign)]}, "hands off"),
        ({"actions": ["lead.assign_owner"]}, "action plane"),
        ({"context": ContextQuery(text="refunds")}, "memory"),
    ],
)
async def test_an_agent_that_needs_a_graph_is_refused(options: dict[str, Any], words: str) -> None:
    agent = Agent("triage", instructions="Triage.", **options)
    with pytest.raises(ConfigurationError, match=f"{words}.*in a graph"):
        await agent.run("Hello", model=ScriptedModel(["x"]))


def test_an_agent_takes_tools_made_with_the_decorator_and_plain_functions() -> None:
    @tool(trust="tenant_verified")
    async def lookup(order_id: str) -> str:
        """Find an order."""
        return order_id

    agent = Agent("triage", instructions="Triage.", tools=[lookup, order_status])

    assert agent.tools[0] is lookup
    spec = agent.tools[1].spec()
    assert (spec.name, spec.description) == ("order_status", "Look up the status of an order.")
    assert spec.parameters["required"] == ["order_id"]


async def test_a_runtime_can_be_given_a_model_by_name_and_closes_the_router(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    runtime = Runtime(db, model="openai:some-model")
    router = runtime.services.model

    assert isinstance(router, Router)
    assert [spec.id for spec in router.catalog] == ["openai:some-model"]
    client = router.providers["openai"]._client  # type: ignore[attr-defined]
    await runtime.close()
    assert client.is_closed


async def test_a_runtime_given_a_gateway_leaves_it_open(db: Database) -> None:
    router, _ = mock_router(["small"])
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    router.aclose = aclose  # type: ignore[method-assign]
    runtime = Runtime(db, model=router)
    await runtime.close()
    assert closed == []


async def test_the_scope_of_the_run_can_be_given() -> None:
    result = await triager().run("Hello", model=triage_script(), scope=Scope.system("acme"))
    assert result.trace.run.tenant_id == "acme"
