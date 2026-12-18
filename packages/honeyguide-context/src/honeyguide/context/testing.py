"""Test helpers for memory.

* ``memory``: a pytest fixture with a migrated :class:`~honeyguide.context.Memory` on the
  test database and the fake clock, using the dependency-free hashing embedder.
* :func:`memory_admin`: a scope for a person who may review, revert and erase.

This module is a pytest plugin. Enable it together with the core plugin::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.context.testing"]
"""

from __future__ import annotations

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.scope import Principal, Scope

from .memory import Memory

__all__ = ["memory_admin"]


def memory_admin(tenant_id: str = "tenant-a", user: str = "morgan") -> Scope:
    """A scope for a person with the ``memory_admin`` role."""
    return Scope(tenant_id=tenant_id, principal=Principal(id=user, roles=("memory_admin",)))


try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

if pytest is not None:

    @pytest.fixture
    async def memory(db: Database, fake_clock: FakeClock) -> Memory:
        """A migrated, empty memory on the test database."""
        store = Memory(db, clock=fake_clock)
        await store.migrate()
        return store
