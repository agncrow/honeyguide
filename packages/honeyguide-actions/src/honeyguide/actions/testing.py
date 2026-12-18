"""Test helpers for governed write-back.

* ``crm``: a pytest fixture with a migrated :class:`~honeyguide.actions.SimulatedCrm` on the
  test database and the fake clock. Seed it, break it with ``crm.inject(...)`` and count
  what was written with ``crm.writes(...)``.
* :func:`approver`: a scope for a person who may approve.

This module is a pytest plugin. Enable it together with the core plugin::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.actions.testing"]
"""

from __future__ import annotations

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.scope import Principal, Scope

from .simcrm import SimulatedCrm

__all__ = ["approver"]


def approver(tenant_id: str = "tenant-a", user: str = "dana", *roles: str) -> Scope:
    """A scope for a person with the given roles (``approver`` when none are named)."""
    return Scope(tenant_id=tenant_id, principal=Principal(id=user, roles=roles or ("approver",)))


try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

if pytest is not None:

    @pytest.fixture
    async def crm(db: Database, fake_clock: FakeClock) -> SimulatedCrm:
        """A migrated, empty simulated CRM named ``crm`` on the test database."""
        simulated = SimulatedCrm(db, clock=fake_clock)
        await simulated.migrate()
        return simulated
