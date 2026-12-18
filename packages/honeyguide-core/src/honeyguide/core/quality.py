"""Measured model quality: the link from evaluation to routing.

Each evaluation run records pass rates for every pairing of model and task type. The
router reads them, so moving a task to a cheaper model is a decision backed by
measurements on a team's own cases.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from .clock import Clock, SystemClock
from .db import Database
from .stats import wilson_interval

__all__ = ["ANY_TENANT", "DbQualityStore", "InMemoryQualityStore", "QualityScore", "QualityStore"]

ANY_TENANT = "*"


class QualityScore(BaseModel):
    """How a model has done on a task type."""

    model_config = ConfigDict(extra="forbid")

    model: str
    """The model's id in the catalog."""
    task_type: str
    """The task type the runs were for."""
    passes: int = 0
    """How many evaluation runs passed."""
    runs: int = 0
    """How many evaluation runs there were."""
    mean_cost_usd: float = 0.0
    """Average cost of a run."""
    mean_latency_ms: float = 0.0
    """Average time of a run."""

    @property
    def pass_rate(self) -> float:
        """The share of runs that passed."""
        return self.passes / self.runs if self.runs else 0.0

    @property
    def lower_bound(self) -> float:
        """Lower end of the 95% Wilson interval. Routing filters on this, so a model with
        three lucky passes is not treated like one with three hundred."""
        return wilson_interval(self.passes, self.runs)[0]


@runtime_checkable
class QualityStore(Protocol):
    """Where evaluation runs record how models did, and where routing reads it.

    Observations recorded with a ``tenant_id`` count for that tenant only. Those recorded
    without one count for every tenant.
    """

    async def record(
        self,
        *,
        task_type: str,
        model: str,
        passes: int,
        runs: int,
        tenant_id: str = ANY_TENANT,
        suite: str = "",
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        """Add observations: ``passes`` of ``runs`` eval runs passed for this model and task type."""
        ...

    async def scores(
        self, task_type: str, *, tenant_id: str | None = None, since: float | None = None
    ) -> dict[str, QualityScore]:
        """Aggregated scores per model for a task type.

        With ``tenant_id``, the tenant's own observations are added to the shared ones.
        ``since`` leaves out observations recorded before that time.
        """
        ...


class _Observation(BaseModel):
    tenant_id: str
    task_type: str
    model: str
    suite: str
    passes: int
    runs: int
    cost_usd: float
    latency_ms: float
    recorded_at: float


def _aggregate(task_type: str, rows: list[_Observation]) -> dict[str, QualityScore]:
    result: dict[str, QualityScore] = {}
    cost: dict[str, float] = {}
    latency: dict[str, float] = {}
    for row in rows:
        score = result.setdefault(row.model, QualityScore(model=row.model, task_type=task_type))
        score.passes += row.passes
        score.runs += row.runs
        cost[row.model] = cost.get(row.model, 0.0) + row.cost_usd
        latency[row.model] = latency.get(row.model, 0.0) + row.latency_ms
    for model, score in result.items():
        if score.runs:
            score.mean_cost_usd = cost[model] / score.runs
            score.mean_latency_ms = latency[model] / score.runs
    return result


class InMemoryQualityStore:
    """A :class:`QualityStore` that keeps observations in memory. For tests and for one process."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._rows: list[_Observation] = []

    async def record(
        self,
        *,
        task_type: str,
        model: str,
        passes: int,
        runs: int,
        tenant_id: str = ANY_TENANT,
        suite: str = "",
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        if runs <= 0:
            return
        self._rows.append(
            _Observation(
                tenant_id=tenant_id,
                task_type=task_type,
                model=model,
                suite=suite,
                passes=passes,
                runs=runs,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                recorded_at=self._clock.now(),
            )
        )

    async def scores(
        self, task_type: str, *, tenant_id: str | None = None, since: float | None = None
    ) -> dict[str, QualityScore]:
        tenants = {ANY_TENANT, tenant_id} if tenant_id else {ANY_TENANT}
        rows = [
            row
            for row in self._rows
            if row.task_type == task_type
            and row.tenant_id in tenants
            and (since is None or row.recorded_at >= since)
        ]
        return _aggregate(task_type, rows)


class DbQualityStore:
    """A :class:`QualityStore` that keeps observations in the ``hg_quality_observations``
    table, shared by every worker. The table is part of the core migrations."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    async def record(
        self,
        *,
        task_type: str,
        model: str,
        passes: int,
        runs: int,
        tenant_id: str = ANY_TENANT,
        suite: str = "",
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        if runs <= 0:
            return
        await self._db.execute(
            """
            INSERT INTO hg_quality_observations
                (tenant_id, task_type, model, suite, passes, runs, cost_usd, latency_ms, recorded_at)
            VALUES (:tenant_id, :task_type, :model, :suite, :passes, :runs, :cost_usd, :latency_ms, :recorded_at)
            """,
            {
                "tenant_id": tenant_id,
                "task_type": task_type,
                "model": model,
                "suite": suite,
                "passes": passes,
                "runs": runs,
                "cost_usd": float(cost_usd),
                "latency_ms": float(latency_ms),
                "recorded_at": self._clock.now(),
            },
        )

    async def scores(
        self, task_type: str, *, tenant_id: str | None = None, since: float | None = None
    ) -> dict[str, QualityScore]:
        rows = await self._db.fetch_all(
            """
            SELECT tenant_id, task_type, model, suite, passes, runs, cost_usd, latency_ms, recorded_at
            FROM hg_quality_observations
            WHERE task_type = :task_type
              AND (tenant_id = :any OR tenant_id = :tenant_id)
              AND recorded_at >= :since
            """,
            {
                "task_type": task_type,
                "any": ANY_TENANT,
                "tenant_id": tenant_id or ANY_TENANT,
                "since": float(since) if since is not None else 0.0,
            },
        )
        return _aggregate(task_type, [_Observation.model_validate(dict(row)) for row in rows])
