"""What the router remembers about each model."""

from __future__ import annotations

import pytest

from honeyguide.core.breaker import BreakerConfig, BreakerState
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.routing.health import HealthTracker


def test_a_model_nobody_has_called_is_fully_reliable() -> None:
    tracker = HealthTracker(FakeClock())
    assert tracker.reliability("m") == 1.0
    assert tracker.latency("m") is None
    assert tracker.cooldown("m") == 0.0
    stats = tracker.stats("m")
    assert (stats.calls, stats.failures, stats.rate_limited) == (0, 0, 0)
    assert stats.breaker is BreakerState.CLOSED


def test_reliability_is_the_share_of_recent_successes() -> None:
    tracker = HealthTracker(FakeClock(), window=4)
    tracker.success("m", 100)
    tracker.failure("m")
    assert tracker.reliability("m") == pytest.approx(2 / 3)
    for _ in range(4):
        tracker.success("m", 100)
    # the failure has left the window of four
    assert tracker.reliability("m") == 1.0
    assert tracker.stats("m").failures == 1
    assert tracker.stats("m").calls == 6


def test_a_failure_stops_counting_once_it_is_old() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, horizon_seconds=300)
    tracker.failure("m")
    assert tracker.reliability("m") == pytest.approx(0.5)
    clock.advance(200)
    tracker.success("m", 100)
    assert tracker.reliability("m") == pytest.approx(2 / 3)
    clock.advance(100)
    assert tracker.reliability("m") == pytest.approx(2 / 3), "exactly 300 seconds old still counts"
    clock.advance(1)
    assert tracker.reliability("m") == 1.0
    stats = tracker.stats("m")
    assert stats.reliability == 1.0
    # the totals are a count of everything, not of the recent calls
    assert (stats.calls, stats.failures) == (2, 1)
    clock.advance(1000)
    assert tracker.reliability("m") == 1.0, "a model with no recent calls counts as reliable"


def test_the_horizon_must_be_positive() -> None:
    with pytest.raises(ConfigurationError, match="positive number of seconds"):
        HealthTracker(FakeClock(), horizon_seconds=0)


def test_latency_is_a_moving_average_of_successful_calls() -> None:
    tracker = HealthTracker(FakeClock())
    tracker.success("m", 100)
    assert tracker.latency("m") == 100
    tracker.success("m", 200)
    assert tracker.latency("m") == pytest.approx(120)
    tracker.failure("m")
    assert tracker.latency("m") == pytest.approx(120)
    assert tracker.latency("m", min_samples=3) is None
    tracker.success("m", 120)
    assert tracker.latency("m", min_samples=3) == pytest.approx(120)


def test_a_rate_limit_sets_the_model_aside_for_the_time_the_provider_names() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock)
    assert tracker.rate_limit("m", 30) == 30
    assert tracker.cooldown("m") == 30
    clock.advance(12)
    assert tracker.cooldown("m") == 18
    clock.advance(18)
    assert tracker.cooldown("m") == 0
    assert tracker.stats("m").rate_limited == 1
    assert tracker.stats("m").calls == 0


def test_without_a_hint_the_cool_down_doubles_up_to_a_minute() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock)
    waits = []
    for _ in range(8):
        waits.append(tracker.rate_limit("m", None))
        clock.advance(120)
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]
    tracker.success("m", 10)
    assert tracker.rate_limit("m", None) == 1


def test_a_shorter_hint_does_not_shorten_a_running_cool_down() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock)
    tracker.rate_limit("m", 60)
    tracker.rate_limit("m", 5)
    assert tracker.cooldown("m") == 60


def test_failures_open_the_models_breaker_and_a_success_closes_it() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, BreakerConfig(failure_threshold=2, cooldown_seconds=10))
    tracker.failure("m")
    assert tracker.breaker("m").allow()
    tracker.failure("m")
    assert tracker.stats("m").breaker is BreakerState.OPEN
    assert not tracker.breaker("m").allow()
    assert tracker.breaker("other").allow()
    clock.advance(10)
    assert tracker.breaker("m").allow()
    tracker.success("m", 50)
    assert tracker.stats("m").breaker is BreakerState.CLOSED


def test_a_rejected_request_says_the_provider_is_up() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, BreakerConfig(failure_threshold=1, cooldown_seconds=10))
    tracker.failure("m")
    clock.advance(10)
    assert tracker.breaker("m").allow()
    tracker.answered("m")
    assert tracker.stats("m").breaker is BreakerState.CLOSED
    assert tracker.stats("m").calls == 1


def test_a_rate_limit_gives_back_the_trial_call_of_a_half_open_breaker() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, BreakerConfig(failure_threshold=1, cooldown_seconds=10))
    tracker.failure("m")
    clock.advance(10)
    assert tracker.breaker("m").allow()
    assert not tracker.breaker("m").allow()
    tracker.rate_limit("m", 1)
    assert tracker.breaker("m").allow()
