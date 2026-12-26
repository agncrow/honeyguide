"""The service side of the gateway protocol, as a small ASGI application.

:func:`gateway_app` puts any :class:`~honeyguide.core.llm.ModelGateway`, usually a
:class:`~honeyguide.routing.Router`, behind HTTP. Run it with an ASGI server of your
choice and point workers at it with :class:`~honeyguide.routing.RemoteGateway`. It has no
dependencies beyond this package.

Routes:

* ``POST /v1/complete``: body ``{"request", "scope", "context"}``, answers a ``ModelResponse``.
* ``POST /v1/stream``: the same body, answers server-sent events, one ``ModelDelta`` each.
* ``POST /v1/embed``: body with an ``EmbeddingRequest``, answers an ``EmbeddingResponse``.
* ``GET /v1/health``: answers ``{"status": "ok"}``, with a report per provider for
  callers that present a key.

The service believes the ``scope`` a caller sends. Give keys only to your own workers.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Coroutine, MutableMapping
from typing import Any

from pydantic import ValidationError

from honeyguide.core.errors import ConfigurationError, HoneyguideError, PermanentError
from honeyguide.core.llm import CallContext, EmbeddingRequest, ModelGateway, ModelRequest
from honeyguide.core.scope import Scope

from .remote import error_to_wire

__all__ = ["GatewayApp", "gateway_app"]

logger = logging.getLogger("honeyguide.routing.server")

_AsgiScope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class _HttpError(Exception):
    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": {"type": kind, "message": message}}


class GatewayApp:
    """An ASGI application that serves a model gateway. Create it with :func:`gateway_app`."""

    def __init__(
        self, gateway: ModelGateway, *, api_keys: Collection[str], max_body_bytes: int = 16 * 1024 * 1024
    ) -> None:
        self._gateway = gateway
        self._keys = [key.encode() for key in api_keys]
        self._max_body = max_body_bytes

    async def __call__(self, scope: _AsgiScope, receive: _Receive, send: _Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        try:
            await self._handle(scope, receive, send)
        except _HttpError as exc:
            await self._json(send, exc.status, exc.body)

    # -- plumbing -----------------------------------------------------------------------------

    @staticmethod
    async def _json(
        send: _Send, status: int, body: Any, headers: list[tuple[bytes, bytes]] | None = None
    ) -> None:
        payload = json.dumps(body).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    *(headers or []),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    def _authorised(self, scope: _AsgiScope) -> bool:
        if not self._keys:
            return True
        for name, value in scope.get("headers") or ():
            if name.lower() == b"authorization" and value[:7].lower() == b"bearer ":
                token = value[7:].strip()
                return any(hmac.compare_digest(token, key) for key in self._keys)
        return False

    async def _read(self, receive: _Receive) -> dict[str, Any]:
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
                break
        try:
            body = json.loads(b"".join(chunks) or b"null")
        except (ValueError, RecursionError) as exc:
            raise _HttpError(400, "invalid_request", "the body is not JSON") from exc
        if not isinstance(body, dict) or "request" not in body or "scope" not in body:
            raise _HttpError(400, "invalid_request", "the body needs 'request' and 'scope'")
        return body

    @staticmethod
    def _parse(body: dict[str, Any], request_type: type[Any]) -> tuple[Any, Scope, CallContext | None]:
        try:
            request = request_type.model_validate(body["request"])
            scope = Scope.model_validate(body["scope"])
            context = CallContext.model_validate(body["context"]) if body.get("context") else None
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()[:5]
            )
            raise _HttpError(
                400, "invalid_request", f"the body does not fit the protocol: {problems}"
            ) from exc
        return request, scope, context

    async def _fail(self, send: _Send, exc: BaseException) -> None:
        if not isinstance(exc, HoneyguideError | TimeoutError):
            logger.exception("the gateway failed while serving a request", exc_info=exc)
        status, body = error_to_wire(exc)
        headers: list[tuple[bytes, bytes]] = []
        retry_after = body["error"].get("retry_after")
        if isinstance(retry_after, int | float):
            headers.append((b"retry-after", str(max(0, round(retry_after))).encode()))
        await self._json(send, status, body, headers)

    # -- routes -------------------------------------------------------------------------------

    async def _handle(self, scope: _AsgiScope, receive: _Receive, send: _Send) -> None:
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if path == "/v1/health":
            if method != "GET":
                raise _HttpError(405, "invalid_request", "use GET")
            await self._health(scope, send)
            return
        if path not in ("/v1/complete", "/v1/stream", "/v1/embed"):
            raise _HttpError(404, "not_found", f"there is nothing at {path}")
        if method != "POST":
            raise _HttpError(405, "invalid_request", "use POST")
        if not self._authorised(scope):
            raise _HttpError(401, "unauthorized", "a valid bearer token is required")
        body = await self._read(receive)
        await self._while_connected(receive, self._answer(path, body, send))

    @staticmethod
    async def _while_connected(receive: _Receive, answer: Coroutine[Any, Any, None]) -> None:
        """Run ``answer``, and cancel it when the caller hangs up.

        A worker closes the connection when it gives up on a call: the run was cancelled, or
        the step timed out. Without this the model would go on writing an answer that is paid
        for and that nobody reads.
        """

        async def hung_up() -> bool:
            try:
                # The body has been read. All that can still come is the end of the connection.
                return bool((await receive())["type"] == "http.disconnect")
            except Exception:
                return False

        work, listener = asyncio.ensure_future(answer), asyncio.ensure_future(hung_up())
        try:
            await asyncio.wait({work, listener}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done() and not listener.result():
                await asyncio.wait({work})
        finally:
            work.cancel()
            listener.cancel()
            await asyncio.wait({work, listener})
        if not work.cancelled():
            work.result()

    async def _answer(self, path: str, body: dict[str, Any], send: _Send) -> None:
        if path == "/v1/embed":
            request, caller, context = self._parse(body, EmbeddingRequest)
            try:
                embedded = await self._gateway.embed(request, scope=caller, context=context)
            except Exception as exc:
                await self._fail(send, exc)
                return
            await self._json(send, 200, embedded.model_dump(mode="json"))
            return
        request, caller, context = self._parse(body, ModelRequest)
        if path == "/v1/complete":
            try:
                response = await self._gateway.complete(request, scope=caller, context=context)
            except Exception as exc:
                await self._fail(send, exc)
                return
            await self._json(send, 200, response.model_dump(mode="json"))
            return
        await self._stream(send, request, caller, context)

    async def _health(self, scope: _AsgiScope, send: _Send) -> None:
        report: dict[str, Any] = {"status": "ok"}
        check = getattr(self._gateway, "check_health", None)
        if check is not None and self._keys and self._authorised(scope):
            providers = await check()
            report["providers"] = providers
            if any(error is not None for error in providers.values()):
                report["status"] = "degraded"
        await self._json(send, 200, report)

    async def _stream(
        self, send: _Send, request: ModelRequest, caller: Scope, context: CallContext | None
    ) -> None:
        iterator = self._gateway.stream(request, scope=caller, context=context).__aiter__()
        try:
            # Nothing is sent before the first piece, so a call that cannot be routed
            # still gets a proper status code.
            try:
                first = await anext(iterator)
            except StopAsyncIteration:
                await self._fail(send, PermanentError("the gateway produced an empty stream"))
                return
            except Exception as exc:
                await self._fail(send, exc)
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/event-stream"),
                        (b"cache-control", b"no-cache"),
                        (b"x-accel-buffering", b"no"),
                    ],
                }
            )

            async def event(payload: str, name: str | None = None) -> None:
                prefix = f"event: {name}\n" if name else ""
                await send(
                    {
                        "type": "http.response.body",
                        "body": f"{prefix}data: {payload}\n\n".encode(),
                        "more_body": True,
                    }
                )

            delta = first
            try:
                while True:
                    # As ASCII: some clients take characters such as U+2028 for the end of a line.
                    piece = delta.model_dump(mode="json", exclude_defaults=True)
                    await event(json.dumps(piece, separators=(",", ":")))
                    try:
                        delta = await anext(iterator)
                    except StopAsyncIteration:
                        break
            except Exception as exc:
                if not isinstance(exc, HoneyguideError | TimeoutError):
                    logger.exception("the gateway failed in the middle of a stream", exc_info=exc)
                await event(json.dumps(error_to_wire(exc)[1]), "error")
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()


def gateway_app(
    gateway: ModelGateway,
    *,
    api_keys: Collection[str] = (),
    allow_anonymous: bool = False,
    max_body_bytes: int = 16 * 1024 * 1024,
) -> GatewayApp:
    """Put a gateway behind HTTP.

    ::

        app = gateway_app(router, api_keys=[os.environ["MODEL_GATEWAY_KEY"]])

    ``app`` is an ASGI application. Callers must send one of ``api_keys`` as a bearer
    token. Without keys the service refuses to start, unless ``allow_anonymous`` says that
    anyone who can reach it may use it (a test, or a network you fully control).
    """
    keys = [key for key in api_keys if key]
    if not keys and not allow_anonymous:
        raise ConfigurationError(
            "gateway_app needs at least one API key; pass allow_anonymous=True to serve without one"
        )
    return GatewayApp(gateway, api_keys=keys, max_body_bytes=max_body_bytes)
