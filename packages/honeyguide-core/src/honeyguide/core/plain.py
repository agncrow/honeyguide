"""Plain functions as nodes and steps.

A node or a step may be a plain function instead of an ``async def``. A plain step runs in
a worker thread, like a plain tool, so a slow one does not hold up the other runs of the
process. A plain node runs in a worker thread too, and is given a :class:`SyncContext`:
the methods of the :class:`~honeyguide.core.Context`, called without ``await``::

    def price(ctx: SyncContext, state: Quote) -> dict[str, Any]:
        rate = fetch_rate(ctx, state.currency)  # a step, plain or async
        return {"total": state.amount * rate}

Each call is carried to the event loop of the run and journaled exactly as the same call
in an async node, so a plain node is resumed after a crash in the same way: what it had
done already is served from the journal.

A plain node makes its calls one at a time; there is no ``asyncio.gather``. A thread
cannot be stopped, so when the attempt of a plain node is over (it ran out of time, or the
worker lost the run) its thread runs on until its next call to the context. That call
raises :class:`asyncio.CancelledError`, and nothing the thread does reaches the journal
any more.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import threading
from collections.abc import Callable, Collection, Coroutine, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from pydantic import BaseModel

from .actions import ActionDescription, ActionResult
from .budget import BudgetUsage
from .connectors import Record
from .context import Context, RunMode
from .handoff import Handoff
from .llm import ModelRequest, ModelResponse
from .memory import ContextBundle, ContextQuery, MemoryWrite, MemoryWriteResult
from .provenance import Provenance
from .refs import ContextRef
from .scope import Scope

if TYPE_CHECKING:
    from .step import StepFunction
    from .tools import Tool

__all__ = ["SyncContext", "is_async_callable"]

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

_OVER = "the attempt of this node is over; nothing it does now reaches the journal"
_ON_LOOP = (
    "a SyncContext was called on the thread of its own event loop, which would wait for "
    "itself; call the plain node in another thread, for example with "
    "await asyncio.to_thread(node, SyncContext(ctx), state)"
)


def is_async_callable(fn: object) -> bool:
    """Whether calling ``fn`` gives a coroutine: an async function or method, or an object
    whose ``__call__`` is async."""
    return inspect.iscoroutinefunction(fn) or (
        callable(fn) and inspect.iscoroutinefunction(type(fn).__call__)
    )


class _Gate:
    """Whether the attempt of a node is still on, shared by a context and its quarantine copies."""

    def __init__(self) -> None:
        self.open = True
        self.lock = threading.Lock()
        self.pending: set[concurrent.futures.Future[Any]] = set()

    async def guard(self, coro: Coroutine[Any, Any, T]) -> T:
        # Checked on the event loop, where close() runs too, so no call starts after it.
        if not self.open:
            coro.close()
            raise asyncio.CancelledError(_OVER)
        return await coro

    def close(self) -> None:
        self.open = False
        with self.lock:
            pending = list(self.pending)
        for future in pending:
            future.cancel()


class SyncContext:
    """The context of a plain function node: the methods of :class:`Context`, without ``await``.

    Honeyguide makes one for each visit of a plain node. To call a plain node in a test,
    wrap a :class:`~honeyguide.core.testing.LocalContext` in one:
    ``price(SyncContext(ctx), state)``. In an async test, call the node in a thread:
    ``await asyncio.to_thread(price, SyncContext(ctx), state)``.
    """

    def __init__(
        self,
        context: Context,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        _gate: _Gate | None = None,
    ) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        self._ctx = context
        self._loop = loop
        self._gate = _gate or _Gate()

    def close(self) -> None:
        """End the attempt of the node. Honeyguide calls this when the visit is over.

        A call that is still waiting is cancelled, and every later call raises
        :class:`asyncio.CancelledError`.
        """
        self._gate.close()

    def _wait(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run ``coro`` on the run's event loop and wait for its result in this thread."""
        loop = self._loop
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None:
            if running is not None:
                coro.close()
                raise RuntimeError(_ON_LOOP)
            # No event loop anywhere: a test calls the node directly.
            return asyncio.run(coro)
        if running is loop:
            coro.close()
            raise RuntimeError(_ON_LOOP)
        gate = self._gate
        if not gate.open:
            coro.close()
            raise asyncio.CancelledError(_OVER)
        future = asyncio.run_coroutine_threadsafe(gate.guard(coro), loop)
        with gate.lock:
            gate.pending.add(future)
        try:
            return future.result()
        except concurrent.futures.CancelledError:
            raise asyncio.CancelledError(_OVER) from None
        finally:
            with gate.lock:
                gate.pending.discard(future)

    def _sync(self, fn: Callable[[], T]) -> T:
        """Call ``fn`` on the run's event loop, which owns the visit's state."""
        if self._loop is None:
            return fn()

        async def call() -> T:
            return fn()

        return self._wait(call())

    # -- the visit ----------------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return self._ctx.run_id

    @property
    def workflow(self) -> str:
        return self._ctx.workflow

    @property
    def workflow_version(self) -> str:
        return self._ctx.workflow_version

    @property
    def node(self) -> str:
        return self._ctx.node

    @property
    def visit_id(self) -> str:
        return self._ctx.visit_id

    @property
    def scope(self) -> Scope:
        return self._ctx.scope

    @property
    def mode(self) -> RunMode:
        return self._ctx.mode

    @property
    def handoff(self) -> Handoff | None:
        """The typed handoff delivered to this node visit, if it was reached by a handoff."""
        return self._ctx.handoff

    # -- taint --------------------------------------------------------------------------

    @property
    def taint(self) -> Provenance:
        """Provenance of everything that has entered this node visit so far."""
        return self._sync(lambda: self._ctx.taint)

    def add_taint(self, provenance: Provenance | None) -> None:
        """Record that data with this provenance influenced the visit. Taint only ever grows."""
        self._sync(lambda: self._ctx.add_taint(provenance))

    @contextmanager
    def quarantine(self) -> Iterator[SyncContext]:
        """:meth:`Context.quarantine <honeyguide.core.Context.quarantine>` for a plain node."""
        manager = self._ctx.quarantine()
        child = self._sync(manager.__enter__)
        try:
            yield SyncContext(child, loop=self._loop, _gate=self._gate)
        finally:
            self._sync(lambda: manager.__exit__(None, None, None))

    def release(self, value: T, *, allowed: Collection[str] | None = None, pattern: str | None = None) -> T:
        """:meth:`Context.release <honeyguide.core.Context.release>` for a plain node."""
        return self._sync(lambda: self._ctx.release(value, allowed=allowed, pattern=pattern))

    # -- durable effects ----------------------------------------------------------------

    def step(self, fn: StepFunction[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run a step, or return its journaled result if it already ran."""
        return self._wait(self._ctx.step(fn, *args, **kwargs))

    def model(self, request: ModelRequest) -> ModelResponse:
        """Call a model through the gateway. The response is journaled and never paid for twice."""
        return self._wait(self._ctx.model(request))

    def tool(self, tool: Tool, arguments: Mapping[str, Any]) -> Any:
        """Validate arguments, run a tool and label its result with the tool's trust level."""
        return self._wait(self._ctx.tool(tool, arguments))

    def propose(
        self,
        action: str,
        params: Mapping[str, Any] | BaseModel,
        *,
        rationale: str = "",
        evidence: Sequence[ContextRef] = (),
    ) -> ActionResult:
        """Propose a write. The action plane decides, executes, verifies and records it."""
        return self._wait(self._ctx.propose(action, params, rationale=rationale, evidence=evidence))

    def describe_action(self, action: str) -> ActionDescription:
        """Describe a registered action so it can be offered to a model as a tool."""
        return self._sync(lambda: self._ctx.describe_action(action))

    def lookup(
        self, connector: str, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        """Read one record live from a system of record (a just-in-time lookup)."""
        return self._wait(self._ctx.lookup(connector, object_type, record_id, fields=fields))

    def query(
        self,
        connector: str,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        """Find records live in a system of record."""
        return self._wait(self._ctx.query(connector, object_type, where, fields=fields, limit=limit))

    def retrieve(self, query: ContextQuery | str, **options: Any) -> ContextBundle:
        """Assemble context from memory. Access filters apply before retrieval."""
        return self._wait(self._ctx.retrieve(query, **options))

    def remember(self, write: MemoryWrite) -> MemoryWriteResult:
        """Propose a memory write. It is validated, attributed and labelled with the current taint."""
        return self._wait(self._ctx.remember(write))

    def sleep(self, seconds: float) -> None:
        """Sleep durably. Long sleeps release the worker and survive restarts."""
        self._wait(self._ctx.sleep(seconds))

    def wait_signal(self, name: str, *, timeout: float | None = None) -> Any:
        """Wait for an external signal. Returns its payload, or ``None`` on timeout."""
        return self._wait(self._ctx.wait_signal(name, timeout=timeout))

    def now(self) -> float:
        """The current time, journaled so re-execution sees the same value."""
        return self._wait(self._ctx.now())

    def random(self) -> float:
        """A deterministic pseudo-random number in ``[0, 1)``, stable across re-execution."""
        return self._sync(self._ctx.random)

    def uuid(self) -> str:
        """A deterministic unique id, stable across re-execution."""
        return self._sync(self._ctx.uuid)

    def elapsed(self) -> float:
        """Seconds since this node visit started, measured in a replay-safe way."""
        return self._sync(self._ctx.elapsed)

    def pinned(self, key: str, loader: Callable[[], Any]) -> Any:
        """Load a value once per run and keep it for the run's lifetime.

        ``loader`` may be a plain function, which then runs in a worker thread, or an
        async one.
        """
        if is_async_callable(loader):
            return self._wait(self._ctx.pinned(key, loader))

        async def load() -> Any:
            return await asyncio.to_thread(loader)

        return self._wait(self._ctx.pinned(key, load))

    def emit(self, name: str, payload: Mapping[str, Any] | None = None) -> None:
        """Add a custom event to the trace."""
        self._wait(self._ctx.emit(name, payload))

    @property
    def usage(self) -> BudgetUsage:
        """Tokens, cost and call counts consumed by this node visit so far."""
        return self._sync(lambda: self._ctx.usage)

    def __repr__(self) -> str:
        return f"<SyncContext {self._ctx.node!r} of run {self._ctx.run_id!r}>"
