"""SQLite backend: local development and tests, no services required."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from .base import Database, Dialect, Params, Row, missing_table, storable

__all__ = ["SqliteDatabase"]


class SqliteDatabase(Database):
    """A SQLite database, in memory (the default) or in a file.

    A file database can be shared by several processes, which is how the crash tests run
    a worker, kill it, and resume in another process. Writes are serialized with
    ``BEGIN IMMEDIATE``.
    """

    dialect: Dialect = "sqlite"

    def __init__(self, path: str = ":memory:", *, busy_timeout: float = 30.0) -> None:
        super().__init__()
        self.path = path
        self._busy_timeout = busy_timeout
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        if self._conn is not None:
            return
        conn = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False, timeout=self._busy_timeout
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        conn.create_function("hg_hash", 1, lambda text: hashlib.sha256(str(text).encode()).hexdigest())
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _json_type(self) -> str:
        return "TEXT"

    def _serial_type(self) -> str:
        return "INTEGER PRIMARY KEY AUTOINCREMENT"

    def _skip_locked(self) -> str:
        return ""

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database is not open; call await db.open() first")
        return self._conn

    @asynccontextmanager
    async def _begin(self, tenant: str | None) -> AsyncIterator[sqlite3.Connection]:
        conn = self._connection()
        async with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # Also when the commit failed, or the transaction would stay open and every
                # later one would be refused. SQLite has ended it itself after some errors.
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    async def _execute(self, conn: Any, sql: str, params: Params) -> int:
        cursor = _run(conn, sql, params)
        try:
            if cursor.description is not None:
                # A statement with RETURNING: consume it so the change is applied.
                return len(cursor.fetchall())
            return int(cursor.rowcount)
        finally:
            cursor.close()

    async def _fetch(self, conn: Any, sql: str, params: Params) -> list[Row]:
        cursor = _run(conn, sql, params)
        try:
            if cursor.description is None:
                return []
            return [dict(row) for row in cursor.fetchall()]
        finally:
            cursor.close()

    async def advisory_lock(self, key: str) -> None:
        # BEGIN IMMEDIATE already serializes writers.
        return None

    def is_outage(self, exc: BaseException) -> bool:
        if isinstance(exc, sqlite3.OperationalError):
            return str(getattr(exc, "sqlite_errorname", "")).startswith(_OUTAGES)
        return super().is_outage(exc)


# Another process holds the lock, or the file cannot be read, written or grown.
_OUTAGES = ("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_IOERR", "SQLITE_FULL", "SQLITE_CANTOPEN")


def _run(conn: sqlite3.Connection, sql: str, params: Params) -> sqlite3.Cursor:
    try:
        return conn.execute(sql, {name: storable(value) for name, value in (params or {}).items()})
    except sqlite3.OperationalError as exc:
        problem = missing_table(exc)
        if problem is None:
            raise
        raise problem from exc
