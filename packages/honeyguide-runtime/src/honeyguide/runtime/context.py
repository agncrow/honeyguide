"""The durable context: every effect a node performs is journaled and memoized.

A node visit numbers its calls in the order it makes them. The journal stores each call
under ``(visit id, call number)`` with a hash of its input. When a visit is executed
again (after a crash, or after the run was parked on a timer or a signal), calls that
already finished are answered from the journal and the node code simply runs forward to
the point where it stopped. If the re-executed code asks for a different call than the
journal recorded, that is a determinism bug and the run fails with
:class:`~honeyguide.core.errors.NonDeterminismError` instead of silently taking a new path.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, ParamSpec, TypeVar, cast

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.actions import (
    ActionDescription,
    ActionGateway,
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
)
from honeyguide.core.budget import Budget, BudgetUsage
from honeyguide.core.canonical import content_hash, key_sorted, to_jsonable
from honeyguide.core.clock import Clock
from honeyguide.core.connectors import Connector, Record
from honeyguide.core.context import Context, RunMode, TaintCell
from honeyguide.core.crashpoints import crashpoint
from honeyguide.core.errors import (
    BudgetExceededError,
    CallFailedError,
    ConfigurationError,
    LeaseLostError,
    NonDeterminismError,
    NotFoundError,
    RunCancelledError,
    UncertainOutcomeError,
)
from honeyguide.core.handoff import Handoff
from honeyguide.core.hooks import ModelHook, call_with_hooks
from honeyguide.core.ids import stable_id
from honeyguide.core.journal import CallKind, EventType, JournalEvent, RunRecord
from honeyguide.core.llm import CallContext, ModelGateway, ModelRequest, ModelResponse
from honeyguide.core.memory import (
    ContextBundle,
    ContextProvider,
    ContextQuery,
    MemoryWrite,
    MemoryWriteResult,
)
from honeyguide.core.provenance import Provenance
from honeyguide.core.redaction import Redactor
from honeyguide.core.refs import ContextRef
from honeyguide.core.scope import DEFAULT_TENANT
from honeyguide.core.state import load_result
from honeyguide.core.step import RetryPolicy, StepFunction
from honeyguide.core.tools import Tool

from .replay import ReplaySource
from .store import Lease, NewEvent, RunStore

__all__ = [
    "Memo",
    "MemoCall",
    "ParkRequest",
    "RunContext",
    "RunControl",
    "RunEnv",
    "RuntimeSettings",
    "Services",
    "VisitMemo",
    "VisitState",
]

P = ParamSpec("P")
R = TypeVar("R")


DEFER_SECONDS = 0.05
"""Longest time an event about the engine's own progress waits for the run's next write."""


class RuntimeSettings(BaseModel):
    """Tunable behaviour of the runtime. The defaults suit production."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lease_seconds: float = Field(default=30.0, gt=0)
    """How long a worker owns a run without renewing. A dead worker's runs are taken over after this."""
    heartbeat_seconds: float = Field(default=10.0, gt=0)
    inline_wait_seconds: float = Field(default=2.0, ge=0)
    """Sleeps, retry delays and backoffs up to this long are waited out in the worker.
    Longer waits park the run and free the worker."""
    model_retry: RetryPolicy = RetryPolicy(max_attempts=3, initial_delay=1.0)
    """How a model call that failed for a passing reason is retried. A gateway that names
    a wait (a rate limit's ``retry_after``) is given at least that long."""
    model_timeout: float | None = 400.0
    """The longest one model call may take, the gateway's own fallbacks included. Keep it
    above the router's worst case, which is ``timeout_seconds`` times ``max_attempts`` of the
    routing policy (120 seconds times 3 by default). ``None`` sets no limit."""
    read_retry: RetryPolicy = RetryPolicy(max_attempts=3, initial_delay=0.5)
    read_timeout: float | None = 60.0
    max_call_restarts: int = Field(default=5, ge=1)
    """How many times one call may be found in flight after a worker death before the
    call is failed for good. This stops a call that kills its worker from looping forever."""
    max_run_restarts: int = Field(default=5, ge=1)
    """How many workers in a row may die with a run, with nothing of it finished in between,
    before the run fails. This stops a node whose own code kills its worker, by using up the
    memory for example, or keeps it from renewing its lease. A call in flight has the limit
    above instead.

    Nobody can tell which of the runs at work in a dead worker was to blame. From the second
    time on, a worker therefore lets the run wait before it tries it again, longer each time,
    and gives it its last try with hardly any others like it beside it. With a limit below 3
    there is no such try, and a run that was only at work beside the one to blame soon fails
    as well."""
    pin_models: bool = True
    """Keep each task type on the model the run first used for it, across resumes."""
    journal_inputs: bool = True
    """Store call inputs in the journal. Turn off to keep only their hashes."""
    default_budget: Budget | None = None
    """Run-level budget applied when neither the run nor the graph sets one."""
    action_retry_seconds: float = Field(default=30.0, gt=0)
    """Wait before resubmitting an action that reported ``pending_retry`` without a time."""
    version_retry_seconds: float = Field(default=5.0, ge=0)
    """How long a run goes back to the queue when this worker does not have its graph version."""
    on_code_change: Literal["error", "warn", "allow"] = "warn"
    """What to do when a registered graph version has different code than the database
    remembers while runs of that version have not finished."""
    default_tenant: str | None = Field(default=DEFAULT_TENANT, min_length=1)
    """The tenant of a run started without ``scope=``. Such a run acts for the service
    principal ``system``. ``None`` makes ``scope=`` required, which suits a service that
    serves several tenants: a forgotten scope is then an error, not a run in a shared tenant."""


@dataclass
class Services:
    """The collaborators a run needs. One instance is shared by all runs of a runtime."""

    store: RunStore
    clock: Clock
    settings: RuntimeSettings = field(default_factory=RuntimeSettings)
    model: ModelGateway | None = None
    actions: ActionGateway | None = None
    memory: ContextProvider | None = None
    connectors: dict[str, Connector] = field(default_factory=dict)
    redactor: Redactor = field(default_factory=Redactor)
    model_hooks: tuple[ModelHook, ...] = ()


class ParkRequest(BaseException):
    """Raised inside a node visit to release the worker until a timer fires or a signal arrives.

    It derives from ``BaseException`` so that ``except Exception`` in node code cannot
    swallow it.
    """

    def __init__(self, *, wake_at: float | None, signals: Sequence[str] = (), reason: str = "") -> None:
        super().__init__(reason)
        self.wake_at = wake_at
        self.signals = tuple(signals)
        self.reason = reason

    @classmethod
    def merged(cls, requests: Sequence[ParkRequest]) -> ParkRequest:
        """One request for several waits of the same visit: wake when the first of them can go on."""
        times = [request.wake_at for request in requests if request.wake_at is not None]
        signals = tuple(dict.fromkeys(name for request in requests for name in request.signals))
        return cls(wake_at=min(times) if times else None, signals=signals, reason=requests[0].reason)


# -- memo: what the journal already knows about the superstep in flight -----------------------

_WAITING_KINDS = frozenset({CallKind.TIMER.value, CallKind.SIGNAL.value, CallKind.ACTION.value})
_STARTED_KEYS = frozenset({"call", "kind", "name", "input_hash", "input", "attempt", "resumed", "replayed"})
_BEGINNINGS = frozenset(
    {EventType.RUN_STARTED.value, EventType.SUPERSTEP_STARTED.value, EventType.NODE_STARTED.value}
)
"""Events that every execution of a superstep writes again, however far the last one got."""


def _is_progress(kind: str, payload: Mapping[str, Any]) -> bool:
    """Whether an event says that the run got further than any execution before."""
    return kind not in _BEGINNINGS and not (kind == EventType.CALL_STARTED and payload.get("resumed"))


@dataclass
class MemoCall:
    call: int
    kind: str
    name: str
    input_hash: str
    status: Literal["started", "completed", "failed"] = "started"
    output: Any = None
    error: dict[str, Any] | None = None
    starts: int = 1
    crashes: int = 0
    """How many times it was in flight when its worker stopped, before its last start."""
    open: bool = True
    """Whether its last start has no end, so that nobody knows what it did. False when the
    run was parked for the wait before a retry, because that attempt had ended, and after an
    operator retried the run, who has decided that the call may be made again."""
    failures: int = 0
    started_ts: float = 0.0
    ts: float = 0.0
    """When the call finished (or started, while it is in flight)."""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class VisitMemo:
    calls: dict[int, MemoCall] = field(default_factory=dict)
    completed: dict[str, Any] | None = None
    failed: bool = False
    started_ts: float | None = None
    starts: int = 0
    emitted: set[int] = field(default_factory=set)
    failed_last: set[int] = field(default_factory=set)
    """The calls that failed after the node had started its last call. There can be several,
    when the node makes calls at the same time. Not always the calls with the highest
    numbers: a model hook's own model call, for example, has a higher one and ends first."""
    error: dict[str, Any] | None = None
    """What the node failed with."""

    def apply_retry(self) -> None:
        """An operator asked for the run to be retried: forget the failure that stopped it."""
        if self.completed is not None:
            return
        if self.failed:
            for number in self._calls_to_repeat():
                del self.calls[number]
        self.failed = False
        self.failed_last = set()
        self.error = None
        for call in self.calls.values():
            if call.status == "started":
                call.open = False
                call.starts = call.crashes = call.failures = 0

    def _calls_to_repeat(self) -> set[int]:
        """The failed calls that ended the node, which a retry makes again.

        Those are the calls that failed after the node had started its last one, and the call
        whose error the node failed with. A node can also handle the failure of a call, go
        on, and fail for another reason. Then that call keeps its result: with another result
        the node could take another way than the one the journal has of it.
        """
        repeat = set(self.failed_last)
        if self.error is not None:
            cause = (self.error.get("type"), self.error.get("message"))
            same = [
                call
                for call in self.calls.values()
                if call.error is not None and (call.error.get("type"), call.error.get("message")) == cause
            ]
            if same:
                repeat.add(max(same, key=lambda call: (call.ts, call.call)).call)
        return repeat


class Memo:
    """Journal events of the superstep in flight, indexed by visit and call number."""

    def __init__(self) -> None:
        self.visits: dict[str, VisitMemo] = {}
        self.takeovers = 0
        """How many workers in a row had died with the run at the last start in the journal,
        with nothing of the run finished in between."""
        self.last_attempt = 0
        """The number of the last start in the journal, or 0 when the run was only sent back to
        the queue then, to wait."""

    def visit(self, visit_id: str) -> VisitMemo:
        memo = self.visits.get(visit_id)
        if memo is None:
            memo = self.visits[visit_id] = VisitMemo()
        return memo

    def __bool__(self) -> bool:
        return bool(self.visits)

    def calls_in_flight(self) -> list[MemoCall]:
        """The calls that were in flight when the last execution ended, without those that wait."""
        return [
            call
            for visit in self.visits.values()
            for call in visit.calls.values()
            if call.status == "started" and call.open and call.kind not in _WAITING_KINDS
        ]

    @classmethod
    def build(cls, events: Sequence[JournalEvent]) -> Memo:
        memo = cls()
        for event in events:
            kind = event.type
            payload = event.payload
            if kind == EventType.RUN_STARTED:
                memo.takeovers = int(payload.get("takeovers", memo.takeovers))
                memo.last_attempt = 0 if payload.get("delay") else int(payload.get("attempt", 0))
            elif _is_progress(kind, payload):
                memo.takeovers = 0
            if kind == EventType.RUN_RETRIED:
                if payload.get("discard_in_flight"):
                    memo.visits.clear()
                else:
                    for visit_memo in memo.visits.values():
                        visit_memo.apply_retry()
                continue
            if event.visit is None:
                continue
            visit = memo.visit(event.visit)
            if kind == EventType.NODE_STARTED:
                visit.starts += 1
                if visit.started_ts is None:
                    visit.started_ts = event.ts
            elif kind == EventType.NODE_COMPLETED:
                visit.completed = dict(payload)
            elif kind == EventType.NODE_FAILED:
                visit.failed = True
                visit.error = dict(payload.get("error") or {})
            elif kind == EventType.CALL_STARTED:
                number = int(payload.get("call", -1))
                call = visit.calls.get(number)
                if call is None:
                    visit.calls[number] = MemoCall(
                        call=number,
                        kind=str(payload.get("kind", "")),
                        name=str(payload.get("name", "")),
                        input_hash=str(payload.get("input_hash", "")),
                        started_ts=event.ts,
                        ts=event.ts,
                        extra={k: v for k, v in payload.items() if k not in _STARTED_KEYS},
                    )
                else:
                    call.starts += 1
                    call.crashes += call.open
                    call.open = True
                visit.failed_last = set()
            elif kind == EventType.CUSTOM:
                visit.emitted.add(int(payload.get("n", -1)))
            elif kind in (EventType.CALL_RETRY, EventType.CALL_COMPLETED, EventType.CALL_FAILED):
                call = visit.calls.get(int(payload.get("call", -1)))
                if call is None:
                    continue
                if kind == EventType.CALL_RETRY:
                    call.failures += 1
                    call.open = not payload.get("parked", False)
                elif kind == EventType.CALL_COMPLETED:
                    call.status = "completed"
                    call.output = payload.get("output")
                    call.ts = event.ts
                else:
                    call.status = "failed"
                    call.error = dict(payload.get("error") or {})
                    call.ts = event.ts
                    visit.failed_last.add(call.call)
        return memo

    def signals_taken(self) -> dict[str, int]:
        """How many signals of each name the visits have received."""
        taken: dict[str, int] = {}
        for visit in self.visits.values():
            for call in visit.calls.values():
                if call.kind == CallKind.SIGNAL.value and (call.output or {}).get("received"):
                    taken[call.name] = taken.get(call.name, 0) + 1
        return taken


# -- per-run and per-visit state ------------------------------------------------------------


class RunControl:
    """Lets the worker tell a running engine that the run should be cancelled."""

    def __init__(self) -> None:
        self.cancel_requested = False


class RunEnv:
    """What all node visits of one claimed run share."""

    def __init__(
        self,
        services: Services,
        lease: Lease,
        record: RunRecord,
        *,
        budget: Budget | None,
        committed: BudgetUsage,
        replay: ReplaySource | None = None,
        control: RunControl | None = None,
    ) -> None:
        self.services = services
        self.lease = lease
        self.record = record
        self.budget = budget
        self.replay = replay
        self.control = control or RunControl()
        self.pins: dict[str, Any] = dict(record.pins)
        self.spent = committed.model_copy()
        """Committed usage plus everything spent in the superstep in flight."""
        self.active_since = services.clock.now()
        self.outage: Exception | None = None
        """The database error that ended this execution. What a call did may be missing from
        the journal, so nothing more is run or written here: whoever executes the run hands it
        back, and the run goes on from its journal once the database answers again."""
        self.on_progress: Callable[[], None] | None = None
        """Called when an event is written that says that the run got further."""
        self._pin_lock = asyncio.Lock()
        self._deferred: list[NewEvent] = []
        self.write_order = asyncio.Lock()
        """Held by a write that carries deferred events, so that later writes of the run wait for it."""
        self._flush_timer: asyncio.TimerHandle | None = None
        self._background: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def store(self) -> RunStore:
        return self.services.store

    @property
    def clock(self) -> Clock:
        return self.services.clock

    @property
    def settings(self) -> RuntimeSettings:
        return self.services.settings

    async def append(
        self, event_type: EventType | str, visit: str | None, payload: Mapping[str, Any]
    ) -> JournalEvent:
        """Write an event to the journal, after the deferred events, and return it."""
        name = event_type.value if isinstance(event_type, EventType) else event_type
        event = NewEvent(name, visit, payload)
        with self.noting_outages():
            if not self._deferred and not self.write_order.locked():
                written = await self.store.append(self.lease, event)
            else:
                async with self.write_order:
                    deferred = self.take_deferred()
                    try:
                        written = (await self.store.append_many(self.lease, [*deferred, event]))[-1]
                    except Exception:
                        self._put_back(deferred)
                        raise
        if self.on_progress is not None and _is_progress(name, payload):
            self.on_progress()
        return written

    @contextlib.contextmanager
    def noting_outages(self, *, connections: bool = True) -> Iterator[None]:
        """Around database work whose failure ends the execution (see :attr:`outage`).

        Node code sees the error too, and may handle it as it would the failure of a call.
        So every later piece of such work raises it again. ``connections=False`` is for work
        that also talks to other systems: there a failed connection says nothing about the
        database.
        """
        if self.outage is not None:
            raise self.outage
        try:
            yield
        except Exception as exc:
            certain = connections or not isinstance(exc, OSError)
            if certain and self.outage is None and self.store.db.is_outage(exc):
                self.outage = exc
            raise

    @contextlib.asynccontextmanager
    async def together(self) -> AsyncIterator[Callable[..., Awaitable[JournalEvent]]]:
        """A transaction in which an event of the run commits with other changes.

        Yields the function that writes the event, which takes what :meth:`append` takes.
        The write order comes first and the transaction second. Taken the other way round,
        a write of the run that holds the write order and waits for the database would wait
        for this transaction, which would wait for the write order.
        """
        with self.noting_outages():
            async with self.write_order:
                deferred = self.take_deferred()
                written = False

                async def append(
                    event_type: EventType | str, visit: str | None, payload: Mapping[str, Any]
                ) -> JournalEvent:
                    nonlocal written
                    name = event_type.value if isinstance(event_type, EventType) else event_type
                    earlier = [] if written else deferred
                    written = True
                    event = NewEvent(name, visit, payload)
                    return (await self.store.append_many(self.lease, [*earlier, event]))[-1]

                try:
                    async with self.store.db.transaction():
                        yield append
                except BaseException:
                    written = False
                    raise
                finally:
                    if not written:
                        self._put_back(deferred)

    def defer(self, event_type: EventType | str, visit: str | None, payload: Mapping[str, Any]) -> float:
        """Record an event about the engine's own progress, to be written with the next write.

        For the events nothing outside the run waits for, such as a node that starts: they
        reach the journal, with the time they happened, together with the next event, which
        saves a round trip and a commit each. Returns that time. A run that crashes before
        its next write loses only these events, and redoes the work they announced.
        """
        name = event_type.value if isinstance(event_type, EventType) else event_type
        ts = self.clock.now()
        self._deferred.append(NewEvent(name, visit, payload, ts=ts))
        self._flush_soon()
        return ts

    def _flush_soon(self) -> None:
        # A node that writes nothing for a while still shows up in the journal soon.
        if self._flush_timer is None and not self._closed:
            loop = asyncio.get_running_loop()
            self._flush_timer = loop.call_later(DEFER_SECONDS, self._flush_later)

    def _flush_later(self) -> None:
        self._flush_timer = None
        if self._deferred:
            task = asyncio.get_running_loop().create_task(self._flush_quietly())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _flush_quietly(self) -> None:
        # A lost lease or a database error is reported by the run's own next write, which
        # carries the events this write could not.
        with contextlib.suppress(Exception):
            await self._write_deferred()

    def close(self) -> None:
        """Stop the timer and the background writes of deferred events: the run has ended here."""
        self._closed = True
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        for task in self._background:
            task.cancel()

    def take_deferred(self) -> list[NewEvent]:
        """Hand the deferred events to a write that carries them (hold :attr:`write_order`)."""
        events, self._deferred = self._deferred, []
        return events

    def _put_back(self, events: list[NewEvent]) -> None:
        # The write that was to carry them failed, or had nothing to write: the next one does.
        if events:
            self._deferred[:0] = events
            self._flush_soon()

    async def flush(self) -> None:
        """Write the deferred events now, before a write that cannot carry them."""
        with self.noting_outages():
            await self._write_deferred()

    async def _write_deferred(self) -> None:
        if not self._deferred and not self.write_order.locked():
            return
        async with self.write_order:
            events = self.take_deferred()
            if events:
                try:
                    await self.store.append_many(self.lease, events)
                except Exception:
                    self._put_back(events)
                    raise

    def spend(self, usage: BudgetUsage) -> None:
        self.spent.tokens += usage.tokens
        self.spent.cost_usd += usage.cost_usd
        self.spent.tool_calls += usage.tool_calls
        self.spent.model_calls += usage.model_calls

    def current_usage(self) -> BudgetUsage:
        usage = self.spent.model_copy()
        usage.seconds = self.spent.seconds + max(0.0, self.clock.now() - self.active_since)
        return usage

    def check_budget(self) -> None:
        """Raise if the run has used up its run-level budget."""
        if self.budget is not None:
            self.current_usage().check(self.budget, scope="run")

    def check_live(self) -> None:
        if self.control.cancel_requested:
            raise RunCancelledError(f"run {self.record.run_id} was cancelled")

    def pinned_models(self) -> dict[str, str]:
        return {
            key.removeprefix("model:"): str(value)
            for key, value in self.pins.items()
            if key.startswith("model:") and value
        }

    async def set_pin(self, key: str, value: Any) -> Any:
        async with self._pin_lock:
            if key in self.pins:
                return self.pins[key]
            await self.flush()
            with self.noting_outages():
                actual = await self.store.set_pin(self.lease, key, value)
            self.pins[key] = actual
            return actual


class VisitState:
    """Mutable state of one node visit, shared by the visit's context and its quarantine copies."""

    def __init__(self, run_id: str, visit_id: str, memo: VisitMemo, started_ts: float) -> None:
        self.visit_id = visit_id
        self.memo = memo
        self.calls = 0
        self.emits = 0
        self.uuids = 0
        self.usage = BudgetUsage()
        self.started_ts = started_ts
        self.last_ts = started_ts
        self.waited = 0.0
        """Seconds this visit spent parked on timers, signals and approvals."""
        self.rng = random.Random(stable_id("seed", run_id, visit_id))
        self.parks: list[ParkRequest] = []
        """What calls of this visit have asked to park the run for. Node code can start
        several calls at once with ``asyncio.gather``, so there can be more than one."""
        self._in_flight: dict[asyncio.Task[Any] | None, int] = {}
        self._idle = asyncio.Event()
        self._idle.set()

    def next_call(self) -> int:
        self.calls += 1
        return self.calls

    def enter(self) -> None:
        """A call starts to execute."""
        task = asyncio.current_task()
        self._in_flight[task] = self._in_flight.get(task, 0) + 1
        self._idle.clear()

    def leave(self) -> None:
        """A call has been journaled as completed or failed, or has given up."""
        task = asyncio.current_task()
        left = self._in_flight.get(task, 0) - 1
        if left > 0:
            self._in_flight[task] = left
        else:
            self._in_flight.pop(task, None)
        if not self._in_flight:
            self._idle.set()

    async def drain(self) -> None:
        """Wait until no call of this visit is executing."""
        await self._idle.wait()

    def abandon(self) -> None:
        """Cancel the calls that are still executing. The attempt of the node is over."""
        current = asyncio.current_task()
        for task in list(self._in_flight):
            if task is not None and task is not current and not task.done():
                task.cancel()


def is_being_cancelled() -> bool:
    """Whether the current task was asked to stop.

    A worker asks that of a run when it shuts down or has lost the run. A ``CancelledError``
    in a task nobody asked to stop comes from something the task waited for, and is a
    failure like any other.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def describe_error(exc: BaseException) -> dict[str, Any]:
    """An exception as a journal payload."""
    details: dict[str, Any] = {}
    name = type(exc).__name__
    if isinstance(exc, BudgetExceededError):
        # A more specific budget error, such as the router's "the rest does not cover this
        # call", is recorded as what it is: a budget that ran out. The message says which.
        name = "BudgetExceededError"
        details = {"limit": exc.limit, "used": exc.used, "allowed": exc.allowed, "scope": exc.scope}
    elif isinstance(exc, CallFailedError):
        return {"type": exc.error_type, "message": exc.message, "details": to_jsonable(exc.details)}
    else:
        raw = getattr(exc, "details", None)
        if isinstance(raw, Mapping):
            details = to_jsonable(dict(raw))
        retry_after = getattr(exc, "retry_after", None)
        if isinstance(retry_after, int | float):
            details = {**details, "retry_after": float(retry_after)}
    message = str(exc)
    if not message:
        cancelled = isinstance(exc, asyncio.CancelledError)
        message = "something it waited for was cancelled" if cancelled else type(exc).__name__
    return {"type": name, "message": message[:4000], "details": details}


def error_to_exception(name: str, error: Mapping[str, Any]) -> Exception:
    """Rebuild the exception a failed call raised, from its journal payload."""
    error_type = str(error.get("type", "Error"))
    message = str(error.get("message", ""))
    details = dict(error.get("details") or {})
    if error_type == "BudgetExceededError" and "limit" in details:
        budget_error = BudgetExceededError(
            str(details["limit"]),
            used=float(details.get("used", 0.0)),
            allowed=float(details.get("allowed", 0.0)),
            scope=str(details.get("scope", "run")),
        )
        if message:
            # Keep the words of the original, which may say more than the numbers do.
            budget_error.args = (message,)
        return budget_error
    return CallFailedError(name, error_type, message, details=details)


@dataclass
class _Call:
    seq: int
    kind: CallKind
    name: str
    input_hash: str
    memo: MemoCall | None
    done: bool = False
    output: Any = None
    started_at: float = 0.0


class RunContext(Context):
    """The :class:`~honeyguide.core.context.Context` implementation backed by the journal."""

    def __init__(
        self,
        env: RunEnv,
        visit: VisitState,
        *,
        node: str,
        handoff: Handoff | None,
        taint: Provenance | None = None,
    ) -> None:
        self._env = env
        self._v = visit
        record = env.record
        self.run_id = record.run_id
        self.workflow = record.workflow
        self.workflow_version = record.workflow_version
        self.node = node
        self.visit_id = visit.visit_id
        self.scope = record.scope
        self.mode = cast(
            RunMode, record.mode if record.mode in ("live", "shadow", "eval", "replay") else "live"
        )
        self.handoff = handoff
        self._taint_cell = TaintCell(taint)

    # -- the call protocol ----------------------------------------------------------------

    def _park(self, *, wake_at: float | None, signals: Sequence[str] = (), reason: str = "") -> ParkRequest:
        """The request to raise when a call wants to release the worker until later."""
        request = ParkRequest(wake_at=wake_at, signals=signals, reason=reason)
        self._v.parks.append(request)
        return request

    async def _begin(
        self,
        seq: int,
        kind: CallKind,
        name: str,
        payload: Any,
        *,
        idempotent: bool = True,
        reentrant: bool = False,
        extra: Mapping[str, Any] | None = None,
    ) -> _Call:
        """Look the call up in the journal and the replay source, or journal that it started."""
        env, visit = self._env, self._v
        input_hash = content_hash(payload)
        memo = visit.memo.calls.get(seq)
        call = _Call(seq=seq, kind=kind, name=name, input_hash=input_hash, memo=memo)

        if memo is not None:
            if (memo.kind, memo.name) != (kind.value, name) or memo.input_hash != input_hash:
                raise NonDeterminismError(
                    f"run {self.run_id}, visit {self.visit_id}, call {seq}: the journal recorded "
                    f"{memo.kind}:{memo.name} (input {memo.input_hash[:12]}) but the code now asks for "
                    f"{kind.value}:{name} (input {input_hash[:12]}). Workflow code changed under an "
                    "in-flight run, or it depends on something outside ctx (time, randomness, ordering), "
                    "or it runs chains of calls side by side: only single calls on ctx may be started "
                    "together with asyncio.gather."
                )
            if memo.status == "completed":
                visit.last_ts = max(visit.last_ts, memo.ts)
                if memo.kind in _WAITING_KINDS:
                    visit.waited += max(0.0, memo.ts - memo.started_ts)
                call.done, call.output = True, key_sorted(memo.output)
                return call
            if memo.status == "failed":
                visit.last_ts = max(visit.last_ts, memo.ts)
                raise error_to_exception(name, memo.error or {})

        if visit.parks and kind not in (CallKind.TIMER, CallKind.SIGNAL):
            # A call that was started beside this one, with asyncio.gather, has asked to park
            # the run. Nothing new is started, because it would run while the run is parked.
            # The visit is executed again when the run wakes, and this call is made then.
            # A timer or a wait for a signal does begin: it does nothing but say what it
            # waits for, and the run should wake for that too.
            first = visit.parks[0]
            raise ParkRequest(wake_at=first.wake_at, signals=first.signals, reason=first.reason)

        env.check_live()
        if env.replay is not None:
            hit = env.replay.lookup(
                visit=self.visit_id, call=seq, kind=kind.value, name=name, input_hash=input_hash
            )
            if hit is not None:
                if memo is None:
                    await self._journal_started(
                        call, payload, attempt=1, extra={**(extra or {}), "replayed": True}
                    )
                meta = {"replayed": True, "source": hit.source}
                if hit.status == "completed":
                    output = key_sorted(to_jsonable(hit.output))
                    event = await env.append(
                        EventType.CALL_COMPLETED,
                        self.visit_id,
                        {"call": seq, "output": output, "duration_ms": 0.0, "meta": meta},
                    )
                    visit.last_ts = max(visit.last_ts, event.ts)
                    call.done, call.output = True, output
                    return call
                error = dict(hit.error or {})
                await env.append(
                    EventType.CALL_FAILED, self.visit_id, {"call": seq, "error": error, "meta": meta}
                )
                raise error_to_exception(name, error)

        if memo is not None:
            # The call was in flight when the previous execution of this visit ended.
            if reentrant:
                call.started_at = memo.started_ts
                return call
            if memo.open and not idempotent:
                raise UncertainOutcomeError(
                    f"{kind.value} {name!r} is marked idempotent=False and was in flight when its worker "
                    "stopped. It may or may not have taken effect, so it was not run again. Check the "
                    "target system, then retry the run."
                )
            crashes = memo.crashes + 1
            if memo.open and crashes >= env.settings.max_call_restarts:
                error = {
                    "type": "WorkerCrashLoop",
                    "message": f"{kind.value} {name!r} was in flight at {crashes} worker failures",
                    "details": {},
                }
                await env.append(EventType.CALL_FAILED, self.visit_id, {"call": seq, "error": error})
                raise error_to_exception(name, error)
            await self._journal_started(
                call, payload, attempt=memo.starts + 1, extra={**(extra or {}), "resumed": True}
            )
        else:
            await self._journal_started(call, payload, attempt=1, extra=extra)
        crashpoint("runtime.after_call_started")
        return call

    async def _journal_started(
        self, call: _Call, payload: Any, *, attempt: int, extra: Mapping[str, Any] | None = None
    ) -> None:
        env = self._env
        body: dict[str, Any] = {
            "call": call.seq,
            "kind": call.kind.value,
            "name": call.name,
            "input_hash": call.input_hash,
            "attempt": attempt,
        }
        if env.settings.journal_inputs:
            body["input"] = env.services.redactor.redact(payload)
        if extra:
            body.update(extra)
        event = await env.append(EventType.CALL_STARTED, self.visit_id, body)
        call.started_at = event.ts

    async def _complete(
        self,
        call: _Call,
        output: Any,
        meta: Mapping[str, Any] | None = None,
        *,
        append: Callable[..., Awaitable[JournalEvent]] | None = None,
    ) -> Any:
        env = self._env
        # Sorted keys, as the result has when it is read back from the journal after a resume.
        jsonable = key_sorted(to_jsonable(output))
        duration = max(0.0, (env.clock.now() - call.started_at) * 1000.0)
        event = await (append or env.append)(
            EventType.CALL_COMPLETED,
            self.visit_id,
            {"call": call.seq, "output": jsonable, "duration_ms": duration, "meta": dict(meta or {})},
        )
        self._v.last_ts = max(self._v.last_ts, event.ts)
        if call.kind.value in _WAITING_KINDS:
            self._v.waited += max(0.0, event.ts - call.started_at)
        crashpoint("runtime.after_call_completed")
        return jsonable

    async def _call(
        self,
        seq: int,
        kind: CallKind,
        name: str,
        payload: Any,
        execute: Callable[[], Awaitable[Any]],
        *,
        retry: RetryPolicy | None = None,
        timeout: float | None = None,
        idempotent: bool = True,
        charge: bool = False,
    ) -> Any:
        """Run one journaled call and return its result as JSON types."""
        env = self._env
        # From here until the outcome is in the journal the call is in flight. A visit that
        # parks waits for its calls in flight first, so that none of them is made again.
        self._v.enter()
        try:
            call = await self._begin(seq, kind, name, payload, idempotent=idempotent)
            if call.done:
                return call.output
            if charge:
                env.check_budget()
            failures = call.memo.failures if call.memo is not None else 0
            while True:
                try:
                    if timeout is not None:
                        raw = await asyncio.wait_for(execute(), timeout)
                    else:
                        raw = await execute()
                    break
                except (LeaseLostError, RunCancelledError):
                    raise
                except (Exception, asyncio.CancelledError) as exc:
                    if isinstance(exc, asyncio.CancelledError) and is_being_cancelled():
                        raise
                    failures += 1
                    error = describe_error(exc)
                    if retry is not None and failures < retry.max_attempts and RetryPolicy.is_retryable(exc):
                        delay = retry.delay(failures, random.random())
                        retry_after = getattr(exc, "retry_after", None)
                        if isinstance(retry_after, int | float):
                            delay = max(delay, float(retry_after))
                        parks = delay > env.settings.inline_wait_seconds
                        await env.append(
                            EventType.CALL_RETRY,
                            self.visit_id,
                            {
                                "call": seq,
                                "attempt": failures,
                                "error": error,
                                "delay": delay,
                                "parked": parks,
                            },
                        )
                        if parks:
                            raise self._park(
                                wake_at=env.clock.now() + delay, reason=f"retry of {kind.value} {name}"
                            ) from None
                        await env.clock.sleep(delay)
                        continue
                    await env.append(EventType.CALL_FAILED, self.visit_id, {"call": seq, "error": error})
                    raise error_to_exception(name, error) from exc
            crashpoint("runtime.after_call_executed")
            return await self._complete(call, raw, {"attempts": failures + 1})
        finally:
            self._v.leave()

    def _charge(self, usage: BudgetUsage) -> None:
        mine = self._v.usage
        mine.tokens += usage.tokens
        mine.cost_usd += usage.cost_usd
        mine.tool_calls += usage.tool_calls
        mine.model_calls += usage.model_calls
        self._env.spend(usage)

    # -- steps, models, tools -------------------------------------------------------------

    async def step(self, fn: StepFunction[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        seq = self._v.next_call()
        payload = fn.bind(args, kwargs)

        async def run() -> Any:
            return await fn.invoke(*args, **kwargs)

        output = await self._call(
            seq,
            CallKind.STEP,
            fn.name,
            payload,
            run,
            retry=fn.retry,
            timeout=fn.timeout,
            idempotent=fn.idempotent,
        )
        if fn.trust is not None:
            self.add_taint(Provenance.single(f"step:{fn.name}", fn.trust))
        return cast(R, load_result(fn.result_adapter, output))

    async def model(self, request: ModelRequest) -> ModelResponse:
        seq = self._v.next_call()
        gateway = self._env.services.model
        if gateway is None:
            raise ConfigurationError("this runtime has no model gateway; pass model=... to Runtime")
        hooks = self._env.services.model_hooks
        if not hooks:
            return await self._model(seq, gateway, request)
        # The journal holds the request as the hooks left it and the answer as the model gave it.
        response, effects = await call_with_hooks(
            self, request, hooks, lambda sent: self._model(seq, gateway, sent)
        )
        if effects:
            await self.emit("model.hooks", {"call": seq, "hooks": effects})
        return response

    async def _model(self, seq: int, gateway: ModelGateway, request: ModelRequest) -> ModelResponse:
        env = self._env
        payload = request.model_dump(mode="json", exclude_defaults=True)
        context = CallContext(
            run_id=self.run_id,
            workflow=self.workflow,
            node=self.node,
            agent=str(request.metadata.get("agent") or "") or None,
            pinned_models=env.pinned_models(),
        )

        async def run() -> ModelResponse:
            return await gateway.complete(request, scope=self.scope, context=context)

        output = await self._call(
            seq,
            CallKind.MODEL,
            request.task_type,
            payload,
            run,
            retry=env.settings.model_retry,
            timeout=env.settings.model_timeout,
            charge=True,
        )
        response = ModelResponse.model_validate(output)
        self._charge(BudgetUsage(model_calls=1, tokens=response.usage.total, cost_usd=response.cost_usd))
        if env.settings.pin_models and response.model:
            key = f"model:{request.task_type}"
            if key not in env.pins:
                await env.set_pin(key, response.model)
        return response

    async def tool(self, tool: Tool, arguments: Mapping[str, Any]) -> Any:
        seq = self._v.next_call()
        validated = tool.validate_arguments(arguments)
        payload = validated.model_dump(mode="json")

        async def run() -> Any:
            return await tool.invoke(validated)

        output = await self._call(
            seq,
            CallKind.TOOL,
            tool.name,
            payload,
            run,
            retry=tool.retry,
            timeout=tool.timeout,
            idempotent=tool.idempotent,
            charge=True,
        )
        self._charge(BudgetUsage(tool_calls=1))
        self.add_taint(Provenance.single(f"tool:{tool.name}", tool.trust))
        return load_result(tool.result_adapter, output)

    # -- actions ----------------------------------------------------------------------------

    def _action_gateway(self) -> ActionGateway:
        gateway = self._env.services.actions
        if gateway is None:
            raise ConfigurationError("this runtime has no action plane; pass actions=... to Runtime")
        return gateway

    def describe_action(self, action: str) -> ActionDescription:
        return self._action_gateway().describe(action)

    async def propose(
        self,
        action: str,
        params: Mapping[str, Any] | BaseModel,
        *,
        rationale: str = "",
        evidence: Sequence[ContextRef] = (),
    ) -> ActionResult:
        seq = self._v.next_call()
        env = self._env
        gateway = self._action_gateway()
        body = params.model_dump(mode="json") if isinstance(params, BaseModel) else to_jsonable(dict(params))
        proposal = ActionProposal(
            action=action,
            params=body,
            rationale=rationale,
            evidence=tuple(evidence),
            provenance=self.taint,
            proposed_by=self.node,
        )
        payload = {
            "action": action,
            "params": body,
            "rationale": rationale,
            "evidence": to_jsonable(list(evidence)),
        }
        action_id = stable_id("act", self.run_id, self.visit_id, str(seq))
        origin = ActionOrigin(
            run_id=self.run_id,
            workflow=self.workflow,
            workflow_version=self.workflow_version,
            node=self.node,
            visit=self.visit_id,
            call_seq=seq,
            mode=self.mode,
        )

        async def emit(stage: str, data: Mapping[str, Any]) -> None:
            await env.append(
                EventType.ACTION_STAGE,
                self.visit_id,
                {"call": seq, "action_id": action_id, "stage": stage, **to_jsonable(dict(data))},
            )

        self._v.enter()
        try:
            call = await self._begin(
                seq,
                CallKind.ACTION,
                action,
                payload,
                reentrant=True,
                extra={"action_id": action_id, "provenance": proposal.provenance.summary()},
            )
            if call.done:
                return self._taint_with_output(action, ActionResult.model_validate(call.output))
            while True:
                env.check_live()
                with env.noting_outages(connections=False):
                    result = await gateway.submit(
                        proposal, scope=self.scope, action_id=action_id, origin=origin, emit=emit
                    )
                crashpoint("runtime.after_action_submitted")
                now = env.clock.now()
                if result.status == ActionStatus.AWAITING_APPROVAL:
                    signal = f"approval:{action_id}"
                    with env.noting_outages():
                        found, _ = await env.store.take_signal(self.run_id, signal)
                    if found:
                        continue
                    raise self._park(
                        wake_at=result.retry_after, signals=(signal,), reason=f"approval of {action}"
                    )
                if result.status == ActionStatus.PENDING_RETRY:
                    wake_at = (
                        result.retry_after
                        if result.retry_after is not None
                        else now + env.settings.action_retry_seconds
                    )
                    if wake_at - now <= env.settings.inline_wait_seconds:
                        await env.clock.sleep(max(0.0, wake_at - now))
                        continue
                    raise self._park(wake_at=wake_at, reason=f"retry of {action}")
                break

            output = await self._complete(call, result, {"action_id": action_id})
        finally:
            self._v.leave()
        return self._taint_with_output(action, ActionResult.model_validate(output))

    # -- reads ------------------------------------------------------------------------------

    def _connector(self, name: str) -> Connector:
        try:
            return self._env.services.connectors[name]
        except KeyError:
            known = ", ".join(sorted(self._env.services.connectors)) or "none"
            raise NotFoundError(f"no connector named {name!r} (registered: {known})") from None

    async def lookup(
        self, connector: str, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        seq = self._v.next_call()
        conn = self._connector(connector)
        wanted = list(fields) if fields is not None else None
        payload = {"connector": connector, "object_type": object_type, "id": record_id, "fields": wanted}

        async def run() -> Record:
            return await conn.read(self.scope, object_type, record_id, fields=wanted)

        settings = self._env.settings
        output = await self._call(
            seq,
            CallKind.LOOKUP,
            f"{connector}:{object_type}",
            payload,
            run,
            retry=settings.read_retry,
            timeout=settings.read_timeout,
        )
        record = Record.model_validate(output)
        self.add_taint(record.provenance(connector, conn.object_spec(object_type)))
        return record

    async def query(
        self,
        connector: str,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        seq = self._v.next_call()
        conn = self._connector(connector)
        wanted = list(fields) if fields is not None else None
        payload = {
            "connector": connector,
            "object_type": object_type,
            "where": to_jsonable(dict(where)),
            "fields": wanted,
            "limit": limit,
        }

        async def run() -> list[Record]:
            return await conn.query(self.scope, object_type, where, fields=wanted, limit=limit)

        settings = self._env.settings
        output = await self._call(
            seq,
            CallKind.QUERY,
            f"{connector}:{object_type}",
            payload,
            run,
            retry=settings.read_retry,
            timeout=settings.read_timeout,
        )
        records = [Record.model_validate(item) for item in output or []]
        spec = conn.object_spec(object_type)
        for record in records:
            self.add_taint(record.provenance(connector, spec))
        return records

    # -- memory -----------------------------------------------------------------------------

    def _memory(self) -> ContextProvider:
        memory = self._env.services.memory
        if memory is None:
            raise ConfigurationError("this runtime has no memory; pass memory=... to Runtime")
        return memory

    async def retrieve(self, query: ContextQuery | str, **options: Any) -> ContextBundle:
        seq = self._v.next_call()
        memory = self._memory()
        if isinstance(query, str):
            query = ContextQuery(text=query, **options)
        elif options:
            query = query.model_copy(update=options)
        if query.account_id is None and self.scope.account_id is not None:
            query = query.model_copy(update={"account_id": self.scope.account_id})
        resolved = query

        async def run() -> ContextBundle:
            return await memory.assemble(resolved, scope=self.scope)

        settings = self._env.settings
        output = await self._call(
            seq,
            CallKind.RETRIEVE,
            "memory",
            resolved.model_dump(mode="json", exclude_defaults=True),
            run,
            retry=settings.read_retry,
            timeout=settings.read_timeout,
        )
        bundle = ContextBundle.model_validate(output)
        self.add_taint(bundle.provenance)
        return bundle

    async def remember(self, write: MemoryWrite) -> MemoryWriteResult:
        seq = self._v.next_call()
        memory = self._memory()
        origin = f"{self.run_id}/{self.visit_id}#{seq}"
        provenance = self.taint

        async def run() -> MemoryWriteResult:
            return await memory.remember(write, scope=self.scope, provenance=provenance, origin=origin)

        output = await self._call(
            seq,
            CallKind.REMEMBER,
            write.layer.value,
            write.model_dump(mode="json", exclude_defaults=True),
            run,
            retry=self._env.settings.read_retry,
        )
        return MemoryWriteResult.model_validate(output)

    # -- time, timers and signals -----------------------------------------------------------

    async def sleep(self, seconds: float) -> None:
        seq = self._v.next_call()
        env = self._env
        seconds = max(0.0, float(seconds))
        proposed_wake = env.clock.now() + seconds
        self._v.enter()
        try:
            call = await self._begin(
                seq,
                CallKind.TIMER,
                "sleep",
                {"seconds": seconds},
                reentrant=True,
                extra={"wake_at": proposed_wake},
            )
            if call.done:
                return
            wake_at = (
                float(call.memo.extra.get("wake_at", proposed_wake))
                if call.memo is not None
                else proposed_wake
            )
            remaining = wake_at - env.clock.now()
            if remaining > env.settings.inline_wait_seconds:
                raise self._park(wake_at=wake_at, reason="sleep")
            if remaining > 0:
                await env.clock.sleep(remaining)
            await self._complete(call, None)
        finally:
            self._v.leave()

    async def wait_signal(self, name: str, *, timeout: float | None = None) -> Any:
        seq = self._v.next_call()
        env = self._env
        proposed_deadline = env.clock.now() + timeout if timeout is not None else None
        self._v.enter()
        try:
            call = await self._begin(
                seq,
                CallKind.SIGNAL,
                name,
                {"name": name, "timeout": timeout},
                reentrant=True,
                extra={"deadline": proposed_deadline},
            )
            if call.done:
                output = call.output or {}
                return output.get("payload") if output.get("received") else None
            deadline = (
                call.memo.extra.get("deadline", proposed_deadline)
                if call.memo is not None
                else proposed_deadline
            )
            while True:
                async with env.together() as append:
                    found, payload = await env.store.take_signal(self.run_id, name)
                    if found:
                        await self._complete(call, {"received": True, "payload": payload}, append=append)
                if found:
                    return key_sorted(payload)
                if deadline is not None:
                    remaining = float(deadline) - env.clock.now()
                    if remaining <= 0:
                        await self._complete(call, {"received": False, "payload": None})
                        return None
                    if remaining <= env.settings.inline_wait_seconds:
                        await env.clock.sleep(remaining)
                        continue
                raise self._park(
                    wake_at=float(deadline) if deadline is not None else None,
                    signals=(name,),
                    reason=f"signal {name}",
                )
        finally:
            self._v.leave()

    async def now(self) -> float:
        seq = self._v.next_call()
        clock = self._env.clock

        async def run() -> float:
            return clock.now()

        return float(await self._call(seq, CallKind.TIME, "now", {}, run))

    def random(self) -> float:
        return self._v.rng.random()

    def uuid(self) -> str:
        self._v.uuids += 1
        return stable_id("id", self.run_id, self.visit_id, str(self._v.uuids))

    def elapsed(self) -> float:
        return max(0.0, self._v.last_ts - self._v.started_ts - self._v.waited)

    # -- pins and custom events -------------------------------------------------------------

    async def pinned(self, key: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        env = self._env
        if key in env.pins:
            return key_sorted(env.pins[key])
        value = to_jsonable(await loader())
        return key_sorted(await env.set_pin(key, value))

    async def emit(self, name: str, payload: Mapping[str, Any] | None = None) -> None:
        self._v.emits += 1
        number = self._v.emits
        if number in self._v.memo.emitted:
            return
        await self._env.append(
            EventType.CUSTOM,
            self.visit_id,
            {"name": name, "n": number, "payload": to_jsonable(dict(payload or {}))},
        )

    @property
    def usage(self) -> BudgetUsage:
        usage = self._v.usage.model_copy()
        usage.seconds = self.elapsed()
        return usage
