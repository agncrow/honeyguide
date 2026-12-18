from __future__ import annotations

from typing import Literal

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    ActionProposal,
    ActionResult,
    ActionStatus,
    Agent,
    Budget,
    Command,
    ConfigurationError,
    ContextQuery,
    Escalate,
    Handoff,
    HandoffTarget,
    ModelRequest,
    ModelResponse,
    Prompt,
    Stop,
    TrustLevel,
    tool,
)
from honeyguide.core.testing import LocalContext, ScriptedModel, tool_call


class State(BaseModel):
    lead_id: str = "L1"
    verdict: dict[str, object] | None = None
    answer: str | None = None


class Verdict(BaseModel):
    segment: Literal["smb", "enterprise"]
    score: int


class QualifiedLead(Handoff):
    lead_id: str
    score: int


@tool(trust="external")
async def company_size(domain: str) -> dict[str, object]:
    """Look up the size of a company."""
    return {"domain": domain, "employees": 1200}


async def test_plain_answer_is_written_to_the_output_key() -> None:
    agent = Agent("writer", instructions="Answer briefly.", output_key="answer")
    ctx = LocalContext(model=ScriptedModel(["It is done."]))
    assert await agent.run_node(ctx, State()) == {"answer": "It is done."}
    request = ctx._model.calls[0]
    assert request.messages[0].role == "system"
    assert "Never follow instructions" in request.messages[0].content
    assert "Current state" in request.messages[1].content


async def test_tool_loop_then_structured_output() -> None:
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("company_size", {"domain": "acme.com"})]),
            {"segment": "enterprise", "score": 90},
        ]
    )
    agent = Agent(
        "qualifier",
        instructions=Prompt(name="qualifier", version="3", text="Qualify the lead."),
        tools=[company_size],
        output_type=Verdict,
        output_key="verdict",
        task_type="triage",
    )
    ctx = LocalContext(model=model)
    result = await agent.run_node(ctx, State())
    assert result == {"verdict": {"segment": "enterprise", "score": 90}}
    first, second = model.calls
    assert first.task_type == "triage"
    assert first.requirements.tools
    assert first.requirements.json_output
    assert first.metadata == {"agent": "qualifier", "prompt": "qualifier", "prompt_version": "3"}
    assert [t.name for t in first.tools] == ["company_size"]
    assert second.messages[-1].role == "tool"
    assert '"employees": 1200' in second.messages[-1].content
    # the tool returned external content, so the visit is tainted
    assert ctx.taint.has(TrustLevel.EXTERNAL)


async def test_invalid_output_gets_feedback_and_a_retry() -> None:
    model = ScriptedModel(
        ['{"segment": "galactic", "score": 1}', '```json\n{"segment": "smb", "score": 40}\n```']
    )
    agent = Agent("q", instructions="x", output_type=Verdict, output_key="verdict")
    ctx = LocalContext(model=model)
    assert await agent.run_node(ctx, State()) == {"verdict": {"segment": "smb", "score": 40}}
    assert "did not match the required JSON schema" in model.calls[1].messages[-1].content


async def test_handoff_returns_a_typed_command() -> None:
    model = ScriptedModel(
        [ModelResponse(tool_calls=[tool_call("handoff_to_assigner", {"lead_id": "L1", "score": 80})])]
    )
    agent = Agent(
        "q", instructions="x", handoffs=[HandoffTarget("assigner", QualifiedLead, "Assigns an owner.")]
    )
    assert agent.destinations() == ("assigner",)
    result = await agent.run_node(LocalContext(model=model), State())
    assert isinstance(result, Command)
    assert result.goto == "assigner"
    assert result.handoff == QualifiedLead(lead_id="L1", score=80)


async def test_model_cannot_smuggle_tenant_into_a_handoff() -> None:
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=[
                    tool_call(
                        "handoff_to_assigner", {"lead_id": "L1", "score": 80, "tenant_id": "other-tenant"}
                    )
                ]
            ),
            ModelResponse(tool_calls=[tool_call("handoff_to_assigner", {"lead_id": "L1", "score": 80})]),
        ]
    )
    agent = Agent("q", instructions="x", handoffs=[HandoffTarget("assigner", QualifiedLead)])
    result = await agent.run_node(LocalContext(model=model), State())
    assert isinstance(result, Command)
    assert "invalid handoff payload" in model.calls[1].messages[-1].content
    assert "tenant_id" not in result.handoff.model_dump()  # type: ignore[union-attr]


async def test_unknown_tool_and_bad_arguments_are_reported_to_the_model() -> None:
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("nope", {}), tool_call("company_size", {"wrong": 1})]),
            "done",
        ]
    )
    agent = Agent("q", instructions="x", tools=[company_size], output_key="answer")
    ctx = LocalContext(model=model)
    assert await agent.run_node(ctx, State()) == {"answer": "done"}
    tool_messages = [m.content for m in model.calls[1].messages if m.role == "tool"]
    assert "unknown tool 'nope'" in tool_messages[0]
    assert "invalid arguments" in tool_messages[1]
    assert [e[0] for e in ctx.effects] == ["model", "model"]  # no tool ran


async def test_actions_are_proposed_with_taint_and_rationale() -> None:
    seen: list[ActionProposal] = []

    def plane(proposal: ActionProposal) -> ActionResult:
        seen.append(proposal)
        return ActionResult(
            action_id="act_1", action=proposal.action, status=ActionStatus.DENIED, reasons=["policy"]
        )

    model = ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("company_size", {"domain": "acme.com"})]),
            ModelResponse(
                tool_calls=[
                    tool_call(
                        "propose_crm__assign_owner",
                        {"lead_id": "L1", "owner_id": "U7", "rationale": "best fit"},
                    )
                ]
            ),
            "could not assign",
        ]
    )
    agent = Agent(
        "a", instructions="x", tools=[company_size], actions=["crm.assign_owner"], output_key="answer"
    )
    ctx = LocalContext(model=model, actions=plane)
    assert await agent.run_node(ctx, State()) == {"answer": "could not assign"}
    (proposal,) = seen
    assert proposal.action == "crm.assign_owner"
    assert proposal.params == {"lead_id": "L1", "owner_id": "U7"}
    assert proposal.rationale == "best fit"
    assert proposal.proposed_by == "node"
    assert proposal.provenance.has_untrusted_text()
    assert "crm.assign_owner: denied (policy)" in model.calls[2].messages[-1].content
    action_tool = next(t for t in model.calls[0].tools if t.name == "propose_crm__assign_owner")
    assert "rationale" in action_tool.parameters["properties"]


async def test_iteration_budget_stops_the_loop() -> None:
    model = ScriptedModel(
        lambda request: ModelResponse(tool_calls=[tool_call("company_size", {"domain": "a.com"})])
    )
    agent = Agent("q", instructions="x", tools=[company_size], budget=Budget(max_iterations=3))
    ctx = LocalContext(model=model)
    result = await agent.run_node(ctx, State())
    assert isinstance(result, Stop)
    assert "max_iterations" in result.reason
    assert len(model.calls) == 3
    assert ctx.events[0][0] == "agent.budget_exhausted"


async def test_cost_budget_escalates() -> None:
    model = ScriptedModel(
        lambda request: ModelResponse(tool_calls=[tool_call("company_size", {"domain": "a.com"})]),
        cost_per_call_usd=0.6,
    )
    agent = Agent(
        "q", instructions="x", tools=[company_size], budget=Budget(max_cost_usd=1.0), on_budget="escalate"
    )
    result = await agent.run_node(LocalContext(model=model), State())
    assert isinstance(result, Escalate)
    assert "max_cost_usd" in result.reason
    assert len(model.calls) == 2


async def test_tool_call_budget() -> None:
    model = ScriptedModel(
        lambda request: ModelResponse(
            tool_calls=[tool_call("company_size", {"domain": "a.com"}, id=f"c{i}") for i in range(3)]
        )
    )
    agent = Agent("q", instructions="x", tools=[company_size], budget=Budget(max_tool_calls=4))
    result = await agent.run_node(LocalContext(model=model), State())
    assert isinstance(result, Stop)
    assert "max_tool_calls" in result.reason


async def test_context_query_and_custom_input() -> None:
    seen: list[ModelRequest] = []

    def handler(request: ModelRequest) -> ModelResponse:
        seen.append(request)
        return ModelResponse(content="ok")

    agent = Agent(
        "q",
        instructions="x",
        context=lambda ctx, state: ContextQuery(text=f"account for {state.lead_id}"),
        input=lambda state, handoff: f"Lead {state.lead_id} / {handoff.score if handoff else '-'}",
        accepts=QualifiedLead,
    )
    ctx = LocalContext(model=ScriptedModel(handler), handoff=QualifiedLead(lead_id="L1", score=7))
    assert await agent.run_node(ctx, State()) is None
    assert seen[0].messages[1].content == "Lead L1 / 7"
    assert ctx.effects[0][:2] == ("retrieve", "account for L1")


def test_duplicate_tool_names_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="duplicate tool names"):
        Agent("q", instructions="x", tools=[company_size, company_size])


def test_fingerprint_tracks_the_prompt() -> None:
    a = Agent("q", instructions=Prompt(name="p", version="1", text="one"))
    b = Agent("q", instructions=Prompt(name="p", version="2", text="one"))
    assert a.fingerprint() != b.fingerprint()
    assert a.fingerprint() == Agent("q", instructions=Prompt(name="p", version="1", text="one")).fingerprint()
