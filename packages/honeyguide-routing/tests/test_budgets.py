"""The spend ledgers, in memory and in the database."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from honeyguide.core.db import Database
from honeyguide.routing import DbSpendLedger, InMemorySpendLedger, Spend, SpendLedger


@pytest.fixture(params=["memory", "database"])
def make_ledger(request: pytest.FixtureRequest, routing_db: Database) -> Callable[..., SpendLedger]:
    def build(bucket_seconds: float = 60.0) -> SpendLedger:
        if request.param == "memory":
            return InMemorySpendLedger(bucket_seconds)
        return DbSpendLedger(routing_db, bucket_seconds)

    return build


async def test_an_empty_ledger_reports_nothing(make_ledger: Callable[..., SpendLedger]) -> None:
    ledger = make_ledger()
    assert await ledger.spent(tenant_id="acme", since=0.0) == Spend()
    assert await ledger.spent(tenant_id="acme", since=0.0, workflow="leads") == Spend()
    assert await ledger.by_model(tenant_id="acme", since=0.0) == {}


async def test_spending_adds_up_per_tenant_workflow_and_model(
    make_ledger: Callable[..., SpendLedger],
) -> None:
    ledger = make_ledger()
    calls = [
        ("acme", "leads", "small", 0.01, 100, 1_000.0),
        ("acme", "leads", "small", 0.02, 200, 1_010.0),
        ("acme", "leads", "large", 0.50, 900, 1_020.0),
        ("acme", "", "small", 0.03, 300, 1_030.0),
        ("acme", "billing", "small", 0.04, 400, 1_100.0),
        ("other", "leads", "small", 9.00, 9_000, 1_000.0),
    ]
    for tenant, workflow, model, cost, tokens, at in calls:
        await ledger.record(
            tenant_id=tenant, workflow=workflow, model=model, cost_usd=cost, tokens=tokens, at=at
        )

    total = await ledger.spent(tenant_id="acme", since=0.0)
    assert total.cost_usd == pytest.approx(0.60)
    assert (total.tokens, total.calls) == (1_900, 5)

    leads = await ledger.spent(tenant_id="acme", since=0.0, workflow="leads")
    assert leads.cost_usd == pytest.approx(0.53)
    assert (leads.tokens, leads.calls) == (1_200, 3)

    outside = await ledger.spent(tenant_id="acme", since=0.0, workflow="")
    assert (outside.tokens, outside.calls) == (300, 1)

    by_model = await ledger.by_model(tenant_id="acme", since=0.0)
    assert list(by_model) == ["large", "small"]
    assert by_model["small"].cost_usd == pytest.approx(0.10)
    assert by_model["small"].calls == 4
    assert by_model["large"] == Spend(cost_usd=0.5, tokens=900, calls=1)

    assert (await ledger.spent(tenant_id="other", since=0.0)).cost_usd == pytest.approx(9.0)


async def test_a_window_only_counts_what_happened_since(make_ledger: Callable[..., SpendLedger]) -> None:
    ledger = make_ledger(bucket_seconds=60.0)
    for at in (30.0, 90.0, 150.0):
        await ledger.record(tenant_id="acme", workflow="", model="small", cost_usd=1.0, tokens=10, at=at)
    assert (await ledger.spent(tenant_id="acme", since=0.0)).calls == 3
    assert (await ledger.spent(tenant_id="acme", since=120.0)).calls == 1
    assert (await ledger.spent(tenant_id="acme", since=180.0)).calls == 0
    assert (await ledger.by_model(tenant_id="acme", since=120.0))["small"].calls == 1
    # a window is rounded out to whole buckets: the call at 90 is in the bucket that holds 100
    assert (await ledger.spent(tenant_id="acme", since=100.0)).calls == 2


async def test_the_ledger_in_memory_does_not_grow_for_ever() -> None:
    day = 86_400.0
    ledger = InMemorySpendLedger(keep_seconds=2 * day)

    async def spend(first: int, last: int) -> None:
        for hour in range(first * 24, last * 24):
            await ledger.record(
                tenant_id="acme", workflow="", model="small", cost_usd=1.0, tokens=1, at=hour * 3_600.0
            )

    await spend(0, 10)
    assert len(ledger._rows) <= 2 * 24 + 2
    assert (await ledger.spent(tenant_id="acme", since=8 * day)).calls == 48
    # A longer window keeps what it needs from the first time it is asked for.
    assert (await ledger.spent(tenant_id="acme", since=5 * day)).calls < 5 * 24
    await spend(10, 20)
    assert (await ledger.spent(tenant_id="acme", since=15 * day)).calls == 5 * 24
    assert (await ledger.by_model(tenant_id="acme", since=15 * day))["small"].calls == 5 * 24
    assert len(ledger._rows) <= 5 * 24 + 2


async def test_calls_in_the_same_bucket_share_one_row(routing_db: Database) -> None:
    ledger = DbSpendLedger(routing_db, bucket_seconds=60.0)
    for at in (0.0, 10.0, 59.0, 61.0):
        await ledger.record(tenant_id="acme", workflow="leads", model="small", cost_usd=0.5, tokens=5, at=at)
    rows = await routing_db.fetch_all(
        "SELECT bucket, cost_usd, tokens, calls FROM hg_routing_spend ORDER BY bucket"
    )
    assert [(float(r["bucket"]), float(r["cost_usd"]), int(r["tokens"]), int(r["calls"])) for r in rows] == [
        (0.0, 1.5, 15, 3),
        (60.0, 0.5, 5, 1),
    ]


def test_a_bucket_needs_a_length() -> None:
    with pytest.raises(ValueError, match="positive"):
        InMemorySpendLedger(bucket_seconds=0)
