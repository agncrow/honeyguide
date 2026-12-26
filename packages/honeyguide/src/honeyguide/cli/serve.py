"""``honeyguide serve``: the HTTP API for runs and approvals, with webhooks, Slack and traces."""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

import click

from honeyguide.core import DEFAULT_TENANT

from .common import (
    NAME,
    CliError,
    app_option,
    database_options,
    handled,
    http_server,
    open_app,
    say,
    shown_url,
)

KEY_VARIABLE = "HONEYGUIDE_API_KEY"
WEBHOOK_URL_VARIABLE = "HONEYGUIDE_WEBHOOK_URL"
WEBHOOK_SECRET_VARIABLE = "HONEYGUIDE_WEBHOOK_SECRET"  # noqa: S105 - the name of a variable


def _webhooks(built: Any) -> list[Any]:
    """The application's own webhooks, and the one the environment names."""
    from honeyguide.server import Webhook

    hooks = list(getattr(built, "webhooks", None) or [])
    url = os.environ.get(WEBHOOK_URL_VARIABLE)
    if url:
        secret = os.environ.get(WEBHOOK_SECRET_VARIABLE)
        if not secret:
            raise CliError(f"{WEBHOOK_URL_VARIABLE} is set, so {WEBHOOK_SECRET_VARIABLE} must be too")
        hooks.append(Webhook(url, secret=secret))
    return hooks


@click.command("serve")
@app_option
@database_options
@click.option("--host", default="127.0.0.1", show_default=True, help="The address to listen on.")
@click.option("--port", type=click.IntRange(1, 65535), default=8000, show_default=True, help="The port.")
@click.option(
    "--tenant",
    type=NAME,
    default=DEFAULT_TENANT,
    show_default=True,
    help="The tenant of every request made with the key.",
)
@click.option("--worker", is_flag=True, help="Execute runs in this process too, as `honeyguide worker` does.")
@click.option(
    "--concurrency",
    type=click.IntRange(min=1),
    default=8,
    show_default=True,
    help="With --worker: the most runs executed at the same time.",
)
@handled
def serve_command(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    host: str,
    port: int,
    tenant: str,
    worker: bool,
    concurrency: int,
) -> None:
    """Serve the HTTP API: start and follow runs, decide approvals, send webhooks.

    Requests must carry the key in HONEYGUIDE_API_KEY as a bearer token, or one of the
    keys in an 'api_keys' list on your application, such as a key for each person who
    decides on the approvals page at /inbox. Webhooks come from a 'webhooks' list on your
    application, and from HONEYGUIDE_WEBHOOK_URL with HONEYGUIDE_WEBHOOK_SECRET; approvals
    go to Slack when it has a 'slack' attribute. The traces of runs that end go to an
    OpenTelemetry collector when OTEL_EXPORTER_OTLP_ENDPOINT is set. The routes are
    described in the honeyguide.server module. Needs uvicorn: pip install "honeyguide[server]".
    """
    try:
        import uvicorn  # noqa: F401 - asked for here, so that a missing extra is the first thing said
    except ImportError as exc:
        raise CliError('honeyguide serve needs uvicorn: pip install "honeyguide[server]"') from exc
    key = os.environ.get(KEY_VARIABLE)
    if not key:
        raise CliError(f"set {KEY_VARIABLE} to the key that requests must carry")

    from honeyguide.server import ApiKey, OtlpExporter, api_app

    exporter = OtlpExporter.from_environment()

    async def main() -> None:
        async with open_app(app_spec, db_url, db_schema, needed_for="serving the API") as app:
            service = api_app(
                app.runtime,
                plane=app.plane,
                api_keys=[ApiKey(key, tenant=tenant), *(getattr(app.app, "api_keys", None) or [])],
                webhooks=_webhooks(app.app),
                slack=getattr(app.app, "slack", None),
                targets=[*(getattr(app.app, "targets", None) or []), *([exporter] if exporter else [])],
            )
            executor = app.runtime.worker(concurrency=concurrency) if worker else None

            def stop() -> None:
                service.end_streams()
                if executor is not None:
                    executor.request_stop()

            server = http_server(service, host=host, port=port, on_stop=stop)
            running = asyncio.create_task(executor.run()) if executor is not None else None
            if running is not None:
                # A worker that cannot go on ends the service, and the command says why.
                # Otherwise the service would take runs that nobody executes.
                running.add_done_callback(lambda _: setattr(server, "should_exit", True))
            sweeps = worker and app.plane is not None and hasattr(app.plane, "sweep_forever")
            sweeper = asyncio.create_task(app.plane.sweep_forever()) if sweeps else None
            names = ", ".join(sorted(app.runtime.registry.workflows())) or "no workflows"
            say(
                f"serving {names} for tenant {tenant} on http://{host}:{port}, with the approvals "
                f"page at http://{host}:{port}/inbox. Stop it with Ctrl-C."
            )
            if exporter is not None:
                say(f"sending the traces of runs that end to {shown_url(exporter.endpoint)}")
            try:
                await server.serve()
            finally:
                if executor is not None and running is not None:
                    executor.request_stop()
                    await running
                if sweeper is not None:
                    sweeper.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sweeper

    # Pressed a second time, Ctrl-C does not wait for the runs at work.
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
    say("stopped")
