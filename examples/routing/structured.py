"""Hold answers to a schema and to your own checks, and escalate only when needed.

A request can carry a JSON Schema. The router checks every final answer against it, and
against the checks registered for the task type, and moves on to another model when an
answer is not accepted. A cascade turns that into a cost saver: the smallest model
answers first and a stronger one is asked only when its answer does not pass.

The provider is a scripted stand-in: the script decides what each model answers.

Run it from the repository root::

    uv run python examples/routing/structured.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.routing import (
    CascadePolicy,
    InvalidOutputError,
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
            id="small",
            provider="mock",
            price=Pricing(input=0.2, output=0.8),
            quality=0.72,
            latency_ms=400,
            tier=1,
        ),
        ModelSpec(
            id="medium",
            provider="mock",
            price=Pricing(input=1.0, output=4.0),
            quality=0.82,
            latency_ms=1200,
            tier=2,
        ),
        ModelSpec(
            id="large",
            provider="mock",
            price=Pricing(input=4.0, output=20.0),
            quality=0.93,
            latency_ms=2500,
            tier=3,
        ),
    ]
)

# --8<-- [start:schema]
TRIAGE = {
    "type": "object",
    "properties": {
        "priority": {"enum": ["low", "normal", "urgent"]},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["priority", "reason"],
    "additionalProperties": False,
}


def triage(text: str, task_type: str = "triage") -> ModelRequest:
    return ModelRequest(
        messages=[Message.user(f"Triage this ticket: {text}")],
        response_schema=TRIAGE,
        task_type=task_type,
    )


# --8<-- [end:schema]

# --8<-- [start:policy]
policy = RoutingPolicy(
    tasks={
        "triage_cascade": TaskPolicy(cascade=CascadePolicy()),
        "triage_strict": TaskPolicy(max_attempts=1, on_invalid_output="raise"),
        "triage_or_else": TaskPolicy(on_refusal="fallback"),
    }
)
# --8<-- [end:policy]


def show(title: str, response: ModelResponse) -> None:
    print(f"{title}: {response.model} answered {response.parsed}")
    for attempt in response.route.attempts:
        detail = f" ({attempt.error})" if attempt.error else ""
        print(f"  {attempt.model}: {attempt.outcome}{detail}")


async def main() -> None:
    clock = FakeClock()
    provider = MockProvider("mock", clock=clock, catalog_latency=True)
    router = Router(catalog, [provider], policy=policy, clock=clock)

    # --8<-- [start:parsed]
    provider.reply("small", {"priority": "urgent", "reason": "production is down"})
    response = await router.complete(triage("Checkout returns 500 for every customer."), scope=SCOPE)
    show("an answer that fits", response)
    # --8<-- [end:parsed]

    print()
    # --8<-- [start:invalid]
    provider.reply("small", "This looks urgent to me!")
    provider.reply("medium", '```json\n{"priority": "urgent", "reason": "production is down"}\n```')
    show("an answer that is not JSON", await router.complete(triage("Checkout is down."), scope=SCOPE))

    provider.reply("small", {"priority": "critical", "reason": "production is down"})
    provider.reply("medium", {"priority": "urgent", "reason": "production is down"})
    show("a value the schema does not allow", await router.complete(triage("Checkout is down."), scope=SCOPE))
    # --8<-- [end:invalid]

    print()

    # --8<-- [start:check]
    @router.check("triage")
    def urgent_needs_a_real_reason(request: ModelRequest, response: ModelResponse) -> bool | str:
        answer = response.parsed
        if answer["priority"] == "urgent" and len(answer["reason"].split()) < 3:
            return "an urgent ticket needs a reason of at least three words"
        return True

    provider.reply("small", {"priority": "urgent", "reason": "because"})
    provider.reply("medium", {"priority": "urgent", "reason": "every checkout request fails"})
    show("an answer the check turns down", await router.complete(triage("Checkout is down."), scope=SCOPE))
    # --8<-- [end:check]

    print()
    # --8<-- [start:cascade]
    easy = triage("Please update my billing address.", "triage_cascade")
    provider.reply("small", {"priority": "low", "reason": "a routine account change"})
    response = await router.complete(easy, scope=SCOPE)
    show("cascade, an easy ticket", response)
    print(f"  escalated: {response.route.escalated}, cost ${response.cost_usd:.8f}")

    hard = triage("Refund, chargeback and a legal threat in one thread.", "triage_cascade")
    provider.reply("small", "I am not sure.")
    provider.reply("medium", {"priority": "urgent", "reason": "legal threat with money at stake"})
    response = await router.complete(hard, scope=SCOPE)
    show("cascade, a hard ticket", response)
    print(f"  escalated: {response.route.escalated}, cost ${response.cost_usd:.8f}")
    # --8<-- [end:cascade]

    print()
    # --8<-- [start:nobody]
    for model in ("small", "medium", "large"):
        provider.reply(model, "I cannot put this into the format you asked for.")
    response = await router.complete(triage("???"), scope=SCOPE)
    show("no model produced the format", response)
    print(f"  the last answer comes back as text: {response.content!r}")

    provider.reply("small", "No JSON today.")
    try:
        await router.complete(triage("???", "triage_strict"), scope=SCOPE)
    except InvalidOutputError as error:
        print(f"InvalidOutputError: {error}")
    # --8<-- [end:nobody]

    print()
    # --8<-- [start:refusal]
    declined = ModelResponse(content="I can't help with that.", finish_reason="content_filter")
    provider.reply("small", declined)
    response = await router.complete(triage("A ticket the small model declines."), scope=SCOPE)
    print(f"default: {response.model} answered with finish_reason={response.finish_reason}")
    print(f"  {response.content!r}")

    provider.reply("small", declined)
    provider.reply("medium", {"priority": "normal", "reason": "a question about an invoice"})
    show(
        "with on_refusal='fallback'",
        await router.complete(triage("A ticket the small model declines.", "triage_or_else"), scope=SCOPE),
    )
    # --8<-- [end:refusal]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
