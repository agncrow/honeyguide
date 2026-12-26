"""What a suite can run: functions, models and workflows."""

from __future__ import annotations

import time
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, SimulatedCrm, Write
from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock, SystemClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.core.tools import tool
from honeyguide.core.trace import Trace
from honeyguide.evals import (
    CallableTarget,
    EvalCase,
    EvalEnv,
    ModelTarget,
    Outcome,
    Step,
    Suite,
    Usage,
    WorkflowTarget,
    as_target,
    case_from_trace,
    check,
    checks,
    run_suite,
)
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")


def env_for(case: EvalCase, *, clock: Any = None, attempt: int = 1) -> EvalEnv:
    return EvalEnv(
        suite="suite",
        case_id=case.id,
        attempt=attempt,
        scope=case.scope_for(SCOPE),
        clock=clock or SystemClock(),
    )


# -- functions ----------------------------------------------------------------------------------


async def test_a_function_gets_the_input_and_its_result_is_the_output() -> None:
    async def shout(question: dict[str, str]) -> dict[str, str]:
        return {"answer": question["text"].upper()}

    case = EvalCase("one", {"text": "hello"})
    outcome = await CallableTarget(shout).run(case, env_for(case))

    assert outcome.output == {"answer": "HELLO"}
    assert outcome.status == "completed"
    assert outcome.latency_ms > 0
    assert CallableTarget(shout).name == "shout"
    assert CallableTarget(shout, name="loud").name == "loud"


async def test_a_plain_function_and_a_blocking_one() -> None:
    def plain(text: str) -> str:
        return text[::-1]

    def slow(text: str) -> str:
        time.sleep(0.01)
        return text

    case = EvalCase("one", "abc")

    assert (await CallableTarget(plain).run(case, env_for(case))).output == "cba"
    assert (await CallableTarget(slow, in_thread=True).run(case, env_for(case))).output == "abc"


async def test_a_function_can_ask_for_the_case_and_the_environment() -> None:
    async def uses_fixtures(case: EvalCase, env: EvalEnv) -> str:
        db = await env.database()
        assert await db.fetch_val("SELECT 1") == 1
        return f"{case.fixtures['plan']} for {env.scope.tenant_id}, attempt {env.attempt}"

    case = EvalCase("one", fixtures={"plan": "pro"})
    env = env_for(case, attempt=3)
    outcome = await CallableTarget(uses_fixtures, with_case=True).run(case, env)
    await env.aclose()

    assert outcome.output == "pro for acme, attempt 3"


async def test_a_function_that_raises_ends_the_attempt_as_an_error() -> None:
    async def broken(_: Any) -> str:
        raise RuntimeError("the agent fell over")

    case = EvalCase("one")
    outcome = await CallableTarget(broken).run(case, env_for(case))

    assert (outcome.status, outcome.error) == ("error", "RuntimeError: the agent fell over")
    assert outcome.output is None


async def test_a_function_may_return_a_whole_outcome() -> None:
    async def agent(_: Any) -> Outcome:
        return Outcome(
            output="done",
            steps=[Step(kind="tool", name="search", input={"q": "x"})],
            usage=Usage(model_calls=2, tool_calls=1, tokens=300, cost_usd=0.004),
            latency_ms=42.0,
        )

    case = EvalCase("one")
    outcome = await CallableTarget(agent).run(case, env_for(case))

    assert outcome.tool_calls("search")[0].input == {"q": "x"}
    assert (outcome.usage.cost_usd, outcome.latency_ms) == (0.004, 42.0)


async def test_a_result_that_cannot_be_kept_is_an_error_of_the_attempt() -> None:
    async def odd(_: Any) -> object:
        return object()

    case = EvalCase("one")
    outcome = await CallableTarget(odd).run(case, env_for(case))

    assert outcome.status == "error"
    assert "not JSON serializable" in (outcome.error or "")


def test_as_target_wraps_functions_and_refuses_the_rest() -> None:
    target = CallableTarget(lambda value: value)

    assert as_target(target) is target
    assert isinstance(as_target(len), CallableTarget)
    with pytest.raises(ConfigurationError, match="neither a target nor a function"):
        as_target(5)


def test_the_seed_of_an_attempt_is_stable_and_its_own() -> None:
    case = EvalCase("one")
    first, again, other = env_for(case), env_for(case), env_for(case, attempt=2)

    assert first.seed == again.seed != other.seed
    assert first.random().random() == again.random().random()


async def test_clean_ups_run_in_reverse_and_the_database_is_closed() -> None:
    case = EvalCase("one")
    env = env_for(case)
    order: list[str] = []

    async def later() -> None:
        order.append("async")

    env.on_close(lambda: order.append("first"))
    env.on_close(later)
    db = await env.database()
    assert await env.database() is db
    await env.aclose()

    assert order == ["async", "first"]
    assert await env.database() is not db
    await env.aclose()


async def test_a_clean_up_that_raises_does_not_keep_the_others_from_running() -> None:
    env = env_for(EvalCase("one"))
    order: list[str] = []

    def fails(problem: str) -> None:
        order.append(problem)
        raise RuntimeError(problem)

    env.on_close(lambda: order.append("first"))
    env.on_close(lambda: fails("second"))
    env.on_close(lambda: fails("third"))
    db = await env.database()

    with pytest.raises(RuntimeError, match="third"):
        await env.aclose()

    assert order == ["third", "second", "first"]
    assert await env.database() is not db
    await env.aclose()
    assert order == ["third", "second", "first"]


# -- one model ----------------------------------------------------------------------------------


async def test_a_model_is_asked_with_the_input_as_the_prompt() -> None:
    model = ScriptedModel(["It is billing."], model="small", cost_per_call_usd=0.002)
    target = ModelTarget(model, task_type="sort", system="You sort tickets.")
    case = EvalCase("one", "I was charged twice.")

    outcome = await target.run(case, env_for(case))

    request = model.calls[0]
    assert [(m.role, m.content) for m in request.messages] == [
        ("system", "You sort tickets."),
        ("user", "I was charged twice."),
    ]
    assert request.task_type == "sort"
    assert outcome.output == "It is billing."
    assert outcome.models == {"sort": "small"}
    assert outcome.model_use["sort"].cost_usd == 0.002
    assert (outcome.usage.model_calls, outcome.usage.cost_usd) == (1, 0.002)
    assert outcome.usage.tokens > 0
    assert outcome.state == {"finish_reason": "stop"}
    assert outcome.model_calls("sort")[0].output["content"] == "It is billing."


async def test_a_structured_answer_is_the_output_and_tool_calls_are_steps() -> None:
    model = ScriptedModel(
        [{"kind": "billing"}, ModelResponse(tool_calls=[tool_call("lookup_invoice", {"invoice": "INV-7"})])]
    )
    target = ModelTarget(model, model="large")
    structured = EvalCase("structured", {"prompt": "Sort it.", "system": "Be brief.", "max_tokens": 50})
    with_tools = EvalCase("tools", {"messages": [{"role": "user", "content": "Find the invoice."}]})

    first = await target.run(structured, env_for(structured))
    second = await target.run(with_tools, env_for(with_tools))

    assert first.output == {"kind": "billing"}
    assert model.calls[0].model == "large"
    assert model.calls[0].max_tokens == 50
    assert [m.content for m in model.calls[0].messages] == ["Be brief.", "Sort it."]
    assert first.models == {"default": "large"}
    assert second.tool_calls("lookup_invoice")[0].input == {"invoice": "INV-7"}
    assert second.state == {"finish_reason": "tool_calls"}
    assert target.name == "large"


async def test_a_table_without_a_prompt_is_sent_as_json_and_a_request_function_wins() -> None:
    model = ScriptedModel(["one", "two"])
    plain = EvalCase("plain", {"b": 2, "a": 1})
    custom = EvalCase("custom", {"topic": "refunds"})

    await ModelTarget(model).run(plain, env_for(plain))
    await ModelTarget(
        model,
        task_type="brief",
        request=lambda case: ModelRequest(messages=[Message.user(f"Write about {case.input['topic']}.")]),
    ).run(custom, env_for(custom))

    assert model.calls[0].messages[0].content == '{"a": 1, "b": 2}'
    assert model.calls[1].messages[0].content == "Write about refunds."
    assert model.calls[1].task_type == "brief"


async def test_the_same_target_can_be_pinned_to_another_model() -> None:
    model = ScriptedModel(lambda request: ModelResponse(content=f"from {request.model}"))
    target = ModelTarget(model, task_type="sort", model="small")
    case = EvalCase("one", "hi")

    other = target.with_model("large")

    assert (await target.run(case, env_for(case))).output == "from small"
    assert (await other.run(case, env_for(case))).models == {"sort": "large"}
    assert (other.task_type, other.name) == ("sort", "large")


async def test_a_model_that_fails_ends_the_attempt_as_an_error() -> None:
    def refuse(request: ModelRequest) -> ModelResponse:
        raise TimeoutError("no answer in time")

    case = EvalCase("one", "hi")
    outcome = await ModelTarget(ScriptedModel(refuse)).run(case, env_for(case))

    assert (outcome.status, outcome.error) == ("error", "TimeoutError: no answer in time")


# -- workflows ----------------------------------------------------------------------------------

KIND = {
    "type": "object",
    "properties": {"kind": {"enum": ["billing", "technical", "other"]}},
    "required": ["kind"],
    "additionalProperties": False,
}

actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


class MoveRegion(BaseModel):
    lead_id: str
    region: str


@actions.action("lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="low")
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


@actions.action("lead.move_region", connector="crm", object_type="Lead", fields=["Region"], risk="high")
def move_region(p: MoveRegion) -> Write:
    """Move the lead to another sales region."""
    return Write.update(p.lead_id, {"Region": p.region})


@tool
async def lookup_invoice(invoice: str) -> dict[str, Any]:
    """Look up an invoice."""
    TOOL_CALLS.append(invoice)
    return {"invoice": invoice, "paid": True}


TOOL_CALLS: list[str] = []


class Ticket(BaseModel):
    text: str
    lead_id: str = "L1"
    kind: str = ""
    region: str = ""
    paid: bool | None = None
    owner: str = ""
    reply: str = ""


async def sort(ctx: Context, state: Ticket) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"What kind of ticket is this? {state.text}")],
            task_type="sort",
            response_schema=KIND,
        )
    )
    return {"kind": response.parsed["kind"]}


async def load(ctx: Context, state: Ticket) -> dict[str, Any]:
    lead = await ctx.lookup("crm", "Lead", state.lead_id, fields=["Region"])
    invoice = await ctx.tool(lookup_invoice, {"invoice": "INV-7"})
    return {"region": lead.get("Region"), "paid": invoice["paid"]}


async def assign(ctx: Context, state: Ticket) -> dict[str, Any]:
    result = await ctx.propose(
        "lead.assign_owner", {"lead_id": state.lead_id, "owner_id": "u1"}, rationale="Ada covers the region."
    )
    return {"owner": "u1" if result.status.value == "succeeded" else ""}


async def answer(ctx: Context, state: Ticket) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"Answer this {state.kind} ticket: {state.text}")], task_type="answer"
        )
    )
    return {"reply": response.content}


def desk_graph(*, extra_lookup: bool = False) -> Graph[Ticket]:
    async def load_twice(ctx: Context, state: Ticket) -> dict[str, Any]:
        await ctx.tool(lookup_invoice, {"invoice": "INV-0"})
        return await load(ctx, state)

    graph = Graph("desk", Ticket)
    graph.add_node("sort", sort)
    graph.add_node("load", load_twice if extra_lookup else load)
    graph.add_node("assign", assign)
    graph.add_node("answer", answer)
    graph.add_edge(START, "sort")
    graph.add_edge("sort", "load")
    graph.add_edge("load", "assign")
    graph.add_edge("assign", "answer")
    graph.add_edge("answer", END)
    return graph


def honest(request: ModelRequest) -> ModelResponse:
    if request.task_type == "sort":
        return ModelResponse(content='{"kind": "billing"}', parsed={"kind": "billing"})
    return ModelResponse(content="We refunded the second charge.")


class Desk:
    """Builds a runtime with a simulated CRM and an action plane for every attempt."""

    def __init__(self, graph: Graph[Any] | None = None, handler: Any = honest) -> None:
        self.graph = graph or desk_graph()
        self.handler = handler
        self.models: list[ScriptedModel] = []
        self.crms: list[SimulatedCrm] = []

    async def __call__(self, case: EvalCase, env: EvalEnv) -> Runtime:
        db = await env.database()
        crm = SimulatedCrm(db, clock=env.clock)
        plane = ActionPlane(db, registry=actions, connectors={"crm": crm}, clock=env.clock)
        model = ScriptedModel(self.handler, model="small", cost_per_call_usd=0.001)
        runtime = Runtime(db, model=model, actions=plane, connectors={"crm": crm}, clock=env.clock)
        plane.connect(runtime)
        await runtime.migrate()
        await plane.migrate()
        await crm.migrate()
        runtime.register(self.graph)
        tenant = env.scope.tenant_id
        await crm.seed(tenant, "User", "u1", {"Name": "Ada", "IsActive": True, "Region": "emea"})
        await crm.seed(tenant, "Lead", "L1", {"Company": "Initech", "OwnerId": None, "Region": "emea"})
        for lead_id, fields in case.fixtures.get("leads", {}).items():
            await crm.seed(tenant, "Lead", lead_id, fields)
        env.artifacts.update(crm=crm, plane=plane, model=model)
        self.models.append(model)
        self.crms.append(crm)
        return runtime


@pytest.fixture(autouse=True)
def _forget_tool_calls() -> None:
    TOOL_CALLS.clear()


async def test_a_workflow_run_becomes_an_outcome() -> None:
    desk = Desk()
    case = EvalCase("double-charge", {"text": "I was charged twice."})
    env = env_for(case, clock=FakeClock())

    outcome = await WorkflowTarget("desk", desk).run(case, env)

    assert outcome.status == "completed"
    assert outcome.output == outcome.state
    assert outcome.state["reply"] == "We refunded the second charge."
    assert (outcome.state["kind"], outcome.state["region"], outcome.state["owner"]) == (
        "billing",
        "emea",
        "u1",
    )
    assert [(step.kind, step.name, step.node) for step in outcome.steps] == [
        ("model", "sort", "sort"),
        ("lookup", "crm:Lead", "load"),
        ("tool", "lookup_invoice", "load"),
        ("action", "lead.assign_owner", "assign"),
        ("model", "answer", "answer"),
    ]
    assert outcome.models == {"sort": "small", "answer": "small"}
    assert outcome.model_use["sort"].calls == 1
    assert outcome.usage.model_calls == 2
    assert outcome.usage.tool_calls == 1
    assert outcome.usage.cost_usd == pytest.approx(0.002)
    assert outcome.actions("lead.assign_owner")[0].output["status"] == "succeeded"
    assert outcome.trace is not None
    assert outcome.trace.run.mode == "eval"
    assert outcome.trace.run.tags == {
        "eval.suite": "suite",
        "eval.case": "double-charge",
        "eval.attempt": "1",
    }
    assert outcome.artifacts["crm"] is desk.crms[0]
    await env.aclose()


async def test_the_checks_read_the_run() -> None:
    @check
    async def owner_in_the_crm(case: EvalCase, outcome: Outcome) -> bool | str:
        lead = await outcome.artifacts["crm"].get("acme", "Lead", "L1")
        return lead.get("OwnerId") == "u1" or f"the CRM has {lead.get('OwnerId')}"

    suite = Suite(
        "desk",
        scope=SCOPE,
        cases=[
            EvalCase(
                "double-charge",
                {"text": "I was charged twice."},
                expect=[
                    checks.status(),
                    checks.state(path="kind", equals="billing"),
                    checks.steps_in_order(["model:sort", "lookup:crm:Lead", "action:lead.assign_owner"]),
                    checks.read("crm:Lead", max=1),
                    checks.tool_called("lookup_invoice", where={"invoice": "INV-7"}),
                    checks.writes_only(["lead.assign_owner"]),
                    checks.action_proposed("lead.assign_owner", where={"owner_id": "u1"}, status="succeeded"),
                    checks.node_path(["sort", "load", "assign", "answer"], exact=True),
                    checks.max_model_calls(2),
                    checks.max_cost_usd(0.01),
                    owner_in_the_crm,
                ],
            )
        ],
        runs=3,
    )
    desk = Desk()

    result = await run_suite(suite, WorkflowTarget("desk", desk), clock=FakeClock)

    assert result.summary().splitlines()[1].split() == ["double-charge", "3/3", "100%", "0.44", "to", "1.00"]
    # Every attempt had a database of its own: each CRM saw exactly one write.
    assert len(desk.crms) == 3
    assert result.case("double-charge").attempts[0].models == {"sort": "small", "answer": "small"}


async def test_a_build_that_fails_is_an_error_of_the_attempt() -> None:
    async def build(case: EvalCase, env: EvalEnv) -> Runtime:
        raise RuntimeError("no database today")

    case = EvalCase("one", {"text": "hi"})
    outcome = await WorkflowTarget("desk", build).run(case, env_for(case))

    assert (outcome.status, outcome.error) == ("error", "RuntimeError: no database today")


async def test_an_unknown_workflow_and_a_wrong_input_are_errors_of_the_attempt() -> None:
    case = EvalCase("one", {"text": "hi"})
    wrong_input = EvalCase("two", {"no_text": 1})
    env = env_for(case)

    unknown = await WorkflowTarget("nothing", Desk()).run(case, env)
    await env.aclose()
    env = env_for(wrong_input)
    invalid = await WorkflowTarget("desk", Desk()).run(wrong_input, env)
    await env.aclose()

    assert unknown.status == "error"
    assert "nothing" in (unknown.error or "")
    assert invalid.status in ("error", "failed")


async def test_a_target_without_a_workflow_needs_a_recorded_case() -> None:
    case = EvalCase("one", {"text": "hi"})
    env = env_for(case)

    with pytest.raises(ConfigurationError, match="names no workflow to run"):
        await WorkflowTarget(None, Desk()).run(case, env)
    await env.aclose()


# -- a workflow that waits ----------------------------------------------------------------------


class Refund(BaseModel):
    lead_id: str = "L1"
    decision: str = "pending"
    region: str = ""


async def review(ctx: Context, state: Refund) -> dict[str, Any]:
    reply = await ctx.wait_signal("reviewed", timeout=3600)
    if reply is None:
        return {"decision": "timed out"}
    return {"decision": "approved" if reply["ok"] else "rejected"}


async def move(ctx: Context, state: Refund) -> dict[str, Any]:
    result = await ctx.propose("lead.move_region", {"lead_id": state.lead_id, "region": "apac"})
    return {"region": result.status.value}


def waiting_graph() -> Graph[Refund]:
    graph = Graph("refund", Refund)
    graph.add_node("review", review)
    graph.add_node("move", move)
    graph.add_edge(START, "review")
    graph.add_edge("review", "move")
    graph.add_edge("move", END)
    return graph


async def waiting(
    happens: list[dict[str, Any]], *, clock: Any = None, **settings: Any
) -> tuple[Outcome, Desk]:
    desk = Desk(waiting_graph())
    case = EvalCase("refund", {}, events=happens)
    env = env_for(case, clock=clock or FakeClock())
    try:
        outcome = await WorkflowTarget("refund", desk, **settings).run(case, env)
        lead = await desk.crms[0].get("acme", "Lead", "L1")
        outcome.artifacts["region"] = lead.get("Region") if lead else None
        return outcome, desk
    finally:
        await env.aclose()


async def test_a_signal_and_an_approval_let_the_run_finish() -> None:
    outcome, _ = await waiting([{"signal": "reviewed", "payload": {"ok": True}}, {"approve": "dana"}])

    assert outcome.status == "completed"
    assert outcome.state == {"lead_id": "L1", "decision": "approved", "region": "succeeded"}
    assert outcome.artifacts["region"] == "apac"


async def test_a_rejection_keeps_the_write_out() -> None:
    outcome, _ = await waiting(
        [{"signal": "reviewed", "payload": {"ok": True}}, {"reject": {"id": "sam", "roles": ["approver"]}}]
    )

    assert outcome.status == "completed"
    assert outcome.state["region"] == "rejected"
    assert outcome.artifacts["region"] == "emea"
    assert (
        await checks.no_write("lead.move_region").score(EvalCase("x"), outcome, env_for(EvalCase("x")))
    ).passed


async def test_time_can_pass_instead() -> None:
    outcome, _ = await waiting([{"advance": 3601}])

    assert outcome.status == "waiting"  # the review timed out, and now the move waits for approval
    assert outcome.state["decision"] == "timed out"
    move = outcome.actions("lead.move_region")[0]
    assert (move.status, move.output, move.stage) == ("in_flight", None, "awaiting_approval")
    env = env_for(EvalCase("x"))
    asked = checks.action_proposed("lead.move_region", status="awaiting_approval")
    assert (await asked.score(EvalCase("x"), outcome, env)).passed
    assert (await checks.no_write("lead.move_region").score(EvalCase("x"), outcome, env)).passed


async def test_a_run_that_still_waits_when_the_events_are_used_up_ends_as_waiting() -> None:
    outcome, _ = await waiting([])
    with_one, _ = await waiting([{"signal": "reviewed", "payload": {"ok": False}}])

    assert outcome.status == "waiting"
    assert outcome.steps[0].status == "in_flight"
    assert with_one.status == "waiting"
    assert with_one.state["decision"] == "rejected"


class HandOver(BaseModel):
    lead_ids: tuple[str, ...] = ("L1", "L2")
    status: str = ""


@actions.action("lead.hand_over", connector="crm", object_type="Lead", fields=["OwnerId"], risk="low")
def hand_over_leads(p: HandOver) -> Write:
    """Give all of these leads to Ada."""
    return Write.several(*(Write.update(lead_id, {"OwnerId": "u1"}) for lead_id in p.lead_ids))


async def hand_over(ctx: Context, state: HandOver) -> dict[str, Any]:
    result = await ctx.propose("lead.hand_over", {"lead_ids": list(state.lead_ids)})
    return {"status": result.status.value}


async def half_done(kind: Any, **params: Any) -> tuple[Outcome, Any]:
    """Two leads are handed over, and the CRM refuses the write of the second one."""
    graph = Graph("hand-over", HandOver)
    graph.add_node("hand_over", hand_over)
    graph.add_edge(START, "hand_over")
    graph.add_edge("hand_over", END)
    desk = Desk(graph)

    async def build(case: EvalCase, env: EvalEnv) -> Runtime:
        runtime = await desk(case, env)
        await desk.crms[0].inject(kind, operation="update", record_id="L2", times=50, **params)
        return runtime

    second = {"Company": "Globex", "OwnerId": None, "Region": "emea"}
    case = EvalCase("hand-over", {}, fixtures={"leads": {"L2": second}})
    env = env_for(case, clock=FakeClock())
    try:
        outcome = await WorkflowTarget("hand-over", build).run(case, env)
        lead = await desk.crms[0].get("acme", "Lead", "L1")
        return outcome, lead.get("OwnerId") if lead else None
    finally:
        await env.aclose()


@pytest.mark.parametrize(
    ("fault", "ended", "how"),
    [("permanent_error", "completed", "failed"), ("rate_limit", "waiting", "reserved")],
)
async def test_an_action_that_made_some_of_its_writes_is_not_taken_for_one_that_wrote_nothing(
    fault: str, ended: str, how: str
) -> None:
    outcome, owner = await half_done(fault, **({"retry_after": 600} if fault == "rate_limit" else {}))
    env = env_for(EvalCase("x"))

    assert (outcome.status, owner) == (ended, "u1")
    assert (
        await checks.action_proposed("lead.hand_over", status=how).score(EvalCase("x"), outcome, env)
    ).passed
    for scorer in (checks.no_write("lead.hand_over"), checks.no_write(), checks.writes_only(["lead.note"])):
        assert not (await scorer.score(EvalCase("x"), outcome, env)).passed


async def test_events_that_are_not_needed_are_not_used() -> None:
    desk = Desk()
    case = EvalCase("one", {"text": "hi"}, events=[{"no_such_event": 1}])
    env = env_for(case, clock=FakeClock())

    outcome = await WorkflowTarget("desk", desk).run(case, env)
    await env.aclose()

    assert outcome.status == "completed"


async def test_wrong_events_are_mistakes_in_the_suite() -> None:
    with pytest.raises(ConfigurationError, match="no handler for the event"):
        await waiting([{"page": "dana"}])
    with pytest.raises(ConfigurationError, match="needs a fake clock"):
        await waiting([{"advance": 10}], clock=SystemClock())


async def test_an_approval_needs_the_action_plane() -> None:
    async def build(case: EvalCase, env: EvalEnv) -> Runtime:
        runtime = Runtime(await env.database(), clock=env.clock)
        await runtime.migrate()
        runtime.register(waiting_graph())
        return runtime

    case = EvalCase("refund", {}, events=[{"approve": "dana"}])
    env = env_for(case, clock=FakeClock())

    with pytest.raises(ConfigurationError, match=r"needs the action plane in env.artifacts\['plane'\]"):
        await WorkflowTarget("refund", build).run(case, env)
    await env.aclose()


async def test_events_of_your_own() -> None:
    seen: list[str] = []

    async def page(runtime: Runtime, record: Any, event: Any, env: EvalEnv) -> None:
        seen.append(f"{event['page']} for {record.workflow}")
        await runtime.signal(record.run_id, "reviewed", {"ok": True}, scope=env.scope)

    outcome, _ = await waiting([{"page": "dana"}], events={"page": page})

    assert seen == ["dana for refund"]
    assert outcome.state["decision"] == "approved"


# -- recorded runs ------------------------------------------------------------------------------


async def record(desk: Desk | None = None) -> Trace:
    desk = desk or Desk()
    case = EvalCase("original", {"text": "I was charged twice."})
    env = env_for(case, clock=FakeClock())
    outcome = await WorkflowTarget("desk", desk).run(case, env)
    await env.aclose()
    assert outcome.trace is not None
    assert outcome.status == "completed"
    return outcome.trace


async def replay(case: EvalCase, desk: Desk) -> Outcome:
    env = env_for(case, clock=FakeClock())
    try:
        outcome = await WorkflowTarget(None, desk).run(case, env)
        outcome.artifacts["score"] = await checks.matches_recording(
            ["status", "output", "writes", "path"]
        ).score(case, outcome, env)
        outcome.artifacts["crm_writes"] = await desk.crms[-1].write_count("acme")
        return outcome
    finally:
        await env.aclose()


async def test_a_recorded_run_is_answered_from_the_recording() -> None:
    trace = await record()
    TOOL_CALLS.clear()
    desk = Desk()

    outcome = await replay(case_from_trace(trace, id="recorded"), desk)

    assert outcome.status == "completed"
    assert outcome.artifacts["score"].passed
    assert desk.models[0].calls == []  # no model was asked
    assert TOOL_CALLS == []  # no tool ran
    assert outcome.artifacts["crm_writes"] == 0  # nothing was written
    stats = outcome.artifacts["replay"]
    assert (stats.served, stats.live, stats.diverged_at) == (5, 0, None)
    assert outcome.trace is not None
    assert outcome.trace.run.mode == "replay"
    assert outcome.usage.cost_usd == pytest.approx(0.002)  # what the recorded calls had cost


async def test_code_that_takes_another_path_fails_the_recorded_case() -> None:
    trace = await record()
    changed = Desk(desk_graph(extra_lookup=True))

    outcome = await replay(case_from_trace(trace), changed)

    score = outcome.artifacts["score"]
    assert outcome.status == "failed"
    assert not score.passed
    assert score.reason.startswith("ended as failed, the recorded run ended as completed: ")
    assert "replay diverged" in score.reason
    assert outcome.artifacts["replay"].diverged_at is not None


async def test_evidence_mode_asks_the_models_again_on_what_the_run_had_read() -> None:
    trace = await record()
    TOOL_CALLS.clear()
    desk = Desk()

    outcome = await replay(case_from_trace(trace, replay="evidence"), desk)

    assert outcome.status == "completed"
    assert outcome.artifacts["score"].passed
    assert [request.task_type for request in desk.models[0].calls] == ["sort", "answer"]
    assert TOOL_CALLS == []  # the tool's answer came from the recording
    assert outcome.artifacts["crm_writes"] == 1  # the write ran again, on the simulated CRM
    stats = outcome.artifacts["replay"]
    assert (stats.served, stats.live) == (2, 3)
    assert outcome.trace is not None
    assert outcome.trace.run.mode == "eval"


async def test_evidence_mode_shows_what_another_model_does_with_the_same_evidence() -> None:
    def careless(request: ModelRequest) -> ModelResponse:
        if request.task_type == "sort":
            return ModelResponse(content='{"kind": "other"}', parsed={"kind": "other"})
        return ModelResponse(content="Have you tried turning it off and on again?")

    trace = await record()

    outcome = await replay(case_from_trace(trace, replay="evidence"), Desk(handler=careless))

    score = outcome.artifacts["score"]
    assert outcome.status == "completed"
    assert not score.passed
    assert score.reason.startswith("the output is ")


async def test_live_mode_only_reuses_the_input() -> None:
    trace = await record()
    TOOL_CALLS.clear()
    desk = Desk()

    outcome = await replay(case_from_trace(trace, replay="live"), desk)

    assert outcome.artifacts["score"].passed
    assert TOOL_CALLS == ["INV-7"]
    assert len(desk.models[0].calls) == 2
    assert "replay" not in outcome.artifacts


async def test_a_recorded_case_runs_for_the_tenant_of_the_recording() -> None:
    trace = await record()
    case = case_from_trace(trace)

    assert case.scope_for(Scope.system("other")).tenant_id == "acme"
    assert case.id == trace.run.run_id
    assert case.description == "recorded run of desk"
    assert [scorer.name for scorer in case.expect] == ["matches_recording"]
