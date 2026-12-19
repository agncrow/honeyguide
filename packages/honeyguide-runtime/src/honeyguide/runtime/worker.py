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
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from honeyguide.core.ids import new_id

from .context import RunControl
from .engine import RunOutcome
from .store import Lease

if TYPE_CHECKING:
    from .runtime import Runtime

__all__ = ["Worker"]

log = logging.getLogger("honeyguide.runtime.worker")


@dataclass
class _Active:
    lease: Lease
    control: RunControl
    task: asyncio.Task[RunOutcome]


class Worker:
    """Claims runnable runs and executes up to ``concurrency`` of them at a time."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        concurrency: int = 8,
        poll_interval: float = 0.5,
        workflows: Sequence[str] | None = None,
        owner: str | None = None,
        run_schedules: bool = True,
        schedule_interval: float = 1.0,
        default_tenant_concurrency: int = 1_000_000,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self.runtime = runtime
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.workflows = list(workflows) if workflows is not None else None
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}:{new_id('w')[-8:]}"
        self.run_schedules = run_schedules
        self.schedule_interval = schedule_interval
        self.default_tenant_concurrency = default_tenant_concurrency
        self._active: dict[str, _Active] = {}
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
                try:
                    await self._claim_more()
                    if self.run_schedules and loop.time() - last_schedule_tick >= self.schedule_interval:
                        last_schedule_tick = loop.time()
                        await self.runtime.tick_schedules()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("worker %s: polling failed, retrying", self.owner)
                await self._idle()
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat
            await self._shutdown(grace_seconds)

    async def run_once(self) -> int:
        """Claim what is runnable now, execute it, and return the number of executions. For tests."""
        await self.runtime.verify_versions()
        await self._claim_more()
        tasks = [active.task for active in self._active.values()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    async def _claim_more(self) -> None:
        free = self.concurrency - len(self._active)
        if free <= 0:
            return
        settings = self.runtime.settings
        leases = await self.runtime.store.claim(
            self.owner,
            limit=free,
            lease_seconds=settings.lease_seconds,
            workflows=self.workflows if self.workflows is not None else self.runtime.registry.workflows(),
            default_max_concurrency=self.default_tenant_concurrency,
        )
        for lease in leases:
            self._spawn(lease)

    def _spawn(self, lease: Lease) -> None:
        control = RunControl()
        task = asyncio.create_task(self._execute(lease, control), name=f"honeyguide-run-{lease.run_id}")
        self._active[lease.run_id] = _Active(lease=lease, control=control, task=task)
        run_id = lease.run_id

        def forget(_task: asyncio.Task[RunOutcome]) -> None:
            self._active.pop(run_id, None)

        task.add_done_callback(forget)

    async def _execute(self, lease: Lease, control: RunControl) -> RunOutcome:
        try:
            outcome = await self.runtime.engine.execute(lease, control=control, worker=self.owner)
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

    async def _idle(self) -> None:
        """Wait for the poll interval, a free slot, or the stop request, whichever comes first."""
        stop = asyncio.create_task(self._stop.wait())
        waiters: set[asyncio.Task[Any]] = {stop}
        if len(self._active) >= self.concurrency:
            waiters.update(active.task for active in self._active.values())
        try:
            await asyncio.wait(waiters, timeout=self.poll_interval, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.runtime.settings.heartbeat_seconds)
            await self._heartbeat()

    async def _heartbeat(self) -> None:
        """Renew the leases of this worker and stop the runs whose lease another worker took."""
        # The answer can only speak for the runs that were active before the statement was
        # sent. A run claimed while the statement was in flight can be missing from it even
        # though this worker owns it. The next heartbeat looks at that run.
        held = {run_id: active.lease.token for run_id, active in self._active.items()}
        try:
            owned = await self.runtime.store.heartbeat(
                self.owner, lease_seconds=self.runtime.settings.lease_seconds
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("worker %s: heartbeat failed", self.owner)
            return
        for run_id, token in held.items():
            active = self._active.get(run_id)
            if active is None or active.lease.token != token:
                continue  # it ended, or was claimed again, while the statement was in flight
            state = owned.get(run_id)
            if state is None or state[0] != token:
                log.warning("worker %s: lost the lease on run %s", self.owner, run_id)
                active.task.cancel()
            elif state[1]:
                active.control.cancel_requested = True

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
