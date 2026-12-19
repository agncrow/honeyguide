"""The JSON Schema checker and the JSON extractor used on model output."""

from __future__ import annotations

import contextlib
import json
from typing import Any, Literal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, Field

from honeyguide.core.jsonschema import extract_json, schema_errors

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=12,
)


# -- types ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "fits", "does_not_fit"),
    [
        ("object", [{}, {"a": 1}], [[], "x", 1, None, True]),
        ("array", [[], [1], (1, 2)], [{}, "x", 1, None]),
        ("string", ["", "x"], [1, None, True, []]),
        ("boolean", [True, False], [0, 1, "true", None]),
        ("null", [None], [0, "", False, []]),
        ("number", [0, 1.5, -3], [True, "1", None]),
        ("integer", [0, -3, 2.0], [1.5, True, "1", None, float("inf")]),
    ],
)
def test_types(kind: str, fits: list[Any], does_not_fit: list[Any]) -> None:
    for value in fits:
        assert schema_errors(value, {"type": kind}) == [], value
    for value in does_not_fit:
        errors = schema_errors(value, {"type": kind})
        assert len(errors) == 1, value
        assert errors[0].startswith(f"$: expected {kind}, got ")


def test_a_list_of_types_accepts_any_of_them() -> None:
    schema = {"type": ["string", "null"]}
    assert schema_errors(None, schema) == []
    assert schema_errors("x", schema) == []
    assert schema_errors(3, schema) == ["$: expected string or null, got number"]


def test_errors_say_where_the_problem_is() -> None:
    schema = {
        "type": "object",
        "required": ["owner", "items"],
        "properties": {
            "owner": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"qty": {"type": "integer"}}},
            },
        },
    }
    value = {"owner": {"name": 5}, "items": [{"qty": 1}, {"qty": "two"}]}
    assert schema_errors(value, schema) == [
        "owner.name: expected string, got number",
        "items[1].qty: expected integer, got string",
    ]
    assert schema_errors({}, schema) == [
        "$: is missing the required field 'owner'",
        "$: is missing the required field 'items'",
    ]
    assert schema_errors({"owner": {}, "items": []}, schema) == [
        "owner: is missing the required field 'name'"
    ]


# -- values --------------------------------------------------------------------------------------


def test_enum_and_const_compare_as_json_does() -> None:
    assert schema_errors("b", {"enum": ["a", "b"]}) == []
    assert schema_errors("c", {"enum": ["a", "b"]}) == ['$: must be one of "a", "b"']
    assert schema_errors(1.0, {"enum": [1, 2]}) == [], "1 and 1.0 are the same number"
    assert schema_errors(True, {"enum": [1]}) == ["$: must be one of 1"], "true is not 1"
    assert schema_errors(1, {"enum": [True]}) == ["$: must be one of true"]
    assert schema_errors({"a": [1, 2]}, {"const": {"a": [1.0, 2]}}) == []
    assert schema_errors({"a": [1, 2]}, {"const": {"a": [2, 1]}}) == ['$: must be {"a": [2, 1]}']
    assert schema_errors(None, {"const": None}) == []
    assert schema_errors("", {"const": None}) == ["$: must be null"]


def test_number_bounds() -> None:
    schema = {"type": "number", "minimum": 0, "maximum": 10, "multipleOf": 0.5}
    assert schema_errors(2.5, schema) == []
    assert schema_errors(-1, schema) == ["$: must be at least 0"]
    assert schema_errors(11, schema) == ["$: must be at most 10"]
    assert schema_errors(2.3, schema) == ["$: must be a multiple of 0.5"]
    exclusive = {"exclusiveMinimum": 0, "exclusiveMaximum": 1}
    assert schema_errors(0.5, exclusive) == []
    assert schema_errors(0, exclusive) == ["$: must be greater than 0"]
    assert schema_errors(1, exclusive) == ["$: must be less than 1"]
    assert schema_errors(0.3, {"multipleOf": 0.1}) == [], "floating point noise is not an error"
    assert schema_errors(10**40, {"multipleOf": 10}) == []
    assert schema_errors(10**40 + 1, {"multipleOf": 10}) == ["$: must be a multiple of 10"]
    assert schema_errors(10**400, {"multipleOf": 0.5}) == ["$: must be a multiple of 0.5"]
    assert schema_errors(1e308, {"multipleOf": 1e-9}) == ["$: must be a multiple of 1e-09"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_numbers_that_are_not_json_are_never_accepted(value: float) -> None:
    assert schema_errors(value, {"type": "number", "minimum": 0}) == ["$: must be a finite number"]
    assert schema_errors(value, {"multipleOf": 2}) == ["$: must be a finite number"]
    assert schema_errors({"score": value}, {"properties": {"score": {}}}) == []
    assert schema_errors({"score": value}, {"properties": {"score": {"type": "number"}}}) == [
        "score: must be a finite number"
    ]


def test_string_bounds_and_patterns() -> None:
    schema = {"type": "string", "minLength": 2, "maxLength": 4, "pattern": "^[a-z]+$"}
    assert schema_errors("abc", schema) == []
    assert schema_errors("a", schema) == ["$: must be at least 2 characters long"]
    assert schema_errors("abcde", schema) == ["$: must be at most 4 characters long"]
    assert schema_errors("AB", schema) == ["$: does not match the pattern '^[a-z]+$'"]
    assert schema_errors("x", {"pattern": "("}) == [], "a pattern that is not a regular expression is ignored"
    assert schema_errors("2026-01-01", {"type": "string", "format": "date"}) == [], "format is not checked"


def test_array_rules() -> None:
    schema = {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 1,
        "maxItems": 3,
        "uniqueItems": True,
    }
    assert schema_errors([1, 2], schema) == []
    assert schema_errors([], schema) == ["$: needs at least 1 items"]
    assert schema_errors([1, 2, 3, 4], schema) == ["$: may have at most 3 items"]
    assert schema_errors([1, 1.0], schema) == ["$: items must be unique"]
    assert schema_errors([1, "x"], schema) == ["$[1]: expected integer, got string"]
    pair = {"prefixItems": [{"type": "string"}, {"type": "integer"}], "items": False}
    assert schema_errors(["a", 1], pair) == []
    assert schema_errors([1, "a"], pair) == [
        "$[0]: expected string, got number",
        "$[1]: expected integer, got string",
    ]
    assert schema_errors(["a", 1, 2], pair) == ["$[2]: no value is allowed here"]
    assert schema_errors([{"a": 1}, {"a": 1.0}], {"uniqueItems": True}) == ["$: items must be unique"]
    assert schema_errors([True, 1], {"uniqueItems": True}) == []


def test_object_rules() -> None:
    closed = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "patternProperties": {"^x_": {"type": "integer"}},
        "additionalProperties": False,
    }
    assert schema_errors({"name": "a", "x_count": 2}, closed) == []
    assert schema_errors({"name": "a", "x_count": "two"}, closed) == ["x_count: expected integer, got string"]
    assert schema_errors({"name": "a", "other": 1}, closed) == ["$: has the unexpected field 'other'"]
    typed = {"additionalProperties": {"type": "integer"}, "minProperties": 1, "maxProperties": 2}
    assert schema_errors({"a": 1}, typed) == []
    assert schema_errors({"a": "x"}, typed) == ["a: expected integer, got string"]
    assert schema_errors({}, typed) == ["$: needs at least 1 fields"]
    assert schema_errors({"a": 1, "b": 2, "c": 3}, typed) == ["$: may have at most 2 fields"]
    assert schema_errors({"anything": [1]}, {"type": "object"}) == [], "extra fields are allowed by default"
    assert schema_errors({"a": 1}, {"patternProperties": {"(": {"type": "string"}}}) == []


# -- combinations --------------------------------------------------------------------------------


def test_combinators() -> None:
    either = {"anyOf": [{"type": "string"}, {"type": "integer", "minimum": 0}]}
    assert schema_errors("x", either) == []
    assert schema_errors(3, either) == []
    assert schema_errors(-3, either) == ["$: matches none of the allowed alternatives"]
    one = {"oneOf": [{"type": "integer"}, {"type": "number", "minimum": 5}]}
    assert schema_errors(2, one) == []
    assert schema_errors(7.5, one) == []
    assert schema_errors(7, one) == ["$: must match exactly one alternative, matches 2"]
    assert schema_errors("x", one) == ["$: must match exactly one alternative, matches 0"]
    both = {"allOf": [{"type": "integer"}, {"minimum": 3}]}
    assert schema_errors(5, both) == []
    assert schema_errors(1, both) == ["$: must be at least 3"]
    assert schema_errors(1, {"not": {"type": "string"}}) == []
    assert schema_errors("x", {"not": {"type": "string"}}) == ["$: matches a schema it must not match"]
    assert schema_errors(1, True) == []  # type: ignore[arg-type]
    assert schema_errors(1, {}) == []
    assert schema_errors({"a": 1}, {"properties": {"a": False}}) == ["a: no value is allowed here"]


def test_references_inside_the_schema_are_followed() -> None:
    schema = {
        "$defs": {
            "node": {
                "type": "object",
                "required": ["value"],
                "properties": {"next": {"$ref": "#/$defs/node"}},
            }
        },
        "$ref": "#/$defs/node",
    }
    assert schema_errors({"value": 1, "next": {"value": 2, "next": {"value": 3}}}, schema) == []
    assert schema_errors({"value": 1, "next": {"next": {}}}, schema) == [
        "next: is missing the required field 'value'",
        "next.next: is missing the required field 'value'",
    ]
    assert schema_errors(1, {"$ref": "#/$defs/missing"}) == [
        "$: the schema refers to '#/$defs/missing', which does not exist"
    ]
    assert schema_errors(1, {"$ref": "https://example.test/schema.json"}) == [
        "$: the schema refers to 'https://example.test/schema.json', which does not exist"
    ]
    escaped = {"$defs": {"a/b": {"type": "string"}, "c~d": {"type": "integer"}}}
    assert schema_errors("x", {**escaped, "$ref": "#/$defs/a~1b"}) == []
    assert schema_errors("x", {**escaped, "$ref": "#/$defs/c~0d"}) == ["$: expected integer, got string"]


def test_a_schema_that_refers_to_itself_forever_ends_with_an_error() -> None:
    assert schema_errors(1, {"$ref": "#"}) == ["$: the schema is nested too deeply to check"]
    loop = {"$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}}, "$ref": "#/$defs/a"}
    assert schema_errors(1, loop) == ["$: the schema is nested too deeply to check"]


def test_at_most_twenty_problems_are_reported() -> None:
    schema = {"type": "array", "items": {"type": "integer"}}
    assert len(schema_errors(["x"] * 100, schema)) == 20


class Address(BaseModel):
    city: str
    postcode: str = Field(pattern=r"^\d{5}$")


class Customer(BaseModel):
    name: str = Field(min_length=1)
    tier: Literal["free", "pro"]
    seats: int = Field(ge=1, le=500)
    address: Address | None = None
    tags: list[str] = Field(default_factory=list, max_length=3)


def test_schemas_written_by_pydantic_are_understood() -> None:
    schema = Customer.model_json_schema()
    good = {"name": "Acme", "tier": "pro", "seats": 5, "address": {"city": "Kyiv", "postcode": "01001"}}
    assert schema_errors(good, schema) == []
    assert schema_errors({**good, "address": None, "tags": ["a"]}, schema) == []
    bad = {"name": "", "tier": "gold", "seats": 0, "address": {"city": "Kyiv", "postcode": "1"}, "tags": [1]}
    assert schema_errors(bad, schema) == [
        "name: must be at least 1 characters long",
        'tier: must be one of "free", "pro"',
        "seats: must be at least 1",
        "address: matches none of the allowed alternatives",
        "tags[0]: expected string, got number",
    ]


@pytest.mark.parametrize(
    "schema",
    [
        {"enum": None},
        {"enum": 3},
        {"type": 5},
        {"allOf": 1},
        {"anyOf": True},
        {"oneOf": 2.5},
        {"required": 7},
        {"required": [{"a": 1}, ["b"]]},
    ],
)
def test_a_keyword_with_a_value_of_the_wrong_shape_is_ignored(schema: dict[str, Any]) -> None:
    assert schema_errors({"a": 1}, schema) == []


@given(value=JSON, schema=JSON)
@settings(max_examples=300, deadline=None)
def test_checking_never_raises_whatever_the_value_and_the_schema(value: Any, schema: Any) -> None:
    errors = schema_errors(value, schema)
    assert isinstance(errors, list)
    assert all(isinstance(error, str) for error in errors)


# -- finding JSON in an answer --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"a": 1}', {"a": 1}),
        ("  [1, 2]\n", [1, 2]),
        ("42", 42),
        ('"yes"', "yes"),
        ("null", None),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('```\n{"a": 1}\n```', {"a": 1}),
        ('```{"a": 1}```', {"a": 1}),
        ("```JSON\n[1]\n```", [1]),
        ('```json\n{"a": 1}', {"a": 1}),
        ('Here is the result:\n{"a": {"b": [1, 2]}}\nLet me know if you need more.', {"a": {"b": [1, 2]}}),
        ('Sure!\n```json\n{"a": 1}\n```\nDone.', {"a": 1}),
        ("The list is [1, 2, 3].", [1, 2, 3]),
        ('Use {name} as the key. {"name": "x"}', {"name": "x"}),
        ('[1] The answer is {"label": "billing"}', {"label": "billing"}),
        ('{"a": "a } in a string"} and then {"b": 1}', {"a": "a } in a string"}),
        ('First {"a": 1} and then the full one {"a": 1, "b": 2}.', {"a": 1, "b": 2}),
    ],
)
def test_json_is_found_in_the_ways_models_write_it(text: str, value: Any) -> None:
    assert extract_json(text) == value


@pytest.mark.parametrize(
    "text",
    ["", "   ", "I cannot answer that.", "{not json}", '{"a": 1', "```json\n```", "NaN", '{"a": NaN}',
     'The score is {"score": Infinity}.', "[1, 2"],
)  # fmt: skip
def test_text_without_json_is_an_error(text: str) -> None:
    with pytest.raises(ValueError, match="no JSON value found"):
        extract_json(text)


@given(value=JSON)
@settings(max_examples=200, deadline=None)
def test_whatever_was_written_as_json_is_read_back(value: Any) -> None:
    text = json.dumps(value)
    assert extract_json(text) == value
    assert extract_json(f"```json\n{text}\n```") == value
    if isinstance(value, dict | list):
        assert extract_json(f"Here you go:\n{text}\nAnything else?") == value


@given(text=st.text(max_size=200))
@settings(max_examples=300, deadline=None)
def test_extraction_never_fails_in_another_way(text: str) -> None:
    with contextlib.suppress(ValueError):
        extract_json(text)
