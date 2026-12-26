"""Workers: processes that claim runs from the queue and execute them.

Any number of workers can run against one database. A worker holds a lease on each run it
executes and renews it with a heartbeat. If the worker dies, the lease expires and another
worker claims the run and resumes it from the journal.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from honeyguide.core.ids import new_id

from .context import RunControl
from .engine import RunOutcome, Suspects
from .store import Lease

if TYPE_CHECKING:
    from .runtime import Runtime

__all__ = ["Worker"]

log = logging.getLogger("honeyguide.runtime.worker")


def expired_check_interval(lease_seconds: float) -> float:
    """Seconds between two looks of a polling worker for the runs of dead workers.

    A sixth of a lease, at least one second: 5 seconds for the default lease of 30. Such a
    look reads every running run, so it costs far more than the other looks at the queue,
    and a run whose worker died has waited a whole lease by then anyway.
    """
    return max(1.0, lease_seconds / 6)


@dataclass
class _Active:
    lease: Lease
    control: RunControl
    task: asyncio.Task[RunOutcome]
    let_go: bool = False
    """The last heartbeat found that the run is no longer leased, though no other worker has it."""


class Worker:
    """Claims runnable runs and executes up to ``concurrency`` of them at a time.

    The worker looks at the queue every ``poll_interval`` seconds and takes up to
    ``claim_batch`` runs at a time, so that runs that become runnable together spread over
    the workers. A look at an empty queue reads only the queue index.
    """

    def __init__(
        self,
        runtime: Runtime,
        *,
        concurrency: int = 8,
        poll_interval: float = 0.05,
        claim_batch: int = 8,
        workflows: Sequence[str] | None = None,
        owner: str | None = None,
        run_schedules: bool = True,
        schedule_interval: float = 1.0,
        default_tenant_concurrency: int = 1_000_000,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if claim_batch < 1:
            raise ValueError("claim_batch must be at least 1")
        self.runtime = runtime
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.claim_batch = claim_batch
        self.workflows = list(workflows) if workflows is not None else None
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}:{new_id('w')[-8:]}"
        self.run_schedules = run_schedules
        self.schedule_interval = schedule_interval
        self.default_tenant_concurrency = default_tenant_concurrency
        self._expired_due = float("-inf")
        self._more_expired = False
        self._active: dict[str, _Active] = {}
        self._suspects = Suspects()
        self._stop = asyncio.Event()
        self.executed = 0
        """Number of run executions this worker has finished."""

    # -- control ------------------------------------------------------------------------------

    def request_stop(self) -> None:
        """Stop claiming new runs. :meth:`run` returns once active runs have been handed back."""
        self._stop.set()

    @property
    def active_runs(self) -> list[str]:
        return sorted(self._active)

    # -- main loop ----------------------------------------------------------------------------

    async def run(self, *, grace_seconds: float = 20.0) -> None:
        """Run until :meth:`request_stop` is called.

        On shutdown the worker waits up to ``grace_seconds`` for active runs, then cancels
        what is left and returns those runs to the queue. They resume from their journal
        on whichever worker claims them next.
        """
        await self.runtime.verify_versions()
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        last_schedule_tick = 0.0
        loop = asyncio.get_running_loop()
        try:
            while not self._stop.is_set():
                claimed = 0
                try:
                    claimed = await self._claim_more(self.claim_batch)
                    if self.run_schedules and loop.time() - last_schedule_tick >= self.schedule_interval:
                        last_schedule_tick = loop.time()
                        await self.runtime.tick_schedules()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("worker %s: polling failed, retrying", self.owner)
                await self._idle(more_waiting=claimed >= self.claim_batch)
        finally:
            # The heartbeat goes on until the last run is handed back. Without it a lease
            # shorter than the grace period ran out while its run was still at work here.
            try:
                await self._shutdown(grace_seconds)
            finally:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await heartbeat

    async def run_once(self) -> int:
        """Claim what is runnable now, execute it, and return the number of executions. For tests."""
        await self.runtime.verify_versions()
        await self._claim_more()
        tasks = [active.task for active in self._active.values()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    async def _claim_more(self, batch: int | None = None) -> int:
        """Claim up to ``batch`` runs (all the free slots without one) and start them."""
        free = self.concurrency - len(self._active)
        if free <= 0:
            return 0
        settings = self.runtime.settings
        # Runs whose worker died are looked for now and then (expired_check_interval), at
        # moments that vary so that workers do not look together. A full batch from such a
        # look may have left more of them, so the next look includes them too: the runs of
        # a dead worker are taken over batch after batch, not one batch per interval.
        now = asyncio.get_running_loop().time()
        include_expired = batch is None or self._more_expired or now >= self._expired_due
        if include_expired:
            interval = expired_check_interval(settings.lease_seconds)
            self._expired_due = now + interval * random.uniform(0.75, 1.25)
        limit = free if batch is None else min(free, batch)
        leases = await self.runtime.store.claim(
            self.owner,
            limit=limit,
            include_expired=include_expired,
            lease_seconds=settings.lease_seconds,
            workflows=self.workflows if self.workflows is not None else self.runtime.registry.workflows(),
            default_max_concurrency=self.default_tenant_concurrency,
            replays=list(self.runtime.replays),
            at_work=list(self._active),
        )
        self._more_expired = include_expired and len(leases) >= limit
        for lease in leases:
            self._spawn(lease)
        return len(leases)

    def _spawn(self, lease: Lease) -> None:
        control = RunControl()
        task = asyncio.create_task(self._execute(lease, control), name=f"honeyguide-run-{lease.run_id}")
        run_id = lease.run_id
        entry = self._active[run_id] = _Active(lease=lease, control=control, task=task)

        def forget(_task: asyncio.Task[RunOutcome]) -> None:
            # A run that parked and was due at once may have been claimed here again by now.
            if self._active.get(run_id) is entry:
                del self._active[run_id]

        task.add_done_callback(forget)

    async def _execute(self, lease: Lease, control: RunControl) -> RunOutcome:
        try:
            outcome = await self.runtime.engine.execute(
                lease, control=control, worker=self.owner, suspects=self._suspects
            )
        except asyncio.CancelledError:
            # The heartbeat stops a run whose lease is gone, and shutdown stops the runs that
            # are still active. Hand the run back in case this worker still holds it, so it
            # never stays leased to a worker that no longer executes it. The release is
            # fenced by the lease: it changes nothing when another worker owns the run.
            with contextlib.suppress(Exception):
                await asyncio.shield(self.runtime.store.release(lease))
            raise
        except Exception:
            # An engine or infrastructure error (for example the database went away). Hand
            # the run back with a delay so it is retried instead of waiting for the lease.
            log.exception("worker %s: run %s failed unexpectedly, releasing it", self.owner, lease.run_id)
            with contextlib.suppress(Exception):
                await self.runtime.store.release(lease, delay=5.0)
            outcome = RunOutcome(lease.run_id, "released", "unexpected error")
        self.executed += 1
        return outcome

    async def _idle(self, *, more_waiting: bool = False) -> None:
        """Wait for the poll interval, a free slot, or the stop request, whichever comes first.

        The wait varies by half the interval either way, so that workers started together do
        not look at the queue at the same moments. After a full batch more runs are probably
        waiting: the worker looks again after a quarter of the interval, which leaves other
        workers a moment to take some. Runs that become runnable together thus spread over
        the workers instead of all starting, and then moving in step, in one of them.
        """
        if more_waiting:
            timeout = self.poll_interval / 4
        else:
            timeout = self.poll_interval * random.uniform(0.5, 1.5)
        stop = asyncio.create_task(self._stop.wait())
        waiters: set[asyncio.Task[Any]] = {stop}
        if len(self._active) >= self.concurrency:
            waiters.update(active.task for active in self._active.values())
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.runtime.settings.heartbeat_seconds)
            await self._heartbeat()

    async def _heartbeat(self) -> None:
        """Renew the leases of the runs at work here and stop those whose lease another worker took."""
        # The answer can only speak for the runs that were active before the statement was
        # sent. A run claimed while the statement was in flight can be missing from it even
        # though this worker owns it. The next heartbeat looks at that run.
        held = dict(self._active)
        store = self.runtime.store
        try:
            owned = await store.heartbeat(
                self.owner, lease_seconds=self.runtime.settings.lease_seconds, run_ids=held
            )
            missing = [
                run_id
                for run_id, active in held.items()
                if self._executes(active) and owned.get(run_id, (None,))[0] != active.lease.token
            ]
            newest = await store.lease_tokens(missing)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("worker %s: heartbeat failed", self.owner)
            return
        for run_id, active in held.items():
            if not self._executes(active):
                continue  # it ended, or was claimed again, while the statements were in flight
            if run_id not in missing:
                active.let_go = False
                if owned[run_id][1]:
                    active.control.cancel_requested = True
            elif newest.get(run_id) == active.lease.token and not active.let_go:
                # Nobody has claimed it since, so it has most likely just ended or parked here,
                # and its task is about to say so. If it is still at work the next time, someone
                # cancelled it while its lease had run out.
                active.let_go = True
            else:
                log.warning("worker %s: lost the lease on run %s", self.owner, run_id)
                active.task.cancel()

    def _executes(self, active: _Active) -> bool:
        return self._active.get(active.lease.run_id) is active and not active.task.done()

    async def _shutdown(self, grace_seconds: float) -> None:
        active = list(self._active.values())
        if not active:
            return
        tasks = [item.task for item in active]
        _done, pending = await asyncio.wait(tasks, timeout=grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for item in active:
            if item.task in pending:
                with contextlib.suppress(Exception):
                    await self.runtime.store.release(item.lease)
