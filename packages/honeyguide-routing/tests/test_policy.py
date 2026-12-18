"""Routing policy: how the levels of settings combine."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from honeyguide.routing import (
    CascadePolicy,
    HedgePolicy,
    RoutingPolicy,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
    Weights,
)


def test_an_empty_policy_has_working_defaults() -> None:
    task = RoutingPolicy().task("anything", "tenant-a")
    assert task.weights == Weights()
    assert task.models is None
    assert task.min_quality is None
    assert task.require_measured is False
    assert task.min_runs == 1
    assert task.max_attempts == 3
    assert task.timeout_seconds == 120.0
    assert task.expected_output_tokens == 500
    assert task.hedge is None
    assert task.cascade is None
    assert task.cache == "off"
    assert task.cache_ttl_seconds == 3600.0
    assert task.on_invalid_output == "return"
    assert task.on_refusal == "return"
    assert task.pinned_fallback is False


def test_settings_merge_from_the_general_default_down_to_the_tenants_task() -> None:
    policy = RoutingPolicy(
        default=TaskPolicy(max_attempts=2, timeout_seconds=30, cache="exact"),
        tasks={"summary": TaskPolicy(min_quality=0.8, timeout_seconds=60)},
        tenants={
            "acme": TenantPolicy(
                default=TaskPolicy(max_attempts=5),
                tasks={"summary": TaskPolicy(min_quality=0.9, hedge=HedgePolicy(delay_ms=200))},
            )
        },
    )
    general = policy.task("other", "someone")
    assert (general.max_attempts, general.timeout_seconds, general.cache) == (2, 30, "exact")
    assert general.min_quality is None

    summary = policy.task("summary", "someone")
    assert (summary.max_attempts, summary.timeout_seconds, summary.min_quality) == (2, 60, 0.8)

    acme_other = policy.task("other", "acme")
    assert (acme_other.max_attempts, acme_other.timeout_seconds) == (5, 30)

    acme_summary = policy.task("summary", "acme")
    assert acme_summary.max_attempts == 5
    assert acme_summary.timeout_seconds == 60
    assert acme_summary.min_quality == 0.9
    assert acme_summary.hedge == HedgePolicy(delay_ms=200)
    assert acme_summary.cache == "exact"


def test_a_false_value_at_a_lower_level_overrides_a_true_one_above() -> None:
    policy = RoutingPolicy(
        default=TaskPolicy(require_measured=True, pinned_fallback=True),
        tasks={"draft": TaskPolicy(require_measured=False)},
    )
    assert policy.task("draft", "t").require_measured is False
    assert policy.task("draft", "t").pinned_fallback is True
    assert policy.task("other", "t").require_measured is True


def test_a_tenant_without_an_entry_gets_the_tenant_default() -> None:
    policy = RoutingPolicy(
        tenant_default=TenantPolicy(privacy="no_training"),
        tenants={"acme": TenantPolicy(data_residency="eu")},
    )
    assert policy.tenant("unknown").privacy == "no_training"
    assert policy.tenant("acme").data_residency == "eu"
    assert policy.tenant("acme").privacy == "standard"


def test_workflow_budgets_fall_back_to_the_star_entry() -> None:
    cap, wide = SpendLimit(max_cost_usd=1), SpendLimit(max_cost_usd=10)
    policy = RoutingPolicy(
        tenants={"acme": TenantPolicy(workflow_budgets={"lead_assignment": cap, "*": wide})}
    )
    assert policy.workflow_budget("acme", "lead_assignment") == cap
    assert policy.workflow_budget("acme", "something_else") == wide
    assert policy.workflow_budget("acme", None) is None
    assert policy.workflow_budget("other", "lead_assignment") is None


def test_policies_reject_values_that_make_no_sense() -> None:
    with pytest.raises(ValidationError):
        TaskPolicy(max_attempts=0)
    with pytest.raises(ValidationError):
        TaskPolicy(min_quality=1.5)
    with pytest.raises(ValidationError):
        Weights(cost=-1)
    with pytest.raises(ValidationError):
        SpendLimit(window_seconds=0)
    with pytest.raises(ValidationError):
        RoutingPolicy.model_validate({"taks": {}})


def test_a_policy_can_be_read_from_plain_data() -> None:
    policy = RoutingPolicy.model_validate(
        {
            "default": {"max_attempts": 2},
            "tasks": {"summary": {"cascade": {"models": ["small", "large"]}, "weights": {"cost": 1.0}}},
            "tenants": {
                "acme": {"budget": {"max_cost_usd": 50, "window_seconds": 3600}, "deny_models": ["large"]}
            },
        }
    )
    summary = policy.task("summary", "acme")
    assert summary.cascade == CascadePolicy(models=("small", "large"))
    assert summary.weights.cost == 1.0
    assert summary.weights.quality == 1.0
    assert policy.tenant("acme").budget == SpendLimit(max_cost_usd=50, window_seconds=3600)
    assert policy.tenant("acme").deny_models == ("large",)
