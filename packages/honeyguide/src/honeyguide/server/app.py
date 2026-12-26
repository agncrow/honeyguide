"""Runs and approvals over HTTP, as a small ASGI application.

:func:`api_app` puts a :class:`~honeyguide.runtime.Runtime`, and the action plane of an
application that writes, behind HTTP. Run it with any ASGI server, or with
``honeyguide serve``. It needs nothing beyond Honeyguide itself.

Every route but the health check needs a key, sent as ``Authorization: Bearer <key>``. A
key belongs to a tenant and acts as a principal (see :class:`ApiKey`), and a run or an
approval request of another tenant is reported as not found.

Bodies and answers are JSON. Runs:

* ``POST /v1/runs``: start a run. Body: ``workflow`` and ``input``, and optionally
  ``version``, ``tags``, ``idempotency_key`` (or an ``Idempotency-Key`` header),
  ``priority``, ``budget``, ``start_at``, ``mode`` (``live`` or ``shadow``) and
  ``input_trust``. As with :meth:`Runtime.start <honeyguide.runtime.Runtime.start>`, the
  input counts as the caller's own (``"user"``); send ``"external"`` when it was written
  outside the tenant, such as a web form or an inbound email. Answers the run with status
  201; the same idempotency key gives the same run.
* ``GET /v1/runs``: the tenant's newest runs. Query: ``status``, ``workflow``, ``limit``.
* ``GET /v1/runs/{run_id}``: one run.
* ``GET /v1/runs/{run_id}/events``: the run's journal after ``?after=<seq>``, with the
  run's status. With ``Accept: text/event-stream`` the events come as server-sent events
  as they are written, until the run ends. Each has the event's ``seq`` as its id, so a
  ``Last-Event-ID`` header resumes a broken stream. The last one, ``end``, holds the run.
* ``GET /v1/runs/{run_id}/trace``: everything the run did, in the format evaluations read.
* ``POST /v1/runs/{run_id}/signals``: body ``name``, ``payload`` and ``dedupe_key``.
* ``POST /v1/runs/{run_id}/cancel``, and ``POST /v1/runs/{run_id}/retry`` with an optional
  ``discard_in_flight``.

Events and approvals:

* ``POST /v1/events/{name}``: publish an application event to the workflows that
  subscribed to it with :meth:`Runtime.on_event <honeyguide.runtime.Runtime.on_event>`.
  Body: ``payload`` and ``dedupe_key``. Answers the runs it started.
* ``GET /v1/approvals``: the tenant's requests, oldest first. Query: ``status``
  (``pending`` by default, ``all`` for any) and ``limit``.
* ``GET /v1/approvals/inbox``: the pending requests the caller may decide.
* ``GET /v1/approvals/{approval_id}``: one request, with the exact change.
* ``POST /v1/approvals/{approval_id}/approve`` and ``.../reject``: body ``comment``, and
  ``diff_hash`` to make sure the change approved is the one the person was shown.
* ``POST /v1/slack/interactions``: where Slack sends the presses of Approve and Reject
  in its messages, when the service has :class:`~honeyguide.server.SlackApprovals`.
  Slack signs these calls, so they need no key.
* ``GET /v1/me``: the tenant and the principal a request with the key acts as.
* ``GET /v1/health``: ``{"status": "ok"}``, without a key.

Errors come back as ``{"error": {"type": ..., "message": ...}}`` with a fitting status.
A browser request from another site is refused, so a page elsewhere cannot use the
sign-in of a proxy in front of the service.

``GET /inbox`` serves the approvals page, where a person decides the requests waiting
for them. Each shows what the agent wants to do, why a person must decide, the exact change
field by field, and the agent's own reason, marked as not checked. Approve and Reject send
the hash of the change shown, so a change that moved meanwhile is not decided.

A person signs in with a key of their own, such as
``ApiKey(key, tenant="acme", principal="dana", roles=("approver",))``. The page keeps it in
the browser tab and forgets it when the tab is closed. Behind a sign-in proxy that adds a
front-end key (``acts_for_users``) and the ``Honeyguide-User`` and ``Honeyguide-Roles``
headers, replacing any the browser sent, the page needs no key. ``approvals_page=False``
turns the page off.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Annotated, Any, Literal, TypeVar
from urllib.parse import parse_qs

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from honeyguide.actions import ApprovalError, ApprovalRequest, ApprovalStatus, ApprovalStore
from honeyguide.core import DEFAULT_TENANT, RunStatus
from honeyguide.core.budget import Budget
from honeyguide.core.canonical import to_jsonable
from honeyguide.core.errors import (
    BudgetExceededError,
    ConcurrentUpdateError,
    ConfigurationError,
    HoneyguideError,
    KillSwitchEngagedError,
    NotFoundError,
    RateLimitedError,
    TenantIsolationError,
    ValidationFailedError,
    VersionConflictError,
    VersionUnavailableError,
)
from honeyguide.core.journal import RunRecord
from honeyguide.core.provenance import TrustLevel
from honeyguide.core.scope import Principal, Scope
from honeyguide.runtime import Runtime

from .slack import APPROVE, REJECT, SlackApprovals, SlackError
from .webhooks import Target, Webhook, WebhookDispatcher

__all__ = ["ApiApp", "ApiKey", "api_app"]

logger = logging.getLogger("honeyguide.server")

_AsgiScope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

TENANT_HEADER = "honeyguide-tenant"
USER_HEADER = "honeyguide-user"
ROLES_HEADER = "honeyguide-roles"


@dataclass(frozen=True)
class ApiKey:
    """A key the service accepts, and whom a request with it acts for.

    * ``tenant``: the tenant of every request made with the key. ``None`` lets each
      request name its tenant in a ``Honeyguide-Tenant`` header, for a service in front of
      many tenants that has already checked who may act for which.
    * ``principal`` and ``roles``: who the requests act as. Runs started with the key are
      started for this principal, and decisions on approvals are recorded as its own.
    * ``acts_for_users``: the key belongs to a front end that signs its users in itself,
      such as a chat app or a web page. A request may then name the person in a
      ``Honeyguide-User`` header, with their roles in ``Honeyguide-Roles`` separated by
      commas, and acts as that person. Give such a key only to code you run.
    """

    key: str = field(repr=False)
    tenant: str | None = DEFAULT_TENANT
    principal: str = "api"
    roles: tuple[str, ...] = ()
    acts_for_users: bool = False

    def __post_init__(self) -> None:
        if not self.key:
            raise ConfigurationError("an API key cannot be empty")
        object.__setattr__(self, "roles", tuple(self.roles))


class _HttpError(Exception):
    def __init__(
        self, status: int, kind: str, message: str, headers: Sequence[tuple[bytes, bytes]] = ()
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.headers = list(headers)


class _Callers:
    """Whom a request acts for, from its headers and the keys the service accepts."""

    def __init__(self, api_keys: Sequence[ApiKey], anonymous: ApiKey | None = None) -> None:
        self._keys = [(key.key.encode(), key) for key in api_keys]
        self._anonymous = anonymous

    def scope(self, headers: Mapping[str, str]) -> Scope:
        key = self.key(headers)
        tenant = key.tenant
        named = headers.get(TENANT_HEADER)
        if tenant is None:
            if not named:
                raise _HttpError(400, "invalid_request", "name the tenant in the Honeyguide-Tenant header")
            tenant = named
        elif named and named != tenant:
            raise _HttpError(403, "forbidden", "this key belongs to another tenant")
        user = headers.get(USER_HEADER)
        if user:
            if not key.acts_for_users:
                raise _HttpError(403, "forbidden", "this key may not act for a user")
            roles = tuple(role.strip() for role in headers.get(ROLES_HEADER, "").split(",") if role.strip())
            principal = Principal(id=user, kind="user", roles=roles)
        else:
            principal = Principal(id=key.principal, kind="service", roles=key.roles)
        try:
            return Scope(tenant_id=tenant, principal=principal)
        except ValidationError as exc:
            raise _HttpError(400, "invalid_request", "the tenant or the user is not valid") from exc

    def key(self, headers: Mapping[str, str]) -> ApiKey:
        value = headers.get("authorization", "")
        if value[:7].lower() == "bearer ":
            token = value[7:].strip().encode()
            found: ApiKey | None = None
            for secret, key in self._keys:
                # Every key is compared, so the time taken does not tell which one was close.
                if hmac.compare_digest(token, secret) and found is None:
                    found = key
            if found is not None:
                return found
        elif not value and self._anonymous is not None:
            return self._anonymous
        raise _HttpError(
            401, "unauthorized", "a valid bearer token is required", [(b"www-authenticate", b"Bearer")]
        )


# -- request bodies ------------------------------------------------------------------------------


def _indexable(value: str) -> str:
    """Names and keys are indexed, and Postgres has no room for a long one in an index."""
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        raise ValueError("is not valid text: it holds half of a surrogate pair") from None
    if size > _KEY_BYTES:
        raise ValueError(f"may be at most {_KEY_BYTES} bytes long")
    return value


_KEY_BYTES = 1000
_Key = Annotated[str, AfterValidator(_indexable)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _StartRun(_Body):
    workflow: str = Field(min_length=1)
    input: dict[str, Any] = Field(default_factory=dict)
    version: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    idempotency_key: _Key | None = None
    priority: int = 0
    budget: Budget | None = None
    start_at: float | None = None
    mode: Literal["live", "shadow"] = "live"
    input_trust: Literal["external", "user"] = "user"


class _Signal(_Body):
    name: _Key = Field(min_length=1)
    payload: Any = None
    dedupe_key: _Key | None = None


class _Retry(_Body):
    discard_in_flight: bool = False


class _Publish(_Body):
    payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: _Key | None = None


class _Decision(_Body):
    comment: str = ""
    diff_hash: str | None = None


_BodyT = TypeVar("_BodyT", bound=_Body)


# -- the application -----------------------------------------------------------------------------


@dataclass
class _Call:
    """One request, as the routes see it."""

    method: str
    params: dict[str, str]
    query: dict[str, list[str]]
    headers: dict[str, str]
    caller: Scope
    receive: _Receive
    send: _Send

    def one(self, name: str, default: str | None = None) -> str | None:
        values = self.query.get(name)
        return values[-1] if values else default

    def number(self, name: str, default: int, *, low: int, high: int) -> int:
        raw = self.one(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise _HttpError(400, "invalid_request", f"{name} must be a whole number") from exc
        if not low <= value <= high:
            raise _HttpError(400, "invalid_request", f"{name} must be between {low} and {high}")
        return value


_Handler = Callable[["ApiApp", _Call], Awaitable[tuple[int, Any] | None]]


class ApiApp:
    """The ASGI application. Create it with :func:`api_app`."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        plane: Any = None,
        api_keys: Sequence[ApiKey],
        anonymous: ApiKey | None = None,
        webhooks: Sequence[Webhook] = (),
        slack: SlackApprovals | None = None,
        targets: Sequence[Target] = (),
        dispatcher: WebhookDispatcher | None = None,
        approvals_page: bool = True,
        max_body_bytes: int = 1024 * 1024,
        poll_interval: float = 0.25,
        heartbeat: float = 15.0,
    ) -> None:
        self.runtime = runtime
        self.plane = plane if plane is not None else runtime.services.actions
        store = getattr(self.plane, "approvals", None)
        self.approvals = (
            store if isinstance(store, ApprovalStore) else ApprovalStore(runtime.db, runtime.clock)
        )
        self._callers = _Callers(api_keys, anonymous)
        self.slack = slack
        self.dispatcher = dispatcher
        sending: list[Target] = [*webhooks, *([slack] if slack is not None else []), *targets]
        if self.dispatcher is None and sending:
            self.dispatcher = WebhookDispatcher(runtime.db, sending, clock=runtime.clock)
        self._http: httpx.AsyncClient | None = None
        self._approvals_page = approvals_page
        self._max_body = max_body_bytes
        self._poll_interval = poll_interval
        self._heartbeat = heartbeat
        self._dispatching: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._streams_end = False

    # -- lifespan ---------------------------------------------------------------------------

    def end_streams(self) -> None:
        """End the event streams that clients have open. Call it when the server is told to stop.

        An ASGI server waits for its open answers before it stops, and a stream is open until
        its run ends, which can take days. A client goes on with ``Last-Event-ID`` where its
        stream ended. ``honeyguide serve`` calls this itself.
        """
        self._streams_end = True

    async def startup(self) -> None:
        """Start sending webhooks, when there are any. The ASGI server calls this."""
        self._streams_end = False
        if self.dispatcher is not None and self._dispatching is None:
            await self.dispatcher.migrate()
            self._stop = asyncio.Event()
            self._dispatching = asyncio.create_task(self.dispatcher.run(stop=self._stop))

    async def shutdown(self) -> None:
        """Stop sending webhooks. Deliveries not yet sent are sent after the next start."""
        if self._dispatching is not None:
            self._stop.set()
            with contextlib.suppress(asyncio.CancelledError):
                await self._dispatching
            self._dispatching = None
        if self.dispatcher is not None:
            await self.dispatcher.aclose()
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def __call__(self, scope: _AsgiScope, receive: _Receive, send: _Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        try:
            await self._handle(scope, receive, send)
        except _HttpError as exc:
            await self._json(send, exc.status, _error(exc.kind, str(exc)), exc.headers)

    async def _lifespan(self, receive: _Receive, send: _Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self.startup()
                except Exception as exc:
                    logger.exception("the API service could not start")
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.shutdown()
                await send({"type": "lifespan.shutdown.complete"})
                return

    # -- plumbing ---------------------------------------------------------------------------

    @staticmethod
    async def _json(send: _Send, status: int, body: Any, headers: Sequence[tuple[bytes, bytes]] = ()) -> None:
        payload = json.dumps(to_jsonable(body), ensure_ascii=False).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (b"cache-control", b"no-store"),
                    *headers,
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    def _caller(self, headers: Mapping[str, str]) -> Scope:
        return self._callers.scope(headers)

    async def _raw(self, receive: _Receive) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise _HttpError(400, "invalid_request", "the client went away")
            chunk = message.get("body") or b""
            size += len(chunk)
            if size > self._max_body:
                raise _HttpError(413, "invalid_request", f"the body is larger than {self._max_body} bytes")
            chunks.append(chunk)
            if not message.get("more_body"):
                return b"".join(chunks)

    async def _read(self, receive: _Receive) -> dict[str, Any]:
        raw = (await self._raw(receive)).strip()
        if not raw:
            return {}
        try:
            body = json.loads(raw, parse_constant=_not_json)
        except ValueError as exc:
            raise _HttpError(400, "invalid_request", "the body is not JSON") from exc
        except RecursionError as exc:
            raise _HttpError(400, "invalid_request", "the body is nested too deeply") from exc
        if not isinstance(body, dict):
            raise _HttpError(400, "invalid_request", "the body must be a JSON object")
        return body

    async def _body(self, call: _Call, model: type[_BodyT]) -> _BodyT:
        raw = await self._read(call.receive)
        try:
            return model.model_validate(raw)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'body'}: {error['msg']}"
                for error in exc.errors()[:5]
            )
            raise _HttpError(422, "invalid_request", problems) from exc

    # -- routing ----------------------------------------------------------------------------

    async def _handle(self, scope: _AsgiScope, receive: _Receive, send: _Send) -> None:
        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        handler: _Handler | None = None
        params: dict[str, str] = {}
        allowed: list[str] = []
        for route_method, pattern, route in _ROUTES:
            match = pattern.match(path)
            if match is None:
                continue
            allowed.append(route_method)
            if route_method == method:
                handler, params = route, match.groupdict()
                break
        if handler is None:
            if allowed:
                raise _HttpError(
                    405,
                    "invalid_request",
                    f"use {' or '.join(sorted(set(allowed)))}",
                    [(b"allow", ", ".join(sorted(set(allowed))).encode())],
                )
            raise _HttpError(404, "not_found", f"there is nothing at {path}")
        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope.get("headers") or ()
        }
        if handler is _health:
            await self._json(send, 200, {"status": "ok"})
            return
        if handler is _page:
            await self._page(path, send)
            return
        if handler is _slack:
            await self._slack_interaction(headers, receive, send)
            return
        # Browsers say where a request comes from. One from another site could ride on
        # the sign-in of a proxy in front of the service, so it is refused; clients other
        # than browsers do not send the header.
        if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise _HttpError(403, "forbidden", "requests from other sites are refused")
        call = _Call(
            method=method,
            params=params,
            query=parse_qs(scope.get("query_string", b"").decode("latin-1")),
            headers=headers,
            caller=self._caller(headers),
            receive=receive,
            send=send,
        )
        try:
            answer = await handler(self, call)
        except _HttpError:
            raise
        except Exception as exc:
            status, kind, message = _error_status(exc)
            if status >= 500:
                logger.exception("the API failed on %s %s", method, path, exc_info=exc)
            await self._json(send, status, _error(kind, message))
            return
        if answer is not None:
            await self._json(send, answer[0], answer[1])

    async def me(self, call: _Call) -> tuple[int, Any]:
        principal = call.caller.principal
        return 200, {
            "tenant": call.caller.tenant_id,
            "principal": {"id": principal.id, "kind": principal.kind, "roles": list(principal.roles)},
        }

    # -- the approvals page -------------------------------------------------------------------

    async def _page(self, path: str, send: _Send) -> None:
        if not self._approvals_page:
            raise _HttpError(404, "not_found", f"there is nothing at {path}")
        if path.endswith("/"):
            # A relative address keeps any prefix the service is served under.
            await send(
                {
                    "type": "http.response.start",
                    "status": 308,
                    "headers": [(b"location", b"../inbox"), (b"content-length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        name, content_type = _PAGE_FILES[path.removeprefix("/inbox").lstrip("/")]
        body = _page_file(name)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", content_type),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"content-security-policy", _PAGE_POLICY),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    # -- runs -------------------------------------------------------------------------------

    async def start_run(self, call: _Call) -> tuple[int, Any]:
        body = await self._body(call, _StartRun)
        key = body.idempotency_key or call.headers.get("idempotency-key") or None
        if key is not None and len(key.encode()) > _KEY_BYTES:
            raise _HttpError(
                422, "invalid_request", f"the Idempotency-Key may be at most {_KEY_BYTES} bytes long"
            )
        record = await self.runtime.start(
            body.workflow,
            body.input,
            scope=call.caller,
            version=body.version,
            mode=body.mode,
            budget=body.budget,
            tags=body.tags,
            idempotency_key=key,
            priority=body.priority,
            start_at=body.start_at,
            input_trust=TrustLevel.USER if body.input_trust == "user" else TrustLevel.EXTERNAL,
        )
        return 201, _run(record)

    async def list_runs(self, call: _Call) -> tuple[int, Any]:
        status = call.one("status")
        if status is not None and status not in {member.value for member in RunStatus}:
            raise _HttpError(400, "invalid_request", f"unknown status {status!r}")
        runs = await self.runtime.list_runs(
            scope=call.caller,
            status=status,
            workflow=call.one("workflow"),
            limit=call.number("limit", 50, low=1, high=500),
        )
        return 200, {"runs": [_run(record) for record in runs]}

    async def get_run(self, call: _Call) -> tuple[int, Any]:
        return 200, _run(await self.runtime.get(call.params["run_id"], scope=call.caller))

    async def run_events(self, call: _Call) -> tuple[int, Any] | None:
        run_id = call.params["run_id"]
        after = call.number("after", 0, low=0, high=2**62)
        if "text/event-stream" in call.headers.get("accept", ""):
            resume = call.headers.get("last-event-id", "")
            if re.fullmatch(r"[0-9]{1,18}", resume):  # anything else is not an id of this stream
                after = max(after, int(resume))
            await self._stream_events(call, run_id, after)
            return None
        record = await self.runtime.get(run_id, scope=call.caller)
        limit = call.number("limit", 1000, low=1, high=10_000)
        events = await self.runtime.store.load_events(run_id, after_seq=after, limit=limit)
        return 200, {
            "run_id": run_id,
            "status": record.status.value,
            "events": [event.model_dump(mode="json") for event in events],
        }

    async def _stream_events(self, call: _Call, run_id: str, after: int) -> None:
        # Asking for the run first answers 404 for an unknown run before the stream begins.
        await self.runtime.get(run_id, scope=call.caller)
        await call.send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-store"),
                    (b"x-accel-buffering", b"no"),
                ],
            }
        )
        gone = asyncio.Event()

        async def watch() -> None:
            while True:
                message = await call.receive()
                if message["type"] == "http.disconnect":
                    gone.set()
                    return

        watcher = asyncio.create_task(watch())
        try:
            await self._follow(call.send, run_id, after, gone)
        except Exception:
            # The answer has begun, so it cannot become an error any more: end the stream,
            # and the client resumes with Last-Event-ID.
            logger.exception("the event stream of run %s failed", run_id)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            if not gone.is_set():
                await call.send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _follow(self, send: _Send, run_id: str, after: int, gone: asyncio.Event) -> None:
        """Send a run's events as they are written, until the run ends, the client goes or the
        server stops."""

        async def chunk(text: str) -> None:
            await send({"type": "http.response.body", "body": text.encode(), "more_body": True})

        loop = asyncio.get_running_loop()
        quiet_since = loop.time()
        cursor = after
        while not gone.is_set() and not self._streams_end:
            # The status is read before the events, so the events that end a run are always
            # sent before the stream says it has ended.
            record = await self.runtime.get(run_id)
            events = await self.runtime.store.load_events(run_id, after_seq=cursor, limit=500)
            for event in events:
                cursor = event.seq
                # As ASCII: some clients take characters such as U+2028 for the end of a line.
                data = json.dumps(event.model_dump(mode="json"))
                await chunk(f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n")
            if events:
                quiet_since = loop.time()
                continue
            if record.status.terminal:
                data = json.dumps(to_jsonable(_run(record)))
                await chunk(f"event: end\ndata: {data}\n\n")
                return
            if loop.time() - quiet_since >= self._heartbeat:
                await chunk(": still running\n\n")
                quiet_since = loop.time()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(gone.wait(), self._poll_interval)

    async def run_trace(self, call: _Call) -> tuple[int, Any]:
        trace = await self.runtime.trace(call.params["run_id"], scope=call.caller)
        return 200, trace.model_dump(mode="json")

    async def signal(self, call: _Call) -> tuple[int, Any]:
        body = await self._body(call, _Signal)
        delivered = await self.runtime.signal(
            call.params["run_id"], body.name, body.payload, scope=call.caller, dedupe_key=body.dedupe_key
        )
        return 200, {"delivered": delivered}

    async def cancel(self, call: _Call) -> tuple[int, Any]:
        run_id = call.params["run_id"]
        await self.runtime.get(run_id, scope=call.caller)
        return 200, {"cancelled": await self.runtime.cancel(run_id, scope=call.caller)}

    async def retry(self, call: _Call) -> tuple[int, Any]:
        body = await self._body(call, _Retry)
        requeued = await self.runtime.retry(
            call.params["run_id"], scope=call.caller, discard_in_flight=body.discard_in_flight
        )
        return 200, {"requeued": requeued}

    async def publish(self, call: _Call) -> tuple[int, Any]:
        body = await self._body(call, _Publish)
        started = await self.runtime.publish(
            call.params["name"], body.payload, scope=call.caller, dedupe_key=body.dedupe_key
        )
        return 200, {"runs": [_run(record) for record in started]}

    # -- approvals --------------------------------------------------------------------------

    async def list_approvals(self, call: _Call) -> tuple[int, Any]:
        wanted = call.one("status") or "pending"
        status: ApprovalStatus | None = None
        if wanted != "all":
            try:
                status = ApprovalStatus(wanted)
            except ValueError as exc:
                raise _HttpError(400, "invalid_request", f"unknown status {wanted!r}") from exc
        requests = await self.approvals.list_requests(
            tenant_id=call.caller.tenant_id, status=status, limit=call.number("limit", 100, low=1, high=1000)
        )
        return 200, {"approvals": [_approval(request) for request in requests]}

    async def inbox(self, call: _Call) -> tuple[int, Any]:
        requests = await self.approvals.inbox(call.caller, limit=call.number("limit", 100, low=1, high=1000))
        return 200, {"approvals": [_approval(request) for request in requests]}

    async def get_approval(self, call: _Call) -> tuple[int, Any]:
        request = await self.approvals.get(call.params["approval_id"], tenant_id=call.caller.tenant_id)
        return 200, _approval(request)

    async def decide(self, call: _Call) -> tuple[int, Any]:
        body = await self._body(call, _Decision)
        approval_id = call.params["approval_id"]
        request = await self.approvals.get(approval_id, tenant_id=call.caller.tenant_id)
        if body.diff_hash is not None and body.diff_hash != request.diff_hash:
            raise _HttpError(409, "conflict", "the change was not the one shown: fetch the request again")
        if request.status.final:
            raise _HttpError(409, "conflict", f"the request is already {request.status.value}")
        try:
            decided = await self.approvals.decide(
                approval_id,
                scope=call.caller,
                approve=call.params["decision"] == "approve",
                comment=body.comment,
            )
        except ApprovalError as exc:
            current = await self.approvals.get(approval_id)
            if current.status.final:
                raise _HttpError(409, "conflict", str(exc)) from exc
            raise _HttpError(403, "forbidden", str(exc)) from exc
        await self._continue_writes()
        return 200, _approval(decided)

    async def _continue_writes(self) -> None:
        """Let the plane go on with the decided write now, rather than at its next round."""
        tick = getattr(self.plane, "tick", None)
        if tick is None:
            return
        try:
            await tick()
        except Exception:
            # The decision is recorded; the worker's next round continues the write.
            logger.exception("the action plane's round after a decision failed")

    # -- Slack --------------------------------------------------------------------------------

    def _slack_client(self, slack: SlackApprovals) -> httpx.AsyncClient:
        if slack.client is not None:
            return slack.client
        if self._http is None:
            self._http = httpx.AsyncClient()
        return self._http

    async def _slack_interaction(self, headers: Mapping[str, str], receive: _Receive, send: _Send) -> None:
        slack = self.slack
        if slack is None:
            raise _HttpError(404, "not_found", "this service does not take Slack interactions")
        raw = await self._raw(receive)
        signed = slack.verify(
            raw,
            timestamp=headers.get("x-slack-request-timestamp", ""),
            signature=headers.get("x-slack-signature", ""),
            now=self.runtime.clock.now(),
        )
        if not signed:
            raise _HttpError(401, "unauthorized", "the request is not signed by Slack")
        try:
            payload = json.loads(parse_qs(raw.decode())["payload"][0])
        except (KeyError, IndexError, ValueError, UnicodeDecodeError) as exc:
            raise _HttpError(400, "invalid_request", "the request has no interaction payload") from exc
        # Slack wants an answer within three seconds, so the press is answered first and
        # handled after.
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})
        try:
            await self._slack_actions(slack, payload)
        except Exception:
            logger.exception("a Slack interaction failed")

    async def _slack_actions(self, slack: SlackApprovals, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict) or payload.get("type") != "block_actions":
            return
        client = self._slack_client(slack)
        user_id = str((payload.get("user") or {}).get("id") or "")
        response_url = payload.get("response_url")
        container = payload.get("container") or {}
        channel = container.get("channel_id") or (payload.get("channel") or {}).get("id")
        ts = container.get("message_ts")

        # What is decided stands, whether or not Slack can show it: the message is updated by
        # the dispatcher too, and the write must not wait for Slack.
        async def tell(text: str) -> None:
            """A message only the person who pressed the button sees."""
            if isinstance(response_url, str) and response_url.startswith("https://"):
                try:
                    await client.post(
                        response_url,
                        json={"response_type": "ephemeral", "replace_original": False, "text": text},
                        timeout=slack.timeout,
                    )
                except httpx.HTTPError as exc:
                    logger.warning("Slack did not take a message to %s: %s", user_id, exc)

        async def refresh(request: ApprovalRequest) -> None:
            if channel and ts:
                try:
                    await slack.call(
                        client, "chat.update", {"channel": channel, "ts": ts, **slack.render(request)}
                    )
                except (SlackError, httpx.HTTPError) as exc:
                    logger.warning("the Slack message of %s was not updated: %s", request.approval_id, exc)

        async def press(approve: bool, approval_id: str, shown_hash: str) -> None:
            principal = await slack.principal(user_id)
            if principal is None:
                await tell(
                    "Honeyguide does not know you yet, so you cannot decide this request. Ask to be added."
                )
                return
            try:
                request = await self.approvals.get(approval_id, tenant_id=slack.tenant)
            except NotFoundError:
                await tell("This request no longer exists.")
                return
            if shown_hash != request.diff_hash:
                await tell("The change is no longer the one this message shows, so nothing was decided.")
                return
            if request.status.final:
                await tell(f"This request is already {request.status.value}.")
                await refresh(request)
                return
            try:
                decided = await self.approvals.decide(
                    approval_id,
                    scope=Scope(tenant_id=slack.tenant, principal=principal),
                    approve=approve,
                    comment="in Slack",
                )
            except ApprovalError as exc:
                await tell(f"Nothing was decided: {exc}.")
                return
            await refresh(decided)
            await self._continue_writes()

        for action in payload.get("actions") or []:
            if not isinstance(action, dict) or action.get("action_id") not in (APPROVE, REJECT):
                continue
            try:
                value = json.loads(action.get("value") or "{}")
                approval_id = str(value["approval_id"])
                shown_hash = str(value["diff_hash"])
            except (ValueError, KeyError, TypeError):
                continue
            try:
                await press(action["action_id"] == APPROVE, approval_id, shown_hash)
            except Exception:
                logger.exception("a press of a button in Slack failed")
                await tell("Something went wrong, so your press may not have counted. Please press again.")


async def _health(app: ApiApp, call: _Call) -> None:  # pragma: no cover - answered in _handle
    return None


async def _slack(app: ApiApp, call: _Call) -> None:  # pragma: no cover - answered in _handle
    return None


async def _page(app: ApiApp, call: _Call) -> None:  # pragma: no cover - answered in _handle
    return None


_PAGE_FILES = {
    "": ("inbox.html", b"text/html; charset=utf-8"),
    "app.js": ("inbox.js", b"text/javascript; charset=utf-8"),
    "app.css": ("inbox.css", b"text/css; charset=utf-8"),
}
# The page runs only its own script and style, talks only to this service, and cannot be
# framed by another site.
_PAGE_POLICY = (
    b"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    b"img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@functools.cache
def _page_file(name: str) -> bytes:
    return (resources.files("honeyguide.server") / "static" / name).read_bytes()


def _route(path: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")


_ROUTES: list[tuple[str, re.Pattern[str], _Handler]] = [
    ("GET", _route("/v1/health"), _health),
    ("GET", re.compile(r"^/inbox(?:/|/app\.js|/app\.css)?$"), _page),
    ("POST", _route("/v1/slack/interactions"), _slack),
    ("GET", _route("/v1/me"), ApiApp.me),
    ("POST", _route("/v1/runs"), ApiApp.start_run),
    ("GET", _route("/v1/runs"), ApiApp.list_runs),
    ("GET", _route("/v1/runs/{run_id}"), ApiApp.get_run),
    ("GET", _route("/v1/runs/{run_id}/events"), ApiApp.run_events),
    ("GET", _route("/v1/runs/{run_id}/trace"), ApiApp.run_trace),
    ("POST", _route("/v1/runs/{run_id}/signals"), ApiApp.signal),
    ("POST", _route("/v1/runs/{run_id}/cancel"), ApiApp.cancel),
    ("POST", _route("/v1/runs/{run_id}/retry"), ApiApp.retry),
    ("POST", _route("/v1/events/{name}"), ApiApp.publish),
    ("GET", _route("/v1/approvals"), ApiApp.list_approvals),
    ("GET", _route("/v1/approvals/inbox"), ApiApp.inbox),
    ("GET", _route("/v1/approvals/{approval_id}"), ApiApp.get_approval),
    (
        "POST",
        re.compile(r"^/v1/approvals/(?P<approval_id>[^/]+)/(?P<decision>approve|reject)$"),
        ApiApp.decide,
    ),
]


# -- answers -------------------------------------------------------------------------------------


def _not_json(constant: str) -> Any:
    """Python reads ``NaN`` and ``Infinity``, which JSON does not have."""
    raise ValueError(f"{constant} is not JSON")


def _error(kind: str, message: str) -> dict[str, Any]:
    return {"error": {"type": kind, "message": message}}


def _run(record: RunRecord) -> dict[str, Any]:
    return record.model_dump(mode="json")


def _approval(request: ApprovalRequest) -> dict[str, Any]:
    body = request.model_dump(mode="json")
    body["risk"] = getattr(request.risk, "name", str(request.risk)).lower()
    body["remaining"] = request.remaining
    return body


def _error_status(exc: BaseException) -> tuple[int, str, str]:
    """The status, type and message an error is answered with."""
    message = str(exc) or type(exc).__name__
    if isinstance(exc, NotFoundError | VersionUnavailableError):
        return 404, "not_found", message
    if isinstance(exc, ValidationFailedError):
        return 422, "invalid_input", message
    if isinstance(exc, TenantIsolationError):
        return 403, "forbidden", message
    if isinstance(exc, BudgetExceededError):
        return 402, "budget_exceeded", message
    if isinstance(exc, KillSwitchEngagedError):
        return 423, "kill_switch", message
    if isinstance(exc, RateLimitedError):
        return 429, "rate_limited", message
    if isinstance(exc, ConcurrentUpdateError | VersionConflictError):
        return 409, "conflict", message
    if isinstance(exc, ConfigurationError):
        return 500, "configuration", message
    if isinstance(exc, HoneyguideError):
        return 400, "invalid_request", message
    return 500, "internal", f"the service failed: {type(exc).__name__}"


def api_app(
    runtime: Runtime,
    *,
    plane: Any = None,
    api_keys: Collection[ApiKey | str] = (),
    webhooks: Sequence[Webhook] = (),
    slack: SlackApprovals | None = None,
    targets: Sequence[Target] = (),
    approvals_page: bool = True,
    allow_anonymous: bool = False,
    max_body_bytes: int = 1024 * 1024,
) -> ApiApp:
    """Put a runtime, and its action plane, behind HTTP.

    ::

        app = api_app(runtime, api_keys=[ApiKey(os.environ["HONEYGUIDE_API_KEY"], tenant="acme")])

    ``app`` is an ASGI application: run it with any ASGI server. A key given as a plain
    string belongs to the ``default`` tenant and acts as the service principal ``api``.

    * ``plane``: the action plane, when the application writes. The runtime's own is used
      when not given. Approvals are decided through it, so a decided write goes on at once.
    * ``webhooks``: where to send notifications. The application sends them while it runs,
      from a :class:`~honeyguide.server.WebhookDispatcher`.
    * ``slack``: ask for approvals in a Slack channel, with buttons to decide them. See
      :class:`~honeyguide.server.SlackApprovals`.
    * ``targets``: other places the dispatcher sends to, such as an
      :class:`~honeyguide.server.OtlpExporter` for the traces of runs that end.
    * ``approvals_page``: serve the approvals page at ``/inbox`` (see the module).
    * ``allow_anonymous``: serve requests without a key, as the service principal
      ``anonymous`` of the ``default`` tenant. Only for a test, or a network you control.

    Without keys the service refuses to start, unless ``allow_anonymous`` is set.
    """
    keys = [key if isinstance(key, ApiKey) else ApiKey(key) for key in api_keys if key]
    if not keys and not allow_anonymous:
        raise ConfigurationError(
            "api_app needs at least one API key; pass allow_anonymous=True to serve without one"
        )
    secrets = [key.key for key in keys]
    if len(set(secrets)) != len(secrets):
        raise ConfigurationError("two API keys are the same")
    anonymous = ApiKey("anonymous", principal="anonymous") if allow_anonymous else None
    return ApiApp(
        runtime,
        plane=plane,
        api_keys=keys,
        anonymous=anonymous,
        webhooks=webhooks,
        slack=slack,
        targets=targets,
        approvals_page=approvals_page,
        max_body_bytes=max_body_bytes,
    )
