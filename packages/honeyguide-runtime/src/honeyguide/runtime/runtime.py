"""The runtime: the one object an application talks to.

::

    runtime = Runtime(db, model=router, actions=action_plane, memory=memory, connectors={"crm": crm})
    await runtime.migrate()
    runtime.register(lead_assignment_graph)

    run = await runtime.start("lead_assignment", {"lead_id": "00Q1"}, scope=scope)
    await runtime.worker().run()  # in a worker process

``start`` only writes the run to the database. Workers claim runs, execute them and record
every step in the journal. For tests, scripts and evaluations, :meth:`Runtime.run` starts
a run and executes it in the calling process.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import math
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from honeyguide.core.actions import ActionGateway
from honeyguide.core.budget import Budget
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import Connector
from honeyguide.core.controls import CORE_MIGRATIONS
from honeyguide.core.db import Database, MigrationSet, connect, default_database_url, migrate
from honeyguide.core.errors import (
    ConfigurationError,
    GraphError,
    HoneyguideError,
    ValidationFailedError,
)
from honeyguide.core.graph import CompiledGraph, Graph
from honeyguide.core.hooks import ModelHook, checked_hooks
from honeyguide.core.ids import new_id
from honeyguide.core.journal import EventType, JournalEvent, RunRecord, RunStatus
from honeyguide.core.llm import ModelGateway
from honeyguide.core.memory import ContextProvider
from honeyguide.core.provenance import Provenance, TrustLevel
from honeyguide.core.redaction import Redactor
from honeyguide.core.scope import Scope
from honeyguide.core.state import load_state
from honeyguide.core.trace import Trace

from .context import Memo, RunControl, RuntimeSettings, Services, is_being_cancelled
from .engine import Engine, RunOutcome, seal_tasks
from .registry import GraphRegistry
from .replay import ReplaySource
from .retention import HOLD_TAG, PruneReport, seconds_of
from .scheduler import next_fire_time
from .schema import RUNTIME_MIGRATIONS
from .store import Checkpoint, Lease, NewEvent, RunStore, ScheduleRecord, StoredRun

__all__ = ["Runtime"]

log = logging.getLogger("honeyguide.runtime")

_RETRYABLE = (RunStatus.FAILED, RunStatus.ESCALATED, RunStatus.STOPPED)


def _router_for(name: str, clock: Clock) -> ModelGateway:
    """Build the router for a model named as ``provider:model``."""
    try:
        from honeyguide.routing import Router
    except ImportError as exc:  # pragma: no cover - depends on what is installed
        raise ConfigurationError(
            f"the model {name!r} is named by a string, which needs honeyguide-routing: "
            "pip install honeyguide-routing"
        ) from exc
    return Router.for_model(name, clock=clock)


def _fields_given(state: BaseModel) -> list[str]:
    """The fields of a run's first state that its input decided, also through a validator.

    That is every field but those that still have the default of the state model.
    """
    given = []
    for name, field in type(state).model_fields.items():
        value = getattr(state, name)
        if name not in state.model_fields_set and field.default_factory is None and value == field.default:
            continue
        if name not in state.model_fields_set and field.default_factory is not None and not value:
            continue  # still empty, as a list or a dict starts
        given.append(name)
    return given


@dataclass(frozen=True)
class _Trigger:
    event: str
    workflow: str
    version: str | None
    map_input: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None
    when: Callable[[Mapping[str, Any]], bool] | None


class Runtime:
    """Durable execution of registered workflow graphs on one database.

    ``model`` answers every model call the runs make: a gateway such as a router, or a
    model named as ``provider:model``, for example ``"anthropic:claude-sonnet-5-5"``. A
    name builds a router for that one model with :meth:`Router.for_model
    <honeyguide.routing.Router.for_model>`, and :meth:`close` closes it.

    ``model_hooks`` see every model call of every run: each request before it is sent and
    each answer before the node gets it. :class:`~honeyguide.core.hooks.RedactPII`, for
    example, keeps personal data away from the model. See :mod:`honeyguide.core.hooks`.

    :meth:`open` is the short way to build one: ``await Runtime.open()`` keeps the runs in
    the SQLite file ``honeyguide.db`` and creates its tables, so a script needs no
    database server and no set-up step.
    """

    def __init__(
        self,
        db: Database,
        *,
        model: ModelGateway | str | None = None,
        actions: ActionGateway | None = None,
        memory: ContextProvider | None = None,
        connectors: Mapping[str, Connector] | None = None,
        clock: Clock | None = None,
        settings: RuntimeSettings | None = None,
        redactor: Redactor | None = None,
        model_hooks: Sequence[ModelHook] = (),
        migrations: Sequence[MigrationSet] = (),
    ) -> None:
        self.db = db
        self.clock: Clock = clock or SystemClock()
        self._own_gateway: Any = None
        if isinstance(model, str):
            model = self._own_gateway = _router_for(model, self.clock)
        self.settings = settings or RuntimeSettings()
        self.store = RunStore(db, self.clock)
        self.registry = GraphRegistry()
        self.services = Services(
            store=self.store,
            clock=self.clock,
            settings=self.settings,
            model=model,
            actions=actions,
            memory=memory,
            connectors=dict(connectors or {}),
            redactor=redactor or Redactor(),
            model_hooks=checked_hooks(model_hooks),
        )
        self.replays: dict[str, ReplaySource] = {}
        self.engine = Engine(self.services, self.registry, self.replays)
        self._migrations = list(migrations)
        self._triggers: dict[str, list[_Trigger]] = {}
        self._verified: set[tuple[str, str]] = set()
        self._owns_db = False

    # -- lifecycle --------------------------------------------------------------------------

    @classmethod
    async def open(cls, url: str | None = None, *, migrate: bool | None = None, **kwargs: Any) -> Runtime:
        """Connect to a database and build a runtime on it. Takes the same options as the constructor.

        ``url`` names the database: ``postgresql://...``, ``sqlite:///file.db``, or
        ``sqlite://`` for one in memory. Without it the runtime uses the database that
        ``HONEYGUIDE_DATABASE_URL`` names, and when that is not set either, the SQLite file
        ``honeyguide.db`` in the current folder, which is created when it does not exist.

        ``migrate`` creates or upgrades the tables as the database opens, as :meth:`migrate`
        does. By default a SQLite database is migrated and a Postgres database is not: a
        production database is usually migrated once per deploy, with ``honeyguide db
        migrate``, by a role that may create tables. Pass ``True`` or ``False`` to choose.
        """
        db = connect(url or default_database_url())
        await db.open()
        try:
            runtime = cls(db, **kwargs)
        except BaseException:
            await db.close()
            raise
        runtime._owns_db = True
        if migrate if migrate is not None else db.dialect == "sqlite":
            try:
                await runtime.migrate()
            except BaseException:
                await runtime.close()
                raise
        return runtime

    async def close(self) -> None:
        """Close the database if the runtime opened it, and the router if it built one."""
        if self._own_gateway is not None:
            gateway, self._own_gateway = self._own_gateway, None
            await gateway.aclose()
        if self._owns_db:
            await self.db.close()

    async def migrate(self) -> None:
        """Create or upgrade the database schema. Safe to call from several processes at once."""
        await migrate(self.db, CORE_MIGRATIONS, RUNTIME_MIGRATIONS, *self._migrations)

    def register(
        self, graph: Graph[Any] | CompiledGraph[Any], *, default: bool | None = None
    ) -> CompiledGraph[Any]:
        """Make a workflow version executable in this process."""
        return self.registry.register(graph, default=default)

    async def verify_versions(self) -> list[str]:
        """Compare registered graphs with the code hashes the database remembers.

        A version whose code changed without a version bump is unsafe for its runs that
        have not finished: they resume on the new code. When there are such runs, this
        raises, warns or passes, depending on ``settings.on_code_change``. When there are
        none, as while a workflow is being written and run again, the new code is simply
        recorded. Returns the warnings.
        """
        warnings: list[str] = []
        for graph in self.registry:
            key = (graph.name, graph.version)
            if key in self._verified:
                continue
            previous = await self.store.record_graph_version(
                graph.name, graph.version, graph.code_hash, graph.describe()
            )
            if previous is not None:
                unfinished = await self.store.count_unfinished(graph.name, graph.version)
                if unfinished:
                    runs = (
                        "1 run of that version has"
                        if unfinished == 1
                        else f"{unfinished} runs of that version have"
                    )
                    message = (
                        f"workflow {graph.name!r} version {graph.version!r} has different code than the "
                        f"version recorded in the database, and {runs} not finished. They resume on the "
                        "new code and may fail with a determinism error. Give changed workflows a new version."
                    )
                    if self.settings.on_code_change == "error":
                        raise ConfigurationError(message)
                    if self.settings.on_code_change == "warn":
                        log.warning(message)
                        warnings.append(message)
                await self.store.update_graph_version(graph.name, graph.version, graph.code_hash)
            self._verified.add(key)
        return warnings

    def default_scope(self) -> Scope:
        """The scope of a run started without one: the tenant ``settings.default_tenant``
        (``"default"`` unless it is changed), acting as the service principal ``system``.

        Raises :class:`~honeyguide.core.errors.ConfigurationError` when the settings have
        no default tenant, so that every run must be given a scope.
        """
        tenant = self.settings.default_tenant
        if tenant is None:
            raise ConfigurationError(
                "this runtime has no default tenant (RuntimeSettings.default_tenant is None): "
                "pass scope= with the tenant and principal of the request"
            )
        return Scope.system(tenant)

    # -- starting and inspecting runs ---------------------------------------------------------

    async def start(
        self,
        workflow: str,
        input: Mapping[str, Any] | BaseModel | None = None,
        *,
        scope: Scope | None = None,
        version: str | None = None,
        mode: str = "live",
        budget: Budget | None = None,
        tags: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        priority: int = 0,
        start_at: float | None = None,
        parent_run_id: str | None = None,
        input_trust: TrustLevel | str = TrustLevel.USER,
        replay: ReplaySource | None = None,
        run_id: str | None = None,
    ) -> RunRecord:
        """Create a run and put it in the queue.

        ``scope`` carries the tenant and the principal from the authenticated request. They
        are stored on the run and injected into every call the run makes; nothing a model
        produces can change them. Without a scope the run gets :meth:`default_scope`: the
        tenant ``default``, acting as the service principal ``system``.

        ``idempotency_key`` makes the call safe to repeat: a second call with the same key
        for the same tenant returns the run that already exists.

        ``input_trust`` labels the input for provenance tracking. Pass ``"external"`` when
        the input was written outside the tenant (a web form, an inbound email).
        """
        stored, _ = await self._create(
            workflow,
            input,
            scope=scope,
            version=version,
            mode=mode,
            budget=budget,
            tags=tags,
            idempotency_key=idempotency_key,
            priority=priority,
            start_at=start_at,
            parent_run_id=parent_run_id,
            input_trust=input_trust,
            replay=replay,
            run_id=run_id,
        )
        return stored.record

    async def _create(
        self,
        workflow: str,
        input: Mapping[str, Any] | BaseModel | None,
        *,
        scope: Scope | None = None,
        version: str | None = None,
        mode: str = "live",
        budget: Budget | None = None,
        tags: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        priority: int = 0,
        start_at: float | None = None,
        parent_run_id: str | None = None,
        input_trust: TrustLevel | str = TrustLevel.USER,
        replay: ReplaySource | None = None,
        run_id: str | None = None,
        owner: str | None = None,
    ) -> tuple[StoredRun, bool]:
        """Create a run, claimed for ``owner`` if one is given. Returns it, and whether it is new."""
        scope = scope if scope is not None else self.default_scope()
        await self.verify_versions()
        graph = self.registry.get(workflow, version)
        payload = input.model_dump(mode="json") if isinstance(input, BaseModel) else dict(input or {})
        try:
            first = graph.state_model.model_validate(payload)
            state = first.model_dump(mode="json")
        except Exception as exc:
            raise ValidationFailedError(
                f"input for workflow {workflow!r} does not satisfy {graph.state_model.__name__}: {exc}"
            ) from exc
        if mode not in ("live", "shadow", "eval", "replay"):
            raise ValidationFailedError(f"unknown run mode {mode!r}")
        if mode == "replay" and replay is None:
            raise ValidationFailedError(
                "a run in replay mode needs the recording: pass replay=RecordedReplay(trace)"
            )
        if not -(2**31) <= priority < 2**31:
            raise ValidationFailedError(f"priority {priority} does not fit in 32 bits")
        if start_at is not None and not math.isfinite(start_at):
            raise ValidationFailedError(f"start_at must be a time in seconds since 1970, not {start_at}")

        label = Provenance.single("input", TrustLevel.parse(input_trust)).model_dump(mode="json")
        tasks, _ = seal_tasks(graph, graph.initial_tasks(), 0)
        checkpoint = Checkpoint(
            superstep=0,
            state=state,
            tasks=tasks,
            taint=dict.fromkeys(_fields_given(first), label) if payload else {},
        )
        run_id = run_id or new_id("run")
        if replay is not None:
            self.replays[run_id] = replay
        stored, created = await self.store.create_run(
            scope=scope,
            workflow=graph.name,
            workflow_version=graph.version,
            input=payload,
            checkpoint=checkpoint,
            mode=mode,
            budget=budget,
            tags=tags,
            parent_run_id=parent_run_id,
            idempotency_key=idempotency_key,
            priority=priority,
            start_at=start_at,
            run_id=run_id,
            claim_for=(owner, self.settings.lease_seconds) if owner is not None else None,
            created_payload={
                "workflow": graph.name,
                "workflow_version": graph.version,
                "code_hash": graph.code_hash,
                "input": self.services.redactor.redact(payload),
                "mode": mode,
                "tags": dict(tags or {}),
                "budget": budget.model_dump(mode="json") if budget is not None else None,
                "parent_run_id": parent_run_id,
            },
        )
        if not created:
            self.replays.pop(run_id, None)
        return stored, created

    async def find(self, idempotency_key: str, *, scope: Scope | None = None) -> RunRecord | None:
        """The run that was started with this idempotency key for the scope's tenant, or ``None``."""
        scope = scope if scope is not None else self.default_scope()
        stored = await self.store._find_by_idempotency_key(scope.tenant_id, idempotency_key)
        return stored.record if stored is not None else None

    async def get(self, run_id: str, *, scope: Scope | None = None) -> RunRecord:
        """Load a run. With ``scope``, a run of another tenant is reported as not found."""
        stored = await self.store.get_run(run_id, tenant_id=scope.tenant_id if scope else None)
        return stored.record

    async def list_runs(
        self,
        *,
        scope: Scope | None = None,
        status: RunStatus | str | None = None,
        workflow: str | None = None,
        limit: int = 50,
    ) -> list[RunRecord]:
        """The newest runs of the scope's tenant, of the default tenant without a scope."""
        tenant = (scope if scope is not None else self.default_scope()).tenant_id
        runs = await self.store.list_runs(tenant_id=tenant, status=status, workflow=workflow, limit=limit)
        return [run.record for run in runs]

    async def events(
        self, run_id: str, *, after_seq: int = 0, scope: Scope | None = None
    ) -> list[JournalEvent]:
        if scope is not None:
            await self.store.get_run(run_id, tenant_id=scope.tenant_id)
        return await self.store.load_events(run_id, after_seq=after_seq)

    async def trace(self, run_id: str, *, scope: Scope | None = None) -> Trace:
        """The run's complete record: header plus journal. This is also the evaluation format."""
        record = await self.get(run_id, scope=scope)
        return Trace(run=record, events=await self.store.load_events(run_id))

    async def stream(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        poll_interval: float = 0.25,
        scope: Scope | None = None,
    ) -> AsyncIterator[JournalEvent]:
        """Yield the run's journal events as they are written, until the run ends."""
        cursor = after_seq
        while True:
            record = await self.get(run_id, scope=scope)
            events = await self.store.load_events(run_id, after_seq=cursor)
            for event in events:
                cursor = event.seq
                yield event
            if record.status.terminal and not events:
                return
            if not events:
                await asyncio.sleep(poll_interval)

    async def wait(
        self, run_id: str, *, timeout: float | None = None, poll_interval: float = 0.2
    ) -> RunRecord:
        """Wait until the run reaches a terminal status (some worker must be executing it)."""

        async def poll() -> RunRecord:
            while True:
                record = await self.get(run_id)
                if record.status.terminal:
                    return record
                await asyncio.sleep(poll_interval)

        if timeout is None:
            return await poll()
        return await asyncio.wait_for(poll(), timeout)

    # -- steering runs ------------------------------------------------------------------------

    async def signal(
        self,
        run_id: str,
        name: str,
        payload: Any = None,
        *,
        scope: Scope | None = None,
        dedupe_key: str | None = None,
    ) -> bool:
        """Deliver a signal to a run. Returns False if the run has ended or the signal is a duplicate."""
        stored = await self.store.get_run(run_id, tenant_id=scope.tenant_id if scope else None)
        if stored.record.status.terminal:
            return False
        return await self.store.add_signal(run_id, name, payload, dedupe_key=dedupe_key)

    async def cancel(self, run_id: str, *, scope: Scope | None = None) -> bool:
        """Cancel a run. A run that is executing stops at its next call.

        A run whose worker died is cancelled at once, without waiting for another worker.
        """
        return await self.store.request_cancel(run_id, tenant_id=scope.tenant_id if scope else None)

    async def retry(
        self,
        run_id: str,
        *,
        scope: Scope | None = None,
        discard_in_flight: bool = False,
    ) -> bool:
        """Put a failed, stopped or escalated run back in the queue.

        The run continues from its last checkpoint. Calls that completed in the failed
        superstep are not repeated; the call that failed is. Pass
        ``discard_in_flight=True`` to forget the failed superstep's journal entries and
        execute it from scratch (needed after a determinism error). The signals that the
        superstep had received are then there for it to receive again.
        """
        stored = await self.store.get_run(run_id, tenant_id=scope.tenant_id if scope else None)
        if stored.record.status not in _RETRYABLE or not stored.checkpoint.tasks:
            return False
        return await self.store.requeue(
            run_id,
            statuses=_RETRYABLE,
            event=NewEvent(EventType.RUN_RETRIED.value, payload={"discard_in_flight": discard_in_flight}),
            signals=await self._signals_in_flight(stored) if discard_in_flight else None,
        )

    async def _signals_in_flight(self, stored: StoredRun) -> dict[str, int]:
        """How many signals of each name the superstep in flight has received."""
        events = await self.store.load_events(stored.record.run_id, after_seq=stored.checkpoint.seq)
        return Memo.build(events).signals_taken()

    async def prune(
        self,
        older_than: float | dt.timedelta,
        *,
        tenant: str | None = None,
        workflow: str | None = None,
        statuses: Collection[RunStatus | str] | None = None,
        keep_tag: str | None = HOLD_TAG,
        dry_run: bool = False,
        batch_size: int = 500,
    ) -> PruneReport:
        """Delete the runs that ended more than ``older_than`` ago, with their journal.

        ::

            report = await runtime.prune(dt.timedelta(days=180), dry_run=True)

        ``older_than`` is a :class:`~datetime.timedelta` or seconds. Only runs that have
        ended are pruned: every ended status, or those in ``statuses``. ``tenant`` and
        ``workflow`` narrow it. A run tagged ``keep_tag`` (``legal_hold`` unless you name
        another, ``None`` for none) is kept however old it is. With ``dry_run`` nothing is
        deleted and the report counts what would be.

        A run goes with its journal entries and signals, all or nothing, and the run's
        trace and replay go with it. The writes it made and the approvals behind them stay
        in the action plane, which prunes them on its own and usually later. Memory has its
        own retention.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        wanted = (
            [status for status in RunStatus if status.terminal]
            if statuses is None
            else [RunStatus(status) for status in statuses]
        )
        cutoff = self.clock.now() - seconds_of(older_than)
        report = await self.store.prune_runs(
            cutoff=cutoff,
            statuses=wanted,
            tenant_id=tenant,
            workflow=workflow,
            keep_tag=keep_tag,
            dry_run=dry_run,
            batch_size=batch_size,
        )
        if not dry_run:
            log.info(
                "pruned %d runs that ended before %s (%d journal entries, %d signals; %d held)%s%s",
                report.runs,
                dt.datetime.fromtimestamp(cutoff, dt.UTC).isoformat(timespec="seconds"),
                report.journal_entries,
                report.signals,
                report.held,
                f" in tenant {tenant}" if tenant is not None else "",
                f" of workflow {workflow}" if workflow is not None else "",
            )
        return report

    async def migrate_run(
        self,
        run_id: str,
        to_version: str,
        *,
        transform: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        node_map: Mapping[str, str] | None = None,
        scope: Scope | None = None,
    ) -> RunRecord:
        """Move a queued or parked run to another version of its workflow.

        ``transform`` converts the checkpointed state to the new state model and
        ``node_map`` renames pending nodes. Work of the superstep in flight is discarded
        and executed again under the new version, and the signals it had received are there
        for it to receive again.
        """
        stored = await self.store.get_run(run_id, tenant_id=scope.tenant_id if scope else None)
        record = stored.record
        if record.status not in (RunStatus.QUEUED, RunStatus.WAITING):
            raise HoneyguideError(
                f"run {run_id} is {record.status.value}; only queued or waiting runs can be migrated"
            )
        target = self.registry.get(record.workflow, to_version)
        state = dict(stored.checkpoint.state)
        if transform is not None:
            state = dict(transform(state))
        try:
            validated = load_state(target.state_model, state).model_dump(mode="json")
        except Exception as exc:
            raise ValidationFailedError(
                f"state of run {run_id} does not fit {target.state_model.__name__} of version {to_version!r}; "
                f"pass transform=...: {exc}"
            ) from exc
        tasks = []
        for task in stored.checkpoint.tasks:
            node = (node_map or {}).get(task.node, task.node)
            if node not in target.nodes:
                raise GraphError(
                    f"run {run_id} is waiting at node {task.node!r}, which does not exist in version "
                    f"{to_version!r}; pass node_map={{{task.node!r}: <new node>}}"
                )
            visit = task.visit.rsplit(":", 1)[0] + ":" + node
            handoff = task.handoff.model_copy(update={"target": node}) if task.handoff is not None else None
            tasks.append(task.model_copy(update={"node": node, "visit": visit, "handoff": handoff}))
        checkpoint = stored.checkpoint.model_copy(
            update={
                "state": validated,
                "tasks": tasks,
                "taint": {k: v for k, v in stored.checkpoint.taint.items() if k in validated},
            }
        )
        await self.store.replace_checkpoint(
            run_id,
            checkpoint,
            workflow_version=target.version,
            event=NewEvent(
                EventType.RUN_MIGRATED.value,
                payload={
                    "from": record.workflow_version,
                    "to": target.version,
                    "code_hash": target.code_hash,
                },
            ),
            signals=await self._signals_in_flight(stored),
        )
        return await self.get(run_id)

    # -- executing in this process ------------------------------------------------------------

    async def _execute(self, lease: Lease, owner: str) -> RunOutcome:
        """Execute a claimed run while keeping its lease alive.

        Whatever ends the execution early, a cancelled caller or an error of the database,
        the run goes back to the queue, so that it can go on without waiting for the lease
        to expire.
        """
        control = RunControl()
        work = asyncio.create_task(
            self.engine.execute(lease, control=control, worker=owner), name=f"honeyguide-run-{lease.run_id}"
        )
        lost = False

        async def heartbeat() -> None:
            nonlocal lost
            while True:
                await asyncio.sleep(self.settings.heartbeat_seconds)
                try:
                    owned = await self.store.heartbeat(owner, lease_seconds=self.settings.lease_seconds)
                except Exception:
                    log.exception("run %s: heartbeat failed", lease.run_id)
                    continue
                state = owned.get(lease.run_id)
                if state is None or state[0] != lease.token:
                    # Another worker has the run, or it has just ended here.
                    lost = True
                    work.cancel()
                    return
                if state[1]:
                    control.cancel_requested = True

        beat = asyncio.create_task(heartbeat())
        try:
            return await work
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError) and lost and not is_being_cancelled():
                return RunOutcome(lease.run_id, "lost")
            with contextlib.suppress(Exception):
                await asyncio.shield(self.store.release(lease))
            raise
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await beat

    async def drive(self, run_id: str, *, max_rounds: int = 10_000) -> RunRecord:
        """Execute one run in this process until it ends or has to wait.

        The run is left parked if it waits for a signal, an approval or a timer that is
        not due yet; call ``drive`` again once that has happened.
        """
        await self.verify_versions()
        return await self._drive(run_id, new_id("local"), None, max_rounds=max_rounds)

    async def _drive(
        self, run_id: str, owner: str, lease: Lease | None, *, max_rounds: int = 10_000
    ) -> RunRecord:
        """Execute a run until it ends or waits, from the lease that this process has on it, if any."""
        for _ in range(max_rounds):
            if lease is None:
                lease = await self.store.claim_run(run_id, owner, lease_seconds=self.settings.lease_seconds)
            if lease is None:
                break
            outcome = await self._execute(lease, owner)
            lease = None
            if outcome.status == "released":
                break
            # Also when the lease is "lost": the heartbeat says so of a run that has just parked
            # here, which can be due at once. A run that another worker has cannot be claimed.
        return await self.get(run_id)

    async def run(
        self,
        workflow: str,
        input: Mapping[str, Any] | BaseModel | None = None,
        *,
        scope: Scope | None = None,
        **options: Any,
    ) -> RunRecord:
        """Start a run and execute it in this process. Takes the same options as :meth:`start`.

        The run belongs to this process from the start, so that a worker on the same
        database does not take it first.
        """
        if options.get("start_at") is not None:
            record = await self.start(workflow, input, scope=scope, **options)
            return await self.drive(record.run_id)
        owner = new_id("local")
        stored, created = await self._create(workflow, input, scope=scope, owner=owner, **options)
        run_id = stored.record.run_id
        lease = Lease(run_id=run_id, owner=owner, token=stored.lease_token) if created else None
        return await self._drive(run_id, owner, lease)

    async def drain(self, *, limit: int = 10_000) -> int:
        """Execute every run that is currently runnable, one after another. Returns how many executions ran."""
        await self.verify_versions()
        owner = new_id("local")
        executed = 0
        while executed < limit:
            leases = await self.store.claim(
                owner,
                limit=16,
                lease_seconds=self.settings.lease_seconds,
                workflows=self.registry.workflows(),
                replays=list(self.replays),
            )
            if not leases:
                break
            while leases:
                lease = leases.pop(0)
                try:
                    await self._execute(lease, owner)
                except (Exception, asyncio.CancelledError):
                    for unused in leases:
                        with contextlib.suppress(Exception):
                            await asyncio.shield(self.store.release(unused))
                    raise
                executed += 1
        return executed

    def worker(self, **options: Any) -> Any:
        """Build a :class:`~honeyguide.runtime.worker.Worker` for this runtime."""
        from .worker import Worker

        return Worker(self, **options)

    # -- triggers: events and schedules ---------------------------------------------------------

    def on_event(
        self,
        event: str,
        workflow: str,
        *,
        input: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        when: Callable[[Mapping[str, Any]], bool] | None = None,
        version: str | None = None,
    ) -> None:
        """Start ``workflow`` whenever ``event`` is published.

        ``input`` maps the event payload to the workflow input (the payload itself by
        default) and ``when`` filters events.
        """
        self._triggers.setdefault(event, []).append(
            _Trigger(event=event, workflow=workflow, version=version, map_input=input, when=when)
        )

    async def publish(
        self,
        event: str,
        payload: Mapping[str, Any] | None = None,
        *,
        scope: Scope | None = None,
        dedupe_key: str | None = None,
        input_trust: TrustLevel | str = TrustLevel.EXTERNAL,
    ) -> list[RunRecord]:
        """Publish an application event and start the workflows that subscribed to it.

        With ``dedupe_key`` the same event can be published more than once (webhooks are
        often delivered twice) and still starts each workflow only once. Without a scope
        the runs get :meth:`default_scope`.
        """
        scope = scope if scope is not None else self.default_scope()
        body = dict(payload or {})
        started: list[RunRecord] = []
        subscribed: dict[str, int] = {}
        for trigger in self._triggers.get(event, []):
            # A workflow can subscribe to an event more than once, for example with another
            # input. Each of those has a key of its own, whichever of them apply this time.
            number = subscribed[trigger.workflow] = subscribed.get(trigger.workflow, 0) + 1
            if trigger.when is not None and not trigger.when(body):
                continue
            workflow_input = dict(trigger.map_input(body)) if trigger.map_input is not None else body
            subscription = trigger.workflow if number == 1 else f"{trigger.workflow}#{number}"
            key = f"event:{event}:{subscription}:{dedupe_key}" if dedupe_key is not None else None
            started.append(
                await self.start(
                    trigger.workflow,
                    workflow_input,
                    scope=scope,
                    version=trigger.version,
                    idempotency_key=key,
                    tags={"trigger": f"event:{event}"},
                    input_trust=input_trust,
                )
            )
        return started

    async def schedule(
        self,
        schedule_id: str,
        workflow: str,
        *,
        scope: Scope | None = None,
        input: Mapping[str, Any] | None = None,
        every: float | None = None,
        cron: str | None = None,
        version: str | None = None,
        start_at: float | None = None,
        enabled: bool = True,
    ) -> ScheduleRecord:
        """Create or replace a schedule: run ``workflow`` every ``every`` seconds or on a cron expression (UTC).

        The runs get the schedule's scope, which is :meth:`default_scope` when none is given.

        An application can call this each time it starts. A schedule that is there already
        with the same timing keeps its next fire time, unless ``start_at`` names another.
        """
        if (every is None) == (cron is None):
            raise ConfigurationError("a schedule needs exactly one of every= (seconds) or cron=")
        scope = scope if scope is not None else self.default_scope()
        now = self.clock.now()
        first = (
            start_at if start_at is not None else next_fire_time(after=now, cron=cron, interval_seconds=every)
        )
        record = ScheduleRecord(
            schedule_id=schedule_id,
            tenant_id=scope.tenant_id,
            principal=scope.principal,
            workflow=workflow,
            workflow_version=version,
            input=dict(input or {}),
            cron=cron,
            interval_seconds=every,
            next_fire_at=first,
            enabled=enabled,
        )
        return await self.store.upsert_schedule(record, keep_next_fire=start_at is None)

    async def unschedule(self, schedule_id: str) -> None:
        await self.store.delete_schedule(schedule_id)

    async def tick_schedules(self) -> list[RunRecord]:
        """Start a run for every schedule that is due. Workers call this periodically.

        Several workers may call it at the same time: each fire time is taken by exactly
        one of them. A schedule that was due several times while no worker was running
        fires once, not once per missed time. A schedule whose run cannot be started, for
        example because its input no longer fits the workflow, is logged and does not hold
        up the others.
        """
        started: list[RunRecord] = []
        for schedule in await self.store.due_schedules(workflows=self.registry.workflows()):
            if not self.registry.has(schedule.workflow, schedule.workflow_version):
                continue
            try:
                record = await self._fire(schedule)
            except Exception:
                log.exception("schedule %s: could not start its run", schedule.schedule_id)
                continue
            if record is not None:
                started.append(record)
        return started

    async def _fire(self, schedule: ScheduleRecord) -> RunRecord | None:
        """Start the run of a due schedule. ``None`` when another worker took this fire time."""
        upcoming = next_fire_time(
            after=self.clock.now(),
            cron=schedule.cron,
            interval_seconds=schedule.interval_seconds,
            last=schedule.next_fire_at,
        )
        problem: HoneyguideError | None = None
        record: RunRecord | None = None
        try:
            # The run first and the schedule second: a worker that stops in between leaves a
            # schedule that is still due, and the key keeps the next worker from starting a
            # second run for this time.
            record = await self.start(
                schedule.workflow,
                schedule.input,
                scope=Scope(tenant_id=schedule.tenant_id, principal=schedule.principal),
                version=schedule.workflow_version,
                idempotency_key=f"schedule:{schedule.schedule_id}:{schedule.next_fire_at:.3f}",
                tags={"trigger": f"schedule:{schedule.schedule_id}"},
                input_trust=TrustLevel.TENANT_VERIFIED,
            )
        except HoneyguideError as exc:
            problem = exc  # it would fail again: go on to the next fire time
        won = await self.store.advance_schedule(
            schedule.schedule_id, expected_fire_at=schedule.next_fire_at, next_fire_at=upcoming
        )
        if not won:
            return None
        if problem is not None:
            raise problem
        assert record is not None
        await self.store.set_schedule_last_run(schedule.schedule_id, record.run_id)
        return record

    async def set_tenant_limits(
        self,
        tenant_id: str,
        *,
        max_concurrency: int | None = None,
        weight: float = 1.0,
        paused_until: float | None = None,
    ) -> None:
        """Limit how many runs of a tenant execute at once, weight its share, or pause it."""
        await self.store.set_tenant_limits(
            tenant_id, max_concurrency=max_concurrency, weight=weight, paused_until=paused_until
        )
