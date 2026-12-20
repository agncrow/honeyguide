"""A governed MCP proxy: the tools of MCP servers for any MCP client, with the action plane in front of the writes.

Point an MCP client, such as Claude Desktop, Claude Code, Cursor or an agent built on
another framework, at the proxy instead of at the MCP servers. The proxy offers their tools
as its own. A call to a read tool is passed through. A call to a write tool becomes an
action, and the plane governs it as it governs any write: the arguments are checked against
the tool's schema, policy decides, a person approves when the policy asks for it, the call
is sent once, and the ledger keeps the record::

    from honeyguide.actions.mcp import MCPServer
    from honeyguide.server.mcp_proxy import MCPProxy

    proxy = MCPProxy([MCPServer("shop", command=["python", "shop_server.py"])])

The proxy can also offer the workflows of your application as tools: a call starts a
durable run, once, and answers with its result::

    proxy = MCPProxy(app=build_app, workflows=["refund"])

``honeyguide mcp-proxy --proxy module:proxy`` serves it: over stdio for a client that starts
the proxy itself, or over streamable HTTP with ``--http``.

Needs the ``mcp`` extra: ``pip install "honeyguide[mcp]"``.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any

from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, PlaneSettings, PolicyEngine
from honeyguide.core import DEFAULT_TENANT, ActionResult, ActionStatus, RunRecord, RunStatus
from honeyguide.core.canonical import content_hash, to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError, HoneyguideError, NotFoundError
from honeyguide.core.ids import stable_id
from honeyguide.core.provenance import Label, Provenance, TrustLevel
from honeyguide.core.scope import Principal, Scope
from honeyguide.runtime import Runtime

from .app import ApiKey, _Callers, _HttpError

try:
    import mcp
    import mcp_types as types
    from mcp.server.lowlevel import Server

    from honeyguide.actions.mcp import MCPServer
except ImportError as exc:  # pragma: no cover - depends on the installed extras
    raise ImportError('the MCP proxy needs the MCP SDK: pip install "honeyguide[mcp]"') from exc

__all__ = ["IDEMPOTENCY_META", "RUN_STATUS_TOOL", "STATUS_TOOL", "MCPProxy", "WorkflowTool"]

log = logging.getLogger("honeyguide.server.mcp_proxy")

STATUS_TOOL = "honeyguide_action_status"
"""The proxy's own tool, which tells how a call that had to wait ended."""

RUN_STATUS_TOOL = "honeyguide_run_status"
"""The proxy's own tool, listed with workflows, which tells how a run that had to wait ended."""

IDEMPOTENCY_META = "honeyguide/idempotency-key"
"""A ``_meta`` key a client may send with a call: calls with the same key are one action, or one run."""

_CALLER = "honeyguide.caller"
_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_GOVERNED = (
    "Honeyguide governs this tool: a call may wait for a person's approval, and the same call is sent once."
)
_DURABLE = (
    "Honeyguide runs this as a durable workflow: the same call starts one run, and a run that has to wait "
    f"answers with its run_id, for {RUN_STATUS_TOOL}."
)
# A call whose run ended in one of these states did not finish its work, so calling again is new.
_RUN_DID_NOT_FINISH = frozenset({RunStatus.FAILED, RunStatus.STOPPED, RunStatus.CANCELLED})
# A call whose action ended in one of these states did not run, so calling again is new.
_DID_NOT_RUN = frozenset(
    {
        ActionState.INVALID,
        ActionState.DENIED,
        ActionState.BLOCKED,
        ActionState.REJECTED,
        ActionState.EXPIRED,
        ActionState.CONFLICT,
        ActionState.FAILED,
        ActionState.CANCELLED,
    }
)
_STATUS = types.Tool(
    name=STATUS_TOOL,
    title="How a governed call ended",
    description=(
        "Tells how a call that had to wait, for a person's approval or for another try, "
        "ended, and gives the tool's answer once it ran."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action_id": {
                "type": "string",
                "description": "The action id that the waiting call answered with.",
            }
        },
        "required": ["action_id"],
    },
    annotations=types.ToolAnnotations(read_only_hint=True),
)


_RUN_STATUS = types.Tool(
    name=RUN_STATUS_TOOL,
    title="How a workflow run ended",
    description="Tells where a workflow run that had to wait stands, and gives its result once it has ended.",
    input_schema={
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "description": "The run id that the waiting call answered with."}
        },
        "required": ["run_id"],
    },
    annotations=types.ToolAnnotations(read_only_hint=True),
)


@dataclass(frozen=True)
class WorkflowTool:
    """A workflow of the application, offered to MCP clients as a tool. A call starts a run.

    * ``workflow``: the workflow's name, as it is registered with the runtime.
    * ``name``: the tool's name. The workflow's name by default.
    * ``description``: what the tool does, for the client's model. The graph's
      description by default.
    * ``fields``: the fields of the workflow's state a client may give. Every field by
      default; name the inputs, so that a client's model does not fill in fields that the
      workflow sets itself. A field the state requires must be among them.
    * ``version``: the workflow's version. The default version when not given.
    """

    workflow: str
    name: str | None = None
    description: str | None = None
    fields: Sequence[str] | None = None
    version: str | None = None


@dataclass(frozen=True)
class _Flow:
    """A workflow as the proxy lists it."""

    tool: WorkflowTool
    listed: types.Tool


@dataclass(frozen=True)
class _Entry:
    """One tool as the proxy lists it, and where its calls go."""

    server: MCPServer
    tool: str
    action: str | None
    """The action that a call becomes, or ``None`` for a read tool."""
    listed: types.Tool


def _login_name() -> str:
    try:
        return getpass.getuser() or "local"
    except Exception:
        return "local"


class MCPProxy:
    """Serves the tools of MCP servers to MCP clients, with every write tool governed.

    * ``servers``: the MCP servers, as :class:`~honeyguide.actions.mcp.MCPServer` objects.
      Their ``reads``, ``writes``, ``exclude`` and ``risk`` settings decide what each tool
      is, as they do for an agent.
    * ``policy`` and ``settings``: the action plane's. The default policy asks a person
      before a high-risk tool runs, and before a medium-risk one when the call may have
      been steered by text from outside the tenant.
    * ``tenant``, ``user`` and ``roles``: whom calls over stdio act for. A client that
      starts the proxy runs it for one person; the user defaults to the login name.
    * ``api_keys``: the keys that requests over HTTP must carry as bearer tokens. Each
      names its tenant and principal, as for the HTTP API.
    * ``wait``: how many seconds a call that needs approval waits for the decision before
      it answers that it is waiting. The call is sent once it is approved in any case, and
      the ``honeyguide_action_status`` tool tells the client how it ended.
    * ``repeat_window``: a call with the same arguments from the same caller within this
      many seconds is the same action, so a client that tries again after a timeout does
      not send it twice. After that, or when the first call did not run, it is a new one.
      A client can name the action itself with the ``honeyguide/idempotency-key`` key in
      the call's ``_meta``.
    * ``remember_reads``: for how many seconds what a read tool answered counts as having
      steered the same caller's later calls. The answer carries its server's ``trust``, so
      after a read from a server that outsiders write to, the default policy asks a person
      before a medium-risk call.
    * ``untrusted_client``: the client also has tools that bring in outside text, such as
      a browser or a mailbox, so every call counts as steered by such text.
    * ``prefix``: list each tool as ``<server>__<tool>``. Without it, the servers' own tool
      names are used, and they have to be unique.
    * ``app``: your application, to offer its workflows as tools: a function that takes the
      database and returns a :class:`~honeyguide.runtime.Runtime`, or an object with a
      ``runtime`` attribute, as ``--app`` takes. ``workflows`` picks the workflows, by name
      or as :class:`WorkflowTool`; all that are registered by default. A call starts a run
      for the caller, with the caller's arguments as its input, and answers with the run's
      result if it ends within ``wait`` seconds; otherwise with its run id, for the
      ``honeyguide_run_status`` tool. The same call within ``repeat_window`` seconds is the
      same run, unless that run failed, stopped or was cancelled.
    * ``worker``: execute the runs in the proxy's process. Turn it off when workers of your
      own execute them.
    """

    def __init__(
        self,
        servers: Sequence[MCPServer] = (),
        *,
        app: Callable[[Database], Any] | None = None,
        workflows: Sequence[str | WorkflowTool] | None = None,
        worker: bool = True,
        name: str = "honeyguide",
        policy: PolicyEngine | None = None,
        settings: PlaneSettings | None = None,
        tenant: str = DEFAULT_TENANT,
        user: str | None = None,
        roles: Sequence[str] = (),
        api_keys: Sequence[ApiKey] = (),
        wait: float = 30.0,
        repeat_window: float = 600.0,
        remember_reads: float = 3600.0,
        untrusted_client: bool = False,
        prefix: bool = True,
        poll_interval: float = 1.0,
        tick_interval: float = 5.0,
        clock: Clock | None = None,
    ) -> None:
        if workflows is not None and app is None:
            raise ConfigurationError("workflows are offered from an app: give app as well")
        if not servers and app is None:
            raise ConfigurationError("an MCP proxy needs MCP servers, or an app whose workflows it offers")
        names = [server.name for server in servers]
        twice = sorted({name for name in names if names.count(name) > 1})
        if twice:
            raise ConfigurationError(f"two MCP servers are named {', '.join(twice)}")
        if wait < 0 or remember_reads < 0 or repeat_window <= 0 or poll_interval <= 0 or tick_interval <= 0:
            raise ConfigurationError(
                "wait and remember_reads must be 0 or more, the window and intervals above 0"
            )
        self.servers = list(servers)
        self.name = name
        self.scope = Scope(
            tenant_id=tenant, principal=Principal(id=user or _login_name(), kind="user", roles=tuple(roles))
        )
        self.api_keys = list(api_keys)
        self.wait = wait
        self.repeat_window = repeat_window
        self.remember_reads = remember_reads
        self.untrusted_client = untrusted_client
        self.prefix = prefix
        self.poll_interval = poll_interval
        self.tick_interval = tick_interval
        self.clock: Clock = clock or SystemClock()
        self.plane: ActionPlane | None = None
        """The action plane, while the proxy runs."""
        self.runtime: Runtime | None = None
        """The application's runtime, while the proxy runs, when it offers workflows."""
        self._app = app
        self._workflows = (
            None
            if workflows is None
            else [WorkflowTool(item) if isinstance(item, str) else item for item in workflows]
        )
        self._worker = worker
        self._flows: dict[str, _Flow] = {}
        self._policy = policy
        self._settings = settings
        self._entries: dict[str, _Entry] = {}
        self._reads: dict[tuple[str, str], dict[str, tuple[Label, float]]] = {}
        """What each caller read lately: (tenant, principal) to source to its label and time."""
        self.server: Server[Any] = Server(
            name,
            instructions=(
                "Tools that change things are governed by Honeyguide. A call to one may wait for "
                f"a person's approval; {STATUS_TOOL} tells how such a call ended."
            ),
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )
        """The MCP server that clients talk to, from the MCP SDK."""

    # -- running ------------------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def running(self, db: Database) -> AsyncIterator[ActionPlane]:
        """Connect to the servers, set the action plane up on ``db``, and keep it ticking.

        While it runs, the proxy answers clients, and approved calls are sent even when
        their client has gone.
        """
        if self.plane is not None:
            raise ConfigurationError(f"MCP proxy {self.name!r} is already running")
        async with contextlib.AsyncExitStack() as stack:
            if self._app is not None:
                await self._open_app(db, stack)
            for server in self.servers:
                await stack.enter_async_context(server)
            registry = ActionRegistry()
            for server in self.servers:
                registry.include(server.actions())
            plane = ActionPlane(
                db,
                registry=registry,
                connectors={server.name: server for server in self.servers},
                policy=self._policy,
                settings=self._settings,
                clock=self.clock,
            )
            await plane.migrate()
            self._entries = self._list()
            self.plane = plane
            ticking = asyncio.create_task(self._tick(plane), name=f"mcp-proxy:{self.name}")
            try:
                yield plane
            finally:
                ticking.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ticking
                self.plane = None
                self._entries = {}

    async def _open_app(self, db: Database, stack: contextlib.AsyncExitStack) -> None:
        """Build the application on ``db``, list its workflows, and execute their runs if asked."""
        assert self._app is not None
        built = self._app(db)
        if inspect.isawaitable(built):
            built = await built
        runtime = built if isinstance(built, Runtime) else getattr(built, "runtime", None)
        if not isinstance(runtime, Runtime):
            raise ConfigurationError(
                "app must take the database and return a Runtime, or an object with a 'runtime' attribute"
            )
        if runtime.db is not db:
            raise ConfigurationError("the app's runtime must use the database the proxy runs on")
        await runtime.migrate()
        self._flows = self._list_workflows(runtime)
        self.runtime = runtime
        stack.callback(self._close_app)
        if not self._worker:
            return
        executor = runtime.worker(run_schedules=False)
        executing = asyncio.create_task(executor.run(), name=f"mcp-proxy:{self.name}:worker")
        app_plane = getattr(built, "plane", None) or runtime.services.actions
        sweeping = (
            asyncio.create_task(app_plane.sweep_forever(interval=self.tick_interval))
            if app_plane is not None and hasattr(app_plane, "sweep_forever")
            else None
        )

        async def stop() -> None:
            executor.request_stop()
            await executing
            if sweeping is not None:
                sweeping.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweeping

        stack.push_async_callback(stop)

    def _close_app(self) -> None:
        self.runtime = None
        self._flows = {}

    def _list_workflows(self, runtime: Runtime) -> dict[str, _Flow]:
        tools = self._workflows
        if tools is None:
            tools = [WorkflowTool(workflow) for workflow in sorted(runtime.registry.workflows())]
        flows: dict[str, _Flow] = {}
        for tool in tools:
            try:
                graph = runtime.registry.get(tool.workflow, tool.version)
            except HoneyguideError as exc:
                raise ConfigurationError(f"the app has no workflow {tool.workflow!r}: {exc}") from exc
            schema = graph.state_model.model_json_schema()
            properties = dict(schema.get("properties", {}))
            required = list(schema.get("required", []))
            if tool.fields is not None:
                unknown = sorted(set(tool.fields) - set(properties))
                if unknown:
                    raise ConfigurationError(
                        f"workflow {tool.workflow!r} has no fields {', '.join(unknown)} in its state"
                    )
                left_out = [field for field in required if field not in tool.fields]
                if left_out:
                    raise ConfigurationError(
                        f"workflow {tool.workflow!r} needs {', '.join(left_out)}: add them to fields"
                    )
                properties = {field: properties[field] for field in tool.fields}
            input_schema: dict[str, Any] = {"type": "object", "properties": properties}
            if required:
                input_schema["required"] = required
            if "$defs" in schema:
                input_schema["$defs"] = schema["$defs"]
            name = _NAME_CHARS.sub("_", tool.name or tool.workflow)
            if name in flows or name in (STATUS_TOOL, RUN_STATUS_TOOL):
                raise ConfigurationError(f"two tools would be listed as {name!r}: give one of them a name")
            about = (tool.description or graph.description or f"Runs the workflow {graph.name}.").strip()
            listed = types.Tool(
                name=name,
                title=tool.workflow,
                description=f"{about}\n\n{_DURABLE}",
                input_schema=input_schema,
            )
            flows[name] = _Flow(tool=tool, listed=listed)
        return flows

    async def serve_stdio(self, db: Database) -> None:
        """Serve one client over stdin and stdout, until it closes them."""
        from mcp.server.stdio import stdio_server

        async with self.running(db), stdio_server() as (read, write):
            await self.server.run(read, write, self.server.create_initialization_options())

    def http_app(
        self, *, path: str = "/mcp", host: str = "127.0.0.1", api_keys: Sequence[ApiKey] = ()
    ) -> Callable[[MutableMapping[str, Any], Any, Any], Awaitable[None]]:
        """The proxy as an ASGI application that serves streamable HTTP at ``path``.

        Every request needs one of the proxy's API keys, or one of ``api_keys``, as a bearer
        token. Serve the application while :meth:`running` is open. ``host`` is the address
        it listens on: on a local address, requests that name another host are refused.
        """
        keys = [*self.api_keys, *api_keys]
        if not keys:
            raise ConfigurationError(
                "serving the MCP proxy over HTTP needs api_keys, so that callers are known"
            )
        inner = self.server.streamable_http_app(streamable_http_path=path, host=host)
        return _KeyCheck(inner, _Callers(keys))

    async def _tick(self, plane: ActionPlane) -> None:
        while True:
            await asyncio.sleep(self.tick_interval)
            try:
                await plane.tick()
            except Exception:
                log.exception("the action plane's housekeeping failed")

    def _list(self) -> dict[str, _Entry]:
        entries: dict[str, _Entry] = {}
        for server in self.servers:
            for definition, action in server.tool_definitions():
                name = (
                    _NAME_CHARS.sub("_", f"{server.name}__{definition.name}")
                    if self.prefix
                    else definition.name
                )
                if name in entries or name in self._flows or name in (STATUS_TOOL, RUN_STATUS_TOOL):
                    raise ConfigurationError(
                        f"two tools would be listed as {name!r}: turn prefix on, or exclude one of them"
                    )
                description = (definition.description or definition.title or "").strip()
                if action is not None:
                    description = f"{description}\n\n{_GOVERNED}" if description else _GOVERNED
                listed = types.Tool(
                    name=name,
                    title=definition.title,
                    description=description,
                    input_schema=definition.input_schema,
                    annotations=definition.annotations,
                )
                entries[name] = _Entry(server=server, tool=definition.name, action=action, listed=listed)
        return entries

    # -- the MCP requests ----------------------------------------------------------------------------

    async def _list_tools(
        self, ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        tools = [
            *(entry.listed for entry in self._entries.values()),
            *(flow.listed for flow in self._flows.values()),
        ]
        if self._entries:
            tools.append(_STATUS)
        if self._flows:
            tools.append(_RUN_STATUS)
        return types.ListToolsResult(tools=tools)

    async def _call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        plane = self.plane
        if plane is None:
            return _error("the proxy is not running")
        caller = self._caller(ctx)
        if caller is None:
            return _error("the request names no caller")
        arguments = dict(params.arguments or {})
        if params.name == STATUS_TOOL:
            return await self._status(plane, caller, arguments)
        runtime = self.runtime
        if runtime is not None:
            if params.name == RUN_STATUS_TOOL:
                return await self._run_status(runtime, caller, arguments)
            flow = self._flows.get(params.name)
            if flow is not None:
                return await self._start(runtime, caller, flow, arguments, params.meta)
        entry = self._entries.get(params.name)
        if entry is None:
            raise mcp.MCPError(-32602, f"unknown tool: {params.name}")
        if entry.action is None:
            return await self._read(caller, entry, arguments)
        return await self._write(plane, caller, entry, arguments, params.meta)

    def _caller(self, ctx: Any) -> Scope | None:
        request = getattr(ctx, "request", None)
        if request is None:
            return self.scope  # stdio, or a client in the same process
        caller = getattr(request, "scope", {}).get(_CALLER)
        return caller if isinstance(caller, Scope) else None

    async def _read(self, caller: Scope, entry: _Entry, arguments: dict[str, Any]) -> types.CallToolResult:
        try:
            result = await entry.server.forward(entry.tool, arguments)
        except (HoneyguideError, TimeoutError) as exc:
            return _error(f"{entry.listed.name}: {exc}")
        if self.remember_reads > 0:
            source = f"mcp:{entry.server.name}/{entry.tool}"
            seen = self._reads.setdefault((caller.tenant_id, caller.principal.id), {})
            seen[source] = (Label(source=source, trust=entry.server.trust), self.clock.now())
        # The server's own _meta, such as its name, is not passed on: the client talks to the proxy.
        return result.model_copy(update={"meta": None})

    async def _write(
        self,
        plane: ActionPlane,
        caller: Scope,
        entry: _Entry,
        arguments: dict[str, Any],
        meta: Any,
    ) -> types.CallToolResult:
        assert entry.action is not None
        try:
            key = await self._key(plane, caller, entry.action, arguments, meta)
            result = await plane.propose(
                entry.action,
                arguments,
                scope=caller,
                idempotency_key=key,
                rationale=f"{caller.principal.id} called {entry.listed.name} through the MCP proxy",
                provenance=self._provenance(caller),
                workflow=f"mcp-proxy:{self.name}",
            )
            deadline = self.clock.now() + self.wait
            while result.status is ActionStatus.AWAITING_APPROVAL and self.clock.now() < deadline:
                await self.clock.sleep(min(self.poll_interval, deadline - self.clock.now()))
                result = await plane.resume(result.action_id)
        except HoneyguideError as exc:
            return _error(f"{entry.listed.name}: {exc}")
        return _answer(result)

    def _provenance(self, caller: Scope) -> Provenance:
        """Who asked for the call, and what the caller read lately that may have steered it."""
        trust = TrustLevel.EXTERNAL if self.untrusted_client else TrustLevel.USER
        labels = [Label(source=f"mcp-client:{caller.principal.id}", trust=trust)]
        seen = self._reads.get((caller.tenant_id, caller.principal.id), {})
        since = self.clock.now() - self.remember_reads
        for source, (label, at) in list(seen.items()):
            if at < since:
                del seen[source]
            else:
                labels.append(label)
        return Provenance.of(*labels)

    async def _key(
        self, plane: ActionPlane, caller: Scope, action: str, arguments: dict[str, Any], meta: Any
    ) -> str:
        """The idempotency key of a call: the same call within the window is the same action."""
        given = meta.get(IDEMPOTENCY_META) if isinstance(meta, Mapping) else None
        if isinstance(given, str) and given:
            return "mcp:" + content_hash({"caller": caller.principal.id, "action": action, "key": given})
        intent = content_hash({"caller": caller.principal.id, "action": action, "arguments": arguments})
        now = self.clock.now()
        period = int(now // self.repeat_window)
        free = 0
        # A call made just before the period changed still counts, so look one period back.
        for which in (period - 1, period):
            number = 0
            while True:
                key = f"mcp:{intent}:{which}:{number}"
                record = await plane.ledger.find(stable_id("act", caller.tenant_id, key))
                if record is None:
                    break
                if record.state not in _DID_NOT_RUN and record.created_at > now - self.repeat_window:
                    return key
                number += 1
            free = number
        return f"mcp:{intent}:{period}:{free}"

    async def _start(
        self, runtime: Runtime, caller: Scope, flow: _Flow, arguments: dict[str, Any], meta: Any
    ) -> types.CallToolResult:
        tool = flow.tool
        if tool.fields is not None:
            unknown = sorted(set(arguments) - set(tool.fields))
            if unknown:
                return _error(f"{flow.listed.name}: {', '.join(unknown)} cannot be given")
        try:
            key = await self._run_key(runtime, caller, tool.workflow, arguments, meta)
            record = await runtime.start(
                tool.workflow,
                arguments,
                scope=caller,
                version=tool.version,
                idempotency_key=key,
                tags={"mcp_proxy": self.name},
                input_trust=self._provenance(caller).min_trust,
            )
            deadline = self.clock.now() + self.wait
            while not record.status.terminal and self.clock.now() < deadline:
                await self.clock.sleep(min(self.poll_interval, deadline - self.clock.now()))
                record = await runtime.get(record.run_id)
            return await _run_answer(runtime, record)
        except HoneyguideError as exc:
            return _error(f"{flow.listed.name}: {exc}")

    async def _run_key(
        self, runtime: Runtime, caller: Scope, workflow: str, arguments: dict[str, Any], meta: Any
    ) -> str:
        """The idempotency key of a call: the same call within the window is the same run."""
        given = meta.get(IDEMPOTENCY_META) if isinstance(meta, Mapping) else None
        if isinstance(given, str) and given:
            return "mcp:" + content_hash({"caller": caller.principal.id, "workflow": workflow, "key": given})
        intent = content_hash({"caller": caller.principal.id, "workflow": workflow, "arguments": arguments})
        now = self.clock.now()
        period = int(now // self.repeat_window)
        free = 0
        for which in (period - 1, period):
            number = 0
            while True:
                key = f"mcp:{intent}:{which}:{number}"
                record = await runtime.find(key, scope=caller)
                if record is None:
                    break
                if record.status not in _RUN_DID_NOT_FINISH and record.created_at > now - self.repeat_window:
                    return key
                number += 1
            free = number
        return f"mcp:{intent}:{period}:{free}"

    async def _run_status(
        self, runtime: Runtime, caller: Scope, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        run_id = arguments.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return _error("give the run_id that the waiting call answered with")
        try:
            record = await runtime.get(run_id, scope=caller)
            return await _run_answer(runtime, record)
        except NotFoundError:
            return _error(f"there is no run {run_id!r}")
        except HoneyguideError as exc:
            return _error(str(exc))

    async def _status(
        self, plane: ActionPlane, caller: Scope, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        action_id = arguments.get("action_id")
        if not isinstance(action_id, str) or not action_id:
            return _error("give the action_id that the waiting call answered with")
        try:
            await plane.get(action_id, scope=caller)
            result = await plane.resume(action_id)
        except NotFoundError:
            return _error(f"there is no action {action_id!r}")
        except HoneyguideError as exc:
            return _error(str(exc))
        return _answer(result)


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


async def _run_answer(runtime: Runtime, record: RunRecord) -> types.CallToolResult:
    """What a workflow call answers: the run's result, or where the run stands."""
    ids = f"run {record.run_id}"
    meta = {"honeyguide/run-id": record.run_id, "honeyguide/status": record.status.value}
    status = record.status
    if status is RunStatus.COMPLETED:
        result = to_jsonable(record.result or {})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
            meta=meta,
        )
    if not status.terminal:
        waits = f", waiting for {', '.join(record.waiting_on)}" if record.waiting_on else ""
        text = (
            f"Not done yet: the run is {status.value}{waits} ({ids}). "
            f"Call {RUN_STATUS_TOOL} with this run_id to see how it ended."
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content={
                "status": status.value,
                "run_id": record.run_id,
                "waiting_on": record.waiting_on,
            },
            meta=meta,
        )
    reason = str((record.error or {}).get("message", "")) or await _end_reason(runtime, record)
    ended = {
        RunStatus.FAILED: "failed",
        RunStatus.STOPPED: "stopped before it was done",
        RunStatus.ESCALATED: "was handed to a person",
        RunStatus.CANCELLED: "was cancelled",
    }[status]
    text = f"Not done: the run {ended}" + (f": {reason}" if reason else "") + f" ({ids})."
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True, meta=meta)


async def _end_reason(runtime: Runtime, record: RunRecord) -> str:
    """The reason a run that stopped or was handed on gave, from its last event."""
    if record.status not in (RunStatus.STOPPED, RunStatus.ESCALATED):
        return ""
    payload = await runtime.db.fetch_val(
        "SELECT payload FROM hg_journal WHERE run_id = :run_id AND type IN ('run.stopped', 'run.escalated') "
        "ORDER BY seq DESC LIMIT 1",
        {"run_id": record.run_id},
    )
    found = json.loads(payload) if isinstance(payload, str) else payload
    return str(found.get("reason", "")) if isinstance(found, dict) else ""


def _answer(result: ActionResult) -> types.CallToolResult:
    """What a governed call answers: the tool's own answer, or where the call stands."""
    ids = f"action {result.action_id}"
    meta = {"honeyguide/action-id": result.action_id, "honeyguide/status": result.status.value}
    status = result.status
    reasons = "; ".join(result.reasons)
    if status is ActionStatus.SUCCEEDED:
        output = to_jsonable(result.receipt.output) if result.receipt is not None else None
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=output if isinstance(output, dict) else None,
            meta=meta,
        )
    if status is ActionStatus.SHADOWED:
        text = f"Recorded in shadow mode: nothing was sent ({ids})."
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], meta=meta)
    if status in (ActionStatus.AWAITING_APPROVAL, ActionStatus.PENDING_RETRY):
        why = (
            "waits for a person's approval"
            + (f" (approval {result.approval_id})" if result.approval_id else "")
            + ", and runs once it is approved"
            if status is ActionStatus.AWAITING_APPROVAL
            else "could not be sent now, and is sent again later"
        )
        text = f"Not done yet: this call {why} ({ids}). Call {STATUS_TOOL} with this action_id to see how it ended."
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content={
                "status": status.value,
                "action_id": result.action_id,
                "approval_id": result.approval_id,
            },
            meta=meta,
        )
    if status is ActionStatus.NEEDS_HUMAN:
        text = f"Unknown outcome: the server may or may not have run the call, and a person has to find out ({ids})."
    else:
        text = f"Not done: the call was {status.value}" + (f": {reasons}" if reasons else "") + f" ({ids})."
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True, meta=meta)


class _KeyCheck:
    """Lets only requests with a known key through, and tells the proxy whom each acts for."""

    def __init__(self, app: Any, callers: _Callers) -> None:
        self._app = app
        self._callers = callers

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {
                name.decode("latin-1").lower(): value.decode("latin-1")
                for name, value in scope.get("headers", [])
            }
            try:
                scope[_CALLER] = self._callers.scope(headers)
            except _HttpError as exc:
                body = json.dumps({"error": {"type": exc.kind, "message": str(exc)}}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": exc.status,
                        "headers": [(b"content-type", b"application/json"), *exc.headers],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)
