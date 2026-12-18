"""What the router has seen of each model lately: successes, failures, speed and cool-downs."""

from __future__ import annotations

from collections import deque

from pydantic import BaseModel, ConfigDict

from honeyguide.core.breaker import BreakerConfig, BreakerRegistry, BreakerState, CircuitBreaker
from honeyguide.core.clock import Clock
from honeyguide.core.errors import ConfigurationError

__all__ = ["HealthTracker", "ModelStats"]

_LATENCY_SMOOTHING = 0.2
_MAX_BACKOFF_SECONDS = 60.0


class ModelStats(BaseModel):
    """A snapshot of one model's recent behaviour, as returned by ``Router.stats``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    calls: int = 0
    """Calls that reached the provider and got a verdict (success or failure)."""
    failures: int = 0
    """Calls that failed for a reason on the provider's side."""
    rate_limited: int = 0
    """Calls the provider turned away with a rate limit."""
    reliability: float = 1.0
    """Share of the recent calls that succeeded, between 0 and 1. A model with no recent
    calls counts as fully reliable."""
    latency_ms: float | None = None
    """Recent average time of a successful call."""
    breaker: BreakerState = BreakerState.CLOSED
    """State of the model's circuit breaker."""
    cooldown_seconds: float = 0.0
    """How long the model is still set aside after a rate limit."""


class _Health:
    def __init__(self, window: int) -> None:
        self.outcomes: deque[tuple[float, bool]] = deque(maxlen=window)
        """When each recent call ended and whether it succeeded."""
        self.calls = 0
        self.failures = 0
        self.rate_limited = 0
        self.latency_ms: float | None = None
        self.latency_samples = 0
        self.cooldown_until = 0.0
        self.strikes = 0

    def reliability(self, since: float) -> float:
        """Share of the calls since a point in time that succeeded.

        One is added to both sides of the fraction, so a model with no recent calls counts
        as fully reliable and a single failure does not count as total failure.
        """
        while self.outcomes and self.outcomes[0][0] < since:
            self.outcomes.popleft()
        return (sum(ok for _, ok in self.outcomes) + 1) / (len(self.outcomes) + 1)


class HealthTracker:
    """Per-model health, kept in this process.

    Reliability looks at a model's last ``window`` calls and at none that ended more than
    ``horizon_seconds`` ago. The time limit matters for a model that stopped being chosen
    after it failed: once its failures are old enough it counts as reliable again, gets
    another chance, and is demoted again if it still fails.
    """

    def __init__(
        self,
        clock: Clock,
        breaker: BreakerConfig | None = None,
        window: int = 50,
        horizon_seconds: float = 300.0,
    ) -> None:
        if horizon_seconds <= 0:
            raise ConfigurationError("the health horizon must be a positive number of seconds")
        self._clock = clock
        self._window = max(1, window)
        self._horizon = horizon_seconds
        self._models: dict[str, _Health] = {}
        self._breakers = BreakerRegistry(breaker, clock)

    def _get(self, model: str) -> _Health:
        health = self._models.get(model)
        if health is None:
            health = _Health(self._window)
            self._models[model] = health
        return health

    def breaker(self, model: str) -> CircuitBreaker:
        return self._breakers.get(model)

    def cooldown(self, model: str) -> float:
        """Seconds until a rate-limited model may be tried again. 0 when it may be tried now."""
        return max(0.0, self._get(model).cooldown_until - self._clock.now())

    def success(self, model: str, latency_ms: float) -> None:
        health = self._get(model)
        health.calls += 1
        health.outcomes.append((self._clock.now(), True))
        health.strikes = 0
        health.latency_samples += 1
        if health.latency_ms is None:
            health.latency_ms = latency_ms
        else:
            health.latency_ms += _LATENCY_SMOOTHING * (latency_ms - health.latency_ms)
        self.breaker(model).record_success()

    def failure(self, model: str) -> None:
        health = self._get(model)
        health.calls += 1
        health.failures += 1
        health.outcomes.append((self._clock.now(), False))
        self.breaker(model).record_failure()

    def answered(self, model: str) -> None:
        """The provider answered, but rejected the request itself. That says the provider
        is up and nothing about how reliable the model is."""
        self.breaker(model).record_success()

    def rate_limit(self, model: str, retry_after: float | None) -> float:
        """Set a model aside after a rate limit. Returns the length of the cool-down.

        The provider's ``retry_after`` is used when it gave one. Otherwise the wait
        doubles with every rate limit in a row, from one second up to one minute.
        """
        health = self._get(model)
        health.rate_limited += 1
        health.strikes += 1
        if retry_after is not None and retry_after > 0:
            delay = retry_after
        else:
            delay = min(_MAX_BACKOFF_SECONDS, 2.0 ** (health.strikes - 1))
        health.cooldown_until = max(health.cooldown_until, self._clock.now() + delay)
        self.breaker(model).release()
        return delay

    def reliability(self, model: str) -> float:
        return self._get(model).reliability(self._clock.now() - self._horizon)

    def latency(self, model: str, min_samples: int = 1) -> float | None:
        health = self._get(model)
        return health.latency_ms if health.latency_samples >= min_samples else None

    def stats(self, model: str) -> ModelStats:
        health = self._get(model)
        return ModelStats(
            model=model,
            calls=health.calls,
            failures=health.failures,
            rate_limited=health.rate_limited,
            reliability=round(health.reliability(self._clock.now() - self._horizon), 4),
            latency_ms=health.latency_ms,
            breaker=self.breaker(model).state,
            cooldown_seconds=self.cooldown(model),
        )
