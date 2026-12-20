"""``honeyguide db``: set up the database."""

from __future__ import annotations

import asyncio

import click

from honeyguide.actions import ACTION_MIGRATIONS, SIMCRM_MIGRATIONS
from honeyguide.context import CONTEXT_MIGRATIONS, MemoryStore
from honeyguide.core import CORE_MIGRATIONS
from honeyguide.core.clock import SystemClock
from honeyguide.core.db import applied_versions, migrate
from honeyguide.evals import EVALS_MIGRATIONS
from honeyguide.routing import ROUTING_MIGRATIONS
from honeyguide.runtime import RUNTIME_MIGRATIONS
from honeyguide.server.schema import SERVER_MIGRATIONS

from .common import database_options, handled, open_database, say


@click.group("db")
def db_group() -> None:
    """Set up the database."""


@db_group.command("migrate")
@database_options
@click.option(
    "--simulated-crm",
    is_flag=True,
    help="Also create the tables of the simulated CRM, which is for development and tests.",
)
@handled
def migrate_command(db_url: str | None, db_schema: str | None, simulated_crm: bool) -> None:
    """Create or upgrade the tables of every Honeyguide package.

    Migrations only go forward, and each is applied once. The command can be run again
    at any time, and from several processes at once. On Postgres it also adds the
    pgvector column of the memory tables when the extension can be used. Without --db
    and HONEYGUIDE_DATABASE_URL it creates honeyguide.db in the current folder.
    """
    sets = [
        CORE_MIGRATIONS,
        RUNTIME_MIGRATIONS,
        ACTION_MIGRATIONS,
        CONTEXT_MIGRATIONS,
        ROUTING_MIGRATIONS,
        EVALS_MIGRATIONS,
        SERVER_MIGRATIONS,
    ]
    if simulated_crm:
        sets.append(SIMCRM_MIGRATIONS)

    async def main() -> tuple[list[str], dict[str, int]]:
        async with open_database(db_url, db_schema, create=True) as database:
            applied = await migrate(database, *sets)
            # The memory store decides about the pgvector column, which no migration can.
            await MemoryStore(database, SystemClock()).migrate()
            in_place = {
                migrations.package: len(await applied_versions(database, migrations.package))
                for migrations in sets
            }
            return applied, in_place

    applied, in_place = asyncio.run(main())
    if applied:
        say(f"applied {len(applied)} migration{'' if len(applied) == 1 else 's'}:")
        for name in applied:
            say(f"  {name}")
    else:
        say("the database is up to date")
    say("in place: " + ", ".join(f"{package} {count}" for package, count in in_place.items()))
