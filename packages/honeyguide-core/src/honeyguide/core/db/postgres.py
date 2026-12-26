"""Postgres backend, on asyncpg."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..errors import ConfigurationError
from .base import Database, Dialect, Params, Row, missing_table, to_positional

__all__ = ["PostgresDatabase"]


class PostgresDatabase(Database):
    """A Postgres database, accessed through an asyncpg connection pool.

    ``schema`` selects the schema for Honeyguide's tables (it is created by ``open`` if it
    does not exist). The ``public`` schema stays on the search path so the ``vector``
    extension is found.

    A statement outside a transaction runs on its own, without ``BEGIN`` and ``COMMIT``:
    Postgres makes a single statement atomic anyway, and it saves two round trips.
    Connections go back to the pool without a reset of their session, which saves one
    more. Honeyguide never changes session state: it scopes settings with
    ``set_config(..., true)`` and takes only transaction-level advisory locks. Pass
    ``reset_connections=True`` if your own statements on this database use ``SET``,
    ``LISTEN`` or session-level advisory locks.

    The server ends a session that sits in a transaction for ``idle_transaction_timeout``
    seconds without a statement. That is what a worker leaves behind when its machine or its
    network goes away in the middle of a write. Without the limit, Postgres holds the rows
    it had locked until it notices, two hours with the TCP settings Linux starts with, and
    no other worker can go on with those runs. ``None`` leaves the server's own setting.
    """

    dialect: Dialect = "postgres"

    def __init__(
        self,
        dsn: str,
        *,
        schema: str | None = None,
        min_size: int = 1,
        max_size: int = 10,
        command_timeout: float = 60.0,
        reset_connections: bool = False,
        idle_transaction_timeout: float | None = 300.0,
    ) -> None:
        super().__init__()
        if schema is not None and not schema.replace("_", "").isalnum():
            raise ConfigurationError(f"invalid schema name {schema!r}")
        if idle_transaction_timeout is not None and idle_transaction_timeout <= 0:
            raise ConfigurationError("idle_transaction_timeout must be more than 0 seconds, or None")
        self.dsn = dsn
        self.schema = schema
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
        self._reset_connections = reset_connections
        self._idle_transaction_timeout = idle_transaction_timeout
        self._pool: Any = None

    async def open(self) -> None:
        if self._pool is not None:
            return
        try:
            import asyncpg
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ConfigurationError(
                "the Postgres backend needs asyncpg: pip install 'honeyguide-core[postgres]'"
            ) from exc

        if self.schema is not None:
            conn = await asyncpg.connect(self.dsn)
            try:
                # Looked for first: IF NOT EXISTS asks for the right to create schemas even
                # when the schema exists, and a service usually runs without that right.
                if not await conn.fetchval("SELECT 1 FROM pg_namespace WHERE nspname = $1", self.schema):
                    # Two processes that start together may both find it missing.
                    with contextlib.suppress(asyncpg.DuplicateSchemaError, asyncpg.UniqueViolationError):
                        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            finally:
                await conn.close()

        server_settings: dict[str, str] = {}
        if "application_name" not in parse_qs(urlsplit(self.dsn).query):
            server_settings["application_name"] = "honeyguide"
        if self.schema is not None:
            # In quotes, as it was created: Postgres reads a bare name as lower case.
            server_settings["search_path"] = f'"{self.schema}",public'
        self._pool = await asyncpg.create_pool(
            self.dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            command_timeout=self._command_timeout,
            server_settings=server_settings,
            init=self._limit_transactions,
            # asyncpg still rolls back a transaction left open; this only skips RESET ALL,
            # UNLISTEN, CLOSE ALL and pg_advisory_unlock_all (see the class docstring).
            reset=self._reset_session if self._reset_connections else _keep_session,
        )

    async def _limit_transactions(self, conn: Any) -> None:
        # Not a start-up parameter like the settings above: PgBouncer refuses the ones it
        # does not know.
        if self._idle_transaction_timeout is not None:
            milliseconds = max(1, round(self._idle_transaction_timeout * 1000))
            await conn.execute(f"SET idle_in_transaction_session_timeout = {milliseconds}")

    async def _reset_session(self, conn: Any) -> None:
        await conn.execute(conn.get_reset_query())
        await self._limit_transactions(conn)

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()

    def _json_type(self) -> str:
        return "JSONB"

    def _serial_type(self) -> str:
        return "BIGSERIAL PRIMARY KEY"

    def _skip_locked(self) -> str:
        return "FOR UPDATE SKIP LOCKED"

    @asynccontextmanager
    async def _begin(self, tenant: str | None) -> AsyncIterator[Any]:
        if self._pool is None:
            raise RuntimeError("database is not open; call await db.open() first")
        async with self._pool.acquire() as conn, conn.transaction():
            if tenant is not None:
                await conn.execute("SELECT set_config('honeyguide.tenant_id', $1, true)", tenant)
            yield conn

    def _single(self) -> Any:
        if self._pool is None:
            raise RuntimeError("database is not open; call await db.open() first")
        return self._pool.acquire()

    async def _execute(self, conn: Any, sql: str, params: Params) -> int:
        query, values = to_positional(sql, params)
        try:
            status = await conn.execute(query, *values)
        except Exception as exc:
            problem = _missing_table(exc)
            if problem is None:
                raise
            raise problem from exc
        # asyncpg returns a command tag such as "UPDATE 3" or "INSERT 0 1".
        parts = str(status).split()
        if parts and parts[-1].isdigit():
            return int(parts[-1])
        return 0

    async def _fetch(self, conn: Any, sql: str, params: Params) -> list[Row]:
        query, values = to_positional(sql, params)
        try:
            rows = await conn.fetch(query, *values)
        except Exception as exc:
            problem = _missing_table(exc)
            if problem is None:
                raise
            raise problem from exc
        return [dict(row) for row in rows]

    async def fetch_many(self, sql: str, params: Sequence[Params]) -> list[Row]:
        if not params:
            return []
        rendered = self.render(sql)
        query = rendered
        args: list[list[Any]] = []
        for item in params:
            query, values = to_positional(rendered, item)
            args.append(values)
        state = self._tx.get()
        try:
            if state is not None and state.active:
                rows = await state.conn.fetchmany(query, args)
            else:
                # asyncpg sends every execution, then one Sync: one round trip and one commit.
                async with self._single() as conn:
                    rows = await conn.fetchmany(query, args)
        except Exception as exc:
            problem = _missing_table(exc)
            if problem is None:
                raise
            raise problem from exc
        return [dict(row) for row in rows]

    async def advisory_lock(self, key: str) -> None:
        """Take a transaction-scoped advisory lock derived from ``key``."""
        number = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
        await self.execute("SELECT pg_advisory_xact_lock(:n)", {"n": number})

    def is_outage(self, exc: BaseException) -> bool:
        sqlstate = getattr(exc, "sqlstate", None)
        if isinstance(sqlstate, str):
            return sqlstate[:2] in _OUTAGES
        if isinstance(exc, asyncpg_errors()) and not isinstance(exc, ValueError):
            return True  # the client's own errors, such as "connection is closed"
        return super().is_outage(exc)


async def _keep_session(connection: Any) -> None:
    """Hand a connection back to the pool as it is (see :class:`PostgresDatabase`)."""


def asyncpg_errors() -> tuple[type[Exception], ...]:
    """The errors that asyncpg raises on its side of the connection."""
    try:
        import asyncpg
    except ImportError:  # pragma: no cover - depends on the environment
        return ()
    return (asyncpg.InterfaceError, asyncpg.InternalClientError)


# SQLSTATE classes: connection exception, transaction rollback, insufficient resources,
# object not in the state it needs (a lock), operator intervention, system error.
_OUTAGES = frozenset({"08", "40", "53", "55", "57", "58"})

_UNDEFINED_TABLE = "42P01"


def _missing_table(exc: Exception) -> ConfigurationError | None:
    """The error to raise instead of ``exc`` when a Honeyguide table does not exist."""
    if getattr(exc, "sqlstate", None) != _UNDEFINED_TABLE:
        return None
    return missing_table(exc)
