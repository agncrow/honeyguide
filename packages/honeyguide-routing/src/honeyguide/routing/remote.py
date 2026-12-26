"""A client for a model gateway that runs as its own service.

In a large deployment the router runs once, behind HTTP, so that every worker shares the
same rate limits, circuit breakers, budgets and provider keys. :class:`RemoteGateway`
talks to such a service and implements the same
:class:`~honeyguide.core.llm.ModelGateway` interface as the in-process
:class:`~honeyguide.routing.Router`, so agents do not change when you switch.

The protocol is small: JSON over HTTP, with server-sent events for streams. It is
described in the routing guide, and :func:`~honeyguide.routing.server.gateway_app` is a
reference implementation of the service side.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Mapping
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from honeyguide.core.errors import (
    BudgetExceededError,
    ConfigurationError,
    PermanentError,
    RateLimitedError,
    TransientError,
)
from honeyguide.core.llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    RouteAttempt,
)
from honeyguide.core.scope import Scope

from ._lines import read_lines
from .errors import (
    AllModelsFailedError,
    CallOverBudgetError,
    InvalidOutputError,
    ModelsRateLimitedError,
    ModelsUnavailableError,
    NoRouteError,
    ProviderAccessError,
    StreamInterruptedError,
)

__all__ = ["RemoteGateway", "error_from_wire", "error_to_wire"]

_Model = TypeVar("_Model", bound=BaseModel)


def _attempts(data: Mapping[str, Any]) -> list[RouteAttempt]:
    return [RouteAttempt.model_validate(item) for item in data.get("attempts") or ()]


def error_to_wire(exc: BaseException) -> tuple[int, dict[str, Any]]:
    """The HTTP status and the JSON body a gateway service sends for an error."""
    body: dict[str, Any] = {"message": str(exc)}
    status = 500
    if isinstance(exc, NoRouteError):
        status, body["type"], body["filtered"] = 422, "no_route", exc.filtered
        body["message"] = exc.reason
    elif isinstance(exc, BudgetExceededError):
        status, body["type"] = 402, "budget_exceeded"
        body.update(limit=exc.limit, used=exc.used, allowed=exc.allowed, scope=exc.scope)
        body["call_over_budget"] = isinstance(exc, CallOverBudgetError)
    elif isinstance(exc, ModelsRateLimitedError):
        status, body["type"], body["retry_after"] = 429, "rate_limited", exc.retry_after
        body["attempts"] = [attempt.model_dump(mode="json") for attempt in exc.attempts]
    elif isinstance(exc, ModelsUnavailableError):
        status, body["type"], body["retry_after"] = 503, "unavailable", exc.retry_after
        body["attempts"] = [attempt.model_dump(mode="json") for attempt in exc.attempts]
    elif isinstance(exc, AllModelsFailedError):
        status, body["type"] = 502, "all_models_failed"
        body["attempts"] = [attempt.model_dump(mode="json") for attempt in exc.attempts]
    elif isinstance(exc, InvalidOutputError):
        status, body["type"] = 422, "invalid_output"
        body.update(model=exc.model, errors=exc.errors)
        body["attempts"] = [attempt.model_dump(mode="json") for attempt in exc.attempts]
    elif isinstance(exc, StreamInterruptedError):
        status, body["type"] = 502, "stream_interrupted"
    elif isinstance(exc, RateLimitedError):
        status, body["type"], body["retry_after"] = 429, "rate_limited", exc.retry_after
        body["resource"] = exc.resource
    elif isinstance(exc, ConfigurationError):
        status, body["type"] = 500, "configuration"
    elif isinstance(exc, PermanentError):
        status, body["type"] = 400, "invalid_request"
    elif isinstance(exc, TimeoutError):
        status, body["type"] = 504, "timeout"
    elif isinstance(exc, TransientError):
        status, body["type"] = 503, "unavailable"
    else:
        body = {"type": "internal", "message": f"the gateway failed: {type(exc).__name__}"}
    return status, {"error": body}


def error_from_wire(status: int, payload: Any) -> Exception:
    """The exception for an error a gateway service sent. The inverse of :func:`error_to_wire`."""
    data = payload.get("error") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        data = {"message": f"the gateway answered with HTTP {status}"}
    kind = data.get("type")
    message = str(data.get("message") or f"the gateway answered with HTTP {status}")
    retry_after = data.get("retry_after")
    wait = float(retry_after) if isinstance(retry_after, int | float) else None
    if kind == "no_route":
        return NoRouteError(message, filtered=dict(data.get("filtered") or {}))
    if kind == "budget_exceeded":
        budget_error = CallOverBudgetError if data.get("call_over_budget") else BudgetExceededError
        return budget_error(
            str(data.get("limit") or "cost_usd"),
            used=float(data.get("used") or 0.0),
            allowed=float(data.get("allowed") or 0.0),
            scope=str(data.get("scope") or "tenant"),
        )
    if kind == "rate_limited" and "attempts" in data:
        return ModelsRateLimitedError(_attempts(data), retry_after=wait)
    if kind == "unavailable" and "attempts" in data:
        return ModelsUnavailableError(_attempts(data), retry_after=wait)
    if kind == "timeout":
        return TimeoutError(message)
    if kind == "all_models_failed":
        return AllModelsFailedError(_attempts(data))
    if kind == "invalid_output":
        return InvalidOutputError(
            str(data.get("model") or ""), [str(item) for item in data.get("errors") or ()], _attempts(data)
        )
    if kind == "stream_interrupted":
        return StreamInterruptedError(message)
    if kind == "configuration":
        return ConfigurationError(message)
    if status in (401, 403):
        return ProviderAccessError(f"the gateway refused the credentials: {message}")
    if status == 429:
        return RateLimitedError(message, retry_after=wait, resource=str(data.get("resource") or "gateway"))
    if status >= 500 or status == 408:
        return TransientError(message)
    return PermanentError(message)


class RemoteGateway:
    """Sends model calls to a gateway service.

    ::

        gateway = RemoteGateway("https://models.internal.example", api_key_env="MODEL_GATEWAY_KEY")
        runtime = Runtime(db, model=gateway)

    The key is sent as a bearer token. Errors come back as the same exception types the
    in-process router raises, so retry and error handling stay the same.

    ``timeout`` is the longest wait for an answer, in seconds. A stream may run longer:
    for a stream it limits the wait for each piece.
    """

    def __init__(
        self,
        url: str,
        *,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout: float = 300.0,
        headers: Mapping[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if api_key is None and api_key_env is not None:
            api_key = os.environ.get(api_key_env)
            if not api_key:
                raise ConfigurationError(f"the environment variable {api_key_env} is not set")
        self.url = url.rstrip("/")
        self._headers = dict(headers or {})
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))

    @staticmethod
    def _body(request: Any, scope: Scope, context: CallContext | None) -> dict[str, Any]:
        return {
            "request": request.model_dump(mode="json", exclude_defaults=True),
            "scope": scope.model_dump(mode="json"),
            "context": context.model_dump(mode="json", exclude_defaults=True) if context else None,
        }

    @staticmethod
    def _error(response: httpx.Response) -> Exception:
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            payload = None
        return error_from_wire(response.status_code, payload)

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            response = await self._client.post(f"{self.url}{path}", json=body, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"the gateway at {self.url} did not answer in time") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"could not reach the gateway at {self.url}: {exc}") from exc
        if response.status_code != 200:
            raise self._error(response)
        try:
            return response.json()
        except ValueError as exc:
            raise TransientError("the gateway sent an answer that is not JSON") from exc

    @staticmethod
    def _read(kind: type[_Model], payload: Any) -> _Model:
        try:
            return kind.model_validate(payload)
        except ValidationError as exc:
            raise TransientError(
                f"the gateway sent an answer that does not fit the protocol ({exc.error_count()} problems)"
            ) from exc

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        """Answer a request through the gateway service."""
        return self._read(
            ModelResponse, await self._post("/v1/complete", self._body(request, scope, context))
        )

    async def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        """Answer a request piece by piece through the gateway service."""
        body = self._body(request, scope, context)
        headers = {**self._headers, "Accept": "text/event-stream"}
        started = finished = False
        try:
            async with self._client.stream(
                "POST", f"{self.url}/v1/stream", json=body, headers=headers
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise self._error(response)
                event = "message"
                data: list[str] = []
                async for line in read_lines(response):
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                    elif not line and data:
                        try:
                            payload = json.loads("\n".join(data))
                            delta = None if event == "error" else ModelDelta.model_validate(payload)
                        except ValueError as exc:
                            raise self._broken(
                                started, "sent a piece that does not fit the protocol"
                            ) from exc
                        if delta is None:
                            raise error_from_wire(502, payload)
                        started, finished = True, delta.done
                        yield delta
                        event, data = "message", []
            if not finished:
                # The service ends every stream with a piece that carries the whole
                # response. Without it the answer is incomplete.
                raise self._broken(started, "closed the stream before the answer was complete")
        except httpx.TimeoutException as exc:
            if started:
                raise StreamInterruptedError(
                    "the gateway stopped sending in the middle of an answer"
                ) from exc
            raise TimeoutError(f"the gateway at {self.url} did not answer in time") from exc
        except httpx.TransportError as exc:
            if started:
                raise StreamInterruptedError(f"the connection to the gateway was lost: {exc}") from exc
            raise TransientError(f"could not reach the gateway at {self.url}: {exc}") from exc

    @staticmethod
    def _broken(started: bool, what: str) -> Exception:
        message = f"the gateway {what}"
        return StreamInterruptedError(message) if started else TransientError(message)

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        """Turn texts into vectors through the gateway service."""
        return self._read(
            EmbeddingResponse, await self._post("/v1/embed", self._body(request, scope, context))
        )

    async def health(self) -> dict[str, Any]:
        """Ask the service how it is. Raises when it cannot be reached."""
        try:
            response = await self._client.get(f"{self.url}/v1/health", headers=self._headers)
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"the gateway at {self.url} did not answer in time") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"could not reach the gateway at {self.url}: {exc}") from exc
        if response.status_code != 200:
            raise self._error(response)
        try:
            result = response.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise TransientError("the gateway sent a health report that is not a JSON object")
        return result

    async def aclose(self) -> None:
        """Close the HTTP connections, unless the client was passed in."""
        if self._owns_client:
            await self._client.aclose()
