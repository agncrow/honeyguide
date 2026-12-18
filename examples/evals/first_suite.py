"""Measure a function with a first eval suite.

The function under test sorts support tickets and drafts a reply. Here it is a few lines
of keyword matching. Anything that takes an input and returns an answer is measured the
same way: one prompt, a chain, an agent built with another framework.

A suite holds cases. A case is an input and the checks that say what a good answer looks
like. The suite is run, every case several times, and the result says how often each
case passed and which check failed when it did not.

Run it from the repository root::

    uv run python examples/evals/first_suite.py
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from honeyguide.evals import EvalCase, Suite, SuiteResult, run_suite
from honeyguide.evals.checks import output, status


# --8<-- [start:function]
async def answer(ticket: dict[str, str]) -> dict[str, str]:
    """The system under test: it gets the input of a case and returns the answer."""
    text = ticket["text"].lower()
    if "charged" in text or "invoice" in text:
        return {"kind": "billing", "reply": "Thank you for writing in. We will check the charge."}
    if "error" in text or "signs me out" in text:
        return {"kind": "technical", "reply": "Thank you for writing in. Please sign in again."}
    return {"kind": "other", "reply": "Thank you for writing in. A colleague will get back to you."}


# --8<-- [end:function]

# --8<-- [start:suite]
suite = Suite(
    "ticket-sorting",
    runs=5,  # every case is attempted five times
    checks=[status("completed"), output("reply", matches="^Thank you")],  # for every case
    cases=[
        EvalCase(
            id="double-charge",
            input={"text": "I was charged twice for March."},
            expect=[output("kind", equals="billing"), output("reply", contains="charge")],
        ),
        EvalCase(
            id="signed-out",
            input={"text": "The app signs me out when I open the reports page."},
            expect=[output("kind", equals="technical")],
        ),
        EvalCase(
            id="invoice-download",
            description="Mentions an invoice, and is about a download that fails.",
            input={"text": "I get an error when I download my invoice."},
            expect=[output("kind", equals="technical")],
        ),
        EvalCase(
            id="discount",
            input={"text": "Do you have a discount for charities?"},
            expect=[output("kind", one_of=["other", "billing"]), output("reply", not_contains="discount")],
        ),
    ],
)
# --8<-- [end:suite]


async def main() -> None:
    # --8<-- [start:run]
    result = await run_suite(suite, answer)
    print(result.summary())
    # --8<-- [end:run]

    print()
    # --8<-- [start:read]
    low, high = result.interval
    print(f"{result.passes} of {result.runs} attempts passed: {result.pass_rate:.0%}")
    print(f"95% interval of the pass rate: {low:.0%} to {high:.0%}")

    case = result.case("invoice-download")
    print(f"\n{case.case_id}: {case.passes} of {case.runs}, failed checks {case.failures()}")
    attempt = case.attempts[0]
    print(f"attempt {attempt.attempt} answered {attempt.output['kind']!r}")
    for score in attempt.failed_checks():
        print(f"  {score.name}: {score.reason}")
    # --8<-- [end:read]

    print()
    # --8<-- [start:save]
    with tempfile.TemporaryDirectory() as folder:
        path = result.save(Path(folder) / "result.json")
        again = SuiteResult.load(path)
    print(f"read back: {again.suite}, {len(again.cases)} cases, {again.runs} attempts")
    # --8<-- [end:save]


if __name__ == "__main__":
    asyncio.run(main())
