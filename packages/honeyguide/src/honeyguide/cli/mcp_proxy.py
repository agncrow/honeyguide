"""``honeyguide mcp-proxy``: the tools of MCP servers for any MCP client, with every write governed."""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

import click

from .common import NAME, CliError, database_options, handled, http_server, load_object, open_database, say

PROXY_VARIABLE = "HONEYGUIDE_MCP_PROXY"
KEY_VARIABLE = "HONEYGUIDE_API_KEY"


def _proxy(spec: str) -> Any:
    try:
        from honeyguide.server.mcp_proxy import MCPProxy
    except ImportError as exc:
        raise CliError(str(exc)) from exc
    found = load_object(spec, what="--proxy")
    if not isinstance(found, MCPProxy) and callable(found):
        found = found()
    if not isinstance(found, MCPProxy):
        raise CliError(f"--proxy {spec} is not an MCPProxy, nor a function that returns one")
    return found


@click.command("mcp-proxy")
@click.option(
    "--proxy",
    "proxy_spec",
    type=NAME,
    required=True,
    envvar=PROXY_VARIABLE,
    metavar="MODULE:ATTRIBUTE",
    help=f"Your proxy: an MCPProxy, or a function that returns one. Read from {PROXY_VARIABLE} "
    "when the option is not given.",
)
@database_options
@click.option("--http", is_flag=True, help="Serve streamable HTTP instead of stdio.")
@click.option("--host", default="127.0.0.1", show_default=True, help="With --http: the address to listen on.")
@click.option(
    "--port", type=click.IntRange(1, 65535), default=8100, show_default=True, help="With --http: the port."
)
@handled
def mcp_proxy_command(
    proxy_spec: str, db_url: str | None, db_schema: str | None, http: bool, host: str, port: int
) -> None:
    """Serve the tools of MCP servers to MCP clients, with every write governed.

    Reads pass through. A write becomes an action of the action plane: policy decides,
    a person approves when the policy asks for it, and the call is sent once. Decide on
    approvals with `honeyguide approvals` on the same database, or on the page of
    `honeyguide serve`.

    Over stdio, a client starts this command itself and talks to it on stdin and stdout,
    and calls act for the proxy's user. With --http, requests must carry one of the
    proxy's api_keys, or the key in HONEYGUIDE_API_KEY, as a bearer token.
    """
    proxy = _proxy(proxy_spec)

    async def main() -> None:
        async with open_database(db_url, db_schema, create=True) as db:
            if not http:
                # stdout carries the protocol, so anything said goes to stderr.
                say(f"MCP proxy {proxy.name}: serving over stdio for {proxy.scope.principal.id}", err=True)
                await proxy.serve_stdio(db)
                return
            try:
                import uvicorn  # noqa: F401 - asked for here, so that a missing one is said plainly
            except ImportError as exc:  # pragma: no cover - the MCP SDK brings uvicorn
                raise CliError("serving over HTTP needs uvicorn: pip install uvicorn") from exc
            from honeyguide.server import ApiKey

            key = os.environ.get(KEY_VARIABLE)
            extra = [ApiKey(key, tenant=proxy.scope.tenant_id, principal="api")] if key else []
            app = proxy.http_app(host=host, api_keys=extra)
            server = http_server(app, host=host, port=port)
            async with proxy.running(db):
                say(f"MCP proxy {proxy.name}: serving on http://{host}:{port}/mcp. Stop it with Ctrl-C.")
                await server.serve()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
