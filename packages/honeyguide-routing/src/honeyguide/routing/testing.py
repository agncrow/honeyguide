"""Test helpers for routing.

* :func:`mock_router`: a router over a :class:`MockProvider`, built from a few model
  entries. Use it wherever a test needs routing behaviour without a network.
* ``routing_db``: a pytest fixture with the test database migrated for the spend ledger
  and the quality store.

This module is a pytest plugin. Enable it together with the core plugin::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.routing.testing"]
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from honeyguide.core.clock import Clock, FakeClock
from honeyguide.core.controls import CORE_MIGRATIONS
from honeyguide.core.db import Database, migrate

from .catalog import ModelCatalog, ModelSpec
from .providers.mock import MockProvider
from .router import Router
from .schema import ROUTING_MIGRATIONS

__all__ = ["mock_router"]


def mock_router(
    models: Iterable[ModelSpec | Mapping[str, Any] | str],
    *,
    clock: Clock | None = None,
    **router_settings: Any,
) -> tuple[Router, MockProvider]:
    """A router whose models are all served by one scripted provider.

    ::

        router, provider = mock_router(["small", {"id": "large", "tier": 2}])
        provider.fail("small", TransientError("down"))

    A model may be given as its id, as a table of :class:`ModelSpec` fields or as a
    :class:`ModelSpec`. The provider is named ``mock`` and entries that name no provider
    use it. Further keyword arguments go to :class:`Router`.
    """
    clock = clock or FakeClock()
    provider = MockProvider("mock", clock=clock)
    specs: list[ModelSpec] = []
    for model in models:
        if isinstance(model, ModelSpec):
            specs.append(model)
        elif isinstance(model, str):
            specs.append(ModelSpec(id=model, provider="mock"))
        else:
            specs.append(ModelSpec.model_validate({"provider": "mock", **model}))
    return Router(ModelCatalog(specs), [provider], clock=clock, **router_settings), provider


try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

if pytest is not None:

    @pytest.fixture
    async def routing_db(db: Database) -> Database:
        """The test database with the routing and quality tables."""
        await migrate(db, CORE_MIGRATIONS, ROUTING_MIGRATIONS)
        return db
