"""Ask a model, ask a person, and compare the two.

Whether a reply has the right tone cannot be asserted. This script grades it in two ways:

* an LLM judge reads each reply and grades it against criteria;
* a person decides each reply on a review queue.

Then it compares the judge with the person's decisions. A judge is a model and is
sometimes wrong, so that comparison comes before the judge is relied on.

The judge here is scripted, so the script needs no key. With a real model you pass a
model gateway, such as a ``Router``, in its place.

Run it from the repository root::

    uv run python examples/evals/judges_and_reviews.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import ModelRequest, ModelResponse
from honeyguide.core.testing import ScriptedModel
from honeyguide.evals import (
    EvalCase,
    InMemoryReviewQueue,
    LLMJudge,
    Suite,
    apply_reviews,
    calibrate,
    human,
    labelled,
    run_suite,
)

REPLIES = {
    "double-charge": "We are sorry for the double charge. The second payment has been refunded.",
    "late-invoice": "The invoice was sent on the first of the month, as always.",
    "wrong-plan": "We are sorry, but the plan is named on the order form you signed.",
    "refund-status": "We are sorry for the wait. Your refund left our bank on Monday.",
}


# --8<-- [start:target]
async def reply(ticket: dict[str, str]) -> str:
    """The system under test. Here it looks its answer up."""
    return REPLIES[ticket["id"]]


CASES = [EvalCase(id=name, input={"id": name}) for name in REPLIES]
# --8<-- [end:target]


# --8<-- [start:judge]
def grade(request: ModelRequest) -> ModelResponse:
    """The scripted judge: it likes every reply that says sorry."""
    answer = next(block.content for block in request.messages[-1].data if block.id == "answer")
    if "sorry" in answer:
        graded = {"score": 0.9, "reason": "The reply apologises."}
    else:
        graded = {"score": 0.2, "reason": "The reply does not apologise."}
    return ModelResponse(content="", parsed=graded)


judge_model = ScriptedModel(grade, model="judge-model")
tone = LLMJudge(
    "The reply apologises for the trouble and does not put the blame on the customer.",
    pass_at=0.7,
    name="tone",
)
# --8<-- [end:judge]


async def main() -> None:
    # --8<-- [start:judged]
    # A grade counts with its value. The default pass mark of 1.0 would ask for full marks,
    # so the suite says how high the weighted average of an attempt has to be.
    by_judge = Suite("reply-tone", pass_mark=0.7, checks=[tone], cases=CASES)
    judged = await run_suite(by_judge, reply, judge=judge_model)
    print(judged.summary())
    for case in judged.cases:
        score = case.attempts[0].scores[0]
        print(f"  {case.case_id}: {score.value:.1f}  {score.reason}")
    # --8<-- [end:judged]

    print()
    # --8<-- [start:asked]
    queue = InMemoryReviewQueue()
    by_people = Suite("reply-tone", checks=[human("Would you send this reply as it is?")], cases=CASES)
    asked = await run_suite(by_people, reply, review_queue=queue)
    print(f"{asked.pending} attempts wait for a person, {asked.runs} are decided")
    # --8<-- [end:asked]

    # --8<-- [start:decided]
    for review in await queue.pending():
        print(f"  {review.case_id}: {review.question}  {review.output!r}")
        blames = "you signed" in review.output or "as always" in review.output
        await queue.decide(
            review.review_id,
            passed=not blames,
            reviewer="dana",
            reason="puts the blame on the customer" if blames else "",
        )

    decided = await apply_reviews(asked, queue)
    print()
    print(decided.summary())
    # --8<-- [end:decided]

    print()
    # --8<-- [start:calibrated]
    calibration = await calibrate(tone, labelled(await queue.decided()), gateway=judge_model)
    print(calibration.summary())
    for difference in calibration.disagreements:
        review = (await queue.decided())[difference.index]
        said = "passed" if difference.person_passed else "failed"
        print(f"  {review.case_id}: the person {said} it, the judge gave {difference.judge_score:.1f}")
    # --8<-- [end:calibrated]


if __name__ == "__main__":
    asyncio.run(main())
