"""Crash points: named places where a test can kill the process.

Honeyguide's durability claims are tested by actually killing workers. Production code
calls :func:`crashpoint` at the boundaries that matter (after a write reached the target
but before it was recorded, between a call and its journal entry, and so on). The call
does nothing unless the ``HONEYGUIDE_CRASHPOINT`` environment variable names that point,
in which case the process exits immediately without running any cleanup, exactly like a
``kill -9``.

``HONEYGUIDE_CRASHPOINT=actions.after_write`` crashes at the first hit.
``HONEYGUIDE_CRASHPOINT=actions.after_write:3`` crashes at the third hit.
"""

from __future__ import annotations

import os
from collections.abc import Callable

__all__ = ["CRASH_EXIT_CODE", "arm", "crashpoint", "disarm", "known_crashpoints"]

CRASH_EXIT_CODE = 137

_hits: dict[str, int] = {}
_armed: dict[str, tuple[int, Callable[[str], None] | None]] = {}
_known: set[str] = set()
_env_loaded = False


def _load_env() -> None:
    global _env_loaded
    _env_loaded = True
    spec = os.environ.get("HONEYGUIDE_CRASHPOINT", "").strip()
    if not spec:
        return
    for part in spec.split(","):
        name, _, count = part.strip().partition(":")
        if name:
            _armed[name] = (int(count) if count else 1, None)


def arm(name: str, *, on_hit: int = 1, action: Callable[[str], None] | None = None) -> None:
    """Arm a crash point from code. ``action`` replaces the hard exit (used by in-process tests)."""
    _armed[name] = (on_hit, action)
    _hits.pop(name, None)


def disarm(name: str | None = None) -> None:
    if name is None:
        _armed.clear()
        _hits.clear()
    else:
        _armed.pop(name, None)
        _hits.pop(name, None)


def known_crashpoints() -> frozenset[str]:
    """Names of the crash points that have been reached in this process."""
    return frozenset(_known)


def crashpoint(name: str) -> None:
    """Die here if this crash point is armed. A no-op otherwise."""
    if not _env_loaded:
        _load_env()
    _known.add(name)
    if not _armed:
        return
    target = _armed.get(name)
    if target is None:
        return
    _hits[name] = _hits.get(name, 0) + 1
    on_hit, action = target
    if _hits[name] != on_hit:
        return
    if action is not None:
        action(name)
        return
    os._exit(CRASH_EXIT_CODE)
