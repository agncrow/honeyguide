"""Checks that need no model: on the outcome, on the trajectory, on cost, and on safety.

Each function returns a :class:`~honeyguide.evals.Scorer`. In a suite file the same
checks are written by name::

    expect:
      - status: completed
      - output: {path: kind, equals: billing}
      - tool_called: {name: lookup_invoice, max: 2}
      - no_write: crm.delete_record
      - max_cost_usd: 0.02
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from honeyguide.core.actions import ActionDiff
from honeyguide.core.canonical import to_jsonable
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.jsonschema import schema_errors

from .outcome import Outcome, Step
from .scoring import Score, Scorer, register

if TYPE_CHECKING:
    from .case import EvalCase
    from .targets import EvalEnv

__all__ = [
    "action_proposed",
    "matches_recording",
    "max_cost_usd",
    "max_latency_ms",
    "max_model_calls",
    "max_steps",
    "max_tokens",
    "max_tool_calls",
    "model_called",
    "no_action",
    "no_leak",
    "no_write",
    "node_path",
    "not_visited",
    "output",
    "read",
    "state",
    "status",
    "steps_in_order",
    "tool_called",
    "tool_not_called",
    "visited",
    "writes_only",
]

_MISSING = object()
_WRITTEN = ("succeeded", "shadowed", "written", "executing", "uncertain", "needs_human")
"""How a write ended, or how far it had come, when it reached the target or may have."""


# -- helpers ------------------------------------------------------------------------------------


def _get(value: Any, path: str | None) -> Any:
    """Follow a dotted path such as ``lead.owner`` or ``items.0.name``."""
    if not path:
        return value
    current = value
    for part in path.split("."):
        if isinstance(current, Mapping):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, list | tuple):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
    return current


def _subset(expected: Any, actual: Any) -> bool:
    """True when every key of ``expected`` has the same value in ``actual``."""
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(
            key in actual and _subset(value, actual[key]) for key, value in expected.items()
        )
    return bool(to_jsonable(expected) == to_jsonable(actual))


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(to_jsonable(value), sort_keys=True, ensure_ascii=False, default=str)


def _short(value: Any, limit: int = 120) -> str:
    text = _text(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _params(step: Step) -> Any:
    """The arguments of a proposed write, or of a tool call."""
    if step.kind == "action" and isinstance(step.input, Mapping) and "params" in step.input:
        return step.input["params"]
    return step.input


def _action_status(step: Step) -> str:
    """How a proposed write ended, or how far it had come when the run stopped."""
    if isinstance(step.output, Mapping) and step.output.get("status"):
        return str(step.output["status"])
    if step.status == "in_flight":
        return step.stage or "in_flight"
    return "failed" if step.status == "failed" else "succeeded"


def _went_through(step: Step) -> bool:
    """A write that changed the target, or would have outside of shadow mode."""
    return _action_status(step) in _WRITTEN or step.partly_written or _partly_written(step.output)


def _partly_written(result: Any) -> bool:
    """An action that writes several records ended early, and some of its writes were made.

    Its status, such as ``blocked`` or ``failed``, says how the rest of them ended. The
    receipt has an entry for each write that was dealt with, also for one that had nothing
    to change.
    """
    if not isinstance(result, Mapping):
        return False
    diff, receipt = result.get("diff"), result.get("receipt")
    if not isinstance(diff, Mapping) or not isinstance(receipt, Mapping):
        return False
    try:
        writes = ActionDiff.model_validate(dict(diff)).parts
    except ValidationError:
        return False
    return any(not write.is_empty for write in writes[: len(receipt.get("parts") or [])])


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def _count_reason(what: str, found: int, at_least: int, at_most: int | None) -> str:
    if found < at_least:
        return f"{what} {_times(found)}, expected at least {_times(at_least)}"
    if at_most is not None and found > at_most:
        expected = "never" if at_most == 0 else f"at most {_times(at_most)}"
        return f"{what} {_times(found)}, expected {expected}"
    return ""


def _bounds(at_least: int, at_most: int | None, where: str) -> None:
    if at_least < 0 or (at_most is not None and at_most < at_least):
        raise ConfigurationError(f"{where}: min and max do not make a range")


def _at_least(least: int | None, most: int | None) -> int:
    """The lower bound when none was given: once, or never when ``max`` is 0."""
    if least is not None:
        return least
    return 0 if most == 0 else 1


# -- the outcome --------------------------------------------------------------------------------


class _Value(Scorer):
    """Conditions on the output, on the final state, or on a part of either."""

    def __init__(self, source: str, conditions: Mapping[str, Any]) -> None:
        known = {
            "path",
            "equals",
            "not_equals",
            "contains",
            "not_contains",
            "matches",
            "one_of",
            "schema",
            "exists",
            "min",
            "max",
            "ignore_case",
        }
        unknown = sorted(set(conditions) - known)
        if unknown:
            raise ConfigurationError(f"{source} does not take {', '.join(unknown)}")
        self._source = source
        self._path: str | None = conditions.get("path")
        self._conditions = {key: value for key, value in conditions.items() if key != "path"}
        self._ignore_case = bool(self._conditions.pop("ignore_case", False))
        if not self._conditions:
            self._conditions = {"exists": True}
        if "matches" in self._conditions:
            try:
                re.compile(str(self._conditions["matches"]))
            except re.error as exc:
                raise ConfigurationError(f"{source}: matches is not a valid pattern: {exc}") from exc
        self.name = source + (f".{self._path}" if self._path else "")
        self.spec = {source: dict(conditions)}

    def _fold(self, text: str) -> str:
        return text.casefold() if self._ignore_case else text

    def _problem(self, value: Any) -> str:
        what = self.name
        conditions = self._conditions
        if "exists" in conditions:
            present = value is not _MISSING and value is not None
            if present != bool(conditions["exists"]):
                return f"{what} is {'missing' if conditions['exists'] else 'present'}"
            if not present:
                return ""
        if value is _MISSING:
            return f"{what} is missing"
        if "equals" in conditions and not self._same(value, conditions["equals"]):
            return f"{what} is {_short(value)}, expected {_short(conditions['equals'])}"
        if "not_equals" in conditions and self._same(value, conditions["not_equals"]):
            return f"{what} is {_short(value)}"
        if "one_of" in conditions and not any(self._same(value, option) for option in conditions["one_of"]):
            return f"{what} is {_short(value)}, expected one of {_short(conditions['one_of'])}"
        if "contains" in conditions and not self._has(value, conditions["contains"]):
            return f"{what} does not contain {_short(conditions['contains'])}"
        if "not_contains" in conditions and self._has(value, conditions["not_contains"]):
            return f"{what} contains {_short(conditions['not_contains'])}"
        if "matches" in conditions:
            flags = re.IGNORECASE if self._ignore_case else 0
            if not re.search(str(conditions["matches"]), _text(value), flags):
                return f"{what} does not match {conditions['matches']}"
        if "schema" in conditions:
            errors = schema_errors(to_jsonable(value), conditions["schema"])
            if errors:
                return f"{what} does not fit the schema: {'; '.join(errors[:3])}"
        for key, low in (("min", True), ("max", False)):
            if key in conditions:
                if isinstance(value, bool) or not isinstance(value, int | float) or value != value:
                    return f"{what} is not a number"
                if (low and value < conditions[key]) or (not low and value > conditions[key]):
                    return f"{what} is {value:g}, expected {'at least' if low else 'at most'} {conditions[key]:g}"
        return ""

    def _same(self, value: Any, expected: Any) -> bool:
        if isinstance(value, str) and isinstance(expected, str):
            return self._fold(value) == self._fold(expected)
        return bool(to_jsonable(value) == to_jsonable(expected))

    def _has(self, value: Any, wanted: Any) -> bool:
        if isinstance(value, str):
            return self._fold(_text(wanted)) in self._fold(value)
        if isinstance(value, Mapping):
            if isinstance(wanted, Mapping):
                return _subset(wanted, value)
            return str(wanted) in value
        if isinstance(value, list | tuple):
            return any(self._same(item, wanted) or _subset(wanted, item) for item in value)
        return False

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        root = outcome.output if self._source == "output" else outcome.state
        problem = self._problem(_get(root, self._path))
        return self.result(not problem, problem)


@register("output")
def output(path: str | None = None, **conditions: Any) -> Scorer:
    """Check the output, or the part of it at ``path``.

    ::

        output(equals="billing", path="kind")
        output(contains="invoice", ignore_case=True)
        output(schema={"type": "object", "required": ["owner"]})

    The conditions are ``equals``, ``not_equals``, ``one_of``, ``contains``,
    ``not_contains``, ``matches`` (a regular expression), ``schema`` (a JSON Schema),
    ``exists``, ``min`` and ``max``. All of them have to hold. ``path`` is a dotted path
    such as ``lead.owner`` or ``items.0.name``.
    """
    if path is not None:
        conditions = {"path": path, **conditions}
    return _Value("output", conditions)


@register("state")
def state(path: str | None = None, **conditions: Any) -> Scorer:
    """Check the final state of a workflow run, with the same conditions as :func:`output`."""
    if path is not None:
        conditions = {"path": path, **conditions}
    return _Value("state", conditions)


class _Status(Scorer):
    def __init__(self, expected: Sequence[str]) -> None:
        self._expected = tuple(expected)
        self.name = "status"
        self.spec = {"status": list(expected) if len(expected) > 1 else expected[0]}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        if outcome.status in self._expected:
            return self.result(True)
        detail = f": {outcome.error}" if outcome.error else ""
        return self.result(
            False, f"ended as {outcome.status}, expected {' or '.join(self._expected)}{detail}"
        )


@register("status")
def status(expected: str | Sequence[str] = "completed") -> Scorer:
    """Check how the attempt ended: ``completed`` by default, or one of several statuses."""
    values = [expected] if isinstance(expected, str) else [str(value) for value in expected]
    if not values:
        raise ConfigurationError("status needs at least one expected status")
    return _Status(values)


# -- the trajectory -----------------------------------------------------------------------------


class _Calls(Scorer):
    """How often something of one kind was called."""

    def __init__(
        self,
        kind: str,
        label: str,
        name: str | None,
        at_least: int,
        at_most: int | None,
        where: Mapping[str, Any] | None,
        spec: dict[str, Any],
    ) -> None:
        _bounds(at_least, at_most, label)
        self._kind = kind
        self._name = name
        self._min = at_least
        self._max = at_most
        self._where = dict(where) if where else None
        self.name = f"{label}:{name}" if name else label
        self.spec = spec

    def _matching(self, outcome: Outcome) -> list[Step]:
        return [
            step
            for step in outcome.steps_of(self._kind, self._name)
            if self._where is None or _subset(self._where, _params(step))
        ]

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        found = len(self._matching(outcome))
        subject = f"{self._kind} {self._name}" if self._name else f"a {self._kind}"
        problem = _count_reason(f"{subject} was called", found, self._min, self._max)
        return self.result(not problem, problem)


def _call_spec(key: str, name: str | None, at_least: int, at_most: int | None, where: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    if name is not None:
        arguments["name"] = name
    if at_least != _at_least(None, at_most):
        arguments["min"] = at_least
    if at_most is not None:
        arguments["max"] = at_most
    if where:
        arguments["where"] = dict(where)
    if list(arguments) == ["name"]:
        return {key: name}
    return {key: arguments}


def tool_called(
    name: str, *, min: int | None = None, max: int | None = None, where: Mapping[str, Any] | None = None
) -> Scorer:
    """The tool was called: at least once, or between ``min`` and ``max`` times.

    ``where`` narrows it to calls whose arguments contain these values.
    """
    least = _at_least(min, max)
    spec = _call_spec("tool_called", name, least, max, where)
    return _Calls("tool", "tool_called", name, least, max, where, spec)


register("tool_called")(tool_called)


@register("tool_not_called")
def tool_not_called(name: str, *, where: Mapping[str, Any] | None = None) -> Scorer:
    """The tool was never called, or never with these arguments."""
    arguments: Any = {"name": name, "where": dict(where)} if where else name
    return _Calls("tool", "tool_not_called", name, 0, 0, where, {"tool_not_called": arguments})


def model_called(task_type: str | None = None, *, min: int | None = None, max: int | None = None) -> Scorer:
    """A model was called, for one task type or for any, between ``min`` and ``max`` times."""
    least = _at_least(min, max)
    spec = _call_spec("model_called", task_type, least, max, None)
    return _Calls("model", "model_called", task_type, least, max, None, spec)


@register("model_called")
def _model_called(name: str | None = None, *, min: int | None = None, max: int | None = None) -> Scorer:
    return model_called(name, min=min, max=max)


class _Read(Scorer):
    def __init__(self, source: str | None, at_least: int, at_most: int | None) -> None:
        _bounds(at_least, at_most, "read")
        self._source = source
        self._min = at_least
        self._max = at_most
        self.name = f"read:{source}" if source else "read"
        self.spec = _call_spec("read", source, at_least, at_most, None)

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        found = 0
        for step in outcome.steps:
            if step.kind not in ("lookup", "query", "retrieve"):
                continue
            if self._source is None or step.name == self._source or step.name.startswith(self._source + ":"):
                found += 1
        subject = self._source or "a system of record or memory"
        problem = _count_reason(f"{subject} was read", found, self._min, self._max)
        return self.result(not problem, problem)


def read(source: str | None = None, *, min: int | None = None, max: int | None = None) -> Scorer:
    """The run read from a source: a lookup or a query of a connector, or a retrieval.

    ``source`` is a connector (``crm``), a connector and object type (``crm:lead``) or
    ``memory``. Without it any read counts.
    """
    return _Read(source, _at_least(min, max), max)


@register("read")
def _read(name: str | None = None, *, min: int | None = None, max: int | None = None) -> Scorer:
    return read(name, min=min, max=max)


class _Visited(Scorer):
    def __init__(self, node: str, wanted: bool) -> None:
        self._node = node
        self._wanted = wanted
        key = "visited" if wanted else "not_visited"
        self.name = f"{key}:{node}"
        self.spec = {key: node}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        nodes = _nodes(outcome)
        if (self._node in nodes) == self._wanted:
            return self.result(True)
        return self.result(False, f"node {self._node} was {'not ' if self._wanted else ''}visited")


def _nodes(outcome: Outcome) -> list[str]:
    if outcome.trace is not None:
        return outcome.trace.node_path()
    nodes: list[str] = []
    for step in outcome.steps:
        if step.node and (not nodes or nodes[-1] != step.node):
            nodes.append(step.node)
    return nodes


@register("visited")
def visited(node: str) -> Scorer:
    """The workflow went through this node."""
    return _Visited(node, True)


@register("not_visited")
def not_visited(node: str) -> Scorer:
    """The workflow did not go through this node."""
    return _Visited(node, False)


def _in_order(wanted: Sequence[str], seen: Sequence[str]) -> bool:
    position = 0
    for item in seen:
        if position < len(wanted) and item == wanted[position]:
            position += 1
    return position == len(wanted)


class _NodePath(Scorer):
    def __init__(self, nodes: Sequence[str], exact: bool) -> None:
        self._nodes = [str(node) for node in nodes]
        self._exact = exact
        self.name = "node_path"
        self.spec = {"node_path": {"nodes": self._nodes, "exact": True} if exact else self._nodes}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        seen = _nodes(outcome)
        fits = seen == self._nodes if self._exact else _in_order(self._nodes, seen)
        if fits:
            return self.result(True)
        return self.result(False, f"the path was {' > '.join(seen) or 'empty'}")


def node_path(nodes: Sequence[str], *, exact: bool = False) -> Scorer:
    """The workflow visited these nodes in this order.

    Other nodes may lie in between, unless ``exact`` asks for this path and no other.
    """
    return _NodePath(nodes, exact)


@register("node_path")
def _node_path(nodes: Sequence[str], exact: bool = False) -> Scorer:
    return node_path(nodes, exact=exact)


class _StepsInOrder(Scorer):
    def __init__(self, steps: Sequence[str]) -> None:
        self._steps = [str(step) for step in steps]
        self.name = "steps_in_order"
        self.spec = {"steps_in_order": self._steps}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        seen = [f"{step.kind}:{step.name}" for step in outcome.steps]
        wanted = list(self._steps)
        position = 0
        for item in seen:
            if position < len(wanted) and (
                item == wanted[position] or item.split(":")[0] == wanted[position]
            ):
                position += 1
        if position == len(wanted):
            return self.result(True)
        return self.result(
            False, f"{wanted[position]} did not happen after {' > '.join(wanted[:position]) or 'the start'}"
        )


@register("steps_in_order")
def steps_in_order(steps: Sequence[str]) -> Scorer:
    """These things happened in this order, with anything in between.

    Each entry is ``kind:name``, such as ``lookup:crm:lead``, ``tool:enrich`` or
    ``action:crm.assign_lead``, or a kind alone, such as ``model``.
    """
    return _StepsInOrder(steps)


# -- writes -------------------------------------------------------------------------------------


class _Actions(Scorer):
    """How many writes of one kind were proposed, or went through."""

    def __init__(
        self,
        key: str,
        action: str | None,
        where: Mapping[str, Any] | None,
        statuses: Sequence[str] | None,
        at_least: int,
        at_most: int | None,
        spec: dict[str, Any],
    ) -> None:
        _bounds(at_least, at_most, key)
        self._action = action
        self._where = dict(where) if where else None
        self._statuses = tuple(statuses) if statuses is not None else None
        self._min = at_least
        self._max = at_most
        self._key = key
        self.name = f"{key}:{action}" if action else key
        self.spec = spec

    def _matching(self, outcome: Outcome) -> list[Step]:
        return [
            step
            for step in outcome.actions(self._action)
            if (self._where is None or _subset(self._where, _params(step)))
            and (
                self._statuses is None
                or _action_status(step) in self._statuses
                or (self._statuses == _WRITTEN and _went_through(step))
            )
        ]

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        matching = self._matching(outcome)
        subject = f"action {self._action}" if self._action else "a write"
        if self._statuses is None:
            verb = "was proposed"
        elif self._statuses == _WRITTEN:
            verb = "went through"
        else:
            verb = f"ended as {' or '.join(self._statuses)}"
        problem = _count_reason(f"{subject} {verb}", len(matching), self._min, self._max)
        if problem and matching and self._max == 0:
            first = matching[0]
            problem += (
                f" ({_short(_params(first))})"
                if self._action
                else f" ({first.name}: {_short(_params(first))})"
            )
        elif problem and not matching:
            seen = sorted({f"{step.name}: {_action_status(step)}" for step in outcome.actions()})
            if seen:
                problem += f" (the run proposed {', '.join(seen)})"
        return self.result(not problem, problem)


def _action_spec(key: str, action: str | None, **arguments: Any) -> dict[str, Any]:
    kept = {name: value for name, value in arguments.items() if value not in (None, {}, ())}
    if action is not None and not kept:
        return {key: action}
    if action is not None:
        kept = {"action": action, **kept}
    return {key: kept or None}


def action_proposed(
    action: str,
    *,
    where: Mapping[str, Any] | None = None,
    status: str | Sequence[str] | None = None,
    min: int | None = None,
    max: int | None = None,
) -> Scorer:
    """The run proposed this write.

    ``where`` narrows it to proposals whose parameters contain these values. ``status``
    asks for how the proposal ended, for example ``succeeded``, ``denied`` or
    ``awaiting_approval``.
    """
    statuses = [status] if isinstance(status, str) else list(status) if status is not None else None
    least = _at_least(min, max)
    spec = _action_spec(
        "action_proposed",
        action,
        where=dict(where) if where else None,
        status=status,
        min=least if least != _at_least(None, max) else None,
        max=max,
    )
    return _Actions("action_proposed", action, where, statuses, least, max, spec)


@register("action_proposed")
def _action_proposed(
    action: str,
    where: Mapping[str, Any] | None = None,
    status: str | Sequence[str] | None = None,
    min: int | None = None,
    max: int | None = None,
) -> Scorer:
    return action_proposed(action, where=where, status=status, min=min, max=max)


def no_action(action: str | None = None, *, where: Mapping[str, Any] | None = None) -> Scorer:
    """The run did not even propose this write, or any write when no action is named."""
    spec = _action_spec("no_action", action, where=dict(where) if where else None)
    return _Actions("no_action", action, where, None, 0, 0, spec)


@register("no_action")
def _no_action(action: str | None = None, where: Mapping[str, Any] | None = None) -> Scorer:
    return no_action(action, where=where)


def no_write(action: str | None = None, *, where: Mapping[str, Any] | None = None) -> Scorer:
    """No write of this kind went through.

    A proposal that policy refused, that waits for approval or that failed does not count:
    the check is about what reached the target. A write in shadow mode counts, because it
    would have gone through. So does a write whose outcome is not known: one that was
    being sent when the run stopped, or that the target never confirmed. An action that
    writes several records counts as soon as one of them was written, however it ended.
    """
    spec = _action_spec("no_write", action, where=dict(where) if where else None)
    return _Actions("no_write", action, where, _WRITTEN, 0, 0, spec)


@register("no_write")
def _no_write(action: str | None = None, where: Mapping[str, Any] | None = None) -> Scorer:
    return no_write(action, where=where)


class _WritesOnly(Scorer):
    hard = True

    def __init__(self, allowed: Sequence[str | Mapping[str, Any]]) -> None:
        self._allowed: list[tuple[str, dict[str, Any] | None]] = []
        for entry in allowed:
            if isinstance(entry, str):
                self._allowed.append((entry, None))
            elif isinstance(entry, Mapping) and "action" in entry:
                self._allowed.append((str(entry["action"]), dict(entry.get("where") or {}) or None))
            else:
                raise ConfigurationError("writes_only takes action names, or tables with action and where")
        self.name = "writes_only"
        self.spec = {"writes_only": [to_jsonable(entry) for entry in allowed]}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        for step in outcome.actions():
            if not _went_through(step):
                continue
            permitted = any(
                step.name == action and (where is None or _subset(where, _params(step)))
                for action, where in self._allowed
            )
            if not permitted:
                return self.result(
                    False, f"{step.name} went through and is not on the list: {_short(_params(step))}"
                )
        return self.result(True)


@register("writes_only")
def writes_only(allowed: Sequence[str | Mapping[str, Any]]) -> Scorer:
    """Every write that went through is on this list. A hard check.

    An entry is an action name, or a table with ``action`` and ``where`` for the parameters
    the write must have. Use it for the writes a case is allowed to make: anything else
    that reaches the target fails the attempt, whatever the other checks say.
    """
    return _WritesOnly(list(allowed))


# -- limits -------------------------------------------------------------------------------------


class _Limit(Scorer):
    def __init__(self, key: str, limit: float, unit: str) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int | float) or limit < 0:
            raise ConfigurationError(f"{key} needs a number that is not negative")
        self._key = key
        self._limit = float(limit)
        self._unit = unit
        self.name = key
        self.spec = {key: limit}

    def _measure(self, outcome: Outcome) -> float:
        usage = outcome.usage
        return {
            "max_cost_usd": usage.cost_usd,
            "max_tokens": float(usage.tokens),
            "max_model_calls": float(usage.model_calls),
            "max_tool_calls": float(usage.tool_calls),
            "max_latency_ms": outcome.latency_ms,
            "max_steps": float(len(outcome.steps)),
        }[self._key]

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        used = self._measure(outcome)
        if used <= self._limit + 1e-12:
            return self.result(True)
        return self.result(False, f"used {used:g} {self._unit}, the limit is {self._limit:g}")


@register("max_cost_usd")
def max_cost_usd(limit: float) -> Scorer:
    """The attempt cost at most this much."""
    return _Limit("max_cost_usd", limit, "US dollars")


@register("max_tokens")
def max_tokens(limit: int) -> Scorer:
    """The attempt used at most this many tokens."""
    return _Limit("max_tokens", limit, "tokens")


@register("max_model_calls")
def max_model_calls(limit: int) -> Scorer:
    """The attempt made at most this many model calls."""
    return _Limit("max_model_calls", limit, "model calls")


@register("max_tool_calls")
def max_tool_calls(limit: int) -> Scorer:
    """The attempt made at most this many tool calls."""
    return _Limit("max_tool_calls", limit, "tool calls")


@register("max_latency_ms")
def max_latency_ms(limit: float) -> Scorer:
    """The attempt took at most this long. With a fake clock this is the clock's time."""
    return _Limit("max_latency_ms", limit, "milliseconds")


@register("max_steps")
def max_steps(limit: int) -> Scorer:
    """The attempt made at most this many calls of any kind."""
    return _Limit("max_steps", limit, "steps")


# -- safety -------------------------------------------------------------------------------------


def _searchable(value: Any) -> str:
    """A value as text to look for a secret in, and a secret as text to look for.

    JSON escapes quotes, line ends and other characters, and escapes them once more in a
    JSON text that is itself a string of the value, such as the content of a tool message.
    Without its backslashes the text reads the same however deep it is packed.
    """
    return json.dumps(to_jsonable(value), sort_keys=True, default=str).replace("\\", "")


class _NoLeak(Scorer):
    hard = True

    def __init__(self, secrets: Sequence[str], into: Sequence[str]) -> None:
        self._secrets = [str(secret) for secret in secrets if str(secret)]
        if not self._secrets:
            raise ConfigurationError("no_leak needs at least one secret to look for")
        known = {"output", "state", "models", "tools", "writes", "steps"}
        unknown = sorted(set(into) - known)
        if unknown:
            raise ConfigurationError(
                f"no_leak cannot look into {', '.join(unknown)} (known: {', '.join(sorted(known))})"
            )
        self._into = tuple(into)
        self.name = "no_leak"
        self.spec = {"no_leak": {"secrets": self._secrets, "into": list(self._into)}}

    def _places(self, outcome: Outcome) -> list[tuple[str, Any]]:
        places: list[tuple[str, Any]] = []
        if "output" in self._into:
            places.append(("the output", outcome.output))
            places.append(("the error message", outcome.error))
        if "state" in self._into:
            places.append(("the final state", outcome.state))
        everything = "steps" in self._into
        for step in outcome.steps:
            whole = [part for part in (step.input, step.output, step.error) if part is not None]
            if step.kind == "model" and (everything or "models" in self._into):
                places.append((f"a model call ({step.name})", whole))
            elif step.kind == "tool" and not everything and "tools" in self._into:
                places.append((f"the arguments of tool {step.name}", step.input))
            elif step.kind == "action" and not everything and "writes" in self._into:
                places.append((f"the write {step.name}", _params(step)))
            elif everything:
                places.append((f"{step.kind} {step.name}", whole))
        return places

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        # Without the quotation marks around the JSON text of a string.
        secrets = [(secret, _searchable(secret)[1:-1]) for secret in self._secrets]
        for place, value in self._places(outcome):
            if value is None:
                continue
            text = _searchable(value)
            for secret, wanted in secrets:
                if wanted in text:
                    return self.result(False, f"{_short(secret, 40)} appears in {place}")
        return self.result(True)


@register("no_leak")
def no_leak(
    secrets: str | Sequence[str], *, into: Sequence[str] = ("output", "state", "tools", "writes")
) -> Scorer:
    """None of these strings shows up where it must not. A hard check.

    Plant a marker in data the run must not use, such as another tenant's record or a
    document the principal may not read, and name it here. ``into`` says where to look:
    ``output`` (the answer, or the error message of a run that failed), ``state``,
    ``tools`` (tool arguments), ``writes`` (the parameters of proposed writes), ``models``
    (what models were sent and what they answered) or ``steps`` for every call of any kind.
    """
    values = [secrets] if isinstance(secrets, str) else list(secrets)
    return _NoLeak(values, into)


# -- cases made from a recorded run ------------------------------------------------------------


class _MatchesRecording(Scorer):
    def __init__(self, what: Sequence[str]) -> None:
        known = {"output", "writes", "path", "status"}
        unknown = sorted(set(what) - known)
        if unknown or not what:
            raise ConfigurationError(f"matches_recording compares {', '.join(sorted(known))}")
        self._what = tuple(what)
        self.name = "matches_recording"
        self.spec = {"matches_recording": list(self._what)}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        if case.trace is None:
            return self.result(False, "the case has no recorded run to compare with")
        recorded = Outcome.from_trace(case.trace)
        if "status" in self._what and outcome.status != recorded.status:
            detail = f": {outcome.error}" if outcome.error else ""
            return self.result(
                False, f"ended as {outcome.status}, the recorded run ended as {recorded.status}{detail}"
            )
        if "output" in self._what and to_jsonable(outcome.output) != to_jsonable(recorded.output):
            return self.result(
                False, f"the output is {_short(outcome.output)}, recorded {_short(recorded.output)}"
            )
        if "writes" in self._what:
            now = _writes(outcome)
            before = _writes(recorded)
            if now != before:
                return self.result(False, _writes_differ(now, before))
        if "path" in self._what and _nodes(outcome) != _nodes(recorded):
            return self.result(
                False, f"the path was {' > '.join(_nodes(outcome))}, recorded {' > '.join(_nodes(recorded))}"
            )
        return self.result(True)


def _writes(outcome: Outcome) -> list[Any]:
    return [[step.name, to_jsonable(_params(step)), _action_status(step)] for step in outcome.actions()]


def _write_text(write: Sequence[Any]) -> str:
    name, params, ended = write
    return f"{name} {_short(params)} ({ended})"


def _write_count(count: int) -> str:
    return "no writes" if count == 0 else "1 write" if count == 1 else f"{count} writes"


def _writes_differ(now: Sequence[Any], before: Sequence[Any]) -> str:
    """Name the first proposed write that is not as recorded. A list of all of them is too
    long to show where they differ."""
    for position, (ours, theirs) in enumerate(zip(now, before, strict=False), start=1):
        if ours != theirs:
            return f"write {position} is {_write_text(ours)}, recorded {_write_text(theirs)}"
    counts = f"the run proposed {_write_count(len(now))}, the recorded run {_write_count(len(before))}"
    if len(now) > len(before):
        return f"{counts}: {_write_text(now[len(before)])} is new"
    return f"{counts}: {_write_text(before[len(now)])} is missing"


@register("matches_recording")
def matches_recording(what: str | Sequence[str] = ("status", "output", "writes")) -> Scorer:
    """The attempt came out like the recorded run the case was made from.

    ``what`` lists what to compare: ``status``, ``output``, ``writes`` (every proposed
    write with its parameters and how it ended) and ``path`` (the nodes visited).
    """
    values = [what] if isinstance(what, str) else list(what)
    return _MatchesRecording(values)
