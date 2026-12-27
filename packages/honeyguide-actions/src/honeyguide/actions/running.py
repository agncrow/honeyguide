"""Where the functions behind :class:`~honeyguide.actions.SafeActions` run.

``SafeActions`` keeps its ledger on an event loop of its own and never runs a wrapped
function there, so that one that blocks, stops its loop or exits cannot hold up the ledger.
A function runs where it would run without ``SafeActions``, as far as there is such a place:

* a plain function in the thread that calls it, which waits for the answer anyway. What
  belongs to that thread, such as a SQLite connection, works as usual;
* an async function on the event loop of the code that awaits it, with the clients that
  belong to that loop;
* in a call that nobody waits for, which the housekeeping makes after an approval, an async
  function on the event loop that last awaited it, while that runs, and a plain function in a
  thread of its own.

No function is started twice for one attempt, also not when the thread or the loop that was
to run it goes away first.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import inspect
import logging
import os
import queue
import threading
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar

from honeyguide.core.errors import TransientError, UncertainOutcomeError

__all__ = ["CALLER", "Caller", "Home", "LoopThread", "Runner"]

log = logging.getLogger("honeyguide.actions.safe")

T = TypeVar("T")

_LOOK_SECONDS = 1.0
"""How often a call on somebody else's event loop looks whether that loop still runs."""
_GONE_AFTER = 5
"""After how many such looks in a row at a loop that stands still the loop counts as gone."""
_PATIENCE = 2.0
"""How long a thread that waits for its call lets a busy event loop take to start it."""
_LAST_WORDS = 5.0
"""How long a caller that is told to exit waits for the ledger to take down what happened."""


@dataclass(frozen=True)
class _Outcome:
    """How one run of a function went."""

    value: Any = None
    error: BaseException | None = None


_NOT_RUN = _Outcome()
"""The function was not started, and will not be."""


class _Job:
    """One run of a function. It starts at most once: whoever takes it first runs it or calls it off."""

    def __init__(self) -> None:
        self.done: concurrent.futures.Future[_Outcome] = concurrent.futures.Future()
        self._turn = threading.Lock()

    def take(self) -> bool:
        return self._turn.acquire(blocking=False)

    def finish(self, outcome: _Outcome) -> None:
        with contextlib.suppress(concurrent.futures.InvalidStateError):  # nobody waits for it any more
            self.done.set_result(outcome)

    def perform(self, fn: Callable[[], Any], context: contextvars.Context | None = None) -> _Outcome:
        """Run ``fn`` in this thread, in ``context`` or in the thread's own, unless the job is taken."""
        if not self.take():
            return _NOT_RUN
        outcome = _Outcome(error=RuntimeError("interrupted"))
        try:
            try:
                outcome = _Outcome(value=fn() if context is None else context.run(fn))
            except BaseException as exc:
                outcome = _Outcome(error=exc)
        finally:
            self.finish(outcome)
        return outcome


def _is_exit(error: BaseException | None) -> bool:
    """Whether an error is meant for the program and not for this call: ``SystemExit``, Ctrl-C."""
    return error is not None and not isinstance(error, Exception | asyncio.CancelledError | GeneratorExit)


_BLOCKED: Counter[int] = Counter()
"""The event loops, by ``id``, whose thread waits for a call right now, so that nothing runs on them."""
_BLOCKED_LOCK = threading.Lock()


def _blocked(loop: asyncio.AbstractEventLoop) -> bool:
    with _BLOCKED_LOCK:
        return id(loop) in _BLOCKED


@contextlib.contextmanager
def _blocking(loop: asyncio.AbstractEventLoop | None) -> Iterator[None]:
    """Take note that the thread of ``loop`` waits, if it is the thread of a loop."""
    if loop is None:
        yield
        return
    with _BLOCKED_LOCK:
        _BLOCKED[id(loop)] += 1
    try:
        yield
    finally:
        with _BLOCKED_LOCK:
            _BLOCKED[id(loop)] -= 1
            if not _BLOCKED[id(loop)]:
                del _BLOCKED[id(loop)]


def _after_fork() -> None:
    """In a forked process nothing waits yet, and no other thread can hold the lock."""
    global _BLOCKED_LOCK
    _BLOCKED_LOCK = threading.Lock()
    _BLOCKED.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class Caller:
    """The code that waits for a call: a thread, or a coroutine on an event loop.

    ``own`` says whether the calls made while it waits are its own. Somebody who approves a
    call lends the thread, but the call does not see their context variables.
    """

    def __init__(self, *, loop: asyncio.AbstractEventLoop | None = None, own: bool = True) -> None:
        self.loop = loop
        """The event loop of a coroutine that awaits the call."""
        self.blocked: asyncio.AbstractEventLoop | None = None
        """The event loop of a thread that waits, which runs nothing meanwhile."""
        self.own = own
        self.exit: BaseException | None = None
        """What the function raised to stop the program, for the caller to raise again."""
        self._work: queue.SimpleQueue[tuple[_Job, Callable[[], Any]] | None] = queue.SimpleQueue()
        self._waits = False
        self._lock = threading.Lock()
        if loop is None:
            self._waits = True
            with contextlib.suppress(RuntimeError):
                self.blocked = asyncio.get_running_loop()

    def context(self) -> contextvars.Context:
        """The context variables that a function sees which does not run in the caller's thread."""
        return contextvars.copy_context() if self.own else contextvars.Context()

    def offer(self, job: _Job, fn: Callable[[], Any]) -> bool:
        """Have the waiting thread run ``fn``. ``False`` when no thread waits."""
        with self._lock:
            if self._waits:
                self._work.put((job, fn))
            return self._waits

    def wait(self, future: concurrent.futures.Future[T]) -> T:
        """Wait in this thread for ``future``, and run the plain functions of its calls meanwhile."""
        future.add_done_callback(lambda _: self._work.put(None))
        with _blocking(self.blocked):
            try:
                while self.exit is None and (work := self._work.get()) is not None:
                    job, fn = work
                    outcome = job.perform(fn, None if self.own else contextvars.Context())
                    if _is_exit(outcome.error):
                        self.exit = outcome.error
            finally:
                self._leave()
        if self.exit is not None:
            concurrent.futures.wait([future], timeout=_LAST_WORDS)
            raise self.exit
        return future.result()

    def _leave(self) -> None:
        """Stop taking work. What was offered and not started runs somewhere else."""
        with self._lock:
            self._waits = False
        while not self._work.empty():
            work = self._work.get()
            if work is not None and work[0].take():
                work[0].finish(_NOT_RUN)


CALLER: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("honeyguide_safe_caller", default=None)
"""Who waits for the call that is being made. ``None`` for the housekeeping."""


class Home:
    """The event loop of the application, as far as it is known: the one that last awaited a call."""

    def __init__(self, parent: Home | None = None) -> None:
        self._parent = parent
        self._loop: Callable[[], asyncio.AbstractEventLoop | None] = lambda: None

    def set(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = weakref.ref(loop)
        if self._parent is not None:
            self._parent.set(loop)

    def forget(self) -> None:
        self._loop = lambda: None

    def own(self) -> asyncio.AbstractEventLoop | None:
        """The loop that last awaited this function, if it still runs."""
        loop = self._loop()
        return loop if loop is not None and loop.is_running() else None

    def loop(self) -> asyncio.AbstractEventLoop | None:
        """That loop, or else the one that last awaited any function."""
        return self.own() or (self._parent.loop() if self._parent is not None else None)


class LoopThread:
    """An event loop in a daemon thread of its own.

    It runs until :meth:`stop`: code on it that stops the loop, or wants the program to stop, does
    not take it away from the others.
    """

    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        self._stopping = False
        started = threading.Event()
        self.thread = threading.Thread(target=self._serve, args=(started,), name=name, daemon=True)
        try:
            self.thread.start()
        except BaseException:
            self.loop.close()
            raise
        started.wait()

    def _serve(self, started: threading.Event) -> None:
        loop = self.loop
        asyncio.set_event_loop(loop)
        loop.call_soon(started.set)
        try:
            while not self._stopping:
                try:
                    loop.run_forever()
                except (KeyboardInterrupt, SystemExit) as exc:
                    log.warning(
                        "%s in the thread %s; its event loop goes on", type(exc).__name__, self.thread.name
                    )
        finally:
            leftover = asyncio.all_tasks(loop)
            for task in leftover:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*leftover, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    def stop(self, timeout: float) -> None:
        """Stop the loop and wait for its thread, unless this is that thread."""
        self._stopping = True
        with contextlib.suppress(RuntimeError):  # closed already
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)


class Runner:
    """Runs wrapped functions for one ``SafeActions``. Its methods are awaited on the ledger's loop."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.home = Home()
        """The loop that last awaited a call of any function."""
        self._spares: list[LoopThread] = []

    async def run(
        self,
        what: str,
        *,
        plain: Callable[[], Any] | None = None,
        awaited: Callable[[], Awaitable[Any]] | None = None,
        home: Home,
        limit: float | None = None,
    ) -> Any:
        """Run a function for the call that is being made, and return its answer or raise its error.

        ``plain`` calls the function in a thread and ``awaited`` on an event loop; a function
        that can be called both ways gives both. ``limit`` is how many seconds an async
        function may take. A plain one cannot be stopped, so it takes as long as it takes.
        """
        caller = CALLER.get()
        if awaited is not None and (
            plain is None
            or (caller is not None and caller.loop is not None)
            or (caller is None and home.own() is not None)
        ):
            return await self._on_a_loop(what, awaited, caller, home, limit)
        assert plain is not None
        value = await self._in_a_thread(what, plain, caller)
        if inspect.isawaitable(value):
            # A plain function that hands back a coroutine, such as a lambda around an async one.
            return await self._on_a_loop(what, lambda: value, caller, home, limit)
        return value

    async def _in_a_thread(self, what: str, fn: Callable[[], Any], caller: Caller | None) -> Any:
        if caller is not None:
            job = _Job()
            if caller.offer(job, fn):
                outcome = await asyncio.wrap_future(job.done)
                if outcome is not _NOT_RUN:
                    return self._answer(what, outcome, caller)
        # Nobody waits in a thread. A thread for each call: a slow one never holds up another.
        job = _Job()
        context = caller.context() if caller is not None else contextvars.copy_context()
        thread = threading.Thread(
            target=job.perform, args=(fn, context), name=f"honeyguide-call:{what}", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as exc:
            raise TransientError(f"{what} was not started: {exc}") from exc
        return self._answer(what, await asyncio.wrap_future(job.done), caller)

    async def _on_a_loop(
        self,
        what: str,
        fn: Callable[[], Awaitable[Any]],
        caller: Caller | None,
        home: Home,
        limit: float | None,
    ) -> Any:
        context = caller.context() if caller is not None else contextvars.copy_context()
        places: list[tuple[asyncio.AbstractEventLoop, float | None]] = []
        if caller is not None and caller.loop is not None:
            places.append((caller.loop, None))  # its code awaits this call, so the loop is free
        known = home.loop()
        if known is not None and (caller is None or known not in (caller.loop, caller.blocked)):
            # The thread that waits for this call may be holding that loop up without knowing it.
            places.append((known, None if caller is None else _PATIENCE))
        for loop, patience in places:
            outcome = await self._start_on(what, loop, fn, context, limit, patience)
            if outcome is not _NOT_RUN:
                return self._answer(what, outcome, caller)
        outcome = await self._start_on(what, self._spare(), fn, context, limit, None)
        if outcome is _NOT_RUN:
            raise TransientError(f"{what} was not started: the event loop for it is gone")
        return self._answer(what, outcome, caller)

    @staticmethod
    async def _start_on(
        what: str,
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Awaitable[Any]],
        context: contextvars.Context,
        limit: float | None,
        patience: float | None,
    ) -> _Outcome:
        """Await ``fn()`` on ``loop``. ``_NOT_RUN`` if the loop ends, or stays busy too long, before it starts."""
        job = _Job()

        async def run() -> None:
            if not job.take():
                return
            try:
                async with asyncio.timeout(limit) as deadline:
                    outcome = _Outcome(value=await fn())
            except BaseException as exc:
                error = exc
                if isinstance(exc, TimeoutError) and deadline.expired():
                    error = UncertainOutcomeError(
                        f"{what} got no answer within {limit:g} seconds (write_timeout); "
                        "it may or may not have been made"
                    )
                outcome = _Outcome(error=error)
            job.finish(outcome)

        work = run()
        try:
            context.run(asyncio.run_coroutine_threadsafe, work, loop)
        except RuntimeError:  # the loop was closed a moment ago
            work.close()
            return _NOT_RUN
        answer = asyncio.wrap_future(job.done)
        looks = still = 0
        while not (await asyncio.wait({answer}, timeout=_LOOK_SECONDS))[0]:
            looks += 1
            still = 0 if loop.is_running() else still + 1
            gone = loop.is_closed() or still >= _GONE_AFTER
            late = patience is not None and looks * _LOOK_SECONDS >= patience
            if (gone or late) and job.take():
                with contextlib.suppress(ValueError):  # it is finding out right now that it was called off
                    work.close()
                return _NOT_RUN
            if gone:
                return _Outcome(
                    error=UncertainOutcomeError(
                        f"the event loop {what} ran on stopped before it answered; "
                        "it may or may not have been made"
                    )
                )
        return answer.result()

    @staticmethod
    def _answer(what: str, outcome: _Outcome, caller: Caller | None) -> Any:
        """What the function returned. Raises what it raised."""
        error = outcome.error
        if error is None:
            return outcome.value
        if isinstance(error, asyncio.CancelledError | GeneratorExit):
            raise UncertainOutcomeError(
                f"{what} was cancelled before it answered; it may or may not have been made"
            ) from error
        if _is_exit(error):
            # An event loop dies of these. The ledger's lives on, and the caller gets them back.
            if caller is not None:
                caller.exit = error
            raise UncertainOutcomeError(
                f"{type(error).__name__} stopped {what} before it answered; it may or may not have been made"
            ) from error
        raise error

    def _spare(self) -> asyncio.AbstractEventLoop:
        """An event loop for async functions that have none of their own to run on.

        It is the same one each time, so that clients that belong to it go on working. When its
        thread waits for a call that one of its functions made, there is another one for that call.
        """
        for spare in self._spares:
            if not spare.loop.is_closed() and not _blocked(spare.loop):
                return spare.loop
        spare = LoopThread(f"honeyguide-safe-actions:{self.name}:functions")
        self._spares = [old for old in self._spares if not old.loop.is_closed()] + [spare]
        return spare.loop

    def sees(self, loop: asyncio.AbstractEventLoop, home: Home | None = None) -> None:
        """Take note of an event loop on which the application awaits its calls: all, or one function's."""
        if not any(spare.loop is loop for spare in self._spares):
            (home or self.home).set(loop)

    def close(self, timeout: float) -> None:
        """Stop the spare event loops. A function that still runs on one is cancelled."""
        spares, self._spares = self._spares, []
        for spare in spares:
            spare.stop(timeout)

    def forget(self) -> list[LoopThread]:
        """Let go of the spare loops, whose threads do not exist in a forked process."""
        spares, self._spares = self._spares, []
        self.home.forget()
        return spares
