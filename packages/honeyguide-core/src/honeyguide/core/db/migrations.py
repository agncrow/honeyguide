"""Schema migrations.

Each Honeyguide package owns a :class:`MigrationSet`: an ordered list of migrations for
its own tables. ``migrate`` applies whatever has not been applied yet and records it in
``hg_migrations``. Migrations are forward-only.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from .base import Database

__all__ = ["Migration", "MigrationSet", "applied_versions", "migrate"]


@dataclass(frozen=True)
class Migration:
    """One schema change. ``statements`` run on every dialect; the others only on their own."""

    version: int
    name: str
    statements: Sequence[str] = ()
    postgres: Sequence[str] = ()
    sqlite: Sequence[str] = ()


@dataclass(frozen=True)
class MigrationSet:
    package: str
    migrations: Sequence[Migration] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        versions = [m.version for m in self.migrations]
        if versions != sorted(set(versions)):
            raise ValueError(f"migrations for {self.package!r} must have unique, increasing versions")


_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS hg_migrations (
    package TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    applied_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (package, version)
)
"""


async def applied_versions(db: Database, package: str) -> set[int]:
    rows = await db.fetch_all(
        "SELECT version FROM hg_migrations WHERE package = :package", {"package": package}
    )
    return {int(row["version"]) for row in rows}


async def migrate(db: Database, *sets: MigrationSet) -> list[str]:
    """Apply pending migrations. Returns the names of the migrations that were applied.

    Concurrent callers are serialized, so several workers can start at once.
    """
    applied: list[str] = []
    async with db.transaction():
        await db.advisory_lock("honeyguide.migrations")
        await db.execute(_BOOTSTRAP)
        for migration_set in sets:
            done = await applied_versions(db, migration_set.package)
            for migration in migration_set.migrations:
                if migration.version in done:
                    continue
                dialect_statements = migration.postgres if db.dialect == "postgres" else migration.sqlite
                for statement in (*migration.statements, *dialect_statements):
                    await db.execute(statement)
                await db.execute(
                    "INSERT INTO hg_migrations (package, version, name, applied_at) "
                    "VALUES (:package, :version, :name, :applied_at)",
                    {
                        "package": migration_set.package,
                        "version": migration.version,
                        "name": migration.name,
                        "applied_at": time.time(),
                    },
                )
                applied.append(f"{migration_set.package}:{migration.version}:{migration.name}")
    return applied
