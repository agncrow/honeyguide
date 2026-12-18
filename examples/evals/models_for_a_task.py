"""Let a cheaper model earn a task, on your own cases.

A model catalog says how good each model is expected to be. That figure is a guess. This
script runs one suite against two models, records how often each passed, and lets the
router decide on the measurement: the small model was kept from the task by its catalog
figure, and after the eval run it is the first choice.

The provider is scripted, so the script needs no key.

Run it from the repository root::

    uv run python examples/evals/models_for_a_task.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import InMemoryQualityStore, Message, ModelRequest, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.evals import EvalCase, ModelTarget, Suite, compare_models, observations
from honeyguide.evals.checks import output
from honeyguide.routing import (
    MockProvider,
    ModelCatalog,
    ModelSpec,
    Pricing,
    Router,
    RoutingPolicy,
    TaskPolicy,
)

SCOPE = Scope.system("acme")

# --8<-- [start:router]
catalog = ModelCatalog(
    [
        ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.72),
        ModelSpec(id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)
policy = RoutingPolicy(
    default=TaskPolicy(min_runs=20),  # fewer than 20 attempts are no measurement
    tasks={"ticket_kind": TaskPolicy(min_quality=0.8)},
)
# --8<-- [end:router]


def sort(request: ModelRequest, model: ModelSpec) -> str:
    """The scripted answer of both models: they sort by keyword and are right every time."""
    text = request.messages[-1].content.lower()
    return "billing" if "charged" in text or "refund" in text else "technical"


async def show(router: Router, title: str) -> None:
    request = ModelRequest(messages=[Message.user("Sort this ticket.")], task_type="ticket_kind")
    plan = await router.explain(request, scope=SCOPE)
    print(f"{title}: {plan.candidates}")
    for model, reason in plan.filtered.items():
        print(f"  not {model}: {reason}")


# --8<-- [start:suite]
suite = Suite(
    "ticket-kind",
    runs=10,
    scope=SCOPE,
    cases=[
        EvalCase(id=name, input=text, expect=[output(equals=kind)])
        for name, kind, text in [
            ("double-charge", "billing", "I was charged twice for March."),
            ("refund", "billing", "When does my refund arrive?"),
            ("signed-out", "technical", "The app signs me out when I open the reports page."),
            ("slow-export", "technical", "The export takes an hour."),
        ]
    ],
)
# --8<-- [end:suite]


async def main() -> None:
    clock = FakeClock()
    provider = MockProvider("mock", clock=clock, respond=sort)
    quality = InMemoryQualityStore(clock)
    router = Router(catalog, [provider], policy=policy, quality=quality, clock=clock)

    await show(router, "before the eval run")

    print()
    # --8<-- [start:compare]
    target = ModelTarget(router, task_type="ticket_kind", system="Answer with billing or technical.")
    results = await compare_models(suite, target, ["small", "large"], store=quality)
    for model, result in results.items():
        cost = result.total_cost_usd / result.runs
        print(f"{model}: {result.passes} of {result.runs} attempts passed, ${cost:.6f} per attempt")
    # --8<-- [end:compare]

    # --8<-- [start:observed]
    for seen in observations(results["small"]):
        print(
            f"  {seen.task_type} on {seen.model}: pass rate {seen.pass_rate:.2f}, "
            f"counts as {seen.lower_bound:.2f}"
        )
    # --8<-- [end:observed]

    print()
    # --8<-- [start:routed]
    router.refresh_quality()  # scores are kept in memory for 30 seconds: read them again now
    await show(router, "after the eval run")
    # --8<-- [end:routed]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
