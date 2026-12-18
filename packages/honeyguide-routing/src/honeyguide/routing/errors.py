"""Errors raised by the router."""

from __future__ import annotations

from collections.abc import Sequence

from honeyguide.core.errors import BudgetExceededError, PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import RouteAttempt

__all__ = [
    "AllModelsFailedError",
    "CallOverBudgetError",
    "InvalidOutputError",
    "ModelsRateLimitedError",
    "ModelsUnavailableError",
    "NoRouteError",
    "ProviderAccessError",
    "StreamInterruptedError",
]


def _summary(attempts: Sequence[RouteAttempt]) -> str:
    parts = [
        f"{attempt.model}: {attempt.outcome}" + (f" ({attempt.error})" if attempt.error else "")
        for attempt in attempts
    ]
    return "; ".join(parts) if parts else "no model was tried"


class NoRouteError(PermanentError):
    """No model in the catalog may serve the request.

    :attr:`filtered` maps every model to the reason it was ruled out. Retrying the same
    request does not help: the request, the catalog or the policy has to change.
    """

    def __init__(self, message: str, *, filtered: dict[str, str] | None = None) -> None:
        self.reason = message
        self.filtered: dict[str, str] = dict(filtered or {})
        detail = "; ".join(f"{model}: {reason}" for model, reason in self.filtered.items())
        super().__init__(f"{message} ({detail})" if detail else message)


class CallOverBudgetError(BudgetExceededError):
    """The budget is not used up, but what is left does not cover this call.

    The router estimates what a call will cost before it makes it. When no eligible model
    fits in the rest of the tenant's or the workflow's budget, the call is refused with
    this error instead of going over.
    """

    def __init__(self, limit: str, *, used: float, allowed: float, scope: str) -> None:
        super().__init__(limit, used=used, allowed=allowed, scope=scope)
        self.args = (
            f"{scope} budget does not cover this call: {limit} used {used:g} of {allowed:g}, "
            "and the call is estimated to go over what is left",
        )


class AllModelsFailedError(PermanentError):
    """Every model that was tried failed in a way that a retry will not fix."""

    def __init__(self, attempts: Sequence[RouteAttempt]) -> None:
        self.attempts: list[RouteAttempt] = list(attempts)
        super().__init__(f"every model failed: {_summary(attempts)}")


class ModelsUnavailableError(TransientError):
    """Every model that was tried failed, and at least one failure may pass (a timeout,
    a server error, an open circuit breaker). Retrying later can succeed."""

    def __init__(self, attempts: Sequence[RouteAttempt], *, retry_after: float | None = None) -> None:
        self.attempts: list[RouteAttempt] = list(attempts)
        self.retry_after = retry_after
        """Seconds until the first circuit breaker lets a trial call through, when that is
        what stands in the way."""
        super().__init__(f"no model is available: {_summary(attempts)}")


class ModelsRateLimitedError(RateLimitedError):
    """Every eligible model is rate limited. ``retry_after`` is the shortest wait."""

    def __init__(self, attempts: Sequence[RouteAttempt], *, retry_after: float | None = None) -> None:
        self.attempts: list[RouteAttempt] = list(attempts)
        super().__init__(
            f"every model is rate limited: {_summary(attempts)}", retry_after=retry_after, resource="model"
        )


class InvalidOutputError(PermanentError):
    """The model's answer did not satisfy the requested schema and the policy says to raise."""

    def __init__(self, model: str, errors: Sequence[str], attempts: Sequence[RouteAttempt] = ()) -> None:
        self.model = model
        self.errors: list[str] = list(errors)
        self.attempts: list[RouteAttempt] = list(attempts)
        super().__init__(
            f"{model} returned output that does not fit the schema: {'; '.join(self.errors[:5])}"
        )


class ProviderAccessError(PermanentError):
    """A provider refuses the account: bad credentials, no permission, a billing problem
    or a spend cap.

    Unlike other permanent errors this one says nothing about the request, so the next
    request will fail the same way. The router counts it against the model's circuit
    breaker and moves on to the next model.
    """


class StreamInterruptedError(TransientError):
    """A stream failed after part of the answer was already delivered.

    The router does not switch models in the middle of an answer, because the caller has
    already seen the first part. Start the call again to get a complete answer.
    """
