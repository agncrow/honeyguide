"""Vector search on Postgres: pgvector, the Python fallback, and moving between them."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from honeyguide.context import HashingEmbedder, Memory, MemorySettings
from honeyguide.core import Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, SqliteDatabase
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.memory import ContextQuery
from honeyguide.core.testing import PG_DSN_ENV, open_test_database

needs_postgres = pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set")

ACME = Scope.system("acme")
DOCUMENTS = {
    "accounts": "Reassignment of accounts happens quarterly.",
    "routing": "Leads from EMEA with more than 500 employees go to the enterprise team.",
    "refunds": "Refunds are issued within 14 days of purchase.",
    "leave": "Parental leave is 20 weeks at full pay.",
    "travel": "Flights over six hours may be booked in premium economy.",
}
QUERIES = [
    "reassign account",
    "enterprise lead routing",
    "refund window",
    "parental leave weeks",
    "premium flights",
]


async def fill(memory: Memory) -> None:
    for title, text in DOCUMENTS.items():
        await memory.ingest(text, scope=ACME, trust="tenant_verified", title=title)


async def vector_ranking(memory: Memory, text: str) -> list[str]:
    bundle = await memory.assemble(ContextQuery(text=text, top_k=5), scope=ACME)
    ranked = sorted(
        (item for item in bundle.items if "vector" in item.metadata["memory"]["ranks"]),
        key=lambda item: item.metadata["memory"]["ranks"]["vector"],
    )
    return [item.title for item in ranked]


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    """These tests are about Postgres, so the database fixture has no SQLite variant here."""
    database, cleanup = await open_test_database("postgres")
    try:
        yield database
    finally:
        await cleanup()


async def test_sqlite_ranks_vectors_in_python() -> None:
    async with SqliteDatabase(":memory:") as sqlite:
        memory = Memory(sqlite)
        await memory.migrate()
        assert await memory.store.vector_backend() == "python"
        await fill(memory)
        assert (await vector_ranking(memory, "reassign account"))[0] == "accounts"
        with pytest.raises(ConfigurationError, match="needs Postgres with the pgvector extension"):
            await memory.create_vector_index()


@pytest.mark.postgres
@needs_postgres
async def test_postgres_uses_pgvector_when_the_extension_is_there(memory: Memory, db: Database) -> None:
    assert await memory.store.vector_backend() == "pgvector"
    assert (await memory.store.pgvector_version()) >= (0, 5, 0)
    await fill(memory)
    rows = await db.fetch_all(
        "SELECT embedding IS NOT NULL AS native, embedding_json IS NULL AS no_json, dims, embed_model, "
        "vector_dims(embedding) AS stored_dims FROM hg_memory_chunks"
    )
    assert len(rows) == 5
    assert all(row["native"] and row["no_json"] for row in rows)
    assert {(row["dims"], row["stored_dims"], row["embed_model"]) for row in rows} == {
        (512, 512, "hashing-512-v1")
    }
    bundle = await memory.assemble(ContextQuery(text="reassign account"), scope=ACME)
    assert bundle.diagnostics["backends"]["vector"] == "pgvector"
    assert bundle.items[0].title == "accounts"


@pytest.mark.postgres
@needs_postgres
async def test_pgvector_and_python_rank_alike(db: Database, fake_clock: FakeClock, memory: Memory) -> None:
    await fill(memory)
    native = {query: await vector_ranking(memory, query) for query in QUERIES}
    assert all(ranking for ranking in native.values())

    # The same documents again, stored and ranked without pgvector, for another tenant's worth of isolation.
    python = Memory(db, clock=fake_clock, settings=MemorySettings(vector_backend="python"))
    assert await python.store.vector_backend() == "python"
    await db.execute("DELETE FROM hg_memory_chunks")
    await db.execute("DELETE FROM hg_memory_items")
    await fill(python)
    assert (
        int(await db.fetch_val("SELECT COUNT(*) FROM hg_memory_chunks WHERE embedding_json IS NOT NULL")) == 5
    )
    assert int(await db.fetch_val("SELECT COUNT(*) FROM hg_memory_chunks WHERE embedding IS NOT NULL")) == 0
    for query in QUERIES:
        assert await vector_ranking(python, query) == native[query], query
    bundle = await python.assemble(ContextQuery(text="reassign account"), scope=ACME)
    assert bundle.diagnostics["backends"]["vector"] == "python"


@pytest.mark.postgres
@needs_postgres
async def test_moving_to_pgvector_needs_a_reindex(
    db: Database, fake_clock: FakeClock, memory: Memory
) -> None:
    python = Memory(db, clock=fake_clock, settings=MemorySettings(vector_backend="python"))
    await fill(python)
    assert await vector_ranking(memory, "reassign account") == []
    assert await memory.reindex(scope=ACME) == 5
    assert (await vector_ranking(memory, "reassign account"))[0] == "accounts"
    assert (
        int(await db.fetch_val("SELECT COUNT(*) FROM hg_memory_chunks WHERE embedding_json IS NOT NULL")) == 0
    )
    assert await memory.reindex(scope=ACME) == 0


@pytest.mark.postgres
@needs_postgres
async def test_vectors_of_two_sizes_can_share_the_table(
    db: Database, fake_clock: FakeClock, memory: Memory
) -> None:
    small = Memory(db, clock=fake_clock, embedder=HashingEmbedder(128))
    await small.ingest(
        "Reassignment of accounts happens quarterly.", scope=ACME, trust="tenant_verified", title="small"
    )
    await memory.ingest(
        "Reassignment of accounts happens yearly in APAC.", scope=ACME, trust="tenant_verified", title="large"
    )
    assert await vector_ranking(small, "reassign account") == ["small"]
    assert await vector_ranking(memory, "reassign account") == ["large"]


@pytest.mark.postgres
@needs_postgres
async def test_asking_for_pgvector_without_it_is_an_error(db: Database, fake_clock: FakeClock) -> None:
    memory = Memory(db, clock=fake_clock, settings=MemorySettings(vector_backend="python"))
    await memory.migrate()  # creates the tables without the vector column
    strict = Memory(db, clock=fake_clock, settings=MemorySettings(vector_backend="pgvector"))
    with pytest.raises(ConfigurationError, match="embedding column does not exist"):
        await strict.store.vector_backend()
    await strict.migrate()
    assert await strict.store.vector_backend() == "pgvector"


@pytest.mark.postgres
@needs_postgres
async def test_an_approximate_index_needs_a_recent_pgvector(db: Database, memory: Memory) -> None:
    version = await memory.store.pgvector_version()
    await fill(memory)
    if version < (0, 8, 0):
        with pytest.raises(ConfigurationError, match=r"needs pgvector 0\.8\.0 or later"):
            await memory.create_vector_index()
        return

    exact = {query: await vector_ranking(memory, query) for query in QUERIES}
    name = await memory.create_vector_index()
    assert name == "hg_memory_chunks_hnsw_512"
    assert await memory.create_vector_index() == name  # creating it again is harmless
    definition = await db.fetch_val("SELECT indexdef FROM pg_indexes WHERE indexname = :name", {"name": name})
    assert "hnsw" in definition and "vector_cosine_ops" in definition and "dims = 512" in definition

    # The planner can use the index for exactly the statement the store sends. On a table
    # this small it would rather read every row and sort, so both are discouraged here.
    query_vector = "[" + ",".join(["0.01"] * 512) + "]"
    async with db.transaction(tenant="acme"):
        await db.execute("SET LOCAL enable_seqscan = off")
        await db.execute("SET LOCAL enable_sort = off")
        await db.execute("SET LOCAL enable_bitmapscan = off")
        plan = await db.fetch_all(
            "EXPLAIN SELECT c.id FROM hg_memory_chunks c WHERE c.tenant_id = 'acme' AND c.embedding IS NOT NULL "
            "AND c.dims = 512 ORDER BY c.embedding::vector(512) <=> CAST(CAST(:v AS TEXT) AS vector(512)) LIMIT 5",
            {"v": query_vector},
        )
    assert any(name in str(row) for row in plan), plan

    for query in QUERIES:
        assert await vector_ranking(memory, query) == exact[query], query
    # Another tenant's vectors share the index and are still never returned.
    assert await vector_ranking(Memory(db, clock=memory.clock), "reassign account") != []
    other = await memory.assemble(ContextQuery(text="reassign account"), scope=Scope.system("globex"))
    assert other.items == []
