"""The hash chain over the stage log: a stage entry changed, removed or added afterwards shows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from honeyguide.actions import ActionPlane, ChainHead, ChainReport, Ledger, LedgerChain
from honeyguide.actions.chain import chain_text, event_digest, link_fields
from honeyguide.actions.testing import approver
from honeyguide.core import ActionStatus, Scope
from honeyguide.core.canonical import from_json
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

KEY = "a key for the chain, kept outside the database"
OTHER_KEY = "another key that some process was given by mistake"
DAY = 86_400.0


@pytest.fixture(autouse=True)
def _no_chain_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HONEYGUIDE_LEDGER_KEY", raising=False)
    monkeypatch.delenv("HONEYGUIDE_LEDGER_CHAIN", raising=False)


async def break_in(db: Database) -> None:
    """Turn off the triggers that keep the stage log and the chain append-only, as anyone
    with full access to the database can."""
    if db.dialect == "postgres":
        await db.execute("ALTER TABLE hg_action_events DISABLE TRIGGER hg_action_events_no_update")
        await db.execute("ALTER TABLE hg_ledger_chain DISABLE TRIGGER hg_ledger_chain_no_change")
    else:
        for trigger in (
            "hg_action_events_no_update",
            "hg_action_events_no_delete",
            "hg_ledger_chain_no_update",
            "hg_ledger_chain_no_delete",
        ):
            await db.execute(f"DROP TRIGGER {trigger}")


async def history(
    plane: ActionPlane, scope: Scope, tag: str = "", rating: str = "hot", region: str = "apac"
) -> list[str]:
    """A write made at once, one a person approved and one a person rejected."""
    done = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": rating}, scope=scope, idempotency_key=f"a{tag}"
    )
    asked = await plane.propose(
        "lead.move_region", {"lead_id": "L1", "region": region}, scope=scope, idempotency_key=f"b{tag}"
    )
    assert asked.approval_id is not None
    await plane.approvals.approve(asked.approval_id, scope=approver())
    approved = await plane.resume(asked.action_id)
    refused = await plane.propose(
        "lead.move_region", {"lead_id": "L2", "region": "emea"}, scope=scope, idempotency_key=f"c{tag}"
    )
    assert refused.approval_id is not None
    await plane.approvals.reject(refused.approval_id, scope=approver(), comment="not that region")
    rejected = await plane.resume(refused.action_id)
    assert [result.status for result in (done, approved, rejected)] == [
        ActionStatus.SUCCEEDED,
        ActionStatus.SUCCEEDED,
        ActionStatus.REJECTED,
    ]
    return [done.action_id, approved.action_id, rejected.action_id]


def problems(reports: list[ChainReport]) -> list[str]:
    return [problem.problem for report in reports for problem in report.problems]


async def count(db: Database, sql: str, **params: object) -> int:
    return int(await db.fetch_val(sql, params) or 0)


async def rewrite(db: Database, tenant_id: str, chain: LedgerChain) -> None:
    """Recompute every link of a tenant's chain from the stage log, as someone who changed
    the log and wants the chain to agree would."""
    rows = await db.fetch_all(
        "SELECT c.*, e.ts AS e_ts, e.stage AS e_stage, e.data AS e_data FROM hg_ledger_chain c "
        "LEFT JOIN hg_action_events e ON e.id = c.event_id WHERE c.tenant_id = :t ORDER BY c.seq",
        {"t": tenant_id},
    )
    previous = ""
    for row in rows:
        entry_hash = row["entry_hash"]
        if row["kind"] == "event" and row["e_stage"] is not None:
            entry_hash = event_digest(
                row["event_id"], row["action_id"], row["e_ts"], row["e_stage"], from_json(row["e_data"])
            )
        fields = link_fields(
            tenant_id=tenant_id,
            seq=row["seq"],
            kind=row["kind"],
            ts=row["ts"],
            event_id=row["event_id"],
            action_id=row["action_id"],
            entry_hash=entry_hash,
            key_id=row["key_id"],
        )
        previous = chain.link(previous, fields)
        await db.execute(
            "UPDATE hg_ledger_chain SET entry_hash = :e, chain_hash = :c WHERE tenant_id = :t AND seq = :s",
            {"e": entry_hash, "c": previous, "t": tenant_id, "s": row["seq"]},
        )
    await db.execute(
        "UPDATE hg_ledger_heads SET chain_hash = :c WHERE tenant_id = :t", {"c": previous, "t": tenant_id}
    )


async def approved_entry(db: Database, action_id: str) -> int:
    return await count(
        db, "SELECT id FROM hg_action_events WHERE action_id = :a AND stage = 'approved'", a=action_id
    )


# -- the chain as it is made -----------------------------------------------------------------------


async def test_without_a_chain_nothing_is_linked(plane: ActionPlane, scope: Scope, db: Database) -> None:
    await history(plane, scope)

    assert plane.ledger.chain is None
    assert await count(db, "SELECT COUNT(*) FROM hg_ledger_chain") == 0
    assert await plane.ledger.verify() == []


@pytest.mark.parametrize("key", [KEY, None], ids=["key", "no-key"])
async def test_every_stage_entry_is_linked_and_the_chain_checks_out(
    make_plane: PlaneFactory, scope: Scope, db: Database, key: str | None
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(key))
    await history(plane, scope)
    entries = await count(db, "SELECT COUNT(*) FROM hg_action_events")

    [report] = await plane.ledger.verify()
    [head] = await plane.ledger.heads()

    assert report.ok, report.problems
    assert (report.tenant_id, report.links, report.events, report.pruned, report.before_chain) == (
        "tenant-a",
        entries + 1,
        entries,
        0,
        0,
    )
    assert report.key == (f"key {LedgerChain(KEY).key_id}" if key else "no key")
    assert (head.tenant_id, head.seq) == ("tenant-a", entries + 1)
    assert report.head == head
    kinds = await db.fetch_all("SELECT kind FROM hg_ledger_chain ORDER BY seq LIMIT 2")
    assert [row["kind"] for row in kinds] == ["start", "event"]


async def test_tenants_have_chains_of_their_own(make_plane: PlaneFactory, scope: Scope) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    other = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "warm"},
        scope=Scope.system("tenant-b"),
        idempotency_key="x",
    )
    assert other.status is ActionStatus.SUCCEEDED

    reports = await plane.ledger.verify()

    assert [(report.tenant_id, report.ok) for report in reports] == [("tenant-a", True), ("tenant-b", True)]
    assert [report.tenant_id for report in await plane.ledger.verify(tenant_id="tenant-b")] == ["tenant-b"]
    assert [head.tenant_id for head in await plane.ledger.heads()] == ["tenant-a", "tenant-b"]


async def test_a_note_is_linked_too(make_plane: PlaneFactory, scope: Scope, db: Database) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    [done, *_] = await history(plane, scope)
    before = await count(db, "SELECT COUNT(*) FROM hg_ledger_chain")

    # Numbers that Postgres prints its own way still hash the same when read back.
    await plane.ledger.note(
        done, "noted", {"big": 1e20, "one": 1.0, "tiny": 1.5e-7, "huge": 10**30, "x": [0.1]}
    )

    assert await count(db, "SELECT COUNT(*) FROM hg_ledger_chain") == before + 1
    assert all(report.ok for report in await plane.ledger.verify())


async def test_text_a_database_cannot_hold_is_hashed_as_it_is_stored(
    make_plane: PlaneFactory, scope: Scope
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    odd = "a\x00b \ud83d end"  # a NUL, and half of an emoji
    params = {"lead_id": "L1", "status": "qualified", "score": 1, "reason": odd}
    asked = await plane.propose(
        "lead.move_region",
        {"lead_id": "L2", "region": "emea"},
        scope=scope,
        idempotency_key="move",
        rationale=odd,
    )
    done = await plane.propose("lead.qualify", params, scope=scope, idempotency_key="qualify", rationale=odd)
    await plane.approvals.reject(asked.approval_id or "", scope=approver(), comment=odd)
    rejected = await plane.resume(asked.action_id)

    assert (done.status, rejected.status) == (ActionStatus.SUCCEEDED, ActionStatus.REJECTED)
    assert done.diff is not None and done.diff.after_values()["RoutingReason"] == "a\ufffdb \ufffd end"
    assert rejected.reasons == ["rejected by dana: a\ufffdb \ufffd end"]
    assert problems(await plane.ledger.verify()) == []
    # The same request again is the same action, not another one under its id.
    again = await plane.propose("lead.qualify", params, scope=scope, idempotency_key="qualify")
    assert again.action_id == done.action_id


async def test_concurrent_writes_of_one_tenant_make_one_unbroken_chain(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))

    results = await asyncio.gather(
        *[
            plane.propose(
                "lead.set_rating", {"lead_id": "L1", "rating": rating}, scope=scope, idempotency_key=str(n)
            )
            for n, rating in enumerate(["hot", "warm", "cold"] * 4)
        ]
    )

    assert {result.status for result in results} <= {
        ActionStatus.SUCCEEDED,
        ActionStatus.NOOP,
        ActionStatus.CONFLICT,
    }
    [report] = await plane.ledger.verify()
    assert report.ok, report.problems
    assert report.links == await count(db, "SELECT COUNT(*) FROM hg_action_events") + 1


# -- what verify finds ----------------------------------------------------------------------------


async def test_a_changed_stage_entry_shows(make_plane: PlaneFactory, scope: Scope, db: Database) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    _, approved, _ = await history(plane, scope)
    entry = await approved_entry(db, approved)
    await break_in(db)

    await db.execute(
        "UPDATE hg_action_events SET data = :data WHERE id = :id",
        {"data": '{"from": "awaiting_approval", "to": "ready", "approved_by": ["mallory"]}', "id": entry},
    )

    [report] = await plane.ledger.verify()
    assert [(problem.problem, problem.event_id, problem.action_id) for problem in report.problems] == [
        (f"stage entry {entry} of action {approved} was changed after it was written", entry, approved)
    ]


async def test_a_removed_stage_entry_shows(make_plane: PlaneFactory, scope: Scope, db: Database) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    _, approved, _ = await history(plane, scope)
    entry = await approved_entry(db, approved)
    await break_in(db)

    await db.execute("DELETE FROM hg_action_events WHERE id = :id", {"id": entry})

    assert problems(await plane.ledger.verify()) == [
        f"stage entry {entry} of action {approved} is gone, and no prune removed it"
    ]


async def test_a_stage_entry_added_by_hand_or_without_the_chain_shows(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    _, _, rejected = await history(plane, scope)

    # A process that was not given the chain writes as if nothing were wrong.
    await Ledger(db).note(rejected, "approved", {"approved_by": ["mallory"]})
    entry = await approved_entry(db, rejected)

    assert problems(await plane.ledger.verify()) == [
        f"stage entry {entry} of action {rejected} (approved) has no link in the chain: it was added by "
        "hand or by a process that runs without the chain, or its link was removed"
    ]


async def test_a_changed_or_removed_link_shows(make_plane: PlaneFactory, scope: Scope, db: Database) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    await break_in(db)

    await db.execute("UPDATE hg_ledger_chain SET ts = ts + 1 WHERE seq = 3")
    removed = await db.fetch_all(
        "SELECT event_id, action_id FROM hg_ledger_chain WHERE seq IN (6, 7) ORDER BY event_id"
    )
    await db.execute("DELETE FROM hg_ledger_chain WHERE seq IN (6, 7)")

    found = problems(await plane.ledger.verify())
    assert found[:2] == ["link 3 was changed after it was made", "links 6 to 7 are missing"]
    # Their stage entries are still there, and now have no link.
    assert [problem.split(" (")[0] for problem in found[2:]] == [
        f"stage entry {row['event_id']} of action {row['action_id']}" for row in removed
    ]


async def test_without_a_key_a_rebuilt_chain_shows_only_against_a_kept_head(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain())
    _, approved, _ = await history(plane, scope)
    kept = await plane.ledger.heads()
    entry = await approved_entry(db, approved)
    await break_in(db)

    await db.execute(
        "UPDATE hg_action_events SET data = :data WHERE id = :id",
        {"data": '{"from": "awaiting_approval", "to": "ready", "approved_by": ["mallory"]}', "id": entry},
    )
    await rewrite(db, "tenant-a", LedgerChain())

    assert problems(await plane.ledger.verify()) == []
    [problem] = problems(await plane.ledger.verify(heads=kept))
    assert problem == f"link {kept[0].seq} is not the one kept as a head: the chain was rewritten"


async def test_with_a_key_a_rebuilt_chain_shows(make_plane: PlaneFactory, scope: Scope, db: Database) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    _, approved, _ = await history(plane, scope)
    entry = await approved_entry(db, approved)
    await break_in(db)
    await db.execute(
        "UPDATE hg_action_events SET data = :data WHERE id = :id",
        {"data": '{"from": "awaiting_approval", "to": "ready", "approved_by": ["mallory"]}', "id": entry},
    )

    # Without the key, the links can be rebuilt with another key, or with none.
    await rewrite(db, "tenant-a", LedgerChain(OTHER_KEY))
    found = problems(await plane.ledger.verify())
    assert found[0] == "link 1 was changed after it was made"
    assert len(found) == await count(db, "SELECT COUNT(*) FROM hg_ledger_chain")

    await db.execute("UPDATE hg_ledger_chain SET key_id = ''")
    await rewrite(db, "tenant-a", LedgerChain())
    assert problems(await plane.ledger.verify()) == [
        f"the chain was made with no key and is being checked with key {LedgerChain(KEY).key_id}: "
        "check it with the key it was made with (HONEYGUIDE_LEDGER_KEY)"
    ]


async def test_a_chain_cut_short_shows_against_a_kept_head(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    middle = await plane.ledger.heads()
    await history(plane, scope, tag="-later", rating="warm", region="amer")
    kept = await plane.ledger.heads()
    await break_in(db)

    # Remove the last links, their stage entries, and move the head back to agree.
    cut = middle[0].seq
    await db.execute(
        "DELETE FROM hg_action_events WHERE id IN (SELECT event_id FROM hg_ledger_chain WHERE seq > :s)",
        {"s": cut},
    )
    await db.execute("DELETE FROM hg_ledger_chain WHERE seq > :s", {"s": cut})
    await db.execute(
        "UPDATE hg_ledger_heads SET seq = :s, chain_hash = :h", {"s": cut, "h": middle[0].chain_hash}
    )

    assert problems(await plane.ledger.verify()) == []
    assert problems(await plane.ledger.verify(heads=[*middle, *kept])) == [
        f"the chain ends at link {cut}, before the head kept at link {kept[0].seq}: links were cut off"
    ]


async def test_a_head_moved_back_or_removed_shows(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    [head] = await plane.ledger.heads()

    await db.execute("UPDATE hg_ledger_heads SET seq = 5")
    assert problems(await plane.ledger.verify()) == [
        "the head does not match link 5",
        f"the head is at link 5, behind link {head.seq}: it was moved back",
    ]

    await db.execute("DELETE FROM hg_ledger_heads")
    assert problems(await plane.ledger.verify()) == [
        "the chain has no head: its row in hg_ledger_heads was removed"
    ]


async def test_a_chain_that_is_gone_shows_against_a_kept_head(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    kept = await plane.ledger.heads()
    await break_in(db)

    await db.execute("DELETE FROM hg_ledger_chain")
    await db.execute("DELETE FROM hg_ledger_heads")

    assert await plane.ledger.verify() == []
    assert problems(await plane.ledger.verify(heads=kept)) == [
        f"the chain is gone: it has no links, and a head was kept at link {kept[0].seq}"
    ]


async def test_problems_beyond_the_limit_are_counted(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    await break_in(db)

    changed = await db.execute("UPDATE hg_action_events SET ts = ts + 1")

    [report] = await plane.ledger.verify(limit=2)
    assert (len(report.problems), report.more_problems, report.ok) == (2, changed - 2, False)


# -- keys ------------------------------------------------------------------------------------------


async def test_a_process_with_another_key_cannot_add_to_the_chain(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    links = await count(db, "SELECT COUNT(*) FROM hg_ledger_chain")
    mistaken = await make_plane(ledger_chain=LedgerChain(OTHER_KEY))

    with pytest.raises(
        ConfigurationError, match="give every process that writes actions the same HONEYGUIDE_LEDGER_KEY"
    ):
        await mistaken.propose(
            "lead.set_rating", {"lead_id": "L2", "rating": "hot"}, scope=scope, idempotency_key="other"
        )

    assert await count(db, "SELECT COUNT(*) FROM hg_ledger_chain") == links
    assert problems(await mistaken.ledger.verify()) == [
        f"the chain was made with key {LedgerChain(KEY).key_id} and is being checked with key "
        f"{LedgerChain(OTHER_KEY).key_id}: check it with the key it was made with (HONEYGUIDE_LEDGER_KEY)"
    ]
    assert "checked with no key" in problems(await Ledger(db).verify())[0]


def test_the_key_never_shows_and_a_short_one_is_refused() -> None:
    chain = LedgerChain(KEY)

    assert KEY not in repr(chain)
    assert chain.keyed and len(chain.key_id) == 16
    assert not LedgerChain().keyed and LedgerChain().key_id == ""
    with pytest.raises(ConfigurationError, match="at least 16 bytes"):
        LedgerChain("short")


def test_the_environment_turns_the_chain_on() -> None:
    assert LedgerChain.from_environment({}) is None
    keyed = LedgerChain.from_environment({"HONEYGUIDE_LEDGER_KEY": KEY})
    assert keyed is not None and keyed.key_id == LedgerChain(KEY).key_id
    plain = LedgerChain.from_environment({"HONEYGUIDE_LEDGER_CHAIN": "on"})
    assert plain is not None and not plain.keyed
    assert LedgerChain.from_environment({"HONEYGUIDE_LEDGER_CHAIN": "off"}) is None
    with pytest.raises(ConfigurationError, match="unset one of them"):
        LedgerChain.from_environment({"HONEYGUIDE_LEDGER_CHAIN": "off", "HONEYGUIDE_LEDGER_KEY": KEY})
    with pytest.raises(ConfigurationError, match="must be on or off"):
        LedgerChain.from_environment({"HONEYGUIDE_LEDGER_CHAIN": "yes"})


async def test_the_plane_takes_its_chain_from_the_environment(
    make_plane: PlaneFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HONEYGUIDE_LEDGER_KEY", KEY)

    plane = await make_plane()

    assert plane.ledger.chain is not None and plane.ledger.chain.key_id == LedgerChain(KEY).key_id


# -- pruning and starting late ----------------------------------------------------------------------


async def test_a_prune_is_told_apart_from_a_removal(
    make_plane: PlaneFactory, scope: Scope, db: Database, fake_clock: FakeClock
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    actions = await history(plane, scope)
    entries = await count(db, "SELECT COUNT(*) FROM hg_action_events")
    fake_clock.advance(30 * DAY)

    pruned = await plane.prune(7 * DAY)

    assert pruned.actions == len(actions)
    assert await count(db, "SELECT COUNT(*) FROM hg_action_events") == 0
    [report] = await plane.ledger.verify()
    assert report.ok, report.problems
    assert (report.pruned, report.events, report.links) == (entries, 0, entries + 2)
    [link] = await db.fetch_all("SELECT detail FROM hg_ledger_chain WHERE kind = 'prune'")
    assert from_json(link["detail"]) == {"actions": sorted(actions), "cutoff": fake_clock.now() - 7 * DAY}


async def test_a_prune_without_the_chain_is_refused(
    make_plane: PlaneFactory, scope: Scope, db: Database, fake_clock: FakeClock
) -> None:
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await history(plane, scope)
    fake_clock.advance(30 * DAY)
    unchained = Ledger(db, fake_clock)

    with pytest.raises(ConfigurationError, match="set HONEYGUIDE_LEDGER_KEY"):
        await unchained.prune(cutoff=fake_clock.now() - 7 * DAY)

    assert (await unchained.prune(cutoff=fake_clock.now() - 7 * DAY, dry_run=True)).actions == 3
    assert await count(db, "SELECT COUNT(*) FROM hg_actions") == 3
    assert all(report.ok for report in await plane.ledger.verify())


async def test_a_chain_turned_on_later_covers_what_comes_after(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    before = await make_plane()
    await history(before, scope)
    waiting = await before.propose(
        "lead.move_region", {"lead_id": "L2", "region": "apac"}, scope=scope, idempotency_key="later"
    )
    assert waiting.approval_id is not None
    old = await count(db, "SELECT COUNT(*) FROM hg_action_events")

    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    await plane.approvals.approve(waiting.approval_id, scope=approver())
    assert (await plane.resume(waiting.action_id)).status is ActionStatus.SUCCEEDED

    [report] = await plane.ledger.verify()
    assert report.ok, report.problems
    assert report.before_chain == old
    assert report.events == await count(db, "SELECT COUNT(*) FROM hg_action_events") - old


async def test_an_entry_written_while_the_chain_was_started_is_not_counted_as_older(
    make_plane: PlaneFactory, scope: Scope, db: Database
) -> None:
    """Two processes write the tenant's first entries together, and the one that is linked
    second has the lower id. It was reported as an entry that the chain does not cover."""
    plane = await make_plane(ledger_chain=LedgerChain(KEY))
    [action_id, *_] = await history(plane, scope)
    await db.execute(
        "INSERT INTO hg_action_events (id, action_id, ts, stage, data) VALUES (0, :a, 1.0, 'note', '{}')",
        {"a": action_id},
    )
    await plane.ledger._link(
        "tenant-a",
        kind="event",
        ts=1.0,
        entry_hash=event_digest(0, action_id, 1.0, "note", {}),
        event_id=0,
        action_id=action_id,
    )

    [report] = await plane.ledger.verify()

    assert report.ok, report.problems
    assert report.before_chain == 0
    assert report.events == await count(db, "SELECT COUNT(*) FROM hg_action_events")


# -- the canonical form ---------------------------------------------------------------------------


def test_numbers_hash_the_same_however_the_database_prints_them() -> None:
    assert chain_text(1e20) == chain_text(10**20) == "1E+20"
    assert chain_text(1.0) == chain_text(1) == "1"
    assert chain_text(-0.0) == chain_text(0) == "0"
    assert chain_text(1.5e20) == chain_text(150000000000000000000)
    assert chain_text(10**30 + 1) == "1000000000000000000000000000001"
    assert (
        chain_text({"b": [1.5, "x", None, True], "a": {"é": 0.1}})
        == '{"a":{"é":0.1},"b":[1.5,"x",null,true]}'
    )
    assert chain_text(1) != chain_text("1")
    assert chain_text(float("nan")) == "NaN"


def test_a_head_is_plain_data() -> None:
    head = ChainHead(tenant_id="acme", seq=3, chain_hash="ab", ts=1.0)

    assert ChainHead.model_validate(head.model_dump(mode="json")) == head
