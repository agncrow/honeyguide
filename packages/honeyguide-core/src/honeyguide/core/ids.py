"""Identifier helpers.

Two kinds of identifier are used throughout Honeyguide:

* **Random, time-sortable ids** for things that are created once (runs, approvals).
  They follow the UUIDv7 layout, so ids created later sort after ids created earlier.
* **Stable ids** derived from content. The id of a write-back action is a hash of the
  run, the node visit and the call position, so a retried step produces the *same*
  action id and the ledger can refuse to apply it twice.
"""

from __future__ import annotations

import hashlib
import os
import time

__all__ = ["new_id", "short_hash", "stable_id"]


def _uuid7_hex(now_ms: int | None = None) -> str:
    """Return 32 hex characters laid out like a UUIDv7 (48-bit ms timestamp, then random)."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76  # version
    value |= ((rand >> 68) & 0xFFF) << 64
    value |= 0b10 << 62  # variant
    value |= rand & ((1 << 62) - 1)
    return f"{value:032x}"


def new_id(prefix: str) -> str:
    """Create a new time-sortable identifier such as ``run_0192f0c8a1b27cc3...``."""
    return f"{prefix}_{_uuid7_hex()}"


def stable_id(prefix: str, *parts: str) -> str:
    """Derive a deterministic identifier from ``parts``.

    The same parts always give the same id, on any worker and in any process.
    """
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:32]}"


def short_hash(text: str, length: int = 12) -> str:
    """Return the first ``length`` hex characters of the SHA-256 of ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]
