"""Workflow state: a typed model, updated through reducers.

Each node returns a partial update. Updates from nodes that ran in parallel are merged
field by field. A field with a declared reducer combines the values; a field without one
may be written by only one node per superstep, otherwise the merge is ambiguous and
:class:`ConcurrentUpdateError` is raised.

Declare a reducer with ``Annotated``::

    class LeadState(BaseModel):
        lead_id: str
        notes: Annotated[list[str], append] = []
        score: int | None = None
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from .canonical import to_jsonable
from .errors import ConcurrentUpdateError, ValidationFailedError

__all__ = ["Reducer", "add", "append", "get_reducers", "keep_last", "merge_dict", "merge_updates", "union"]


@dataclass(frozen=True)
class Reducer:
    """Combines the current value of a state field with a new value. Values are JSON types."""

    name: str
    fn: Callable[[Any, Any], Any]

    def __call__(self, current: Any, new: Any) -> Any:
        return self.fn(current, new)


def _append(current: Any, new: Any) -> Any:
    left = list(current or [])
    right = list(new) if isinstance(new, list | tuple) else [new]
    return left + right


def _merge_dict(current: Any, new: Any) -> Any:
    merged = dict(current or {})
    merged.update(new or {})
    return merged


def _union(current: Any, new: Any) -> Any:
    seen: list[Any] = []
    for item in [*(current or []), *(new if isinstance(new, list | tuple) else [new])]:
        if item not in seen:
            seen.append(item)
    return seen


append = Reducer("append", _append)
"""Concatenate lists."""
merge_dict = Reducer("merge_dict", _merge_dict)
"""Shallow-merge dicts; later keys win."""
union = Reducer("union", _union)
"""Concatenate lists, dropping duplicates and keeping first-seen order."""
add = Reducer("add", lambda current, new: (current or 0) + (new or 0))
"""Sum numbers."""
keep_last = Reducer("keep_last", lambda current, new: new)
"""Take the last value written. Makes concurrent writes legal (the last node in task order wins)."""


def get_reducers(model: type[BaseModel]) -> dict[str, Reducer]:
    """Collect the reducers declared on a state model's fields via ``Annotated``."""
    reducers: dict[str, Reducer] = {}
    for name, field in model.model_fields.items():
        for meta in field.metadata:
            if isinstance(meta, Reducer):
                reducers[name] = meta
    return reducers


def merge_updates(
    model: type[BaseModel],
    state: Mapping[str, Any],
    updates: Sequence[tuple[str, Mapping[str, Any]]],
) -> dict[str, Any]:
    """Apply ``updates`` (pairs of source name and partial update) to ``state``.

    Returns the new state as JSON types, validated against ``model``.
    """
    reducers = get_reducers(model)
    known = set(model.model_fields)
    result: dict[str, Any] = dict(state)
    written_by: dict[str, str] = {}

    for source, update in updates:
        for key, raw in update.items():
            if key not in known:
                raise ValidationFailedError(
                    f"node {source!r} wrote unknown state field {key!r} (state model {model.__name__})"
                )
            value = to_jsonable(raw)
            reducer = reducers.get(key)
            if reducer is not None:
                result[key] = reducer(result.get(key), value)
            else:
                if key in written_by and written_by[key] != source and result.get(key) != value:
                    raise ConcurrentUpdateError(
                        f"state field {key!r} was written by both {written_by[key]!r} and {source!r} in the "
                        "same superstep; declare a reducer with Annotated[..., append] (or another reducer)"
                    )
                result[key] = value
                written_by[key] = source

    try:
        validated = model.model_validate(result)
    except Exception as exc:
        raise ValidationFailedError(f"state update does not satisfy {model.__name__}: {exc}") from exc
    return validated.model_dump(mode="json")
