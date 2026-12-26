from __future__ import annotations

import asyncio
import os
import sqlite3
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.db import (
    Database,
    Migration,
    MigrationSet,
    PostgresDatabase,
    SqliteDatabase,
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


@pytest.mark.parametrize("text", ["nul \x00 byte", "half an emoji \ud83d"], ids=["nul", "surrogate"])
async def test_text_a_database_cannot_hold_does_not_fail_the_statement(db: Database, text: str) -> None:
    await migrate(db, SCHEMA)
    await insert(db, text, {"text": text, text: 1})

    stored = text[:-1] + "\ufffd" if text.endswith("\ud83d") else "nul \ufffd byte"
    row = await db.fetch_one("SELECT name, data FROM t_items WHERE name = :name", {"name": text})

    assert row is not None  # the text finds its row again
    assert row["name"] == stored
    assert from_json(row["data"]) == {"text": stored, stored: 1}
    rows = await db.fetch_many(
        "INSERT INTO t_items (name, data) VALUES (:name, :data) RETURNING name",
        [{"name": f"{index} {text}", "data": "{}"} for index in range(2)],
    )
    assert [row["name"] for row in rows] == [f"0 {stored}", f"1 {stored}"]


async def test_has_table_looks_in_the_catalog(db: Database) -> None:
    assert not await db.has_table("t_items")
    await migrate(db, SCHEMA)
    assert await db.has_table("t_items")
    assert not await db.has_table("t_Items; --")
    async with db.transaction():
        assert await db.has_table("t_items")
        assert not await db.has_table("t_nothing")
        assert await db.fetch_val("SELECT 1") == 1, "a table that is missing does not spoil the transaction"


async def test_a_commit_that_fails_does_not_leave_the_transaction_open() -> None:
    class Refusing:
        """A connection that cannot commit once, as when the disk is full."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner
            self.failures = 1

        def execute(self, sql: str, *args: Any) -> Any:
            if sql == "COMMIT" and self.failures:
                self.failures -= 1
                raise sqlite3.OperationalError("database or disk is full")
            return self.inner.execute(sql, *args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    db = SqliteDatabase()
    await db.open()
    try:
        await migrate(db, SCHEMA)
        db._conn = Refusing(db._conn)  # type: ignore[assignment]
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            await insert(db, "lost")
        await insert(db, "kept")
        assert [row["name"] for row in await db.fetch_all("SELECT name FROM t_items")] == ["kept"]
    finally:
        await db.close()


@pytest.fixture
async def pg_schema() -> AsyncIterator[tuple[str, str]]:
    """A Postgres address and a schema name with capital letters, dropped at the end."""
    dsn = os.environ.get("HONEYGUIDE_TEST_PG_DSN")
    if not dsn:
        pytest.skip("HONEYGUIDE_TEST_PG_DSN is not set")
    schema = f"HgTest_{uuid.uuid4().hex[:12]}"
    yield dsn, schema
    async with PostgresDatabase(dsn) as db:
        await db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


async def test_tables_land_in_a_schema_with_capital_letters(pg_schema: tuple[str, str]) -> None:
    dsn, schema = pg_schema
    async with PostgresDatabase(dsn, schema=schema) as db:
        await migrate(db, SCHEMA)
        rows = await db.fetch_all(
            "SELECT tablename FROM pg_tables WHERE schemaname = :schema", {"schema": schema}
        )
        assert "t_items" in {row["tablename"] for row in rows}


async def test_a_silent_client_does_not_keep_the_rows_it_locked(pg_schema: tuple[str, str]) -> None:
    """A worker whose machine is gone leaves such a session behind. Nobody else could take
    the run it had locked until Postgres noticed, hours later."""
    dsn, schema = pg_schema
    async with PostgresDatabase(dsn, schema=schema, idle_transaction_timeout=0.2) as silent:
        await migrate(silent, SCHEMA)
        await insert(silent, "a")
        async with PostgresDatabase(dsn, schema=schema) as other:
            locked = asyncio.Event()

            async def lock_and_say_nothing() -> None:
                async with silent.transaction():
                    await silent.execute("UPDATE t_items SET score = 1 WHERE name = 'a'")
                    locked.set()
                    await asyncio.sleep(30)

            task = asyncio.create_task(lock_and_say_nothing())
            await asyncio.wait_for(locked.wait(), timeout=5)
            try:
                changed = other.execute("UPDATE t_items SET score = 2 WHERE name = 'a'")
                assert await asyncio.wait_for(changed, timeout=5) == 1
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            # The connection that was ended is replaced by another.
            assert await silent.fetch_val("SELECT score FROM t_items WHERE name = 'a'") == 2


@pytest.mark.parametrize("reset", [False, True], ids=["kept", "reset"])
async def test_every_connection_limits_how_long_a_transaction_may_be_idle(
    pg_schema: tuple[str, str], reset: bool
) -> None:
    dsn, _schema = pg_schema
    async with PostgresDatabase(dsn, max_size=1, reset_connections=reset) as db:
        for _ in range(2):  # also after the connection has been given back to the pool
            assert await db.fetch_val("SHOW idle_in_transaction_session_timeout") == "5min"
    async with PostgresDatabase(dsn, max_size=1, idle_transaction_timeout=None) as db:
        default = await db.fetch_val(
            "SELECT reset_val FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout'"
        )
        setting = "SELECT setting FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout'"
        assert await db.fetch_val(setting) == default
    with pytest.raises(ConfigurationError, match="idle_transaction_timeout"):
        PostgresDatabase(dsn, idle_transaction_timeout=0)


async def test_the_address_can_name_the_application(pg_schema: tuple[str, str]) -> None:
    """So that ``pg_stat_activity`` tells the connections of two services apart."""
    dsn, _schema = pg_schema
    named = f"{dsn}{'&' if urlsplit(dsn).query else '?'}application_name=billing"
    for address, name in ((dsn, "honeyguide"), (named, "billing")):
        async with PostgresDatabase(address, max_size=1) as db:
            assert await db.fetch_val("SHOW application_name") == name


async def test_processes_that_start_together_can_all_create_the_schema(pg_schema: tuple[str, str]) -> None:
    dsn, schema = pg_schema
    databases = [PostgresDatabase(dsn, schema=schema, max_size=1) for _ in range(8)]
    try:
        await asyncio.gather(*(db.open() for db in databases))
    finally:
        await asyncio.gather(*(db.close() for db in databases))


async def test_a_role_that_cannot_create_schemas_can_open_one_that_exists(
    pg_schema: tuple[str, str],
) -> None:
    dsn, schema = pg_schema
    role = f"hgtest_{uuid.uuid4().hex[:12]}"
    async with PostgresDatabase(dsn, schema=schema) as owner:
        if not await owner.fetch_val(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
        ):
            pytest.skip("this test creates a role, which the test user may not do")
        await owner.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'hgtest'")
        try:
            await owner.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}')
            parts = urlsplit(dsn)
            address = f"{parts.hostname}:{parts.port or 5432}"
            limited = urlunsplit(parts._replace(netloc=f"{role}:hgtest@{address}"))
            async with PostgresDatabase(limited, schema=schema) as db:
                assert await db.fetch_val("SELECT current_schema()") == schema
        finally:
            await owner.execute(f'REVOKE ALL ON SCHEMA "{schema}" FROM {role}')
            await owner.execute(f"DROP ROLE {role}")
