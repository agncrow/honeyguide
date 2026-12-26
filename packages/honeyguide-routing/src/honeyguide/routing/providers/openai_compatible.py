"""An adapter for APIs that speak the OpenAI chat completions format.

Many hosted model APIs and most self-hosted model servers speak that format, so one
adapter reaches them: point ``base_url`` at the server.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from honeyguide.core.errors import ConfigurationError, PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import (
    EmbeddingRequest,
    EmbeddingResponse,
    Message,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    TokenUsage,
    ToolCall,
)

from .._lines import read_lines
from ..catalog import ModelSpec
from ..errors import ProviderAccessError
from .base import BaseProvider, schema_instruction

__all__ = ["GEMINI_BASE_URL", "OpenAICompatibleProvider"]

NATIVE_FORMAT = "openai.chat"
"""The ``format`` of the native turns this adapter writes into ``ModelResponse.native``."""

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
"""Where Gemini takes requests in the OpenAI format."""

# The fields of a tool call that the adapter reads itself. A server may add others, such
# as a reasoning signature it needs back on the next turn.
_TOOL_CALL_FIELDS = frozenset({"id", "type", "function", "index"})

_FINISH_REASONS = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
    "content_filter": "content_filter",
}


def _retry_after(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError):
        return response.text[:300]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)[:300]
    if isinstance(error, str):
        return error[:300]
    return str(body)[:300]


def _extra_fields(call: Mapping[str, Any]) -> dict[str, Any]:
    """What a server added to a tool call beyond the fields of the format."""
    return {key: value for key, value in call.items() if key not in _TOOL_CALL_FIELDS and value is not None}


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {"_unparsed": str(raw)}
    return value if isinstance(value, dict) else {"_unparsed": str(raw)}


def _joined(text: str) -> str:
    """``text`` with the two halves of a character put together, and a half that is alone replaced.

    JSON can carry half of an emoji, and a server that cuts its text into pieces may send
    the halves in two of them.
    """
    if text.isascii():
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


@dataclass
class _StreamedCall:
    """A tool call that arrives in fragments."""

    index: int
    id: str = ""
    name: str = ""
    arguments: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def is_followed_by(self, call: Mapping[str, Any]) -> bool:
        """Whether ``call``, a fragment with the same index, starts another call.

        Some servers give every parallel call the index 0, or none. The next call then has a
        name, and another id. Other servers repeat the name in every fragment, or make up an
        id for each, so with the same name it is another call only when this one is complete.
        """
        function = call.get("function") or {}
        name, identifier = function.get("name"), call.get("id")
        if not name or not self.name or (self.id and identifier == self.id):
            return False
        if name != self.name and self.id and identifier:
            return True
        complete = bool(self.arguments) and "_unparsed" not in _arguments(self.arguments)
        return complete and bool(identifier or function.get("arguments"))

    def add(self, call: Mapping[str, Any]) -> None:
        function = call.get("function") or {}
        self.id = self.id or str(call.get("id") or "")
        name = str(function.get("name") or "")
        if name != self.name:  # some servers repeat the name in every fragment
            self.name += name
        self.arguments += str(function.get("arguments") or "")
        self.extra.update(_extra_fields(call))


class OpenAICompatibleProvider(BaseProvider):
    """Talks to any server that implements ``/chat/completions`` in the OpenAI format.

    ::

        local = OpenAICompatibleProvider("local", base_url="http://localhost:8000/v1")
        hosted = OpenAICompatibleProvider(
            "hosted", base_url="https://api.example.com/v1", api_key_env="EXAMPLE_API_KEY"
        )

    ``api_key`` is sent as a bearer token. ``api_key_env`` names an environment variable
    to read it from, which keeps the key out of code and configuration files.

    Servers differ in small ways, and three settings cover the common differences:

    * ``max_tokens_param``: the name of the output limit. Most servers take
      ``max_tokens``; some newer hosted models only take ``max_completion_tokens``.
    * ``structured_output``: how a JSON Schema is requested. ``json_schema`` sends the
      schema in ``response_format`` and the server enforces it. ``json_object`` asks for
      JSON mode and puts the schema in the prompt. ``prompt`` only puts it in the prompt,
      for servers with no JSON mode. The router checks the answer against the schema in
      every case.
    * ``stream_usage``: ask for token counts at the end of a stream
      (``stream_options.include_usage``). Turn it off for servers that reject the field;
      the token counts of streamed answers are then zero.

    Gemini is reached this way, at ``https://generativelanguage.googleapis.com/v1beta/openai``
    with a Gemini API key (:data:`GEMINI_BASE_URL`).

    Some servers attach fields of their own to a tool call and expect them back on the next
    turn: Gemini's reasoning signature, in ``extra_content``, is one. The adapter keeps
    such fields in ``ModelResponse.native`` and sends them back unchanged when the
    conversation goes on with the same provider and model. Another model gets the tool
    calls without them.

    Settings in a model's ``options`` that this adapter reads:

    * ``reasoning_effort``: how hard a reasoning model thinks, such as ``"low"`` or
      ``"high"``. OpenAI and Gemini take it; the values a model accepts are the server's.
    * ``extra_body``: a table merged into every chat request body for that model.
    * ``send_dimensions``: ``True`` to send the entry's ``dimensions`` with an embedding
      request, for embedding models that can shorten their vectors. Off by default,
      because servers reject the field for models that cannot.
    """

    def __init__(
        self,
        name: str,
        *,
        base_url: str,
        api_key: str | None = None,
        api_key_env: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 120.0,
        max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens",
        structured_output: Literal["json_schema", "json_object", "prompt"] = "json_schema",
        strict_schema: bool = False,
        stream_usage: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not base_url:
            raise ConfigurationError("an OpenAI-compatible provider needs a base_url")
        self.name = name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._api_key_env = api_key_env
        self._headers = dict(headers or {})
        self._max_tokens_param = max_tokens_param
        self._structured_output = structured_output
        self._strict_schema = strict_schema
        self._stream_usage = stream_usage
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout)

    # -- request ----------------------------------------------------------------------------

    def _auth_headers(self) -> dict[str, str]:
        headers = dict(self._headers)
        key = self._api_key
        if key is None and self._api_key_env:
            key = os.environ.get(self._api_key_env)
            if not key:
                raise ProviderAccessError(
                    f"provider {self.name!r}: the environment variable {self._api_key_env} is not set"
                )
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _replayed_fields(self, model: ModelSpec, message: Message) -> Mapping[str, Any]:
        """The fields this server added to the tool calls of an earlier answer, by call id.

        Only an answer this provider gave for this same model counts: another server, or
        another model, may reject what one model added.
        """
        native = message.native
        if (
            native is None
            or native.get("format") != NATIVE_FORMAT
            or native.get("provider") != self.name
            or native.get("model") != model.name_at_provider
        ):
            return {}
        fields = native.get("tool_calls")
        return fields if isinstance(fields, Mapping) else {}

    def _message(self, model: ModelSpec, message: Message) -> dict[str, Any]:
        if message.role == "tool":
            return {"role": "tool", "tool_call_id": message.tool_call_id or "", "content": message.text()}
        payload: dict[str, Any] = {"role": message.role, "content": message.text()}
        if message.role == "assistant" and message.tool_calls:
            payload["content"] = message.content or None
            replayed = self._replayed_fields(model, message)
            calls: list[dict[str, Any]] = []
            for call in message.tool_calls:
                extra = replayed.get(call.id)
                calls.append(
                    {
                        **(dict(extra) if isinstance(extra, Mapping) else {}),
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                    }
                )
            payload["tool_calls"] = calls
        if message.name and message.role in ("system", "user"):
            payload["name"] = message.name
        return payload

    def _body(self, model: ModelSpec, request: ModelRequest, *, stream: bool) -> dict[str, Any]:
        messages = [self._message(model, message) for message in request.messages]
        body: dict[str, Any] = {"model": model.name_at_provider, "messages": messages}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
            if request.tool_choice in ("none", "required"):
                body["tool_choice"] = request.tool_choice
            elif request.tool_choice != "auto":
                body["tool_choice"] = {"type": "function", "function": {"name": request.tool_choice}}
        if request.response_schema is not None:
            if self._structured_output == "json_schema":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "response",
                        "schema": request.response_schema,
                        "strict": self._strict_schema,
                    },
                }
            else:
                if self._structured_output == "json_object":
                    body["response_format"] = {"type": "json_object"}
                instruction = schema_instruction(request)
                if instruction:
                    # Chat templates often accept one system message, and only in first place.
                    first = messages[0] if messages and messages[0]["role"] == "system" else None
                    if first is not None:
                        first["content"] = f"{first['content']}\n\n{instruction}"
                    else:
                        messages.insert(0, {"role": "system", "content": instruction})
        limit = request.max_tokens or model.max_output_tokens
        if limit is not None:
            if model.max_output_tokens is not None:
                limit = min(limit, model.max_output_tokens)
            body[self._max_tokens_param] = limit
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.stop:
            body["stop"] = list(request.stop)
        if request.seed is not None:
            body["seed"] = request.seed
        if stream:
            body["stream"] = True
            if self._stream_usage:
                body["stream_options"] = {"include_usage": True}
        if model.options.get("reasoning_effort"):
            body["reasoning_effort"] = str(model.options["reasoning_effort"])
        extra = model.options.get("extra_body")
        if isinstance(extra, Mapping):
            body.update(extra)
        return body

    # -- response ---------------------------------------------------------------------------

    def _raise_for_status(self, response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        detail = f"provider {self.name!r} answered {status}: {_error_text(response)}"
        if status == 429:
            raise RateLimitedError(detail, retry_after=_retry_after(response.headers), resource=self.name)
        if status in (401, 402, 403):
            raise ProviderAccessError(detail)
        if status in (408, 409, 425) or status >= 500:
            raise TransientError(detail)
        raise PermanentError(detail)

    @staticmethod
    def _usage(raw: Any) -> TokenUsage:
        if not isinstance(raw, dict):
            return TokenUsage()
        details = raw.get("prompt_tokens_details")
        details = details if isinstance(details, dict) else {}
        return TokenUsage(
            input_tokens=int(raw.get("prompt_tokens") or 0),
            output_tokens=int(raw.get("completion_tokens") or 0),
            cache_read_tokens=int(details.get("cached_tokens") or 0),
            cache_write_tokens=int(details.get("cache_write_tokens") or 0),
        )

    def _response(self, model: ModelSpec, data: Any) -> ModelResponse:
        if not isinstance(data, dict) or not data.get("choices"):
            raise TransientError(f"provider {self.name!r} returned a response with no choices")
        choice = data["choices"][0]
        message = choice.get("message") or {}
        calls: list[tuple[ToolCall, Mapping[str, Any]]] = []
        for index, call in enumerate(message.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            tool_call = ToolCall(
                id=str(call.get("id") or f"call_{index}"),
                name=str(function.get("name") or ""),
                arguments=_arguments(function.get("arguments")),
            )
            calls.append((tool_call, _extra_fields(call)))
        content = message.get("content")
        if isinstance(content, list):
            # Some servers answer with a list of parts instead of one string.
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        refusal = message.get("refusal")
        refused = isinstance(refusal, str) and bool(refusal) and not content
        if refused:
            content = refusal
        return self._assembled(
            model,
            _joined(content) if isinstance(content, str) else "",
            calls,
            finish_reason=choice.get("finish_reason"),
            refused=refused,
            usage=self._usage(data.get("usage")),
        )

    def _assembled(
        self,
        model: ModelSpec,
        content: str,
        calls: Sequence[tuple[ToolCall, Mapping[str, Any]]],
        *,
        finish_reason: Any,
        refused: bool,
        usage: TokenUsage,
    ) -> ModelResponse:
        """The answer, from the text and the tool calls, each with the fields the server added to it."""
        finish = _FINISH_REASONS.get(str(finish_reason or "stop"), "stop")
        if refused and finish == "stop":
            # The model declined, in its own words and not in the schema it was given.
            finish = "content_filter"
        if finish == "length":
            # The answer was cut off, and the last tool call with it. What is left of the
            # arguments can look like all of them. None of the calls is passed on.
            calls = []
        if calls and finish == "stop":
            finish = "tool_calls"
        extras = {call.id: dict(extra) for call, extra in calls if extra}
        native = {
            "format": NATIVE_FORMAT,
            "provider": self.name,
            "model": model.name_at_provider,
            "tool_calls": extras,
        }
        return ModelResponse(
            content=content,
            tool_calls=[call for call, _ in calls],
            finish_reason=finish,
            usage=usage,
            model=model.id,
            provider=self.name,
            native=native if extras else None,
        )

    async def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            response = await self._client.post(
                f"{self._base_url}{path}", json=body, headers=self._auth_headers()
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"provider {self.name!r} did not answer in time") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"provider {self.name!r} is unreachable: {type(exc).__name__}") from exc
        self._raise_for_status(response)
        return response

    @staticmethod
    def _json(response: httpx.Response, provider: str) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise TransientError(f"provider {provider!r} returned a body that is not JSON") from exc

    # -- the provider interface -------------------------------------------------------------

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        response = await self._post("/chat/completions", self._body(model, request, stream=False))
        return self._response(model, self._json(response, self.name))

    async def stream(self, model: ModelSpec, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        body = self._body(model, request, stream=True)
        content: list[str] = []
        half = ""
        """The first half of a character whose second half is in the next piece."""
        calls: list[_StreamedCall] = []
        finish_reason: Any = None
        ended = refused = False
        usage = TokenUsage()
        try:
            async with self._client.stream(
                "POST", f"{self._base_url}/chat/completions", json=body, headers=self._auth_headers()
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_for_status(response)
                async for line in read_lines(response):
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        ended = True
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if isinstance(chunk.get("error"), dict):
                        raise TransientError(
                            f"provider {self.name!r} failed during the stream: "
                            f"{str(chunk['error'].get('message') or chunk['error'])[:300]}"
                        )
                    if chunk.get("usage"):
                        usage = self._usage(chunk["usage"])
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        text = delta.get("content")
                        if not text and delta.get("refusal"):
                            text, refused = delta["refusal"], True
                        if isinstance(text, str) and text:
                            text = half + text
                            half = text[-1] if "\ud800" <= text[-1] <= "\udbff" else ""
                            text = _joined(text[: len(text) - len(half)])
                        if isinstance(text, str) and text:
                            content.append(text)
                            yield ModelDelta(content=text)
                        for position, call in enumerate(delta.get("tool_calls") or []):
                            if not isinstance(call, dict):
                                continue
                            index = position if call.get("index") is None else int(call["index"])
                            current = next((known for known in reversed(calls) if known.index == index), None)
                            if current is None or current.is_followed_by(call):
                                current = _StreamedCall(index)
                                calls.append(current)
                            current.add(call)
                        finish_reason = choice.get("finish_reason") or finish_reason
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"provider {self.name!r} did not answer in time") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"provider {self.name!r} is unreachable: {type(exc).__name__}") from exc
        if finish_reason is None and not ended:
            raise TransientError(f"provider {self.name!r} closed the stream before the answer was complete")
        if half:
            content.append(_joined(half))
            yield ModelDelta(content=content[-1])
        final = self._assembled(
            model,
            "".join(content),
            [
                (
                    ToolCall(
                        id=call.id or f"call_{number}", name=call.name, arguments=_arguments(call.arguments)
                    ),
                    call.extra,
                )
                for number, call in enumerate(sorted(calls, key=lambda call: call.index))
            ],
            finish_reason=finish_reason,
            refused=refused,
            usage=usage,
        )
        yield ModelDelta(done=True, response=final, tool_calls=list(final.tool_calls))

    async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
        body: dict[str, Any] = {"model": model.name_at_provider, "input": list(request.inputs)}
        if model.options.get("send_dimensions") and model.dimensions is not None:
            body["dimensions"] = model.dimensions
        response = await self._post("/embeddings", body)
        data = self._json(response, self.name)
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise TransientError(f"provider {self.name!r} returned no embeddings")
        ordered = sorted(rows, key=lambda row: int(row.get("index") or 0))
        vectors = [[float(value) for value in row.get("embedding") or []] for row in ordered]
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return EmbeddingResponse(
            vectors=vectors,
            model=model.id,
            provider=self.name,
            usage=TokenUsage(input_tokens=int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)),
        )

    async def health(self) -> None:
        try:
            response = await self._client.get(f"{self._base_url}/models", headers=self._auth_headers())
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"provider {self.name!r} did not answer in time") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"provider {self.name!r} is unreachable: {type(exc).__name__}") from exc
        self._raise_for_status(response)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
