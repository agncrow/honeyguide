"""Steps: named units of durable work.

A step is the unit the journal records. Its result is written before the workflow moves
on, so after a crash a finished step is never executed again. Only the step that was in
flight when the worker died is repeated, which is why steps should be idempotent, and why
writes to external systems go through the action plane instead of a step.

A step may be an async function or a plain one. A plain function runs in a worker thread,
so a slow one does not hold up the other runs of the process.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Coroutine
from typing import (
    TYPE_CHECKING,
    Any,
    Concatenate,
    Generic,
    ParamSpec,
    Protocol,
    TypeVar,
    get_type_hints,
    overload,
)

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .canonical import to_jsonable
from .errors import ConfigurationError, PermanentError, TransientError
from .provenance import TrustLevel

if TYPE_CHECKING:
    from .context import Context
    from .plain import SyncContext

__all__ = ["RetryPolicy", "StepFunction", "step"]

P = ParamSpec("P")
R = TypeVar("R")


class RetryPolicy(BaseModel):
    """How a failed call is retried. Only transient failures are retried."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_attempts: int = Field(default=3, ge=1)
    initial_delay: float = Field(default=0.5, ge=0)
    backoff: float = Field(default=2.0, ge=1)
    max_delay: float = Field(default=60.0, ge=0)
    jitter: float = Field(default=0.1, ge=0, le=1)

    @classmethod
    def none(cls) -> RetryPolicy:
        return cls(max_attempts=1)

    def delay(self, attempt: int, rand: float = 0.5) -> float:
        """Delay before retrying after ``attempt`` failed attempts. ``rand`` is in ``[0, 1)``."""
        base = min(self.max_delay, self.initial_delay * (self.backoff ** max(0, attempt - 1)))
        spread = base * self.jitter
        return max(0.0, base - spread + 2 * spread * rand)

    @staticmethod
    def is_retryable(exc: BaseException) -> bool:
        if isinstance(exc, PermanentError):
            return False
        return isinstance(exc, TransientError | TimeoutError | ConnectionError | asyncio.TimeoutError)


class StepFunction(Generic[P, R]):
    """A function wrapped by :func:`step`. Call it with the context as the first argument."""

    def __init__(
        self,
        fn: Callable[P, Awaitable[R]] | Callable[P, R],
        *,
        name: str | None = None,
        retry: RetryPolicy | None = None,
        timeout: float | None = None,
        idempotent: bool = True,
        version: str = "1",
        trust: TrustLevel | str | None = None,
    ) -> None:
        from .plain import is_async_callable

        if not callable(fn):
            raise ConfigurationError(f"step {fn!r} must be a function")
        self.fn: Callable[P, Any] = fn
        self.plain = not is_async_callable(fn)
        """Whether the function is a plain one, which runs in a worker thread."""
        self.name = name or fn.__name__
        self.retry = retry or RetryPolicy()
        self.timeout = timeout
        self.idempotent = idempotent
        self.version = version
        self.trust = TrustLevel.parse(trust) if trust is not None else None
        self.__name__ = self.name
        self.__doc__ = fn.__doc__
        self._signature = inspect.signature(fn)
        try:
            hints = get_type_hints(fn)
        except Exception:
            hints = {}
        self.result_adapter: TypeAdapter[Any] = TypeAdapter(hints.get("return", Any))

    @overload
    def __call__(self, ctx: SyncContext, /, *args: P.args, **kwargs: P.kwargs) -> R: ...

    @overload
    def __call__(self, ctx: Context, /, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]: ...

    def __call__(self, ctx: Context | SyncContext, /, *args: P.args, **kwargs: P.kwargs) -> Any:
        """Run the step through ``ctx``: ``await fetch(ctx, ...)`` in an async node,
        ``fetch(ctx, ...)`` in a plain one."""
        return ctx.step(self, *args, **kwargs)

    async def invoke(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Execute the function itself, without the journal: a plain one in a worker thread."""
        if self.plain:
            return await asyncio.to_thread(self.fn, *args, **kwargs)  # type: ignore[no-any-return]
        return await self.fn(*args, **kwargs)  # type: ignore[no-any-return]

    def bind(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        """The call's arguments by parameter name, as JSON types, for the journal."""
        bound = self._signature.bind(*args, **kwargs)
        bound.apply_defaults()
        result: dict[str, Any] = to_jsonable(dict(bound.arguments))
        return result

    def __repr__(self) -> str:
        return f"<step {self.name}>"


class StepDecorator(Protocol):
    """What ``step(...)`` with options returns: it turns a function into a step."""

    @overload
    def __call__(self, fn: Callable[P, Awaitable[R]], /) -> StepFunction[P, R]: ...

    @overload
    def __call__(self, fn: Callable[P, R], /) -> StepFunction[P, R]: ...


@overload
def step(fn: Callable[P, Awaitable[R]], /) -> StepFunction[P, R]: ...


@overload
def step(fn: Callable[P, R], /) -> StepFunction[P, R]: ...


@overload
def step(
    *,
    name: str | None = None,
    retry: RetryPolicy | None = None,
    timeout: float | None = None,
    idempotent: bool = True,
    version: str = "1",
    trust: TrustLevel | str | None = None,
) -> StepDecorator: ...


def step(
    fn: Callable[P, Any] | None = None,
    /,
    *,
    name: str | None = None,
    retry: RetryPolicy | None = None,
    timeout: float | None = None,
    idempotent: bool = True,
    version: str = "1",
    trust: TrustLevel | str | None = None,
) -> Any:
    """Mark a function as a durable step.

    ::

        @step(retry=RetryPolicy(max_attempts=5), timeout=10)
        async def fetch_enrichment(domain: str) -> Enrichment: ...


        # inside a node:
        data = await fetch_enrichment(ctx, "example.com")

    The function may be a plain one, which runs in a worker thread. A plain function's
    thread cannot be stopped: when the step runs out of time, the thread runs to its end
    and its result is dropped.

    Set ``idempotent=False`` for a step that must not run twice. If a worker dies while
    such a step is in flight, the run stops for attention instead of repeating it.

    Set ``trust`` when the step brings data in from outside (an HTTP API, a file). Its
    result is then labelled with that trust level, like a tool result. Leave it unset for
    a step that only computes over its arguments.
    """

    def wrap(inner: Callable[P, Any]) -> StepFunction[P, Any]:
        return StepFunction(
            inner,
            name=name,
            retry=retry,
            timeout=timeout,
            idempotent=idempotent,
            version=version,
            trust=trust,
        )

    if fn is not None:
        return wrap(fn)
    return wrap


StepCallable = Callable[Concatenate["Context", P], Awaitable[R]]
