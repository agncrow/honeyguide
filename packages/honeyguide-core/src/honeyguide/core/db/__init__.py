"""Storage layer: Postgres in production, SQLite for local development and tests."""

from __future__ import annotations

import os

from ..errors import ConfigurationError
from .base import Database, Dialect, Params, Row, expand_in
from .migrations import Migration, MigrationSet, applied_versions, migrate
from .sqlite import SqliteDatabase

__all__ = [
    "DATABASE_URL_VARIABLE",
    "DEFAULT_DATABASE_URL",
    "Database",
    "Dialect",
    "Migration",
    "MigrationSet",
    "Params",
    "PostgresDatabase",
    "Row",
    "SqliteDatabase",
    "applied_versions",
    "connect",
    "default_database_url",
    "expand_in",
    "migrate",
]


def __getattr__(name: str) -> object:
    if name == "PostgresDatabase":
        from .postgres import PostgresDatabase

        return PostgresDatabase
    raise AttributeError(name)


DATABASE_URL_VARIABLE = "HONEYGUIDE_DATABASE_URL"
"""The environment variable that names the database when code and commands name none."""

DEFAULT_DATABASE_URL = "sqlite:///honeyguide.db"
"""The database used when none is named: the SQLite file ``honeyguide.db`` in the current folder."""


def default_database_url() -> str:
    """The database to use when none is named.

    That is ``HONEYGUIDE_DATABASE_URL`` when it is set, and otherwise the SQLite file
    ``honeyguide.db`` in the current folder.
    """
    return os.environ.get(DATABASE_URL_VARIABLE) or DEFAULT_DATABASE_URL


def connect(url: str, **options: object) -> Database:
    """Create a :class:`Database` from a URL.

    * ``postgresql://user:pass@host/db`` (or ``postgres://``): Postgres
    * ``sqlite:///path/to/file.db``: a SQLite file
    * ``sqlite://`` or ``sqlite:///:memory:``: an in-memory SQLite database

    The database is not opened; call ``await db.open()`` or use ``async with``.
    """
    if url.startswith(("postgresql://", "postgres://")):
        from .postgres import PostgresDatabase

        return PostgresDatabase(url, **options)  # type: ignore[arg-type]
    if url.startswith("sqlite:"):
        rest = url[len("sqlite:") :]
        if rest.startswith("///"):
            path = rest[3:]  # sqlite:///relative.db, sqlite:////absolute/path.db
        elif rest.startswith("//"):
            path = rest[2:]
        else:
            path = rest
        if path in ("", ":memory:"):
            return SqliteDatabase(":memory:")
        return SqliteDatabase(path, **options)  # type: ignore[arg-type]
    raise ConfigurationError(f"unsupported database URL {url!r}: use postgresql:// or sqlite://")
