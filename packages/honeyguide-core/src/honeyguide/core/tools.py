"""Tools: typed functions a model may call.

A tool's arguments are validated against a pydantic model before the function runs, and
the result is labelled with the tool's trust level so the runtime knows what kind of data
entered the model's context. Tools read and compute. Anything that changes an external
system is an action, not a tool.

A tool may be an async function or a plain one. A plain function runs in a worker thread,
so a slow one does not hold up the other runs of the process.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import weakref
from collections.abc import Callable, Mapping
from typing import Annotated, Any, get_args, get_origin, get_type_hints, overload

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


_SCHEMAS: weakref.WeakKeyDictionary[type[BaseModel], dict[str, Any]] = weakref.WeakKeyDictionary()


def _schema_of(model: type[BaseModel]) -> dict[str, Any]:
    """The cleaned JSON schema of ``model``, as a fresh copy.

    Pydantic builds a schema anew on every call, which costs more than a whole journal
    write, and an agent asks for its schemas on every turn. So each class's schema is built
    once, and callers get a copy they may change.
    """
    schema = _SCHEMAS.get(model)
    if schema is None:
        schema = _SCHEMAS[model] = _clean_schema(model.model_json_schema())
    return copy.deepcopy(schema)


def _type_hints(fn: Callable[..., Any], *, extras: bool = False) -> dict[str, Any]:
    """The type hints of a function, or of the ``__call__`` of a callable object.

    ``extras`` keeps what ``Annotated`` adds to a type, such as a description or a limit.
    """
    target = fn if inspect.isroutine(fn) or hasattr(fn, "__wrapped__") else type(fn).__call__
    try:
        return get_type_hints(target, include_extras=extras)
    except Exception:
        return {}


class Tool:
    """A callable tool with a validated argument schema."""

    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        trust: TrustLevel | str = TrustLevel.EXTERNAL,
        retry: RetryPolicy | None = None,
        timeout: float | None = 30.0,
        idempotent: bool = True,
    ) -> None:
        if not callable(fn):
            raise ConfigurationError(f"a tool must be a function, not {fn!r}")
        self.fn = fn
        # An object whose __call__ is async counts as an async function.
        self._is_async = inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)
        self.name = name or getattr(fn, "__name__", type(fn).__name__)
        self.description = (description or inspect.getdoc(fn) or "").strip()
        self.trust = TrustLevel.parse(trust)
        self.retry = retry or RetryPolicy()
        self.timeout = timeout
        self.idempotent = idempotent
        self.params_model, self._single_model = self._build_params_model(fn, self.name)
        self.result_adapter: TypeAdapter[Any] = TypeAdapter(_type_hints(fn).get("return", Any))

    @staticmethod
    def _build_params_model(fn: Callable[..., Any], name: str) -> tuple[type[BaseModel], bool]:
        signature = inspect.signature(fn)
        hints = _type_hints(fn, extras=True)
        params = [
            p for p in signature.parameters.values() if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
        if len(params) == 1:
            annotation = hints.get(params[0].name)
            if get_origin(annotation) is Annotated:
                annotation = get_args(annotation)[0]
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
            parameters=_schema_of(self.params_model),
        )

    def fingerprint_data(self) -> Any:
        """What an agent's code hash records for this tool: its spec.

        A tool whose spec comes from elsewhere, such as an MCP server, records only its name,
        so that a change made on the server does not count as a change of the workflow's code.
        """
        return self.spec().model_dump()

    def validate_arguments(self, arguments: Mapping[str, Any]) -> BaseModel:
        try:
            return self.params_model.model_validate(dict(arguments))
        except Exception as exc:
            raise ValidationFailedError(f"invalid arguments for tool {self.name!r}: {exc}") from exc

    async def invoke(self, validated: BaseModel) -> Any:
        """Run the tool with already-validated arguments.

        A plain function runs in a worker thread. When its timeout is reached the call is
        abandoned, but the thread cannot be stopped and runs to its end.
        """
        args, kwargs = self.call_arguments(validated)
        if self._is_async:
            return await self.fn(*args, **kwargs)
        return await asyncio.to_thread(self.fn, *args, **kwargs)

    def call_arguments(self, validated: BaseModel) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """What the function is called with, positional and by name, from validated arguments."""
        if self._single_model:
            return (validated,), {}
        return (), {name: getattr(validated, name) for name in type(validated).model_fields}

    def __repr__(self) -> str:
        return f"<tool {self.name}>"


@overload
def tool(fn: Callable[..., Any], /) -> Tool: ...


@overload
def tool(
    *,
    name: str | None = None,
    description: str | None = None,
    trust: TrustLevel | str = TrustLevel.EXTERNAL,
    retry: RetryPolicy | None = None,
    timeout: float | None = 30.0,
    idempotent: bool = True,
) -> Callable[[Callable[..., Any]], Tool]: ...


def tool(
    fn: Callable[..., Any] | None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    trust: TrustLevel | str = TrustLevel.EXTERNAL,
    retry: RetryPolicy | None = None,
    timeout: float | None = 30.0,
    idempotent: bool = True,
) -> Tool | Callable[[Callable[..., Any]], Tool]:
    """Turn a function into a :class:`Tool`.

    The function may be async or plain; a plain one runs in a worker thread. An agent also
    takes a function without this decorator and makes it a tool with the defaults below.
    The argument schema comes from the type hints and the description from the docstring.
    ``trust`` says how far the tool's *output* can be trusted. The default is
    ``EXTERNAL``: assume a tool returns content an attacker could have written, unless you
    know it only computes over trusted data.
    """

    def wrap(inner: Callable[..., Any]) -> Tool:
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
