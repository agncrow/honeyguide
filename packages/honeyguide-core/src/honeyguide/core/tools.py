"""Tools: typed functions a model may call.

A tool's arguments are validated against a pydantic model before the function runs, and
the result is labelled with the tool's trust level so the runtime knows what kind of data
entered the model's context. Tools read and compute. Anything that changes an external
system is an action, not a tool.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, get_type_hints, overload

from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model

from .errors import ConfigurationError, ValidationFailedError
from .llm import ToolSpec
from .provenance import TrustLevel
from .step import RetryPolicy

__all__ = ["Tool", "tool"]


def _clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop pydantic's ``title`` noise so tool schemas stay small."""

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    cleaned: dict[str, Any] = strip(schema)
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


class Tool:
    """A callable tool with a validated argument schema."""

    def __init__(
        self,
        fn: Callable[..., Awaitable[Any]],
        *,
        name: str | None = None,
        description: str | None = None,
        trust: TrustLevel | str = TrustLevel.EXTERNAL,
        retry: RetryPolicy | None = None,
        timeout: float | None = 30.0,
        idempotent: bool = True,
    ) -> None:
        if not inspect.iscoroutinefunction(fn):
            raise ConfigurationError(f"tool {getattr(fn, '__name__', fn)!r} must be an async function")
        self.fn = fn
        self.name = name or fn.__name__
        self.description = (description or inspect.getdoc(fn) or "").strip()
        self.trust = TrustLevel.parse(trust)
        self.retry = retry or RetryPolicy()
        self.timeout = timeout
        self.idempotent = idempotent
        self.params_model, self._single_model = self._build_params_model(fn, self.name)
        try:
            hints = get_type_hints(fn)
        except Exception:
            hints = {}
        self.result_adapter: TypeAdapter[Any] = TypeAdapter(hints.get("return", Any))

    @staticmethod
    def _build_params_model(fn: Callable[..., Any], name: str) -> tuple[type[BaseModel], bool]:
        signature = inspect.signature(fn)
        try:
            hints = get_type_hints(fn)
        except Exception:
            hints = {}
        params = [
            p for p in signature.parameters.values() if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
        if len(params) == 1:
            annotation = hints.get(params[0].name)
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                return annotation, True
        fields: dict[str, Any] = {}
        for param in params:
            annotation = hints.get(param.name, Any)
            default = ... if param.default is inspect.Parameter.empty else param.default
            fields[param.name] = (annotation, default)
        model = create_model(f"{name}_params", __config__=ConfigDict(extra="forbid"), **fields)
        return model, False

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters=_clean_schema(self.params_model.model_json_schema()),
        )

    def validate_arguments(self, arguments: Mapping[str, Any]) -> BaseModel:
        try:
            return self.params_model.model_validate(dict(arguments))
        except Exception as exc:
            raise ValidationFailedError(f"invalid arguments for tool {self.name!r}: {exc}") from exc

    async def invoke(self, validated: BaseModel) -> Any:
        """Run the tool with already-validated arguments."""
        if self._single_model:
            return await self.fn(validated)
        kwargs = {name: getattr(validated, name) for name in type(validated).model_fields}
        return await self.fn(**kwargs)

    def __repr__(self) -> str:
        return f"<tool {self.name}>"


@overload
def tool(fn: Callable[..., Awaitable[Any]], /) -> Tool: ...


@overload
def tool(
    *,
    name: str | None = None,
    description: str | None = None,
    trust: TrustLevel | str = TrustLevel.EXTERNAL,
    retry: RetryPolicy | None = None,
    timeout: float | None = 30.0,
    idempotent: bool = True,
) -> Callable[[Callable[..., Awaitable[Any]]], Tool]: ...


def tool(
    fn: Callable[..., Awaitable[Any]] | None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    trust: TrustLevel | str = TrustLevel.EXTERNAL,
    retry: RetryPolicy | None = None,
    timeout: float | None = 30.0,
    idempotent: bool = True,
) -> Tool | Callable[[Callable[..., Awaitable[Any]]], Tool]:
    """Turn an async function into a :class:`Tool`.

    The argument schema comes from the type hints and the description from the docstring.
    ``trust`` says how far the tool's *output* can be trusted. The default is
    ``EXTERNAL``: assume a tool returns content an attacker could have written, unless you
    know it only computes over trusted data.
    """

    def wrap(inner: Callable[..., Awaitable[Any]]) -> Tool:
        return Tool(
            inner,
            name=name,
            description=description,
            trust=trust,
            retry=retry,
            timeout=timeout,
            idempotent=idempotent,
        )

    if fn is not None:
        return wrap(fn)
    return wrap
