"""A small JSON Schema checker for model output.

Structured output is requested with a JSON Schema, and the answer has to be checked
against that schema before anything trusts it. This module checks the part of JSON Schema
that pydantic and hand-written tool schemas use: ``type``, ``enum``, ``const``,
``properties``, ``required``, ``additionalProperties``, ``items``, ``prefixItems``,
``anyOf``, ``oneOf``, ``allOf``, ``not``, local ``$ref``, and the usual bounds on numbers,
strings, arrays and objects. Keywords it does not know (``format``, ``description``,
``title`` and so on) are ignored, so a schema is never rejected for being richer than this
checker.

It is a checker for data, not a validator of schemas: a malformed schema gives an
unspecified but safe result (it reports errors, it does not raise).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

__all__ = ["extract_json", "schema_errors"]

_MAX_ERRORS = 20
_MAX_DEPTH = 64


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_integer(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value) and value == int(value)


_TYPE_CHECKS = {
    "object": lambda value: isinstance(value, Mapping),
    "array": lambda value: isinstance(value, list | tuple),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
    "number": _is_number,
    "integer": _is_integer,
}


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, list | tuple):
        return "array"
    return type(value).__name__


def _same(left: Any, right: Any) -> bool:
    """JSON equality: ``1`` and ``1.0`` are equal, ``1`` and ``True`` are not."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if _is_number(left) and _is_number(right):
        return bool(left == right)
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list | tuple) and isinstance(right, list | tuple):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right, strict=True))
    return type(left) is type(right) and bool(left == right)


class _Checker:
    def __init__(self, root: Mapping[str, Any]) -> None:
        self.root = root
        self.errors: list[str] = []

    def fail(self, path: str, message: str) -> None:
        if len(self.errors) < _MAX_ERRORS:
            self.errors.append(f"{path or '$'}: {message}")

    def resolve(self, ref: str) -> Any:
        if not ref.startswith("#"):
            return None
        node: Any = self.root
        for part in ref[1:].split("/"):
            if not part:
                continue
            key = part.replace("~1", "/").replace("~0", "~")
            if isinstance(node, Mapping) and key in node:
                node = node[key]
            else:
                return None
        return node

    def matches(self, value: Any, schema: Any, depth: int) -> bool:
        """True if ``value`` satisfies ``schema``, without recording errors."""
        probe = _Checker(self.root)
        probe.check(value, schema, "", depth)
        return not probe.errors

    def check(self, value: Any, schema: Any, path: str, depth: int = 0) -> None:
        if schema is True or schema == {}:
            return
        if schema is False:
            self.fail(path, "no value is allowed here")
            return
        if not isinstance(schema, Mapping):
            return
        if depth > _MAX_DEPTH:
            self.fail(path, "the schema is nested too deeply to check")
            return
        depth += 1

        ref = schema.get("$ref")
        if isinstance(ref, str):
            target = self.resolve(ref)
            if target is None:
                self.fail(path, f"the schema refers to {ref!r}, which does not exist")
            else:
                self.check(value, target, path, depth)

        # A keyword whose value has the wrong shape is ignored, as an unknown keyword is.
        expected = schema.get("type")
        if isinstance(expected, str | list):
            names = [expected] if isinstance(expected, str) else expected
            if not any(_TYPE_CHECKS.get(str(name), lambda _: False)(value) for name in names):
                wanted = " or ".join(str(name) for name in names)
                self.fail(path, f"expected {wanted}, got {_type_name(value)}")
                return

        enum = schema.get("enum")
        if isinstance(enum, list) and not any(_same(value, option) for option in enum):
            options = ", ".join(json.dumps(option) for option in enum[:12])
            self.fail(path, f"must be one of {options}")
        if "const" in schema and not _same(value, schema["const"]):
            self.fail(path, f"must be {json.dumps(schema['const'])}")

        all_of = schema.get("allOf")
        for sub in all_of if isinstance(all_of, list) else ():
            self.check(value, sub, path, depth)
        any_of = schema.get("anyOf")
        if isinstance(any_of, list) and any_of and not any(self.matches(value, sub, depth) for sub in any_of):
            self.fail(path, "matches none of the allowed alternatives")
        one_of = schema.get("oneOf")
        if isinstance(one_of, list) and one_of:
            count = sum(1 for sub in one_of if self.matches(value, sub, depth))
            if count != 1:
                self.fail(path, f"must match exactly one alternative, matches {count}")
        if "not" in schema and self.matches(value, schema["not"], depth):
            self.fail(path, "matches a schema it must not match")

        if isinstance(value, Mapping):
            self._check_object(value, schema, path, depth)
        elif isinstance(value, list | tuple):
            self._check_array(value, schema, path, depth)
        elif isinstance(value, str):
            self._check_string(value, schema, path)
        elif _is_number(value):
            self._check_number(value, schema, path)

    def _check_object(
        self, value: Mapping[str, Any], schema: Mapping[str, Any], path: str, depth: int
    ) -> None:
        properties = schema.get("properties")
        properties = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required")
        for name in required if isinstance(required, list) else ():
            if isinstance(name, str) and name not in value:
                self.fail(path, f"is missing the required field {name!r}")
        for name, sub in properties.items():
            if name in value:
                self.check(value[name], sub, f"{path}.{name}" if path else name, depth)
        patterns = schema.get("patternProperties")
        patterns = patterns if isinstance(patterns, Mapping) else {}
        additional = schema.get("additionalProperties")
        if additional is None or additional is True:
            extra_schema: Any = None
        else:
            extra_schema = additional
        for name, item in value.items():
            if name in properties:
                continue
            matched = False
            for pattern, sub in patterns.items():
                try:
                    hit = re.search(pattern, name) is not None
                except re.error:
                    hit = False
                if hit:
                    matched = True
                    self.check(item, sub, f"{path}.{name}" if path else name, depth)
            if matched or extra_schema is None:
                continue
            if extra_schema is False:
                self.fail(path, f"has the unexpected field {name!r}")
            else:
                self.check(item, extra_schema, f"{path}.{name}" if path else name, depth)
        minimum, maximum = schema.get("minProperties"), schema.get("maxProperties")
        if isinstance(minimum, int) and len(value) < minimum:
            self.fail(path, f"needs at least {minimum} fields")
        if isinstance(maximum, int) and len(value) > maximum:
            self.fail(path, f"may have at most {maximum} fields")

    def _check_array(self, value: Any, schema: Mapping[str, Any], path: str, depth: int) -> None:
        prefix = schema.get("prefixItems")
        prefix = list(prefix) if isinstance(prefix, list | tuple) else []
        items = schema.get("items")
        for index, item in enumerate(value):
            where = f"{path or '$'}[{index}]"
            if index < len(prefix):
                self.check(item, prefix[index], where, depth)
            elif items is not None:
                self.check(item, items, where, depth)
        minimum, maximum = schema.get("minItems"), schema.get("maxItems")
        if isinstance(minimum, int) and len(value) < minimum:
            self.fail(path, f"needs at least {minimum} items")
        if isinstance(maximum, int) and len(value) > maximum:
            self.fail(path, f"may have at most {maximum} items")
        if schema.get("uniqueItems") is True:
            seen: list[Any] = []
            for item in value:
                if any(_same(item, other) for other in seen):
                    self.fail(path, "items must be unique")
                    break
                seen.append(item)

    def _check_string(self, value: str, schema: Mapping[str, Any], path: str) -> None:
        minimum, maximum = schema.get("minLength"), schema.get("maxLength")
        if isinstance(minimum, int) and len(value) < minimum:
            self.fail(path, f"must be at least {minimum} characters long")
        if isinstance(maximum, int) and len(value) > maximum:
            self.fail(path, f"must be at most {maximum} characters long")
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    self.fail(path, f"does not match the pattern {pattern!r}")
            except re.error:
                pass

    def _check_number(self, value: Any, schema: Mapping[str, Any], path: str) -> None:
        if isinstance(value, float) and not math.isfinite(value):
            # NaN and the infinities are not JSON, and they slip through every comparison.
            self.fail(path, "must be a finite number")
            return
        minimum, maximum = schema.get("minimum"), schema.get("maximum")
        if _is_number(minimum) and value < minimum:
            self.fail(path, f"must be at least {minimum}")
        if _is_number(maximum) and value > maximum:
            self.fail(path, f"must be at most {maximum}")
        low, high = schema.get("exclusiveMinimum"), schema.get("exclusiveMaximum")
        if _is_number(low) and value <= low:
            self.fail(path, f"must be greater than {low}")
        if _is_number(high) and value >= high:
            self.fail(path, f"must be less than {high}")
        multiple = schema.get("multipleOf")
        if isinstance(multiple, int | float) and not isinstance(multiple, bool) and multiple > 0:
            if isinstance(value, int) and isinstance(multiple, int):
                fits = value % multiple == 0
            else:
                try:
                    ratio = value / multiple
                    fits = math.isfinite(ratio) and abs(ratio - round(ratio)) <= 1e-9
                except (OverflowError, ValueError):
                    fits = False
            if not fits:
                self.fail(path, f"must be a multiple of {multiple}")


def schema_errors(value: Any, schema: Mapping[str, Any]) -> list[str]:
    """Check ``value`` against a JSON Schema. Returns the problems found, empty when it fits.

    ::

        schema_errors({"score": 7}, {"type": "object", "required": ["score", "reason"]})
        # ["$: is missing the required field 'reason'"]

    At most twenty problems are reported.
    """
    checker = _Checker(schema)
    checker.check(value, schema, "")
    return checker.errors


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


_DECODER = json.JSONDecoder(parse_constant=_no_constants)


def extract_json(text: str) -> Any:
    """Parse the JSON value in a model's answer.

    Models often wrap JSON in a code fence or add a sentence around it. This accepts plain
    JSON, JSON inside a fenced block, and JSON surrounded by prose. When the text holds
    several objects or arrays, the longest one is taken. ``NaN`` and ``Infinity`` are not
    accepted. Raises :class:`ValueError` when no JSON value can be found.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        body = stripped[3:]
        end = body.rfind("```")
        if end != -1:
            body = body[:end]
        first, _, rest = body.partition("\n")
        stripped = (rest if first.strip().isalnum() or not first.strip() else body).strip()
    try:
        return json.loads(stripped, parse_constant=_no_constants)
    except (ValueError, RecursionError):
        pass
    best: Any = None
    longest = 0
    index = 0
    while index < len(stripped):
        if stripped[index] not in "{[":
            index += 1
            continue
        try:
            value, end = _DECODER.raw_decode(stripped, index)
        except (ValueError, RecursionError):
            index += 1
            continue
        if end - index > longest:
            best, longest = value, end - index
        index = end
    if longest:
        return best
    raise ValueError("no JSON value found in the text")
