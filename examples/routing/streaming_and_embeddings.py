"""Stream an answer piece by piece, and turn text into vectors.

A stream falls back to another model only until its first piece has arrived: after that
the caller has seen part of an answer, so a failure is reported instead of hidden.
Embeddings are routed too, with one extra rule: vectors from different models cannot be
compared, so the router never falls back across vector spaces.

The providers are scripted stand-ins.

Run it from the repository root::

    uv run python examples/routing/streaming_and_embeddings.py
"""

from __future__ import annotations

import asyncio

from honeyguide.context import GatewayEmbedder
from honeyguide.core import EmbeddingRequest, Message, ModelRequest, Scope
from honeyguide.core.errors import TransientError
from honeyguide.routing import (
    MockProvider,
    ModelCatalog,
    ModelSpec,
    NoRouteError,
    Pricing,
    Router,
    StreamInterruptedError,
)

SCOPE = Scope.system("acme")

# --8<-- [start:catalog]
catalog = ModelCatalog(
    [
        ModelSpec(id="small", provider="alpha", price=Pricing(input=0.2, output=0.8), quality=0.8),
        ModelSpec(id="large", provider="beta", price=Pricing(input=4.0, output=20.0), quality=0.9),
        # the same embedding weights, served by two providers: one vector space
        ModelSpec(
            id="embed-a",
            provider="alpha",
            kind="embedding",
            dimensions=8,
            vector_space="embed-v1",
            price=Pricing(input=0.02),
        ),
        ModelSpec(
            id="embed-b",
            provider="beta",
            kind="embedding",
            dimensions=8,
            vector_space="embed-v1",
            price=Pricing(input=0.03),
        ),
        # another model: its vectors mean something else
        ModelSpec(
            id="embed-other", provider="beta", kind="embedding", dimensions=8, price=Pricing(input=0.01)
        ),
    ]
)
# --8<-- [end:catalog]


async def main() -> None:
    alpha, beta = MockProvider("alpha"), MockProvider("beta")
    router = Router(catalog, [alpha, beta])
    request = ModelRequest(messages=[Message.user("Summarise the open questions on the Globex account.")])

    # --8<-- [start:stream]
    pieces: list[str] = []
    async for delta in router.stream(request, scope=SCOPE):
        if delta.content:
            pieces.append(delta.content)
        if delta.done and delta.response is not None:
            final = delta.response
            print(f"{len(pieces)} pieces from {final.model}: {''.join(pieces)!r}")
            print(f"  tokens: {final.usage.total}, cost: ${final.cost_usd:.8f}")
    # --8<-- [end:stream]

    print()
    # --8<-- [start:stream-fallback]
    alpha.fail("small", TransientError("502 from the provider"))
    async for delta in router.stream(request, scope=SCOPE):
        if delta.done and delta.response is not None:
            attempts = [(attempt.model, attempt.outcome) for attempt in delta.response.route.attempts]
            print(f"a failure before the first piece: {attempts}")

    beta.interrupt_stream("large", after_chunks=2, error=TransientError("connection reset"))
    seen = 0
    try:
        async for delta in router.stream(request.model_copy(update={"model": "large"}), scope=SCOPE):
            seen += 1 if delta.content else 0
    except StreamInterruptedError as error:
        print(f"a failure after {seen} pieces: {type(error).__name__}: {error}")
    # --8<-- [end:stream-fallback]

    print()
    # --8<-- [start:embed]
    texts = ["renewal is due in March", "two escalations are open"]
    response = await router.embed(EmbeddingRequest(inputs=texts, model="embed-a"), scope=SCOPE)
    print(f"{len(response.vectors)} vectors of {len(response.vectors[0])} numbers from {response.model}")

    alpha.fail("embed-a", TransientError("502 from the provider"))
    response = await router.embed(EmbeddingRequest(inputs=texts, model="embed-a"), scope=SCOPE)
    print(f"when embed-a is down: {response.model}, the same vector space")

    try:
        await router.embed(EmbeddingRequest(inputs=texts), scope=SCOPE)
    except NoRouteError as error:
        print(f"without a model name: {error}")
    # --8<-- [end:embed]

    print()
    # --8<-- [start:embedder]
    embedder = GatewayEmbedder(router, model="embed-a", dimensions=8)
    vectors = await embedder.embed(["renewal is due in March"], scope=SCOPE)
    print(f"as an embedder for memory: {embedder.name}, {len(vectors[0])} numbers per text")
    # --8<-- [end:embedder]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
