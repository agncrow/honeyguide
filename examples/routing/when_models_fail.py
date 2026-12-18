"""See what the router does when a provider slows it down, fails once, or goes down.

The router moves on to the next model when one fails, stays away from a model that is
rate limited until its cool-down is over, prefers models that have been working lately,
and stops calling a model that keeps failing until a trial call shows it is back.

Both providers are scripted stand-ins, so the script decides when they fail. Time is a
fake clock, so the waits take no real time.

Run it from the repository root::

    uv run python examples/routing/when_models_fail.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import RateLimitedError, TransientError
from honeyguide.routing import MockProvider, ModelCatalog, ModelSpec, ModelsUnavailableError, Pricing, Router

SCOPE = Scope.system("acme")

catalog = ModelCatalog(
    [
        ModelSpec(
            id="small",
            provider="alpha",
            price=Pricing(input=0.2, output=0.8),
            quality=0.72,
            latency_ms=400,
        ),
        ModelSpec(
            id="medium",
            provider="beta",
            price=Pricing(input=1.0, output=4.0),
            quality=0.82,
            latency_ms=1200,
        ),
        ModelSpec(
            id="large",
            provider="alpha",
            price=Pricing(input=4.0, output=20.0),
            quality=0.93,
            latency_ms=2500,
        ),
    ]
)


def show(title: str, response: ModelResponse) -> None:
    print(f"{title}: answered by {response.model}")
    for attempt in response.route.attempts:
        detail = f" ({attempt.error})" if attempt.error else ""
        print(f"  {attempt.model}: {attempt.outcome}{detail}")


def breakers(router: Router) -> str:
    return ", ".join(f"{name} {stats.breaker.value}" for name, stats in router.stats().items())


async def main() -> None:
    clock = FakeClock()
    alpha = MockProvider("alpha", clock=clock, catalog_latency=True)
    beta = MockProvider("beta", clock=clock, catalog_latency=True)
    router = Router(catalog, [alpha, beta], clock=clock)
    request = ModelRequest(
        messages=[Message.user("Summarise the open questions on the Globex account.")],
        task_type="account_summary",
    )
    show("a normal call", await router.complete(request, scope=SCOPE))

    print()
    # --8<-- [start:rate-limit]
    alpha.fail("small", RateLimitedError("slow down", retry_after=30))
    show("a rate limit", await router.complete(request, scope=SCOPE))
    clock.advance(10)
    show("ten seconds later", await router.complete(request, scope=SCOPE))
    clock.advance(20)
    show("after the cool-down", await router.complete(request, scope=SCOPE))
    # --8<-- [end:rate-limit]

    print()
    # --8<-- [start:fallback]
    alpha.fail("small", TransientError("502 from the provider"))
    show("one failure", await router.complete(request, scope=SCOPE))
    show("the next call", await router.complete(request, scope=SCOPE))
    stats = router.stats()["small"]
    print(f"small: {stats.failures} of {stats.calls} calls failed, reliability {stats.reliability}")
    clock.advance(301)
    show("five minutes later", await router.complete(request, scope=SCOPE))
    # --8<-- [end:fallback]

    print()
    # --8<-- [start:outage]
    for model in ("small", "large"):
        alpha.fail(model, TransientError("connection refused"), times=None)
    beta.fail("medium", TransientError("connection refused"), times=None)
    reached = len(alpha.calls) + len(beta.calls)
    failed: list[ModelsUnavailableError] = []
    for _ in range(5):
        try:
            await router.complete(request, scope=SCOPE)
        except ModelsUnavailableError as error:
            failed.append(error)
    print(f"five calls during the outage: {len(failed)} failed")
    print(f"  the last one: {failed[-1]}")
    print(f"  attempts that reached a provider: {len(alpha.calls) + len(beta.calls) - reached}")
    print(f"  breakers: {breakers(router)}")

    reached = len(alpha.calls) + len(beta.calls)
    try:
        await router.complete(request, scope=SCOPE)
    except ModelsUnavailableError as error:
        print(f"the sixth call: {error.attempts[0].model}: {error.attempts[0].error}")
        print(f"  attempts that reached a provider: {len(alpha.calls) + len(beta.calls) - reached}")
        print(f"  try again in {error.retry_after:.0f} seconds")

    alpha.recover()
    beta.recover()
    clock.advance(30)
    show("after the outage", await router.complete(request, scope=SCOPE))
    print(f"  breakers: {breakers(router)}")
    # --8<-- [end:outage]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
