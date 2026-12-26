"""The engine: executes one claimed run, superstep by superstep.

A superstep runs every node visit that is due, in parallel, merges their state updates
through the state model's reducers, decides which visits are due next, and commits the
new checkpoint together with a ``superstep.committed`` journal event in one transaction.

Resuming needs no special code path. The engine loads the last checkpoint and the journal
events written after it (the superstep that was in flight), and runs the superstep again.
Visits that already completed are taken from the journal. A visit that was interrupted is
executed again, and each call it makes is answered from the journal until it reaches the
point where it stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
import random
import threading
from collections.abc import Awaitable, Iterator, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from pydantic import BaseModel

from honeyguide.core.budget import BudgetUsage
from honeyguide.core.canonical import key_sorted, to_jsonable
from honeyguide.core.crashpoints import crashpoint
from honeyguide.core.errors import (
    BudgetExceededError,
    GraphError,
    LeaseLostError,
    RunCancelledError,
    UncertainOutcomeError,
    ValidationFailedError,
    VersionUnavailableError,
)
from honeyguide.core.graph import (
    END,
    START,
    Command,
    CompiledGraph,
    Escalate,
    NodeFn,
    NodeResult,
    NodeSpec,
    Send,
    Stop,
    TaskSpec,
    resolve_next,
)
from honeyguide.core.handoff import Handoff, HandoffEnvelope
from honeyguide.core.journal import EventType, RunStatus
from honeyguide.core.plain import SyncContext
from honeyguide.core.provenance import Provenance
from honeyguide.core.state import get_reducers, load_state, merge_updates

from .context import (
    Memo,
    ParkRequest,
    RunContext,
    RunControl,
    RunEnv,
    Services,
    VisitMemo,
    VisitState,
    describe_error,
    is_being_cancelled,
)
from .registry import GraphRegistry
from .replay import ReplaySource
from .store import Checkpoint, Lease, NewEvent, TaskRecord

__all__ = ["Engine", "RunOutcome", "VisitOutcome", "seal_tasks"]

PLAIN_NODE_THREADS = 64
"""Threads in the pool that runs plain function nodes, per process.

Plain nodes have a pool of their own. A plain node waits in its thread for each call it
makes, and a plain step or tool it calls runs in asyncio's default pool, so if both shared
one pool, nodes waiting for steps could fill it and the steps would never start."""

_plain_pool: ThreadPoolExecutor | None = None
_plain_pool_lock = threading.Lock()


def _plain_nodes() -> ThreadPoolExecutor:
    global _plain_pool
    with _plain_pool_lock:
        if _plain_pool is None:
            _plain_pool = ThreadPoolExecutor(
                max_workers=PLAIN_NODE_THREADS, thread_name_prefix="honeyguide-node"
            )
        return _plain_pool


log = logging.getLogger("honeyguide.runtime")


def hold_back_seconds(takeovers: int, lease_seconds: float) -> float:
    """How long a run waits before its next try when ``takeovers`` workers in a row died with it.

    About half a lease after the second one and four times as long after each further one, up
    to twenty leases: 15 seconds, a minute and four minutes with the default lease of 30.

    When a worker dies, all the runs it was executing are taken over together, and nobody
    can tell which of them was to blame. The waits differ by up to half either way, so those
    runs do not start together again: the others get on with their work, or finish it, while
    the one to blame waits.
    """
    mean = min(lease_seconds * 0.5 * 4.0 ** min(takeovers - 2, 10), lease_seconds * 20)
    return mean * random.uniform(0.5, 1.5)


class Suspects:
    """The runs at work in one process that may be what kills their workers.

    The first of them is at work without the others, so that it takes none of them with it if
    it is the one to blame. Each one that gets further makes room for one more at a time. So
    when the workers died of something else, and many runs with them, these are all back at
    work soon, and do not wait for one another.

    A run in its last try fails if this worker dies as well, so it has fewer of the others
    beside it: none at first, and one more for each eight that got further.
    """

    def __init__(self) -> None:
        self._at_work: dict[Lease, bool] = {}
        """Each with whether it is in its last try."""
        self._cleared = 0
        """How many got further here, one soon after the other."""
        self._empty_since = 0.0

    def __len__(self) -> int:
        return len(self._at_work)

    def have_room(self, *, last_try: bool) -> bool:
        """Whether one more may be executed now."""
        careful = last_try or any(self._at_work.values())
        return len(self._at_work) <= self._cleared // (8 if careful else 1)

    @contextlib.contextmanager
    def one_more(self, env: RunEnv, *, last_try: bool) -> Iterator[None]:
        """Around the execution of such a run.

        It counts until it gets further. A run that hangs counts for two leases: one that
        keeps the event loop busy has lost its lease by then.
        """
        loop = asyncio.get_running_loop()
        lease, lease_seconds = env.lease, env.settings.lease_seconds
        if not self._at_work and loop.time() - self._empty_since > lease_seconds:
            self._cleared = 0  # Those before have nothing to do with this one.
        self._at_work[lease] = last_try

        def gone(cleared: int) -> None:
            if lease in self._at_work:
                del self._at_work[lease]
                self._empty_since = loop.time()
                self._cleared = cleared

        def got_further() -> None:
            gone(self._cleared + 1)

        env.on_progress = got_further
        timer = loop.call_later(2 * lease_seconds, got_further)
        try:
            yield
            got_further()
        finally:
            timer.cancel()
            gone(0)  # If it is still among them: the lease is lost, for example.


@dataclass
class VisitOutcome:
    """How one node visit ended."""

    visit: str
    node: str
    status: Literal["completed", "parked", "failed"]
    update: dict[str, Any] = field(default_factory=dict)
    goto: tuple[str | Send, ...] | None = None
    handoff: HandoffEnvelope | None = None
    terminal: dict[str, Any] | None = None
    taint: Provenance = field(default_factory=Provenance.empty)
    usage: BudgetUsage = field(default_factory=BudgetUsage)
    wake_at: float | None = None
    signals: tuple[str, ...] = ()
    reason: str = ""
    error: dict[str, Any] | None = None
    exception: BaseException | None = None


@dataclass(frozen=True)
class RunOutcome:
    """What happened to a run during one execution by the engine."""

    run_id: str
    status: str
    """A :class:`~honeyguide.core.journal.RunStatus` value, ``"released"`` or ``"lost"``."""
    detail: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in {s.value for s in RunStatus if s.terminal}


def _seal(
    graph: CompiledGraph[Any], *, source: str, target: str, handoff: Any, provenance: Provenance
) -> HandoffEnvelope:
    """Turn a handoff into the envelope that is journaled, after checking the receiver's contract."""
    if isinstance(handoff, HandoffEnvelope):
        envelope = handoff
    elif isinstance(handoff, Handoff):
        envelope = handoff.envelope(source=source, target=target, provenance=provenance)
    else:
        raise ValidationFailedError(
            f"node {source!r} sent {type(handoff).__name__} to {target!r}; a handoff must be a Handoff subclass"
        )
    spec = graph.nodes.get(target)
    if spec is None:
        raise GraphError(f"node {source!r} handed off to unknown node {target!r} in graph {graph.name!r}")
    if spec.accepts is None:
        raise ValidationFailedError(
            f"node {target!r} received a {envelope.schema_name} handoff from {source!r} but declares no "
            "accepted handoff type; add accepts=<HandoffType> to the node"
        )
    envelope.open(spec.accepts)
    return envelope


def seal_tasks(
    graph: CompiledGraph[Any],
    specs: Sequence[TaskSpec],
    superstep: int,
    *,
    prefix: str = "",
    provenance: Provenance | None = None,
) -> tuple[list[TaskRecord], list[HandoffEnvelope]]:
    """Give the next visits their ids and seal any handoff a router attached.

    Returns the tasks and the envelopes that were sealed here (handoffs sent by nodes are
    sealed earlier, when the sending visit completes).
    """
    records: list[TaskRecord] = []
    sealed: list[HandoffEnvelope] = []
    for index, spec in enumerate(specs):
        visit = f"{superstep}.{index}:{spec.node}"
        if prefix:
            visit = f"{prefix}/{visit}"
        handoff = spec.handoff
        if handoff is not None and not isinstance(handoff, HandoffEnvelope):
            handoff = _seal(
                graph,
                source=spec.source or START,
                target=spec.node,
                handoff=handoff,
                provenance=provenance or Provenance.empty(),
            )
            sealed.append(handoff)
        records.append(TaskRecord(visit=visit, node=spec.node, source=spec.source, handoff=handoff))
    return records, sealed


def _as_update(value: Mapping[str, Any] | BaseModel | None) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return dict(value.model_dump(mode="json", exclude_unset=True))
    return dict(to_jsonable(dict(value)))


def _pick_terminal(outcomes: Sequence[VisitOutcome]) -> dict[str, Any] | None:
    """Escalation wins over a plain stop; otherwise the first in task order."""
    terminals = [o.terminal for o in outcomes if o.terminal is not None]
    if not terminals:
        return None
    for terminal in terminals:
        if terminal.get("kind") == "escalate":
            return terminal
    return terminals[0]


def _is_park(exc: BaseException) -> bool:
    """True for a request to park, also when a ``TaskGroup`` in node code has wrapped it.

    A task group cancels its other tasks when one of them asks to park, and raises a group
    of what the tasks ended with. Such a group is a request to park when every task in it
    asked to park or was cancelled.
    """
    if isinstance(exc, ParkRequest):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return all(isinstance(inner, asyncio.CancelledError) or _is_park(inner) for inner in exc.exceptions)
    return False


def _sum_usage(outcomes: Sequence[VisitOutcome]) -> BudgetUsage:
    total = BudgetUsage()
    for outcome in outcomes:
        total.tokens += outcome.usage.tokens
        total.cost_usd += outcome.usage.cost_usd
        total.tool_calls += outcome.usage.tool_calls
        total.model_calls += outcome.usage.model_calls
    return total


def _call_plain(spec: NodeSpec, ctx: SyncContext, state: Any) -> NodeResult:
    """Run a plain function node in a worker thread."""
    assert spec.fn is not None
    result = spec.fn(ctx, state)  # type: ignore[arg-type]
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise ValidationFailedError(
            f"node {spec.name!r} is a plain function but returned an awaitable; "
            "write it as async def to await inside it"
        )
    return result


class Engine:
    """Executes claimed runs. One engine serves every run of a runtime."""

    def __init__(
        self,
        services: Services,
        registry: GraphRegistry,
        replays: MutableMapping[str, ReplaySource] | None = None,
    ) -> None:
        self.services = services
        self.registry = registry
        self.replays: MutableMapping[str, ReplaySource] = replays if replays is not None else {}

    # -- entry point ------------------------------------------------------------------------

    async def execute(
        self,
        lease: Lease,
        *,
        control: RunControl | None = None,
        worker: str = "local",
        suspects: Suspects | None = None,
    ) -> RunOutcome:
        """Drive a claimed run until it finishes, parks, or the lease is lost.

        ``suspects`` is for a process that executes several runs at a time. With it, a run that
        may be what kills its workers waits in the queue before each new try
        (:func:`hold_back_seconds`), and while there is no room for it among the
        :class:`Suspects`.
        """
        store = self.services.store
        settings = self.services.settings
        stored = await store.get_run(lease.run_id)
        if stored.lease_owner != lease.owner or stored.lease_token != lease.token:
            return RunOutcome(lease.run_id, "lost")
        record = stored.record
        try:
            graph = self.registry.get(record.workflow, record.workflow_version)
        except VersionUnavailableError as exc:
            await store.release(lease, delay=settings.version_retry_seconds)
            return RunOutcome(lease.run_id, "released", str(exc))

        control = control or RunControl()
        if stored.cancel_requested:
            control.cancel_requested = True
        checkpoint = stored.checkpoint
        memo = Memo.build(await store.load_events(lease.run_id, after_seq=checkpoint.seq))
        env = RunEnv(
            self.services,
            lease,
            record,
            budget=record.budget or graph.budget or settings.default_budget,
            committed=checkpoint.usage,
            replay=self.replays.get(lease.run_id),
            control=control,
        )
        started = {"worker": worker, "attempt": record.attempts}
        try:
            if lease.taken_over:
                outcome = await self._take_over(
                    env, checkpoint, memo, started, hold_back=suspects is not None
                )
                if outcome is not None:
                    return outcome
            if memo.takeovers < 2 or control.cancel_requested:
                if not lease.taken_over:
                    env.defer(EventType.RUN_STARTED, None, started)
                return await self._drive(env, graph, checkpoint, memo)
            # The run may be what kills its workers.
            last_try = self._is_last_try(memo)
            if suspects is not None and not suspects.have_room(last_try=last_try):
                await store.release(lease, delay=hold_back_seconds(2, settings.lease_seconds))
                return RunOutcome(lease.run_id, "released", "other runs like this one are at work here")
            with (
                suspects.one_more(env, last_try=last_try)
                if suspects is not None
                else contextlib.nullcontext()
            ):
                if not lease.taken_over:
                    # Not deferred, so that the next worker knows that the run was executed here.
                    await env.append(EventType.RUN_STARTED, None, started)
                return await self._drive(env, graph, checkpoint, memo)
        except LeaseLostError:
            log.warning("run %s: lease lost, another worker owns it now", lease.run_id)
            return RunOutcome(lease.run_id, "lost")
        finally:
            env.close()

    async def _take_over(
        self,
        env: RunEnv,
        checkpoint: Checkpoint,
        memo: Memo,
        started: dict[str, Any],
        *,
        hold_back: bool,
    ) -> RunOutcome | None:
        """Take a run over from a worker that died with it, or stopped renewing its lease.

        A run that several workers in a row have died with, while nothing of it was finished,
        is probably what kills them. It fails after ``max_run_restarts`` of them. Before that
        it goes back to the queue for a while each time, with ``hold_back``. Returns the
        outcome in these two cases, and ``None`` when the run goes on now.
        """
        settings = env.settings
        # From the second death on, each start is in the journal before the run is executed. A
        # worker that died without one had claimed the run, and had not come to execute it.
        executed = memo.takeovers < 2 or memo.last_attempt == env.record.attempts - 1
        takeovers = started["takeovers"] = memo.takeovers = memo.takeovers + executed
        going_on = bool(checkpoint.tasks) and not env.control.cancel_requested
        limit, call_ends = self._restart_limit(memo)
        delay = 0.0
        if going_on and hold_back and 1 < takeovers < limit and not call_ends:
            delay = started["delay"] = round(hold_back_seconds(takeovers, settings.lease_seconds), 3)
        # Written now, and not with the next event: should this worker die as well, the next
        # one counts on from here.
        await env.append(EventType.RUN_STARTED, None, started)
        if not going_on or (takeovers < limit and not delay):
            return None

        unfinished = [
            task
            for task in checkpoint.tasks
            if (visit := memo.visits.get(task.visit)) is None or visit.completed is None
        ]
        names = ", ".join(dict.fromkeys(repr(task.node) for task in unfinished or checkpoint.tasks))
        where = f"while they executed {names}" if unfinished else f"after {names} had finished"
        what = f"{takeovers} workers in a row stopped {where}"
        run_id = env.record.run_id
        if delay:
            log.warning("run %s: %s; the next try is in %.0f seconds", run_id, what, delay)
            await env.store.release(env.lease, delay=delay)
            return RunOutcome(run_id, "released", what)
        error: dict[str, Any] = {
            "type": "WorkerCrashLoop",
            "message": (
                f"{what}, and nothing of the run was finished in between. Code outside the calls may "
                "use up the memory, end the process, or keep the event loop busy for longer than a "
                f"lease ({settings.lease_seconds:g} s)"
            ),
            "details": {"takeovers": takeovers, "visits": [task.visit for task in unfinished]},
        }
        if len(unfinished) == 1:
            error |= {"visit": unfinished[0].visit, "node": unfinished[0].node}
        log.error("run %s failed: %s", run_id, error["message"])
        return await self._finish(
            env,
            RunStatus.FAILED,
            [NewEvent(EventType.RUN_FAILED.value, payload={"error": error})],
            usage=env.record.usage,
            error=error,
        )

    def _restart_limit(self, memo: Memo) -> tuple[int, bool]:
        """How many workers in a row may die with the run, and whether a call of it ends now.

        A call in flight has a limit of its own. It fails there, in the execution that
        follows, and the node decides what then. The run goes on for as long as that takes.
        """
        settings = self.services.settings
        calls = memo.calls_in_flight()
        if not calls:
            return settings.max_run_restarts, False
        call_ends = any(call.crashes + 1 >= settings.max_call_restarts for call in calls)
        return max(settings.max_run_restarts, settings.max_call_restarts + 1 + call_ends), call_ends

    def _is_last_try(self, memo: Memo) -> bool:
        """Whether the run, or a call of it, fails for good if this worker dies as well."""
        limit, call_ends = self._restart_limit(memo)
        if memo.takeovers + 1 >= limit:
            return True
        most = self.services.settings.max_call_restarts
        return not call_ends and any(call.crashes + 2 >= most for call in memo.calls_in_flight())

    async def _drive(
        self, env: RunEnv, graph: CompiledGraph[Any], checkpoint: Checkpoint, memo: Memo
    ) -> RunOutcome:
        while True:
            if env.control.cancel_requested:
                return await self._finish(
                    env, RunStatus.CANCELLED, [NewEvent(EventType.RUN_CANCELLED.value, payload={})]
                )
            if not checkpoint.tasks:
                return await self._finish(
                    env,
                    RunStatus.COMPLETED,
                    [NewEvent(EventType.RUN_COMPLETED.value, payload={"result": checkpoint.state})],
                    result=checkpoint.state,
                )
            limit = self._limit_reached(env, graph, checkpoint)
            if limit is not None:
                return await self._finish(
                    env,
                    RunStatus.STOPPED,
                    [NewEvent(EventType.RUN_STOPPED.value, payload={"reason": limit})],
                    result=checkpoint.state,
                )
            next_checkpoint, outcome = await self._superstep(env, graph, checkpoint, memo)
            if outcome is not None:
                return outcome
            assert next_checkpoint is not None
            checkpoint = next_checkpoint
            memo = Memo()

    @staticmethod
    def _limit_reached(env: RunEnv, graph: CompiledGraph[Any], checkpoint: Checkpoint) -> str | None:
        if checkpoint.superstep >= graph.max_supersteps:
            return f"reached max_supersteps ({graph.max_supersteps}) of workflow {graph.name!r}"
        if env.budget is not None:
            usage = checkpoint.usage.model_copy(update={"iterations": checkpoint.superstep})
            hit = usage.exceeded(env.budget)
            if hit is None and usage.would_exceed_iterations(env.budget):
                hit = ("max_iterations", float(usage.iterations), float(env.budget.max_iterations or 0))
            if hit is not None:
                return f"run budget exhausted: {hit[0]} used {hit[1]:g} of {hit[2]:g}"
        return None

    # -- one superstep ------------------------------------------------------------------------

    async def _superstep(
        self, env: RunEnv, graph: CompiledGraph[Any], checkpoint: Checkpoint, memo: Memo
    ) -> tuple[Checkpoint | None, RunOutcome | None]:
        clock = env.clock
        env.active_since = clock.now()
        env.spent = checkpoint.usage.model_copy()
        env.defer(
            EventType.SUPERSTEP_STARTED,
            None,
            {
                "superstep": checkpoint.superstep,
                "tasks": [task.visit for task in checkpoint.tasks],
                "resumed": bool(memo),
            },
        )
        field_taint = {name: Provenance.model_validate(value) for name, value in checkpoint.taint.items()}
        outcomes = await self._run_tasks(
            env, graph, checkpoint.tasks, checkpoint.state, field_taint, memo, checkpoint.superstep
        )

        failed = next((o for o in outcomes if o.status == "failed"), None)
        if failed is not None:
            return None, await self._finish_failed(env, checkpoint, failed)

        parked = [o for o in outcomes if o.status == "parked"]
        if parked:
            wake_times = [o.wake_at for o in parked if o.wake_at is not None]
            signals = sorted({name for o in parked for name in o.signals})
            await env.flush()
            await env.store.park(
                env.lease,
                wake_at=min(wake_times) if wake_times else None,
                waiting_on=signals,
                usage=env.current_usage(),
                reason="; ".join(dict.fromkeys(o.reason for o in parked if o.reason)),
            )
            return None, RunOutcome(env.record.run_id, RunStatus.WAITING.value)

        usage = env.spent.model_copy()
        usage.seconds = checkpoint.usage.seconds + max(0.0, clock.now() - env.active_since)
        usage.iterations = checkpoint.superstep + 1
        try:
            state, field_taint = self._merge(graph, checkpoint.state, field_taint, outcomes)
            terminal = _pick_terminal(outcomes)
            specs: list[TaskSpec] = []
            joins: dict[str, list[str]] = {}
            if terminal is None:
                specs, joins = resolve_next(
                    graph,
                    [(o.node, o.goto, o.handoff) for o in outcomes],
                    load_state(graph.state_model, state),
                    checkpoint.joins,
                )
            tasks, router_handoffs = seal_tasks(
                graph,
                specs,
                checkpoint.superstep + 1,
                provenance=Provenance.merge(*field_taint.values()),
            )
        except Exception as exc:
            # Also what a router or a reducer raises. It would raise the same again, so the run
            # fails here instead of going back to the queue for ever.
            error = describe_error(exc)
            return None, await self._finish(
                env,
                RunStatus.FAILED,
                [NewEvent(EventType.RUN_FAILED.value, payload={"error": error})],
                error=error,
            )

        committed = Checkpoint(
            superstep=checkpoint.superstep + 1,
            state=state,
            tasks=tasks,
            joins=joins,
            taint={name: value.model_dump(mode="json") for name, value in field_taint.items() if value},
            usage=usage,
        )
        commit_event = NewEvent(
            EventType.SUPERSTEP_COMMITTED.value,
            payload={
                "superstep": checkpoint.superstep,
                "state": state,
                "next": [task.visit for task in tasks],
                "handoffs": [envelope.model_dump(mode="json") for envelope in router_handoffs],
            },
        )
        crashpoint("runtime.before_superstep_commit")

        if terminal is not None:
            escalate = terminal.get("kind") == "escalate"
            payload = {"reason": terminal.get("reason", "")}
            if escalate:
                payload["to"] = terminal.get("to", "human")
            final = NewEvent(
                (EventType.RUN_ESCALATED if escalate else EventType.RUN_STOPPED).value, payload=payload
            )
            return None, await self._finish(
                env,
                RunStatus.ESCALATED if escalate else RunStatus.STOPPED,
                [commit_event, final],
                result=state,
                checkpoint=committed,
                usage=usage,
            )
        if not tasks:
            final = NewEvent(EventType.RUN_COMPLETED.value, payload={"result": state})
            return None, await self._finish(
                env,
                RunStatus.COMPLETED,
                [commit_event, final],
                result=state,
                checkpoint=committed,
                usage=usage,
            )

        await env.flush()
        stored = await env.store.commit_checkpoint(env.lease, committed, commit_event)
        crashpoint("runtime.after_superstep_commit")
        return stored, None

    @staticmethod
    def _merge(
        graph: CompiledGraph[Any],
        state: Mapping[str, Any],
        field_taint: Mapping[str, Provenance],
        outcomes: Sequence[VisitOutcome],
    ) -> tuple[dict[str, Any], dict[str, Provenance]]:
        """Apply the visits' updates to the state and track which data influenced each field."""
        merged = merge_updates(graph.state_model, state, [(o.visit, o.update) for o in outcomes])
        reducers = get_reducers(graph.state_model)
        taint = dict(field_taint)
        for outcome in outcomes:
            for key in outcome.update:
                if key in reducers:
                    taint[key] = taint.get(key, Provenance.empty()).union(outcome.taint)
                else:
                    taint[key] = outcome.taint
        return merged, taint

    async def _finish(
        self,
        env: RunEnv,
        status: RunStatus,
        events: Sequence[NewEvent],
        *,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
        checkpoint: Checkpoint | None = None,
        usage: BudgetUsage | None = None,
    ) -> RunOutcome:
        async with env.write_order:
            await env.store.finish(
                env.lease,
                status=status,
                events=[*env.take_deferred(), *events],
                usage=usage or env.current_usage(),
                result=result,
                error=error,
                checkpoint=checkpoint,
            )
        self.replays.pop(env.record.run_id, None)
        detail = str(error.get("message", "")) if error else ""
        return RunOutcome(env.record.run_id, status.value, detail)

    async def _finish_failed(self, env: RunEnv, checkpoint: Checkpoint, failed: VisitOutcome) -> RunOutcome:
        """A visit failed. Most failures fail the run; a few end it in a more specific state."""
        error = dict(failed.error or {})
        error.setdefault("visit", failed.visit)
        error.setdefault("node", failed.node)
        exc = failed.exception
        if isinstance(exc, RunCancelledError):
            return await self._finish(
                env, RunStatus.CANCELLED, [NewEvent(EventType.RUN_CANCELLED.value, payload={})]
            )
        if isinstance(exc, BudgetExceededError) or error.get("type") == "BudgetExceededError":
            reason = f"budget exhausted in {failed.node!r}: {error.get('message', '')}"
            return await self._finish(
                env,
                RunStatus.STOPPED,
                [NewEvent(EventType.RUN_STOPPED.value, payload={"reason": reason, "error": error})],
                result=checkpoint.state,
            )
        if isinstance(exc, UncertainOutcomeError) or error.get("type") == "UncertainOutcomeError":
            payload = {"reason": error.get("message", ""), "to": "operator", "error": error}
            return await self._finish(
                env,
                RunStatus.ESCALATED,
                [NewEvent(EventType.RUN_ESCALATED.value, payload=payload)],
                result=checkpoint.state,
                error=error,
            )
        return await self._finish(
            env,
            RunStatus.FAILED,
            [NewEvent(EventType.RUN_FAILED.value, payload={"error": error})],
            error=error,
        )

    # -- visits -------------------------------------------------------------------------------

    async def _run_tasks(
        self,
        env: RunEnv,
        graph: CompiledGraph[Any],
        tasks: Sequence[TaskRecord],
        state: Mapping[str, Any],
        field_taint: Mapping[str, Provenance],
        memo: Memo,
        superstep: int,
    ) -> list[VisitOutcome]:
        base_taint = Provenance.merge(*field_taint.values())
        if len(tasks) == 1:
            return [await self._visit(env, graph, tasks[0], state, base_taint, memo, superstep)]
        results = await asyncio.gather(
            *(self._visit(env, graph, task, state, base_taint, memo, superstep) for task in tasks),
            return_exceptions=True,
        )
        outcomes: list[VisitOutcome] = []
        for result in results:
            if isinstance(result, BaseException):
                raise result
            outcomes.append(result)
        return outcomes

    async def _visit(
        self,
        env: RunEnv,
        graph: CompiledGraph[Any],
        task: TaskRecord,
        state: Mapping[str, Any],
        base_taint: Provenance,
        memo: Memo,
        superstep: int,
    ) -> VisitOutcome:
        visit_memo = memo.visit(task.visit)
        if visit_memo.completed is not None:
            outcome = self._outcome_from_payload(task, visit_memo.completed)
            env.spend(outcome.usage)
            return outcome

        spec = graph.nodes.get(task.node)
        started_now = env.defer(
            EventType.NODE_STARTED,
            task.visit,
            {
                "node": task.node,
                "kind": spec.kind if spec is not None else "function",
                "superstep": superstep,
                "attempt": visit_memo.starts + 1,
                "source": task.source,
                "handoff": task.handoff.model_dump(mode="json") if task.handoff is not None else None,
            },
        )
        started_ts = visit_memo.started_ts if visit_memo.started_ts is not None else started_now
        taint = base_taint.union(task.handoff.provenance if task.handoff is not None else None)
        try:
            if spec is None:
                raise GraphError(
                    f"node {task.node!r} does not exist in workflow {graph.name!r} version {graph.version!r}"
                )
            if spec.kind == "subgraph":
                nested = self._run_subgraph(env, graph, spec, task, state, taint, memo)
                outcome = await asyncio.wait_for(nested, spec.timeout)
            else:
                outcome = await self._run_node(env, graph, spec, task, state, taint, visit_memo, started_ts)
        except ParkRequest as park:
            return VisitOutcome(
                task.visit,
                task.node,
                "parked",
                wake_at=park.wake_at,
                signals=park.signals,
                reason=park.reason,
            )
        except LeaseLostError:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError) and is_being_cancelled():
                raise
            error = describe_error(exc)
            await env.append(EventType.NODE_FAILED, task.visit, {"node": task.node, "error": error})
            return VisitOutcome(task.visit, task.node, "failed", error=error, exception=exc)

        if outcome.status == "completed":
            await env.append(EventType.NODE_COMPLETED, task.visit, self._completed_payload(outcome))
            crashpoint("runtime.after_node_completed")
        elif outcome.status == "failed":
            await env.append(
                EventType.NODE_FAILED, task.visit, {"node": task.node, "error": outcome.error or {}}
            )
        return outcome

    async def _run_node(
        self,
        env: RunEnv,
        graph: CompiledGraph[Any],
        spec: NodeSpec,
        task: TaskRecord,
        state: Mapping[str, Any],
        taint: Provenance,
        visit_memo: VisitMemo,
        started_ts: float,
    ) -> VisitOutcome:
        # Sorted keys: the state of a resumed run comes from the database, which does not
        # keep the order of keys, and the node must see the same values as the first time.
        state_obj = load_state(graph.state_model, key_sorted(dict(state)))
        handoff: Handoff | None = None
        if task.handoff is not None:
            if spec.accepts is None:
                raise ValidationFailedError(
                    f"node {task.node!r} received a handoff but declares no accepted handoff type"
                )
            handoff = task.handoff.open(spec.accepts)
        visit = VisitState(env.record.run_id, task.visit, visit_memo, started_ts)
        ctx = RunContext(env, visit, node=task.node, handoff=handoff, taint=taint)

        call: Awaitable[NodeResult]
        plain: SyncContext | None = None
        if spec.kind == "agent":
            assert spec.runnable is not None
            call = spec.runnable.run_node(ctx, state_obj)
        elif spec.plain:
            assert spec.fn is not None
            loop = asyncio.get_running_loop()
            plain = SyncContext(ctx, loop=loop)
            # The thread gets a copy of the context variables, as asyncio.to_thread gives.
            run = functools.partial(contextvars.copy_context().run, _call_plain, spec, plain, state_obj)
            call = loop.run_in_executor(_plain_nodes(), run)
        else:
            assert spec.fn is not None
            call = cast(NodeFn, spec.fn)(ctx, state_obj)

        async def attempt() -> NodeResult:
            try:
                return await call
            except (LeaseLostError, RunCancelledError):
                raise  # the run is not this worker's any more: do not wait for anything
            except BaseException as exc:
                stray = isinstance(exc, asyncio.CancelledError) and not is_being_cancelled()
                parked = bool(visit.parks) and _is_park(exc)
                if not parked and not stray and not isinstance(exc, Exception):
                    raise
                # The node asked to park, or failed. If it had started other calls beside
                # the one that ended it, with asyncio.gather, they are still running. Let
                # them finish and reach the journal first: a call that is left in flight
                # here would go on behind a run that is parked or has failed, and would be
                # made a second time when the node is executed again.
                await visit.drain()
                if parked:
                    raise ParkRequest.merged(visit.parks) from None
                raise

        try:
            if spec.timeout is not None:
                result = await asyncio.wait_for(attempt(), spec.timeout)
            else:
                result = await attempt()
        finally:
            # Whatever is in flight now belongs to an attempt that is over: the node ran out
            # of time while it waited for its calls, the worker lost the run, or the node
            # started a call and never waited for it.
            visit.abandon()
            if plain is not None:
                # A plain node's thread cannot be stopped. Its next call to the context
                # raises instead of reaching the journal.
                plain.close()

        outcome = VisitOutcome(task.visit, task.node, "completed", taint=ctx.taint, usage=ctx.usage)
        goto: Any = None
        handoff_out: Any = None
        if result is None:
            pass
        elif isinstance(result, Command):
            outcome.update = _as_update(result.update)
            goto, handoff_out = result.goto, result.handoff
        elif isinstance(result, Stop):
            outcome.update = _as_update(result.update)
            outcome.terminal = {"kind": "stop", "reason": result.reason}
        elif isinstance(result, Escalate):
            outcome.update = _as_update(result.update)
            outcome.terminal = {"kind": "escalate", "reason": result.reason, "to": result.to}
        elif isinstance(result, Mapping | BaseModel):
            outcome.update = _as_update(result)
        else:
            raise ValidationFailedError(
                f"node {task.node!r} returned {type(result).__name__}; return None, a dict of state "
                "updates, Command, Stop or Escalate"
            )

        unknown = sorted(set(outcome.update) - set(graph.state_model.model_fields))
        if unknown:
            raise ValidationFailedError(
                f"node {task.node!r} wrote unknown state fields {unknown} "
                f"(state model {graph.state_model.__name__})"
            )

        if goto is not None:
            items: list[str | Send] = [goto] if isinstance(goto, str | Send) else list(goto)
            sealed: list[str | Send] = []
            for item in items:
                target = item.node if isinstance(item, Send) else item
                if target != END and target not in spec.destinations:
                    raise GraphError(
                        f"node {task.node!r} routed to {target!r}, which is not one of its declared "
                        f"destinations {list(spec.destinations)}; declare it with destinations=[...]"
                    )
                if isinstance(item, Send) and item.handoff is not None and target != END:
                    envelope = _seal(
                        graph, source=task.node, target=target, handoff=item.handoff, provenance=outcome.taint
                    )
                    sealed.append(Send(target, envelope))
                else:
                    sealed.append(item)
            outcome.goto = tuple(sealed)
            if handoff_out is not None:
                if len(sealed) != 1 or not isinstance(sealed[0], str):
                    raise ValidationFailedError(
                        f"node {task.node!r}: Command.handoff needs exactly one goto node; "
                        "use Send(node, handoff) to fan out"
                    )
                if sealed[0] != END:
                    outcome.handoff = _seal(
                        graph,
                        source=task.node,
                        target=sealed[0],
                        handoff=handoff_out,
                        provenance=outcome.taint,
                    )
        elif handoff_out is not None:
            raise ValidationFailedError(f"node {task.node!r}: Command.handoff was set without goto")
        return outcome

    async def _run_subgraph(
        self,
        env: RunEnv,
        graph: CompiledGraph[Any],
        spec: NodeSpec,
        task: TaskRecord,
        state: Mapping[str, Any],
        taint: Provenance,
        memo: Memo,
    ) -> VisitOutcome:
        """Run a nested graph inside this visit.

        The child's visits get ids under the parent visit (``2.0:team/0.0:research``) and
        journal their calls like any other visit. The child keeps no checkpoint of its own:
        after a crash its completed visits are found in the journal and its state is
        rebuilt by merging their updates again, which is deterministic.
        """
        child = spec.subgraph
        assert child is not None
        began = env.clock.now()
        parent_state = load_state(graph.state_model, state)
        if spec.subgraph_input is not None:
            child_input = dict(spec.subgraph_input(parent_state))
        else:
            dumped = parent_state.model_dump(mode="json")
            child_input = {k: v for k, v in dumped.items() if k in child.state_model.model_fields}
        try:
            initial = child.state_model.model_validate(child_input).model_dump(mode="json")
        except Exception as exc:
            raise ValidationFailedError(
                f"subgraph {task.node!r}: the parent state does not provide a valid input for "
                f"{child.state_model.__name__}: {exc}"
            ) from exc

        child_state: dict[str, Any] = dict(initial)
        field_taint: dict[str, Provenance] = dict.fromkeys(child_state, taint)
        entry_specs = []
        for entry in child.initial_tasks():
            accepts = child.nodes[entry.node].accepts
            passes = (
                task.handoff is not None
                and accepts is not None
                and task.handoff.schema_name == accepts.schema_name()
            )
            entry_specs.append(
                TaskSpec(
                    node=entry.node,
                    source=START,
                    handoff=(
                        task.handoff.model_copy(update={"target": entry.node})
                        if passes and task.handoff is not None
                        else None
                    ),
                )
            )
        tasks, _ = seal_tasks(child, entry_specs, 0, prefix=task.visit)
        joins: dict[str, list[str]] = {}
        usage = BudgetUsage()
        terminal: dict[str, Any] | None = None
        step = 0
        while tasks:
            if step >= child.max_supersteps:
                terminal = {"kind": "stop", "reason": f"subgraph {child.name!r} reached max_supersteps"}
                break
            if child.budget is not None:
                usage.iterations = step
                usage.seconds = max(0.0, env.clock.now() - began)
                hit = usage.exceeded(child.budget)
                if hit is None and usage.would_exceed_iterations(child.budget):
                    hit = ("max_iterations", float(step), float(child.budget.max_iterations or 0))
                if hit is not None:
                    terminal = {
                        "kind": "stop",
                        "reason": f"subgraph {child.name!r} exhausted its budget ({hit[0]})",
                    }
                    break
            outcomes = await self._run_tasks(env, child, tasks, child_state, field_taint, memo, step)
            spent = _sum_usage(outcomes)
            usage.tokens += spent.tokens
            usage.cost_usd += spent.cost_usd
            usage.tool_calls += spent.tool_calls
            usage.model_calls += spent.model_calls

            failed = next((o for o in outcomes if o.status == "failed"), None)
            if failed is not None:
                error = dict(failed.error or {})
                error.setdefault("visit", failed.visit)
                error.setdefault("node", failed.node)
                return VisitOutcome(
                    task.visit, task.node, "failed", error=error, exception=failed.exception, usage=usage
                )
            parked = [o for o in outcomes if o.status == "parked"]
            if parked:
                wake_times = [o.wake_at for o in parked if o.wake_at is not None]
                return VisitOutcome(
                    task.visit,
                    task.node,
                    "parked",
                    wake_at=min(wake_times) if wake_times else None,
                    signals=tuple(sorted({name for o in parked for name in o.signals})),
                    reason="; ".join(dict.fromkeys(o.reason for o in parked if o.reason)),
                )

            child_state, field_taint = self._merge(child, child_state, field_taint, outcomes)
            terminal = _pick_terminal(outcomes)
            if terminal is not None:
                break
            specs, joins = resolve_next(
                child,
                [(o.node, o.goto, o.handoff) for o in outcomes],
                load_state(child.state_model, child_state),
                joins,
            )
            step += 1
            tasks, _ = seal_tasks(
                child, specs, step, prefix=task.visit, provenance=Provenance.merge(*field_taint.values())
            )

        final = load_state(child.state_model, child_state)
        if spec.subgraph_output is not None:
            update = dict(to_jsonable(dict(spec.subgraph_output(final))))
        else:
            update = self._default_subgraph_update(graph, initial, child_state)
        return VisitOutcome(
            task.visit,
            task.node,
            "completed",
            update=update,
            terminal=terminal,
            taint=taint.union(Provenance.merge(*field_taint.values())),
            usage=usage,
        )

    @staticmethod
    def _default_subgraph_update(
        parent: CompiledGraph[Any], initial: Mapping[str, Any], final: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Map a child's final state to a parent update when no ``output`` function is given.

        Fields the two state models share are copied back if the child changed them. For a
        parent field with a reducer whose value is a list the child extended, only the new
        items are passed, so the parent's reducer does not add the old items twice.
        """
        reducers = get_reducers(parent.state_model)
        update: dict[str, Any] = {}
        for key, value in final.items():
            if key not in parent.state_model.model_fields or value == initial.get(key):
                continue
            before = initial.get(key)
            if (
                key in reducers
                and isinstance(value, list)
                and isinstance(before, list)
                and value[: len(before)] == before
            ):
                update[key] = value[len(before) :]
            else:
                update[key] = value
        return update

    # -- journal payloads ---------------------------------------------------------------------

    @staticmethod
    def _completed_payload(outcome: VisitOutcome) -> dict[str, Any]:
        goto: list[Any] | None = None
        if outcome.goto is not None:
            goto = []
            for item in outcome.goto:
                if isinstance(item, Send):
                    handoff = item.handoff
                    goto.append(
                        {
                            "node": item.node,
                            "handoff": handoff.model_dump(mode="json") if handoff is not None else None,
                        }
                    )
                else:
                    goto.append(item)
        return {
            "node": outcome.node,
            "update": outcome.update,
            "goto": goto,
            "handoff": outcome.handoff.model_dump(mode="json") if outcome.handoff is not None else None,
            "terminal": outcome.terminal,
            "taint": outcome.taint.model_dump(mode="json"),
            "usage": outcome.usage.model_dump(mode="json"),
        }

    @staticmethod
    def _outcome_from_payload(task: TaskRecord, payload: Mapping[str, Any]) -> VisitOutcome:
        goto: tuple[str | Send, ...] | None = None
        raw_goto = payload.get("goto")
        if raw_goto is not None:
            items: list[str | Send] = []
            for item in raw_goto:
                if isinstance(item, Mapping):
                    raw = item.get("handoff")
                    items.append(
                        Send(
                            str(item["node"]),
                            HandoffEnvelope.model_validate(raw) if raw is not None else None,
                        )
                    )
                else:
                    items.append(str(item))
            goto = tuple(items)
        raw_handoff = payload.get("handoff")
        return VisitOutcome(
            task.visit,
            task.node,
            "completed",
            update=dict(payload.get("update") or {}),
            goto=goto,
            handoff=HandoffEnvelope.model_validate(raw_handoff) if raw_handoff is not None else None,
            terminal=dict(payload["terminal"]) if payload.get("terminal") else None,
            taint=Provenance.model_validate(payload.get("taint") or {}),
            usage=BudgetUsage.model_validate(payload.get("usage") or {}),
        )
