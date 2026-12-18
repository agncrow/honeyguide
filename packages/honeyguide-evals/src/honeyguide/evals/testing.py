"""Evals inside a test suite.

* :func:`assert_gate` fails a test when an eval result does not pass the gate, and says
  why. Use it to run a suite from pytest.
* ``review_queue``: a pytest fixture with a :class:`~honeyguide.evals.DbReviewQueue` on
  the test database, migrated and on the fake clock.

This module is a pytest plugin. Enable it together with the core plugin::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.evals.testing"]
"""

from __future__ import annotations

from pathlib import Path

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, migrate

from .baseline import Baseline, GatePolicy, GateResult, gate
from .review import EVALS_MIGRATIONS, DbReviewQueue
from .runner import SuiteResult

__all__ = ["assert_gate"]


def assert_gate(
    result: SuiteResult,
    baseline: Baseline | str | Path | None = None,
    policy: GatePolicy | None = None,
) -> GateResult:
    """Fail the test when the result does not pass the gate.

    ::

        async def test_the_desk_has_not_got_worse():
            result = await run_suite(suite, target, runs=10)
            assert_gate(result, "evals/desk.baseline.json")

    ``baseline`` is a baseline or the name of its file. Without one only the absolute
    rules of the policy apply, and without a minimum pass rate either, every attempt has
    to pass. The failure message lists the reasons and the table of the cases. Returns
    the gate's decision when it passed.
    """
    if isinstance(baseline, str | Path):
        baseline = Baseline.load(baseline)
    decision = gate(result, baseline, policy)
    if not decision.passed:
        reasons = "\n".join(f"  - {reason}" for reason in decision.reasons)
        raise AssertionError(f"the eval gate refused {result.suite}:\n{reasons}\n\n{result.summary()}")
    return decision


try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

if pytest is not None:

    @pytest.fixture
    async def review_queue(db: Database, fake_clock: FakeClock) -> DbReviewQueue:
        """A review queue on the test database, with its table created."""
        await migrate(db, EVALS_MIGRATIONS)
        return DbReviewQueue(db, fake_clock)
