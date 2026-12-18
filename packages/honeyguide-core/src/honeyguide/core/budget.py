"""Budgets: the bound that every agent loop and every run carries.

A budget limits iterations, wall-clock time, tokens, money and tool calls. When any limit
is reached the loop ends in an explicit ``Stop`` or ``Escalate`` state. Nothing in
Honeyguide loops without a bound.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .errors import BudgetExceededError

__all__ = ["Budget", "BudgetUsage"]


class Budget(BaseModel):
    """Limits for one agent loop or one run. ``None`` disables a limit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_iterations: int | None = Field(default=12, ge=1)
    max_seconds: float | None = Field(default=600.0, gt=0)
    max_tokens: int | None = Field(default=200_000, ge=1)
    max_cost_usd: float | None = Field(default=5.0, ge=0)
    max_tool_calls: int | None = Field(default=40, ge=0)
    max_model_calls: int | None = Field(default=None, ge=1)

    @classmethod
    def unlimited(cls) -> Budget:
        """A budget with every limit disabled. Use only in tests."""
        return cls(
            max_iterations=None,
            max_seconds=None,
            max_tokens=None,
            max_cost_usd=None,
            max_tool_calls=None,
            max_model_calls=None,
        )

    def tightest(self, other: Budget | None) -> Budget:
        """Combine two budgets, keeping the smaller limit for each dimension."""
        if other is None:
            return self

        def pick(a: float | None, b: float | None) -> float | None:
            if a is None:
                return b
            if b is None:
                return a
            return min(a, b)

        def pick_int(a: int | None, b: int | None) -> int | None:
            value = pick(a, b)
            return None if value is None else int(value)

        return Budget(
            max_iterations=pick_int(self.max_iterations, other.max_iterations),
            max_seconds=pick(self.max_seconds, other.max_seconds),
            max_tokens=pick_int(self.max_tokens, other.max_tokens),
            max_cost_usd=pick(self.max_cost_usd, other.max_cost_usd),
            max_tool_calls=pick_int(self.max_tool_calls, other.max_tool_calls),
            max_model_calls=pick_int(self.max_model_calls, other.max_model_calls),
        )


class BudgetUsage(BaseModel):
    """What has been spent so far against a :class:`Budget`."""

    model_config = ConfigDict(extra="forbid")

    iterations: int = 0
    seconds: float = 0.0
    tokens: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    model_calls: int = 0

    def add(self, other: BudgetUsage) -> BudgetUsage:
        return BudgetUsage(
            iterations=self.iterations + other.iterations,
            seconds=max(self.seconds, other.seconds),
            tokens=self.tokens + other.tokens,
            cost_usd=self.cost_usd + other.cost_usd,
            tool_calls=self.tool_calls + other.tool_calls,
            model_calls=self.model_calls + other.model_calls,
        )

    def exceeded(self, budget: Budget) -> tuple[str, float, float] | None:
        """Return ``(limit, used, allowed)`` for the first limit that is exceeded, else ``None``."""
        checks: list[tuple[str, float, float | None]] = [
            ("max_iterations", self.iterations, budget.max_iterations),
            ("max_seconds", self.seconds, budget.max_seconds),
            ("max_tokens", self.tokens, budget.max_tokens),
            ("max_cost_usd", self.cost_usd, budget.max_cost_usd),
            ("max_tool_calls", self.tool_calls, budget.max_tool_calls),
            ("max_model_calls", self.model_calls, budget.max_model_calls),
        ]
        for name, used, allowed in checks:
            if allowed is not None and used > allowed:
                return name, float(used), float(allowed)
        return None

    def check(self, budget: Budget, *, scope: str = "loop") -> None:
        """Raise :class:`BudgetExceededError` if any limit is exceeded."""
        hit = self.exceeded(budget)
        if hit is not None:
            limit, used, allowed = hit
            raise BudgetExceededError(limit, used=used, allowed=allowed, scope=scope)

    def would_exceed_iterations(self, budget: Budget) -> bool:
        """True if starting one more iteration would pass ``max_iterations``."""
        return budget.max_iterations is not None and self.iterations >= budget.max_iterations
