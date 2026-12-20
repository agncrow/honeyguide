"""Retention: deleting runs that ended long enough ago, with their journal.

The journal is append-only: no statement may change an entry, and on Postgres a trigger
refuses deletes too. A prune is the one exception. It deletes whole runs, never single
entries, and only runs that have ended, so a run is either kept complete or gone.
See :meth:`Runtime.prune <honeyguide.runtime.Runtime.prune>`.
"""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict

from honeyguide.core.journal import HOLD_TAG

__all__ = ["HOLD_TAG", "PruneReport", "seconds_of"]


class PruneReport(BaseModel):
    """What a prune deleted, or with ``dry_run`` what it would delete."""

    model_config = ConfigDict(frozen=True)

    cutoff: float
    """Runs that ended before this moment (seconds since the epoch) were pruned."""
    dry_run: bool = False
    """Whether nothing was deleted and the counts say what would be."""
    runs: int = 0
    """Runs deleted."""
    journal_entries: int = 0
    """Journal entries deleted with them."""
    signals: int = 0
    """Signals sent to them that were deleted with them."""
    held: int = 0
    """Runs old enough to prune that were kept because they carry the hold tag."""


def seconds_of(older_than: float | dt.timedelta) -> float:
    """``older_than`` in seconds. It cannot be negative."""
    seconds = older_than.total_seconds() if isinstance(older_than, dt.timedelta) else float(older_than)
    if seconds < 0:
        raise ValueError("older_than cannot be negative")
    return seconds
