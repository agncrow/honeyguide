"""``honeyguide prune``: delete what ended long enough ago, to keep data only as long as needed."""

from __future__ import annotations

import asyncio
import re

import click

from honeyguide.runtime import HOLD_TAG

from .common import CliError, Loaded, app_option, database_options, handled, open_app, say, when

_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86_400.0, "w": 604_800.0}


def _duration(ctx: click.Context, param: click.Parameter, value: str | None) -> float | None:
    """A length of time such as ``180d``, ``12h``, ``90m`` or ``2w``, as seconds."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*", value.lower())
    if match is None:
        raise click.BadParameter(f"{value!r} is not a length of time such as 180d, 12h or 2w")
    return float(match.group(1)) * _UNITS[match.group(2)]


async def _has_table(app: Loaded, table: str) -> bool:
    try:
        await app.database.fetch_val(f"SELECT COUNT(*) FROM {table} WHERE 1 = 0")  # noqa: S608 - a fixed name
    except Exception:
        return False
    return True


@click.command("prune")
@app_option
@database_options
@click.option(
    "--older-than",
    metavar="DURATION",
    callback=_duration,
    required=True,
    help="Delete runs that ended longer ago than this, such as 180d (units: s, m, h, d, w).",
)
@click.option(
    "--actions-older-than",
    metavar="DURATION",
    callback=_duration,
    default=None,
    help="Also delete the actions that finished longer ago than this, with their approvals.",
)
@click.option("--tenant", default=None, help="Only this tenant's runs and actions.")
@click.option("--workflow", default=None, help="Only runs of this workflow.")
@click.option(
    "--keep-tag",
    default=HOLD_TAG,
    show_default=True,
    help="Keep runs that carry this tag, however old. Give an empty value to keep none.",
)
@click.option("--dry-run", is_flag=True, help="Count what would be deleted, and delete nothing.")
@click.option("--yes", is_flag=True, help="Delete without asking first.")
@handled
def prune_command(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    older_than: float,
    actions_older_than: float | None,
    tenant: str | None,
    workflow: str | None,
    keep_tag: str,
    dry_run: bool,
    yes: bool,
) -> None:
    """Delete runs that ended long enough ago, with their journal.

    A run that has not ended is never deleted, nor one tagged legal_hold. The records of
    webhook and Slack deliveries go too, when neither --tenant nor --workflow narrows the
    prune. Actions and their approvals, the record of what was written to other systems and
    who allowed it, go only with --actions-older-than, usually a longer time; the actions
    of a run tagged legal_hold stay. Without --yes the command shows what it would delete
    and asks first.
    """
    from honeyguide.actions import Ledger, LedgerChain
    from honeyguide.server import WebhookDispatcher

    async def prune(app: Loaded, *, preview: bool) -> list[str]:
        lines: list[str] = []
        runs = await app.runtime.prune(
            older_than, tenant=tenant, workflow=workflow, keep_tag=keep_tag or None, dry_run=preview
        )
        held = f"; {runs.held} kept for the {keep_tag} tag" if runs.held else ""
        lines.append(
            f"  runs        {runs.runs} that ended before {when(runs.cutoff)} UTC, with "
            f"{runs.journal_entries} journal entries and {runs.signals} signals{held}"
        )
        if actions_older_than is not None:
            if not await _has_table(app, "hg_actions"):
                lines.append("  actions     none: this database has no action plane")
            else:
                ledger = getattr(app.plane, "ledger", None)
                if not isinstance(ledger, Ledger):
                    ledger = Ledger(app.database, app.runtime.clock, chain=LedgerChain.from_environment())
                try:
                    actions = await ledger.prune(
                        cutoff=app.runtime.clock.now() - actions_older_than,
                        tenant_id=tenant,
                        keep_tag=keep_tag or None,
                        dry_run=preview,
                    )
                except Exception as exc:
                    if "append-only" in str(exc):
                        raise CliError(
                            "the database refuses to delete actions: run `honeyguide db migrate` first"
                        ) from exc
                    raise
                kept = f"; {actions.held} kept for the {keep_tag} tag of their run" if actions.held else ""
                lines.append(
                    f"  actions     {actions.actions} that finished before {when(actions.cutoff)} UTC, with "
                    f"{actions.events} stage entries and {actions.approvals} approval requests{kept}"
                )
        if tenant is None and workflow is None and await _has_table(app, "hg_webhook_deliveries"):
            dispatcher = WebhookDispatcher(app.database, [], clock=app.runtime.clock)
            try:
                sent = await dispatcher.prune(older_than, dry_run=preview)
            finally:
                await dispatcher.aclose()
            lines.append(
                f"  deliveries  {sent.deliveries} webhook and Slack deliveries and {sent.slack_messages} "
                f"Slack message records made before {when(sent.cutoff)} UTC"
            )
        return lines

    async def main() -> None:
        async with open_app(app_spec, db_url, db_schema) as app:
            say("would delete:" if dry_run or not yes else "deleting:")
            if dry_run or not yes:
                for line in await prune(app, preview=True):
                    say(line)
                if dry_run:
                    return
                if not click.confirm("Delete them?", default=False):
                    say("nothing was deleted")
                    return
                say("deleted:")
            for line in await prune(app, preview=False):
                say(line)

    asyncio.run(main())
