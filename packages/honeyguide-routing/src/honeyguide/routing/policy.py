"""Routing policy: the rules a team sets for how models are chosen and used.

A policy is plain data. It can be written in Python, or loaded from a file with
:func:`~honeyguide.routing.gateway_from_config`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "CascadePolicy",
    "HedgePolicy",
    "RoutingPolicy",
    "SpendLimit",
    "TaskPolicy",
    "TenantPolicy",
    "Weights",
]


class Weights(BaseModel):
    """How much each term of the score counts.

    ``score = quality * q - cost * c - latency * l + reliability * r``

    Each term is between 0 and 1: quality is the measured pass rate (its lower bound),
    cost and latency are relative to the most expensive and the slowest candidate, and
    reliability is the share of recent calls that succeeded.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    quality: float = Field(default=1.0, ge=0)
    cost: float = Field(default=0.5, ge=0)
    latency: float = Field(default=0.2, ge=0)
    reliability: float = Field(default=0.3, ge=0)


class HedgePolicy(BaseModel):
    """Send a slow call to a second model as well and take the first answer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delay_ms: float = Field(default=1500.0, ge=0)
    """How long to wait for the first model before the second one is started."""
    adaptive: bool = False
    """Derive the delay from the first model's measured latency instead:
    ``factor`` times its recent average, once the router has seen at least five calls."""
    factor: float = Field(default=2.0, gt=0)
    """Multiplier for the adaptive delay."""
    same_provider: bool = False
    """Allow the second model to be at the same provider as the first. Off by default,
    because a hedge is most useful against a slow provider."""


class CascadePolicy(BaseModel):
    """Try a small model first and move to a stronger one only when its answer is not accepted.

    An answer is not accepted when it does not fit the request's schema or when the check
    registered for the task type turns it down.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    models: tuple[str, ...] = ()
    """The ladder, weakest first. Empty means every eligible model ordered by ``tier``,
    then by price."""


class SpendLimit(BaseModel):
    """A cap on spending within a moving window of time."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_cost_usd: float | None = Field(default=None, ge=0)
    """Most money to spend in the window."""
    max_tokens: int | None = Field(default=None, ge=0)
    """Most tokens (input and output) to use in the window."""
    window_seconds: float = Field(default=86_400.0, gt=0)
    """Length of the window. The default is one day."""


class TaskPolicy(BaseModel):
    """Settings for one task type. A field left at ``None`` takes the value of the level
    above: a tenant's task policy falls back to the tenant's default, then to the policy
    for the task type, then to the general default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    weights: Weights | None = None
    """How candidates are scored."""
    models: tuple[str, ...] | None = None
    """The only models that may serve this task type. ``None`` allows the whole catalog."""
    min_quality: float | None = Field(default=None, ge=0, le=1)
    """A model must have at least this quality to be considered: the lower bound of its
    measured pass rate, or its catalog value while it has no measurements."""
    require_measured: bool | None = None
    """Only consider models that evaluation runs have measured on this task type."""
    min_runs: int | None = Field(default=None, ge=1)
    """How many evaluation runs make a measurement. With fewer, the model counts as unmeasured."""
    max_attempts: int | None = Field(default=None, ge=1)
    """How many models may be tried for one request: the length of the fallback chain."""
    timeout_seconds: float | None = Field(default=None, gt=0)
    """How long one model may take before the router gives up on it and tries the next."""
    expected_output_tokens: int | None = Field(default=None, ge=1)
    """Output size assumed when estimating the cost of a call that sets no ``max_tokens``."""
    hedge: HedgePolicy | None = None
    """Hedge interactive calls. ``None`` means no hedging."""
    cascade: CascadePolicy | None = None
    """Escalate from small to strong models. ``None`` means candidates are tried best score first."""
    cache: Literal["off", "exact", "semantic"] | None = None
    """Caching for calls that do not ask for it themselves. A request's own ``cache``
    setting applies when it is not ``off``."""
    cache_ttl_seconds: float | None = Field(default=None, gt=0)
    """How long a cached answer may be served."""
    on_invalid_output: Literal["return", "raise"] | None = None
    """What to do when the last model's answer does not fit the schema: return it with
    ``parsed`` unset (the default, so an agent can ask again), or raise
    :class:`~honeyguide.routing.InvalidOutputError`."""
    on_refusal: Literal["return", "fallback"] | None = None
    """What to do when a model declines a request: return the refusal (the default), or
    try the next model."""
    pinned_fallback: bool | None = None
    """Allow another model when the model a call is pinned to cannot serve it. Off by
    default: a pinned call fails instead of changing models."""


class _ResolvedTask(BaseModel):
    """A task policy with every field filled in."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    weights: Weights = Weights()
    models: tuple[str, ...] | None = None
    min_quality: float | None = None
    require_measured: bool = False
    min_runs: int = 1
    max_attempts: int = 3
    timeout_seconds: float = 120.0
    expected_output_tokens: int = 500
    hedge: HedgePolicy | None = None
    cascade: CascadePolicy | None = None
    cache: Literal["off", "exact", "semantic"] = "off"
    cache_ttl_seconds: float = 3600.0
    on_invalid_output: Literal["return", "raise"] = "return"
    on_refusal: Literal["return", "fallback"] = "return"
    pinned_fallback: bool = False


class TenantPolicy(BaseModel):
    """Rules for one tenant. They apply to every request made for that tenant, whatever
    the request itself asks for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_residency: str | None = None
    """Region the tenant's data must stay in. Only models that list the region are used."""
    privacy: Literal["standard", "no_training", "zero_retention"] = "standard"
    """The weakest privacy guarantee the tenant accepts."""
    allow_models: tuple[str, ...] | None = None
    """The only models this tenant may use. ``None`` allows the whole catalog."""
    deny_models: tuple[str, ...] = ()
    """Models this tenant may not use."""
    allow_providers: tuple[str, ...] | None = None
    """The only providers this tenant's data may go to. ``None`` allows all."""
    budget: SpendLimit | None = None
    """Cap on the tenant's total model spending."""
    workflow_budgets: dict[str, SpendLimit] = Field(default_factory=dict)
    """Caps per workflow name, within this tenant. The key ``*`` applies to every
    workflow that has no entry of its own."""
    allow_cache: bool = True
    """Whether answers for this tenant may be cached and served from the cache."""
    default: TaskPolicy | None = None
    """Task settings for this tenant, used for every task type."""
    tasks: dict[str, TaskPolicy] = Field(default_factory=dict)
    """Task settings for this tenant by task type."""


class RoutingPolicy(BaseModel):
    """Everything the router is told about how to route.

    ::

        policy = RoutingPolicy(
            default=TaskPolicy(max_attempts=2),
            tasks={
                "lead_qualification": TaskPolicy(min_quality=0.8, weights=Weights(cost=1.0)),
                "account_summary": TaskPolicy(cascade=CascadePolicy()),
            },
            tenants={"acme": TenantPolicy(data_residency="eu", budget=SpendLimit(max_cost_usd=50))},
        )
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    default: TaskPolicy = Field(default_factory=TaskPolicy)
    """Settings for every task type that has none of its own."""
    tasks: dict[str, TaskPolicy] = Field(default_factory=dict)
    """Settings by task type."""
    tenants: dict[str, TenantPolicy] = Field(default_factory=dict)
    """Rules by tenant id."""
    tenant_default: TenantPolicy = Field(default_factory=TenantPolicy)
    """Rules for every tenant that has no entry of its own."""
    quality_window_seconds: float | None = Field(default=None, gt=0)
    """Only count evaluation runs from this long ago. ``None`` counts all of them."""
    quality_ttl_seconds: float = Field(default=30.0, ge=0)
    """How long quality scores are kept in memory before they are read again."""
    default_quality: float = Field(default=0.5, ge=0, le=1)
    """Quality assumed for a model with no measurements and no catalog value."""

    def tenant(self, tenant_id: str) -> TenantPolicy:
        """The rules that apply to a tenant."""
        return self.tenants.get(tenant_id, self.tenant_default)

    def task(self, task_type: str, tenant_id: str) -> _ResolvedTask:
        """The settings for a task type and tenant, with every level merged."""
        tenant = self.tenant(tenant_id)
        layers = [self.default, self.tasks.get(task_type), tenant.default, tenant.tasks.get(task_type)]
        values: dict[str, object] = {}
        for layer in layers:
            if layer is None:
                continue
            for name in TaskPolicy.model_fields:
                value = getattr(layer, name)
                if value is not None:
                    values[name] = value
        return _ResolvedTask(**values)

    def workflow_budget(self, tenant_id: str, workflow: str | None) -> SpendLimit | None:
        """The cap for a workflow of a tenant, if there is one."""
        budgets = self.tenant(tenant_id).workflow_budgets
        if workflow and workflow in budgets:
            return budgets[workflow]
        return budgets.get("*") if workflow else None
