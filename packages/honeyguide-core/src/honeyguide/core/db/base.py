"""A small storage layer over Postgres and SQLite.

Postgres is the only dependency Honeyguide requires in production. It holds the journal,
the action ledger, memory and the work queue. SQLite runs the same SQL for local
development and tests, so trying the framework needs no services at all.

SQL is written once with ``:name`` parameters and a few dialect tokens:

* ``{JSON}``: ``JSONB`` on Postgres, ``TEXT`` on SQLite. JSON values are always passed and
  returned as text; use :func:`honeyguide.core.canonical.to_json` and ``from_json``.
* ``{SERIAL}``: an auto-incrementing integer primary key.
* ``{SKIP_LOCKED}``: ``FOR UPDATE SKIP LOCKED`` on Postgres, nothing on SQLite (which has
  a single writer).

Timestamps are stored as ``DOUBLE PRECISION`` seconds since the epoch and booleans as
``INTEGER`` 0/1, so both dialects behave identically.

Transactions are ambient: inside ``async with db.transaction():`` every statement issued
through the same :class:`Database`, in the same task, joins that transaction. This is
what lets the journal and the action ledger commit together.
"""

from __future__ import annotations

import functools
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, Literal

from ..canonical import clean_text
from ..errors import ConfigurationError

__all__ = ["Database", "Dialect", "Params", "Row", "expand_in", "missing_table", "storable"]

Row = dict[str, Any]
Params = Mapping[str, Any] | None
Dialect = Literal["postgres", "sqlite"]

_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
# How SQLite and Postgres report a table that does not exist. Every Honeyguide table starts with hg_.
_MISSING_TABLE = re.compile(r'(?:no such table: (?:\w+\.)?|relation "(?:\w+\.)?)(hg_\w+)')


def missing_table(exc: BaseException) -> ConfigurationError | None:
    """The error to raise instead of ``exc`` when a statement failed because a Honeyguide table is missing.

    That happens when the database was never migrated, and the driver's own message
    ("no such table", "relation does not exist") does not say what to do about it.
    Returns ``None`` for any other error.
    """
    match = _MISSING_TABLE.search(str(exc))
    if match is None:
        return None
    return ConfigurationError(
        f"the table {match.group(1)} does not exist: this database has not been set up for Honeyguide. "
        "Run `honeyguide db migrate`, or call `await runtime.migrate()` (and `migrate()` of the "
        "action plane or memory that uses the database)"
    )


def expand_in(name: str, values: Sequence[Any]) -> tuple[str, dict[str, Any]]:
    """Build a placeholder list for ``IN (...)``.

    Returns the SQL fragment and the parameters to merge::

        clause, params = expand_in("id", ids)
        await db.fetch_all(f"SELECT * FROM t WHERE id IN ({clause})", params)

    An empty sequence produces a clause that matches nothing.
    """
    if not values:
        return "NULL", {}
    params = {f"{name}_{index}": value for index, value in enumerate(values)}
    return ", ".join(f":{key}" for key in params), params


def storable(value: Any) -> Any:
    """A SQL parameter that both databases can hold.

    A character that Postgres refuses is replaced in text (see
    :func:`~honeyguide.core.canonical.clean_text`), so that text from outside cannot make a
    statement fail, and both databases hold the same.
    """
    if type(value) is str:
        return value if value.isascii() and "\x00" not in value else clean_text(value)
    if type(value) is list:
        return [storable(item) for item in value]
    return value


class _TxState:
    __slots__ = ("active", "conn", "tenant")

    def __init__(self, conn: Any, tenant: str | None) -> None:
        self.conn = conn
        self.tenant = tenant
        self.active = True


class Database(ABC):
    """A connection (or pool) to one database, with ambient transactions."""

    dialect: Dialect

    def __init__(self) -> None:
        self._tx: ContextVar[_TxState | None] = ContextVar(f"honeyguide_tx_{id(self)}", default=None)

    # -- lifecycle --------------------------------------------------------------------

    @abstractmethod
    async def open(self) -> None:
        """Open the connection or pool. Safe to call more than once."""

    @abstractmethod
    async def close(self) -> None:
        """Close the connection or pool."""

    async def __aenter__(self) -> Database:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # -- dialect ----------------------------------------------------------------------

    def render(self, sql: str) -> str:
        """Replace dialect tokens in ``sql``."""
        if "{" not in sql:
            return sql
        return (
            sql.replace("{JSON}", self._json_type())
            .replace("{SERIAL}", self._serial_type())
            .replace("{SKIP_LOCKED}", self._skip_locked())
        )

    @abstractmethod
    def _json_type(self) -> str: ...

    @abstractmethod
    def _serial_type(self) -> str: ...

    @abstractmethod
    def _skip_locked(self) -> str: ...

    # -- transactions -----------------------------------------------------------------

    def in_transaction(self) -> bool:
        state = self._tx.get()
        return state is not None and state.active

    @asynccontextmanager
    async def transaction(self, *, tenant: str | None = None) -> AsyncIterator[None]:
        """Run the enclosed statements in one transaction.

        Nested calls join the outer transaction. ``tenant`` scopes the transaction to one
        tenant: on Postgres it sets ``honeyguide.tenant_id`` for the row-level security
        policies. A tenant-scoped transaction cannot be nested inside a transaction for a
        different tenant.
        """
        current = self._tx.get()
        if current is not None and current.active:
            if tenant is not None and current.tenant != tenant:
                raise ConfigurationError(
                    f"cannot open a transaction for tenant {tenant!r} inside a transaction for {current.tenant!r}"
                )
            yield
            return
        async with self._begin(tenant) as conn:
            state = _TxState(conn, tenant)
            token = self._tx.set(state)
            try:
                yield
            finally:
                state.active = False
                self._tx.reset(token)

    @abstractmethod
    def _begin(self, tenant: str | None) -> Any:
        """Async context manager that yields a connection inside a new transaction."""

    def _single(self) -> Any:
        """Async context manager that yields a connection for one statement outside a transaction.

        A single statement is atomic on its own, so a backend may run it without ``BEGIN``
        and ``COMMIT``. The default opens a transaction.
        """
        return self._begin(None)

    # -- statements -------------------------------------------------------------------

    async def execute(self, sql: str, params: Params = None) -> int:
        """Run a statement and return the number of affected rows."""
        state = self._tx.get()
        if state is not None and state.active:
            return await self._execute(state.conn, self.render(sql), params)
        async with self._single() as conn:
            return await self._execute(conn, self.render(sql), params)

    async def fetch_all(self, sql: str, params: Params = None) -> list[Row]:
        state = self._tx.get()
        if state is not None and state.active:
            return await self._fetch(state.conn, self.render(sql), params)
        async with self._single() as conn:
            return await self._fetch(conn, self.render(sql), params)

    async def fetch_one(self, sql: str, params: Params = None) -> Row | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def fetch_val(self, sql: str, params: Params = None) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None:
            return None
        return next(iter(row.values()))

    async def fetch_many(self, sql: str, params: Sequence[Params]) -> list[Row]:
        """Run ``sql`` once for each set of parameters, all or nothing, and return the rows in order.

        Outside a transaction the executions commit together. Postgres sends them all in
        one round trip. To match rows to parameter sets, give a statement that returns
        exactly one row each time.
        """
        if not params:
            return []
        async with self.transaction():
            rows: list[Row] = []
            for item in params:
                rows.extend(await self.fetch_all(sql, item))
            return rows

    async def execute_script(self, statements: Sequence[str]) -> None:
        """Run several statements in one transaction."""
        async with self.transaction():
            for statement in statements:
                await self.execute(statement)

    @abstractmethod
    async def _execute(self, conn: Any, sql: str, params: Params) -> int: ...

    @abstractmethod
    async def _fetch(self, conn: Any, sql: str, params: Params) -> list[Row]: ...

    async def has_table(self, name: str) -> bool:
        """Whether a table called ``name`` exists where the statements of this database look for it.

        It is looked up in the catalog, so a statement that failed for another reason, such as
        a lost connection, is never taken for a missing table.
        """
        if self.dialect == "postgres":
            sql = "SELECT to_regclass(quote_ident(:name)) IS NOT NULL"
        else:
            sql = "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = :name"
        return bool(await self.fetch_val(sql, {"name": name}))

    @abstractmethod
    async def advisory_lock(self, key: str) -> None:
        """Take a lock that is released when the current transaction ends. No-op where not needed."""

    def is_outage(self, exc: BaseException) -> bool:
        """Whether a statement failed because of the database, not because of what it said.

        A lost connection, for example, or a server that restarts, or a disk that is full.
        The same statement may work a moment later.
        """
        return isinstance(exc, OSError)


def to_positional(sql: str, params: Params) -> tuple[str, list[Any]]:
    """Convert ``:name`` parameters to ``$1, $2, ...`` for drivers that need positional arguments."""
    query, names = _positional_plan(sql)
    source = params or {}
    values: list[Any] = []
    for name in names:
        if name not in source:
            raise ConfigurationError(f"missing SQL parameter :{name}")
        values.append(storable(source[name]))
    return query, values


@functools.lru_cache(maxsize=4096)
def _positional_plan(sql: str) -> tuple[str, tuple[str, ...]]:
    """The positional form of ``sql`` and the parameter name behind each ``$n``, in order.

    The same statements run again and again, so the parsing is done once per text.
    """
    names: list[str] = []
    index: dict[str, int] = {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in index:
            names.append(name)
            index[name] = len(names)
        return f"${index[name]}"

    return _PARAM.sub(replace, sql), tuple(names)
