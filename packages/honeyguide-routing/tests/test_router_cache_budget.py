"""The router's caches, budgets and use of measured quality."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import pytest

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import BudgetExceededError
from honeyguide.core.llm import CallContext, Message, ModelRequest, ModelResponse, ToolSpec
from honeyguide.core.quality import DbQualityStore, InMemoryQualityStore, QualityScore
from honeyguide.core.scope import Scope
from honeyguide.core.step import RetryPolicy
from honeyguide.routing import (
    CallOverBudgetError,
    CascadePolicy,
    DbSpendLedger,
    InMemoryResponseCache,
    InMemorySpendLedger,
    RoutingPolicy,
    SemanticCache,
    Spend,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
    Weights,
    estimate_tokens,
    request_tokens,
)
from honeyguide.routing.testing import mock_router

SCOPE = Scope.system("tenant-a")
SMALL = {"id": "small", "price": {"input": 1.0, "output": 2.0}, "quality": 0.7, "tier": 1}
LARGE = {"id": "large", "price": {"input": 10.0, "output": 20.0}, "quality": 0.9, "tier": 3}
LABEL = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}


def ask(text: str = "What is our refund policy?", **fields: Any) -> ModelRequest:
    return ModelRequest(messages=[Message.user(text)], **fields)


async def test_an_answer_that_arrived_is_paid_for_even_when_the_call_is_cancelled() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", "this is not JSON")
    provider.hold("large")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(router.complete(ask(response_schema=LABEL), scope=SCOPE), timeout=0.05)
    provider.release()
    spent = await router.spend("tenant-a")
    assert spent["small"].calls == 1, "the answer that was turned down still cost money"
    assert "large" not in spent
    assert [call.model for call in provider.calls] == ["small", "large"]


# -- the exact cache ---------------------------------------------------------------------------


async def test_a_cache_and_a_ledger_that_are_passed_in_are_the_ones_used() -> None:
    cache, ledger = InMemoryResponseCache(max_entries=1), InMemorySpendLedger()
    router, provider = mock_router([SMALL], cache=cache, ledger=ledger)
    assert router.cache is cache, "an empty cache counts as false and must not be replaced by a default"
    assert router.ledger is ledger
    await router.complete(ask(cache="exact"), scope=SCOPE)
    await router.complete(ask("Something else", cache="exact"), scope=SCOPE)
    assert len(cache) == 1
    assert not (await router.complete(ask(cache="exact"), scope=SCOPE)).route.cache_hit
    assert len(provider.calls) == 3


async def test_a_repeated_request_is_served_from_the_cache_for_free() -> None:
    router, provider = mock_router([SMALL, LARGE])
    first = await router.complete(ask(cache="exact"), scope=SCOPE)
    again = await router.complete(ask(cache="exact"), scope=SCOPE)
    assert not first.route.cache_hit
    assert again.route.cache_hit
    assert again.content == first.content
    assert again.model == "small"
    assert again.cost_usd == 0
    assert again.usage.total == 0
    assert again.route.attempts == []
    assert len(provider.calls) == 1
    assert (await router.spend("tenant-a"))["small"].calls == 1

    # a request that does not ask for the cache does not use it
    await router.complete(ask(), scope=SCOPE)
    assert len(provider.calls) == 2


async def test_the_policy_can_turn_caching_on_for_a_task_type_and_entries_expire() -> None:
    clock = FakeClock()
    policy = RoutingPolicy(tasks={"faq": TaskPolicy(cache="exact", cache_ttl_seconds=60)})
    router, provider = mock_router([SMALL], policy=policy, clock=clock)
    await router.complete(ask(task_type="faq"), scope=SCOPE)
    clock.advance(59)
    assert (await router.complete(ask(task_type="faq"), scope=SCOPE)).route.cache_hit
    clock.advance(1)
    assert not (await router.complete(ask(task_type="faq"), scope=SCOPE)).route.cache_hit
    assert len(provider.calls) == 2


async def test_tenants_never_share_cached_answers_and_a_tenant_can_opt_out() -> None:
    policy = RoutingPolicy(
        default=TaskPolicy(cache="exact"), tenants={"private": TenantPolicy(allow_cache=False)}
    )
    router, provider = mock_router([SMALL], policy=policy)
    await router.complete(ask(), scope=SCOPE)
    other = await router.complete(ask(), scope=Scope.system("tenant-b"))
    assert not other.route.cache_hit
    for _ in range(2):
        response = await router.complete(ask(cache="exact"), scope=Scope.system("private"))
        assert not response.route.cache_hit
    assert len(provider.calls) == 4


async def test_a_pinned_call_only_gets_answers_of_its_own_model() -> None:
    router, provider = mock_router([SMALL, LARGE], policy=RoutingPolicy(default=TaskPolicy(cache="exact")))
    await router.complete(ask(), scope=SCOPE)
    pinned = await router.complete(ask(model="large"), scope=SCOPE)
    assert (pinned.model, pinned.route.cache_hit) == ("large", False)
    again = await router.complete(ask(model="large"), scope=SCOPE)
    assert (again.model, again.route.cache_hit, again.route.pinned) == ("large", True, True)
    assert len(provider.calls) == 2


async def test_only_good_final_answers_are_cached() -> None:
    router, provider = mock_router([SMALL], policy=RoutingPolicy(default=TaskPolicy(cache="exact")))
    provider.reply("small", "not json")
    request = ask(response_schema=LABEL)
    assert (await router.complete(request, scope=SCOPE)).parsed is None
    provider.reply("small", '{"label": "billing"}')
    fresh = await router.complete(request, scope=SCOPE)
    assert (fresh.route.cache_hit, fresh.parsed) == (False, {"label": "billing"})
    cached = await router.complete(request, scope=SCOPE)
    assert (cached.route.cache_hit, cached.parsed) == (True, {"label": "billing"})

    provider.reply("small", ModelResponse(finish_reason="content_filter"))
    refused = await router.complete(ask("something else"), scope=SCOPE)
    assert refused.finish_reason == "content_filter"
    assert not (await router.complete(ask("something else"), scope=SCOPE)).route.cache_hit

    provider.reply("small", ModelResponse(content="half an ans", finish_reason="length"))
    await router.complete(ask("a third thing"), scope=SCOPE)
    assert not (await router.complete(ask("a third thing"), scope=SCOPE)).route.cache_hit


async def test_changing_a_cached_answer_does_not_change_the_cache() -> None:
    router, provider = mock_router([SMALL], policy=RoutingPolicy(default=TaskPolicy(cache="exact")))
    provider.reply("small", '{"label": "billing"}')
    request = ask(response_schema=LABEL)
    first = await router.complete(request, scope=SCOPE)
    first.parsed["label"] = "changed by the caller"
    second = await router.complete(request, scope=SCOPE)
    second.parsed["label"] = "changed again"
    assert (await router.complete(request, scope=SCOPE)).parsed == {"label": "billing"}


async def test_rules_come_before_the_cache() -> None:
    router, _ = mock_router([SMALL], policy=RoutingPolicy(default=TaskPolicy(cache="exact")))
    await router.complete(ask(), scope=SCOPE)
    router.add_rule("fixed", lambda request: "by rule")
    response = await router.complete(ask(), scope=SCOPE)
    assert (response.content, response.route.rule, response.route.cache_hit) == ("by rule", "fixed", False)


# -- the semantic cache ------------------------------------------------------------------------


class WordEmbedder:
    words = ("refund", "policy", "invoice", "weather")

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
        return [[float(text.lower().count(word)) for word in self.words] for text in texts]


async def test_a_similar_wording_is_served_from_the_semantic_cache() -> None:
    router, provider = mock_router([SMALL], semantic_cache=SemanticCache(WordEmbedder(), threshold=0.9))
    first = await router.complete(ask("What is our refund policy?", cache="semantic"), scope=SCOPE)
    similar = await router.complete(ask("Tell me the refund policy", cache="semantic"), scope=SCOPE)
    assert similar.route.cache_hit
    assert similar.content == first.content
    different = await router.complete(ask("How is the weather?", cache="semantic"), scope=SCOPE)
    assert not different.route.cache_hit
    # the same wording is found by the exact cache, also by a call that only asks for that
    assert (
        await router.complete(ask("What is our refund policy?", cache="exact"), scope=SCOPE)
    ).route.cache_hit
    assert len(provider.calls) == 2


async def test_semantic_matches_stay_inside_an_account_and_a_prompt() -> None:
    router, provider = mock_router([SMALL], semantic_cache=SemanticCache(WordEmbedder(), threshold=0.9))
    await router.complete(ask("What is our refund policy?", cache="semantic"), scope=SCOPE)
    other_account = await router.complete(
        ask("Tell me the refund policy", cache="semantic"), scope=SCOPE.for_account("acct-1")
    )
    assert not other_account.route.cache_hit
    other_prompt = ModelRequest(
        messages=[Message.system("Answer for the EU."), Message.user("Tell me the refund policy")],
        cache="semantic",
    )
    assert not (await router.complete(other_prompt, scope=SCOPE)).route.cache_hit
    assert len(provider.calls) == 3


async def test_requests_with_tools_and_routers_without_a_semantic_cache_match_exactly() -> None:
    router, _ = mock_router([SMALL], semantic_cache=SemanticCache(WordEmbedder(), threshold=0.5))
    tools = [ToolSpec(name="lookup")]
    await router.complete(ask("What is our refund policy?", cache="semantic", tools=tools), scope=SCOPE)
    similar = await router.complete(
        ask("Tell me the refund policy", cache="semantic", tools=tools), scope=SCOPE
    )
    assert not similar.route.cache_hit
    same = await router.complete(
        ask("What is our refund policy?", cache="semantic", tools=tools), scope=SCOPE
    )
    assert same.route.cache_hit

    plain, _ = mock_router([SMALL])
    await plain.complete(ask("What is our refund policy?", cache="semantic"), scope=SCOPE)
    assert not (
        await plain.complete(ask("Tell me the refund policy", cache="semantic"), scope=SCOPE)
    ).route.cache_hit
    assert (
        await plain.complete(ask("What is our refund policy?", cache="semantic"), scope=SCOPE)
    ).route.cache_hit


# -- budgets -----------------------------------------------------------------------------------

CAPPED = Scope.system("capped")
# What one unscripted answer of `small` to ask() costs. The mock writes an answer of nine
# tokens whatever max_tokens says, so a call with max_tokens=1 is estimated lower than it costs.
PER_CALL = (
    request_tokens(ask()) * 1.0 + estimate_tokens("small: What is our refund policy?") * 2.0
) / 1_000_000


def budget_policy(**limit: Any) -> RoutingPolicy:
    return RoutingPolicy(tenants={"capped": TenantPolicy(budget=SpendLimit(**limit))})


async def test_a_tenant_whose_budget_is_used_up_gets_no_more_calls() -> None:
    clock = FakeClock()
    router, provider = mock_router(
        [SMALL], policy=budget_policy(max_cost_usd=2.6 * PER_CALL, window_seconds=3600), clock=clock
    )
    for _ in range(3):
        assert (await router.complete(ask(max_tokens=1), scope=CAPPED)).cost_usd == pytest.approx(PER_CALL)
    with pytest.raises(BudgetExceededError) as raised:
        await router.complete(ask(max_tokens=1), scope=CAPPED)
    assert not isinstance(raised.value, CallOverBudgetError)
    assert (raised.value.limit, raised.value.scope) == ("cost_usd", "tenant capped")
    # the third answer was longer than estimated, which took the tenant a little over the cap
    assert raised.value.used == pytest.approx(3 * PER_CALL)
    assert raised.value.allowed == pytest.approx(2.6 * PER_CALL)
    assert not RetryPolicy.is_retryable(raised.value)
    assert len(provider.calls) == 3

    # other tenants are not affected, and the window moves on
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"
    clock.advance(3700)
    assert (await router.complete(ask(max_tokens=1), scope=CAPPED)).model == "small"


async def test_a_call_that_does_not_fit_what_is_left_goes_to_a_cheaper_model_or_is_refused() -> None:
    quality_first = TaskPolicy(weights=Weights(quality=1, cost=0, latency=0, reliability=0))
    policy = RoutingPolicy(
        default=quality_first, tenants={"capped": TenantPolicy(budget=SpendLimit(max_cost_usd=0.002))}
    )
    router, provider = mock_router([SMALL, LARGE], policy=policy)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"

    # an estimated call to `large` costs about a cent with 500 expected output tokens
    response = await router.complete(ask(), scope=CAPPED)
    assert response.model == "small"
    assert response.route.filtered["large"].startswith(
        "estimated cost $0.0101 is over the remaining budget $0.0020"
    )

    with pytest.raises(CallOverBudgetError) as raised:
        await router.complete(ask(model="large"), scope=CAPPED)
    assert isinstance(raised.value, BudgetExceededError)
    assert "does not cover this call" in str(raised.value)
    assert raised.value.allowed == 0.002

    with pytest.raises(CallOverBudgetError):
        await router.complete(ask(max_tokens=100_000), scope=CAPPED)
    assert provider.calls_to("large") == 1


async def test_a_token_budget_counts_input_and_output() -> None:
    router, _ = mock_router([SMALL], policy=budget_policy(max_tokens=600))
    first = await router.complete(ask(max_tokens=50), scope=CAPPED)
    assert first.usage.total == 20
    with pytest.raises(CallOverBudgetError) as raised:
        await router.complete(ask(max_tokens=590), scope=CAPPED)
    assert raised.value.limit == "tokens"
    with pytest.raises(BudgetExceededError) as used_up:
        for _ in range(40):
            await router.complete(ask(max_tokens=10), scope=CAPPED)
    # 20 tokens are left and the next call is estimated at 21
    assert used_up.value.limit == "tokens"
    assert (used_up.value.used, used_up.value.allowed) == (580, 600)


async def test_workflows_can_have_their_own_budget() -> None:
    policy = RoutingPolicy(
        tenants={
            "capped": TenantPolicy(
                workflow_budgets={
                    "lead_assignment": SpendLimit(max_cost_usd=1.6 * PER_CALL),
                    "*": SpendLimit(max_cost_usd=0.6 * PER_CALL),
                }
            )
        }
    )
    router, _ = mock_router([SMALL], policy=policy)
    leads = CallContext(workflow="lead_assignment")
    other = CallContext(workflow="renewals")
    await router.complete(ask(max_tokens=1), scope=CAPPED, context=leads)
    await router.complete(ask(max_tokens=1), scope=CAPPED, context=leads)
    with pytest.raises(BudgetExceededError) as raised:
        await router.complete(ask(max_tokens=1), scope=CAPPED, context=leads)
    assert raised.value.scope == "workflow lead_assignment of tenant capped"

    await router.complete(ask(max_tokens=1), scope=CAPPED, context=other)
    with pytest.raises(BudgetExceededError):
        await router.complete(ask(max_tokens=1), scope=CAPPED, context=other)
    # calls outside a workflow have no workflow budget
    assert (await router.complete(ask(), scope=CAPPED)).model == "small"
    assert (await router.complete(ask(), scope=CAPPED, context=CallContext())).model == "small"


async def test_every_paid_answer_is_recorded_also_the_ones_that_were_turned_down() -> None:
    policy = RoutingPolicy(default=TaskPolicy(cascade=CascadePolicy()))
    router, provider = mock_router([SMALL, LARGE], policy=policy)
    provider.reply("small", "not json")
    provider.reply("large", '{"label": "billing"}')
    response = await router.complete(
        ask(response_schema=LABEL), scope=SCOPE, context=CallContext(workflow="triage")
    )
    spend = await router.spend("tenant-a")
    assert set(spend) == {"small", "large"}
    assert spend["small"].calls == spend["large"].calls == 1
    assert spend["small"].cost_usd + spend["large"].cost_usd == pytest.approx(response.cost_usd)
    assert spend["small"].tokens + spend["large"].tokens == response.usage.total
    by_workflow = await router.ledger.spent(tenant_id="tenant-a", since=0.0, workflow="triage")
    assert by_workflow.calls == 2
    assert await router.spend("someone-else") == {}


async def test_workers_that_share_a_database_share_a_budget(routing_db: Database) -> None:
    clock = FakeClock()
    policy = budget_policy(max_cost_usd=1.6 * PER_CALL)
    first, _ = mock_router([SMALL], policy=policy, clock=clock, ledger=DbSpendLedger(routing_db))
    second, _ = mock_router([SMALL], policy=policy, clock=clock, ledger=DbSpendLedger(routing_db))
    await first.complete(ask(max_tokens=1), scope=CAPPED)
    await second.complete(ask(max_tokens=1), scope=CAPPED)
    for router in (first, second):
        with pytest.raises(BudgetExceededError):
            await router.complete(ask(max_tokens=1), scope=CAPPED)
    spent = (await first.spend("capped"))["small"]
    assert spent.cost_usd == pytest.approx(2 * PER_CALL)
    assert (spent.tokens, spent.calls) == (2 * (request_tokens(ask()) + 9), 2)


class BrokenLedger(InMemorySpendLedger):
    def __init__(self, *, reads: bool, writes: bool) -> None:
        super().__init__()
        self._reads, self._writes = reads, writes

    async def record(self, **fields: Any) -> None:
        if self._writes:
            raise ConnectionError("ledger down")
        await super().record(**fields)

    async def spent(self, **fields: Any) -> Spend:
        if self._reads:
            raise ConnectionError("ledger down")
        return await super().spent(**fields)


async def test_an_answer_is_not_lost_when_its_cost_cannot_be_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router, _ = mock_router([SMALL], ledger=BrokenLedger(reads=False, writes=True))
    with caplog.at_level(logging.WARNING, logger="honeyguide.routing"):
        response = await router.complete(ask(), scope=SCOPE)
    assert response.content
    assert "could not record the spending of a call to small" in caplog.text


async def test_a_budget_that_cannot_be_read_stops_the_call() -> None:
    router, provider = mock_router(
        [SMALL], policy=budget_policy(max_cost_usd=1), ledger=BrokenLedger(reads=True, writes=False)
    )
    with pytest.raises(ConnectionError):
        await router.complete(ask(), scope=CAPPED)
    assert provider.calls == []
    # tenants without a budget do not need the ledger to be readable
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


async def test_explain_reports_a_budget_that_is_used_up() -> None:
    router, _ = mock_router([SMALL, LARGE], policy=budget_policy(max_cost_usd=0.6 * PER_CALL))
    await router.complete(ask(max_tokens=1), scope=CAPPED)
    info = await router.explain(ask(), scope=CAPPED)
    assert info.candidates == []
    assert set(info.filtered) == {"small", "large"}
    assert info.filtered["small"].startswith("tenant capped budget exceeded: cost_usd used")


# -- measured quality --------------------------------------------------------------------------

QUALITY_ONLY = TaskPolicy(weights=Weights(quality=1, cost=0, latency=0, reliability=0))


async def test_evaluation_results_decide_the_quality_term() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    router, _ = mock_router(
        [SMALL, LARGE],
        quality=store,
        clock=clock,
        policy=RoutingPolicy(default=QUALITY_ONLY, quality_ttl_seconds=0),
    )
    assert (await router.complete(ask(task_type="triage"), scope=SCOPE)).model == "large"

    await store.record(task_type="triage", model="small", passes=196, runs=200)
    await store.record(task_type="triage", model="large", passes=150, runs=200)
    response = await router.complete(ask(task_type="triage"), scope=SCOPE)
    assert response.model == "small"
    assert response.route.scores["small"] == pytest.approx(
        QualityScore(model="small", task_type="triage", passes=196, runs=200).lower_bound, abs=1e-4
    )
    # scores are kept per task type
    assert (await router.complete(ask(task_type="other"), scope=SCOPE)).model == "large"


async def test_a_quality_gate_on_measured_scores_picks_the_cheapest_model_that_passes() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    policy = RoutingPolicy(
        tasks={"triage": TaskPolicy(min_quality=0.9, require_measured=True, min_runs=50)},
        quality_ttl_seconds=0,
    )
    router, _ = mock_router([SMALL, LARGE], quality=store, clock=clock, policy=policy)
    request = ask(task_type="triage")
    with pytest.raises(Exception, match="not measured on this task type"):
        await router.complete(request, scope=SCOPE)

    await store.record(task_type="triage", model="large", passes=198, runs=200)
    await store.record(task_type="triage", model="small", passes=30, runs=30)
    response = await router.complete(request, scope=SCOPE)
    assert response.model == "large"
    assert response.route.filtered == {"small": "not measured on this task type"}

    await store.record(task_type="triage", model="small", passes=168, runs=170)
    assert (await router.complete(request, scope=SCOPE)).model == "small"

    await store.record(task_type="triage", model="small", passes=0, runs=100)
    dropped = await router.complete(request, scope=SCOPE)
    assert dropped.model == "large"
    assert dropped.route.filtered["small"].startswith("measured quality 0.6")


async def test_scores_are_read_again_after_the_ttl_or_on_request() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    policy = RoutingPolicy(default=QUALITY_ONLY, quality_ttl_seconds=30)
    router, _ = mock_router([SMALL, LARGE], quality=store, clock=clock, policy=policy)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"
    await store.record(task_type="default", model="small", passes=500, runs=500)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large", "still the scores held in memory"
    clock.advance(30)
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"

    await store.record(task_type="default", model="small", passes=0, runs=5000)
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"
    router.refresh_quality()
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"


async def test_a_tenants_own_measurements_count_for_that_tenant_only() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    router, _ = mock_router(
        [SMALL, LARGE],
        quality=store,
        clock=clock,
        policy=RoutingPolicy(default=QUALITY_ONLY, quality_ttl_seconds=0),
    )
    await store.record(task_type="default", model="small", passes=400, runs=400, tenant_id="acme")
    assert (await router.complete(ask(), scope=Scope.system("acme"))).model == "small"
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"


async def test_old_measurements_can_be_left_out() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    policy = RoutingPolicy(default=QUALITY_ONLY, quality_ttl_seconds=0, quality_window_seconds=86_400)
    router, _ = mock_router([SMALL, LARGE], quality=store, clock=clock, policy=policy)
    await store.record(task_type="default", model="small", passes=400, runs=400)
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"
    clock.advance(86_401)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"


async def test_quality_scores_come_from_the_database_too(routing_db: Database) -> None:
    clock = FakeClock()
    store = DbQualityStore(routing_db, clock)
    await store.record(task_type="default", model="small", passes=400, runs=400)
    router, _ = mock_router(
        [SMALL, LARGE], quality=store, clock=clock, policy=RoutingPolicy(default=QUALITY_ONLY)
    )
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


async def test_routing_goes_on_with_the_last_scores_when_the_store_cannot_be_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Flaky(InMemoryQualityStore):
        broken = False

        async def scores(self, task_type: str, **filters: Any) -> dict[str, QualityScore]:
            if self.broken:
                raise ConnectionError("store down")
            return await super().scores(task_type, **filters)

    clock = FakeClock()
    store = Flaky(clock)
    await store.record(task_type="default", model="small", passes=400, runs=400)
    policy = RoutingPolicy(default=QUALITY_ONLY, quality_ttl_seconds=0)
    router, _ = mock_router([SMALL, LARGE], quality=store, clock=clock, policy=policy)
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"
    store.broken = True
    with caplog.at_level(logging.WARNING, logger="honeyguide.routing"):
        assert (await router.complete(ask(), scope=SCOPE)).model == "small"
        # a task type that was never read falls back to the catalog's figures
        assert (await router.complete(ask(task_type="never_read"), scope=SCOPE)).model == "large"
    assert "could not read quality scores" in caplog.text
