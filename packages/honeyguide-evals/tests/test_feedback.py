"""From eval results to the quality scores that routing reads."""

from __future__ import annotations

from typing import Any

import pytest

from honeyguide.core import ModelRequest, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.quality import DbQualityStore, InMemoryQualityStore
from honeyguide.evals import (
    AttemptResult,
    CaseResult,
    EvalCase,
    ModelTarget,
    ModelUse,
    QualityObservation,
    Suite,
    SuiteResult,
    checks,
    compare_models,
    observations,
    record_quality,
)
from honeyguide.routing import RoutingPolicy, TaskPolicy
from honeyguide.routing.testing import mock_router


def attempt(
    number: int,
    passed: bool | None,
    use: dict[str, tuple[str, float, float]],
    *,
    status: str = "completed",
) -> AttemptResult:
    return AttemptResult(
        attempt=number,
        passed=passed,
        score=1.0 if passed else 0.0,
        status=status,
        model_use={
            task: ModelUse(model=model, calls=1, cost_usd=cost, latency_ms=latency)
            for task, (model, cost, latency) in use.items()
        },
    )


def desk_result() -> SuiteResult:
    """Two cases of a desk workflow: 'sort' moves from small to large in the last attempt."""
    small, large = ("small", 0.001, 100.0), ("large", 0.01, 400.0)
    writer = ("writer", 0.02, 900.0)
    return SuiteResult(
        suite="desk",
        cases=[
            CaseResult(
                case_id="double-charge",
                attempts=[
                    attempt(1, True, {"sort": small, "answer": writer}),
                    attempt(2, False, {"sort": small, "answer": writer}),
                    attempt(3, True, {"sort": large, "answer": writer}),
                ],
            ),
            CaseResult(
                case_id="login",
                attempts=[
                    attempt(1, True, {"sort": small, "answer": writer}),
                    attempt(2, None, {"sort": small, "answer": writer}),  # waits for a review
                    attempt(3, False, {"sort": small}, status="error"),  # could not be run
                    attempt(4, False, {}),  # failed before any model was asked
                ],
            ),
        ],
    )


# -- what a result says -------------------------------------------------------------------------


def test_observations_count_attempts_per_task_type_and_model() -> None:
    found = observations(desk_result())

    assert [(o.task_type, o.model, o.passes, o.runs) for o in found] == [
        ("answer", "writer", 3, 4),
        ("sort", "large", 1, 1),
        ("sort", "small", 2, 3),
    ]
    writer, large, small = found
    assert writer.cost_usd == pytest.approx(0.08)
    assert writer.latency_ms == pytest.approx(3600.0)
    assert (large.cost_usd, large.latency_ms) == (0.01, 400.0)
    assert small.cost_usd == pytest.approx(0.003)
    assert small.pass_rate == pytest.approx(2 / 3)
    assert 0 < small.lower_bound < small.pass_rate
    assert large.lower_bound < 0.3  # one passing run says little


def test_observations_for_some_task_types_only() -> None:
    found = observations(desk_result(), task_types=["sort"])

    assert [(o.task_type, o.model) for o in found] == [("sort", "large"), ("sort", "small")]
    assert observations(desk_result(), task_types=[]) == []
    assert observations(SuiteResult(suite="empty")) == []
    empty = QualityObservation(task_type="sort", model="small")
    assert (empty.pass_rate, empty.lower_bound) == (0.0, 0.0)


# -- into the store -----------------------------------------------------------------------------


async def test_a_result_is_recorded_for_all_tenants(fake_clock: FakeClock) -> None:
    store = InMemoryQualityStore(fake_clock)

    recorded = await record_quality(desk_result(), store)

    assert recorded == observations(desk_result())
    sort = await store.scores("sort")
    assert {model: (score.passes, score.runs) for model, score in sort.items()} == {
        "small": (2, 3),
        "large": (1, 1),
    }
    assert sort["small"].mean_cost_usd == pytest.approx(0.001)
    assert sort["small"].mean_latency_ms == pytest.approx(100.0)
    assert sort["large"].mean_cost_usd == pytest.approx(0.01)
    assert (await store.scores("sort", tenant_id="acme"))["small"].runs == 3
    assert (await store.scores("answer"))["writer"].pass_rate == 0.75
    assert await store.scores("other") == {}


async def test_a_result_can_be_recorded_for_one_tenant_and_some_task_types(fake_clock: FakeClock) -> None:
    store = InMemoryQualityStore(fake_clock)

    recorded = await record_quality(desk_result(), store, tenant_id="acme", task_types=["sort"])

    assert [(o.task_type, o.model) for o in recorded] == [("sort", "large"), ("sort", "small")]
    assert await store.scores("sort") == {}
    assert await store.scores("sort", tenant_id="globex") == {}
    assert (await store.scores("sort", tenant_id="acme"))["small"].runs == 3
    assert await store.scores("answer", tenant_id="acme") == {}


async def test_observations_add_up(fake_clock: FakeClock) -> None:
    store = InMemoryQualityStore(fake_clock)

    await record_quality(desk_result(), store)
    fake_clock.advance(60)
    await record_quality(desk_result(), store)

    small = (await store.scores("sort"))["small"]
    assert (small.passes, small.runs) == (4, 6)
    assert small.mean_cost_usd == pytest.approx(0.001)
    recent = (await store.scores("sort", since=fake_clock.now() - 30))["small"]
    assert (recent.passes, recent.runs) == (2, 3)


async def test_the_shared_table_gets_the_same_numbers(routing_db: Database, fake_clock: FakeClock) -> None:
    store = DbQualityStore(routing_db, fake_clock)

    await record_quality(desk_result(), store)
    await record_quality(desk_result(), store, tenant_id="acme", task_types=["sort"])

    everyone = await store.scores("sort")
    acme = await store.scores("sort", tenant_id="acme")
    assert {model: (score.passes, score.runs) for model, score in everyone.items()} == {
        "small": (2, 3),
        "large": (1, 1),
    }
    assert (acme["small"].passes, acme["small"].runs) == (4, 6)
    assert everyone["small"].mean_cost_usd == pytest.approx(0.001)
    suites = await routing_db.fetch_all("SELECT DISTINCT suite FROM hg_quality_observations")
    assert [row["suite"] for row in suites] == ["desk"]


# -- several models, one suite ------------------------------------------------------------------

KIND = {
    "type": "object",
    "properties": {"kind": {"enum": ["billing", "technical", "other"]}},
    "required": ["kind"],
    "additionalProperties": False,
}
TICKETS = {
    "double-charge": ("I was charged twice.", "billing"),
    "refund": ("Where is my refund?", "billing"),
    "crash": ("The app crashes when I export.", "technical"),
    "login": ("I cannot log in since the update.", "technical"),
    "thanks": ("Thank you, all good now.", "other"),
}


def sorting_suite(runs: int = 4) -> Suite:
    return Suite(
        "ticket-kind",
        runs=runs,
        scope="acme",
        cases=[
            EvalCase(
                case_id,
                {"prompt": text, "response_schema": KIND},
                expect=[checks.output("kind", equals=kind)],
            )
            for case_id, (text, kind) in TICKETS.items()
        ],
    )


def knows_everything(request: ModelRequest, model: Any) -> dict[str, str]:
    text = request.messages[-1].content
    return {"kind": next(kind for ticket, kind in TICKETS.values() if ticket == text)}


def calls_everything_billing(request: ModelRequest, model: Any) -> dict[str, str]:
    return {"kind": "billing"}


SMALL = {"id": "small", "price": {"input": 1.0, "output": 2.0}, "quality": 0.9}
LARGE = {"id": "large", "price": {"input": 10.0, "output": 20.0}, "quality": 0.9}


async def test_one_suite_is_run_against_each_model() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.on("small", calls_everything_billing)
    provider.on("large", knows_everything)
    target = ModelTarget(router, task_type="ticket_kind", system="Sort the ticket.")

    results = await compare_models(sorting_suite(), target, ["small", "large"])

    assert list(results) == ["small", "large"]
    small, large = results["small"], results["large"]
    assert (small.passes, small.runs, large.passes, large.runs) == (8, 20, 20, 20)
    assert (small.metadata, large.metadata) == ({"model": "small"}, {"model": "large"})
    assert (small.target, large.target) == ("small", "large")
    assert {call.model for call in provider.calls} == {"small", "large"}
    assert len(provider.calls) == 40
    assert small.case("crash").attempts[0].models == {"ticket_kind": "small"}
    assert large.total_cost_usd > small.total_cost_usd > 0


async def test_the_measurements_go_to_the_store_and_change_what_the_router_picks() -> None:
    clock = FakeClock()
    store = InMemoryQualityStore(clock)
    policy = RoutingPolicy(tasks={"ticket_kind": TaskPolicy(min_quality=0.7)}, quality_ttl_seconds=0)
    router, provider = mock_router([SMALL, LARGE], clock=clock, policy=policy, quality=store)
    provider.on("small", calls_everything_billing)
    provider.on("large", knows_everything)
    target = ModelTarget(router, task_type="ticket_kind")
    scope = Scope.system("acme")
    ask = target.request_for(sorting_suite().cases[0])

    before = await router.explain(ask, scope=scope)
    await compare_models(sorting_suite(), target, ["small", "large"], store=store)
    after = await router.explain(ask, scope=scope)

    # The catalog promised 0.9 for both, so the cheaper one went first.
    assert before.candidates == ["small", "large"]
    scores = await store.scores("ticket_kind")
    assert {model: (score.passes, score.runs) for model, score in scores.items()} == {
        "small": (8, 20),
        "large": (20, 20),
    }
    assert scores["large"].mean_cost_usd > scores["small"].mean_cost_usd > 0
    # Measured, the small model does not reach the minimum for this task.
    assert after.candidates == ["large"]
    assert "measured quality" in after.filtered["small"]
    assert "is below the minimum 0.70" in after.filtered["small"]


async def test_measurements_can_be_kept_for_one_tenant() -> None:
    store = InMemoryQualityStore(FakeClock())
    router, provider = mock_router([SMALL])
    provider.on("small", knows_everything)

    await compare_models(
        sorting_suite(runs=1),
        ModelTarget(router, task_type="ticket_kind"),
        ["small"],
        store=store,
        tenant_id="acme",
        cases=["crash", "thanks"],
    )

    assert await store.scores("ticket_kind") == {}
    mine = await store.scores("ticket_kind", tenant_id="acme")
    assert (mine["small"].passes, mine["small"].runs) == (2, 2)


async def test_compare_models_checks_the_list_of_models() -> None:
    router, _ = mock_router([SMALL])
    target = ModelTarget(router, task_type="ticket_kind")

    with pytest.raises(ConfigurationError, match="needs at least one model"):
        await compare_models(sorting_suite(), target, [])
    with pytest.raises(ConfigurationError, match="the same model twice"):
        await compare_models(sorting_suite(), target, ["small", "small"])


async def test_a_model_that_cannot_be_reached_is_not_scored() -> None:
    store = InMemoryQualityStore(FakeClock())
    router, _ = mock_router([SMALL])

    results = await compare_models(
        sorting_suite(runs=1), ModelTarget(router, task_type="ticket_kind"), ["missing"], store=store
    )

    missing = results["missing"]
    assert (missing.errors, missing.passes) == (5, 0)
    assert await store.scores("ticket_kind") == {}
