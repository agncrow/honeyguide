from __future__ import annotations

import asyncio

import pytest

from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.db import (
    Database,
    Migration,
    MigrationSet,
    applied_versions,
    connect,
    expand_in,
    migrate,
)
from honeyguide.core.db.base import to_positional
from honeyguide.core.errors import ConfigurationError

SCHEMA = MigrationSet(
    package="test",
    migrations=(
        Migration(
            version=1,
            name="items",
            statements=(
                """
                CREATE TABLE t_items (
                    id {SERIAL},
                    name TEXT NOT NULL UNIQUE,
                    data {JSON} NOT NULL,
                    score DOUBLE PRECISION NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0
                )
                """,
            ),
        ),
        Migration(version=2, name="extra", statements=("ALTER TABLE t_items ADD COLUMN note TEXT",)),
    ),
)


async def insert(db: Database, name: str, data: object | None = None, score: float = 0.0) -> None:
    await db.execute(
        "INSERT INTO t_items (name, data, score) VALUES (:name, :data, :score)",
        {"name": name, "data": to_json(data or {}), "score": score},
    )


async def test_migrate_is_idempotent(db: Database) -> None:
    first = await migrate(db, SCHEMA)
    assert first == ["test:1:items", "test:2:extra"]
    assert await migrate(db, SCHEMA) == []
    assert await applied_versions(db, "test") == {1, 2}


async def test_json_and_types_round_trip(db: Database) -> None:
    await migrate(db, SCHEMA)
    await insert(db, "a", {"k": [1, 2, {"z": None}], "text": "naïve ☃"}, score=1.5)
    row = await db.fetch_one(
        "SELECT name, data, score, done, note FROM t_items WHERE name = :name", {"name": "a"}
    )
    assert row is not None
    assert from_json(row["data"]) == {"k": [1, 2, {"z": None}], "text": "naïve ☃"}
    assert row["score"] == 1.5
    assert row["done"] == 0
    assert row["note"] is None
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 1
    assert await db.fetch_one("SELECT * FROM t_items WHERE name = :name", {"name": "zzz"}) is None


async def test_execute_returns_rowcount_and_returning_works(db: Database) -> None:
    await migrate(db, SCHEMA)
    for name in ("a", "b", "c"):
        await insert(db, name)
    assert await db.execute("UPDATE t_items SET done = 1 WHERE name <> :name", {"name": "a"}) == 2
    rows = await db.fetch_all("UPDATE t_items SET score = score + 1 WHERE done = 1 RETURNING name")
    assert sorted(r["name"] for r in rows) == ["b", "c"]
    assert await db.execute("DELETE FROM t_items WHERE name = :name", {"name": "nope"}) == 0


async def test_transaction_commits_and_rolls_back(db: Database) -> None:
    await migrate(db, SCHEMA)
    async with db.transaction():
        assert db.in_transaction()
        await insert(db, "kept")
    assert not db.in_transaction()

    with pytest.raises(RuntimeError, match="boom"):
        async with db.transaction():
            await insert(db, "lost")
            raise RuntimeError("boom")
    names = [r["name"] for r in await db.fetch_all("SELECT name FROM t_items ORDER BY name")]
    assert names == ["kept"]


async def test_nested_transactions_join_the_outer_one(db: Database) -> None:
    await migrate(db, SCHEMA)

    async def inner() -> None:
        async with db.transaction():
            await insert(db, "inner")

    with pytest.raises(RuntimeError):
        async with db.transaction():
            await insert(db, "outer")
            await inner()
            raise RuntimeError("roll everything back")
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 0


async def test_unique_violation_rolls_back_cleanly(db: Database) -> None:
    await migrate(db, SCHEMA)
    await insert(db, "a")
    with pytest.raises(Exception):  # noqa: B017 - driver-specific integrity error
        async with db.transaction():
            await insert(db, "b")
            await insert(db, "a")
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 1
    # the database is still usable afterwards
    await insert(db, "c")
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 2


async def test_fetch_many_runs_once_per_parameter_set_all_or_nothing(db: Database) -> None:
    await migrate(db, SCHEMA)
    insert_sql = "INSERT INTO t_items (name, data) VALUES (:name, :data) RETURNING name"
    rows = await db.fetch_many(insert_sql, [{"name": name, "data": to_json({})} for name in ("a", "b", "c")])
    assert [row["name"] for row in rows] == ["a", "b", "c"]
    assert await db.fetch_many(insert_sql, []) == []

    with pytest.raises(Exception):  # noqa: B017 - driver-specific integrity error
        await db.fetch_many(
            insert_sql, [{"name": "d", "data": to_json({})}, {"name": "a", "data": to_json({})}]
        )
    names = [r["name"] for r in await db.fetch_all("SELECT name FROM t_items ORDER BY name")]
    assert names == ["a", "b", "c"]  # "d" went back with the duplicate "a"

    with pytest.raises(RuntimeError, match="roll back"):
        async with db.transaction():
            await db.fetch_many(insert_sql, [{"name": "e", "data": to_json({})}])
            raise RuntimeError("roll back")
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 3


async def test_on_conflict_upsert(db: Database) -> None:
    await migrate(db, SCHEMA)
    sql = """
        INSERT INTO t_items (name, data, score) VALUES (:name, :data, :score)
        ON CONFLICT (name) DO UPDATE SET score = excluded.score
    """
    await db.execute(sql, {"name": "a", "data": "{}", "score": 1.0})
    await db.execute(sql, {"name": "a", "data": "{}", "score": 2.0})
    assert await db.fetch_val("SELECT score FROM t_items WHERE name = :name", {"name": "a"}) == 2.0
    inserted = await db.execute(
        "INSERT INTO t_items (name, data) VALUES (:name, :data) ON CONFLICT (name) DO NOTHING",
        {"name": "a", "data": "{}"},
    )
    assert inserted == 0


async def test_expand_in(db: Database) -> None:
    await migrate(db, SCHEMA)
    for name in ("a", "b", "c"):
        await insert(db, name)
    clause, params = expand_in("n", ["a", "c"])
    rows = await db.fetch_all(f"SELECT name FROM t_items WHERE name IN ({clause}) ORDER BY name", params)
    assert [r["name"] for r in rows] == ["a", "c"]
    clause, params = expand_in("n", [])
    assert await db.fetch_all(f"SELECT name FROM t_items WHERE name IN ({clause})", params) == []


async def test_concurrent_tasks_do_not_share_a_transaction(db: Database) -> None:
    await migrate(db, SCHEMA)

    async def worker(name: str) -> None:
        async with db.transaction():
            await insert(db, name)
            await asyncio.sleep(0)

    await asyncio.gather(*(worker(f"w{i}") for i in range(8)))
    assert await db.fetch_val("SELECT COUNT(*) FROM t_items") == 8


async def test_tenant_transactions_cannot_be_mixed(db: Database) -> None:
    async with db.transaction(tenant="a"):
        with pytest.raises(ConfigurationError, match="tenant"):
            async with db.transaction(tenant="b"):
                pass
        async with db.transaction(tenant="a"):
            pass
        async with db.transaction():
            pass


def test_to_positional_reuses_parameters_and_ignores_casts() -> None:
    sql, values = to_positional("SELECT :a::text, :b, :a WHERE x = :b AND t = '12:30'", {"a": 1, "b": 2})
    assert sql == "SELECT $1::text, $2, $1 WHERE x = $2 AND t = '12:30'"
    assert values == [1, 2]
    with pytest.raises(ConfigurationError, match="missing SQL parameter"):
        to_positional("SELECT :missing", {})


def test_connect_urls() -> None:
    assert connect("sqlite://").dialect == "sqlite"
    assert connect("sqlite:///:memory:").path == ":memory:"  # type: ignore[attr-defined]
    assert connect("sqlite:///local.db").path == "local.db"  # type: ignore[attr-defined]
    assert connect("sqlite:////tmp/abs.db").path == "/tmp/abs.db"  # type: ignore[attr-defined]
    assert connect("postgresql://u:p@localhost/db").dialect == "postgres"
    with pytest.raises(ConfigurationError):
        connect("mysql://nope")


@pytest.mark.postgres
@pytest.mark.parametrize("reset", [False, True], ids=["kept", "reset"])
async def test_a_postgres_connection_keeps_its_session_unless_reset_is_asked(reset: bool) -> None:
    """Connections go back to the pool as they are, which saves a round trip per statement.
    Session state set by a statement therefore stays, unless ``reset_connections`` is on."""
    import os

    from honeyguide.core.db.postgres import PostgresDatabase
    from honeyguide.core.testing import PG_DSN_ENV

    dsn = os.environ.get(PG_DSN_ENV)
    if not dsn:
        pytest.skip(f"{PG_DSN_ENV} is not set")
    db = PostgresDatabase(dsn, min_size=1, max_size=1, reset_connections=reset)
    await db.open()
    try:
        await db.execute("SET application_name = 'honeyguide-session-test'")
        name = await db.fetch_val("SELECT current_setting('application_name')")
    finally:
        await db.close()
    assert (name == "honeyguide-session-test") is not reset
