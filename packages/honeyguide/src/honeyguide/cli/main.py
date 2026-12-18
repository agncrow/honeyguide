"""Entry point for the ``honeyguide`` command."""

from __future__ import annotations

import click

from .database import db_group
from .evals import eval_group
from .traces import trace_group


@click.group()
@click.version_option(package_name="honeyguide", prog_name="honeyguide")
def cli() -> None:
    """Honeyguide: reliable AI agents on one journal."""


cli.add_command(db_group)
cli.add_command(eval_group)
cli.add_command(trace_group)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
