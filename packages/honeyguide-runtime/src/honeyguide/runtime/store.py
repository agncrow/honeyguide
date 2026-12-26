"""Persistence for runs: the queue, leases, the journal, signals, schedules and limits.

Everything here is plain SQL against :class:`honeyguide.core.db.Database`. Three ideas
carry the design:

* **The run row is the queue.** A run is claimable when it is queued and due, when it is
  waiting and its timer fired or a signal arrived, or when it is running under a lease that
  expired (its worker died). Claiming uses ``FOR UPDATE SKIP LOCKED`` on Postgres.
* **Every write is fenced.** A worker holds a lease (owner + token). Each journal append
  and each state change checks the lease in the same statement, so a worker that lost its
  lease cannot write, even if it has not noticed yet.
* **The journal is append-only**, with a per-run sequence number allocated in the same
  statement that checks the lease.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import math
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.budget import Budget, BudgetUsage
from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database, Row, expand_in
from honeyguide.core.errors import ConfigurationError, LeaseLostError, NotFoundError
from honeyguide.core.handoff import HandoffEnvelope
from honeyguide.core.ids import new_id
from honeyguide.core.journal import EventType, JournalEvent, RunRecord, RunStatus
from honeyguide.core.scope import Principal, Scope

from .retention import PruneReport

__all__ = ["Checkpoint", "Lease", "NewEvent", "RunStore", "ScheduleRecord", "StoredRun", "TaskRecord"]


class TaskRecord(BaseModel):
    """One node visit that is due, as stored in a checkpoint."""

    model_config = ConfigDict(extra="forbid")

    visit: str
    node: str
    source: str | None = None
    handoff: HandoffEnvelope | None = None


class Checkpoint(BaseModel):
    """Where a run stands after its last committed superstep."""

    model_config = ConfigDict(extra="forbid")

    seq: int = 0
    """Journal sequence number of the commit. Later events belong to the superstep in flight."""
    superstep: int = 0
    state: dict[str, Any] = Field(default_factory=dict)
    tasks: list[TaskRecord] = Field(default_factory=list)
    joins: dict[str, list[str]] = Field(default_factory=dict)
    taint: dict[str, Any] = Field(default_factory=dict)
    """Provenance per state field, as dumped :class:`~honeyguide.core.provenance.Provenance`."""
    usage: BudgetUsage = Field(default_factory=BudgetUsage)
    """What the run had spent when this checkpoint was committed."""


@dataclass(frozen=True)
class Lease:
    """Proof that a worker owns a run right now."""

    run_id: str
    owner: str
    token: int
    taken_over: bool = False
    """Whether the run was at work somewhere else, and the lease there had run out."""


@dataclass(frozen=True)
class NewEvent:
    type: str
    visit: str | None = None
    payload: Mapping[str, Any] | None = None
    ts: float | None = None
    """When it happened, for an event written later than that. ``None`` means when it is written."""


class StoredRun(BaseModel):
    """A run row: the public record plus scheduling and lease details."""

    model_config = ConfigDict(extra="forbid")

    record: RunRecord
    checkpoint: Checkpoint
    priority: int = 0
    lease_owner: str | None = None
    lease_token: int = 0
    lease_expires_at: float | None = None
    cancel_requested: bool = False
    signal_pending: bool = False


class ScheduleRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_id: str
    tenant_id: str
    principal: Principal
    workflow: str
    workflow_version: str | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    cron: str | None = None
    interval_seconds: float | None = None
    next_fire_at: float
    enabled: bool = True
    last_run_id: str | None = None


_RUNNABLE = """(
        (r.status = 'queued' AND (r.wake_at IS NULL OR r.wake_at <= :now))
     OR (r.status = 'waiting' AND ((r.wake_at IS NOT NULL AND r.wake_at <= :now) OR r.signal_pending = 1))
     OR (r.status = 'running' AND r.lease_expires_at < :now)
)"""

# Runs waiting in the queue or for a timer or signal that came: _RUNNABLE without the runs
# whose worker died. Finding those means looking at every running run.
_RUNNABLE_NOT_EXPIRED = """(
        (r.status = 'queued' AND (r.wake_at IS NULL OR r.wake_at <= :now))
     OR (r.status = 'waiting' AND ((r.wake_at IS NOT NULL AND r.wake_at <= :now) OR r.signal_pending = 1))
)"""

UNLIMITED_CONCURRENCY = 1_000_000
"""A tenant concurrency this high counts as no limit."""

_RUN_COLUMNS = (
    "run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, "
    "result, error, pins, budget, usage, tags, parent_run_id, idempotency_key, priority, wake_at, waiting_on, "
    "signal_pending, lease_owner, lease_token, lease_expires_at, cancel_requested, attempts, created_at, "
    "started_at, ended_at, updated_at"
)


# One journal append, fenced by the lease. It always returns one row, whose seq is NULL
# when the lease is gone, so that rows can be matched to the appends of a batch.
_APPEND_ONE = """
WITH bump AS (
    UPDATE hg_runs SET next_seq = next_seq + 1, updated_at = :ts
    WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token
    RETURNING next_seq - 1 AS seq
),
written AS (
    INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload)
    SELECT :run_id, seq, :ts, :type::text, :visit::text, :payload::jsonb FROM bump
    RETURNING seq
)
SELECT (SELECT seq FROM written) AS seq
"""

# A superstep commit: the event and the checkpoint in one statement. The checkpoint records
# the sequence number of its own event, which is the run's next_seq before the bump.
_COMMIT_ONE = """
WITH bump AS (
    UPDATE hg_runs
    SET next_seq = next_seq + 1, updated_at = :ts,
        checkpoint = jsonb_set(:checkpoint::jsonb, '{seq}', to_jsonb(next_seq)),
        usage = :usage::jsonb
    WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token
    RETURNING next_seq - 1 AS seq
),
written AS (
    INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload)
    SELECT :run_id, seq, :ts, :type::text, :visit::text, :payload::jsonb FROM bump
    RETURNING seq
)
SELECT (SELECT seq FROM written) AS seq
"""


# A run's last write: its final events, the checkpoint if one is given, the terminal status
# and the release of the lease, in one statement. The checkpoint records the sequence
# number of the last event. ``first`` is NULL when the lease is gone.
_FINISH_ONE = """
WITH bump AS (
    UPDATE hg_runs
    SET next_seq = next_seq + :count, updated_at = :now,
        checkpoint = COALESCE(jsonb_set(:checkpoint::jsonb, '{seq}', to_jsonb(next_seq + :count - 1)), checkpoint),
        status = :status, result = :result::jsonb, error = :error::jsonb, usage = :usage::jsonb,
        ended_at = :now, wake_at = NULL, waiting_on = '[]'::jsonb, lease_owner = NULL, lease_expires_at = NULL
    WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token
    RETURNING next_seq - :count AS first
),
written AS (
    INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload)
    SELECT :run_id, bump.first + e.n - 1, e.ts, e.type, e.visit, e.payload::jsonb
    FROM bump,
         unnest(:times::float8[], :types::text[], :visits::text[], :payloads::text[])
             WITH ORDINALITY AS e(ts, type, visit, payload, n)
    RETURNING seq
)
SELECT (SELECT first FROM bump) AS first, (SELECT count(*) FROM written) AS written
"""


@dataclass(eq=False)
class _Entry:
    """Statements of one run that must commit together, and the future of their rows."""

    key: str
    params: list[dict[str, Any]]
    future: asyncio.Future[list[Row]]


class _Batcher:
    """Sends the writes that wait at the same moment together: one round trip, one commit.

    The first write goes out at once. Writes submitted while a batch is in flight wait for
    it and then go out together, up to ``max_items`` statements at a time, through
    :meth:`Database.fetch_many`, which commits them all or none. So no write waits for more
    than the batch ahead of it, and under load many runs share one round trip and one
    commit. Each write is still fenced by its own lease, and :meth:`submit` returns only
    after the commit.
    """

    def __init__(self, db: Database, sql: str, *, max_items: int = 100) -> None:
        self.db = db
        self.sql = sql
        self.max_items = max_items
        self._waiting: deque[_Entry] = deque()
        self._drainer: asyncio.Task[None] | None = None

    async def submit(self, key: str, params: list[dict[str, Any]]) -> list[Row]:
        """Run the statement once per item of ``params``, in one transaction, and return its rows.

        ``key`` is the run id. The items of one call are never split between batches.
        """
        loop = asyncio.get_running_loop()
        entry = _Entry(key, params, loop.create_future())
        self._waiting.append(entry)
        drainer = self._drainer
        if drainer is None or drainer.done() or drainer.get_loop() is not loop:
            # A fresh context: the drainer must never see a transaction of the task that
            # happened to start it.
            self._drainer = loop.create_task(
                self._drain(), name="honeyguide-write-batcher", context=contextvars.Context()
            )
        try:
            return await entry.future
        except asyncio.CancelledError:
            # Not sent yet: take it back, so that a cancelled write is not made later.
            with contextlib.suppress(ValueError):
                self._waiting.remove(entry)
            raise

    async def _drain(self) -> None:
        try:
            while self._waiting:
                batch = [self._waiting.popleft()]
                size = len(batch[0].params)
                while self._waiting and size + len(self._waiting[0].params) <= self.max_items:
                    entry = self._waiting.popleft()
                    batch.append(entry)
                    size += len(entry.params)
                # Rows are locked in run id order in every batch, so that two transactions
                # that lock several runs cannot deadlock. The sort is stable: the writes of
                # one run keep their order.
                batch.sort(key=lambda entry: entry.key)
                await self._send(batch)
        except BaseException as exc:
            for entry in self._waiting:
                _settle(entry.future, exc)
            self._waiting.clear()
            raise

    async def _send(self, batch: list[_Entry]) -> None:
        live = [entry for entry in batch if not entry.future.done()]
        if not live:
            return
        try:
            rows = await self._fetch_many([params for entry in live for params in entry.params])
        except BaseException as exc:
            if len(live) > 1 and _sqlstate_class(exc) in _ONE_VALUE_REFUSED:
                # The server refused a value and rolled the batch back. Send each write on
                # its own, so that only the write with that value fails.
                for entry in live:
                    await self._send([entry])
                return
            for entry in live:
                _settle(entry.future, exc)
            if not isinstance(exc, Exception):
                raise
            return
        expected = sum(len(entry.params) for entry in live)
        if len(rows) != expected:
            mismatch = RuntimeError(f"a batch of {expected} statements returned {len(rows)} rows")
            for entry in live:
                _settle(entry.future, mismatch)
            return
        offset = 0
        for entry in live:
            count = len(entry.params)
            if not entry.future.done():
                entry.future.set_result(rows[offset : offset + count])
            offset += count

    async def _fetch_many(self, params: list[dict[str, Any]]) -> list[Row]:
        for attempt in range(3):
            try:
                return await self.db.fetch_many(self.sql, params)
            except Exception as exc:
                # A deadlock or a serialization failure rolled the batch back: send it again.
                if attempt == 2 or _sqlstate_class(exc) != "40":
                    raise
        raise AssertionError("unreachable")  # pragma: no cover


# SQLSTATE classes of errors that a single value can cause: data exceptions (22) and
# integrity constraint violations (23).
_ONE_VALUE_REFUSED = frozenset({"22", "23"})


def _sqlstate_class(exc: BaseException) -> str | None:
    sqlstate = getattr(exc, "sqlstate", None)
    return sqlstate[:2] if isinstance(sqlstate, str) else None


def _settle(future: asyncio.Future[list[Row]], exc: BaseException) -> None:
    if future.done():
        return
    if isinstance(exc, asyncio.CancelledError):
        future.cancel()
    else:
        future.set_exception(exc)


class RunStore:
    """SQL access to runs and their journal."""

    def __init__(self, db: Database, clock: Clock | None = None, *, batch_writes: bool = True) -> None:
        self.db = db
        self.clock = clock or SystemClock()
        # On Postgres, journal appends and checkpoint commits of all the runs in this
        # process that are waiting at the same moment go out together (see _Batcher).
        batching = batch_writes and db.dialect == "postgres"
        self._appends = _Batcher(db, _APPEND_ONE) if batching else None
        self._commits = _Batcher(db, _COMMIT_ONE) if batching else None
        self._finishes = _Batcher(db, _FINISH_ONE) if batching else None

    # -- runs ---------------------------------------------------------------------------

    async def create_run(
        self,
        *,
        scope: Scope,
        workflow: str,
        workflow_version: str,
        input: Mapping[str, Any],
        checkpoint: Checkpoint,
        mode: str = "live",
        budget: Budget | None = None,
        tags: Mapping[str, str] | None = None,
        parent_run_id: str | None = None,
        idempotency_key: str | None = None,
        priority: int = 0,
        start_at: float | None = None,
        run_id: str | None = None,
        created_payload: Mapping[str, Any] | None = None,
        claim_for: tuple[str, float] | None = None,
    ) -> tuple[StoredRun, bool]:
        """Create a run. Returns the run and whether it was newly created.

        With an ``idempotency_key``, a second call for the same tenant and key returns the
        existing run instead of creating another. With ``claim_for``, an owner and the
        seconds of its lease, the new run is claimed as it is created, so that no worker
        takes it first.
        """
        if idempotency_key is not None:
            existing = await self._find_by_idempotency_key(scope.tenant_id, idempotency_key)
            if existing is not None:
                return existing, False

        now = self.clock.now()
        run_id = run_id or new_id("run")
        owner, lease_seconds = claim_for if claim_for is not None else (None, 0.0)
        params = {
            "run_id": run_id,
            "tenant_id": scope.tenant_id,
            "principal": to_json(scope.principal),
            "account_id": scope.account_id,
            "workflow": workflow,
            "workflow_version": workflow_version,
            "status": (RunStatus.QUEUED if owner is None else RunStatus.RUNNING).value,
            "mode": mode,
            "input": to_json(dict(input)),
            "checkpoint": to_json(checkpoint.model_copy(update={"seq": 1})),
            "pins": "{}",
            "budget": to_json(budget) if budget is not None else None,
            "usage": to_json(BudgetUsage()),
            "tags": to_json(dict(tags or {})),
            "parent_run_id": parent_run_id,
            "idempotency_key": idempotency_key,
            "priority": priority,
            "wake_at": start_at,
            "waiting_on": "[]",
            "lease_owner": owner,
            "lease_token": 0 if owner is None else 1,
            "lease_expires_at": None if owner is None else now + lease_seconds,
            "attempts": 0 if owner is None else 1,
            "started_at": None if owner is None else now,
            "now": now,
        }
        try:
            async with self.db.transaction():
                await self.db.execute(
                    """
                    INSERT INTO hg_runs (
                        run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode,
                        input, checkpoint, pins, budget, usage, tags, parent_run_id, idempotency_key, priority,
                        wake_at, waiting_on, lease_owner, lease_token, lease_expires_at, attempts, started_at,
                        next_seq, created_at, updated_at
                    ) VALUES (
                        :run_id, :tenant_id, :principal, :account_id, :workflow, :workflow_version, :status, :mode,
                        :input, :checkpoint, :pins, :budget, :usage, :tags, :parent_run_id, :idempotency_key,
                        :priority, :wake_at, :waiting_on, :lease_owner, :lease_token, :lease_expires_at,
                        :attempts, :started_at, 2, :now, :now
                    )
                    """,
                    params,
                )
                await self.db.execute(
                    "INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) "
                    "VALUES (:run_id, 1, :ts, :type, NULL, :payload)",
                    {
                        "run_id": run_id,
                        "ts": now,
                        "type": EventType.RUN_CREATED.value,
                        "payload": to_json(dict(created_payload or {})),
                    },
                )
        except Exception:
            if idempotency_key is not None:
                existing = await self._find_by_idempotency_key(scope.tenant_id, idempotency_key)
                if existing is not None:
                    return existing, False
            raise
        return await self.get_run(run_id), True

    async def _find_by_idempotency_key(self, tenant_id: str, key: str) -> StoredRun | None:
        row = await self.db.fetch_one(
            f"SELECT {_RUN_COLUMNS} FROM hg_runs WHERE tenant_id = :tenant_id AND idempotency_key = :key",  # noqa: S608
            {"tenant_id": tenant_id, "key": key},
        )
        return self._to_run(row) if row else None

    async def get_run(self, run_id: str, *, tenant_id: str | None = None) -> StoredRun:
        """Load a run. With ``tenant_id``, a run of another tenant is reported as not found."""
        row = await self.db.fetch_one(
            f"SELECT {_RUN_COLUMNS} FROM hg_runs WHERE run_id = :run_id",  # noqa: S608
            {"run_id": run_id},
        )
        if row is None or (tenant_id is not None and row["tenant_id"] != tenant_id):
            raise NotFoundError(f"run {run_id!r} not found")
        return self._to_run(row)

    async def list_runs(
        self,
        *,
        tenant_id: str,
        status: RunStatus | str | None = None,
        workflow: str | None = None,
        parent_run_id: str | None = None,
        limit: int = 50,
    ) -> list[StoredRun]:
        clauses = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": tenant_id, "limit": limit}
        if status is not None:
            clauses.append("status = :status")
            params["status"] = str(status.value if isinstance(status, RunStatus) else status)
        if workflow is not None:
            clauses.append("workflow = :workflow")
            params["workflow"] = workflow
        if parent_run_id is not None:
            clauses.append("parent_run_id = :parent_run_id")
            params["parent_run_id"] = parent_run_id
        rows = await self.db.fetch_all(
            f"SELECT {_RUN_COLUMNS} FROM hg_runs WHERE {' AND '.join(clauses)} "  # noqa: S608
            "ORDER BY created_at DESC, run_id DESC LIMIT :limit",
            params,
        )
        return [self._to_run(row) for row in rows]

    @staticmethod
    def _to_run(row: Mapping[str, Any]) -> StoredRun:
        checkpoint = Checkpoint.model_validate(from_json(row["checkpoint"]))
        budget_raw = from_json(row["budget"])
        record = RunRecord(
            run_id=row["run_id"],
            tenant_id=row["tenant_id"],
            principal=Principal.model_validate(from_json(row["principal"])),
            account_id=row["account_id"],
            workflow=row["workflow"],
            workflow_version=row["workflow_version"],
            status=RunStatus(row["status"]),
            mode=row["mode"],
            input=from_json(row["input"]) or {},
            state=checkpoint.state,
            result=from_json(row["result"]),
            error=from_json(row["error"]),
            pins=from_json(row["pins"]) or {},
            budget=Budget.model_validate(budget_raw) if budget_raw is not None else None,
            usage=BudgetUsage.model_validate(from_json(row["usage"]) or {}),
            tags=from_json(row["tags"]) or {},
            parent_run_id=row["parent_run_id"],
            idempotency_key=row["idempotency_key"],
            superstep=checkpoint.superstep,
            attempts=int(row["attempts"]),
            wake_at=row["wake_at"],
            waiting_on=from_json(row["waiting_on"]) or [],
            created_at=float(row["created_at"]),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            updated_at=float(row["updated_at"]),
        )
        return StoredRun(
            record=record,
            checkpoint=checkpoint,
            priority=int(row["priority"]),
            lease_owner=row["lease_owner"],
            lease_token=int(row["lease_token"]),
            lease_expires_at=row["lease_expires_at"],
            cancel_requested=bool(row["cancel_requested"]),
            signal_pending=bool(row["signal_pending"]),
        )

    # -- claiming -------------------------------------------------------------------------

    async def claim(
        self,
        owner: str,
        *,
        limit: int,
        lease_seconds: float,
        workflows: Sequence[str] | None = None,
        default_max_concurrency: int = UNLIMITED_CONCURRENCY,
        include_expired: bool = True,
        replays: Sequence[str] = (),
        at_work: Collection[str] = (),
    ) -> list[Lease]:
        """Claim up to ``limit`` runnable runs, fairly across tenants.

        Candidates are ordered round-robin by tenant (weighted), then by priority, and a
        tenant that is at its concurrency limit or paused is skipped. That keeps one
        tenant's bulk backfill from starving another tenant's interactive request.

        ``include_expired=False`` leaves out the runs whose worker died. A worker that looks
        at the queue often looks for those only now and then, because finding them means
        looking at every running run.

        A run in the mode ``replay`` is claimed only when it is one of ``replays``, the runs
        whose recording this process holds. Anywhere else its calls would be made for real.

        ``at_work`` are the runs the worker is executing. After an outage longer than a lease
        they look like the runs of a dead worker, until the next heartbeat renews them.
        """
        if limit <= 0:
            return []
        now = self.clock.now()
        params: dict[str, Any] = {"now": now, "limit": limit, "default_max": default_max_concurrency}
        workflow_filter = ""
        if workflows is not None:
            clause, extra = expand_in("wf", list(workflows))
            workflow_filter = f"AND r.workflow IN ({clause})"
            params.update(extra)
        replay_filter = "AND r.mode <> 'replay'"
        if replays:
            clause, extra = expand_in("rp", list(replays))
            replay_filter = f"AND (r.mode <> 'replay' OR r.run_id IN ({clause}))"
            params.update(extra)
        own_filter = ""
        if include_expired and at_work:
            clause, extra = expand_in("own", sorted(at_work))
            own_filter = f"AND (r.status <> 'running' OR r.run_id NOT IN ({clause}))"
            params.update(extra)
        params["unlimited"] = UNLIMITED_CONCURRENCY
        runnable = _RUNNABLE if include_expired else _RUNNABLE_NOT_EXPIRED
        # Only the tenants with candidates and a concurrency limit get their running runs
        # counted, once each: without limits a look at the queue reads no running run.
        select = f"""
            WITH cand AS (
                SELECT r.run_id, r.status, r.tenant_id, r.priority, r.created_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY r.tenant_id
                           ORDER BY r.priority DESC, COALESCE(r.wake_at, 0), r.created_at, r.run_id
                       ) AS rn,
                       COALESCE(l.max_concurrency, :default_max) AS cap,
                       CASE WHEN l.weight > 0 THEN l.weight ELSE 1.0 END AS weight
                FROM hg_runs r
                LEFT JOIN hg_tenant_limits l ON l.tenant_id = r.tenant_id
                WHERE {runnable}
                  AND (l.paused_until IS NULL OR l.paused_until <= :now)
                  {workflow_filter}
                  {replay_filter}
                  {own_filter}
            ),
            capped AS (SELECT DISTINCT tenant_id FROM cand WHERE cap < :unlimited),
            running AS (
                SELECT capped.tenant_id,
                       (SELECT COUNT(*) FROM hg_runs x
                        WHERE x.tenant_id = capped.tenant_id AND x.status = 'running'
                          AND x.lease_expires_at >= :now) AS c
                FROM capped
            )
            SELECT cand.run_id, cand.status FROM cand
            LEFT JOIN running ON running.tenant_id = cand.tenant_id
            WHERE cand.rn + COALESCE(running.c, 0) <= cand.cap
            ORDER BY (cand.rn / cand.weight), cand.priority DESC, cand.created_at, cand.run_id
            LIMIT :limit
        """  # noqa: S608
        return await self._claim_selected(owner, select, params, lease_seconds, now)

    async def claim_run(self, run_id: str, owner: str, *, lease_seconds: float) -> Lease | None:
        """Claim one specific run if it is runnable. Used to drive a run in-process."""
        now = self.clock.now()
        select = f"SELECT r.run_id, r.status FROM hg_runs r WHERE r.run_id = :run_id AND {_RUNNABLE}"  # noqa: S608
        leases = await self._claim_selected(owner, select, {"run_id": run_id, "now": now}, lease_seconds, now)
        return leases[0] if leases else None

    async def _claim_selected(
        self, owner: str, select: str, params: dict[str, Any], lease_seconds: float, now: float
    ) -> list[Lease]:
        """Claim the runs that ``select`` names, with the status they have, if they can still be claimed."""
        if self.db.dialect == "postgres":
            # No transaction: under READ COMMITTED each statement sees its own snapshot anyway,
            # and the update checks again that every candidate is runnable and skips the rows
            # another worker is claiming. That saves BEGIN and COMMIT on every look.
            return await self._claim_candidates(owner, select, params, lease_seconds, now)
        async with self.db.transaction():
            return await self._claim_candidates(owner, select, params, lease_seconds, now)

    async def _claim_candidates(
        self, owner: str, select: str, params: dict[str, Any], lease_seconds: float, now: float
    ) -> list[Lease]:
        candidates = await self.db.fetch_all(select, params)
        if not candidates:
            return []
        clause, id_params = expand_in("id", [row["run_id"] for row in candidates])
        claimed = await self.db.fetch_all(
            f"""
            UPDATE hg_runs
            SET status = 'running', lease_owner = :owner, lease_token = lease_token + 1,
                lease_expires_at = :expires, attempts = attempts + 1, signal_pending = 0,
                started_at = COALESCE(started_at, :now), updated_at = :now
            WHERE run_id IN (
                SELECT r.run_id FROM hg_runs r
                WHERE r.run_id IN ({clause}) AND {_RUNNABLE}
                {{SKIP_LOCKED}}
            )
            RETURNING run_id, lease_token
            """,  # noqa: S608
            {"owner": owner, "expires": now + lease_seconds, "now": now, **id_params},
        )
        order = {row["run_id"]: index for index, row in enumerate(candidates)}
        claimed.sort(key=lambda row: order.get(row["run_id"], 0))
        died = {row["run_id"] for row in candidates if row["status"] == RunStatus.RUNNING.value}
        return [
            Lease(
                run_id=row["run_id"],
                owner=owner,
                token=int(row["lease_token"]),
                taken_over=row["run_id"] in died,
            )
            for row in claimed
        ]

    async def heartbeat(
        self, owner: str, *, lease_seconds: float, run_ids: Collection[str] | None = None
    ) -> dict[str, tuple[int, bool]]:
        """Extend the leases this worker holds, or only those on ``run_ids``.

        A worker names the runs it is executing. It can hold a lease that it does not know
        of, because the connection broke before the answer to a claim arrived, or before a
        run was given back. Such a lease has to expire, or no worker ever goes on with the run.

        Returns ``{run_id: (lease_token, cancel_requested)}`` for the runs it still owns. A
        run the worker believes it owns that is missing from the result has been taken over.
        """
        params: dict[str, Any] = {"owner": owner, "expires": self.clock.now() + lease_seconds}
        only = ""
        if run_ids is not None:
            if not run_ids:
                return {}
            clause, extra = expand_in("run", sorted(run_ids))
            only = f"AND run_id IN ({clause})"
            params.update(extra)
        if self.db.dialect == "postgres":
            # Lock the rows in run id order, the order batched writes lock them in (see
            # _Batcher), so that the heartbeat and a batch cannot deadlock.
            rows = await self.db.fetch_all(
                f"""
                WITH mine AS (
                    SELECT run_id FROM hg_runs
                    WHERE lease_owner = :owner AND status = 'running' {only}
                    ORDER BY run_id
                    FOR UPDATE
                )
                UPDATE hg_runs r SET lease_expires_at = :expires
                FROM mine WHERE r.run_id = mine.run_id
                RETURNING r.run_id, r.lease_token, r.cancel_requested
                """,  # noqa: S608
                params,
            )
        else:
            rows = await self.db.fetch_all(
                f"""
                UPDATE hg_runs SET lease_expires_at = :expires
                WHERE lease_owner = :owner AND status = 'running' {only}
                RETURNING run_id, lease_token, cancel_requested
                """,  # noqa: S608
                params,
            )
        return {row["run_id"]: (int(row["lease_token"]), bool(row["cancel_requested"])) for row in rows}

    async def lease_tokens(self, run_ids: Collection[str]) -> dict[str, int]:
        """The number of the newest lease on each run. It goes up when a worker claims the run."""
        if not run_ids:
            return {}
        clause, params = expand_in("run", sorted(run_ids))
        rows = await self.db.fetch_all(
            f"SELECT run_id, lease_token FROM hg_runs WHERE run_id IN ({clause})",  # noqa: S608
            params,
        )
        return {row["run_id"]: int(row["lease_token"]) for row in rows}

    # -- the journal ----------------------------------------------------------------------

    async def append(self, lease: Lease, event: NewEvent) -> JournalEvent:
        """Append one event to the run's journal. Raises :class:`LeaseLostError` if the lease is gone."""
        return (await self.append_many(lease, [event]))[0]

    async def append_many(self, lease: Lease, events: Sequence[NewEvent]) -> list[JournalEvent]:
        """Append events to the run's journal, all or none, in this order."""
        if not events:
            return []
        now = self.clock.now()
        if self.db.dialect == "postgres" and not self.db.in_transaction():
            times = [event.ts if event.ts is not None else now for event in events]
            params: list[dict[str, Any]] = [
                {
                    "run_id": lease.run_id,
                    "owner": lease.owner,
                    "token": lease.token,
                    "ts": ts,
                    "type": event.type,
                    "visit": event.visit,
                    "payload": to_json(dict(event.payload or {})),
                }
                for event, ts in zip(events, times, strict=True)
            ]
            if self._appends is not None:
                rows = await self._appends.submit(lease.run_id, params)
            elif len(params) == 1:
                rows = [{"seq": await self.db.fetch_val(_APPEND_ONE, params[0])}]
            else:
                rows = await self.db.fetch_many(_APPEND_ONE, params)
            # The statements commit together, and the first one locks the run's row: the
            # lease is either held for all of them or for none.
            if any(row["seq"] is None for row in rows):
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            return [
                JournalEvent(
                    run_id=lease.run_id,
                    seq=int(row["seq"]),
                    ts=ts,
                    type=event.type,
                    visit=event.visit,
                    payload=dict(event.payload or {}),
                )
                for event, ts, row in zip(events, times, rows, strict=True)
            ]
        async with self.db.transaction():
            return await self._append_locked(lease, events, now)

    async def _append_locked(self, lease: Lease, events: Sequence[NewEvent], ts: float) -> list[JournalEvent]:
        """Append inside the current transaction, checking the lease.

        ``ts`` is the time of the events that do not carry their own.
        """
        end = await self.db.fetch_val(
            """
            UPDATE hg_runs SET next_seq = next_seq + :count, updated_at = :ts
            WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token
            RETURNING next_seq
            """,
            {
                "count": len(events),
                "ts": ts,
                "run_id": lease.run_id,
                "owner": lease.owner,
                "token": lease.token,
            },
        )
        if end is None:
            raise LeaseLostError(f"lease on run {lease.run_id} was lost")
        first = int(end) - len(events)
        written: list[JournalEvent] = []
        for offset, event in enumerate(events):
            payload = dict(event.payload or {})
            event_ts = event.ts if event.ts is not None else ts
            await self.db.execute(
                "INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) "
                "VALUES (:run_id, :seq, :ts, :type, :visit, :payload)",
                {
                    "run_id": lease.run_id,
                    "seq": first + offset,
                    "ts": event_ts,
                    "type": event.type,
                    "visit": event.visit,
                    "payload": to_json(payload),
                },
            )
            written.append(
                JournalEvent(
                    run_id=lease.run_id,
                    seq=first + offset,
                    ts=event_ts,
                    type=event.type,
                    visit=event.visit,
                    payload=payload,
                )
            )
        return written

    async def load_events(
        self, run_id: str, *, after_seq: int = 0, limit: int | None = None
    ) -> list[JournalEvent]:
        sql = (
            "SELECT run_id, seq, ts, type, visit, payload FROM hg_journal "
            "WHERE run_id = :run_id AND seq > :after ORDER BY seq"
        )
        params: dict[str, Any] = {"run_id": run_id, "after": after_seq}
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = limit
        rows = await self.db.fetch_all(sql, params)
        return [
            JournalEvent(
                run_id=row["run_id"],
                seq=int(row["seq"]),
                ts=float(row["ts"]),
                type=row["type"],
                visit=row["visit"],
                payload=from_json(row["payload"]) or {},
            )
            for row in rows
        ]

    # -- state transitions ----------------------------------------------------------------

    async def commit_checkpoint(self, lease: Lease, checkpoint: Checkpoint, event: NewEvent) -> Checkpoint:
        """Commit a superstep: write the event and the new checkpoint in one transaction."""
        if self.db.dialect == "postgres" and not self.db.in_transaction():
            # One statement instead of a transaction of three: the checkpoint records the
            # sequence number of its own event, which is the run's next_seq before the bump.
            params = {
                "run_id": lease.run_id,
                "owner": lease.owner,
                "token": lease.token,
                "ts": self.clock.now(),
                "checkpoint": to_json(checkpoint),
                "usage": to_json(checkpoint.usage),
                "type": event.type,
                "visit": event.visit,
                "payload": to_json(dict(event.payload or {})),
            }
            if self._commits is not None:
                seq = (await self._commits.submit(lease.run_id, [params]))[0]["seq"]
            else:
                seq = await self.db.fetch_val(_COMMIT_ONE, params)
            if seq is None:
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            return checkpoint.model_copy(update={"seq": int(seq)})
        async with self.db.transaction():
            (written,) = await self._append_locked(lease, [event], self.clock.now())
            committed = checkpoint.model_copy(update={"seq": written.seq})
            await self.db.execute(
                "UPDATE hg_runs SET checkpoint = :checkpoint, usage = :usage WHERE run_id = :run_id",
                {
                    "checkpoint": to_json(committed),
                    "usage": to_json(committed.usage),
                    "run_id": lease.run_id,
                },
            )
        return committed

    async def park(
        self,
        lease: Lease,
        *,
        wake_at: float | None,
        waiting_on: Sequence[str],
        usage: BudgetUsage,
        reason: str,
    ) -> None:
        """Release the worker and wait for a timer or a signal.

        ``usage`` is what the run has spent so far, for display. The committed figure the
        engine resumes from lives in the checkpoint. A run that was asked to stop while it
        was executing goes back to the queue instead, where it is cancelled at once.
        """
        async with self.db.transaction():
            await self._append_locked(
                lease,
                [
                    NewEvent(
                        EventType.RUN_PARKED.value,
                        payload={"wake_at": wake_at, "signals": list(waiting_on), "reason": reason},
                    )
                ],
                self.clock.now(),
            )
            await self.db.execute(
                """
                UPDATE hg_runs
                SET status = CASE WHEN cancel_requested = 1 THEN 'queued' ELSE 'waiting' END,
                    wake_at = CASE WHEN cancel_requested = 1 THEN NULL
                                   ELSE CAST(:wake_at AS DOUBLE PRECISION) END,
                    waiting_on = :waiting_on, usage = :usage, lease_owner = NULL, lease_expires_at = NULL
                WHERE run_id = :run_id
                """,
                {
                    "wake_at": wake_at,
                    "waiting_on": to_json(list(waiting_on)),
                    "usage": to_json(usage),
                    "run_id": lease.run_id,
                },
            )

    async def finish(
        self,
        lease: Lease,
        *,
        status: RunStatus,
        events: Sequence[NewEvent],
        usage: BudgetUsage,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
        checkpoint: Checkpoint | None = None,
    ) -> None:
        """Move the run to a terminal status and release the lease.

        With ``checkpoint``, the final state is stored in the same transaction, so a run
        can never be seen as finished with a stale state or the other way round.
        """
        now = self.clock.now()
        if self.db.dialect == "postgres" and not self.db.in_transaction() and events:
            params = {
                "run_id": lease.run_id,
                "owner": lease.owner,
                "token": lease.token,
                "now": now,
                "count": len(events),
                "checkpoint": to_json(checkpoint) if checkpoint is not None else None,
                "status": status.value,
                "result": to_json(dict(result)) if result is not None else None,
                "error": to_json(dict(error)) if error is not None else None,
                "usage": to_json(usage),
                "times": [event.ts if event.ts is not None else now for event in events],
                "types": [event.type for event in events],
                "visits": [event.visit for event in events],
                "payloads": [to_json(dict(event.payload or {})) for event in events],
            }
            finished: Row | None
            if self._finishes is not None:
                (finished,) = await self._finishes.submit(lease.run_id, [params])
            else:
                finished = await self.db.fetch_one(_FINISH_ONE, params)
            if finished is None or finished["first"] is None:
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            return
        async with self.db.transaction():
            written = await self._append_locked(lease, events, now)
            if checkpoint is not None:
                await self.db.execute(
                    "UPDATE hg_runs SET checkpoint = :checkpoint WHERE run_id = :run_id",
                    {
                        "checkpoint": to_json(checkpoint.model_copy(update={"seq": written[-1].seq})),
                        "run_id": lease.run_id,
                    },
                )
            await self.db.execute(
                """
                UPDATE hg_runs
                SET status = :status, result = :result, error = :error, usage = :usage, ended_at = :now,
                    wake_at = NULL, waiting_on = :empty, lease_owner = NULL, lease_expires_at = NULL
                WHERE run_id = :run_id
                """,
                {
                    "status": status.value,
                    "result": to_json(dict(result)) if result is not None else None,
                    "error": to_json(dict(error)) if error is not None else None,
                    "usage": to_json(usage),
                    "now": now,
                    "empty": "[]",
                    "run_id": lease.run_id,
                },
            )

    async def release(self, lease: Lease, *, delay: float = 0.0) -> None:
        """Give a run back to the queue without finishing it, to be claimed again after ``delay`` seconds.

        At a shutdown, for a version that is not available here, or before a new try of a run
        whose workers keep dying.
        """
        await self.db.execute(
            """
            UPDATE hg_runs
            SET status = 'queued', wake_at = :wake_at, lease_owner = NULL, lease_expires_at = NULL, updated_at = :now
            WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token AND status = 'running'
            """,
            {
                "wake_at": self.clock.now() + delay,
                "now": self.clock.now(),
                "run_id": lease.run_id,
                "owner": lease.owner,
                "token": lease.token,
            },
        )

    async def set_pin(self, lease: Lease, key: str, value: Any) -> Any:
        """Pin a value on the run. The first writer wins; returns the value that is pinned."""
        event = NewEvent(EventType.PIN_SET.value, payload={"key": key, "value": value})
        if self.db.dialect == "postgres" and not self.db.in_transaction():
            # One statement instead of a transaction of four. ``cur`` locks the row and
            # checks the lease; the pin and its event are written only if the key is new.
            ts = self.clock.now()
            row = await self.db.fetch_one(
                """
                WITH cur AS (
                    SELECT pins FROM hg_runs
                    WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token
                    FOR UPDATE
                ),
                bump AS (
                    UPDATE hg_runs
                    SET next_seq = next_seq + 1, updated_at = :ts,
                        pins = hg_runs.pins || jsonb_build_object(:key::text, :value::jsonb)
                    FROM cur
                    WHERE hg_runs.run_id = :run_id AND hg_runs.lease_owner = :owner
                      AND hg_runs.lease_token = :token AND NOT (cur.pins ? :key::text)
                    RETURNING next_seq - 1 AS seq
                ),
                written AS (
                    INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload)
                    SELECT :run_id, seq, :ts, :type::text, :visit::text, :payload::jsonb FROM bump
                    RETURNING seq
                )
                SELECT (SELECT count(*) FROM cur) AS held,
                       (SELECT cur.pins ? :key::text FROM cur) AS had,
                       (SELECT cur.pins -> :key::text FROM cur) AS existing,
                       (SELECT count(*) FROM written) AS added
                """,
                {
                    "run_id": lease.run_id,
                    "owner": lease.owner,
                    "token": lease.token,
                    "ts": ts,
                    "key": key,
                    "value": to_json(value),
                    "type": event.type,
                    "visit": event.visit,
                    "payload": to_json(dict(event.payload or {})),
                },
            )
            if row is None or not row["held"]:
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            if row["had"]:
                return from_json(row["existing"])
            if not row["added"]:
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            return value
        async with self.db.transaction():
            row = await self.db.fetch_one(
                "SELECT pins FROM hg_runs WHERE run_id = :run_id AND lease_owner = :owner AND lease_token = :token",
                {"run_id": lease.run_id, "owner": lease.owner, "token": lease.token},
            )
            if row is None:
                raise LeaseLostError(f"lease on run {lease.run_id} was lost")
            pins = from_json(row["pins"]) or {}
            if key in pins:
                return pins[key]
            pins[key] = value
            await self.db.execute(
                "UPDATE hg_runs SET pins = :pins WHERE run_id = :run_id",
                {"pins": to_json(pins), "run_id": lease.run_id},
            )
            await self._append_locked(lease, [event], self.clock.now())
        return value

    async def request_cancel(self, run_id: str, *, tenant_id: str | None = None) -> bool:
        """Ask for a run to be cancelled. A run that no worker is executing is cancelled at once."""
        run = await self.get_run(run_id, tenant_id=tenant_id)
        if run.record.status.terminal:
            return False
        now = self.clock.now()
        async with self.db.transaction():
            # This locks the row, so the run can neither park nor end before the decision.
            row = await self.db.fetch_one(
                """
                UPDATE hg_runs SET cancel_requested = 1, updated_at = :now
                WHERE run_id = :run_id AND status IN ('queued', 'waiting', 'running')
                RETURNING status, lease_expires_at
                """,
                {"now": now, "run_id": run_id},
            )
            if row is None:
                return False  # it ended in the meantime
            if row["status"] == RunStatus.RUNNING.value and (row["lease_expires_at"] or 0) >= now:
                return True  # its worker sees the request with the next heartbeat
            seq = await self.db.fetch_val(
                """
                UPDATE hg_runs
                SET status = 'cancelled', ended_at = :now, wake_at = NULL, next_seq = next_seq + 1,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE run_id = :run_id
                RETURNING next_seq - 1
                """,
                {"now": now, "run_id": run_id},
            )
            await self.db.execute(
                "INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) "
                "VALUES (:run_id, :seq, :ts, :type, NULL, :payload)",
                {
                    "run_id": run_id,
                    "seq": int(seq),
                    "ts": now,
                    "type": EventType.RUN_CANCELLED.value,
                    "payload": "{}",
                },
            )
        return True

    async def requeue(
        self,
        run_id: str,
        *,
        statuses: Sequence[RunStatus],
        event: NewEvent,
        signals: Mapping[str, int] | None = None,
    ) -> bool:
        """Put a finished run back in the queue (used to retry a failed run after a fix).

        ``signals`` says how many signals of each name to give back (see :meth:`_give_back`).
        """
        now = self.clock.now()
        clause, params = expand_in("st", [status.value for status in statuses])
        async with self.db.transaction():
            seq = await self.db.fetch_val(
                f"""
                UPDATE hg_runs
                SET status = 'queued', wake_at = :now, error = NULL, ended_at = NULL, cancel_requested = 0,
                    next_seq = next_seq + 1, updated_at = :now
                WHERE run_id = :run_id AND status IN ({clause})
                RETURNING next_seq - 1
                """,  # noqa: S608
                {"now": now, "run_id": run_id, **params},
            )
            if seq is None:
                return False
            await self.db.execute(
                "INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) "
                "VALUES (:run_id, :seq, :ts, :type, NULL, :payload)",
                {
                    "run_id": run_id,
                    "seq": int(seq),
                    "ts": now,
                    "type": event.type,
                    "payload": to_json(dict(event.payload or {})),
                },
            )
            await self._give_back(run_id, signals or {})
        return True

    async def _give_back(self, run_id: str, signals: Mapping[str, int]) -> None:
        """Make the last taken signals of each name available again.

        For work that is thrown away and done again: the waits in it took these signals, and
        would otherwise wait for ever for signals that have already come.
        """
        for name, count in signals.items():
            await self.db.execute(
                """
                UPDATE hg_signals SET consumed = 0
                WHERE id IN (
                    SELECT id FROM hg_signals WHERE run_id = :run_id AND name = :name AND consumed = 1
                    ORDER BY id DESC LIMIT :count
                )
                """,
                {"run_id": run_id, "name": name, "count": count},
            )
        if signals:
            await self.db.execute(
                "UPDATE hg_runs SET signal_pending = 1 WHERE run_id = :run_id", {"run_id": run_id}
            )

    async def replace_checkpoint(
        self,
        run_id: str,
        checkpoint: Checkpoint,
        *,
        workflow_version: str,
        event: NewEvent,
        signals: Mapping[str, int] | None = None,
    ) -> None:
        """Rewrite a run's checkpoint and version (explicit migration). The run must not be leased.

        ``signals`` says how many signals of each name to give back (see :meth:`_give_back`).
        """
        now = self.clock.now()
        async with self.db.transaction():
            seq = await self.db.fetch_val(
                """
                UPDATE hg_runs
                SET workflow_version = :version, next_seq = next_seq + 1, updated_at = :now
                WHERE run_id = :run_id AND status IN ('queued', 'waiting')
                RETURNING next_seq - 1
                """,
                {"version": workflow_version, "now": now, "run_id": run_id},
            )
            if seq is None:
                raise NotFoundError(
                    f"run {run_id!r} is not parked or queued, so it cannot be migrated right now"
                )
            committed = checkpoint.model_copy(update={"seq": int(seq)})
            await self.db.execute(
                "UPDATE hg_runs SET checkpoint = :checkpoint WHERE run_id = :run_id",
                {"checkpoint": to_json(committed), "run_id": run_id},
            )
            await self.db.execute(
                "INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) "
                "VALUES (:run_id, :seq, :ts, :type, NULL, :payload)",
                {
                    "run_id": run_id,
                    "seq": int(seq),
                    "ts": now,
                    "type": event.type,
                    "payload": to_json(dict(event.payload or {})),
                },
            )
            await self._give_back(run_id, signals or {})

    # -- signals --------------------------------------------------------------------------

    async def add_signal(
        self, run_id: str, name: str, payload: Any = None, *, dedupe_key: str | None = None
    ) -> bool:
        """Deliver a signal to a run and wake it. Returns False for a duplicate ``dedupe_key``."""
        now = self.clock.now()
        async with self.db.transaction():
            # The unique index decides, so that of two deliveries at the same moment one is stored.
            stored = await self.db.execute(
                "INSERT INTO hg_signals (run_id, name, payload, dedupe_key, consumed, created_at) "
                "VALUES (:run_id, :name, :payload, :dedupe_key, 0, :now) ON CONFLICT DO NOTHING",
                {
                    "run_id": run_id,
                    "name": name,
                    "payload": to_json(payload),
                    "dedupe_key": dedupe_key,
                    "now": now,
                },
            )
            if not stored:
                return False
            await self.db.execute(
                "UPDATE hg_runs SET signal_pending = 1, updated_at = :now WHERE run_id = :run_id",
                {"now": now, "run_id": run_id},
            )
        return True

    async def take_signal(self, run_id: str, name: str) -> tuple[bool, Any]:
        """Consume the oldest unconsumed signal with this name. Returns ``(found, payload)``."""
        # One statement, which skips a signal another branch of the run is taking just now, so
        # that two branches waiting for the same name never both get one signal.
        row = await self.db.fetch_one(
            """
            UPDATE hg_signals SET consumed = 1
            WHERE id = (
                SELECT id FROM hg_signals WHERE run_id = :run_id AND name = :name AND consumed = 0
                ORDER BY id LIMIT 1 {SKIP_LOCKED}
            )
            RETURNING payload
            """,
            {"run_id": run_id, "name": name},
        )
        if row is None:
            return False, None
        return True, from_json(row["payload"])

    # -- tenant limits ------------------------------------------------------------------

    async def set_tenant_limits(
        self,
        tenant_id: str,
        *,
        max_concurrency: int | None = None,
        weight: float = 1.0,
        paused_until: float | None = None,
    ) -> None:
        if not (weight > 0 and math.isfinite(weight)):
            raise ConfigurationError(f"the weight of a tenant must be a number above 0, not {weight!r}")
        if max_concurrency is not None and max_concurrency < 0:
            raise ConfigurationError(f"max_concurrency cannot be negative, not {max_concurrency!r}")
        await self.db.execute(
            """
            INSERT INTO hg_tenant_limits (tenant_id, max_concurrency, weight, paused_until)
            VALUES (:tenant_id, :max_concurrency, :weight, :paused_until)
            ON CONFLICT (tenant_id) DO UPDATE
            SET max_concurrency = excluded.max_concurrency, weight = excluded.weight,
                paused_until = excluded.paused_until
            """,
            {
                "tenant_id": tenant_id,
                "max_concurrency": max_concurrency,
                "weight": float(weight),
                "paused_until": paused_until,
            },
        )

    # -- schedules --------------------------------------------------------------------------

    async def upsert_schedule(
        self, schedule: ScheduleRecord, *, keep_next_fire: bool = False
    ) -> ScheduleRecord:
        """Create or replace a schedule and return it as it is stored.

        With ``keep_next_fire``, a schedule that is replaced by one with the same timing
        keeps its next fire time. Raises when the id is taken by another tenant.
        """
        async with self.db.transaction():
            await self.db.advisory_lock(f"schedule:{schedule.schedule_id}")
            row = await self.db.fetch_one(
                "SELECT * FROM hg_schedules WHERE schedule_id = :id", {"id": schedule.schedule_id}
            )
            if row is not None:
                current = self._to_schedule(row)
                if current.tenant_id != schedule.tenant_id:
                    raise ConfigurationError(
                        f"the schedule id {schedule.schedule_id!r} is taken by another tenant. Tenants share "
                        "the ids of schedules: put the tenant in the id, or delete the other schedule first"
                    )
                timing = (current.cron, current.interval_seconds)
                if (
                    keep_next_fire
                    and current.enabled
                    and timing == (schedule.cron, schedule.interval_seconds)
                ):
                    schedule = schedule.model_copy(update={"next_fire_at": current.next_fire_at})
                schedule = schedule.model_copy(update={"last_run_id": current.last_run_id})
            await self._write_schedule(schedule)
        return schedule

    async def _write_schedule(self, schedule: ScheduleRecord) -> None:
        await self.db.execute(
            """
            INSERT INTO hg_schedules (
                schedule_id, tenant_id, principal, workflow, workflow_version, input, cron, interval_seconds,
                next_fire_at, enabled, last_run_id, created_at
            ) VALUES (
                :schedule_id, :tenant_id, :principal, :workflow, :workflow_version, :input, :cron,
                :interval_seconds, :next_fire_at, :enabled, NULL, :now
            )
            ON CONFLICT (schedule_id) DO UPDATE
            SET tenant_id = excluded.tenant_id, principal = excluded.principal, workflow = excluded.workflow,
                workflow_version = excluded.workflow_version, input = excluded.input, cron = excluded.cron,
                interval_seconds = excluded.interval_seconds, next_fire_at = excluded.next_fire_at,
                enabled = excluded.enabled
            """,
            {
                "schedule_id": schedule.schedule_id,
                "tenant_id": schedule.tenant_id,
                "principal": to_json(schedule.principal),
                "workflow": schedule.workflow,
                "workflow_version": schedule.workflow_version,
                "input": to_json(schedule.input),
                "cron": schedule.cron,
                "interval_seconds": schedule.interval_seconds,
                "next_fire_at": schedule.next_fire_at,
                "enabled": 1 if schedule.enabled else 0,
                "now": self.clock.now(),
            },
        )

    async def due_schedules(
        self, *, limit: int = 100, workflows: Sequence[str] | None = None
    ) -> list[ScheduleRecord]:
        """The schedules that are due, the longest overdue first, of these workflows if given."""
        clause, params = expand_in("wf", list(workflows)) if workflows is not None else ("", {})
        only = f"AND workflow IN ({clause})" if workflows is not None else ""
        rows = await self.db.fetch_all(
            f"SELECT * FROM hg_schedules WHERE enabled = 1 AND next_fire_at <= :now {only} "  # noqa: S608
            "ORDER BY next_fire_at LIMIT :limit",
            {"now": self.clock.now(), "limit": limit, **params},
        )
        return [self._to_schedule(row) for row in rows]

    async def list_schedules(self, *, tenant_id: str | None = None) -> list[ScheduleRecord]:
        if tenant_id is None:
            rows = await self.db.fetch_all("SELECT * FROM hg_schedules ORDER BY schedule_id")
        else:
            rows = await self.db.fetch_all(
                "SELECT * FROM hg_schedules WHERE tenant_id = :tenant_id ORDER BY schedule_id",
                {"tenant_id": tenant_id},
            )
        return [self._to_schedule(row) for row in rows]

    async def advance_schedule(
        self, schedule_id: str, *, expected_fire_at: float, next_fire_at: float
    ) -> bool:
        """Move a schedule to its next fire time. Only one caller wins for each fire time."""
        changed = await self.db.execute(
            "UPDATE hg_schedules SET next_fire_at = :next WHERE schedule_id = :id AND next_fire_at = :expected",
            {"next": next_fire_at, "id": schedule_id, "expected": expected_fire_at},
        )
        return changed == 1

    async def set_schedule_last_run(self, schedule_id: str, run_id: str) -> None:
        await self.db.execute(
            "UPDATE hg_schedules SET last_run_id = :run_id WHERE schedule_id = :id",
            {"run_id": run_id, "id": schedule_id},
        )

    async def delete_schedule(self, schedule_id: str) -> None:
        await self.db.execute("DELETE FROM hg_schedules WHERE schedule_id = :id", {"id": schedule_id})

    @staticmethod
    def _to_schedule(row: Mapping[str, Any]) -> ScheduleRecord:
        return ScheduleRecord(
            schedule_id=row["schedule_id"],
            tenant_id=row["tenant_id"],
            principal=Principal.model_validate(from_json(row["principal"])),
            workflow=row["workflow"],
            workflow_version=row["workflow_version"],
            input=from_json(row["input"]) or {},
            cron=row["cron"],
            interval_seconds=row["interval_seconds"],
            next_fire_at=float(row["next_fire_at"]),
            enabled=bool(row["enabled"]),
            last_run_id=row["last_run_id"],
        )

    # -- retention ----------------------------------------------------------------------

    async def prune_runs(
        self,
        *,
        cutoff: float,
        statuses: Sequence[RunStatus],
        tenant_id: str | None = None,
        workflow: str | None = None,
        keep_tag: str | None = None,
        dry_run: bool = False,
        batch_size: int = 500,
    ) -> PruneReport:
        """Delete runs in ``statuses`` that ended before ``cutoff``, with their journal and signals.

        Runs are deleted ``batch_size`` at a time, each batch in its own transaction, so a
        large prune does not hold locks for long. A run tagged ``keep_tag`` is kept. The
        delete checks the run again, so a run retried since it was selected is kept.
        """
        if any(not status.terminal for status in statuses):
            raise ValueError("only runs that have ended can be pruned")
        status_clause, params = expand_in("status", [status.value for status in statuses])
        clauses = ["ended_at IS NOT NULL", "ended_at < :cutoff", f"status IN ({status_clause})"]
        params["cutoff"] = cutoff
        if tenant_id is not None:
            clauses.append("tenant_id = :tenant_id")
            params["tenant_id"] = tenant_id
        if workflow is not None:
            clauses.append("workflow = :workflow")
            params["workflow"] = workflow
        where = " AND ".join(clauses)
        runs = journal = signals = held = 0
        after = ""
        while True:
            rows = await self.db.fetch_all(
                f"SELECT run_id, tags FROM hg_runs WHERE {where} AND run_id > :after "  # noqa: S608
                "ORDER BY run_id LIMIT :limit",
                {**params, "after": after, "limit": batch_size},
            )
            if not rows:
                break
            after = str(rows[-1]["run_id"])
            chosen: list[str] = []
            for row in rows:
                if keep_tag and keep_tag in (from_json(row["tags"]) or {}):
                    held += 1
                else:
                    chosen.append(str(row["run_id"]))
            if not chosen:
                continue
            chosen_clause, chosen_params = expand_in("run", chosen)
            if dry_run:
                runs += len(chosen)
                journal += int(
                    await self.db.fetch_val(
                        f"SELECT COUNT(*) FROM hg_journal WHERE run_id IN ({chosen_clause})",  # noqa: S608
                        chosen_params,
                    )
                    or 0
                )
                signals += int(
                    await self.db.fetch_val(
                        f"SELECT COUNT(*) FROM hg_signals WHERE run_id IN ({chosen_clause})",  # noqa: S608
                        chosen_params,
                    )
                    or 0
                )
                continue
            async with self.db.transaction():
                if self.db.dialect == "postgres":
                    # The journal's trigger lets a delete through only when the
                    # transaction says it is a retention job.
                    await self.db.execute("SELECT set_config('honeyguide.allow_journal_delete', 'on', true)")
                deleted = await self.db.fetch_all(
                    f"DELETE FROM hg_runs WHERE run_id IN ({chosen_clause}) AND {where} RETURNING run_id",  # noqa: S608
                    {**params, **chosen_params},
                )
                gone = [str(row["run_id"]) for row in deleted]
                if gone:
                    gone_clause, gone_params = expand_in("gone", gone)
                    journal += await self.db.execute(
                        f"DELETE FROM hg_journal WHERE run_id IN ({gone_clause})",  # noqa: S608
                        gone_params,
                    )
                    signals += await self.db.execute(
                        f"DELETE FROM hg_signals WHERE run_id IN ({gone_clause})",  # noqa: S608
                        gone_params,
                    )
                runs += len(gone)
        return PruneReport(
            cutoff=cutoff, dry_run=dry_run, runs=runs, journal_entries=journal, signals=signals, held=held
        )

    # -- graph versions -----------------------------------------------------------------

    async def record_graph_version(
        self, workflow: str, version: str, code_hash: str, description: Mapping[str, Any]
    ) -> str | None:
        """Remember the code hash of a registered graph version.

        Returns the previously recorded hash when it differs: the code changed without a
        version bump, which is unsafe for in-flight runs.
        """
        async with self.db.transaction():
            previous = await self.db.fetch_val(
                "SELECT code_hash FROM hg_graph_versions WHERE workflow = :workflow AND version = :version",
                {"workflow": workflow, "version": version},
            )
            if previous is None:
                await self.db.execute(
                    "INSERT INTO hg_graph_versions (workflow, version, code_hash, description, registered_at) "
                    "VALUES (:workflow, :version, :code_hash, :description, :now) "
                    "ON CONFLICT (workflow, version) DO NOTHING",
                    {
                        "workflow": workflow,
                        "version": version,
                        "code_hash": code_hash,
                        "description": to_json(dict(description)),
                        "now": self.clock.now(),
                    },
                )
                return None
        return str(previous) if previous != code_hash else None

    async def count_unfinished(self, workflow: str, version: str) -> int:
        """How many runs of a workflow version are queued, running or waiting."""
        return int(
            await self.db.fetch_val(
                "SELECT COUNT(*) FROM hg_runs WHERE workflow = :workflow AND workflow_version = :version "
                "AND status IN ('queued', 'running', 'waiting')",
                {"workflow": workflow, "version": version},
            )
            or 0
        )

    async def update_graph_version(self, workflow: str, version: str, code_hash: str) -> None:
        await self.db.execute(
            "UPDATE hg_graph_versions SET code_hash = :code_hash WHERE workflow = :workflow AND version = :version",
            {"code_hash": code_hash, "workflow": workflow, "version": version},
        )
