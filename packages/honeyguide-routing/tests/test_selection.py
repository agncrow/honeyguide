"""Model selection: hard filters first, then the score."""

from __future__ import annotations

import pytest

from honeyguide.core.llm import EmbeddingRequest, Message, ModelRequest, ModelRequirements, ToolSpec
from honeyguide.core.quality import QualityScore
from honeyguide.routing import (
    CascadePolicy,
    ModelSpec,
    Need,
    Pricing,
    Remaining,
    RoutingPolicy,
    TaskPolicy,
    TenantPolicy,
    Weights,
    select,
)
from honeyguide.routing.selection import need_for, need_for_embedding

PROVIDERS = {"a", "b"}


def pick(models: list[ModelSpec], **settings: object):  # type: ignore[no-untyped-def]
    policy: RoutingPolicy = settings.pop("policy", RoutingPolicy())  # type: ignore[assignment]
    tenant_id = str(settings.pop("tenant_id", "tenant-a"))
    task_type = str(settings.pop("task_type", "default"))
    defaults: dict[str, object] = {
        "need": Need(input_tokens=1_000, output_tokens=500),
        "tenant": policy.tenant(tenant_id),
        "task": policy.task(task_type, tenant_id),
        "task_type": task_type,
        "providers": PROVIDERS,
        "quality": {},
    }
    defaults.update(settings)
    return select(models, **defaults)  # type: ignore[arg-type]


def model(model_id: str, **fields: object) -> ModelSpec:
    return ModelSpec.model_validate({"id": model_id, "provider": "a", **fields})


def score(model_id: str, passes: int, runs: int) -> QualityScore:
    return QualityScore(model=model_id, task_type="default", passes=passes, runs=runs)


# -- hard filters ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "need", "reason"),
    [
        (model("m", enabled=False), Need(), "disabled in the catalog"),
        (model("m", kind="embedding", dimensions=8), Need(), "is an embedding model"),
        (model("m"), Need(kind="embedding"), "is a chat model"),
        (model("m", provider="elsewhere"), Need(), "provider elsewhere is not registered with the router"),
        (model("m", tools=False), Need(tools=True), "cannot call tools"),
        (
            model("m", forced_tool_choice=False),
            Need(tools=True, forced_tool=True),
            "cannot be forced to call a tool",
        ),
        (model("m", json_output=False), Need(json_output=True), "no structured output"),
        (model("m"), Need(vision=True), "no vision"),
        (model("m", streaming=False), Need(streaming=True), "no streaming"),
        (
            model("m", context_tokens=8_000),
            Need(min_context_tokens=32_000),
            "context window of 8000 tokens is below the required 32000",
        ),
        (
            model("m", context_tokens=8_000),
            Need(input_tokens=7_900, output_tokens=500),
            "needs about 8400 tokens of context, has 8000",
        ),
        (model("m", regions=("us",)), Need(regions=frozenset({"eu"})), "does not keep data in eu"),
        (model("m"), Need(regions=frozenset({"eu"})), "does not keep data in eu"),
        (
            model("m", privacy="no_training"),
            Need(privacy="zero_retention"),
            "privacy level no_training is below the required zero_retention",
        ),
        (
            model("m", kind="embedding", dimensions=8),
            Need(kind="embedding", dimensions=16),
            "produces 8 dimensions, not 16",
        ),
    ],
)
def test_a_model_that_cannot_serve_the_request_is_filtered_with_a_reason(
    spec: ModelSpec, need: Need, reason: str
) -> None:
    result = pick([spec], need=need)
    assert result.candidates == []
    assert result.filtered == {"m": reason}


def test_a_model_that_meets_every_requirement_passes() -> None:
    spec = model("m", vision=True, regions=("eu", "emea"), privacy="zero_retention", context_tokens=200_000)
    need = Need(
        tools=True,
        forced_tool=True,
        json_output=True,
        vision=True,
        streaming=True,
        input_tokens=50_000,
        output_tokens=4_000,
        min_context_tokens=100_000,
        regions=frozenset({"eu"}),
        privacy="no_training",
    )
    result = pick([spec], need=need)
    assert [candidate.spec.id for candidate in result.candidates] == ["m"]
    assert result.filtered == {}


def test_tenant_rules_remove_models() -> None:
    models = [model("small"), model("large", provider="b"), model("other", provider="b")]
    allow = RoutingPolicy(tenant_default=TenantPolicy(allow_models=("small", "large")))
    assert pick(models, policy=allow).filtered == {"other": "not on the tenant's list of allowed models"}
    deny = RoutingPolicy(tenant_default=TenantPolicy(deny_models=("large",)))
    assert pick(models, policy=deny).filtered == {"large": "denied for the tenant"}
    providers = RoutingPolicy(tenant_default=TenantPolicy(allow_providers=("a",)))
    assert pick(models, policy=providers).filtered == {
        "large": "provider b is not allowed for the tenant",
        "other": "provider b is not allowed for the tenant",
    }


def test_a_task_type_can_be_limited_to_some_models() -> None:
    policy = RoutingPolicy(tasks={"summary": TaskPolicy(models=("large",))})
    result = pick([model("small"), model("large")], policy=policy, task_type="summary")
    assert [candidate.spec.id for candidate in result.candidates] == ["large"]
    assert result.filtered == {"small": "not on the list of models for task type summary"}


# -- quality -----------------------------------------------------------------------------------


def test_quality_comes_from_measurements_then_the_catalog_then_the_default() -> None:
    models = [model("measured", quality=0.2), model("declared", quality=0.7), model("unknown")]
    result = pick(models, quality={"measured": score("measured", 95, 100)}, default_quality=0.4)
    by_id = {candidate.spec.id: candidate for candidate in result.candidates}
    assert by_id["measured"].measured
    assert by_id["measured"].quality == pytest.approx(score("measured", 95, 100).lower_bound)
    assert not by_id["declared"].measured
    assert by_id["declared"].quality == 0.7
    assert by_id["unknown"].quality == 0.4


def test_the_measured_quality_is_the_lower_bound_so_few_runs_count_for_less() -> None:
    result = pick(
        [model("few"), model("many")], quality={"few": score("few", 3, 3), "many": score("many", 285, 300)}
    )
    by_id = {candidate.spec.id: candidate.quality for candidate in result.candidates}
    assert by_id["few"] < 0.5 < 0.9 < by_id["many"]


def test_too_few_runs_do_not_count_as_a_measurement() -> None:
    policy = RoutingPolicy(default=TaskPolicy(min_runs=20))
    result = pick([model("m", quality=0.6)], policy=policy, quality={"m": score("m", 10, 10)})
    assert not result.candidates[0].measured
    assert result.candidates[0].quality == 0.6


def test_the_quality_gate_removes_models_below_the_minimum() -> None:
    policy = RoutingPolicy(default=TaskPolicy(min_quality=0.8))
    result = pick(
        [model("good", quality=0.85), model("weak", quality=0.6), model("measured_weak", quality=0.99)],
        policy=policy,
        quality={"measured_weak": score("measured_weak", 60, 100)},
    )
    assert [candidate.spec.id for candidate in result.candidates] == ["good"]
    assert result.filtered["weak"] == "expected quality 0.60 is below the minimum 0.80"
    assert result.filtered["measured_weak"].startswith("measured quality 0.5")


def test_require_measured_removes_models_without_evaluation_runs() -> None:
    policy = RoutingPolicy(default=TaskPolicy(require_measured=True))
    result = pick(
        [model("seen"), model("unseen", quality=0.99)], policy=policy, quality={"seen": score("seen", 9, 10)}
    )
    assert [candidate.spec.id for candidate in result.candidates] == ["seen"]
    assert result.filtered == {"unseen": "not measured on this task type"}


# -- budget ------------------------------------------------------------------------------------


def test_models_that_do_not_fit_the_remaining_budget_are_filtered() -> None:
    cheap = model("cheap", price=Pricing(input=1, output=1))
    costly = model("costly", price=Pricing(input=100, output=100))
    result = pick([cheap, costly], remaining=Remaining(cost_usd=0.01))
    assert [candidate.spec.id for candidate in result.candidates] == ["cheap"]
    assert result.filtered == {"costly": "estimated cost $0.1500 is over the remaining budget $0.0100"}
    assert result.over_budget == ["costly"]


def test_a_token_budget_filters_on_the_size_of_the_call() -> None:
    result = pick([model("m")], remaining=Remaining(tokens=1_000))
    assert result.filtered == {"m": "about 1500 tokens are over the remaining budget of 1000"}
    assert result.over_budget == ["m"]
    assert pick([model("m")], remaining=Remaining(tokens=1_500)).over_budget == []


# -- scoring -----------------------------------------------------------------------------------


def test_the_score_is_the_weighted_sum_the_documentation_gives() -> None:
    small = model("small", price=Pricing(input=1, output=1), quality=0.7, latency_ms=300)
    large = model("large", price=Pricing(input=10, output=10), quality=0.9, latency_ms=900)
    weights = Weights(quality=1.0, cost=0.5, latency=0.2, reliability=0.3)
    result = pick(
        [small, large],
        policy=RoutingPolicy(default=TaskPolicy(weights=weights)),
        reliability={"small": 0.5, "large": 1.0},
    )
    by_id = {candidate.spec.id: candidate for candidate in result.candidates}
    # cost and latency are relative to the largest value among the candidates
    assert by_id["small"].score == pytest.approx(1.0 * 0.7 - 0.5 * 0.1 - 0.2 * (300 / 900) + 0.3 * 0.5)
    assert by_id["large"].score == pytest.approx(1.0 * 0.9 - 0.5 * 1.0 - 0.2 * 1.0 + 0.3 * 1.0)
    assert [candidate.spec.id for candidate in result.candidates] == ["small", "large"]


def test_weights_decide_between_cheap_and_good() -> None:
    small = model("small", price=Pricing(input=1, output=1), quality=0.7)
    large = model("large", price=Pricing(input=10, output=10), quality=0.9)
    frugal = RoutingPolicy(default=TaskPolicy(weights=Weights(quality=1, cost=1, latency=0, reliability=0)))
    careful = RoutingPolicy(
        default=TaskPolicy(weights=Weights(quality=1, cost=0.1, latency=0, reliability=0))
    )
    assert pick([small, large], policy=frugal).candidates[0].spec.id == "small"
    assert pick([small, large], policy=careful).candidates[0].spec.id == "large"


def test_batch_calls_ignore_latency() -> None:
    fast = model("fast", quality=0.7, latency_ms=100)
    slow = model("slow", quality=0.75, latency_ms=5_000)
    weights = RoutingPolicy(default=TaskPolicy(weights=Weights(quality=1, cost=0, latency=1, reliability=0)))
    assert pick([fast, slow], policy=weights).candidates[0].spec.id == "fast"
    assert pick([fast, slow], policy=weights, latency_class="batch").candidates[0].spec.id == "slow"


def test_measured_latency_replaces_the_catalog_figure_and_unknown_counts_as_average() -> None:
    models = [model("a", latency_ms=100), model("b", latency_ms=100), model("c")]
    result = pick(models, latency={"a": 900.0})
    by_id = {candidate.spec.id: candidate.latency_ms for candidate in result.candidates}
    assert by_id == {"a": 900.0, "b": 100, "c": None}
    weights = RoutingPolicy(default=TaskPolicy(weights=Weights(quality=0, cost=0, latency=1, reliability=0)))
    scores = {c.spec.id: c.score for c in pick(models, policy=weights, latency={"a": 900.0}).candidates}
    assert scores["a"] == pytest.approx(-1.0)
    assert scores["b"] == pytest.approx(-100 / 900)
    assert scores["c"] == pytest.approx(-500 / 900)


def test_equal_scores_are_ordered_by_cost_then_id() -> None:
    weights = RoutingPolicy(default=TaskPolicy(weights=Weights(quality=1, cost=0, latency=0, reliability=0)))
    models = [
        model("b", price=Pricing(input=2)),
        model("c", price=Pricing(input=1)),
        model("a", price=Pricing(input=2)),
    ]
    assert [candidate.spec.id for candidate in pick(models, policy=weights).candidates] == ["c", "a", "b"]


def test_nothing_to_score_is_not_an_error() -> None:
    result = pick([])
    assert result.candidates == []
    assert result.filtered == {}


# -- pins and cascades -------------------------------------------------------------------------


def test_a_pinned_model_goes_first_and_skips_the_quality_gate_only() -> None:
    policy = RoutingPolicy(default=TaskPolicy(min_quality=0.8))
    models = [model("good", quality=0.9), model("old", quality=0.5)]
    result = pick(models, policy=policy, pinned="old")
    assert [candidate.spec.id for candidate in result.candidates] == ["old", "good"]

    denied = RoutingPolicy(tenant_default=TenantPolicy(deny_models=("old",)))
    result = pick(models, policy=denied, pinned="old")
    assert [candidate.spec.id for candidate in result.candidates] == ["good"]
    assert result.filtered == {"old": "denied for the tenant"}


def test_a_cascade_orders_by_tier_then_price() -> None:
    policy = RoutingPolicy(default=TaskPolicy(cascade=CascadePolicy()))
    models = [
        model("large", tier=3, price=Pricing(input=10), quality=0.95),
        model("small_b", tier=1, price=Pricing(input=2)),
        model("medium", tier=2, price=Pricing(input=1)),
        model("small_a", tier=1, price=Pricing(input=1)),
    ]
    result = pick(models, policy=policy, cascade=True)
    assert [candidate.spec.id for candidate in result.candidates] == ["small_a", "small_b", "medium", "large"]
    # without the flag the same models are ordered by score
    by_quality = RoutingPolicy(
        default=TaskPolicy(
            cascade=CascadePolicy(), weights=Weights(quality=1, cost=0, latency=0, reliability=0)
        )
    )
    assert pick(models, policy=by_quality).candidates[0].spec.id == "large"


def test_a_cascade_with_named_models_uses_exactly_that_ladder() -> None:
    policy = RoutingPolicy(default=TaskPolicy(cascade=CascadePolicy(models=("large", "small", "missing"))))
    models = [model("small", tier=1), model("medium", tier=2), model("large", tier=3)]
    result = pick(models, policy=policy, cascade=True)
    assert [candidate.spec.id for candidate in result.candidates] == ["large", "small"]
    assert result.filtered == {"medium": "not on the cascade's list of models"}


# -- what a request needs ----------------------------------------------------------------------


def test_what_a_plain_request_needs() -> None:
    policy = RoutingPolicy()
    request = ModelRequest(messages=[Message.user("x" * 400)])
    need = need_for(request, policy.tenant("t"), policy.task("default", "t"))
    assert need.kind == "chat"
    assert not (need.tools or need.forced_tool or need.json_output or need.vision or need.streaming)
    assert need.input_tokens == 104
    assert need.output_tokens == 500
    assert need.regions == frozenset()
    assert need.privacy == "standard"


def test_tools_schemas_and_limits_become_needs() -> None:
    policy = RoutingPolicy(default=TaskPolicy(expected_output_tokens=900))
    tool = ToolSpec(name="lookup")
    base = {"messages": [Message.user("hi")], "tools": [tool]}
    task = policy.task("default", "t")
    tenant = policy.tenant("t")
    assert need_for(ModelRequest(**base), tenant, task).tools  # type: ignore[arg-type]
    assert not need_for(ModelRequest(**base), tenant, task).forced_tool  # type: ignore[arg-type]
    assert need_for(ModelRequest(**base, tool_choice="required"), tenant, task).forced_tool  # type: ignore[arg-type]
    assert need_for(ModelRequest(**base, tool_choice="lookup"), tenant, task).forced_tool  # type: ignore[arg-type]
    unused = need_for(ModelRequest(**base, tool_choice="none"), tenant, task)  # type: ignore[arg-type]
    assert not (unused.tools or unused.forced_tool)
    structured = ModelRequest(
        messages=[Message.user("hi")], response_schema={"type": "object"}, max_tokens=64
    )
    assert need_for(structured, tenant, task).json_output
    assert need_for(structured, tenant, task).output_tokens == 64
    assert need_for(ModelRequest(messages=[Message.user("hi")]), tenant, task).output_tokens == 900
    assert need_for(ModelRequest(messages=[Message.user("hi")]), tenant, task, streaming=True).streaming


def test_the_tenants_rules_are_added_to_what_the_request_asks_for() -> None:
    policy = RoutingPolicy(tenant_default=TenantPolicy(data_residency="eu", privacy="no_training"))
    tenant, task = policy.tenant("t"), policy.task("default", "t")
    plain = need_for(ModelRequest(messages=[Message.user("hi")]), tenant, task)
    assert plain.regions == frozenset({"eu"})
    assert plain.privacy == "no_training"
    stricter = ModelRequest(
        messages=[Message.user("hi")],
        requirements=ModelRequirements(
            data_residency="de", privacy="zero_retention", vision=True, tools=True
        ),
    )
    need = need_for(stricter, tenant, task)
    assert need.regions == frozenset({"eu", "de"})
    assert need.privacy == "zero_retention"
    assert need.vision
    assert need.tools
    weaker = ModelRequest(messages=[Message.user("hi")], requirements=ModelRequirements(privacy="standard"))
    assert need_for(weaker, tenant, task).privacy == "no_training"


def test_what_an_embedding_request_needs() -> None:
    tenant = TenantPolicy(data_residency="eu")
    need = need_for_embedding(EmbeddingRequest(inputs=["a" * 40, "b" * 400], dimensions=256), tenant)
    assert need.kind == "embedding"
    assert need.input_tokens == 110
    assert need.min_context_tokens == 100
    assert need.dimensions == 256
    assert need.regions == frozenset({"eu"})
    empty = need_for_embedding(EmbeddingRequest(inputs=[]), TenantPolicy())
    assert empty.input_tokens == 0
    assert empty.min_context_tokens == 0


def test_an_embedding_input_that_is_too_long_for_a_model_filters_it() -> None:
    spec = model("embed", kind="embedding", dimensions=8, context_tokens=50)
    need = need_for_embedding(EmbeddingRequest(inputs=["x" * 400]), TenantPolicy())
    assert pick([spec], need=need).filtered == {"embed": "an input of about 100 tokens does not fit 50"}
