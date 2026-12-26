"""``honeyguide trace``: look at recorded runs, one at a time or two side by side."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click

from honeyguide.core.redaction import Redactor
from honeyguide.core.trace import Trace
from honeyguide.evals import diff_summary, render_diff, render_trace, trace_summary

from .common import NAME, acting_scope, database_options, handled, open_app, read_trace, say, write_file

_FILE = click.Path(dir_okay=False, path_type=Path)
_EXISTING = click.Path(exists=True, dir_okay=False, path_type=Path)


@click.group("trace")
def trace_group() -> None:
    """Look at recorded runs: one run, or two side by side."""


def _masked(trace: Trace, redact: bool, pii: bool) -> Trace:
    if pii:
        return trace.redacted(Redactor.with_pii())
    if redact:
        return trace.redacted()
    return trace


@trace_group.command("export")
@click.argument("run_id")
@database_options
@click.option("--out", "-o", type=_FILE, required=True, help="The JSON file to write.")
@click.option(
    "--tenant",
    type=NAME,
    help="The tenant the run belongs to. When given, a run of another tenant is refused.",
)
@click.option("--redact", is_flag=True, help="Mask passwords, keys and tokens in the file.")
@click.option(
    "--pii", is_flag=True, help="Also mask e-mail addresses, phone numbers and US social security numbers."
)
@handled
def export_command(
    run_id: str,
    db_url: str | None,
    db_schema: str | None,
    out: Path,
    tenant: str | None,
    redact: bool,
    pii: bool,
) -> None:
    """Write the trace of a run in the database to a file.

    The file is what the other trace commands read, what ``honeyguide replay`` runs
    again, and what ``honeyguide eval add-trace`` turns into an eval case.
    """

    async def main() -> Trace:
        async with open_app(None, db_url, db_schema) as app:
            return await app.runtime.trace(run_id, scope=acting_scope(tenant) if tenant else None)

    trace = _masked(asyncio.run(main()), redact, pii)
    write_file(out, trace.to_json(indent=2))
    calls = len(trace.calls())
    say(f"wrote {out}: {calls} call{'' if calls == 1 else 's'} of run {trace.run.run_id}")


@trace_group.command("show")
@click.argument("trace_file", metavar="TRACE", type=_EXISTING)
@handled
def show_command(trace_file: Path) -> None:
    """List the calls of the run recorded in TRACE, in order."""
    say(trace_summary(read_trace(trace_file)))


@trace_group.command("view")
@click.argument("trace_file", metavar="TRACE", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, required=True, help="The HTML file to write.")
@click.option("--title", help="The heading of the page. The run's id by default.")
@click.option("--redact", is_flag=True, help="Mask passwords, keys and tokens on the page.")
@click.option(
    "--pii", is_flag=True, help="Also mask e-mail addresses, phone numbers and US social security numbers."
)
@handled
def view_command(trace_file: Path, out: Path, title: str | None, redact: bool, pii: bool) -> None:
    """Write the run recorded in TRACE as a page to look at.

    The page shows every call with its input and its result. It stands alone: it loads
    nothing and runs no script. It shows what the trace holds, so use --redact before a
    page leaves your hands.
    """
    trace = _masked(read_trace(trace_file), redact, pii)
    write_file(out, render_trace(trace, title=title))
    say(f"wrote {out}")


@trace_group.command("diff")
@click.argument("left_file", metavar="LEFT", type=_EXISTING)
@click.argument("right_file", metavar="RIGHT", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, help="Also write the comparison as an HTML page.")
@click.option("--left-name", default="left", show_default=True, help="What the first run is called.")
@click.option("--right-name", default="right", show_default=True, help="What the second run is called.")
@click.option("--title", help="The heading of the page.")
@click.option("--redact", is_flag=True, help="Mask passwords, keys and tokens on the page.")
@click.option(
    "--pii", is_flag=True, help="Also mask e-mail addresses, phone numbers and US social security numbers."
)
@handled
def diff_command(
    left_file: Path,
    right_file: Path,
    out: Path | None,
    left_name: str,
    right_name: str,
    title: str | None,
    redact: bool,
    pii: bool,
) -> None:
    """Say where the runs recorded in LEFT and RIGHT first differ.

    The runs are compared call by call, in the order that does not depend on timing: by
    node, kind and name, then input, then how the call ended, then its result. Like
    diff, the command ends with exit code 0 when the runs are the same and with 1 when
    they differ.
    """
    left, right = read_trace(left_file), read_trace(right_file)
    say(diff_summary(left, right, left_name=left_name, right_name=right_name))
    if out is not None:
        page = render_diff(
            _masked(left, redact, pii),
            _masked(right, redact, pii),
            left_name=left_name,
            right_name=right_name,
            title=title,
        )
        write_file(out, page)
        say(f"wrote {out}")
    if left.first_divergence(right) is not None:
        raise click.exceptions.Exit(1)


@trace_group.command("redact")
@click.argument("trace_file", metavar="TRACE", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, required=True, help="The trace file to write.")
@click.option(
    "--pii", is_flag=True, help="Also mask e-mail addresses, phone numbers and US social security numbers."
)
@handled
def redact_command(trace_file: Path, out: Path, pii: bool) -> None:
    """Write a copy of TRACE with passwords, keys and tokens masked.

    Values under keys such as password, token and api_key are replaced, and so is text
    that looks like a credential. This finds what follows a known pattern and nothing
    else: read a trace before it goes into a repository.
    """
    trace = _masked(read_trace(trace_file), True, pii)
    write_file(out, trace.to_json(indent=2) + "\n")
    say(f"wrote {out}")
