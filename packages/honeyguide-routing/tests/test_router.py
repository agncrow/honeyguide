"""The router: choosing a model, falling back, and saying what happened."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from honeyguide.core.breaker import BreakerConfig, BreakerState
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError, PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import (
    CallContext,
    Message,
    ModelGateway,
    ModelRequest,
    ModelResponse,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from honeyguide.core.scope import Scope
from honeyguide.core.step import RetryPolicy
from honeyguide.routing import (
    AllModelsFailedError,
    BaseProvider,
    CascadePolicy,
    HedgePolicy,
    InvalidOutputError,
    MockProvider,
    ModelCatalog,
    ModelSpec,
    ModelsRateLimitedError,
    ModelsUnavailableError,
    NoRouteError,
    Pricing,
    ProviderAccessError,
    Router,
    RoutingPolicy,
    TaskPolicy,
    TenantPolicy,
    Weights,
    request_tokens,
)
from honeyguide.routing.testing import mock_router

SCOPE = Scope.system("tenant-a")
SMALL = {"id": "small", "price": {"input": 1.0, "output": 2.0}, "quality": 0.7, "tier": 1}
MEDIUM = {"id": "medium", "price": {"input": 3.0, "output": 6.0}, "quality": 0.8, "tier": 2}
LARGE = {"id": "large", "price": {"input": 10.0, "output": 20.0}, "quality": 0.9, "tier": 3}
LABEL = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}


def ask(text: str = "Is the invoice paid?", **fields: Any) -> ModelRequest:
    return ModelRequest(messages=[Message.user(text)], **fields)


def outcomes(response: ModelResponse) -> list[tuple[str, str]]:
    return [(attempt.model, attempt.outcome) for attempt in response.route.attempts]


def policy_for(**task: Any) -> RoutingPolicy:
    return RoutingPolicy(default=TaskPolicy(**task))


# -- choosing ----------------------------------------------------------------------------------


async def test_the_best_scoring_model_answers_and_the_route_says_why() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.latency("small", 250)
    response = await router.complete(ask(), scope=SCOPE)

    assert response.content == "small: Is the invoice paid?"
    assert (response.model, response.provider) == ("small", "mock")
    assert response.usage == TokenUsage(input_tokens=9, output_tokens=7)
    assert response.cost_usd == pytest.approx((9 * 1.0 + 7 * 2.0) / 1_000_000)
    assert response.latency_ms == pytest.approx(250)

    route = response.route
    assert route.candidates == ["small", "large"]
    assert set(route.scores) == {"small", "large"}
    assert route.scores["small"] > route.scores["large"]
    assert outcomes(response) == [("small", "ok")]
    assert route.attempts[0].latency_ms == pytest.approx(250)
    assert route.filtered == {}
    assert not (route.cache_hit or route.pinned or route.hedged or route.escalated)
    assert route.rule is None
    assert provider.calls_to("large") == 0
    assert isinstance(router, ModelGateway)


async def test_weights_can_prefer_quality_over_price() -> None:
    policy = policy_for(weights=Weights(quality=1, cost=0.05, latency=0, reliability=0))
    router, _ = mock_router([SMALL, LARGE], policy=policy)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"


async def test_a_request_no_model_can_serve_is_refused_with_the_reasons() -> None:
    router, provider = mock_router([{**SMALL, "tools": False}, {**LARGE, "context_tokens": 100}])
    request = ask("x" * 400, tools=[ToolSpec(name="lookup")])
    with pytest.raises(NoRouteError) as raised:
        await router.complete(request, scope=SCOPE)
    assert raised.value.filtered == {
        "small": "cannot call tools",
        "large": "needs about 615 tokens of context, has 100",
    }
    assert "no model can serve task type 'default' for tenant 'tenant-a'" in str(raised.value)
    assert "small: cannot call tools" in str(raised.value)
    assert provider.calls == []
    assert not RetryPolicy.is_retryable(raised.value)


async def test_tenant_rules_apply_whatever_the_request_asks() -> None:
    policy = RoutingPolicy(
        tenants={
            "eu-bank": TenantPolicy(data_residency="eu", privacy="zero_retention", deny_models=("large",))
        }
    )
    router, _ = mock_router(
        [
            SMALL,
            {**MEDIUM, "regions": ["eu"], "privacy": "zero_retention"},
            {**LARGE, "regions": ["eu"], "privacy": "zero_retention"},
        ],
        policy=policy,
    )
    response = await router.complete(ask(), scope=Scope.system("eu-bank"))
    assert response.model == "medium"
    assert response.route.filtered == {"small": "does not keep data in eu", "large": "denied for the tenant"}
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


# -- failures and fallback ---------------------------------------------------------------------


async def test_a_failing_model_is_replaced_by_the_next_one() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", TransientError("503 from upstream"))
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "large"
    assert outcomes(response) == [("small", "error"), ("large", "ok")]
    assert response.route.attempts[0].error == "503 from upstream"
    assert response.cost_usd == pytest.approx((9 * 10.0 + 7 * 20.0) / 1_000_000)


async def test_an_error_nobody_expected_counts_as_a_failure_of_that_model() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", KeyError("choices"))
    response = await router.complete(ask(), scope=SCOPE)
    assert outcomes(response) == [("small", "error"), ("large", "ok")]
    assert router.stats()["small"].failures == 1


async def test_when_every_model_fails_for_a_passing_reason_the_error_can_be_retried() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", TransientError("down"))
    provider.fail("large", ConnectionError("reset"))
    with pytest.raises(ModelsUnavailableError) as raised:
        await router.complete(ask(), scope=SCOPE)
    assert [(a.model, a.outcome) for a in raised.value.attempts] == [("small", "error"), ("large", "error")]
    assert "small: error (down)" in str(raised.value)
    assert RetryPolicy.is_retryable(raised.value)


async def test_when_every_model_rejects_the_request_the_error_is_final() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", PermanentError("prompt too long"))
    provider.fail("large", PermanentError("prompt too long"))
    with pytest.raises(AllModelsFailedError) as raised:
        await router.complete(ask(), scope=SCOPE)
    assert len(raised.value.attempts) == 2
    assert not RetryPolicy.is_retryable(raised.value)
    # a rejected request says nothing about the health of the provider
    assert router.stats()["small"].failures == 0
    assert router.stats()["small"].reliability == 1.0


async def test_a_provider_that_refuses_the_account_counts_against_the_model() -> None:
    router, provider = mock_router([SMALL, LARGE], breaker=BreakerConfig(failure_threshold=2))
    provider.fail("small", ProviderAccessError("invalid api key"), times=None)
    for _ in range(2):
        assert outcomes(await router.complete(ask(), scope=SCOPE)) == [("small", "error"), ("large", "ok")]
    assert outcomes(await router.complete(ask(), scope=SCOPE)) == [("small", "circuit_open"), ("large", "ok")]
    provider.fail("large", ProviderAccessError("invalid api key"))
    with pytest.raises(ModelsUnavailableError):
        await router.complete(ask(), scope=SCOPE)


async def test_at_most_max_attempts_models_are_called() -> None:
    router, provider = mock_router([SMALL, MEDIUM, LARGE], policy=policy_for(max_attempts=2))
    for model in ("small", "medium", "large"):
        provider.fail(model, TransientError("down"), times=None)
    with pytest.raises(ModelsUnavailableError) as raised:
        await router.complete(ask(), scope=SCOPE)
    assert [attempt.model for attempt in raised.value.attempts] == ["small", "medium"]
    assert provider.calls_to("large") == 0


async def test_a_model_that_hangs_is_given_up_on_after_the_timeout() -> None:
    router, provider = mock_router([SMALL, LARGE], policy=policy_for(timeout_seconds=0.05))
    provider.hold("small")
    response = await router.complete(ask(), scope=SCOPE)
    assert outcomes(response) == [("small", "timeout"), ("large", "ok")]
    assert response.route.attempts[0].error == "no answer within 0.05s"
    assert router.stats()["small"].failures == 1
    provider.release()


# -- rate limits and circuit breakers -----------------------------------------------------------


async def test_a_rate_limited_model_is_set_aside_for_as_long_as_the_provider_says() -> None:
    clock = FakeClock()
    router, provider = mock_router([SMALL, LARGE], clock=clock)
    provider.fail("small", RateLimitedError("slow down", retry_after=30))

    first = await router.complete(ask(), scope=SCOPE)
    assert outcomes(first) == [("small", "rate_limited"), ("large", "ok")]

    second = await router.complete(ask(), scope=SCOPE)
    assert outcomes(second) == [("small", "skipped"), ("large", "ok")]
    assert second.route.attempts[0].error == "rate limited, 30s of cool-down left"
    assert provider.calls_to("small") == 1
    assert router.stats()["small"].cooldown_seconds == 30

    clock.advance(30)
    assert outcomes(await router.complete(ask(), scope=SCOPE)) == [("small", "ok")]


async def test_when_every_model_is_rate_limited_the_error_says_how_long_to_wait() -> None:
    clock = FakeClock()
    router, provider = mock_router([SMALL, LARGE], clock=clock)
    provider.fail("small", RateLimitedError(retry_after=40))
    provider.fail("large", RateLimitedError(retry_after=15))
    with pytest.raises(ModelsRateLimitedError) as raised:
        await router.complete(ask(), scope=SCOPE)
    assert raised.value.retry_after == 15
    assert RetryPolicy.is_retryable(raised.value)

    clock.advance(5)
    with pytest.raises(ModelsRateLimitedError) as again:
        await router.complete(ask(), scope=SCOPE)
    assert again.value.retry_after == 10
    assert [attempt.outcome for attempt in again.value.attempts] == ["skipped", "skipped"]
    assert len(provider.calls) == 2


async def test_models_passed_over_do_not_use_up_attempts() -> None:
    router, provider = mock_router([SMALL, MEDIUM, LARGE], policy=policy_for(max_attempts=2))
    provider.fail("small", RateLimitedError(retry_after=60))
    await router.complete(ask(), scope=SCOPE)
    provider.fail("medium", TransientError("down"))
    response = await router.complete(ask(), scope=SCOPE)
    assert outcomes(response) == [("small", "skipped"), ("medium", "error"), ("large", "ok")]


async def test_repeated_failures_open_the_breaker_and_one_trial_call_closes_it() -> None:
    clock = FakeClock()
    breaker = BreakerConfig(failure_threshold=2, cooldown_seconds=30)
    router, provider = mock_router([SMALL, LARGE], clock=clock, breaker=breaker)
    provider.fail("small", TransientError("down"), times=2)
    for _ in range(2):
        await router.complete(ask(), scope=SCOPE)
    assert router.stats()["small"].breaker is BreakerState.OPEN

    during = await router.complete(ask(), scope=SCOPE)
    assert outcomes(during) == [("small", "circuit_open"), ("large", "ok")]
    assert "next trial in 30s" in during.route.attempts[0].error
    assert provider.calls_to("small") == 2

    clock.advance(30)
    assert outcomes(await router.complete(ask(), scope=SCOPE)) == [("small", "ok")]
    assert router.stats()["small"].breaker is BreakerState.CLOSED


async def test_when_every_breaker_is_open_the_error_says_when_to_try_again() -> None:
    clock = FakeClock()
    breaker = BreakerConfig(failure_threshold=1, cooldown_seconds=30)
    router, provider = mock_router([SMALL, LARGE], clock=clock, breaker=breaker)
    provider.fail("small", TransientError("down"))
    provider.fail("large", TransientError("down"))
    with pytest.raises(ModelsUnavailableError):
        await router.complete(ask(), scope=SCOPE)
    clock.advance(10)
    with pytest.raises(ModelsUnavailableError) as raised:
        await router.complete(ask(), scope=SCOPE)
    assert [attempt.outcome for attempt in raised.value.attempts] == ["circuit_open", "circuit_open"]
    assert raised.value.retry_after == pytest.approx(20)


async def test_reliability_lowers_the_score_of_a_model_that_keeps_failing() -> None:
    policy = policy_for(weights=Weights(quality=0, cost=0, latency=0, reliability=1))
    router, provider = mock_router(
        [SMALL, LARGE], policy=policy, breaker=BreakerConfig(failure_threshold=100)
    )
    provider.fail("small", TransientError("down"), times=3)
    for _ in range(3):
        await router.complete(ask(), scope=SCOPE)
    info = await router.explain(ask(), scope=SCOPE)
    assert info.candidates == ["large", "small"]
    # after its first failure the model was no longer the first choice, so it failed only once
    assert provider.calls_to("small") == 1
    assert info.scores == {"large": 1.0, "small": 0.5}


async def test_a_model_that_failed_gets_another_chance_once_the_failure_is_old() -> None:
    clock = FakeClock()
    policy = policy_for(weights=Weights(quality=0, cost=0, latency=0, reliability=1))
    router, provider = mock_router(
        [SMALL, LARGE],
        clock=clock,
        policy=policy,
        breaker=BreakerConfig(failure_threshold=100),
        health_seconds=120,
    )
    provider.fail("small", TransientError("down"), times=1)
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"
    assert (await router.explain(ask(), scope=SCOPE)).candidates == ["large", "small"]

    clock.advance(119)
    assert (await router.complete(ask("Again?"), scope=SCOPE)).model == "large"
    clock.advance(2)
    # the failure is more than two minutes old: equal scores, and the cheaper model goes first again
    info = await router.explain(ask(), scope=SCOPE)
    assert info.candidates == ["small", "large"]
    assert info.scores == {"small": 1.0, "large": 1.0}
    assert (await router.complete(ask("And now?"), scope=SCOPE)).model == "small"


# -- structured output -------------------------------------------------------------------------


async def test_an_answer_that_fits_the_schema_is_parsed() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply(
        "small", '{"label": "billing"}', '```json\n{"label": "fenced"}\n```', 'Sure: {"label": "prose"}'
    )
    request = ask(response_schema=LABEL)
    assert (await router.complete(request, scope=SCOPE)).parsed == {"label": "billing"}
    assert (await router.complete(request, scope=SCOPE)).parsed == {"label": "fenced"}
    assert (await router.complete(request, scope=SCOPE)).parsed == {"label": "prose"}
    assert provider.calls_to("large") == 0


async def test_an_answer_that_does_not_fit_sends_the_request_to_the_next_model() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", '{"label": 7}')
    provider.reply("large", '{"label": "billing"}')
    request = ask(response_schema=LABEL)
    response = await router.complete(request, scope=SCOPE)
    assert response.model == "large"
    assert response.parsed == {"label": "billing"}
    assert outcomes(response) == [("small", "invalid_output"), ("large", "ok")]
    assert "label" in response.route.attempts[0].error
    # both answers were paid for
    sent = request_tokens(request)
    assert response.usage == TokenUsage(input_tokens=2 * sent, output_tokens=3 + 5)
    small_cost = (sent * 1.0 + 3 * 2.0) / 1_000_000
    large_cost = (sent * 10.0 + 5 * 20.0) / 1_000_000
    assert response.cost_usd == pytest.approx(small_cost + large_cost)
    assert not response.route.escalated


async def test_when_no_answer_fits_the_last_one_comes_back_unparsed() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", "no json here")
    provider.reply("large", '{"wrong": true}')
    response = await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert response.model == "large"
    assert response.content == '{"wrong": true}'
    assert response.parsed is None
    assert outcomes(response) == [("small", "invalid_output"), ("large", "invalid_output")]
    assert response.route.attempts[0].error == "the answer is not JSON"


async def test_the_policy_can_ask_for_an_error_instead() -> None:
    router, provider = mock_router([SMALL], policy=policy_for(on_invalid_output="raise"))
    provider.reply("small", '{"label": 7}')
    with pytest.raises(InvalidOutputError) as raised:
        await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert raised.value.model == "small"
    assert raised.value.errors
    assert [attempt.outcome for attempt in raised.value.attempts] == ["invalid_output"]
    assert not RetryPolicy.is_retryable(raised.value)


async def test_structured_data_an_adapter_parsed_is_checked_too() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", ModelResponse(content="{}", parsed={"label": 7}))
    provider.reply("large", ModelResponse(content="{}", parsed={"label": "ok"}))
    response = await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert outcomes(response) == [("small", "invalid_output"), ("large", "ok")]
    assert response.parsed == {"label": "ok"}


async def test_tool_calls_and_cut_off_answers_are_not_held_to_the_schema() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", ModelResponse(tool_calls=[ToolCall(id="c1", name="lookup")]))
    wants_tool = await router.complete(
        ask(response_schema=LABEL, tools=[ToolSpec(name="lookup")]), scope=SCOPE
    )
    assert outcomes(wants_tool) == [("small", "ok")]
    assert wants_tool.finish_reason == "tool_calls"
    assert wants_tool.parsed is None

    provider.reply("small", ModelResponse(content='{"label": "bil', finish_reason="length"))
    cut_off = await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert outcomes(cut_off) == [("small", "ok")]
    assert cut_off.finish_reason == "length"


# -- output checks -----------------------------------------------------------------------------


async def test_a_check_can_turn_an_answer_down() -> None:
    router, provider = mock_router([SMALL, LARGE])
    seen: list[str] = []

    @router.check("summary")
    def cites_a_source(request: ModelRequest, response: ModelResponse) -> bool | str:
        seen.append(response.model)
        return "[" in response.content or "the summary cites no source"

    provider.reply("small", "Revenue grew.")
    provider.reply("large", "Revenue grew [q3-report].")
    response = await router.complete(ask(task_type="summary"), scope=SCOPE)
    assert response.model == "large"
    assert outcomes(response) == [("small", "invalid_output"), ("large", "ok")]
    assert response.route.attempts[0].error == "check cites_a_source: the summary cites no source"
    assert seen == ["small", "large"]

    # other task types are not checked
    provider.reply("small", "No source here.")
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


async def test_a_check_may_be_a_coroutine_and_may_just_say_no() -> None:
    router, provider = mock_router([SMALL, LARGE])

    async def long_enough(request: ModelRequest, response: ModelResponse) -> bool:
        await asyncio.sleep(0)
        return len(response.content) > 10

    router.add_check("summary", long_enough, name="length")
    provider.reply("small", "Short.")
    response = await router.complete(ask(task_type="summary"), scope=SCOPE)
    assert response.route.attempts[0].error == "check length turned the answer down"
    assert response.model == "large"


async def test_a_check_sees_the_parsed_output_and_runs_after_the_schema() -> None:
    router, provider = mock_router([SMALL, LARGE])
    labels: list[Any] = []

    @router.check("default")
    def known_label(request: ModelRequest, response: ModelResponse) -> bool:
        labels.append(response.parsed)
        return response.parsed["label"] in ("billing", "support")

    provider.reply("small", "not json", '{"label": "other"}')
    provider.reply("large", '{"label": "billing"}', '{"label": "nonsense"}')
    first = await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert outcomes(first) == [("small", "invalid_output"), ("large", "ok")]
    assert labels == [{"label": "billing"}]

    # the last answer is returned even when the check turned it down, and it keeps its parsed value
    second = await router.complete(ask(response_schema=LABEL), scope=SCOPE)
    assert outcomes(second) == [("small", "invalid_output"), ("large", "invalid_output")]
    assert second.parsed == {"label": "nonsense"}


async def test_checks_do_not_run_on_tool_calls() -> None:
    router, provider = mock_router([SMALL])
    router.add_check("default", lambda request, response: False)
    provider.reply("small", ModelResponse(tool_calls=[ToolCall(id="c1", name="lookup")]))
    assert outcomes(await router.complete(ask(tools=[ToolSpec(name="lookup")]), scope=SCOPE)) == [
        ("small", "ok")
    ]


# -- refusals ----------------------------------------------------------------------------------


async def test_a_refusal_is_returned_unless_the_policy_says_to_try_another_model() -> None:
    refusal = ModelResponse(finish_reason="content_filter")
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", refusal)
    returned = await router.complete(ask(), scope=SCOPE)
    assert returned.finish_reason == "content_filter"
    assert outcomes(returned) == [("small", "ok")]

    router, provider = mock_router([SMALL, LARGE], policy=policy_for(on_refusal="fallback"))
    provider.reply("small", refusal)
    moved_on = await router.complete(ask(), scope=SCOPE)
    assert moved_on.model == "large"
    assert outcomes(moved_on) == [("small", "refused"), ("large", "ok")]

    provider.reply("small", refusal)
    provider.reply("large", refusal)
    both = await router.complete(ask(), scope=SCOPE)
    assert both.finish_reason == "content_filter"
    assert outcomes(both) == [("small", "refused"), ("large", "refused")]


# -- cascades ----------------------------------------------------------------------------------


async def test_a_cascade_starts_small_and_escalates_when_the_answer_is_not_accepted() -> None:
    policy = RoutingPolicy(tasks={"extract": TaskPolicy(cascade=CascadePolicy())})
    router, provider = mock_router([{**LARGE, "quality": 0.99}, MEDIUM, SMALL], policy=policy)
    provider.reply("small", "I am not sure.")
    provider.reply("medium", '{"label": "billing"}')
    response = await router.complete(ask(task_type="extract", response_schema=LABEL), scope=SCOPE)
    assert response.route.candidates == ["small", "medium", "large"]
    assert response.model == "medium"
    assert response.route.escalated
    assert outcomes(response) == [("small", "invalid_output"), ("medium", "ok")]
    assert provider.calls_to("large") == 0

    provider.reply("small", '{"label": "billing"}')
    direct = await router.complete(ask(task_type="extract", response_schema=LABEL), scope=SCOPE)
    assert direct.model == "small"
    assert not direct.route.escalated

    # other task types are routed by score
    assert (await router.complete(ask(), scope=SCOPE)).route.candidates[0] != "medium"


async def test_a_cascade_can_name_its_ladder_and_use_a_check() -> None:
    policy = RoutingPolicy(tasks={"summary": TaskPolicy(cascade=CascadePolicy(models=("small", "large")))})
    router, provider = mock_router([SMALL, MEDIUM, LARGE], policy=policy)
    router.add_check("summary", lambda request, response: len(response.content) >= 20, name="long_enough")
    provider.reply("small", "Too short.")
    provider.reply("large", "A summary that is long enough.")
    response = await router.complete(ask(task_type="summary"), scope=SCOPE)
    assert response.route.candidates == ["small", "large"]
    assert response.route.filtered == {"medium": "not on the cascade's list of models"}
    assert response.model == "large"
    assert response.route.escalated


async def test_a_failure_in_a_cascade_is_a_fallback_not_an_escalation() -> None:
    policy = policy_for(cascade=CascadePolicy())
    router, provider = mock_router([SMALL, LARGE], policy=policy)
    provider.fail("small", TransientError("down"))
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "large"
    assert not response.route.escalated


# -- hedging -----------------------------------------------------------------------------------


def two_providers(policy: RoutingPolicy, **settings: Any) -> tuple[Router, MockProvider, MockProvider]:
    clock = FakeClock()
    first, second = MockProvider("one", clock=clock), MockProvider("two", clock=clock)
    catalog = ModelCatalog(
        [
            ModelSpec(id="fast", provider="one", price=Pricing(input=1, output=2), quality=0.9),
            ModelSpec(id="backup", provider="two", price=Pricing(input=1, output=2), quality=0.8),
            ModelSpec(id="sibling", provider="one", price=Pricing(input=1, output=2), quality=0.85),
        ]
    )
    return Router(catalog, [first, second], policy=policy, clock=clock, **settings), first, second


HEDGED = policy_for(hedge=HedgePolicy(delay_ms=5))


async def test_a_slow_call_is_also_sent_to_a_second_provider_and_the_first_answer_wins() -> None:
    router, one, _ = two_providers(HEDGED)
    one.hold("fast")
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "backup"
    assert response.route.hedged
    assert response.route.candidates == ["fast", "sibling", "backup"]
    assert [(a.model, a.outcome, a.error) for a in response.route.attempts] == [
        ("backup", "ok", ""),
        ("fast", "skipped", "cancelled: the other model answered first"),
    ]
    assert one.calls_to("sibling") == 0, "the hedge goes to another provider"
    # the cancelled call does not count against the slow model
    assert router.stats()["fast"].failures == 0
    one.release()


async def test_a_fast_answer_is_not_hedged() -> None:
    router, _, two = two_providers(HEDGED)
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "fast"
    assert not response.route.hedged
    assert two.calls == []


async def test_if_the_first_model_fails_after_the_hedge_started_the_second_still_answers() -> None:
    router, one, two = two_providers(HEDGED)
    gate = asyncio.Event()

    async def fail_later(request: ModelRequest, model: ModelSpec) -> str:
        await gate.wait()
        raise TransientError("dropped")

    async def answer_after_the_failure(request: ModelRequest, model: ModelSpec) -> str:
        gate.set()
        for _ in range(5):
            await asyncio.sleep(0)
        return "from the backup"

    one.on("fast", fail_later)
    two.on("backup", answer_after_the_failure)
    response = await router.complete(ask(), scope=SCOPE)
    assert response.content == "from the backup"
    assert response.route.hedged
    assert outcomes(response) == [("fast", "error"), ("backup", "ok")]


async def test_when_both_hedged_models_fail_the_chain_goes_on() -> None:
    router, one, two = two_providers(HEDGED)
    gate = asyncio.Event()

    async def fail_later(request: ModelRequest, model: ModelSpec) -> str:
        await gate.wait()
        raise TransientError("dropped")

    async def fail_too(request: ModelRequest, model: ModelSpec) -> str:
        gate.set()
        raise TransientError("also down")

    one.on("fast", fail_later)
    two.on("backup", fail_too)
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "sibling"
    assert response.route.hedged
    assert sorted(outcomes(response)) == [("backup", "error"), ("fast", "error"), ("sibling", "ok")]


async def test_batch_calls_and_pinned_calls_are_not_hedged() -> None:
    policy = policy_for(hedge=HedgePolicy(delay_ms=5), timeout_seconds=0.05)
    router, one, two = two_providers(policy)
    one.hold("fast")
    batch = await router.complete(ask(latency_class="batch"), scope=SCOPE)
    assert not batch.route.hedged
    assert outcomes(batch)[0] == ("fast", "timeout")

    with pytest.raises(ModelsUnavailableError):
        await router.complete(ask(model="fast"), scope=SCOPE)
    assert two.calls == []
    one.release()


async def test_a_hedge_stays_with_one_provider_only_when_the_policy_allows_it() -> None:
    policy = RoutingPolicy(
        default=TaskPolicy(hedge=HedgePolicy(delay_ms=5), timeout_seconds=0.05, models=("fast", "sibling")),
        tasks={"same": TaskPolicy(hedge=HedgePolicy(delay_ms=5, same_provider=True))},
    )
    router, one, _ = two_providers(policy)
    one.hold("fast")
    separate = await router.complete(ask(), scope=SCOPE)
    assert not separate.route.hedged
    assert outcomes(separate) == [("fast", "timeout"), ("sibling", "ok")]
    one.release()

    router, one, _ = two_providers(policy)
    one.hold("fast")
    together = await router.complete(ask(task_type="same"), scope=SCOPE)
    assert together.route.hedged
    assert together.model == "sibling"
    one.release()


async def test_an_adaptive_hedge_waits_in_proportion_to_the_models_usual_speed() -> None:
    policy = policy_for(hedge=HedgePolicy(delay_ms=1_500, adaptive=True, factor=3))
    router, one, _ = two_providers(policy)
    one.latency("fast", 200)
    plan = await router._plan(
        ask(),
        SCOPE,
        CallContext(),
        policy.tenant("tenant-a"),
        policy.task("default", "tenant-a"),
        None,
        streaming=False,
    )
    pair = router._hedge(plan)
    assert pair is not None
    assert pair[2] == 1_500, "too few measurements: the fixed delay applies"
    for _ in range(5):
        await router.complete(ask(), scope=SCOPE)
    pair = router._hedge(plan)
    assert pair is not None
    assert (pair[0].spec.id, pair[1].spec.id) == ("fast", "backup")
    assert pair[2] == pytest.approx(600)


# -- pins --------------------------------------------------------------------------------------


async def test_a_request_can_name_its_model() -> None:
    router, provider = mock_router([SMALL, LARGE])
    response = await router.complete(ask(model="large"), scope=SCOPE)
    assert response.model == "large"
    assert response.route.pinned
    assert response.route.candidates == ["large"]
    assert provider.calls_to("small") == 0


async def test_a_run_keeps_the_model_it_was_pinned_to() -> None:
    router, _ = mock_router([SMALL, LARGE])
    context = CallContext(pinned_models={"default": "large", "other": "small"})
    assert (await router.complete(ask(), scope=SCOPE, context=context)).model == "large"
    assert (await router.complete(ask(task_type="other"), scope=SCOPE, context=context)).model == "small"
    assert (await router.complete(ask(task_type="unpinned"), scope=SCOPE, context=context)).model == "small"
    # the request's own choice wins over the run's pin
    assert (await router.complete(ask(model="small"), scope=SCOPE, context=context)).model == "small"


async def test_a_pinned_call_fails_rather_than_change_models() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("large", TransientError("down"))
    with pytest.raises(ModelsUnavailableError):
        await router.complete(ask(model="large"), scope=SCOPE)
    assert provider.calls_to("small") == 0

    with pytest.raises(NoRouteError) as unknown:
        await router.complete(ask(model="retired"), scope=SCOPE)
    assert unknown.value.filtered == {"retired": "not in the catalog"}
    assert "pinned to 'retired'" in str(unknown.value)


async def test_a_pin_does_not_override_the_tenants_rules_but_skips_the_quality_gate() -> None:
    policy = RoutingPolicy(
        default=TaskPolicy(min_quality=0.8),
        tenants={"strict": TenantPolicy(deny_models=("small",))},
    )
    router, _ = mock_router([SMALL, LARGE], policy=policy)
    assert (await router.complete(ask(), scope=SCOPE)).route.filtered == {
        "small": "expected quality 0.70 is below the minimum 0.80"
    }
    assert (await router.complete(ask(model="small"), scope=SCOPE)).model == "small"
    with pytest.raises(NoRouteError) as raised:
        await router.complete(ask(model="small"), scope=Scope.system("strict"))
    assert raised.value.filtered == {"small": "denied for the tenant"}


async def test_the_policy_can_allow_a_pinned_call_to_fall_back() -> None:
    router, provider = mock_router([SMALL, LARGE], policy=policy_for(pinned_fallback=True))
    provider.fail("large", TransientError("down"))
    response = await router.complete(ask(model="large"), scope=SCOPE)
    assert response.model == "small"
    assert response.route.candidates == ["large", "small"]
    assert (await router.complete(ask(model="retired"), scope=SCOPE)).model == "small"


# -- deterministic rules -----------------------------------------------------------------------


async def test_a_rule_answers_without_a_model() -> None:
    router, provider = mock_router([SMALL, LARGE])

    @router.rule(task_type="lead_qualification")
    def free_mail(request: ModelRequest) -> dict[str, str] | None:
        if "@gmail.com" in request.messages[-1].content:
            return {"label": "consumer"}
        return None

    request = ask("Lead: pat@gmail.com", task_type="lead_qualification", response_schema=LABEL)
    response = await router.complete(request, scope=SCOPE)
    assert response.parsed == {"label": "consumer"}
    assert response.content == '{"label": "consumer"}'
    assert (response.model, response.provider) == ("", "rule")
    assert response.route.rule == "free_mail"
    assert response.cost_usd == 0
    assert response.usage.total == 0
    assert provider.calls == []

    # not the rule's case, or not its task type: a model answers
    company = ask("Lead: pat@example.com", task_type="lead_qualification")
    assert (await router.complete(company, scope=SCOPE)).model == "small"
    assert (await router.complete(ask("Lead: pat@gmail.com"), scope=SCOPE)).model == "small"
    # a request that names its model is never answered by a rule
    assert (
        await router.complete(request.model_copy(update={"model": "large"}), scope=SCOPE)
    ).model == "large"


async def test_rules_are_asked_in_order_and_may_be_coroutines() -> None:
    router, _ = mock_router([SMALL])

    async def never(request: ModelRequest) -> None:
        return None

    router.add_rule("never", never)
    router.add_rule("text", lambda request: "a fixed answer", task_types=["a", "b"])
    router.add_rule("whole", lambda request: ModelResponse(content="a whole response", finish_reason="stop"))
    first = await router.complete(ask(task_type="a"), scope=SCOPE)
    assert (first.content, first.route.rule) == ("a fixed answer", "text")
    second = await router.complete(ask(task_type="c"), scope=SCOPE)
    assert (second.content, second.route.rule) == ("a whole response", "whole")
    with pytest.raises(ConfigurationError, match="already registered"):
        router.add_rule("text", never)


async def test_a_rule_that_breaks_the_schema_is_a_programming_error() -> None:
    router, _ = mock_router([SMALL])
    router.add_rule("wrong", lambda request: {"label": 7}, task_types=["structured"])
    router.add_rule("prose", lambda request: "plain words", task_types=["prose"])
    with pytest.raises(ConfigurationError, match="does not fit the request's schema"):
        await router.complete(ask(task_type="structured", response_schema=LABEL), scope=SCOPE)
    with pytest.raises(ConfigurationError, match="asks for JSON"):
        await router.complete(ask(task_type="prose", response_schema=LABEL), scope=SCOPE)
    router.add_rule("json_text", lambda request: '{"label": "ok"}', task_types=["json_text"])
    assert (await router.complete(ask(task_type="json_text", response_schema=LABEL), scope=SCOPE)).parsed == {
        "label": "ok"
    }


# -- looking inside ----------------------------------------------------------------------------


async def test_explain_shows_the_decision_without_calling_a_model() -> None:
    policy = RoutingPolicy(tenants={"acme": TenantPolicy(deny_models=("large",))})
    router, provider = mock_router([SMALL, MEDIUM, LARGE], policy=policy)
    router.add_rule("greeting", lambda request: "Hello!" if request.messages[-1].content == "hi" else None)

    info = await router.explain(ask(), scope=Scope.system("acme"))
    assert info.candidates == ["small", "medium"]
    assert info.filtered == {"large": "denied for the tenant"}
    assert set(info.scores) == {"small", "medium"}
    assert info.attempts == []

    assert (await router.explain(ask("hi"), scope=SCOPE)).rule == "greeting"
    pinned = await router.explain(ask(model="large"), scope=Scope.system("acme"))
    assert pinned.pinned
    assert pinned.candidates == []
    assert pinned.filtered == {"large": "denied for the tenant"}
    assert provider.calls == []


async def test_health_stats_and_closing() -> None:
    clock = FakeClock()
    up, down = MockProvider("up", clock=clock), MockProvider("down", clock=clock)
    down.set_healthy(False)
    catalog = ModelCatalog([ModelSpec(id="a", provider="up"), ModelSpec(id="b", provider="down")])
    router = Router(catalog, {"up": up, "down": down}, clock=clock)
    assert await router.check_health() == {"up": None, "down": "provider 'down' is down"}

    up.latency("a", 120)
    await router.complete(ask(), scope=SCOPE)
    stats = router.stats()
    assert set(stats) == {"a", "b"}
    assert (stats["a"].calls, stats["a"].latency_ms) == (1, pytest.approx(120))
    assert stats["b"].calls == 0
    await router.aclose()


def test_providers_are_registered_by_name() -> None:
    router, provider = mock_router([SMALL])
    with pytest.raises(ConfigurationError, match="already registered"):
        router.add_provider(provider)
    router.add_provider(MockProvider("second"))
    router.add_provider(MockProvider("ignored-name"), name="third")
    assert set(router.providers) == {"mock", "second", "third"}


async def test_a_model_whose_provider_is_missing_is_filtered() -> None:
    router, _ = mock_router([SMALL, {**LARGE, "provider": "not-set-up"}])
    response = await router.complete(ask(), scope=SCOPE)
    assert response.route.filtered == {"large": "provider not-set-up is not registered with the router"}


async def test_usage_is_estimated_when_a_provider_reports_none() -> None:
    class Silent(BaseProvider):
        name = "silent"

        async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
            return ModelResponse(content="x" * 40)

    catalog = ModelCatalog([ModelSpec(id="quiet", provider="silent", price=Pricing(input=1, output=2))])
    router = Router(catalog, [Silent()], clock=FakeClock())
    response = await router.complete(ask(), scope=SCOPE)
    assert response.usage == TokenUsage(input_tokens=9, output_tokens=10)
    assert response.cost_usd == pytest.approx((9 * 1 + 10 * 2) / 1_000_000)
    assert (response.model, response.provider) == ("quiet", "silent")


async def test_the_policy_and_the_catalog_can_change_while_the_router_runs() -> None:
    router, _ = mock_router([SMALL, LARGE])
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"
    router.policy = policy_for(models=("large",))
    assert (await router.complete(ask(), scope=SCOPE)).model == "large"
    router.policy = RoutingPolicy()
    router.catalog.replace(ModelSpec(id="small", provider="mock", enabled=False))
    response = await router.complete(ask(), scope=SCOPE)
    assert response.model == "large"
    assert response.route.filtered == {"small": "disabled in the catalog"}
