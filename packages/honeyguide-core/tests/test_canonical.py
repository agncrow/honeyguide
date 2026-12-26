from __future__ import annotations

import datetime as dt
import enum
import ipaddress
import pathlib
from dataclasses import dataclass

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, HttpUrl, SecretStr

from honeyguide.core.canonical import (
    canonical_json,
    clean_text,
    content_hash,
    from_json,
    to_json,
    to_jsonable,
    with_bytes,
)
from honeyguide.core.ids import new_id, stable_id


def texts(max_size: int) -> st.SearchStrategy[str]:
    """Text that comes back as it was written. The NUL character does not: it is replaced."""
    return st.text(st.characters(exclude_characters="\x00", exclude_categories=["Cs"]), max_size=max_size)


json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-(2**40), 2**40) | texts(20),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(texts(8), children, max_size=4),
    max_leaves=20,
)


class Color(enum.Enum):
    RED = "red"


class Model(BaseModel):
    name: str
    tags: set[str] = set()


@dataclass
class Point:
    x: int
    y: int


@given(st.dictionaries(st.text(max_size=8), json_values, max_size=6))
def test_hash_does_not_depend_on_key_order(value: dict[str, object]) -> None:
    reordered = dict(reversed(list(value.items())))
    assert content_hash(value) == content_hash(reordered)
    assert canonical_json(value) == canonical_json(reordered)


@given(json_values)
def test_json_round_trip(value: object) -> None:
    assert from_json(to_json(value)) == value


def test_to_jsonable_handles_rich_types() -> None:
    value = {
        "model": Model(name="a", tags={"b", "a"}),
        "enum": Color.RED,
        "point": Point(1, 2),
        "when": dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC),
        "bytes": b"hi",
        "tuple": (1, 2),
        "set": {3, 1, 2},
    }
    out = to_jsonable(value)
    assert out["model"] == {"name": "a", "tags": ["a", "b"]}
    assert out["enum"] == "red"
    assert out["point"] == {"x": 1, "y": 2}
    assert out["when"].startswith("2026-01-02T03:04:05")
    assert out["bytes"] == {"$bytes": "aGk="}
    assert out["tuple"] == [1, 2]
    assert out["set"] == [1, 2, 3]


def test_to_jsonable_rejects_unknown_types() -> None:
    with pytest.raises(TypeError):
        to_jsonable(object())


def test_from_json_passes_through_decoded_values() -> None:
    assert from_json(None) is None
    assert from_json({"a": 1}) == {"a": 1}
    assert from_json('{"a": 1}') == {"a": 1}


def test_ids() -> None:
    a, b = new_id("run"), new_id("run")
    assert a != b
    assert a.startswith("run_")
    assert len(a) == 4 + 32
    assert stable_id("act", "r", "v", "1") == stable_id("act", "r", "v", "1")
    assert stable_id("act", "r", "v", "1") != stable_id("act", "r", "v", "2")
    # parts are separated, so ("ab", "c") and ("a", "bc") differ
    assert stable_id("x", "ab", "c") != stable_id("x", "a", "bc")


def test_new_ids_sort_by_time() -> None:
    from honeyguide.core.ids import _uuid7_hex

    early = _uuid7_hex(1_000)
    late = _uuid7_hex(2_000)
    assert early < late


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("nul \x00 byte", "nul \ufffd byte"),
        ("half an emoji \ud83d", "half an emoji \ufffd"),
        ("ünïcode \x00 \udc00", "ünïcode \ufffd \ufffd"),
        ("plain", "plain"),
        ("a whole emoji \U0001f41d", "a whole emoji \U0001f41d"),
    ],
)
def test_characters_a_database_cannot_hold_are_replaced_everywhere(text: str, stored: str) -> None:
    assert clean_text(text) == stored
    value = {text: [text, {"deep": text}], "model": Model(name=text), "error": ValueError(text)}

    out = to_jsonable(value)

    assert out[stored] == [stored, {"deep": stored}]
    assert out["model"]["name"] == stored
    assert out["error"] == {"type": "ValueError", "message": stored}
    to_json(value).encode("utf-8")
    # The value has the same hash before it is stored and after it was read back.
    assert content_hash(value) == content_hash(from_json(to_json(value)))


class Label(str, enum.Enum):  # noqa: UP042 - str() of such a member is not its value
    HOT = "hot"


def test_an_enum_member_as_a_key_stands_for_its_value() -> None:
    assert to_jsonable({Label.HOT: 1, Color.RED: 2}) == {"hot": 1, "red": 2}


def test_paths_urls_and_addresses_are_written_as_text() -> None:
    class Page(BaseModel):
        url: HttpUrl

    assert to_jsonable(Page(url=HttpUrl("https://example.com/a"))) == {"url": "https://example.com/a"}
    assert to_jsonable(pathlib.PurePosixPath("/data/in.csv")) == "/data/in.csv"
    assert to_jsonable(ipaddress.ip_address("10.0.0.1")) == "10.0.0.1"
    with pytest.raises(TypeError, match="SecretStr"):
        to_jsonable({"key": SecretStr("s3cret")})  # neither written down nor silently replaced


def test_bytes_come_back_as_bytes() -> None:
    value = {"file": b"\x00\xff", "parts": [b"a", {"b": b"c"}], "n": 1}
    assert with_bytes(from_json(to_json(value))) == value
    # Data that only looks like it is left alone.
    for other in ({"$bytes": "not base64!"}, {"$bytes": "aGk=", "n": 1}, {"$bytes": 5}):
        assert with_bytes(other) == other
