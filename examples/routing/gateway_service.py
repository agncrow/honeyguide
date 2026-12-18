"""Configure the gateway in a file, and run it in-process or as a shared service.

``gateway_from_config`` builds the model gateway from a file. In the default mode the
result is a router inside your process. ``gateway_app`` puts that router behind HTTP, and
a worker configured with ``mode = "remote"`` sends its model calls there instead. The
workflow code is the same either way, and errors arrive as the same exception types.

A shared service is the place for what must be counted once across many workers: rate
limits, budgets, circuit breakers and provider keys.

Here the service runs inside the script and the client talks to it without a network.
The providers are scripted stand-ins.

Run it from the repository root::

    uv run python examples/routing/gateway_service.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from honeyguide.core import CallContext, Message, ModelRequest, Scope
from honeyguide.core.errors import BudgetExceededError
from honeyguide.routing import (
    NoRouteError,
    ProviderAccessError,
    RemoteGateway,
    Router,
    gateway_app,
    gateway_from_config,
)

CONFIG = Path(__file__).with_name("gateway.toml")
ACME = Scope.system("acme")
GLOBEX = Scope.system("globex")


async def main() -> None:
    request = ModelRequest(
        messages=[Message.user("Which clauses of this contract limit our liability?")],
        task_type="contract_review",
    )

    # --8<-- [start:in-process]
    router = gateway_from_config(CONFIG)
    assert isinstance(router, Router)
    response = await router.complete(request, scope=ACME)
    print(f"in-process: {response.model} answered, candidates {response.route.candidates}")
    # --8<-- [end:in-process]

    # --8<-- [start:service]
    app = gateway_app(router, api_keys=["dev-key"])  # an ASGI application: serve it with any ASGI server
    # --8<-- [end:service]

    # --8<-- [start:remote]
    # In production the client is built from configuration:
    #   gateway_from_config({"gateway": {"mode": "remote", "url": ..., "api_key_env": ...}})
    # Here the "network" is the application itself.
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    remote = RemoteGateway("http://gateway.internal", api_key="dev-key", client=http)

    response = await remote.complete(request, scope=GLOBEX, context=CallContext(workflow="contracts"))
    print(f"through the service: {response.model} answered, candidates {response.route.candidates}")
    print(f"  not medium: {response.route.filtered['medium']}")
    # --8<-- [end:remote]

    # --8<-- [start:errors]
    try:
        await remote.complete(request.model_copy(update={"model": "medium"}), scope=GLOBEX)
    except NoRouteError as error:
        print(f"NoRouteError: {error}")

    try:
        await remote.complete(request, scope=Scope.system("initech"))
    except BudgetExceededError as error:
        print(f"{type(error).__name__}: {error}")

    stranger = RemoteGateway("http://gateway.internal", api_key="not-the-key", client=http)
    try:
        await stranger.complete(request, scope=ACME)
    except ProviderAccessError as error:
        print(f"ProviderAccessError: {error}")
    # --8<-- [end:errors]

    # --8<-- [start:stream]
    pieces = [delta.content async for delta in remote.stream(request, scope=ACME) if delta.content]
    print(f"a stream through the service: {len(pieces)} pieces, {''.join(pieces)!r}")
    # --8<-- [end:stream]

    # --8<-- [start:health]
    print(f"health: {await remote.health()}")
    # --8<-- [end:health]

    # --8<-- [start:worker]
    worker = gateway_from_config(
        {
            "gateway": {
                "mode": "remote",
                "url": "https://models.internal.example",
                "api_key_env": "GATEWAY_KEY",
            }
        },
        env={"GATEWAY_KEY": "dev-key"},  # the process environment, when left out
    )
    assert isinstance(worker, RemoteGateway)
    print(f"a worker configured for remote mode gets a {type(worker).__name__} for {worker.url}")
    # --8<-- [end:worker]

    await worker.aclose()
    await http.aclose()
    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
