"""LangChain and LangGraph tools behind Honeyguide's safe actions.

Keep the agent you have, in LangGraph or LangChain, and put the tools that change things
behind policy, a person's approval of the exact call, calls made once and the ledger::

    from langchain.agents import create_agent

    from honeyguide.actions import SafeActions

    safe = SafeActions()
    agent = create_agent(model, tools=[find_order, safe.tool(refund_order)])

:meth:`SafeActions.tool <honeyguide.actions.SafeActions.tool>` takes a LangChain tool (a
function decorated with ``@tool``, a ``StructuredTool`` or any ``BaseTool``) and returns a
:class:`GovernedTool`: a LangChain tool with the same name, description and arguments.
When the model calls it, the call becomes an action. A call that was made answers with
what the tool returned. A call that waits for a person answers that it waits, and the
model can ask again with the same arguments to learn how it ended; with
``interrupt=True`` the LangGraph graph pauses instead, until a person has decided. A call
that policy refused answers as an error, so the agent goes on and can tell the person.

The same call, with the same arguments in the same LangGraph thread, is one action. A
graph that runs a tool node again, after an interrupt or a crash, gets the answer of the
call that was made and does not make it a second time.

A governed tool may be made long after the model asked for it, by another process, so it
gets only the arguments the model gave: tools that take LangGraph state, the store or the
tool runtime are refused.

Needs LangChain: ``pip install "honeyguide-actions[langchain]"``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import PrivateAttr, ValidationError

from honeyguide.core.actions import ActionResult, ActionStatus, RiskClass
from honeyguide.core.canonical import to_jsonable
from honeyguide.core.errors import ConfigurationError, HoneyguideError, PermanentError

from .safe import _CALLER_LOOP, Lookup, SafeActions, _Registered, describe, run_where_called

try:
    from langchain_core.messages import ToolMessage
    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import BaseTool, StructuredTool, ToolException
    from langchain_core.utils.function_calling import convert_to_openai_tool
except ImportError as exc:  # pragma: no cover - depends on the installed extras
    raise ImportError(
        'honeyguide.actions.langchain needs LangChain: pip install "honeyguide-actions[langchain]"'
    ) from exc

__all__ = ["GovernedTool", "govern"]

_GOVERNED = "A person may have to approve a call before it is made, and the same call is made once."

# What a waiting call answers is not an error: the agent goes on and says that it waits.
_WAITING = (ActionStatus.AWAITING_APPROVAL, ActionStatus.PENDING_RETRY, ActionStatus.SHADOWED)


def _text(content: Any) -> str:
    """The text of a tool message's content, which may be a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content
        ).strip()
    return str(content)


def _thread(config: RunnableConfig | None) -> str | None:
    """The LangGraph thread a call belongs to, if any."""
    configurable = (config or {}).get("configurable") or {}
    thread = configurable.get("thread_id")
    return str(thread) if thread is not None else None


# LangChain gives a tool the id of its call only on the way to ``_run``: it comes along under
# this name, which no tool argument can have.
_CALL_ID = "__honeyguide_tool_call_id__"


def _call_id(kwargs: dict[str, Any], config: RunnableConfig | None) -> str | None:
    """The id of the tool call being run, from LangChain or from LangGraph's tool node."""
    call = kwargs.pop(_CALL_ID, None)
    if call is None:
        call = ((config or {}).get("metadata") or {}).get("lc_tool_call_id")
    return str(call) if call is not None else None


class GovernedTool(BaseTool):
    """A LangChain tool whose calls go through Honeyguide's action plane.

    :meth:`SafeActions.tool <honeyguide.actions.SafeActions.tool>` makes them from LangChain
    tools. Give it to a LangGraph or LangChain agent like any tool.
    """

    handle_tool_error: Any = True
    """A call that was refused answers the model as an error instead of raising."""

    _safe: SafeActions = PrivateAttr()
    _entry: _Registered = PrivateAttr()
    _wrapped: BaseTool = PrivateAttr()
    _pause: bool = PrivateAttr(default=False)

    @property
    def wrapped(self) -> BaseTool:
        """The tool this one governs. Calling it directly bypasses the action plane."""
        return self._wrapped

    @property
    def action(self) -> str:
        """The name of the action, as approvals and the ledger show it."""
        return self._entry.action

    def _to_args_and_kwargs(
        self, tool_input: str | dict[str, Any], tool_call_id: str | None = None
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        args, kwargs = super()._to_args_and_kwargs(tool_input, tool_call_id)
        if tool_call_id is not None:
            kwargs = {**kwargs, _CALL_ID: tool_call_id}
        return args, kwargs

    def _run(
        self,
        *args: Any,
        config: RunnableConfig,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        call = _call_id(kwargs, config)
        arguments = self._arguments(args, kwargs)
        scope = self._safe._scope_for(config)
        thread = _thread(config)

        def ask() -> ActionResult:
            return self._safe._propose_sync(self._entry, arguments, scope=scope, thread=thread, call=call)

        result = self._ask(ask)
        if self._pause:
            interrupt = _interrupt()
            while result.status is ActionStatus.AWAITING_APPROVAL:
                interrupt(self._question(result))
                result = self._ask(ask)
        return self._answer(result)

    async def _arun(
        self,
        *args: Any,
        config: RunnableConfig,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        call = _call_id(kwargs, config)
        arguments = self._arguments(args, kwargs)
        scope = self._safe._scope_for(config)
        thread = _thread(config)

        async def ask() -> ActionResult:
            try:
                return await self._safe._propose_async(
                    self._entry, arguments, scope=scope, thread=thread, call=call
                )
            except HoneyguideError as exc:
                raise ToolException(f"Not done: {exc}") from exc

        result = await ask()
        if self._pause:
            interrupt = _interrupt()
            while result.status is ActionStatus.AWAITING_APPROVAL:
                interrupt(self._question(result))
                result = await ask()
        return self._answer(result)

    def _arguments(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if args:
            raise ToolException(f"Not done: {self.name} takes its arguments by name")
        return to_jsonable(kwargs)  # type: ignore[no-any-return]

    @staticmethod
    def _ask(ask: Callable[[], ActionResult]) -> ActionResult:
        try:
            return ask()
        except HoneyguideError as exc:
            raise ToolException(f"Not done: {exc}") from exc

    def _question(self, result: ActionResult) -> dict[str, Any]:
        """What the graph's interrupt carries: the request a person has to decide."""
        return {
            "honeyguide": "approval",
            "approval_id": result.approval_id,
            "action_id": result.action_id,
            "action": result.action,
            "tool": self.name,
            "change": result.diff.describe() if result.diff is not None else "",
            "reasons": list(result.reasons),
            "message": (
                f"{self.name} waits for a person's approval of this exact call (approval {result.approval_id}). "
                "Resume the graph once it is decided."
            ),
        }

    def _answer(self, result: ActionResult) -> Any:
        """What the model gets: the tool's answer, or where the call stands."""
        artifact = self.response_format == "content_and_artifact"
        if result.status is ActionStatus.SUCCEEDED:
            output = result.output
            if artifact:
                if isinstance(output, dict):
                    return output.get("content", ""), output.get("artifact")
                return output, None
            return output
        text = describe(result)
        if result.status in _WAITING:
            return (text, None) if artifact else text
        raise ToolException(text)


def _interrupt() -> Callable[[Any], Any]:
    try:
        from langgraph.types import interrupt
    except ImportError as exc:
        raise ConfigurationError(
            "interrupt=True pauses a LangGraph graph, so it needs LangGraph installed"
        ) from exc
    return interrupt


def _fields(schema: Any) -> set[str]:
    """The argument names of a tool schema: a JSON Schema or a pydantic model."""
    if schema is None:
        return set()
    if isinstance(schema, dict):
        return set(schema.get("properties") or {})
    return set(getattr(schema, "model_fields", None) or getattr(schema, "__fields__", None) or {})


def _arguments_of(tool: BaseTool) -> set[str]:
    """Every argument of a tool, those that LangChain fills in included."""
    return _fields(tool.args_schema) | set(tool.args)


def _injected(tool: BaseTool) -> set[str]:
    """The arguments of a tool that the model does not give, such as LangGraph state."""
    return _arguments_of(tool) - _fields(tool.tool_call_schema)


def govern(
    safe: SafeActions,
    tool: BaseTool,
    *,
    name: str | None = None,
    description: str | None = None,
    risk: RiskClass | str | int = RiskClass.HIGH,
    key: Callable[[dict[str, Any]], str] | None = None,
    key_argument: str | None = None,
    lookup: Lookup | None = None,
    approvers: Sequence[str] = (),
    approval_timeout: float | None = None,
    interrupt: bool = False,
) -> GovernedTool:
    """Put a LangChain tool behind ``safe``. :meth:`SafeActions.tool` calls this; the options are its."""
    if not isinstance(tool, BaseTool):
        raise ConfigurationError(f"govern takes a LangChain tool, not {tool!r}")
    if isinstance(tool, GovernedTool):
        raise ConfigurationError(f"{tool.name} is governed already")
    injected = _injected(tool)
    if key_argument is not None:
        if key_argument not in _arguments_of(tool):
            raise ConfigurationError(f"{tool.name} has no argument {key_argument!r} for the key")
        injected.discard(key_argument)
    if injected:
        raise ConfigurationError(
            f"{tool.name} takes {', '.join(sorted(injected))}, which the model does not give. A governed tool "
            "may run later, after an approval and in another process, so it gets only the model's arguments"
        )
    schema: dict[str, Any] = convert_to_openai_tool(tool)["function"].get("parameters") or {
        "type": "object",
        "properties": {},
    }
    if key_argument is not None and key_argument in schema.get("properties", {}):
        schema = dict(schema)
        schema["properties"] = {k: v for k, v in schema["properties"].items() if k != key_argument}
        required = [field for field in schema.get("required", []) if field != key_argument]
        if required:
            schema["required"] = required
        else:
            schema.pop("required", None)
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    async_only = isinstance(tool, StructuredTool) and tool.func is None

    async def make(arguments: dict[str, Any], idempotency_key: str | None) -> Any:
        values = dict(arguments)
        if key_argument is not None:
            values[key_argument] = idempotency_key
        call = {"type": "tool_call", "name": tool.name, "args": values, "id": idempotency_key or "honeyguide"}
        try:
            if _CALLER_LOOP.get() is not None or async_only:
                message = await run_where_called(tool.ainvoke(call))
            else:
                message = await asyncio.to_thread(tool.invoke, call)
        except (ToolException, ValidationError) as exc:
            raise PermanentError(f"{tool.name} refused the call: {str(exc)[:300]}") from exc
        if not isinstance(message, ToolMessage):
            return message  # a tool that answers with something else, kept as it came
        if message.status == "error":
            raise PermanentError(f"{tool.name} reported an error: {_text(message.content)[:300]}")
        if tool.response_format == "content_and_artifact":
            return {"content": message.content, "artifact": to_jsonable(message.artifact)}
        return message.content

    entry = safe._register(
        origin=tool,
        operation=tool.name,
        description=(description or tool.description).strip(),
        input_schema=schema,
        make=make,
        name=name,
        risk=risk,
        key=key,
        passes_key=key_argument is not None,
        lookup=lookup,
        approvers=approvers,
        approval_timeout=approval_timeout,
    )
    about = (description or tool.description).strip()
    governed = GovernedTool(
        name=tool.name,
        description=f"{about}\n\n{_GOVERNED}" if about else _GOVERNED,
        args_schema=schema,
        return_direct=tool.return_direct,
        response_format=tool.response_format,
        tags=tool.tags,
        metadata=tool.metadata,
    )
    governed._safe = safe
    governed._entry = entry
    governed._wrapped = tool
    governed._pause = interrupt
    return governed
