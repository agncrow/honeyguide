"""Route on quality you measured, not on what a model card promises.

Evaluation runs record how often each model passed on each task type. The router reads
those scores from a quality store and uses the lower end of the 95% confidence interval
of the pass rate, so three lucky passes do not outrank three hundred solid ones. A task
type can also set a floor: models below it are not used at all.

Here the scores are recorded by hand, with ``QualityStore.record``. An eval run writes
them with ``record_quality``, as ``examples/evals/models_for_a_task.py`` shows. The
provider is a scripted stand-in.

Run it from the repository root::

    uv run python examples/routing/quality.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import InMemoryQualityStore, Message, ModelRequest, Scope
from honeyguide.core.clock import FakeClock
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

# --8<-- [start:catalog]
catalog = ModelCatalog(
    [
        # the catalog's quality figures are a starting guess, used until there are measurements
        ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.72),
        ModelSpec(id="medium", provider="mock", price=Pricing(input=1.0, output=4.0), quality=0.82),
        ModelSpec(id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)
policy = RoutingPolicy(
    default=TaskPolicy(min_runs=20),  # fewer than 20 eval runs do not count as a measurement
    tasks={
        "lead_qualification": TaskPolicy(min_quality=0.8),
        "refund_decision": TaskPolicy(min_quality=0.8, require_measured=True),
    },
)
# --8<-- [end:catalog]


async def show(router: Router, title: str, task_type: str, scope: Scope = SCOPE) -> None:
    request = ModelRequest(messages=[Message.user("Qualify this lead.")], task_type=task_type)
    plan = await router.explain(request, scope=scope)
    print(f"{title}: {plan.candidates}")
    for model, reason in plan.filtered.items():
        print(f"  not {model}: {reason}")


async def main() -> None:
    clock = FakeClock()
    # --8<-- [start:router]
    quality = InMemoryQualityStore(clock)
    router = Router(catalog, [MockProvider("mock", clock=clock)], policy=policy, quality=quality, clock=clock)
    # --8<-- [end:router]

    await show(router, "before any eval run", "lead_qualification")

    # --8<-- [start:record]
    # what an eval run found: on this task the small model is better than its catalog figure
    await quality.record(task_type="lead_qualification", model="small", passes=188, runs=200)
    await quality.record(task_type="lead_qualification", model="medium", passes=150, runs=200)
    await quality.record(task_type="lead_qualification", model="large", passes=5, runs=5)
    router.refresh_quality()  # scores are kept in memory for 30 seconds; read them again now
    # --8<-- [end:record]

    scores = await quality.scores("lead_qualification")
    for model, score in scores.items():
        print(
            f"  {model}: {score.passes}/{score.runs} passed, "
            f"pass rate {score.pass_rate:.2f}, lower bound {score.lower_bound:.2f}"
        )
    await show(router, "after the eval run", "lead_qualification")

    print()
    # --8<-- [start:measured]
    await show(router, "a task type nobody has measured", "refund_decision")
    await quality.record(task_type="refund_decision", model="large", passes=96, runs=100)
    router.refresh_quality()
    await show(router, "after one model was measured", "refund_decision")
    # --8<-- [end:measured]

    print()
    # --8<-- [start:tenant]
    # scores recorded for one tenant count for that tenant only, on top of the shared ones
    await quality.record(
        task_type="lead_qualification", model="small", passes=40, runs=100, tenant_id="globex"
    )
    router.refresh_quality()
    await show(router, "acme", "lead_qualification")
    await show(router, "globex", "lead_qualification", Scope.system("globex"))
    # --8<-- [end:tenant]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
