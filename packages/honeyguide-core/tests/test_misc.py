from __future__ import annotations

import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from honeyguide.core import (
    BreakerConfig,
    BreakerState,
    CircuitBreaker,
    CircuitOpenError,
    ControlStore,
    DbQualityStore,
    FakeClock,
    InMemoryQualityStore,
    Redactor,
    TokenBucket,
    control_keys,
)
from honeyguide.core.controls import CORE_MIGRATIONS
from honeyguide.core.crashpoints import arm, crashpoint, disarm
from honeyguide.core.db import Database, migrate
from honeyguide.core.stats import fisher_exact_less, two_proportion_z, wilson_interval


def test_breaker_opens_after_consecutive_failures_and_recovers() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("crm", BreakerConfig(failure_threshold=3, cooldown_seconds=10), clock)
    for _ in range(2):
        breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()
    with pytest.raises(CircuitOpenError) as excinfo:
        breaker.check()
    assert excinfo.value.retry_after == 10
    clock.advance(10)
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow()
    assert not breaker.allow()  # only one trial call
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED
    assert breaker.allow()


def test_breaker_reopens_when_the_trial_call_fails() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("x", BreakerConfig(failure_threshold=1, cooldown_seconds=5), clock)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert breaker.retry_after == 5


def test_a_trial_call_that_was_never_made_can_be_given_back() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("x", BreakerConfig(failure_threshold=1, cooldown_seconds=5), clock)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow()
    assert not breaker.allow()
    breaker.release()
    assert breaker.allow()
    breaker.release()
    breaker.release()  # giving back more than was taken is harmless
    assert breaker.allow()
    assert not breaker.allow()


def test_a_trial_call_that_never_reports_does_not_block_the_breaker_for_ever() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("x", BreakerConfig(failure_threshold=1, cooldown_seconds=5), clock)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow()  # the caller of this trial dies without reporting
    clock.advance(4)
    assert not breaker.allow()
    clock.advance(1)
    assert breaker.allow()
    assert not breaker.allow()
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED


def test_release_does_nothing_on_a_closed_breaker() -> None:
    breaker = CircuitBreaker("x", BreakerConfig(), FakeClock())
    breaker.release()
    assert breaker.state is BreakerState.CLOSED
    assert breaker.allow()


def test_breaker_failure_rate() -> None:
    breaker = CircuitBreaker(
        "x", BreakerConfig(failure_threshold=100, failure_rate=0.5, window=4), FakeClock()
    )
    for ok in (True, False, True, False):
        breaker.record_success() if ok else breaker.record_failure()
    assert breaker.state is BreakerState.OPEN


def test_success_resets_the_consecutive_count() -> None:
    breaker = CircuitBreaker("x", BreakerConfig(failure_threshold=2), FakeClock())
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED


def test_token_bucket() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate_per_second=2, capacity=2, clock=clock)
    assert bucket.acquire() == 0
    assert bucket.acquire() == 0
    wait = bucket.acquire()
    assert wait == pytest.approx(0.5)
    clock.advance(0.5)
    assert bucket.acquire() == 0
    clock.advance(100)
    assert bucket.available == 2


def test_redactor_masks_keys_and_patterns() -> None:
    redactor = Redactor()
    data = {
        "user": "ada",
        "Password": "hunter2",
        "nested": [{"api_key": "abc"}, "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345"],
        "note": "key sk-abcdefghijklmnopqrstuvwxyz and AKIAABCDEFGHIJKLMNOP",
        "empty": {"token": ""},
    }
    out = redactor.redact(data)
    assert out["user"] == "ada"
    assert out["Password"] == "[REDACTED]"
    assert out["nested"][0]["api_key"] == "[REDACTED]"
    assert "abcdefghijklmnopqrstuvwxyz012345" not in out["nested"][1]
    assert "[REDACTED:api_key]" in out["note"]
    assert "[REDACTED:aws_access_key]" in out["note"]
    assert out["empty"] == {"token": ""}
    assert data["Password"] == "hunter2"  # input untouched


def test_redactor_pii_is_opt_in() -> None:
    text = "mail ada@example.com or call 415-555-0100, ssn 123-45-6789"
    assert Redactor().redact_text(text) == text
    masked = Redactor.with_pii().redact_text(text)
    assert "ada@example.com" not in masked
    assert "415-555-0100" not in masked
    assert "123-45-6789" not in masked
    assert Redactor.disabled().redact({"password": "x"}) == {"password": "x"}


@pytest.mark.parametrize("unit", ["a.", "a@", "a-", "1-", "123-", "(123) ", "sk-a", "eyJa."])
def test_redaction_takes_time_in_step_with_the_length_of_the_text(unit: str) -> None:
    redactor = Redactor.with_pii()
    text = unit * (200_000 // len(unit))
    start = time.perf_counter()
    redactor.redact_text(text)
    # A fraction of a second is plenty for 200 KB. A search that tries every position of a
    # long run again takes half a minute, with the event loop standing still.
    assert time.perf_counter() - start < 3


def test_an_address_is_masked_whole_wherever_it_starts() -> None:
    redact = Redactor.with_pii().redact_text
    assert redact("Mail dana.k+x@mail.acme.com, now") == "Mail [REDACTED:email], now"
    assert redact("(o'hara@acme.com)") == "(o'[REDACTED:email])"
    assert redact("to:dana@acme.com;lee@acme.com") == "to:[REDACTED:email];[REDACTED:email]"
    assert redact("not an address: a@b") == "not an address: a@b"


def test_wilson_interval() -> None:
    low, high = wilson_interval(8, 10)
    assert 0.49 < low < 0.5
    assert 0.94 < high < 0.95
    assert wilson_interval(0, 0) == (0.0, 1.0)
    assert wilson_interval(10, 10)[1] == 1.0
    with pytest.raises(ValueError):
        wilson_interval(5, 3)


@given(st.integers(1, 200).flatmap(lambda n: st.tuples(st.integers(0, n), st.just(n))))
def test_wilson_interval_contains_the_point_estimate(pair: tuple[int, int]) -> None:
    passes, runs = pair
    low, high = wilson_interval(passes, runs)
    assert 0.0 <= low <= passes / runs <= high <= 1.0


def test_regression_tests_detect_a_real_drop_and_ignore_noise() -> None:
    assert fisher_exact_less(20, 20, 10, 20) < 0.001
    assert fisher_exact_less(19, 20, 18, 20) > 0.3
    assert fisher_exact_less(10, 20, 20, 20) > 0.99
    assert fisher_exact_less(0, 0, 1, 2) == 1.0
    assert two_proportion_z(95, 100, 70, 100) < 0.001
    assert two_proportion_z(95, 100, 94, 100) > 0.3
    assert two_proportion_z(10, 10, 10, 10) == 1.0


def test_fisher_matches_a_known_value() -> None:
    # 2x2 table [[8, 2], [3, 7]]: one-sided p that the second row passes less often
    assert fisher_exact_less(8, 10, 3, 10) == pytest.approx(0.03489, abs=1e-4)


async def test_kill_switch_store(db: Database) -> None:
    await migrate(db, CORE_MIGRATIONS)
    clock = FakeClock()
    store = ControlStore(db, clock)
    keys = control_keys(tenant_id="acme", connector="crm", workflow="lead", action="crm.assign")
    assert keys == ["global", "tenant:acme", "connector:crm", "workflow:lead", "action:crm.assign"]
    assert await store.engaged(keys) == []
    await store.engage("tenant:acme", reason="incident 42", by="ops")
    await store.engage("tenant:other", reason="unrelated", by="ops")
    engaged = await store.engaged(keys)
    assert [r.scope_key for r in engaged] == ["tenant:acme"]
    assert engaged[0].reason == "incident 42"
    await store.release("tenant:acme", by="ops")
    assert await store.engaged(keys) == []
    await store.engage()
    assert [r.scope_key for r in await store.engaged(keys)] == ["global"]
    assert len(await store.list()) == 3
    assert await store.engaged([]) == []


async def test_quality_stores(db: Database) -> None:
    await migrate(db, CORE_MIGRATIONS)
    clock = FakeClock()
    for store in (InMemoryQualityStore(clock), DbQualityStore(db, clock)):
        await store.record(
            task_type="triage", model="small", passes=18, runs=20, cost_usd=0.2, latency_ms=4000
        )
        await store.record(
            task_type="triage", model="small", passes=9, runs=10, cost_usd=0.1, latency_ms=2000
        )
        await store.record(task_type="triage", model="large", passes=10, runs=10, tenant_id="acme")
        await store.record(task_type="other", model="small", passes=0, runs=5)
        await store.record(task_type="triage", model="ignored", passes=0, runs=0)
        scores = await store.scores("triage")
        assert set(scores) == {"small"}
        small = scores["small"]
        assert (small.passes, small.runs) == (27, 30)
        assert small.pass_rate == pytest.approx(0.9)
        assert small.mean_cost_usd == pytest.approx(0.01)
        assert small.mean_latency_ms == pytest.approx(200)
        assert 0.7 < small.lower_bound < 0.9
        scoped = await store.scores("triage", tenant_id="acme")
        assert set(scoped) == {"small", "large"}
        clock.advance(100)
        assert await store.scores("triage", since=clock.now()) == {}


def test_crashpoints_fire_only_when_armed() -> None:
    hits: list[str] = []
    try:
        crashpoint("test.unarmed")
        arm("test.point", on_hit=2, action=hits.append)
        crashpoint("test.point")
        assert hits == []
        crashpoint("test.point")
        assert hits == ["test.point"]
        crashpoint("test.point")
        assert hits == ["test.point"]
    finally:
        disarm()
