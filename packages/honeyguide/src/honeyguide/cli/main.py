"""Entry point for the ``honeyguide`` command."""

from __future__ import annotations

import click


@click.group()
@click.version_option(package_name="honeyguide")
def cli() -> None:
    """Honeyguide: reliable AI agents on one journal."""


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
