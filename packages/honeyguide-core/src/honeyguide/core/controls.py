"""Kill switches.

A kill switch stops writes from leaving the system. It is stored in the database, so
engaging it takes effect on every worker at once, and it is checked immediately before
each write. Switches exist at several scopes::

    global
    tenant:<tenant_id>
    connector:<name>
    workflow:<name>
    action:<name>
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from .clock import Clock, SystemClock
from .db import Database, Migration, MigrationSet, expand_in

__all__ = ["CORE_MIGRATIONS", "GLOBAL", "ControlRecord", "ControlStore", "control_keys"]

GLOBAL = "global"

CORE_MIGRATIONS = MigrationSet(
    package="core",
    migrations=(
        Migration(
            version=1,
            name="controls",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_controls (
                    scope_key TEXT PRIMARY KEY,
                    engaged INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    set_by TEXT NOT NULL DEFAULT '',
                    set_at DOUBLE PRECISION NOT NULL
                )
                """,
            ),
        ),
        Migration(
            version=2,
            name="model_quality",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_quality_observations (
                    id {SERIAL},
                    tenant_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    model TEXT NOT NULL,
                    suite TEXT NOT NULL DEFAULT '',
                    passes INTEGER NOT NULL,
                    runs INTEGER NOT NULL,
                    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
                    recorded_at DOUBLE PRECISION NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_quality_lookup ON hg_quality_observations (task_type, model, recorded_at)",
            ),
        ),
    ),
)


class ControlRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_key: str
    engaged: bool
    reason: str = ""
    set_by: str = ""
    set_at: float = 0.0


def control_keys(
    *,
    tenant_id: str | None = None,
    connector: str | None = None,
    workflow: str | None = None,
    action: str | None = None,
) -> list[str]:
    """The kill-switch scopes that apply to one write, most general first."""
    keys = [GLOBAL]
    if tenant_id:
        keys.append(f"tenant:{tenant_id}")
    if connector:
        keys.append(f"connector:{connector}")
    if workflow:
        keys.append(f"workflow:{workflow}")
    if action:
        keys.append(f"action:{action}")
    return keys


class ControlStore:
    """Reads and sets kill switches."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    async def engage(self, scope_key: str = GLOBAL, *, reason: str = "", by: str = "") -> None:
        await self._set(scope_key, True, reason, by)

    async def release(self, scope_key: str = GLOBAL, *, reason: str = "", by: str = "") -> None:
        await self._set(scope_key, False, reason, by)

    async def _set(self, scope_key: str, engaged: bool, reason: str, by: str) -> None:
        await self._db.execute(
            """
            INSERT INTO hg_controls (scope_key, engaged, reason, set_by, set_at)
            VALUES (:scope_key, :engaged, :reason, :set_by, :set_at)
            ON CONFLICT (scope_key) DO UPDATE
            SET engaged = excluded.engaged, reason = excluded.reason,
                set_by = excluded.set_by, set_at = excluded.set_at
            """,
            {
                "scope_key": scope_key,
                "engaged": 1 if engaged else 0,
                "reason": reason,
                "set_by": by,
                "set_at": self._clock.now(),
            },
        )

    async def engaged(self, keys: Sequence[str]) -> list[ControlRecord]:
        """Return the engaged switches among ``keys``. An empty list means writes may proceed."""
        if not keys:
            return []
        clause, params = expand_in("k", list(keys))
        rows = await self._db.fetch_all(
            f"SELECT scope_key, engaged, reason, set_by, set_at FROM hg_controls "  # noqa: S608
            f"WHERE engaged = 1 AND scope_key IN ({clause}) ORDER BY scope_key",
            params,
        )
        return [self._record(row) for row in rows]

    async def list(self) -> list[ControlRecord]:
        rows = await self._db.fetch_all(
            "SELECT scope_key, engaged, reason, set_by, set_at FROM hg_controls ORDER BY scope_key"
        )
        return [self._record(row) for row in rows]

    @staticmethod
    def _record(row: dict[str, object]) -> ControlRecord:
        return ControlRecord(
            scope_key=str(row["scope_key"]),
            engaged=bool(row["engaged"]),
            reason=str(row["reason"] or ""),
            set_by=str(row["set_by"] or ""),
            set_at=float(row["set_at"]),  # type: ignore[arg-type]
        )
