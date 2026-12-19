"""Canonical JSON and content hashing.

The journal stores a hash of every call's input. On resume or replay the hash is
recomputed from the re-executed code and compared, which is how Honeyguide notices that
workflow code changed underneath a running workflow. For that comparison to be
meaningful the encoding must be canonical: the same value always produces the same bytes.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as _dt
import decimal
import enum
import hashlib
import json
import math
import uuid
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

__all__ = ["canonical_json", "content_hash", "from_json", "key_sorted", "to_json", "to_jsonable"]


def to_jsonable(value: Any) -> Any:
    """Convert ``value`` into plain JSON types (dict, list, str, int, float, bool, None).

    Supports pydantic models, dataclasses, enums, sets, tuples, bytes, datetimes,
    decimals and UUIDs. Sets are sorted so the output is deterministic.
    """
    # The common cases first, by exact type: this runs for every value of every journal
    # event. Subclasses, such as enums based on str or int, take the general path below.
    cls = type(value)
    if cls is str or cls is int or cls is bool or value is None:
        return value
    if cls is dict:
        return {key if type(key) is str else str(key): to_jsonable(item) for key, item in value.items()}
    if cls is list:
        return [to_jsonable(item) for item in value]
    if isinstance(value, enum.Enum):
        return to_jsonable(value.value)
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return value
    if isinstance(value, BaseModel):
        # Python mode keeps sets as sets, so they are sorted below and the result is deterministic.
        return to_jsonable(value.model_dump())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_jsonable(v) for v in value]
    if isinstance(value, set | frozenset):
        items = [to_jsonable(v) for v in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    if isinstance(value, bytes | bytearray | memoryview):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, _dt.datetime | _dt.date | _dt.time):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    raise TypeError(f"value of type {type(value).__name__} is not JSON serializable")


def to_json(value: Any) -> str:
    """Serialize ``value`` to compact JSON (not key-sorted). Used for storage."""
    return json.dumps(to_jsonable(value), separators=(",", ":"), ensure_ascii=False)


def from_json(text: Any) -> Any:
    """Parse JSON text produced by :func:`to_json`.

    ``None`` passes through, and so does a value a database driver already decoded.
    """
    if text is None:
        return None
    if isinstance(text, str | bytes | bytearray):
        return json.loads(text)
    return text


def key_sorted(value: Any) -> Any:
    """``value`` with the keys of every dict in it sorted, at every depth.

    Postgres stores JSON as ``jsonb``, which does not keep the order of keys, so a dict
    read back from the database can list its keys in another order than the one it was
    written with. The runtime hands state and call results to node code in this order,
    so a node sees the same dicts, down to the order of their keys, the first time it
    runs and after a resume.
    """
    if isinstance(value, dict):
        return {key: key_sorted(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, list):
        return [key_sorted(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Serialize ``value`` to canonical JSON: sorted keys, no whitespace."""
    return json.dumps(to_jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(value: Any) -> str:
    """Return the SHA-256 hex digest of the canonical JSON encoding of ``value``."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
