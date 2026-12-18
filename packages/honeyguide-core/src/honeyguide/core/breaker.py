"""Circuit breakers and token buckets.

Both model providers and connectors sit behind a circuit breaker: after repeated failures
the breaker opens and calls fail fast instead of piling onto a struggling dependency.
After a cool-down it lets one trial call through and closes again if that succeeds.
"""

from __future__ import annotations

import enum
from collections import deque

from pydantic import BaseModel, ConfigDict, Field

from .clock import Clock, SystemClock
from .errors import CircuitOpenError

__all__ = ["BreakerConfig", "BreakerRegistry", "BreakerState", "CircuitBreaker", "TokenBucket"]


class BreakerState(enum.StrEnum):
    """``closed``: calls pass. ``open``: calls are refused. ``half_open``: the cool-down is
    over and a trial call decides whether the breaker closes or opens again."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class BreakerConfig(BaseModel):
    """When a circuit breaker opens and how it recovers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    failure_threshold: int = Field(default=5, ge=1)
    """Consecutive failures that open the breaker."""
    failure_rate: float | None = Field(default=None, gt=0, le=1)
    """Alternatively, open when this share of the last ``window`` calls failed."""
    window: int = Field(default=20, ge=1)
    """How many recent calls ``failure_rate`` looks at."""
    cooldown_seconds: float = Field(default=30.0, ge=0)
    """How long an open breaker refuses calls before it lets a trial call through."""
    half_open_max_calls: int = Field(default=1, ge=1)
    """How many trial calls may be under way at once."""


class CircuitBreaker:
    """A per-dependency circuit breaker. Not shared between processes."""

    def __init__(self, name: str, config: BreakerConfig | None = None, clock: Clock | None = None) -> None:
        self.name = name
        self.config = config or BreakerConfig()
        self._clock = clock or SystemClock()
        self._state = BreakerState.CLOSED
        self._consecutive_failures = 0
        self._recent: deque[bool] = deque(maxlen=self.config.window)
        self._opened_at = 0.0
        self._half_open_at = 0.0
        self._half_open_calls = 0

    @property
    def state(self) -> BreakerState:
        now = self._clock.now()
        if self._state is BreakerState.OPEN and now - self._opened_at >= self.config.cooldown_seconds:
            self._state = BreakerState.HALF_OPEN
            self._half_open_at = now
            self._half_open_calls = 0
        return self._state

    @property
    def retry_after(self) -> float:
        """Seconds until the breaker will allow a trial call (0 if it would allow one now)."""
        if self.state is not BreakerState.OPEN:
            return 0.0
        return max(0.0, self.config.cooldown_seconds - (self._clock.now() - self._opened_at))

    def allow(self) -> bool:
        """True if a call may proceed. In the half-open state only a limited number may."""
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.OPEN:
            return False
        now = self._clock.now()
        waited = now - self._half_open_at
        if (
            self._half_open_calls >= self.config.half_open_max_calls
            and waited > 0
            and waited >= self.config.cooldown_seconds
        ):
            # The trial calls never reported back (their caller died). Let new ones through.
            self._half_open_calls = 0
            self._half_open_at = now
        if self._half_open_calls < self.config.half_open_max_calls:
            self._half_open_calls += 1
            return True
        return False

    def release(self) -> None:
        """Give back a call that :meth:`allow` granted and that was never made."""
        if self._state is BreakerState.HALF_OPEN and self._half_open_calls > 0:
            self._half_open_calls -= 1

    def check(self) -> None:
        """Raise :class:`CircuitOpenError` unless a call may proceed."""
        if not self.allow():
            raise CircuitOpenError(self.name, retry_after=self.retry_after)

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._recent.append(True)
        if self._state is not BreakerState.CLOSED:
            self._state = BreakerState.CLOSED
            self._recent.clear()

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        self._recent.append(False)
        if self._state is BreakerState.HALF_OPEN:
            self._trip()
            return
        if self._consecutive_failures >= self.config.failure_threshold:
            self._trip()
            return
        rate = self.config.failure_rate
        if rate is not None and len(self._recent) >= self.config.window:
            failures = sum(1 for ok in self._recent if not ok)
            if failures / len(self._recent) >= rate:
                self._trip()

    def trip(self) -> None:
        """Open the breaker by hand."""
        self._trip()

    def reset(self) -> None:
        self._state = BreakerState.CLOSED
        self._consecutive_failures = 0
        self._recent.clear()

    def _trip(self) -> None:
        self._state = BreakerState.OPEN
        self._opened_at = self._clock.now()
        self._half_open_calls = 0


class BreakerRegistry:
    """Creates and remembers one breaker per name."""

    def __init__(self, config: BreakerConfig | None = None, clock: Clock | None = None) -> None:
        self._config = config or BreakerConfig()
        self._clock = clock or SystemClock()
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, name: str, config: BreakerConfig | None = None) -> CircuitBreaker:
        breaker = self._breakers.get(name)
        if breaker is None:
            breaker = CircuitBreaker(name, config or self._config, self._clock)
            self._breakers[name] = breaker
        return breaker

    def states(self) -> dict[str, BreakerState]:
        return {name: breaker.state for name, breaker in self._breakers.items()}


class TokenBucket:
    """A token bucket rate limiter. ``acquire`` never sleeps; it reports how long to wait."""

    def __init__(
        self, rate_per_second: float, capacity: float | None = None, clock: Clock | None = None
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self.rate = rate_per_second
        self.capacity = capacity if capacity is not None else max(1.0, rate_per_second)
        self._clock = clock or SystemClock()
        self._tokens = self.capacity
        self._updated = self._clock.now()

    def _refill(self) -> None:
        now = self._clock.now()
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._updated = now

    def acquire(self, tokens: float = 1.0) -> float:
        """Take ``tokens`` if available and return 0. Otherwise return the seconds until they will be."""
        self._refill()
        if self._tokens >= tokens:
            self._tokens -= tokens
            return 0.0
        return (tokens - self._tokens) / self.rate

    @property
    def available(self) -> float:
        self._refill()
        return self._tokens
