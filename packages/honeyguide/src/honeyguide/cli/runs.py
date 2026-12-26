"""``honeyguide run``, ``runs``, ``signal``, ``worker`` and ``replay``: start, watch and steer runs."""

from __future__ import annotations

import asyncio
import contextlib
import signal as signals
from pathlib import Path
from typing import Any

import click

from honeyguide.core import DEFAULT_TENANT, RunRecord, RunStatus, Scope
from honeyguide.core.trace import Trace
from honeyguide.evals import diff_summary, render_diff
from honeyguide.evals.targets import EVIDENCE_KINDS
from honeyguide.runtime import RecordedReplay

from .common import (
    NAME,
    CliError,
    acting_scope,
    app_option,
    database_options,
    handled,
    key_values,
    open_app,
    read_json,
    read_trace,
    say,
    say_json,
    shown_url,
    table,
    when,
    write_file,
)

_FILE = click.Path(dir_okay=False, path_type=Path)
_TENANT = "The tenant the run belongs to."


def _describe(record: RunRecord) -> str:
    """A run in a few lines."""
    lines = [f"run {record.run_id}: {record.status.value}"]
    lines.append(f"  workflow   {record.workflow} (version {record.workflow_version})")
    lines.append(f"  tenant     {record.tenant_id}, for {record.principal.id}")
    lines.append(f"  created    {when(record.created_at)} UTC, ended {when(record.ended_at)}")
    usage = record.usage
    lines.append(
        f"  used       model calls: {usage.model_calls}, tool calls: {usage.tool_calls}, "
        f"tokens: {usage.tokens}, cost: ${usage.cost_usd:.4f}"
    )
    if record.status is RunStatus.WAITING and record.waiting_on:
        lines.append(f"  waits for  {_short(record.waiting_on)}")
    if record.error:
        lines.append(f"  error      {_short(record.error)}")
    if record.result is not None:
        lines.append(f"  result     {_short(record.result, 2000)}")
    return "\n".join(lines)


def _short(value: Any, limit: int = 400) -> str:
    import json

    from honeyguide.core.canonical import to_jsonable

    text = value if isinstance(value, str) else json.dumps(to_jsonable(value), sort_keys=True, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _report(record: RunRecord, as_json: bool) -> None:
    if as_json:
        say_json(record.model_dump(mode="json"))
    else:
        say(_describe(record))


def _scope_or_none(tenant: str | None) -> Scope | None:
    return acting_scope(tenant) if tenant else None


# -- run ----------------------------------------------------------------------------------------


@click.command("run")
@click.argument("workflow")
@app_option
@database_options
@click.option(
    "--tenant", type=NAME, default=DEFAULT_TENANT, show_default=True, help="The tenant the run is made for."
)
@click.option("--input", "input_text", metavar="JSON", help="The input of the run, as JSON or @FILE.")
@click.option(
    "--as",
    "user",
    type=NAME,
    metavar="USER",
    help="The person the run is made for. The command line itself by default.",
)
@click.option("--role", "roles", type=NAME, multiple=True, help="A role of that person. May be given again.")
@click.option(
    "--key",
    "idempotency_key",
    type=NAME,
    help="Start the run once: a second start with this key returns the first run.",
)
@click.option("--mode", type=click.Choice(["live", "shadow", "eval"]), default="live", show_default=True)
@click.option("--version", type=NAME, help="The version of the workflow. The default version when not given.")
@click.option(
    "--tag", "tags", multiple=True, metavar="KEY=VALUE", help="A label for the run. May be given again."
)
@click.option(
    "--input-trust",
    type=click.Choice(["external", "user", "tenant_verified", "system"]),
    default="user",
    show_default=True,
    help="How far the input is trusted. Use 'external' for text from outside the tenant.",
)
@click.option(
    "--here", is_flag=True, help="Execute the run in this process instead of leaving it to a worker."
)
@click.option(
    "--wait", is_flag=True, help="Wait until a worker has finished the run or the run waits for something."
)
@click.option("--timeout", type=click.FloatRange(min=0), help="With --wait: give up after this many seconds.")
@click.option("--json", "as_json", is_flag=True, help="Print the run as JSON.")
@handled
def run_command(
    workflow: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str,
    input_text: str | None,
    user: str | None,
    roles: tuple[str, ...],
    idempotency_key: str | None,
    mode: str,
    version: str | None,
    tags: tuple[str, ...],
    input_trust: str,
    here: bool,
    wait: bool,
    timeout: float | None,
    as_json: bool,
) -> None:
    """Start a run of WORKFLOW.

    The run is queued for the workers. With --here it is executed in this process, which
    needs no worker. The command ends with exit code 1 when the run it waited for failed.
    """
    run_input = read_json(input_text, what="--input")
    labels = key_values(tags, what="--tag")
    scope = acting_scope(tenant, user, roles)

    async def main() -> RunRecord:
        async with open_app(app_spec, db_url, db_schema, needed_for="starting a run") as app:
            record = await app.runtime.start(
                workflow,
                run_input,
                scope=scope,
                idempotency_key=idempotency_key,
                mode=mode,
                version=version,
                tags=labels or None,
                input_trust=input_trust,
            )
            if here:
                return await app.runtime.drive(record.run_id)
            if wait:
                return await _settled(app.runtime, record.run_id, timeout)
            return record

    record = asyncio.run(main())
    _report(record, as_json)
    if (here or wait) and record.status in (RunStatus.FAILED, RunStatus.ESCALATED, RunStatus.STOPPED):
        raise SystemExit(1)


async def _settled(runtime: Any, run_id: str, timeout: float | None) -> RunRecord:
    """Wait until the run has ended or waits for something."""

    async def poll() -> RunRecord:
        while True:
            record: RunRecord = await runtime.get(run_id)
            if record.status.terminal or record.status is RunStatus.WAITING:
                return record
            await asyncio.sleep(0.2)

    if timeout is None:
        return await poll()
    try:
        return await asyncio.wait_for(poll(), timeout)
    except TimeoutError:
        raise CliError(f"run {run_id} had not settled after {timeout:g} seconds") from None


# -- runs ---------------------------------------------------------------------------------------


@click.group("runs")
def runs_group() -> None:
    """Look at runs and steer them."""


@runs_group.command("list")
@app_option
@database_options
@click.option(
    "--tenant", type=NAME, default=DEFAULT_TENANT, show_default=True, help="The tenant whose runs are listed."
)
@click.option(
    "--status", type=click.Choice([status.value for status in RunStatus]), help="Only runs in this status."
)
@click.option("--workflow", type=NAME, help="Only runs of this workflow.")
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the runs as JSON.")
@handled
def list_command(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str,
    status: str | None,
    workflow: str | None,
    limit: int,
    as_json: bool,
) -> None:
    """List the runs of a tenant, the newest first."""

    async def main() -> list[RunRecord]:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await app.runtime.list_runs(
                scope=acting_scope(tenant), status=status, workflow=workflow, limit=limit
            )

    records = asyncio.run(main())
    if as_json:
        say_json([record.model_dump(mode="json") for record in records])
        return
    if not records:
        say("no runs")
        return
    rows = [
        (
            record.run_id,
            record.workflow,
            record.status.value,
            when(record.created_at),
            when(record.updated_at),
        )
        for record in records
    ]
    say(table(rows, ("run", "workflow", "status", "created (UTC)", "updated (UTC)")))


@runs_group.command("show")
@click.argument("run_id")
@app_option
@database_options
@click.option("--tenant", type=NAME, help=_TENANT + " When given, a run of another tenant is not shown.")
@click.option("--json", "as_json", is_flag=True, help="Print the run as JSON.")
@handled
def show_command(
    run_id: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str | None,
    as_json: bool,
) -> None:
    """Show where a run stands: its status, what it waits for, what it used and its result."""

    async def main() -> RunRecord:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await app.runtime.get(run_id, scope=_scope_or_none(tenant))

    _report(asyncio.run(main()), as_json)


@runs_group.command("cancel")
@click.argument("run_id")
@app_option
@database_options
@click.option("--tenant", type=NAME, help=_TENANT)
@handled
def cancel_command(
    run_id: str, app_spec: str | None, db_url: str | None, db_schema: str | None, tenant: str | None
) -> None:
    """Cancel a run. A run that is executing stops at its next call."""

    async def main() -> bool:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await app.runtime.cancel(run_id, scope=_scope_or_none(tenant))

    if asyncio.run(main()):
        say(f"run {run_id} is cancelled")
    else:
        say(f"run {run_id} had ended already")
        raise SystemExit(1)


@runs_group.command("retry")
@click.argument("run_id")
@app_option
@database_options
@click.option("--tenant", type=NAME, help=_TENANT)
@click.option(
    "--discard-in-flight",
    is_flag=True,
    help="Forget the journal entries of the step that failed and execute it from scratch.",
)
@handled
def retry_command(
    run_id: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str | None,
    discard_in_flight: bool,
) -> None:
    """Put a failed, stopped or escalated run back in the queue, from its last checkpoint."""

    async def main() -> bool:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await app.runtime.retry(
                run_id, scope=_scope_or_none(tenant), discard_in_flight=discard_in_flight
            )

    if asyncio.run(main()):
        say(f"run {run_id} is queued again")
    else:
        say(f"run {run_id} cannot be retried in its current status")
        raise SystemExit(1)


# -- signal -------------------------------------------------------------------------------------


@click.command("signal")
@click.argument("run_id")
@click.argument("name")
@app_option
@database_options
@click.option("--payload", metavar="JSON", help="What the signal carries, as JSON or @FILE.")
@click.option("--tenant", type=NAME, help=_TENANT)
@click.option(
    "--dedupe-key", type=NAME, help="Deliver the signal once: a second one with this key is dropped."
)
@handled
def signal_command(
    run_id: str,
    name: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    payload: str | None,
    tenant: str | None,
    dedupe_key: str | None,
) -> None:
    """Send the signal NAME to a run that waits for it."""
    body = read_json(payload, what="--payload")

    async def main() -> bool:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await app.runtime.signal(
                run_id, name, body, scope=_scope_or_none(tenant), dedupe_key=dedupe_key
            )

    if asyncio.run(main()):
        say(f"signal {name} delivered to run {run_id}")
    else:
        say(f"signal {name} was not delivered: the run has ended or the signal is a duplicate")
        raise SystemExit(1)


# -- worker -------------------------------------------------------------------------------------


@click.command("worker")
@app_option
@database_options
@click.option(
    "--concurrency", type=click.IntRange(min=1), default=8, show_default=True, help="Runs executed at a time."
)
@click.option(
    "--workflow",
    "workflows",
    type=NAME,
    multiple=True,
    help="Only take runs of this workflow. May be given again.",
)
@click.option(
    "--poll-interval",
    type=click.FloatRange(min=0.01),
    default=0.05,
    show_default=True,
    help="Seconds between two looks at the queue.",
)
@click.option(
    "--claim-batch",
    type=click.IntRange(min=1),
    default=8,
    show_default=True,
    help="Most runs taken from the queue at one look.",
)
@click.option(
    "--sweep-interval",
    type=click.FloatRange(min=0.1),
    default=5.0,
    show_default=True,
    help="How often the housekeeping of the action plane runs: timeouts of approvals, retries, reconciliation.",
)
@click.option(
    "--no-sweeps", is_flag=True, help="Leave the housekeeping of the action plane to another process."
)
@click.option("--no-schedules", is_flag=True, help="Leave starting scheduled runs to another worker.")
@click.option(
    "--once", is_flag=True, help="Execute what is runnable now and end, instead of serving until stopped."
)
@click.option(
    "--grace",
    type=click.FloatRange(min=0),
    default=20.0,
    show_default=True,
    help="Seconds active runs get to reach a checkpoint when the worker is stopped.",
)
@handled
def worker_command(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    concurrency: int,
    workflows: tuple[str, ...],
    poll_interval: float,
    claim_batch: int,
    sweep_interval: float,
    no_sweeps: bool,
    no_schedules: bool,
    once: bool,
    grace: float,
) -> None:
    """Execute runs until stopped.

    The worker claims runnable runs, executes them and keeps their leases alive. Stop it
    with Ctrl-C or SIGTERM: it stops claiming, lets active runs reach a checkpoint and
    hands back what is left, so another worker continues those runs. The traces of runs
    that end go to an OpenTelemetry collector when OTEL_EXPORTER_OTLP_ENDPOINT is set.
    """
    from honeyguide.server import OtlpExporter, WebhookDispatcher

    exporter = OtlpExporter.from_environment()

    async def main() -> int:
        async with open_app(app_spec, db_url, db_schema, needed_for="a worker") as app:
            traces = None
            if exporter is not None:
                traces = WebhookDispatcher(app.runtime.db, [exporter], clock=app.runtime.clock)
                await traces.migrate()
            try:
                if once:
                    return await execute_once(app, traces)
                return await serve_until_stopped(app, traces)
            finally:
                if traces is not None:
                    await traces.aclose()

    async def execute_once(app: Any, traces: Any) -> int:
        sweeps = app.plane is not None and not no_sweeps and hasattr(app.plane, "tick")
        if traces is not None:
            await traces.tick()  # sends what ended since the last time; the first time, starts the scans
        if sweeps:
            await app.plane.tick()
        if not no_schedules:
            await app.runtime.tick_schedules()
        executed = await app.runtime.drain()
        if sweeps:
            await app.plane.tick()
            executed += await app.runtime.drain()
        if traces is not None:
            await traces.tick()
        return int(executed)

    async def serve_until_stopped(app: Any, traces: Any) -> int:
        sweeps = app.plane is not None and not no_sweeps and hasattr(app.plane, "tick")
        worker = app.runtime.worker(
            concurrency=concurrency,
            poll_interval=poll_interval,
            claim_batch=claim_batch,
            workflows=list(workflows) or None,
            run_schedules=not no_schedules,
        )
        loop = asyncio.get_running_loop()
        for number in (signals.SIGINT, signals.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # no signal handlers on Windows
                loop.add_signal_handler(number, worker.request_stop)
        sweeper = asyncio.create_task(app.plane.sweep_forever(interval=sweep_interval)) if sweeps else None
        stop = asyncio.Event()
        sending = asyncio.create_task(traces.run(stop=stop)) if traces is not None else None
        names = ", ".join(sorted(app.runtime.registry.workflows())) or "no workflows"
        say(f"worker started: {names}; up to {concurrency} runs at a time. Stop it with Ctrl-C.")
        if exporter is not None:
            say(f"sending the traces of runs that end to {shown_url(exporter.endpoint)}")
        try:
            await worker.run(grace_seconds=grace)
        finally:
            if sweeper is not None:
                sweeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweeper
            if sending is not None:
                stop.set()
                await sending
        return int(worker.executed)

    executed = asyncio.run(main())
    say(
        f"executed {executed} run{'' if executed == 1 else 's'}"
        if once
        else f"worker stopped after {executed} executions"
    )


# -- replay -------------------------------------------------------------------------------------


@click.command("replay")
@click.argument("source", metavar="RUN_ID|TRACE")
@app_option
@database_options
@click.option("--tenant", type=NAME, help=_TENANT)
@click.option(
    "--mode",
    type=click.Choice(["recorded", "evidence"]),
    default="recorded",
    show_default=True,
    help="'recorded' answers every call from the recording. 'evidence' answers tools, lookups and "
    "retrievals from it and asks the models again.",
)
@click.option(
    "--version", type=NAME, help="Replay on this version of the workflow instead of the recorded one."
)
@click.option("--out", "-o", type=_FILE, help="Write the comparison of the two runs as an HTML page.")
@click.option("--save", type=_FILE, help="Write the trace of the replayed run to this JSON file.")
@handled
def replay_command(
    source: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str | None,
    mode: str,
    version: str | None,
    out: Path | None,
    save: Path | None,
) -> None:
    """Run a recorded run again on today's code and say where it differs.

    The source is the id of a run in the database, or a trace in a JSON file, such as one
    kept in the repository as a regression test. With a file and no --db the replay runs
    in a database in memory.

    In the 'recorded' mode nothing reaches a model, a tool or a system of record, and
    writes go to simulated connectors only. The command ends with exit code 0 when the
    replay took the same path with the same results, and with 1 when it differs.
    """
    from_file = Path(source).is_file()
    database_url = db_url or ("sqlite://" if from_file else None)

    async def main() -> tuple[Trace, Trace, RecordedReplay]:
        async with open_app(app_spec, database_url, db_schema, needed_for="a replay") as app:
            if from_file:
                recording = read_trace(Path(source))
            else:
                recording = await app.runtime.trace(source, scope=_scope_or_none(tenant))
            run = recording.run
            replay = (
                RecordedReplay(recording)
                if mode == "recorded"
                else RecordedReplay(recording, kinds=EVIDENCE_KINDS, match="position", on_miss="live")
            )
            scope = Scope(tenant_id=run.tenant_id, principal=run.principal, account_id=run.account_id)
            record = await app.runtime.run(
                run.workflow,
                run.input,
                scope=scope,
                mode="replay",
                replay=replay,
                version=version or run.workflow_version,
                tags={"replay.of": run.run_id},
            )
            return recording, await app.runtime.trace(record.run_id), replay

    recording, replayed, replay = asyncio.run(main())
    stats = replay.stats
    say(f"replayed run {recording.run.run_id} as {replayed.run.run_id}: {replayed.run.status.value}")
    say(f"  {stats.served} calls answered from the recording, {stats.live} made live")
    if save is not None:
        write_file(save, replayed.to_json(indent=2))
        say(f"  wrote {save}")
    if out is not None:
        write_file(out, render_diff(recording, replayed, left_name="recorded", right_name="replayed"))
        say(f"  wrote {out}")
    divergence = recording.first_divergence(replayed)
    if divergence is None and replayed.run.status == recording.run.status:
        say("  same path and same results as the recording")
        return
    say("  " + diff_summary(recording, replayed, left_name="the recording", right_name="the replay"))
    raise SystemExit(1)
