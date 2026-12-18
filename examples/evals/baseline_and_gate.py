"""Accept a result as the baseline, and stop a change that makes a case worse.

A system that does not always take the same path does not pass or fail a case. It passes
it some share of the time. So a later run is not compared with the baseline by asking
whether the numbers are equal, but by asking whether the difference is larger than chance
explains.

The system under test here is a ticket sorter that gets a case wrong now and then. It
exists in two versions. The first becomes the baseline. The second is a little worse on
one case, which is within chance, and much worse on another, which is not.

Run it from the repository root::

    uv run python examples/evals/baseline_and_gate.py
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from honeyguide.evals import (
    Baseline,
    CallableTarget,
    EvalCase,
    EvalEnv,
    GatePolicy,
    Suite,
    compare,
    gate,
    promote,
    run_suite,
)
from honeyguide.evals.checks import output


# --8<-- [start:system]
def sorter(slips: dict[str, float]) -> CallableTarget:
    """A ticket sorter that gets a case wrong with the probability given for it."""

    async def answer(case: EvalCase, env: EvalEnv) -> dict[str, str]:
        # env.random() is seeded per attempt: the run is the same every time it is made.
        wrong = env.random().random() < slips.get(case.id, 0.0)
        return {"kind": "other" if wrong else case.metadata["kind"]}

    return CallableTarget(answer, with_case=True, name="sorter")


before = sorter({"refund": 0.10})
after = sorter({"refund": 0.25, "invoice-download": 0.60})
# --8<-- [end:system]

# --8<-- [start:suite]
suite = Suite(
    "ticket-sorting",
    runs=20,
    cases=[
        EvalCase(id=name, input={"text": text}, metadata={"kind": kind}, expect=[output("kind", equals=kind)])
        for name, kind, text in [
            ("double-charge", "billing", "I was charged twice for March."),
            ("refund", "billing", "When does my refund arrive?"),
            ("signed-out", "technical", "The app signs me out when I open the reports page."),
            ("invoice-download", "technical", "I get an error when I download my invoice."),
        ]
    ],
)
# --8<-- [end:suite]


async def main() -> None:
    # --8<-- [start:promote]
    accepted = await run_suite(suite, before)
    print(accepted.summary())

    with tempfile.TemporaryDirectory() as folder:
        # The baseline is a small file that belongs in the repository, next to the suite.
        path = promote(accepted).save(Path(folder) / "ticket-sorting.baseline.json")
        baseline = Baseline.load(path)
    print(f"baseline: {baseline.passes} of {baseline.runs} attempts passed in {len(baseline.cases)} cases")
    # --8<-- [end:promote]

    print()
    # --8<-- [start:compare]
    changed = await run_suite(suite, after)
    comparison = compare(changed, baseline)
    for case in comparison.cases:
        print(
            f"{case.case_id:<17} {case.verdict:<10} from {case.baseline_passes}/{case.baseline_runs} "
            f"to {case.passes}/{case.runs}  p = {case.adjusted_p:.3f}"
        )
    # --8<-- [end:compare]

    print()
    # --8<-- [start:gate]
    decision = gate(changed, baseline)
    print("gate:", "passed" if decision.passed else "refused")
    for reason in decision.reasons:
        print(f"  {reason}")
    # --8<-- [end:gate]

    print()
    # --8<-- [start:policy]
    # Without a baseline the gate has absolute rules only.
    alone = gate(accepted)
    print("no baseline, no minimum:", "passed" if alone.passed else "refused")
    for reason in alone.reasons:
        print(f"  {reason}")

    with_minimum = gate(accepted, policy=GatePolicy(min_pass_rate=0.9, min_case_pass_rate=0.8))
    print("at least 90% overall and 80% per case:", "passed" if with_minimum.passed else "refused")

    strict = gate(changed, baseline, GatePolicy(min_case_pass_rate=0.8))
    print("the changed version, with 80% per case as well:")
    for reason in strict.reasons:
        print(f"  {reason}")
    # --8<-- [end:policy]


if __name__ == "__main__":
    asyncio.run(main())
