"""``honeyguide ledger``: check the chain over the stage log, and keep its heads."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, LedgerChain, SimulatedCrm, Write
from honeyguide.cli.main import cli
from honeyguide.core import Scope
from honeyguide.core.db import SqliteDatabase

KEY = "a key for the chain, kept outside the database"
WITH_KEY = {"HONEYGUIDE_LEDGER_KEY": KEY}


class SetRating(BaseModel):
    lead_id: str
    rating: str


def actions() -> ActionRegistry:
    registry = ActionRegistry()

    @registry.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
    def set_rating(p: SetRating) -> Write:
        """Rate the lead."""
        return Write.update(p.lead_id, {"Rating": p.rating})

    return registry


async def _write(path: Path, chain: LedgerChain | None, ratings: list[str]) -> None:
    db = SqliteDatabase(str(path))
    await db.open()
    try:
        crm = SimulatedCrm(db)
        await crm.migrate()
        if await crm.get("acme", "Lead", "L1") is None:
            await crm.seed("acme", "Lead", "L1", {"Company": "Acme", "Rating": "cold"})
        plane = ActionPlane(db, registry=actions(), connectors={"crm": crm}, ledger_chain=chain)
        await plane.migrate()
        for rating in ratings:
            await plane.propose(
                "lead.set_rating",
                {"lead_id": "L1", "rating": rating},
                scope=Scope.system("acme"),
                idempotency_key=rating,
            )
    finally:
        await db.close()


def write(path: Path, ratings: list[str], chain: LedgerChain | None = None) -> None:
    asyncio.run(_write(path, chain, ratings))


def tamper(path: Path, sql: str) -> None:
    """Change the database by hand, without its append-only triggers."""
    with sqlite3.connect(path) as conn:
        for trigger in (
            "hg_action_events_no_update",
            "hg_action_events_no_delete",
            "hg_ledger_chain_no_delete",
        ):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute(sql)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HONEYGUIDE_LEDGER_KEY", "HONEYGUIDE_LEDGER_CHAIN", "HONEYGUIDE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.db"
    write(path, ["hot", "warm"], LedgerChain(KEY))
    return path


def run(*arguments: str | Path, code: int = 0, env: dict[str, str] | None = None) -> Result:
    result = CliRunner().invoke(
        cli, [str(argument) for argument in arguments], env=env, prog_name="honeyguide"
    )
    assert result.exit_code == code, (result.exit_code, result.output, result.exception)
    return result


def links(path: Path) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM hg_ledger_chain").fetchone()[0])


def test_verify_says_ok_when_nothing_was_changed(database: Path) -> None:
    output = run("ledger", "verify", "--db", f"sqlite:///{database}", env=WITH_KEY).output

    count = links(database)
    assert output.splitlines() == [
        f"acme: {count} links, {count - 1} stage entries checked, 0 pruned (key {LedgerChain(KEY).key_id})",
        "ok: the chain was not changed",
    ]


def test_verify_lists_what_was_changed_and_exits_with_1(database: Path) -> None:
    tamper(database, "UPDATE hg_action_events SET stage = 'approved' WHERE id = 2")

    output = run("ledger", "verify", "--db", f"sqlite:///{database}", code=1, env=WITH_KEY).output
    lines = output.splitlines()
    assert lines[1].startswith("  stage entry 2 of action act_")
    assert lines[1].endswith(" was changed after it was written")
    assert lines[-1] == "problems in 1 of 1 chains"

    [report] = json.loads(
        run("ledger", "verify", "--db", f"sqlite:///{database}", "--json", code=1, env=WITH_KEY).output
    )
    assert (report["tenant_id"], report["ok"], len(report["problems"])) == ("acme", False, 1)


def test_a_chain_made_with_a_key_needs_the_key(database: Path) -> None:
    output = run("ledger", "verify", "--db", f"sqlite:///{database}", "--tenant", "acme", code=1).output

    assert f"the chain was made with key {LedgerChain(KEY).key_id} and is being checked with no key" in output


def test_heads_kept_over_time_show_a_chain_cut_short(database: Path, tmp_path: Path) -> None:
    url = f"sqlite:///{database}"
    kept = tmp_path / "heads.json"
    first = run("ledger", "head", "--db", url, "--json").output
    write(database, ["cold"], LedgerChain(KEY))
    second = run("ledger", "head", "--db", url, "--json").output
    kept.write_text(first + second, encoding="utf-8")
    [head] = json.loads(second)
    assert (head["tenant_id"], head["seq"]) == ("acme", links(database))
    table = run("ledger", "head", "--db", url).output.splitlines()
    assert table[0].split() == ["tenant", "links", "hash", "last", "link", "(UTC)"]
    assert table[1].split()[:3] == ["acme", str(head["seq"]), head["chain_hash"]]

    assert run("ledger", "verify", "--db", url, "--heads", kept, env=WITH_KEY).output.endswith(
        "ok: the chain was not changed\n"
    )

    cut = json.loads(first)[0]
    tamper(database, f"DELETE FROM hg_ledger_chain WHERE seq > {cut['seq']}")
    tamper(database, f"UPDATE hg_ledger_heads SET seq = {cut['seq']}, chain_hash = '{cut['chain_hash']}'")
    output = run("ledger", "verify", "--db", url, "--heads", kept, code=1, env=WITH_KEY).output
    assert (
        f"  the chain ends at link {cut['seq']}, before the head kept at link {head['seq']}: links were cut off"
        in output
    )


def test_without_a_chain_there_is_nothing_to_check(tmp_path: Path) -> None:
    path = tmp_path / "plain.db"
    write(path, ["hot"])

    assert "no tenant has a chain" in run("ledger", "verify", "--db", f"sqlite:///{path}", code=1).output
    assert "no tenant has a chain" in run("ledger", "head", "--db", f"sqlite:///{path}").output


def test_a_file_that_holds_no_heads_is_refused(database: Path, tmp_path: Path) -> None:
    broken = tmp_path / "heads.json"
    broken.write_text('[{"tenant_id": "acme"', encoding="utf-8")
    url = f"sqlite:///{database}"

    assert (
        "is not what `honeyguide ledger head --json` writes"
        in run("ledger", "verify", "--db", url, "--heads", broken, code=2).output
    )
    broken.write_text('[{"tenant": "acme"}]', encoding="utf-8")
    assert (
        "holds something that is not a head"
        in run("ledger", "verify", "--db", url, "--heads", broken, code=2).output
    )
    assert (
        "cannot read"
        in run("ledger", "verify", "--db", url, "--heads", tmp_path / "missing.json", code=2).output
    )
