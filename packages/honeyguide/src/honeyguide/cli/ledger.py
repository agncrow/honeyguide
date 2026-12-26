"""``honeyguide ledger``: check that the record of writes and approvals was not changed afterwards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import click
from pydantic import ValidationError

from honeyguide.actions import ChainHead, ChainReport, Ledger, LedgerChain
from honeyguide.actions.chain import CHAIN_VARIABLE, KEY_VARIABLE

from .common import NAME, CliError, database_options, handled, open_app, say, say_json, table, when

_NO_CHAIN = (
    f"no tenant has a chain: set {KEY_VARIABLE}, or {CHAIN_VARIABLE}=on for a chain without a key, "
    "in every process that writes actions"
)


@click.group("ledger")
def ledger_group() -> None:
    """Check the hash chain over the action ledger's stage log.

    Every process that has HONEYGUIDE_LEDGER_KEY links each stage entry into its tenant's
    chain, with that key; HONEYGUIDE_LEDGER_CHAIN=on does it without a key.
    """


def read_heads(path: Path) -> list[ChainHead]:
    """The heads in a file that ``honeyguide ledger head --json`` wrote to, once or many times."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(f"cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise CliError(f"{path} is not what `honeyguide ledger head --json` writes: {exc}") from exc
    decoder = json.JSONDecoder()
    heads: list[ChainHead] = []
    index = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            value, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            raise CliError(f"{path} is not what `honeyguide ledger head --json` writes: {exc}") from exc
        for item in value if isinstance(value, list) else [value]:
            try:
                heads.append(ChainHead.model_validate(item))
            except ValidationError as exc:
                raise CliError(f"{path} holds something that is not a head: {json.dumps(item)[:80]}") from exc
    if not heads:
        raise CliError(f"{path} holds no heads")
    return heads


def _summary(report: ChainReport) -> str:
    parts = [f"{report.links} links", f"{report.events} stage entries checked", f"{report.pruned} pruned"]
    if report.before_chain:
        parts.append(f"{report.before_chain} from before the chain")
    return f"{report.tenant_id}: {', '.join(parts)} ({report.key or 'no chain'})"


@ledger_group.command("verify")
@database_options
@click.option("--tenant", type=NAME, default=None, help="Only this tenant's chain.")
@click.option(
    "--heads",
    "heads_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="A file of heads kept with `honeyguide ledger head --json`; each must still be in its chain.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the reports as JSON.")
@handled
def verify_command(
    db_url: str | None, db_schema: str | None, tenant: str | None, heads_file: Path | None, as_json: bool
) -> None:
    """Check the chain against the stage log; exit with 1 if anything was changed.

    Finds a stage entry or a link that was changed, removed other than by a prune, or added
    by hand, and a chain rewritten or cut short since the heads in --heads were kept. A
    chain made with a key is checked with the same HONEYGUIDE_LEDGER_KEY.
    """
    heads = read_heads(heads_file) if heads_file is not None else []

    async def main() -> list[ChainReport]:
        async with open_app(None, db_url, db_schema) as app:
            ledger = Ledger(app.database, app.runtime.clock, chain=LedgerChain.from_environment())
            return await ledger.verify(tenant_id=tenant, heads=heads)

    reports = asyncio.run(main())
    if as_json:
        say_json([{**report.model_dump(mode="json"), "ok": report.ok} for report in reports])
    elif not reports:
        say(_NO_CHAIN)
    else:
        for report in reports:
            say(_summary(report))
            for problem in report.problems:
                say(f"  {problem.problem}")
            if report.more_problems:
                say(f"  and {report.more_problems} more problems")
        broken = [report for report in reports if not report.ok]
        if broken:
            say(f"problems in {len(broken)} of {len(reports)} chains")
        else:
            say(
                f"ok: {'the chain was' if len(reports) == 1 else f'all {len(reports)} chains were'} not changed"
            )
    if not reports or any(not report.ok for report in reports):
        raise SystemExit(1)


@ledger_group.command("head")
@database_options
@click.option("--tenant", type=NAME, default=None, help="Only this tenant's head.")
@click.option(
    "--json", "as_json", is_flag=True, help="Print the heads as JSON, to keep for `verify --heads`."
)
@handled
def head_command(db_url: str | None, db_schema: str | None, tenant: str | None, as_json: bool) -> None:
    """Print where each tenant's chain ends.

    Keep the output on a schedule somewhere the database's administrators cannot change,
    such as a log service or write-once storage: `honeyguide ledger verify --heads FILE`
    then finds a chain that was rewritten or cut short since.
    """

    async def main() -> list[ChainHead]:
        async with open_app(None, db_url, db_schema) as app:
            return await Ledger(app.database).heads(tenant_id=tenant)

    heads = asyncio.run(main())
    if as_json:
        say_json([head.model_dump(mode="json") for head in heads])
    elif not heads:
        say(_NO_CHAIN)
    else:
        rows = [(head.tenant_id, head.seq, head.chain_hash, when(head.ts)) for head in heads]
        say(table(rows, ("tenant", "links", "hash", "last link (UTC)")))
