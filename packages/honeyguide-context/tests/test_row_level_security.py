"""Tenant isolation in Postgres itself.

Every query in the memory package filters by tenant. Row-level security is the second
line: if a query ever forgot its filter, Postgres would still return only the rows of the
tenant the transaction was opened for. These tests bypass the package and ask the
database directly, connected as an ordinary role that owns the tables. A superuser is
exempt from row-level security, so the role must not be one.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import pytest

from honeyguide.context import Memory
from honeyguide.context.schema import TENANT_TABLES
from honeyguide.context.testing import memory_admin
from honeyguide.core import Principal, Scope
from honeyguide.core.db import Database
from honeyguide.core.db.postgres import PostgresDatabase
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.memory import ContextQuery, MemoryLayer
from honeyguide.core.testing import PG_DSN_ENV

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set"),
]

ACME = Scope.system("acme")
GLOBEX = Scope.system("globex")


@pytest.fixture
async def owner_db() -> AsyncIterator[Database]:
    """A database connection as a non-superuser role that owns its own schema."""
    dsn = os.environ[PG_DSN_ENV]
    token = uuid.uuid4().hex[:12]
    role, schema, password = f"hgtest_role_{token}", f"hgtest_rls_{token}", f"pw_{uuid.uuid4().hex}"
    admin = PostgresDatabase(dsn)
    await admin.open()
    await admin.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{password}'")
    await admin.execute(f'CREATE SCHEMA "{schema}" AUTHORIZATION {role}')
    await admin.execute(f'ALTER ROLE {role} SET search_path = "{schema}", public')
    parts = urlsplit(dsn)
    host = parts.hostname or "localhost"
    netloc = f"{role}:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    database = PostgresDatabase(urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment)))
    await database.open()
    try:
        yield database
    finally:
        await database.close()
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.execute(f"DROP ROLE IF EXISTS {role}")
        await admin.close()


@pytest.fixture
async def memory(owner_db: Database) -> Memory:
    store = Memory(owner_db)
    await store.migrate()
    await store.ingest(
        "Acme renewal is due in March.",
        scope=ACME,
        trust="tenant_verified",
        key="renewal",
        acl=["role:sales"],
    )
    await store.ingest("Acme notes.", scope=ACME, trust="tenant_verified")
    await store.ingest("Globex renewal is due in June.", scope=GLOBEX, trust="tenant_verified", key="renewal")
    await store.erase_subject("nobody", scope=memory_admin("globex"))
    return store


async def count(db: Database, table: str, where: str = "TRUE") -> int:
    return int(await db.fetch_val(f"SELECT COUNT(*) FROM {table} WHERE {where}"))


async def test_the_role_is_not_exempt_and_the_tables_are_forced(owner_db: Database, memory: Memory) -> None:
    role = await owner_db.fetch_one(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    assert role == {"rolsuper": False, "rolbypassrls": False}
    rows = await owner_db.fetch_all(
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner) = current_user AS mine "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relname LIKE 'hg_memory_%' AND c.relkind = 'r' ORDER BY c.relname"
    )
    assert [row["relname"] for row in rows] == sorted(TENANT_TABLES)
    # The role owns the tables. Without FORCE an owner would be exempt from the policies.
    assert all(row["relrowsecurity"] and row["relforcerowsecurity"] and row["mine"] for row in rows)


async def test_without_a_tenant_no_row_is_visible(owner_db: Database, memory: Memory) -> None:
    for table in TENANT_TABLES:
        assert await count(owner_db, table) == 0, table
    async with owner_db.transaction():
        assert await count(owner_db, "hg_memory_items") == 0


async def test_a_transaction_sees_only_its_own_tenant_even_without_a_filter(
    owner_db: Database, memory: Memory
) -> None:
    async with owner_db.transaction(tenant="acme"):
        assert await count(owner_db, "hg_memory_items") == 2
        assert await count(owner_db, "hg_memory_chunks") == 2
        assert await count(owner_db, "hg_memory_acl") == 1
        assert await count(owner_db, "hg_memory_events") == 2
        assert await count(owner_db, "hg_memory_erasures") == 0
        assert await count(owner_db, "hg_memory_items", "tenant_id = 'globex'") == 0
        contents = await owner_db.fetch_all("SELECT content FROM hg_memory_items ORDER BY content")
        assert [row["content"] for row in contents] == ["Acme notes.", "Acme renewal is due in March."]
    async with owner_db.transaction(tenant="globex"):
        assert await count(owner_db, "hg_memory_items") == 1
        assert await count(owner_db, "hg_memory_erasures") == 1
    async with owner_db.transaction(tenant="initech"):
        assert await count(owner_db, "hg_memory_items") == 0


async def test_the_tenant_setting_does_not_outlive_its_transaction(
    owner_db: Database, memory: Memory
) -> None:
    for _ in range(12):  # more often than the pool has connections
        async with owner_db.transaction(tenant="acme"):
            assert await count(owner_db, "hg_memory_items") == 2
        assert await count(owner_db, "hg_memory_items") == 0


async def test_writes_cannot_cross_into_another_tenant(owner_db: Database, memory: Memory) -> None:
    async with owner_db.transaction(tenant="acme"):
        assert await owner_db.execute("UPDATE hg_memory_items SET title = 'owned'") == 2
        assert (
            await owner_db.execute("UPDATE hg_memory_items SET title = 'owned' WHERE tenant_id = 'globex'")
            == 0
        )
        assert await owner_db.execute("DELETE FROM hg_memory_chunks WHERE tenant_id = 'globex'") == 0
    async with owner_db.transaction(tenant="globex"):
        assert await count(owner_db, "hg_memory_items", "title = 'owned'") == 0
        assert await count(owner_db, "hg_memory_chunks") == 1

    with pytest.raises(Exception, match="row-level security"):
        async with owner_db.transaction(tenant="acme"):
            await owner_db.execute(
                "INSERT INTO hg_memory_acl (item_id, tenant_id, identity) VALUES ('x', 'globex', 'role:any')"
            )
    with pytest.raises(Exception, match="row-level security"):
        async with owner_db.transaction(tenant="acme"):
            await owner_db.execute("UPDATE hg_memory_items SET tenant_id = 'globex'")
    with pytest.raises(Exception, match="row-level security"):
        await owner_db.execute(
            "INSERT INTO hg_memory_acl (item_id, tenant_id, identity) VALUES ('x', 'acme', 'role:any')"
        )


async def test_memory_works_normally_under_row_level_security(memory: Memory) -> None:
    sales = Scope(tenant_id="acme", principal=Principal(id="sam", roles=("sales",)))
    assert [
        item.content for item in (await memory.assemble(ContextQuery(text="renewal"), scope=sales)).items
    ] == ["Acme renewal is due in March."]
    assert (await memory.assemble(ContextQuery(text="renewal"), scope=ACME)).items == []
    assert [
        item.content for item in (await memory.assemble(ContextQuery(text="renewal"), scope=GLOBEX)).items
    ] == ["Globex renewal is due in June."]
    updated = await memory.ingest(
        "Acme renewal moved to April.", scope=ACME, trust="tenant_verified", key="renewal"
    )
    assert updated.version == 2
    assert await memory.invalidate(scope=ACME, key="renewal", layer=MemoryLayer.SEMANTIC) == 1
    assert await memory.purge_expired(scope=ACME) == 0
    assert await memory.reindex(scope=ACME) == 0


async def test_a_tenant_transaction_cannot_be_opened_inside_another_tenants(
    owner_db: Database, memory: Memory
) -> None:
    async with owner_db.transaction(tenant="acme"):
        with pytest.raises(ConfigurationError, match="cannot open a transaction for tenant 'globex'"):
            await memory.assemble(ContextQuery(text="renewal"), scope=GLOBEX)
