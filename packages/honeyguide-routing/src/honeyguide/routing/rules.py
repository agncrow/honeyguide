"""Deterministic rules: answer a request with code when no model is needed.

Some requests have an answer that plain code can give: a lead from a free mail domain is
not an enterprise account, an empty document has no summary. A rule answers those before
any model is chosen. It costs nothing, takes no time and always gives the same answer.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from honeyguide.core.canonical import to_jsonable
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.jsonschema import extract_json, schema_errors
from honeyguide.core.llm import ModelRequest, ModelResponse, RouteInfo

__all__ = ["Rule", "RuleFunction", "RuleResult"]

RuleResult = ModelResponse | str | Mapping[str, Any] | BaseModel | None
"""What a rule returns: an answer as text, as structured data or as a whole response, or
``None`` when the rule has nothing to say about this request."""

RuleFunction = Callable[[ModelRequest], "RuleResult | Awaitable[RuleResult]"]


@dataclass(frozen=True)
class Rule:
    """A named function that may answer a request without a model."""

    name: str
    answer: RuleFunction
    task_types: frozenset[str] = frozenset()
    """The task types the rule is asked about. Empty means all of them."""

    def applies_to(self, task_type: str) -> bool:
        return not self.task_types or task_type in self.task_types

    async def run(self, request: ModelRequest) -> ModelResponse | None:
        """Ask the rule. Returns its answer as a response, or ``None``."""
        result = self.answer(request)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return None
        return _as_response(self.name, result, request)


def _as_response(name: str, result: RuleResult, request: ModelRequest) -> ModelResponse:
    if isinstance(result, ModelResponse):
        response = result
    elif isinstance(result, str):
        response = ModelResponse(content=result)
    else:
        value = to_jsonable(result)
        response = ModelResponse(content=json.dumps(value, sort_keys=True), parsed=value)
    parsed = response.parsed
    if request.response_schema is not None and not response.tool_calls:
        if parsed is None:
            try:
                parsed = extract_json(response.content)
            except ValueError as exc:
                raise ConfigurationError(
                    f"rule {name!r} answered with text, but the request asks for JSON that fits a schema"
                ) from exc
        errors = schema_errors(parsed, request.response_schema)
        if errors:
            raise ConfigurationError(
                f"rule {name!r} returned an answer that does not fit the request's schema: "
                + "; ".join(errors[:5])
            )
    return response.model_copy(
        update={
            "parsed": parsed,
            "model": "",
            "provider": "rule",
            "cost_usd": 0.0,
            "route": RouteInfo(rule=name),
        }
    )
