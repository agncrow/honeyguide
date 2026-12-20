"""MCP servers as agent tools and governed actions.

An MCP server offers tools. Some only read, such as looking up an order; others change
something, such as refunding it. Honeyguide keeps that split. A server's read tools become
agent tools: every call is journaled, and its result enters the run labelled as outside
data. Every other tool becomes an action. The action plane governs it like any other write,
with policy, approval of the exact arguments, kill switches, blast-radius caps and the
ledger, and an agent can only ask for it.

A tool counts as a read when you list it in ``reads``, or when the server marks it
read-only and you did not list it in ``writes``. A server's annotations are hints, so a tool
without them counts as a write::

    shop = MCPServer("shop", command=["python", "shop_server.py"])
    async with shop:
        agent = Agent("support", instructions=..., tools=shop.tools(), actions=shop.action_names())
        plane = ActionPlane(db, registry=shop.actions(), connectors={"shop": shop})

Needs the ``mcp`` extra: ``pip install "honeyguide-actions[mcp]"``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, RootModel, TypeAdapter

from honeyguide.core.actions import ActionDescription, RiskClass
from honeyguide.core.connectors import ConnectorCapabilities, ObjectSpec, Record, WriteReceipt
from honeyguide.core.errors import (
    ConfigurationError,
    PermanentError,
    TransientError,
    UncertainOutcomeError,
    ValidationFailedError,
)
from honeyguide.core.jsonschema import schema_errors
from honeyguide.core.llm import ToolSpec
from honeyguide.core.provenance import TrustLevel
from honeyguide.core.scope import Scope
from honeyguide.core.step import RetryPolicy
from honeyguide.core.tools import Tool

from .registry import ActionRegistry, ActionSpec, Write

try:
    import mcp
    import mcp_types
    from mcp.client.streamable_http import streamable_http_client
except ImportError as exc:  # pragma: no cover - depends on the installed extras
    raise ImportError(
        'honeyguide.actions.mcp needs the MCP SDK: pip install "honeyguide-actions[mcp]"'
    ) from exc

__all__ = ["MCPActionSpec", "MCPServer", "MCPTool"]

log = logging.getLogger("honeyguide.actions.mcp")

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_MODEL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
# Error codes with which a server says it did not run the request at all.
_REFUSED = frozenset({-32700, -32600, -32601, -32602, -32020, -32021, -32022})


class _Arguments(RootModel[dict[str, Any]]):
    """A tool's arguments, already checked against the tool's own JSON Schema."""


def _plan_call(params: BaseModel) -> Write:
    return Write.call(params.model_dump(mode="json"))


def _input_schema(tool: mcp_types.Tool) -> dict[str, Any]:
    schema = copy.deepcopy(dict(tool.input_schema or {}))
    schema.pop("$schema", None)
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def _description(tool: mcp_types.Tool) -> str:
    return (tool.description or tool.title or "").strip()


def _answer(result: mcp_types.CallToolResult) -> Any:
    """What a tool answered, as JSON: its structured content, or its content as text."""
    if result.structured_content is not None:
        return result.structured_content
    parts: list[str] = []
    for block in result.content:
        if isinstance(block, mcp_types.TextContent):
            parts.append(block.text)
        elif isinstance(block, mcp_types.ImageContent | mcp_types.AudioContent):
            parts.append(f"[{block.type} {block.mime_type}]")
        elif isinstance(block, mcp_types.ResourceLink):
            parts.append(f"[resource {block.uri}]")
        elif isinstance(block, mcp_types.EmbeddedResource):
            resource = block.resource
            if isinstance(resource, mcp_types.TextResourceContents):
                parts.append(resource.text)
            else:
                parts.append(f"[resource {resource.uri}]")
    return "\n".join(parts)


def _leaf(exc: BaseException) -> BaseException:
    """The one error inside the exception groups that the MCP SDK's task groups wrap it in."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def _error_text(result: mcp_types.CallToolResult) -> str:
    answer = _answer(result)
    text = answer if isinstance(answer, str) else str(answer)
    return text.strip()[:300] or "no details"


class MCPTool(Tool):
    """One read tool of an MCP server, for an agent. Get them from :meth:`MCPServer.tools`.

    The model sees the tool's own description and input schema. Arguments are checked
    against that schema before the call, and the call is journaled like any tool call, so a
    run that resumes does not call the server again for a call that already answered.
    """

    def __init__(self, server: MCPServer, definition: mcp_types.Tool) -> None:
        # Tool.__init__ reads a Python function's signature; an MCP tool brings its schema.
        self.server = server
        self.remote_name = definition.name
        self.input_schema = _input_schema(definition)
        self.name = _MODEL_NAME_CHARS.sub("_", definition.name)[:64]
        self.description = _description(definition)
        self.trust = server.trust
        self.retry = RetryPolicy()
        self.timeout = server.timeout
        self.idempotent = True
        self.params_model = _Arguments
        self._single_model = True
        self._is_async = True
        self.fn = self._run
        self.result_adapter: TypeAdapter[Any] = TypeAdapter(Any)

    async def _run(self, arguments: _Arguments) -> Any:
        return await self.server._read(self.remote_name, arguments.root)

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name, description=self.description, parameters=copy.deepcopy(self.input_schema)
        )

    def validate_arguments(self, arguments: Mapping[str, Any]) -> BaseModel:
        values = dict(arguments)
        errors = schema_errors(values, self.input_schema)
        if errors:
            raise ValidationFailedError(
                f"invalid arguments for tool {self.name!r}: {'; '.join(errors)}", errors=errors
            )
        return _Arguments(values)

    def fingerprint_data(self) -> Any:
        return {"mcp": self.server.name, "tool": self.remote_name}

    def __repr__(self) -> str:
        return f"<mcp tool {self.server.name}:{self.remote_name}>"


@dataclass
class MCPActionSpec(ActionSpec):
    """An action that runs one write tool of an MCP server, as a call.

    The model sees the tool's own description and input schema, and the plane checks the
    arguments against that schema. An invariant reads them from ``check.params.root``.
    """

    input_schema: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> ActionDescription:
        return ActionDescription(
            name=self.name,
            description=self.description,
            parameters=copy.deepcopy(self.input_schema),
            risk=self.risk,
        )

    def validate_params(self, params: Mapping[str, Any]) -> tuple[BaseModel | None, list[str]]:
        values = dict(params)
        errors = schema_errors(values, self.input_schema)
        if errors:
            return None, errors
        return _Arguments(values), []


class MCPServer:
    """An MCP server whose tools Honeyguide agents use. It is also the connector that runs
    the server's write tools for the action plane.

    Name exactly one way to reach the server:

    * ``command``: start it as a subprocess and talk over its stdin and stdout, with
      ``env`` and ``cwd`` for the process.
    * ``url``: a streamable HTTP endpoint, with ``headers`` sent on every request (for
      example an ``Authorization`` header).
    * ``transport``: anything ``mcp.Client`` accepts, such as an in-process server in tests.

    ``reads`` and ``writes`` decide what a tool is when the server's annotations are wrong
    or missing, and ``exclude`` hides tools. ``risk`` sets an action's risk class by tool
    name. By default a write tool is high risk, or medium when the server marks it as not
    destructive, so the default policy asks a person before a destructive tool runs.
    ``trust`` is how far the read tools' results can be trusted; the default assumes an
    attacker could have written them. ``timeout`` bounds each call, in seconds.

    Use it with ``async with``, or call :meth:`connect` and :meth:`close`. Connecting lists
    the server's tools. If the connection drops, it is opened again in the background;
    meanwhile a read is retried and a write waits, and a write that was in flight when the
    connection dropped goes to a person, because the server may have run it.
    """

    capabilities = ConnectorCapabilities()

    def __init__(
        self,
        name: str,
        *,
        command: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        url: str | None = None,
        headers: Mapping[str, str] | None = None,
        transport: Any = None,
        reads: Sequence[str] = (),
        writes: Sequence[str] = (),
        exclude: Sequence[str] = (),
        risk: Mapping[str, RiskClass | str | int] | None = None,
        trust: TrustLevel | str = TrustLevel.EXTERNAL,
        timeout: float | None = 30.0,
    ) -> None:
        if not _NAME.match(name):
            raise ConfigurationError(
                f"MCP server name {name!r} must use only letters, digits, '_' and '-'; "
                "it becomes the connector name and the first part of action names"
            )
        ways = [way for way, value in (("command", command), ("url", url), ("transport", transport)) if value]
        if len(ways) != 1:
            raise ConfigurationError(
                f"MCP server {name!r} needs exactly one of command=, url= or transport= "
                f"(got {', '.join(ways) or 'none'})"
            )
        if command is not None and isinstance(command, str):
            raise ConfigurationError("command= takes a list, such as ['python', 'server.py']")
        both = sorted(set(reads) & set(writes))
        if both:
            raise ConfigurationError(f"tools listed as both reads and writes: {', '.join(both)}")
        self.name = name
        self.trust = TrustLevel.parse(trust)
        self.timeout = timeout
        self._command = list(command) if command else None
        self._env = dict(env) if env is not None else None
        self._cwd = cwd
        self._url = url
        self._headers = dict(headers or {})
        self._transport = transport
        self._reads = tuple(reads)
        self._writes = tuple(writes)
        self._exclude = tuple(exclude)
        self._risk = {tool: RiskClass.parse(value) for tool, value in (risk or {}).items()}
        self._tools: dict[str, MCPTool] = {}
        self._specs: dict[str, MCPActionSpec] = {}
        self._definitions: dict[str, mcp_types.Tool] = {}
        self._client: mcp.Client | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._closing = False
        self._listed = False

    # -- connection -------------------------------------------------------------------------------

    async def __aenter__(self) -> MCPServer:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Connect to the server and list its tools."""
        if self._task is not None:
            raise ConfigurationError(f"MCP server {self.name!r} is already connected")
        self._closing = False
        self._wake = asyncio.Event()
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        # One task owns the connection from opening to closing, as the MCP SDK requires;
        # calls from any task go through it.
        self._task = asyncio.create_task(self._own(ready), name=f"mcp:{self.name}")
        try:
            await ready
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Close the connection. A server started with ``command`` is stopped."""
        task, self._task = self._task, None
        if task is None:
            return
        self._closing = True
        self._wake.set()
        try:
            await asyncio.wait_for(task, 10)
        except TimeoutError:
            task.cancel()
        except Exception:
            log.debug("closing MCP server %s failed", self.name, exc_info=True)

    def _target(self) -> Any:
        if self._transport is not None:
            return self._transport
        if self._url is not None:
            if not self._headers:
                return self._url
            import httpx2  # the MCP SDK's HTTP client

            return streamable_http_client(self._url, http_client=httpx2.AsyncClient(headers=self._headers))
        assert self._command is not None
        return mcp.StdioServerParameters(
            command=self._command[0], args=self._command[1:], env=self._env, cwd=self._cwd
        )

    def _stopping(self) -> bool:
        # A method, not the attribute, so that type checkers see that close() can change it
        # while this task waits.
        return self._closing

    async def _own(self, ready: asyncio.Future[None]) -> None:
        delay = 0.5
        while not self._stopping():
            try:
                async with mcp.Client(self._target(), read_timeout_seconds=self.timeout) as client:
                    if not self._listed:
                        self._classify(await self._list(client))
                        self._listed = True
                    self._client = client
                    delay = 0.5
                    if not ready.done():
                        ready.set_result(None)
                    await self._wake.wait()
                    self._wake.clear()
            except Exception as exc:
                error = _leaf(exc)
                if not ready.done():
                    ready.set_exception(error)
                    return
                if self._stopping():
                    return
                log.warning(
                    "the connection to MCP server %s failed (%s: %s); trying again in %.1f s",
                    self.name,
                    type(error).__name__,
                    error,
                    delay,
                )
            finally:
                self._client = None
            if not self._stopping():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)
                self._wake.clear()
                delay = min(delay * 2, 30.0)

    def _reconnect(self) -> None:
        if self._task is not None and not self._closing:
            self._wake.set()

    async def _list(self, client: mcp.Client) -> list[mcp_types.Tool]:
        tools: list[mcp_types.Tool] = []
        cursor: str | None = None
        while True:
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return tools

    def _classify(self, listed: Sequence[mcp_types.Tool]) -> None:
        offered = {tool.name: tool for tool in listed}
        named = (*self._reads, *self._writes, *self._exclude, *self._risk)
        missing = sorted({name for name in named if name not in offered})
        if missing:
            raise ConfigurationError(
                f"MCP server {self.name!r} offers no tool named {', '.join(map(repr, missing))} "
                f"(it offers: {', '.join(sorted(offered)) or 'none'})"
            )
        for tool in listed:
            if tool.name in self._exclude:
                continue
            self._definitions[tool.name] = tool
            hints = tool.annotations
            marked_read = hints is not None and hints.read_only_hint is True
            if tool.name in self._reads or (marked_read and tool.name not in self._writes):
                self._tools[tool.name] = MCPTool(self, tool)
                continue
            risk = self._risk.get(tool.name)
            if risk is None:
                risk = (
                    RiskClass.MEDIUM
                    if hints is not None and hints.destructive_hint is False
                    else RiskClass.HIGH
                )
            self._specs[tool.name] = MCPActionSpec(
                name=f"{self.name}.{tool.name}",
                connector=self.name,
                object_type=tool.name,
                params_model=_Arguments,
                plan=_plan_call,
                description=_description(tool),
                risk=risk,
                reversible=False,
                input_schema=_input_schema(tool),
            )

    def _require_listed(self) -> None:
        if not self._listed:
            raise ConfigurationError(
                f"MCP server {self.name!r} is not connected yet; use 'async with' or await connect() first"
            )

    # -- what agents and the action plane get ------------------------------------------------------

    def tools(self, *names: str) -> list[MCPTool]:
        """The server's read tools, for an agent's ``tools=``: all of them, or the ones named."""
        self._require_listed()
        if not names:
            return list(self._tools.values())
        found: list[MCPTool] = []
        for name in names:
            tool = self._tools.get(name)
            if tool is None:
                if name in self._specs:
                    raise ConfigurationError(
                        f"{name!r} on MCP server {self.name!r} changes things, so it is an action: "
                        f"give it to the agent with actions=[{self.name + '.' + name!r}]"
                    )
                raise ConfigurationError(f"MCP server {self.name!r} has no read tool named {name!r}")
            found.append(tool)
        return found

    def action_names(self, *names: str) -> list[str]:
        """The names of the actions for the write tools, for an agent's ``actions=``."""
        self._require_listed()
        for name in names:
            if name not in self._specs:
                raise ConfigurationError(f"MCP server {self.name!r} has no write tool named {name!r}")
        return [self._specs[name].name for name in (names or tuple(self._specs))]

    def tool_definitions(self) -> list[tuple[mcp_types.Tool, str | None]]:
        """Every tool in use, as the server defines it, with its action's name (``None`` for a read tool)."""
        self._require_listed()
        return [
            (tool, self._specs[name].name if name in self._specs else None)
            for name, tool in self._definitions.items()
        ]

    def actions(self) -> ActionRegistry:
        """A registry with one action per write tool, named ``<server>.<tool>``.

        Pass it to the action plane, or add it to your own with ``registry.include(...)``.
        """
        self._require_listed()
        registry = ActionRegistry()
        for spec in self._specs.values():
            registry.add(spec)
        return registry

    # -- calls ----------------------------------------------------------------------------------

    def _connected(self) -> mcp.Client:
        client = self._client
        if client is not None:
            return client
        if self._task is None:
            raise ConfigurationError(f"MCP server {self.name!r} is not connected")
        raise TransientError(f"the connection to MCP server {self.name!r} is down; it is being opened again")

    async def _read(self, tool: str, arguments: dict[str, Any]) -> Any:
        result = await self.forward(tool, arguments)
        if result.is_error:
            raise PermanentError(f"{tool} reported an error: {_error_text(result)}")
        return _answer(result)

    async def forward(self, tool: str, arguments: Mapping[str, Any]) -> mcp_types.CallToolResult:
        """Call a read tool and return the server's answer as it came, error or not."""
        if tool not in self._tools:
            raise PermanentError(f"MCP server {self.name!r} has no read tool named {tool!r}")
        client = self._connected()
        try:
            return await client.call_tool(tool, dict(arguments), read_timeout_seconds=self.timeout)
        except mcp.RequestTimeoutError as exc:
            raise TimeoutError(f"MCP server {self.name!r} did not answer {tool} in time") from exc
        except mcp.ConnectionClosedError as exc:
            self._reconnect()
            raise TransientError(f"the connection to MCP server {self.name!r} closed during {tool}") from exc
        except mcp.MCPError as exc:
            raise PermanentError(f"MCP server {self.name!r} refused {tool}: {exc.message[:300]}") from exc
        except (OSError, EOFError) as exc:
            self._reconnect()
            raise TransientError(f"the connection to MCP server {self.name!r} failed during {tool}") from exc

    async def call(
        self,
        scope: Scope,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Run a write tool for the action plane. Not meant to be called directly."""
        client = self._connected()  # raises before anything is sent, so a retry is safe
        try:
            result = await client.call_tool(operation, dict(arguments), read_timeout_seconds=self.timeout)
        except mcp.MCPError as exc:
            if isinstance(exc, mcp.ConnectionClosedError):
                self._reconnect()
            if exc.code in _REFUSED:
                raise PermanentError(
                    f"MCP server {self.name!r} refused {operation}: {exc.message[:300]}"
                ) from exc
            raise UncertainOutcomeError(
                f"MCP server {self.name!r} may or may not have run {operation} ({type(exc).__name__}: {exc.message[:200]})"
            ) from exc
        except Exception as exc:
            self._reconnect()
            raise UncertainOutcomeError(
                f"MCP server {self.name!r} may or may not have run {operation} ({type(exc).__name__})"
            ) from exc
        if result.is_error:
            raise PermanentError(f"{operation} reported an error: {_error_text(result)}")
        return WriteReceipt(object_type=operation, id="", version="", output=_answer(result))

    # -- the rest of the connector protocol ---------------------------------------------------------

    def object_spec(self, object_type: str) -> ObjectSpec | None:
        return None

    async def read(
        self, scope: Scope, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        raise PermanentError(
            f"MCP server {self.name!r} has no records to read; its read tools are agent tools"
        )

    async def query(
        self,
        scope: Scope,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        raise PermanentError(
            f"MCP server {self.name!r} has no records to query; its read tools are agent tools"
        )

    async def update(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        raise PermanentError(f"MCP server {self.name!r} takes calls, not record updates; use Write.call")

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        raise PermanentError(f"MCP server {self.name!r} takes calls, not record creates; use Write.call")

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        return None

    def __repr__(self) -> str:
        return f"<mcp server {self.name}>"
