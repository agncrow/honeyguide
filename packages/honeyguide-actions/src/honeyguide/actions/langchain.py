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

A ``ToolException`` that the tool raises on its own says that the call was not made, and so
does a ``ToolMessage`` with the status ``error``. Raised because of another error, such as a
timeout, it leaves open whether the call was made, as every other error does.

A governed call may be made long after the model asked for it, by another process, so the
tool gets only the arguments the model gave, and only its answer counts. A tool that needs
LangGraph state, the store, the tool runtime or the run's config, that answers with a
``Command`` or that calls ``interrupt()`` itself is refused when it is wrapped.

Needs LangChain: ``pip install "honeyguide-actions[langchain]"``.
"""

from __future__ import annotations

import functools
import inspect
import logging
import sys
import typing
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import PrivateAttr

from honeyguide.core.actions import ActionResult, ActionStatus, RiskClass
from honeyguide.core.errors import (
    ConfigurationError,
    HoneyguideError,
    PermanentError,
    UncertainOutcomeError,
)

from .safe import (
    EXAMPLE_KEY,
    ArgumentCheck,
    Calls,
    Lookup,
    SafeActions,
    _Registered,
    argument_check,
    describe,
    without,
)

try:
    from langchain_core.messages import ToolMessage
    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import BaseTool, InjectedToolArg, StructuredTool, Tool, ToolException
    from langchain_core.utils.function_calling import convert_to_openai_tool
except ImportError as exc:  # pragma: no cover - depends on the installed extras
    raise ImportError(
        'honeyguide.actions.langchain needs LangChain: pip install "honeyguide-actions[langchain]"'
    ) from exc

__all__ = ["GovernedTool", "govern"]

log = logging.getLogger("honeyguide.actions.safe")

_GOVERNED = "A person may have to approve a call before it is made, and the same call is made once."

# What a waiting call answers is not an error: the agent goes on and says that it waits.
_WAITING = (ActionStatus.AWAITING_APPROVAL, ActionStatus.PENDING_RETRY, ActionStatus.SHADOWED)

# The fields of a tool that say how it is shown, and not what it does.
_LOOKS = frozenset(
    {
        "name",
        "description",
        "args_schema",
        "callbacks",
        "extras",
        "handle_tool_error",
        "handle_validation_error",
        "metadata",
        "response_format",
        "return_direct",
        "tags",
        "verbose",
    }
)


def _text(content: Any) -> str:
    """The text of a tool message's content, which may be a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content
        ).strip()
    return str(content)


@dataclass(frozen=True)
class _ToolCall:
    """A call on its way from LangChain to ``_run``: the arguments, and the id of the tool call."""

    arguments: dict[str, Any]
    id: str | None


def _call_id(call: _ToolCall, config: RunnableConfig | None) -> str | None:
    """The id of the tool call being run, from LangChain or from LangGraph's tool node."""
    found = call.id if call.id is not None else ((config or {}).get("metadata") or {}).get("lc_tool_call_id")
    return str(found) if found is not None else None


def _thread(config: RunnableConfig | None) -> str | None:
    """The LangGraph thread a call belongs to, if any."""
    configurable = (config or {}).get("configurable") or {}
    thread = configurable.get("thread_id")
    return str(thread) if thread is not None else None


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
        if isinstance(tool_input, str):
            # LangChain lets a tool with one argument be called with just that.
            names = list(self.args)
            if not names:
                raise ToolException(f"Not done: {self.name} takes no arguments")
            tool_input = {names[0]: tool_input}
        # As one object, so that an argument named "config" is not taken for LangChain's.
        return (_ToolCall(dict(tool_input), tool_call_id),), {}

    def _run(
        self,
        *args: Any,
        config: RunnableConfig,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        call = self._call(args, kwargs)
        scope = self._safe._scope_for(config)

        def ask() -> ActionResult:
            try:
                return self._safe._propose_sync(
                    self._entry,
                    call.arguments,
                    scope=scope,
                    thread=_thread(config),
                    call=_call_id(call, config),
                )
            except HoneyguideError as exc:
                raise self._refusal(exc) from exc

        result = ask()
        while self._pause and result.status is ActionStatus.AWAITING_APPROVAL:
            self._interrupt(result)
            result = ask()
        return self._answer(result)

    async def _arun(
        self,
        *args: Any,
        config: RunnableConfig,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        call = self._call(args, kwargs)
        scope = self._safe._scope_for(config)

        async def ask() -> ActionResult:
            try:
                return await self._safe._propose_async(
                    self._entry,
                    call.arguments,
                    scope=scope,
                    thread=_thread(config),
                    call=_call_id(call, config),
                )
            except HoneyguideError as exc:
                raise self._refusal(exc) from exc

        result = await ask()
        while self._pause and result.status is ActionStatus.AWAITING_APPROVAL:
            self._interrupt(result)
            result = await ask()
        return self._answer(result)

    def _call(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _ToolCall:
        if len(args) == 1 and isinstance(args[0], _ToolCall):
            return args[0]
        if args:
            raise ToolException(f"Not done: {self.name} takes its arguments by name")
        return _ToolCall(kwargs, None)  # called directly, and not by LangChain

    @staticmethod
    def _refusal(exc: HoneyguideError) -> Exception:
        """What an error becomes: the model hears of one it can do something about, or tell its person."""
        if isinstance(exc, ConfigurationError):
            return exc
        if isinstance(exc, UncertainOutcomeError):
            return ToolException(f"Unknown outcome: {exc}")
        return ToolException(f"Not done: {exc}")

    def _interrupt(self, result: ActionResult) -> None:
        """Pause the graph, or go on when it was resumed."""
        try:
            from langgraph.types import interrupt
        except ImportError as exc:
            raise ConfigurationError(
                "interrupt=True pauses a LangGraph graph, so it needs LangGraph installed"
            ) from exc
        try:
            interrupt(self._question(result))
        except (KeyError, RuntimeError) as exc:
            raise ConfigurationError(
                f"interrupt=True pauses the LangGraph graph that calls {self.name}, and there is none here: {exc}"
            ) from exc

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
        made = result.status is ActionStatus.SUCCEEDED
        if made and result.receipt is not None:
            output = result.output
            if artifact:
                if isinstance(output, dict):
                    return output.get("content", ""), output.get("artifact")
                return output, None
            return output
        text = describe(result)
        if not (made or result.status in _WAITING):
            raise ToolException(text)
        return (text, None) if artifact else text


# -- wrapping -----------------------------------------------------------------------------------------------


def _fields(schema: Any) -> set[str]:
    """The argument names of a tool schema: a JSON Schema or a pydantic model."""
    if isinstance(schema, dict):
        return set(schema.get("properties") or {})
    if hasattr(schema, "model_fields"):
        return set(schema.model_fields)
    return set(getattr(schema, "__fields__", None) or {})  # a model of pydantic 1


def _takes_text(tool: BaseTool) -> bool:
    """Whether this is a ``Tool`` of the first kind, which takes one text without a name."""
    return isinstance(tool, Tool) and tool.args_schema is None


def _arguments_of(tool: BaseTool) -> set[str]:
    """Every argument of a tool, those that LangChain fills in included."""
    if _takes_text(tool):
        return set()
    return _fields(tool.args_schema) | set(tool.args) | _hidden(tool)


def _hidden(tool: BaseTool) -> set[str]:
    """The arguments that LangChain fills in and that the schema of the tool does not mention."""
    marked = {
        name
        for fn in _functions(tool)
        for name, hint in _hints(fn).items()
        if any(_is_injected(mark) for mark in getattr(hint, "__metadata__", ()))
    }
    # LangChain knows of more ways to say so than this mark, such as LangGraph's ToolRuntime.
    return marked.union(getattr(tool, "_injected_args_keys", None) or ()) - _fields(tool.args_schema)


def _is_injected(mark: Any) -> bool:
    return isinstance(mark, InjectedToolArg) or (isinstance(mark, type) and issubclass(mark, InjectedToolArg))


def _injected(tool: BaseTool) -> set[str]:
    """The arguments that a tool needs and that the model does not give, such as LangGraph state."""
    given = _fields(tool.tool_call_schema)
    # The tools that LangChain makes from an MCP server have a hidden one, and can do without it.
    spare = {name for name in _hidden(tool) if all(_has_default(fn, name) for fn in _functions(tool))}
    return _arguments_of(tool) - given - spare


def _functions(tool: BaseTool) -> list[Callable[..., Any]]:
    """The code of a tool: its functions, or its ``_run`` and ``_arun``."""
    if isinstance(tool, StructuredTool | Tool):
        return [fn for fn in (tool.func, tool.coroutine) if fn is not None]
    own = [name for name in ("_run", "_arun") if getattr(type(tool), name) is not getattr(BaseTool, name)]
    return [getattr(tool, name) for name in own]


def _has_default(fn: Callable[..., Any], argument: str) -> bool:
    parameter = inspect.signature(fn).parameters.get(argument)
    return parameter is None or parameter.default is not parameter.empty


def _hints(fn: Callable[..., Any]) -> dict[str, Any]:
    target: Any = getattr(fn, "func", fn)  # a functools.partial has the hints of its function
    if not hasattr(target, "__annotations__") and not hasattr(target, "__wrapped__"):
        target = type(target).__call__
    try:
        return typing.get_type_hints(target, include_extras=True)
    except Exception:  # a name that is only known where the function was made
        return dict(getattr(target, "__annotations__", {}))


def _name(hint: Any) -> str:
    """The name of the type in a type hint, which may be a text that names it."""
    if isinstance(hint, str):
        return hint.split("[", 1)[0].strip().rsplit(".", 1)[-1]
    hint = _unmarked(hint)
    return str(getattr(typing.get_origin(hint) or hint, "__name__", ""))


def _names(hint: Any) -> set[str]:
    """The names of the types in a type hint, such as a union."""
    if isinstance(hint, str):
        return {_name(part) for part in hint.split("|")}
    return {_name(hint)}.union(*(_names(part) for part in typing.get_args(_unmarked(hint))))


def _unmarked(hint: Any) -> Any:
    """A type hint without what ``Annotated`` says about it."""
    return typing.get_args(hint)[0] if typing.get_origin(hint) is Annotated else hint


def _pauses(fn: Callable[..., Any]) -> bool:
    """Whether a function calls LangGraph's ``interrupt()`` in its own code."""
    interrupt = getattr(sys.modules.get("langgraph.types"), "interrupt", None)
    fn = inspect.unwrap(getattr(fn, "__func__", fn))
    names = getattr(getattr(fn, "__code__", None), "co_names", ())
    known = getattr(fn, "__globals__", {})
    return interrupt is not None and any(known.get(name) is interrupt for name in names)


def _refuse_what_cannot_be_governed(tool: BaseTool, key_argument: str | None) -> None:
    """A governed call may be made later and in another process, so it cannot take part in the graph,
    and it is made as it was approved, so its arguments have to reach the tool."""
    injected = _injected(tool) - {key_argument}
    config = {
        name
        for fn in _functions(tool)
        for name, hint in _hints(fn).items()
        if name != "return" and "RunnableConfig" in _names(hint)
    }
    if injected or config:
        raise ConfigurationError(
            f"{tool.name} takes {', '.join(sorted(injected | config))}, which the model does not give. A "
            "governed tool may run later, after an approval and in another process, so it gets only the "
            "model's arguments. Let it look up what it needs from those"
        )
    if any(_name(_hints(fn).get("return")) == "Command" for fn in _functions(tool)):
        raise ConfigurationError(
            f"{tool.name} answers with a LangGraph Command. A governed tool may run later, after an approval "
            "and in another process, when there is no graph to steer. Let it return its answer"
        )
    if any(_pauses(fn) for fn in _functions(tool)):
        raise ConfigurationError(
            f"{tool.name} calls interrupt() itself. Honeyguide asks the person, and the governed tool may run "
            "later, in another process, when there is no graph to pause. Take interrupt() out of the tool, and "
            "wrap it with interrupt=True"
        )
    if isinstance(tool, StructuredTool) and "config" in _arguments_of(tool):
        raise ConfigurationError(
            f"{tool.name} has an argument named config. LangChain keeps that name for itself and does not hand on "
            "what the model gives for it, so a person would approve another call than the one that is made. Give "
            "the argument another name"
        )


def _definition(tool: BaseTool) -> list[Any]:
    """What makes a tool the one it is: its code and what that code uses, not how it is shown."""
    if isinstance(tool, StructuredTool | Tool):
        return [type(tool), tool.func, tool.coroutine]
    holds = {name: value for name, value in tool.__dict__.items() if name not in _LOOKS}
    return [type(tool), holds, tool.__pydantic_private__]


def _reader(tool: BaseTool, key_argument: str | None) -> Callable[[dict[str, Any]], Any] | None:
    """How the tool's own model reads its arguments, if it has one."""
    model = tool.args_schema
    read = getattr(model, "model_validate", None) or getattr(model, "parse_obj", None)  # pydantic 2 or 1
    if read is None:
        return None
    filled = {key_argument: EXAMPLE_KEY} if key_argument is not None else {}
    return lambda values: read({**values, **filled})


class _Ending:
    """Whether the error that ended a call is the tool's own, or was raised over another one.

    It has to be seen where it leaves the tool's code. LangChain raises it a second time, and while the
    application deals with an error of its own, that one takes the place of the first.
    """

    def __init__(self) -> None:
        self._around = sys.exc_info()[1]
        """The error that the code around the call is dealing with already."""
        self.own: bool | None = None

    def note(self, error: Exception) -> None:
        if self.own is None:
            because = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
            self.own = because is None or because is self._around


class _ToolCalls:
    """Calls a LangChain tool for the action plane, and tells what its answers and errors mean."""

    def __init__(self, tool: BaseTool, check: ArgumentCheck, key_argument: str | None) -> None:
        self.tool = tool
        self.check = check
        self.key_argument = key_argument

    def calls(self) -> Calls:
        tool = self.tool
        if isinstance(tool, StructuredTool | Tool):
            plain, awaited = tool.func is not None, tool.coroutine is not None
        else:
            plain, awaited = True, type(tool)._arun is not BaseTool._arun
        return Calls(plain=self.plain if plain else None, awaited=self.awaited if awaited else None)

    def plain(self, arguments: dict[str, Any], idempotency_key: str | None) -> Any:
        call, ending = self._call(arguments, idempotency_key), _Ending()
        try:
            return self._answer(self._bare(ending).invoke(call))
        except NotImplementedError as exc:
            if not _async_only(self.tool, exc):
                raise
        except Exception as exc:
            self._refused(exc, ending)
            raise
        return self.awaited(arguments, idempotency_key)

    async def awaited(self, arguments: dict[str, Any], idempotency_key: str | None) -> Any:
        call, ending = self._call(arguments, idempotency_key), _Ending()
        try:
            return self._answer(await self._bare(ending).ainvoke(call))
        except Exception as exc:
            self._refused(exc, ending)
            raise

    def _bare(self, ending: _Ending) -> BaseTool:
        """The tool for one call, with nothing between its errors and the action plane.

        It is a copy, since the tool's own error handling would hide what an error means. The tool itself
        does the work, so that what it keeps between its calls stays in one place.
        """
        run, arun = self.tool._run, self.tool._arun

        @functools.wraps(run)
        def _run(*args: Any, **kwargs: Any) -> Any:
            try:
                return run(*args, **kwargs)
            except Exception as exc:
                ending.note(exc)
                raise

        @functools.wraps(arun)
        async def _arun(*args: Any, **kwargs: Any) -> Any:
            try:
                return await arun(*args, **kwargs)
            except Exception as exc:
                ending.note(exc)
                raise

        off = {"handle_tool_error": False, "handle_validation_error": False}
        bare = self.tool.model_copy(update=off)
        object.__setattr__(bare, "_run", _run)
        object.__setattr__(bare, "_arun", _arun)
        return bare

    def _call(self, arguments: dict[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        _, problems = self.check(arguments)
        if problems:  # for example a date that has passed while the call waited for its approval
            raise PermanentError(f"invalid arguments: {'; '.join(problems)}")
        values = dict(arguments)
        if self.key_argument is not None:
            values[self.key_argument] = idempotency_key
        return {
            "type": "tool_call",
            "name": self.tool.name,
            "args": values,
            "id": idempotency_key or "honeyguide",
        }

    def _refused(self, exc: Exception, ending: _Ending) -> None:
        """Raise what an error of the tool means to the action plane, if it means more than any error."""
        ending.note(exc)
        if any(cls.__name__ == "GraphBubbleUp" for cls in type(exc).__mro__):
            raise UncertainOutcomeError(
                f"{self.tool.name} paused or steered the graph itself, which a governed tool cannot do; what it "
                "did before that may have been done. To pause the graph until a person has approved the call, "
                "wrap the tool with interrupt=True"
            ) from exc
        if isinstance(exc, ToolException) and ending.own:
            raise PermanentError(self._own_words(exc)) from exc

    def _own_words(self, exc: ToolException) -> str:
        """The tool's own words for an error, as LangChain gives them to the model."""
        handler = self.tool.handle_tool_error
        if isinstance(handler, str):
            return handler
        if callable(handler):
            try:
                return _text(handler(exc))
            except Exception:
                log.exception("handle_tool_error of %s failed", self.tool.name)
        return str(exc)

    def _answer(self, answer: Any) -> Any:
        if isinstance(answer, ToolMessage):
            if answer.status == "error":
                raise PermanentError(_text(answer.content) or f"{self.tool.name} reported an error")
            if self.tool.response_format == "content_and_artifact":
                return {"content": answer.content, "artifact": answer.artifact}
            return answer.content
        parts = answer if isinstance(answer, list) else [answer]
        if any(type(part).__name__ == "Command" for part in parts):
            log.warning(
                "%s answered with a LangGraph Command. The call was made, and the command is not carried out: "
                "a governed tool can only return its answer",
                self.tool.name,
            )
            said = [_text(message.content) for part in parts for message in _messages(part)]
            return "\n".join(text for text in said if text) or "The call was made."
        return answer


def _messages(part: Any) -> list[ToolMessage]:
    """The tool messages in what a tool answered: a message, or a command that adds some to the state."""
    if isinstance(part, ToolMessage):
        return [part]
    update = getattr(part, "update", None)
    messages = update.get("messages") if isinstance(update, dict) else None
    return [message for message in messages or () if isinstance(message, ToolMessage)]


def _async_only(tool: BaseTool, exc: NotImplementedError) -> bool:
    """Whether a tool said with this error that it can only be awaited: its ``_run`` raises it and does no more."""
    if type(tool)._arun is BaseTool._arun:
        return False
    trace = exc.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    return trace is not None and trace.tb_frame.f_code.co_name == "_run"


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
    if key_argument is not None and key_argument not in _arguments_of(tool):
        raise ConfigurationError(f"{tool.name} has no argument {key_argument!r} for the key")
    _refuse_what_cannot_be_governed(tool, key_argument)
    schema: dict[str, Any] = dict(convert_to_openai_tool(tool)["function"].get("parameters") or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    if key_argument is not None:
        schema = without(schema, key_argument)
    about = (description or tool.description).strip()
    check = argument_check(schema, _reader(tool, key_argument))
    entry = safe._register(
        origin=_definition(tool),
        operation=tool.name,
        description=about,
        input_schema=schema,
        check=check,
        calls=_ToolCalls(tool, check, key_argument).calls(),
        name=name,
        risk=risk,
        key=key,
        passes_key=key_argument is not None,
        lookup=lookup,
        approvers=approvers,
        approval_timeout=approval_timeout,
    )
    shown: dict[str, Any] = {
        "name": tool.name,
        "description": f"{about}\n\n{_GOVERNED}" if about else _GOVERNED,
        "args_schema": schema,
        "return_direct": tool.return_direct,
        "response_format": tool.response_format,
        "tags": tool.tags,
        "metadata": tool.metadata,
    }
    if "extras" in GovernedTool.model_fields:  # what a provider's API is told besides, such as cache control
        shown["extras"] = getattr(tool, "extras", None)
    governed = GovernedTool(**shown)
    governed._safe = safe
    governed._entry = entry
    governed._wrapped = tool
    governed._pause = interrupt
    return governed
