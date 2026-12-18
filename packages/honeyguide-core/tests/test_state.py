from __future__ import annotations

from typing import Annotated

import pytest
from pydantic import BaseModel

from honeyguide.core.errors import ConcurrentUpdateError, ValidationFailedError
from honeyguide.core.state import add, append, get_reducers, keep_last, merge_dict, merge_updates, union


class State(BaseModel):
    lead_id: str
    notes: Annotated[list[str], append] = []
    facts: Annotated[dict[str, str], merge_dict] = {}
    tags: Annotated[list[str], union] = []
    spend: Annotated[float, add] = 0.0
    status: Annotated[str, keep_last] = "new"
    owner: str | None = None
    score: int | None = None


BASE = State(lead_id="L1").model_dump(mode="json")


def test_reducers_are_discovered() -> None:
    assert set(get_reducers(State)) == {"notes", "facts", "tags", "spend", "status"}


def test_parallel_updates_merge_through_reducers() -> None:
    result = merge_updates(
        State,
        BASE,
        [
            ("a", {"notes": ["from a"], "facts": {"x": "1"}, "tags": ["hot"], "spend": 0.5, "status": "a"}),
            (
                "b",
                {
                    "notes": ["from b"],
                    "facts": {"y": "2"},
                    "tags": ["hot", "eu"],
                    "spend": 0.25,
                    "status": "b",
                },
            ),
        ],
    )
    assert result["notes"] == ["from a", "from b"]
    assert result["facts"] == {"x": "1", "y": "2"}
    assert result["tags"] == ["hot", "eu"]
    assert result["spend"] == 0.75
    assert result["status"] == "b"


def test_conflicting_writes_without_reducer_fail() -> None:
    with pytest.raises(ConcurrentUpdateError, match="owner"):
        merge_updates(State, BASE, [("a", {"owner": "u1"}), ("b", {"owner": "u2"})])


def test_identical_writes_without_reducer_are_fine() -> None:
    result = merge_updates(State, BASE, [("a", {"owner": "u1"}), ("b", {"owner": "u1"})])
    assert result["owner"] == "u1"


def test_same_node_may_overwrite_its_own_field() -> None:
    result = merge_updates(State, BASE, [("a", {"score": 1}), ("a", {"score": 2})])
    assert result["score"] == 2


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationFailedError, match="unknown state field"):
        merge_updates(State, BASE, [("a", {"nope": 1})])


def test_result_is_validated_against_the_model() -> None:
    with pytest.raises(ValidationFailedError, match="does not satisfy"):
        merge_updates(State, BASE, [("a", {"score": "not a number"})])


def test_input_state_is_not_mutated() -> None:
    before = dict(BASE)
    merge_updates(State, BASE, [("a", {"notes": ["x"]})])
    assert before == BASE
