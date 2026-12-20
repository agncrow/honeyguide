"""Entry point for the ``honeyguide`` command."""

from __future__ import annotations

import click

from .database import db_group
from .evals import eval_group
from .ledger import ledger_group
from .mcp_proxy import mcp_proxy_command
from .new import new_command
from .ops import approvals_group, kill_switch_group
from .prune import prune_command
from .runs import replay_command, run_command, runs_group, signal_command, worker_command
from .serve import serve_command
from .traces import trace_group


@click.group()
@click.version_option(package_name="honeyguide", prog_name="honeyguide")
def cli() -> None:
    """Honeyguide: reliable AI agents on one journal."""


for command in (
    new_command,
    run_command,
    runs_group,
    signal_command,
    worker_command,
    serve_command,
    mcp_proxy_command,
    approvals_group,
    kill_switch_group,
    ledger_group,
    replay_command,
    trace_group,
    eval_group,
    prune_command,
    db_group,
):
    cli.add_command(command)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
