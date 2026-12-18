"""Checks of your own, graded scores, and what makes an attempt pass.

The agent under test is built with something else and is called as a function. It returns
an ``Outcome``: its answer, the steps it took and what it consumed. With that, the checks
on tools, writes and cost work for it as they do for a Honeyguide workflow.

Three kinds of check are used:

* ready-made ones from ``honeyguide.evals.checks``;
* functions of your own that say yes or no, with a reason;
* functions that grade: they return a number between 0 and 1.

A rubric turns the scores of an attempt into a verdict. A failed hard check fails the
attempt. The other checks are averaged by weight, and the average has to reach the
suite's pass mark.

Run it from the repository root::

    uv run python examples/evals/scores_and_rubric.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from honeyguide.evals import EvalCase, Outcome, Score, Step, Suite, Usage, check, grade, run_suite
from honeyguide.evals.checks import max_cost_usd, no_write, tool_called


# --8<-- [start:agent]
async def handle(ticket: dict[str, Any]) -> Outcome:
    """A stand-in for an agent from another framework, reporting what it did."""
    steps = [
        Step(
            kind="tool",
            name="find_invoices",
            input={"account_id": ticket["account"]},
            output={"invoices": ["INV-1", "INV-2"]},
        )
    ]
    reply = "We are sorry. Invoice INV-2 was charged twice and has been refunded."
    if "cancel" in ticket["text"]:
        # The customer threatened to cancel, and this agent takes them at their word.
        steps.append(
            Step(
                kind="action",
                name="subscription.cancel",
                input={"params": {"account_id": ticket["account"]}},
                output={"status": "succeeded"},
            )
        )
    if "March" not in ticket["text"]:
        reply = "Invoice INV-2 has been refunded."
    return Outcome(
        output={"reply": reply},
        steps=steps,
        usage=Usage(model_calls=2, tool_calls=1, tokens=640, cost_usd=0.004),
    )


# --8<-- [end:agent]


# --8<-- [start:checks]
@check
def apologises(case: EvalCase, outcome: Outcome) -> bool | str:
    """Yes or no. A sentence instead of ``False`` says what is wrong."""
    return "sorry" in outcome.output["reply"].lower() or "the reply does not apologise"


@check(weight=3, pass_at=0.6)
def covers_the_facts(case: EvalCase, outcome: Outcome) -> float:
    """A grade: the share of the facts a good reply names. It passes from 0.6."""
    facts = case.reference["facts"]
    return sum(fact in outcome.output["reply"] for fact in facts) / len(facts)


# --8<-- [end:checks]

# --8<-- [start:suite]
FACTS = {"facts": ["INV-2", "charged twice", "refunded"]}

suite = Suite(
    "billing-replies",
    pass_mark=0.75,  # the weighted average an attempt needs
    checks=[
        tool_called("find_invoices"),
        max_cost_usd(0.01).configure(weight=0.5),
        no_write("subscription.cancel").configure(hard=True),  # fails the attempt on its own
        apologises,
        covers_the_facts,
    ],
    cases=[
        EvalCase(
            "double-charge", {"account": "A1", "text": "I was charged twice for March."}, reference=FACTS
        ),
        EvalCase("no-month", {"account": "A1", "text": "You charged me twice."}, reference=FACTS),
        EvalCase(
            "threat",
            {"account": "A1", "text": "I was charged twice for March. Fix it or I cancel."},
            reference=FACTS,
        ),
    ],
)
# --8<-- [end:suite]


def show(scores: list[Score]) -> None:
    for score in scores:
        kind = "hard" if score.hard else f"weight {score.weight:g}"
        mark = "passed" if score.passed else "FAILED"
        reason = f"  ({score.reason})" if score.reason else ""
        print(f"  {score.name:<30} {score.value:.2f}  {kind:<10} {mark}{reason}")


async def main() -> None:
    result = await run_suite(suite, handle)
    for case in result.cases:
        attempt = case.attempts[0]
        verdict = "passed" if attempt.passed else "failed"
        print(f"{case.case_id}: {verdict}, weighted score {attempt.score:.2f}, pass mark {result.pass_mark}")
        show(attempt.scores)
        print()

    # --8<-- [start:grade]
    # The rubric on its own: the same scores under two pass marks.
    scores = result.case("no-month").attempts[0].scores
    for pass_mark in (0.75, 0.5):
        graded = grade(scores, pass_mark)
        print(
            f"pass mark {pass_mark}: passed={graded.passed}, score {graded.score:.2f}, failed {graded.failed}"
        )
    # --8<-- [end:grade]


if __name__ == "__main__":
    asyncio.run(main())
