"""Exception hierarchy shared by every Honeyguide package."""

from __future__ import annotations

from typing import Any

__all__ = [
    "BudgetExceededError",
    "CallFailedError",
    "CircuitOpenError",
    "ConcurrentUpdateError",
    "ConfigurationError",
    "GraphError",
    "HoneyguideError",
    "KillSwitchEngagedError",
    "LeaseLostError",
    "NonDeterminismError",
    "NotFoundError",
    "PermanentError",
    "RateLimitedError",
    "ReplayDivergenceError",
    "RunCancelledError",
    "TenantIsolationError",
    "TransientError",
    "UncertainOutcomeError",
    "ValidationFailedError",
    "VersionConflictError",
    "VersionUnavailableError",
]


class HoneyguideError(Exception):
    """Base class for all Honeyguide errors."""


class ConfigurationError(HoneyguideError):
    """The framework was configured or wired incorrectly."""


class GraphError(HoneyguideError):
    """A graph definition is invalid."""


class NotFoundError(HoneyguideError):
    """A run, action, record or other entity does not exist (or is not visible to this tenant)."""


class ValidationFailedError(HoneyguideError):
    """A typed contract was violated (handoff payload, action parameters, state update)."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [])


class ConcurrentUpdateError(HoneyguideError):
    """Two parallel nodes wrote the same state field and no reducer was declared for it."""


class NonDeterminismError(HoneyguideError):
    """Re-executed workflow code issued a different call than the journal recorded.

    This means workflow code changed underneath an in-flight run, or the code has a source
    of non-determinism outside ``ctx`` (wall-clock time, randomness, iteration order).
    """


class ReplayDivergenceError(HoneyguideError):
    """A recorded replay asked for a call that is not in the recording."""

    def __init__(
        self, message: str, *, visit: str = "", call_seq: int = -1, expected: str = "", actual: str = ""
    ) -> None:
        super().__init__(message)
        self.visit = visit
        self.call_seq = call_seq
        self.expected = expected
        self.actual = actual


class BudgetExceededError(HoneyguideError):
    """A loop or run hit one of its budget limits."""

    def __init__(self, limit: str, *, used: float, allowed: float, scope: str = "loop") -> None:
        super().__init__(f"{scope} budget exceeded: {limit} used {used:g} of {allowed:g}")
        self.limit = limit
        self.used = used
        self.allowed = allowed
        self.scope = scope


class RunCancelledError(HoneyguideError):
    """The run was cancelled while this code was executing."""


class LeaseLostError(HoneyguideError):
    """This worker no longer owns the run. Another worker may have taken it over."""


class VersionUnavailableError(HoneyguideError):
    """The run is pinned to a graph version that this worker has not registered."""


class TenantIsolationError(HoneyguideError):
    """An operation tried to cross a tenant boundary."""


class KillSwitchEngagedError(HoneyguideError):
    """A kill switch is engaged for this scope; no writes may leave the system."""


class CircuitOpenError(HoneyguideError):
    """The circuit breaker for a provider or connector is open."""

    def __init__(self, name: str, *, retry_after: float | None = None) -> None:
        super().__init__(f"circuit breaker open for {name}")
        self.name = name
        self.retry_after = retry_after


# -- errors raised by things outside the process (models, tools, connectors) ----------


class TransientError(HoneyguideError):
    """A failure that may succeed if retried (timeouts, 5xx, connection resets)."""


class PermanentError(HoneyguideError):
    """A failure that will not succeed if retried (4xx, validation errors at the target)."""


class RateLimitedError(TransientError):
    """The target asked us to slow down."""

    def __init__(
        self, message: str = "rate limited", *, retry_after: float | None = None, resource: str = ""
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.resource = resource


class VersionConflictError(HoneyguideError):
    """A conditional write was refused because the record changed since it was read."""

    def __init__(
        self,
        message: str = "record version changed",
        *,
        expected: str | None = None,
        actual: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected = expected
        self.actual = actual


class UncertainOutcomeError(HoneyguideError):
    """A write may or may not have been applied (for example a timeout after the request was sent)."""


class CallFailedError(HoneyguideError):
    """A journaled call (step, tool, model call) failed permanently.

    The original exception type is kept in :attr:`error_type` so workflow code can branch
    on it. The same exception is raised again when the call is replayed from the journal,
    which keeps a resumed run on the same path as the original.
    """

    def __init__(
        self, name: str, error_type: str, message: str, *, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(f"{name} failed: {error_type}: {message}")
        self.name = name
        self.error_type = error_type
        self.message = message
        self.details: dict[str, Any] = dict(details or {})
