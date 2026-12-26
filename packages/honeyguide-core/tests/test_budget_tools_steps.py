from __future__ import annotations

import threading
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from honeyguide.core import (
    Budget,
    BudgetExceededError,
    BudgetUsage,
    ConfigurationError,
    PermanentError,
    RateLimitedError,
    RetryPolicy,
    Tool,
    TransientError,
    TrustLevel,
    ValidationFailedError,
    step,
    tool,
)
from honeyguide.core.testing import LocalContext


def test_budget_exceeded_reports_first_limit() -> None:
    budget = Budget(max_iterations=3, max_tokens=100, max_cost_usd=1.0)
    usage = BudgetUsage(iterations=3, tokens=100, cost_usd=1.0)
    assert usage.exceeded(budget) is None
    assert usage.would_exceed_iterations(budget)
    usage.tokens = 101
    assert usage.exceeded(budget) == ("max_tokens", 101.0, 100.0)
    with pytest.raises(BudgetExceededError) as excinfo:
        usage.check(budget, scope="agent")
    assert excinfo.value.limit == "max_tokens"
    assert "agent budget exceeded" in str(excinfo.value)


def test_unlimited_budget_never_trips() -> None:
    usage = BudgetUsage(iterations=10**6, tokens=10**9, cost_usd=1e6, tool_calls=10**6, seconds=1e9)
    assert usage.exceeded(Budget.unlimited()) is None
    assert not usage.would_exceed_iterations(Budget.unlimited())


def test_tightest_takes_the_smaller_limit() -> None:
    a = Budget(max_iterations=10, max_tokens=None, max_cost_usd=2.0)
    b = Budget(max_iterations=4, max_tokens=500, max_cost_usd=None)
    combined = a.tightest(b)
    assert combined.max_iterations == 4
    assert combined.max_tokens == 500
    assert combined.max_cost_usd == 2.0
    assert a.tightest(None) is a


def test_usage_add() -> None:
    total = BudgetUsage(tokens=5, cost_usd=0.1, model_calls=1).add(
        BudgetUsage(tokens=7, cost_usd=0.2, tool_calls=2)
    )
    assert total.tokens == 12
    assert total.cost_usd == pytest.approx(0.3)
    assert total.model_calls == 1
    assert total.tool_calls == 2


def test_retry_policy_delays_grow_and_cap() -> None:
    policy = RetryPolicy(initial_delay=1.0, backoff=2.0, max_delay=5.0, jitter=0.0)
    assert [policy.delay(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 5.0]
    jittered = RetryPolicy(initial_delay=1.0, jitter=0.5)
    assert jittered.delay(1, rand=0.0) == 0.5
    assert jittered.delay(1, rand=1.0) == 1.5


def test_retryable_classification() -> None:
    assert RetryPolicy.is_retryable(TransientError("x"))
    assert RetryPolicy.is_retryable(RateLimitedError())
    assert RetryPolicy.is_retryable(TimeoutError())
    assert RetryPolicy.is_retryable(ConnectionResetError())
    assert not RetryPolicy.is_retryable(PermanentError("x"))
    assert not RetryPolicy.is_retryable(ValueError("x"))


async def test_step_decorator_and_binding() -> None:
    @step(retry=RetryPolicy(max_attempts=5), timeout=3)
    async def add(a: int, b: int = 2) -> int:
        return a + b

    assert add.name == "add"
    assert add.retry.max_attempts == 5
    assert add.bind((1,), {}) == {"a": 1, "b": 2}
    assert add.result_adapter.validate_python(3) == 3
    ctx = LocalContext()
    assert await add(ctx, 1, b=5) == 6
    assert ctx.effects == [("step", "add", 6)]


def test_a_step_may_be_a_plain_function() -> None:
    @step
    def plain() -> int:
        return 1

    assert plain.plain is True
    with pytest.raises(ConfigurationError):
        step("not a function")  # type: ignore[call-overload]


class SearchArgs(BaseModel):
    query: str
    limit: int = 5


async def test_tool_schema_from_signature() -> None:
    @tool(trust="tenant_verified")
    async def lookup_company(domain: str, deep: bool = False) -> dict[str, str]:
        """Find a company by its domain."""
        return {"domain": domain, "deep": str(deep)}

    spec = lookup_company.spec()
    assert spec.name == "lookup_company"
    assert spec.description == "Find a company by its domain."
    assert spec.parameters["required"] == ["domain"]
    assert set(spec.parameters["properties"]) == {"domain", "deep"}
    assert "title" not in spec.parameters
    assert lookup_company.trust is TrustLevel.TENANT_VERIFIED

    ctx = LocalContext()
    assert await ctx.tool(lookup_company, {"domain": "acme.com"}) == {"domain": "acme.com", "deep": "False"}
    assert ctx.taint.has(TrustLevel.TENANT_VERIFIED)
    with pytest.raises(ValidationFailedError):
        lookup_company.validate_arguments({"domain": "acme.com", "unknown": 1})
    with pytest.raises(ValidationFailedError):
        lookup_company.validate_arguments({})


async def test_what_annotated_says_about_an_argument_reaches_the_model_and_is_checked() -> None:
    @tool
    async def search(
        query: Annotated[str, Field(description="What to look for", min_length=2)],
        limit: Annotated[int, Field(description="How many results", ge=1, le=50)] = 10,
    ) -> list[str]:
        return [query] * limit

    properties = search.spec().parameters["properties"]
    assert properties["query"] == {"description": "What to look for", "minLength": 2, "type": "string"}
    assert properties["limit"]["description"] == "How many results"
    assert (properties["limit"]["minimum"], properties["limit"]["maximum"]) == (1, 50)
    with pytest.raises(ValidationFailedError, match="less than or equal to 50"):
        search.validate_arguments({"query": "leads", "limit": 1000})


class Search(BaseModel):
    query: str


async def test_an_annotated_model_is_still_the_whole_argument() -> None:
    @tool
    async def search(request: Annotated[Search, "the request"]) -> str:
        return request.query

    assert search.params_model is Search
    assert await LocalContext().tool(search, {"query": "leads"}) == "leads"


async def test_a_plain_function_is_a_tool_that_runs_in_a_worker_thread() -> None:
    ran_in: list[str] = []

    @tool(trust="tenant_verified")
    def lookup_company(domain: str, deep: bool = False) -> dict[str, str]:
        """Find a company by its domain."""
        ran_in.append(threading.current_thread().name)
        return {"domain": domain, "deep": str(deep)}

    spec = lookup_company.spec()
    assert (spec.name, spec.description) == ("lookup_company", "Find a company by its domain.")
    assert spec.parameters["properties"]["domain"] == {"type": "string"}

    ctx = LocalContext()
    assert await ctx.tool(lookup_company, {"domain": "acme.com"}) == {"domain": "acme.com", "deep": "False"}
    assert ran_in and ran_in[0] != threading.current_thread().name
    assert ctx.taint.has(TrustLevel.TENANT_VERIFIED)


async def test_a_callable_object_with_an_async_call_is_awaited() -> None:
    class Lookup:
        """Find a company by its domain."""

        async def __call__(self, domain: str) -> str:
            return threading.current_thread().name

    lookup = Tool(Lookup())

    assert lookup.name == "Lookup"
    assert lookup.spec().parameters["properties"]["domain"] == {"type": "string"}
    assert await LocalContext().tool(lookup, {"domain": "acme.com"}) == threading.current_thread().name


def test_a_tool_must_be_callable() -> None:
    with pytest.raises(ConfigurationError, match="a tool must be a function"):
        Tool("lookup_company")  # type: ignore[arg-type]


async def test_tool_with_single_model_argument() -> None:
    @tool
    async def search(args: SearchArgs) -> list[str]:
        """Search."""
        return [args.query] * args.limit

    assert set(search.spec().parameters["properties"]) == {"query", "limit"}
    validated = search.validate_arguments({"query": "x", "limit": 2})
    assert await search.invoke(validated) == ["x", "x"]
    assert search.trust is TrustLevel.EXTERNAL
