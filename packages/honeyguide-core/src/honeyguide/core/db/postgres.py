"""Postgres backend, on asyncpg."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from ..errors import ConfigurationError
from .base import Database, Dialect, Params, Row, missing_table, to_positional

__all__ = ["PostgresDatabase"]


class PostgresDatabase(Database):
    """A Postgres database, accessed through an asyncpg connection pool.

    ``schema`` selects the schema for Honeyguide's tables (it is created by ``open`` if it
    does not exist). The ``public`` schema stays on the search path so the ``vector``
    extension is found.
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
    ) -> None:
        super().__init__()
        if schema is not None and not schema.replace("_", "").isalnum():
            raise ConfigurationError(f"invalid schema name {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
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
                await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            finally:
                await conn.close()

        server_settings = {"application_name": "honeyguide"}
        if self.schema is not None:
            server_settings["search_path"] = f"{self.schema},public"
        self._pool = await asyncpg.create_pool(
            self.dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            command_timeout=self._command_timeout,
            server_settings=server_settings,
        )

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

    async def advisory_lock(self, key: str) -> None:
        """Take a transaction-scoped advisory lock derived from ``key``."""
        number = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
        await self.execute("SELECT pg_advisory_xact_lock(:n)", {"n": number})


_UNDEFINED_TABLE = "42P01"


def _missing_table(exc: Exception) -> ConfigurationError | None:
    """The error to raise instead of ``exc`` when a Honeyguide table does not exist."""
    if getattr(exc, "sqlstate", None) != _UNDEFINED_TABLE:
        return None
    return missing_table(exc)
