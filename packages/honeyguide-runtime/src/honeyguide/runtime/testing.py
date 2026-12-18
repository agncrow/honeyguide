"""Test helpers for durable workflows.

* :func:`crash_at` makes a named crash point raise :class:`SimulatedCrash` inside the
  running test, which stands in for the worker process dying at that exact point.
* :func:`resume_after_crash` lets the dead worker's lease expire and drives the run again,
  the way another worker would take it over.
* ``runtime``: a pytest fixture with a migrated :class:`~honeyguide.runtime.Runtime` on a
  fake clock. It runs each test on SQLite and, when configured, on Postgres.

This module is a pytest plugin. Enable it together with the core plugin::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.runtime.testing"]
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

from honeyguide.core import crashpoints
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.journal import RunRecord

from .context import RuntimeSettings
from .runtime import Runtime

__all__ = ["SimulatedCrash", "crash_at", "resume_after_crash"]


class SimulatedCrash(BaseException):
    """Raised at an armed crash point. Derives from ``BaseException`` so nothing handles it by accident."""


def crash_at(name: str, on_hit: int = 1) -> None:
    """Make the crash point ``name`` raise :class:`SimulatedCrash` the ``on_hit``-th time it is reached."""

    def boom(point: str) -> None:
        raise SimulatedCrash(point)

    crashpoints.arm(name, on_hit=on_hit, action=boom)


async def resume_after_crash(runtime: Runtime, run_id: str, **options: Any) -> RunRecord:
    """Expire the lease of the worker that "died" and execute the run again in this process."""
    clock = runtime.clock
    if isinstance(clock, FakeClock):
        clock.advance(runtime.settings.lease_seconds + 1)
    crashpoints.disarm()
    return await runtime.drive(run_id, **options)


try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

if pytest is not None:

    @pytest.fixture(autouse=True)
    def _disarm_crashpoints() -> Iterator[None]:
        yield
        crashpoints.disarm()

    @pytest.fixture
    async def runtime(db: Database, fake_clock: FakeClock) -> AsyncIterator[Runtime]:
        """A migrated runtime on the test database, with a fake clock."""
        rt = Runtime(db, clock=fake_clock, settings=RuntimeSettings(on_code_change="allow"))
        await rt.migrate()
        yield rt
