"""From eval results to routing.

The router can choose a model by how well it does on a task, and only measurements can
say how well that is. :func:`record_quality` writes the pass counts of an eval result
into the quality store that routing reads, per task type and model.
:func:`compare_models` runs one suite against several models, which is how a cheaper
model earns a task.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.quality import ANY_TENANT, QualityStore
from honeyguide.core.stats import wilson_interval

from .case import Suite
from .runner import SuiteResult, run_suite
from .targets import ModelTarget

__all__ = ["QualityObservation", "compare_models", "observations", "record_quality"]


class QualityObservation(BaseModel):
    """What one eval result says about one model on one task type."""

    model_config = ConfigDict(extra="forbid")

    task_type: str
    """The task type."""
    model: str
    """The model that served it."""
    passes: int = 0
    """Attempts that passed with this model on this task type."""
    runs: int = 0
    """Attempts with a verdict."""
    cost_usd: float = 0.0
    """What the model's calls of this task type cost over all those attempts."""
    latency_ms: float = 0.0
    """How long they took over all those attempts."""

    @property
    def pass_rate(self) -> float:
        """The share of attempts that passed."""
        return self.passes / self.runs if self.runs else 0.0

    @property
    def lower_bound(self) -> float:
        """The lower end of the 95% Wilson interval, which is what routing filters on."""
        return wilson_interval(self.passes, self.runs)[0]


def observations(result: SuiteResult, *, task_types: Sequence[str] | None = None) -> list[QualityObservation]:
    """The pass counts of a result per task type and model, without storing them."""
    found: dict[tuple[str, str], QualityObservation] = {}
    for case in result.cases:
        for attempt in case.attempts:
            if attempt.passed is None or attempt.status == "error":
                continue
            for task_type, use in attempt.model_use.items():
                if task_types is not None and task_type not in task_types:
                    continue
                entry = found.setdefault(
                    (task_type, use.model), QualityObservation(task_type=task_type, model=use.model)
                )
                entry.runs += 1
                entry.passes += 1 if attempt.passed else 0
                entry.cost_usd += use.cost_usd
                entry.latency_ms += use.latency_ms
    return [found[key] for key in sorted(found)]


async def record_quality(
    result: SuiteResult,
    store: QualityStore,
    *,
    tenant_id: str = ANY_TENANT,
    task_types: Sequence[str] | None = None,
) -> list[QualityObservation]:
    """Write a result's pass counts into the quality store, and return what was written.

    An attempt counts for every model that served a task type in it. For a suite that
    runs one model on one task (a :class:`~honeyguide.evals.ModelTarget`) that is exactly
    the model's pass rate on the task. For a workflow with several model steps it is the
    pass rate of runs the model took part in: a run that failed at one step counts
    against the models of its other steps too. Keep a suite per task type when routing
    should decide on one step.

    * ``tenant_id``: record for one tenant. By default the observations count for all.
    * ``task_types``: record only these task types.

    Attempts that could not be run, and attempts that still wait for a review, are left
    out. Call this once per result: observations add up.
    """
    recorded = observations(result, task_types=task_types)
    for entry in recorded:
        await store.record(
            task_type=entry.task_type,
            model=entry.model,
            passes=entry.passes,
            runs=entry.runs,
            tenant_id=tenant_id,
            suite=result.suite,
            cost_usd=entry.cost_usd,
            latency_ms=entry.latency_ms,
        )
    return recorded


async def compare_models(
    suite: Suite,
    target: ModelTarget,
    models: Sequence[str],
    *,
    store: QualityStore | None = None,
    tenant_id: str = ANY_TENANT,
    **run_settings: Any,
) -> dict[str, SuiteResult]:
    """Run a suite once per model and return the results by model.

    ``target`` is pinned to each model in turn. With ``store``, every result is recorded
    as :func:`record_quality` does, so the router can use the measurements at once.
    ``run_settings`` go to :func:`~honeyguide.evals.run_suite`.
    """
    if not models:
        raise ConfigurationError("compare_models needs at least one model")
    if len(set(models)) != len(models):
        raise ConfigurationError("compare_models was given the same model twice")
    results: dict[str, SuiteResult] = {}
    for model in models:
        result = await run_suite(suite, target.with_model(model), **run_settings)
        result.metadata = {**result.metadata, "model": model}
        results[model] = result
        if store is not None:
            await record_quality(result, store, tenant_id=tenant_id)
    return results
