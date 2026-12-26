"""Spending records, and the ledgers that keep them.

The router writes every paid call to a :class:`SpendLedger` and reads the ledger before a
call to see how much of a tenant's or a workflow's budget is left. With several workers,
use :class:`DbSpendLedger` so they all see the same numbers.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from honeyguide.core.db import Database

__all__ = ["DbSpendLedger", "InMemorySpendLedger", "Spend", "SpendLedger"]


class Spend(BaseModel):
    """What was spent in a period."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cost_usd: float = 0.0
    tokens: int = 0
    calls: int = 0


@runtime_checkable
class SpendLedger(Protocol):
    """Where the router records what model calls cost."""

    async def record(
        self, *, tenant_id: str, workflow: str, model: str, cost_usd: float, tokens: int, at: float
    ) -> None:
        """Add one call. ``workflow`` is empty for a call made outside a workflow."""
        ...

    async def spent(self, *, tenant_id: str, since: float, workflow: str | None = None) -> Spend:
        """Total spending of a tenant since a point in time, for one workflow or for all of them."""
        ...

    async def by_model(self, *, tenant_id: str, since: float) -> dict[str, Spend]:
        """A tenant's spending since a point in time, per model."""
        ...


class _Buckets:
    """Spending is kept in buckets of a fixed length, so a ledger stays small however many
    calls are made. A window is rounded out to whole buckets."""

    def __init__(self, bucket_seconds: float) -> None:
        if bucket_seconds <= 0:
            raise ValueError("bucket_seconds must be positive")
        self.seconds = bucket_seconds

    def of(self, at: float) -> float:
        return math.floor(at / self.seconds) * self.seconds


class InMemorySpendLedger:
    """Keeps spending in memory. For one process, and for tests.

    What is older than ``keep_seconds`` (31 days by default) is dropped, unless a longer
    period has been asked for: a limit with a longer window keeps what it needs.
    """

    def __init__(self, bucket_seconds: float = 60.0, *, keep_seconds: float = 31 * 86_400.0) -> None:
        self._buckets = _Buckets(bucket_seconds)
        self._rows: dict[tuple[str, str, str, float], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        self._keep = keep_seconds
        self._newest = -math.inf
        self._pruned = -math.inf

    def _asked_since(self, since: float) -> float:
        if self._newest > -math.inf:
            self._keep = max(self._keep, self._newest - since + self._buckets.seconds)
        return self._buckets.of(since)

    async def record(
        self, *, tenant_id: str, workflow: str, model: str, cost_usd: float, tokens: int, at: float
    ) -> None:
        row = self._rows[(tenant_id, workflow, model, self._buckets.of(at))]
        row[0] += cost_usd
        row[1] += tokens
        row[2] += 1
        self._newest = max(self._newest, at)
        if self._newest - self._pruned > max(3_600.0, self._buckets.seconds):
            self._pruned = self._newest
            oldest = self._newest - self._keep
            for key in [key for key in self._rows if key[3] < oldest]:
                del self._rows[key]

    async def spent(self, *, tenant_id: str, since: float, workflow: str | None = None) -> Spend:
        first = self._asked_since(since)
        cost = tokens = calls = 0.0
        for (tenant, flow, _model, bucket), row in self._rows.items():
            if tenant == tenant_id and bucket >= first and (workflow is None or flow == workflow):
                cost += row[0]
                tokens += row[1]
                calls += row[2]
        return Spend(cost_usd=cost, tokens=int(tokens), calls=int(calls))

    async def by_model(self, *, tenant_id: str, since: float) -> dict[str, Spend]:
        first = self._asked_since(since)
        totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        for (tenant, _flow, model, bucket), row in self._rows.items():
            if tenant == tenant_id and bucket >= first:
                total = totals[model]
                total[0] += row[0]
                total[1] += row[1]
                total[2] += row[2]
        return {
            model: Spend(cost_usd=row[0], tokens=int(row[1]), calls=int(row[2]))
            for model, row in sorted(totals.items())
        }


class DbSpendLedger:
    """Keeps spending in the ``hg_routing_spend`` table, shared by every worker.

    Create the table first::

        from honeyguide.core.db import migrate
        from honeyguide.routing import ROUTING_MIGRATIONS

        await migrate(db, ROUTING_MIGRATIONS)
    """

    def __init__(self, db: Database, bucket_seconds: float = 60.0) -> None:
        self._db = db
        self._buckets = _Buckets(bucket_seconds)

    async def record(
        self, *, tenant_id: str, workflow: str, model: str, cost_usd: float, tokens: int, at: float
    ) -> None:
        await self._db.execute(
            """
            INSERT INTO hg_routing_spend (tenant_id, workflow, model, bucket, cost_usd, tokens, calls)
            VALUES (:tenant_id, :workflow, :model, :bucket, :cost_usd, :tokens, 1)
            ON CONFLICT (tenant_id, workflow, model, bucket) DO UPDATE SET
                cost_usd = hg_routing_spend.cost_usd + excluded.cost_usd,
                tokens = hg_routing_spend.tokens + excluded.tokens,
                calls = hg_routing_spend.calls + 1
            """,
            {
                "tenant_id": tenant_id,
                "workflow": workflow,
                "model": model,
                "bucket": self._buckets.of(at),
                "cost_usd": float(cost_usd),
                "tokens": int(tokens),
            },
        )

    async def spent(self, *, tenant_id: str, since: float, workflow: str | None = None) -> Spend:
        params: dict[str, object] = {"tenant_id": tenant_id, "first": self._buckets.of(since)}
        if workflow is None:
            row = await self._db.fetch_one(
                """
                SELECT COALESCE(SUM(cost_usd), 0) AS cost_usd, COALESCE(SUM(tokens), 0) AS tokens,
                       COALESCE(SUM(calls), 0) AS calls
                FROM hg_routing_spend
                WHERE tenant_id = :tenant_id AND bucket >= :first
                """,
                params,
            )
        else:
            row = await self._db.fetch_one(
                """
                SELECT COALESCE(SUM(cost_usd), 0) AS cost_usd, COALESCE(SUM(tokens), 0) AS tokens,
                       COALESCE(SUM(calls), 0) AS calls
                FROM hg_routing_spend
                WHERE tenant_id = :tenant_id AND bucket >= :first AND workflow = :workflow
                """,
                {**params, "workflow": workflow},
            )
        if row is None:
            return Spend()
        return Spend(cost_usd=float(row["cost_usd"]), tokens=int(row["tokens"]), calls=int(row["calls"]))

    async def by_model(self, *, tenant_id: str, since: float) -> dict[str, Spend]:
        rows = await self._db.fetch_all(
            """
            SELECT model, SUM(cost_usd) AS cost_usd, SUM(tokens) AS tokens, SUM(calls) AS calls
            FROM hg_routing_spend
            WHERE tenant_id = :tenant_id AND bucket >= :first
            GROUP BY model ORDER BY model
            """,
            {"tenant_id": tenant_id, "first": self._buckets.of(since)},
        )
        return {
            str(row["model"]): Spend(
                cost_usd=float(row["cost_usd"]), tokens=int(row["tokens"]), calls=int(row["calls"])
            )
            for row in rows
        }
