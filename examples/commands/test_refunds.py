"""The application of the command line page, driven the way the page drives it.

Every command is a process of its own in real use, so each call here opens the database
afresh.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from honeyguide.cli.main import cli

HERE = Path(__file__).parent


class Shell:
    def __init__(self, database: Path) -> None:
        self.env = {"HONEYGUIDE_APP": "refunds:build_app", "HONEYGUIDE_DATABASE_URL": f"sqlite:///{database}"}

    def __call__(self, *arguments: str, code: int = 0, **env: str) -> str:
        result = CliRunner().invoke(cli, list(arguments), env={**self.env, **env})
        assert result.exit_code == code, result.output + repr(result.exception)
        return result.output

    def status(self, run_id: str) -> Any:
        return json.loads(self("runs", "show", run_id, "--json"))


@pytest.fixture
def shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shell:
    monkeypatch.chdir(HERE)  # the command imports the application from the folder it is run in
    monkeypatch.delenv("PAYMENTS_DOWN", raising=False)
    shell = Shell(tmp_path / "refunds.db")
    assert shell("db", "migrate").startswith("applied")
    return shell


def start(shell: Shell, order_id: str) -> str:
    refund = json.dumps({"order_id": order_id, "amount": 120})
    run: dict[str, Any] = json.loads(shell("run", "refund", "--tenant", "acme", "--input", refund, "--json"))
    assert run["status"] == "queued"
    return str(run["run_id"])


def test_a_refund_waits_for_its_review_and_is_paid(shell: Shell) -> None:
    run_id = start(shell, "A-100")

    assert shell("worker", "--once") == "executed 1 run\n"
    assert '  waits for  ["reviewed"]' in shell("runs", "show", run_id)
    assert shell("signal", run_id, "reviewed", "--payload", '{"by": "dana"}') == (
        f"signal reviewed delivered to run {run_id}\n"
    )
    shell("worker", "--once")

    final = shell.status(run_id)
    assert final["status"] == "completed"
    assert final["result"]["receipt"] == "refunded 120.00 for order A-100"
    assert final["result"]["reviewed_by"] == "dana"
    assert "was not delivered" in shell("signal", run_id, "reviewed", "--payload", '{"by": "dana"}', code=1)


def test_a_failed_run_is_retried_from_its_last_checkpoint(shell: Shell) -> None:
    run_id = start(shell, "A-100")
    shell("worker", "--once")
    shell("signal", run_id, "reviewed", "--payload", '{"by": "dana"}')

    shell("worker", "--once", PAYMENTS_DOWN="1")

    failed = shell.status(run_id)
    assert failed["status"] == "failed"
    assert failed["error"]["message"] == "the payment service does not answer"
    assert failed["error"]["node"] == "pay"
    assert shell("runs", "retry", run_id) == f"run {run_id} is queued again\n"
    shell("worker", "--once")
    paid = shell.status(run_id)
    assert paid["status"] == "completed"
    assert paid["result"]["reviewed_by"] == "dana"  # the review was not asked for again
    assert "cannot be retried" in shell("runs", "retry", run_id, code=1)


def test_a_run_is_cancelled_once(shell: Shell) -> None:
    run_id = start(shell, "A-101")

    assert shell("runs", "cancel", run_id) == f"run {run_id} is cancelled\n"
    assert shell("runs", "cancel", run_id, code=1) == f"run {run_id} had ended already\n"
    assert shell("worker", "--once") == "executed 0 runs\n"
    assert shell.status(run_id)["status"] == "cancelled"
