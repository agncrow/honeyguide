"""Model selection: which models may serve a request, and in what order to try them.

Everything here is a pure function of its arguments, so a routing decision can be
reproduced and explained. Selection has two stages:

1. **Hard filters** remove models that may not or cannot serve the request: tenant rules,
   data residency, privacy, capabilities, the context window, the quality gate and the
   remaining budget. No weight can bring a filtered model back.
2. **Scoring** orders the models that are left::

       score = quality * w_quality - cost * w_cost - latency * w_latency + reliability * w_reliability
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from honeyguide.core.llm import EmbeddingRequest, ModelRequest
from honeyguide.core.quality import QualityScore

from .catalog import PRIVACY_LEVELS, ModelSpec
from .policy import TenantPolicy, Weights, _ResolvedTask
from .providers.base import estimate_tokens, request_tokens

__all__ = ["Candidate", "Need", "Remaining", "Selection", "need_for", "need_for_embedding", "select"]


@dataclass(frozen=True)
class Need:
    """What a request needs from a model, with the tenant's rules already applied."""

    kind: Literal["chat", "embedding"] = "chat"
    tools: bool = False
    forced_tool: bool = False
    json_output: bool = False
    vision: bool = False
    streaming: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    min_context_tokens: int | None = None
    regions: frozenset[str] = frozenset()
    privacy: str = "standard"
    dimensions: int | None = None


@dataclass(frozen=True)
class Remaining:
    """What is left of the budgets that apply to a call. ``None`` means no limit."""

    cost_usd: float | None = None
    tokens: int | None = None


@dataclass
class Candidate:
    """A model that passed the hard filters, with the numbers it is scored on."""

    spec: ModelSpec
    quality: float
    measured: bool
    cost_usd: float
    latency_ms: float | None
    reliability: float
    score: float = 0.0


@dataclass
class Selection:
    """The result of selection."""

    candidates: list[Candidate]
    """The models that may serve the request, in the order they will be tried."""
    filtered: dict[str, str]
    """Every model that was ruled out, with the reason."""
    over_budget: list[str] = field(default_factory=list)
    """The models that passed every other filter and were ruled out by the remaining budget."""


def _privacy_rank(level: str) -> int:
    return PRIVACY_LEVELS.index(level) if level in PRIVACY_LEVELS else 0


def _strictest(first: str, second: str) -> str:
    return first if _privacy_rank(first) >= _privacy_rank(second) else second


def need_for(
    request: ModelRequest, tenant: TenantPolicy, task: _ResolvedTask, *, streaming: bool = False
) -> Need:
    """Work out what a chat request needs."""
    requirements = request.requirements
    uses_tools = bool(request.tools) and request.tool_choice != "none"
    regions = {region for region in (requirements.data_residency, tenant.data_residency) if region}
    return Need(
        kind="chat",
        tools=requirements.tools or uses_tools,
        forced_tool=uses_tools and request.tool_choice != "auto",
        json_output=requirements.json_output or request.response_schema is not None,
        vision=requirements.vision,
        streaming=streaming,
        input_tokens=request_tokens(request),
        output_tokens=request.max_tokens or task.expected_output_tokens,
        min_context_tokens=requirements.min_context_tokens,
        regions=frozenset(regions),
        privacy=_strictest(requirements.privacy, tenant.privacy),
    )


def need_for_embedding(request: EmbeddingRequest, tenant: TenantPolicy) -> Need:
    """Work out what an embedding request needs."""
    requirements = request.requirements
    regions = {region for region in (requirements.data_residency, tenant.data_residency) if region}
    return Need(
        kind="embedding",
        input_tokens=sum(estimate_tokens(text) for text in request.inputs),
        output_tokens=0,
        min_context_tokens=max((estimate_tokens(text) for text in request.inputs), default=0),
        regions=frozenset(regions),
        privacy=_strictest(requirements.privacy, tenant.privacy),
        dimensions=request.dimensions,
    )


def _policy_filter(
    spec: ModelSpec, need: Need, tenant: TenantPolicy, task: _ResolvedTask, task_type: str
) -> str | None:
    """Rules about who may use a model and where data may go."""
    if not spec.enabled:
        return "disabled in the catalog"
    if spec.kind != need.kind:
        return f"is {'an embedding' if spec.kind == 'embedding' else 'a chat'} model"
    if tenant.allow_models is not None and spec.id not in tenant.allow_models:
        return "not on the tenant's list of allowed models"
    if spec.id in tenant.deny_models:
        return "denied for the tenant"
    if tenant.allow_providers is not None and spec.provider not in tenant.allow_providers:
        return f"provider {spec.provider} is not allowed for the tenant"
    if task.models is not None and spec.id not in task.models:
        return f"not on the list of models for task type {task_type}"
    for region in sorted(need.regions):
        if region not in spec.regions:
            return f"does not keep data in {region}"
    if _privacy_rank(spec.privacy) < _privacy_rank(need.privacy):
        return f"privacy level {spec.privacy} is below the required {need.privacy}"
    return None


def _capability_filter(spec: ModelSpec, need: Need, providers: Collection[str]) -> str | None:
    """What the model can do."""
    if spec.provider not in providers:
        return f"provider {spec.provider} is not registered with the router"
    if need.kind == "embedding":
        if need.dimensions is not None and spec.dimensions != need.dimensions:
            return f"produces {spec.dimensions} dimensions, not {need.dimensions}"
        if need.min_context_tokens and need.min_context_tokens > spec.context_tokens:
            return f"an input of about {need.min_context_tokens} tokens does not fit {spec.context_tokens}"
        return None
    if need.tools and not spec.tools:
        return "cannot call tools"
    if need.forced_tool and not spec.forced_tool_choice:
        return "cannot be forced to call a tool"
    if need.json_output and not spec.json_output:
        return "no structured output"
    if need.vision and not spec.vision:
        return "no vision"
    if need.streaming and not spec.streaming:
        return "no streaming"
    if need.min_context_tokens is not None and spec.context_tokens < need.min_context_tokens:
        return (
            f"context window of {spec.context_tokens} tokens is below the required {need.min_context_tokens}"
        )
    wanted = need.input_tokens + need.output_tokens
    if wanted > spec.context_tokens:
        return f"needs about {wanted} tokens of context, has {spec.context_tokens}"
    return None


def _quality_filter(quality: float, measured: bool, task: _ResolvedTask) -> str | None:
    if task.require_measured and not measured:
        return "not measured on this task type"
    if task.min_quality is not None and quality < task.min_quality:
        kind = "measured quality" if measured else "expected quality"
        return f"{kind} {quality:.2f} is below the minimum {task.min_quality:.2f}"
    return None


def _budget_filter(cost_usd: float, tokens: int, remaining: Remaining) -> str | None:
    if remaining.cost_usd is not None and cost_usd > remaining.cost_usd:
        return (
            f"estimated cost ${cost_usd:.4f} is over the remaining budget ${max(0.0, remaining.cost_usd):.4f}"
        )
    if remaining.tokens is not None and tokens > remaining.tokens:
        return f"about {tokens} tokens are over the remaining budget of {max(0, remaining.tokens)}"
    return None


def score_candidates(
    candidates: Sequence[Candidate], weights: Weights, latency_class: str = "interactive"
) -> None:
    """Fill in ``score`` for every candidate.

    Cost and latency are divided by the largest value among the candidates, so both are
    between 0 and 1 like quality and reliability. A candidate with no latency figure
    counts as average. For ``batch`` calls latency is left out of the score.
    """
    if not candidates:
        return
    max_cost = max(candidate.cost_usd for candidate in candidates)
    known = [candidate.latency_ms for candidate in candidates if candidate.latency_ms is not None]
    max_latency = max(known) if known else 0.0
    mean_latency = sum(known) / len(known) if known else 0.0
    latency_weight = 0.0 if latency_class == "batch" else weights.latency
    for candidate in candidates:
        cost = candidate.cost_usd / max_cost if max_cost > 0 else 0.0
        latency_ms = candidate.latency_ms if candidate.latency_ms is not None else mean_latency
        latency = latency_ms / max_latency if max_latency > 0 else 0.0
        candidate.score = (
            weights.quality * candidate.quality
            - weights.cost * cost
            - latency_weight * latency
            + weights.reliability * candidate.reliability
        )


def select(
    models: Iterable[ModelSpec],
    *,
    need: Need,
    tenant: TenantPolicy,
    task: _ResolvedTask,
    task_type: str,
    providers: Collection[str],
    quality: Mapping[str, QualityScore],
    default_quality: float = 0.5,
    reliability: Mapping[str, float] | None = None,
    latency: Mapping[str, float | None] | None = None,
    remaining: Remaining | None = None,
    latency_class: str = "interactive",
    pinned: str | None = None,
    cascade: bool = False,
) -> Selection:
    """Filter and order the models for one request.

    ``quality`` holds the measured scores for the task type. ``reliability`` and
    ``latency`` hold what the router has observed of each model, and a model missing from
    them counts as fully reliable and falls back to its catalog latency.

    A ``pinned`` model is exempt from the quality gate and goes first: a pin is a decision
    that was already made. It is not exempt from any other filter.

    With ``cascade`` the order is the escalation ladder instead of the score: the task
    policy's ``cascade.models`` when it names any, otherwise ``tier``, then price.
    """
    remaining = remaining or Remaining()
    reliability = reliability or {}
    latency = latency or {}
    filtered: dict[str, str] = {}
    candidates: list[Candidate] = []
    over_budget: list[str] = []

    for spec in models:
        reason = _policy_filter(spec, need, tenant, task, task_type) or _capability_filter(
            spec, need, providers
        )
        if reason is not None:
            filtered[spec.id] = reason
            continue
        measured_score = quality.get(spec.id)
        measured = measured_score is not None and measured_score.runs >= task.min_runs
        if measured and measured_score is not None:
            value = measured_score.lower_bound
        elif spec.quality is not None:
            value = spec.quality
        else:
            value = default_quality
        if spec.id != pinned:
            reason = _quality_filter(value, measured, task)
            if reason is not None:
                filtered[spec.id] = reason
                continue
        cost = spec.price.estimate(need.input_tokens, need.output_tokens)
        reason = _budget_filter(cost, need.input_tokens + need.output_tokens, remaining)
        if reason is not None:
            filtered[spec.id] = reason
            over_budget.append(spec.id)
            continue
        observed = latency.get(spec.id)
        candidates.append(
            Candidate(
                spec=spec,
                quality=value,
                measured=measured,
                cost_usd=cost,
                latency_ms=observed if observed is not None else spec.latency_ms,
                reliability=reliability.get(spec.id, 1.0),
            )
        )

    score_candidates(candidates, task.weights, latency_class)
    if cascade and task.cascade is not None and task.cascade.models:
        ladder = {model: index for index, model in enumerate(task.cascade.models)}
        for candidate in candidates:
            if candidate.spec.id not in ladder:
                filtered[candidate.spec.id] = "not on the cascade's list of models"
        candidates = sorted(
            (candidate for candidate in candidates if candidate.spec.id in ladder),
            key=lambda candidate: ladder[candidate.spec.id],
        )
    elif cascade and task.cascade is not None:
        candidates.sort(key=lambda candidate: (candidate.spec.tier, candidate.cost_usd, candidate.spec.id))
    else:
        candidates.sort(key=lambda candidate: (-candidate.score, candidate.cost_usd, candidate.spec.id))
    if pinned is not None:
        candidates.sort(key=lambda candidate: candidate.spec.id != pinned)
    return Selection(candidates=candidates, filtered=filtered, over_budget=over_budget)
