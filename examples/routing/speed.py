"""Keep calls fast: timeouts, hedging and measured latency.

A model that hangs is given up on after the task's timeout and the next model is asked.
With hedging, the router does not wait that long: when the first model has not answered
after a short delay, it asks a second model at another provider as well and takes
whichever answers first. And the router times every call, so a model that has become slow
loses its place for interactive calls.

The providers are scripted stand-ins. ``hold`` makes a model hang until it is released,
which is how this script produces a slow provider. Timeouts and the hedge delay are real
time, so the script takes a little over half a second.

Run it from the repository root::

    uv run python examples/routing/speed.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.routing import (
    HedgePolicy,
    MockProvider,
    ModelCatalog,
    ModelSpec,
    Pricing,
    Router,
    RoutingPolicy,
    TaskPolicy,
)

SCOPE = Scope.system("acme")

catalog = ModelCatalog(
    [
        ModelSpec(
            id="quick",
            provider="alpha",
            price=Pricing(input=1.0, output=4.0),
            quality=0.85,
            latency_ms=600,
        ),
        ModelSpec(
            id="steady",
            provider="beta",
            price=Pricing(input=1.0, output=4.0),
            quality=0.80,
            latency_ms=900,
        ),
    ]
)

# --8<-- [start:policy]
policy = RoutingPolicy(
    tasks={
        # give up on a model after 50 ms (a real setting would be seconds)
        "patient": TaskPolicy(timeout_seconds=0.05),
        # after 20 ms without an answer, ask a second model as well
        "hedged": TaskPolicy(hedge=HedgePolicy(delay_ms=20), timeout_seconds=0.5),
    }
)
# --8<-- [end:policy]


def build(clock: FakeClock) -> tuple[Router, MockProvider, MockProvider]:
    """A router that has seen nothing yet, and its two providers."""
    alpha = MockProvider("alpha", clock=clock, catalog_latency=True)
    beta = MockProvider("beta", clock=clock, catalog_latency=True)
    return Router(catalog, [alpha, beta], policy=policy, clock=clock), alpha, beta


def show(title: str, response: ModelResponse) -> None:
    print(f"{title}: answered by {response.model}, hedged: {response.route.hedged}")
    for attempt in response.route.attempts:
        detail = f" ({attempt.error})" if attempt.error else ""
        print(f"  {attempt.model}: {attempt.outcome}{detail}")


def ask(task_type: str = "default") -> ModelRequest:
    return ModelRequest(messages=[Message.user("Is the Globex renewal at risk?")], task_type=task_type)


async def main() -> None:
    clock = FakeClock()

    # --8<-- [start:timeout]
    router, alpha, _ = build(clock)
    alpha.hold("quick")  # the model hangs
    show("with a timeout", await router.complete(ask("patient"), scope=SCOPE))
    # --8<-- [end:timeout]

    print()
    # --8<-- [start:hedge]
    router, alpha, _ = build(clock)
    alpha.hold("quick")
    show("with a hedge", await router.complete(ask("hedged"), scope=SCOPE))
    alpha.release("quick")
    show("when the first model answers in time", await router.complete(ask("hedged"), scope=SCOPE))
    # --8<-- [end:hedge]

    print()
    # --8<-- [start:batch]
    router, alpha, _ = build(clock)
    alpha.hold("quick")
    batch = ask("hedged").model_copy(update={"latency_class": "batch"})
    show("a batch call", await router.complete(batch, scope=SCOPE))
    # --8<-- [end:batch]

    print()
    # --8<-- [start:measured]
    router, alpha, _ = build(clock)
    plan = await router.explain(ask(), scope=SCOPE)
    print(f"order by the catalog's figures: {plan.candidates}")
    alpha.latency("quick", 4000)  # the model has become slow
    for _ in range(6):
        await router.complete(ask(), scope=SCOPE)
    for name, stats in router.stats().items():
        print(f"  {name}: calls {stats.calls}, {stats.latency_ms:.0f} ms on average")
    plan = await router.explain(ask(), scope=SCOPE)
    print(f"order by what was measured: {plan.candidates}")
    plan = await router.explain(ask().model_copy(update={"latency_class": "batch"}), scope=SCOPE)
    print(f"order for a batch call: {plan.candidates}")
    # --8<-- [end:measured]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
