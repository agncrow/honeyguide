"""Answer checks: an answer that fails one is sent back to the model with what is wrong."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    Agent,
    ConfigurationError,
    Context,
    Escalate,
    Message,
    ModelRequest,
    ModelResponse,
    RunStatus,
    Stop,
)
from honeyguide.core.testing import LocalContext, ScriptedModel


class State(BaseModel):
    order_id: str = "A-100"
    total: float = 40.0
    answer: dict[str, Any] | None = None


class Refund(BaseModel):
    decision: Literal["refund", "decline"]
    amount: float
    reply: str


def within_the_order(answer: Refund) -> str | None:
    if answer.amount > 40:
        return f"the refund of {answer.amount:.2f} is more than the order's total of 40.00."
    return None


def polite(answer: Refund) -> bool:
    return "sorry" in answer.reply.lower()


def refund(amount: float, reply: str = "Sorry, we refunded you.") -> dict[str, Any]:
    return {"decision": "refund", "amount": amount, "reply": reply}


def agent(**options: Any) -> Agent:
    return Agent(
        "refunds", instructions="Decide refunds.", output_type=Refund, output_key="answer", **options
    )


async def test_an_answer_that_passes_every_check_is_the_answer() -> None:
    model = ScriptedModel([refund(25)])
    ctx = LocalContext(model=model)

    result = await agent(checks=[within_the_order, polite]).run_node(ctx, State())

    assert result == {"answer": refund(25)}
    assert len(model.calls) == 1
    assert ctx.events == []


async def test_a_failed_check_sends_its_sentence_back_and_the_next_answer_is_taken() -> None:
    model = ScriptedModel([refund(90), refund(40)])
    ctx = LocalContext(model=model)

    result = await agent(checks=[within_the_order]).run_node(ctx, State())

    assert result == {"answer": refund(40)}
    feedback = model.calls[1].messages[-1]
    assert feedback.role == "user"
    assert feedback.content == (
        "Your answer did not pass the check 'within_the_order': the refund of 90.00 is more than "
        "the order's total of 40.00. Reply again with valid JSON only."
    )
    assert ctx.events == [
        (
            "agent.check_failed",
            {
                "agent": "refunds",
                "check": "within_the_order",
                "problem": "the refund of 90.00 is more than the order's total of 40.00.",
                "attempt": 1,
            },
        )
    ]


async def test_a_check_that_returns_false_gets_a_general_sentence() -> None:
    model = ScriptedModel([refund(10, reply="Refunded."), refund(10)])

    await agent(checks=[polite]).run_node(LocalContext(model=model), State())

    assert (
        "did not pass the check 'polite': the answer is not acceptable."
        in model.calls[1].messages[-1].content
    )


async def test_after_the_retries_the_run_stops_with_the_reason() -> None:
    model = ScriptedModel([refund(90), refund(80), refund(70)])
    ctx = LocalContext(model=model)

    result = await agent(checks=[within_the_order]).run_node(ctx, State())

    assert isinstance(result, Stop)
    assert result.reason == (
        "the answer of agent 'refunds' did not pass the check 'within_the_order' after 3 attempts: "
        "the refund of 70.00 is more than the order's total of 40.00."
    )
    assert len(model.calls) == 3
    assert [payload["attempt"] for _, payload in ctx.events] == [1, 2, 3]


async def test_a_person_can_be_asked_instead() -> None:
    model = ScriptedModel([refund(90)])

    result = await agent(checks=[within_the_order], check_retries=0, on_check_failure="escalate").run_node(
        LocalContext(model=model), State()
    )

    assert isinstance(result, Escalate)
    assert "after 1 attempts" in result.reason


async def test_an_async_check_gets_the_state_and_can_ask_a_model_as_a_judge() -> None:
    def answer(request: ModelRequest) -> ModelResponse | dict[str, Any]:
        if request.task_type == "judge":
            reply = request.messages[-1].content
            return ModelResponse(content="no: it promises a date" if "tomorrow" in reply else "yes")
        if len([m for m in request.messages if m.role == "user"]) == 1:
            return refund(20, reply="Sorry, the money is back tomorrow.")
        return refund(20)

    async def honest(ctx: Context, state: State, answer: Refund) -> str | None:
        assert state.order_id == "A-100"
        verdict = await ctx.model(ModelRequest(messages=[Message.user(answer.reply)], task_type="judge"))
        return None if verdict.content == "yes" else verdict.content

    model = ScriptedModel(answer)
    result = await agent(checks=[honest]).run_node(LocalContext(model=model), State())

    assert result == {"answer": refund(20)}
    assert [call.task_type for call in model.calls] == ["default", "judge", "default", "judge"]
    assert "did not pass the check 'honest': no: it promises a date" in model.calls[2].messages[-1].content


async def test_a_text_answer_is_checked_as_text() -> None:
    model = ScriptedModel(["It is fine.", "Order A-100 is fine."])

    def names_the_order(answer: str) -> str | None:
        return None if "A-100" in answer else "name the order."

    result = await Agent("plain", instructions="x", output_key="answer", checks=[names_the_order]).run_node(
        LocalContext(model=model), State()
    )

    assert result == {"answer": "Order A-100 is fine."}
    assert model.calls[1].messages[-1].content.endswith("name the order. Reply again.")


async def test_a_lambda_is_named_by_its_place() -> None:
    model = ScriptedModel([refund(1, reply="x"), refund(1)])

    await agent(checks=[lambda answer: "sorry" in answer.reply.lower()]).run_node(
        LocalContext(model=model), State()
    )

    assert "the check 'check 1'" in model.calls[1].messages[-1].content


async def test_a_check_that_returns_something_else_is_a_mistake() -> None:
    with pytest.raises(ConfigurationError, match="returned int"):
        await agent(checks=[lambda answer: 1]).run_node(
            LocalContext(model=ScriptedModel([refund(1)])), State()
        )


def test_checks_of_the_wrong_form_are_refused() -> None:
    async def two(ctx: Context, answer: Refund) -> None:
        return None

    def none() -> None:
        return None

    with pytest.raises(ConfigurationError, match=r"an async function of \(ctx, state, answer\)"):
        agent(checks=[two])
    with pytest.raises(ConfigurationError, match=r"a plain function of \(answer\)"):
        agent(checks=[none])
    with pytest.raises(ConfigurationError, match="cannot be negative"):
        agent(check_retries=-1)


def test_checks_are_part_of_the_fingerprint_only_when_there_are_some() -> None:
    assert agent().fingerprint() == agent(checks=()).fingerprint()
    assert agent().fingerprint() != agent(checks=[polite]).fingerprint()


async def test_an_agent_run_on_its_own_stops_when_its_answers_keep_failing() -> None:
    model = ScriptedModel([refund(90)] * 3)

    result = await agent(checks=[within_the_order]).run("Refund order A-100.", model=model)

    assert result.status is RunStatus.STOPPED
    assert result.reason is not None and "did not pass the check 'within_the_order'" in result.reason
