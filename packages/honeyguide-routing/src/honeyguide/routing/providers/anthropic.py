"""An adapter for the Claude API, built on the official ``anthropic`` package.

Install it with ``pip install "honeyguide-routing[anthropic]"``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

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

from ..catalog import ModelSpec, Pricing
from ..errors import ProviderAccessError
from .base import BaseProvider, system_text

__all__ = ["AnthropicProvider"]

logger = logging.getLogger("honeyguide.routing")

NATIVE_FORMAT = "anthropic.messages"
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

_STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}


def _usage(usage: Any) -> TokenUsage:
    """Token counts in Honeyguide's convention: cached tokens are part of the input count.

    The API reports uncached input apart from cache reads and cache writes. After a
    server-side fallback its top-level counts cover only the attempt that produced the
    message, and the per-attempt entries hold the rest, so those are added up.
    """
    attempts = [
        entry
        for entry in (getattr(usage, "iterations", None) or [])
        if getattr(entry, "type", "") in ("message", "fallback_message")
    ]
    total = TokenUsage()
    for part in attempts if len(attempts) > 1 else [usage]:
        cache_read = int(getattr(part, "cache_read_input_tokens", 0) or 0)
        cache_write = int(getattr(part, "cache_creation_input_tokens", 0) or 0)
        total = total.add(
            TokenUsage(
                input_tokens=int(getattr(part, "input_tokens", 0) or 0) + cache_read + cache_write,
                output_tokens=int(getattr(part, "output_tokens", 0) or 0),
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
            )
        )
    return total


def _retry_after(exc: Any) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    value = headers.get("retry-after") if headers is not None else None
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class AnthropicProvider(BaseProvider):
    """Talks to Claude through the official SDK.

    ::

        provider = AnthropicProvider()  # credentials come from the environment

    With no arguments the SDK finds the credentials itself (the ``ANTHROPIC_API_KEY``
    environment variable, or a signed-in profile). Pass ``api_key`` to use a specific key,
    or ``client`` to use a client you built, which is how you reach Claude on a cloud
    platform: construct that platform's async client from the ``anthropic`` package and
    hand it in.

    What to know about how requests are sent:

    * Every call is streamed underneath, also :meth:`complete`, so a long answer does not
      run into an HTTP timeout. The SDK's own retries are off (``max_retries=0``) because
      the router decides what to try next.
    * ``temperature`` and ``seed`` are not sent. The current API version does not accept
      sampling parameters.
    * A ``response_schema`` is sent as a structured output format, after the SDK has
      adjusted the schema to what the API supports.
    * ``prompt_caching`` asks the API to cache the prompt prefix. A cache write costs more
      than plain input and a cache read much less, so this pays off for agent loops and
      repeated prompts and costs a little for one-off prompts. Turn it off per provider
      here, or per model with ``options={"prompt_caching": False}``.
    * A request the model declines comes back with ``finish_reason="content_filter"`` and
      no content. Its tokens are counted in full. The API does not bill every declined
      request, so spend can read a little high after one.
    * An answer that was cut off at the output limit comes back with
      ``finish_reason="length"`` and without tool calls, because the last one may be
      incomplete.
    * Tool definitions ask for eager input streaming, so a large tool input arrives as it
      is written instead of in one burst. The API then does not check the input against
      the tool's schema: whoever runs the tool has to, as the agent loop does. This is on
      when the adapter builds its own client and off when you pass one in, since not every
      platform accepts the field. ``eager_tool_input`` sets it either way.
    * Reasoning blocks in an answer are kept in ``ModelResponse.native`` and sent back
      unchanged on the next turn of the same conversation, which is what the API expects.
      If the API rejects a request that replays them, the adapter sends it once more
      without them.

    Settings in a model's ``options`` that this adapter reads:

    * ``effort``: the model's effort level, for example ``"low"`` or ``"high"``.
    * ``thinking``: the thinking configuration, as the API takes it.
    * ``inference_geo``: where inference must run, as the API takes it.
    * ``refusal_fallbacks``: ``"default"`` or a list of model names. When the model
      declines a request, the API runs it on another model in the same call. The answer is
      still recorded under the model you routed to, and a log line at INFO level names the
      model that wrote it. The tokens of every attempt are added up and priced at this
      entry's rates, while the API bills each attempt at the rates of the model that ran
      it, so the cost of such a call is an estimate. This uses a beta endpoint of the
      first-party API. Leave it out for models and platforms that do not support it.
    * ``prompt_caching``: ``False`` to turn prompt caching off for this model.
    * ``eager_tool_input``: ``False`` to turn eager tool input streaming off for this model.
    * ``max_tokens``: the output limit to use when a request sets none.
    """

    def __init__(
        self,
        name: str = "anthropic",
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        client: Any = None,
        timeout: float = 600.0,
        max_retries: int = 0,
        prompt_caching: bool = True,
        default_max_tokens: int = 16_000,
        strict_tools: bool = False,
        eager_tool_input: bool | None = None,
    ) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ConfigurationError(
                'the Anthropic adapter needs the anthropic package: pip install "honeyguide-routing[anthropic]"'
            ) from exc
        self._sdk = anthropic
        self.name = name
        self._prompt_caching = prompt_caching
        self._default_max_tokens = default_max_tokens
        self._strict_tools = strict_tools
        self._owns_client = client is None
        # A client that was passed in may point at a platform that rejects the field.
        self._eager_tool_input = client is None if eager_tool_input is None else eager_tool_input
        if client is None:
            options: dict[str, Any] = {"timeout": timeout, "max_retries": max_retries}
            if api_key is not None:
                options["api_key"] = api_key
            if base_url is not None:
                options["base_url"] = base_url
            client = anthropic.AsyncAnthropic(**options)
        self._client = client

    # -- request ----------------------------------------------------------------------------

    @staticmethod
    def _messages(messages: Sequence[Message], *, replay_native: bool) -> tuple[list[dict[str, Any]], bool]:
        result: list[dict[str, Any]] = []
        replayed = False
        for message in messages:
            if message.role == "system":
                continue
            if message.role == "user":
                result.append({"role": "user", "content": message.text() or "(no content)"})
            elif message.role == "assistant":
                native = message.native
                if (
                    replay_native
                    and native is not None
                    and native.get("format") == NATIVE_FORMAT
                    and isinstance(native.get("content"), list)
                    and native["content"]
                ):
                    result.append({"role": "assistant", "content": native["content"]})
                    replayed = True
                    continue
                blocks: list[dict[str, Any]] = []
                if message.content:
                    blocks.append({"type": "text", "text": message.content})
                blocks.extend(
                    {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
                    for call in message.tool_calls
                )
                if blocks:
                    result.append({"role": "assistant", "content": blocks})
            else:
                block = {
                    "type": "tool_result",
                    "tool_use_id": message.tool_call_id or "",
                    "content": message.text() or "(no content)",
                }
                previous = result[-1] if result else None
                if (
                    previous is not None
                    and previous["role"] == "user"
                    and isinstance(previous["content"], list)
                    and all(item.get("type") == "tool_result" for item in previous["content"])
                ):
                    # Results of parallel tool calls belong in one user turn.
                    previous["content"].append(block)
                else:
                    result.append({"role": "user", "content": [block]})
        return result, replayed

    def _params(
        self, model: ModelSpec, request: ModelRequest, *, replay_native: bool
    ) -> tuple[dict[str, Any], bool, bool]:
        """The SDK arguments, whether native turns are replayed, and whether the beta API is needed."""
        options = model.options
        messages, replayed = self._messages(request.messages, replay_native=replay_native)
        limit = int(
            request.max_tokens
            or options.get("max_tokens")
            or model.max_output_tokens
            or self._default_max_tokens
        )
        if model.max_output_tokens is not None:
            limit = min(limit, model.max_output_tokens)
        params: dict[str, Any] = {"model": model.name_at_provider, "max_tokens": limit, "messages": messages}
        system = system_text(list(request.messages))
        if system:
            params["system"] = system
        if request.tools:
            tools: list[dict[str, Any]] = []
            for tool in request.tools:
                entry: dict[str, Any] = {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                if self._strict_tools:
                    entry["strict"] = True
                if self._eager_tool_input and options.get("eager_tool_input", True):
                    entry["eager_input_streaming"] = True
                tools.append(entry)
            params["tools"] = tools
            if request.tool_choice == "none":
                params["tool_choice"] = {"type": "none"}
            elif request.tool_choice == "required":
                params["tool_choice"] = {"type": "any"}
            elif request.tool_choice != "auto":
                params["tool_choice"] = {"type": "tool", "name": request.tool_choice}
        output_config: dict[str, Any] = {}
        if request.response_schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": self._sdk.transform_schema(dict(request.response_schema)),
            }
        if options.get("effort"):
            output_config["effort"] = options["effort"]
        if output_config:
            params["output_config"] = output_config
        if isinstance(options.get("thinking"), Mapping):
            params["thinking"] = dict(options["thinking"])
        if request.stop:
            params["stop_sequences"] = list(request.stop)
        if self._prompt_caching and options.get("prompt_caching", True):
            params["cache_control"] = {"type": "ephemeral"}
        if options.get("inference_geo"):
            params["inference_geo"] = options["inference_geo"]
        beta = False
        fallbacks = options.get("refusal_fallbacks")
        if fallbacks:
            beta = True
            params["betas"] = [_FALLBACK_BETA]
            params["fallbacks"] = (
                "default" if fallbacks == "default" else [{"model": str(target)} for target in fallbacks]
            )
        return params, replayed, beta

    # -- response ---------------------------------------------------------------------------

    def _error(self, exc: BaseException) -> BaseException:
        sdk = self._sdk
        if isinstance(exc, sdk.APITimeoutError):
            return TimeoutError(f"provider {self.name!r} did not answer in time")
        if isinstance(exc, sdk.APIConnectionError):
            return TransientError(f"provider {self.name!r} is unreachable: {type(exc).__name__}")
        if not isinstance(exc, sdk.APIStatusError):
            return exc
        kind = str(getattr(exc, "type", "") or "")
        status = getattr(exc, "status_code", None)
        code = str(getattr(exc, "error_code", "") or "")
        detail = (
            f"provider {self.name!r} answered {status or kind}: {str(getattr(exc, 'message', exc))[:300]}"
        )
        if code.endswith("spend_limit_reached"):
            return ProviderAccessError(detail)
        if isinstance(exc, sdk.RateLimitError) or kind == "rate_limit_error":
            return RateLimitedError(detail, retry_after=_retry_after(exc), resource=self.name)
        if (
            isinstance(exc, sdk.AuthenticationError | sdk.PermissionDeniedError)
            or kind in ("authentication_error", "permission_error", "billing_error")
            or status == 402
        ):
            return ProviderAccessError(detail)
        if (
            isinstance(exc, sdk.InternalServerError)
            or kind in ("overloaded_error", "api_error", "timeout_error")
            or status in (408, 409)
            or (isinstance(status, int) and status >= 500)
        ):
            return TransientError(detail)
        return PermanentError(detail)

    def _response(self, model: ModelSpec, message: Any) -> ModelResponse:
        blocks = list(message.content or [])
        types = [getattr(block, "type", "") for block in blocks]
        finish = _STOP_REASONS.get(str(message.stop_reason or "end_turn"), "stop")
        tokens = _usage(message.usage)
        served_by = str(getattr(message, "model", "") or "")
        if served_by and served_by != model.name_at_provider and "fallback" in types:
            logger.info(
                "%s: %s declined and %s answered in its place", self.name, model.name_at_provider, served_by
            )
        if finish == "content_filter":
            # A declined request may carry part of an answer. It is not an answer.
            return ModelResponse(
                finish_reason="content_filter", usage=tokens, model=model.id, provider=self.name
            )
        # After a server-side fallback, tool calls before the last switch belong to the model that declined.
        first = len(types) - types[::-1].index("fallback") if "fallback" in types else 0
        text = "".join(block.text for block in blocks if block.type == "text")
        calls = [
            ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {}))
            for block in blocks[first:]
            if block.type == "tool_use"
        ]
        if finish == "length":
            # The answer was cut off, and the last tool call with it. The SDK still parses
            # what arrived, so half a call can look like a whole one. None of them is passed on.
            calls = []
        native: dict[str, Any] | None = None
        if (
            finish != "length"
            and "fallback" not in types
            and any(kind not in ("text", "tool_use") for kind in types)
        ):
            native = {
                "format": NATIVE_FORMAT,
                "model": model.name_at_provider,
                "content": [block.to_dict(mode="json", exclude_none=True) for block in blocks],
            }
        if calls and finish == "stop":
            finish = "tool_calls"
        return ModelResponse(
            content=text,
            tool_calls=calls,
            finish_reason=finish,
            usage=tokens,
            model=model.id,
            provider=self.name,
            native=native,
        )

    # -- the provider interface -------------------------------------------------------------

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        sdk = self._sdk
        replay = True
        while True:
            params, replayed, beta = self._params(model, request, replay_native=replay)
            api = self._client.beta.messages if beta else self._client.messages
            try:
                async with api.stream(**params) as stream:
                    message = await stream.get_final_message()
            except sdk.BadRequestError as exc:
                if replayed:
                    # The API no longer accepts the reasoning blocks of an earlier turn. Text
                    # and tool calls are enough to continue, so send the turn without them.
                    replay = False
                    continue
                raise self._error(exc) from exc
            except sdk.APIError as exc:
                raise self._error(exc) from exc
            return self._response(model, message)

    async def stream(self, model: ModelSpec, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        sdk = self._sdk
        replay = True
        while True:
            params, replayed, beta = self._params(model, request, replay_native=replay)
            api = self._client.beta.messages if beta else self._client.messages
            started = False
            try:
                async with api.stream(**params) as stream:
                    async for text in stream.text_stream:
                        started = True
                        yield ModelDelta(content=text)
                    message = await stream.get_final_message()
            except sdk.BadRequestError as exc:
                if replayed and not started:
                    replay = False
                    continue
                raise self._error(exc) from exc
            except sdk.APIError as exc:
                raise self._error(exc) from exc
            response = self._response(model, message)
            yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))
            return

    async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
        raise PermanentError("the Claude API has no embeddings endpoint: use another provider for embeddings")

    async def health(self) -> None:
        try:
            await self._client.models.list(limit=1)
        except self._sdk.APIError as exc:
            raise self._error(exc) from exc

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.close()

    async def model_spec(
        self, api_model: str, *, price: Pricing, id: str | None = None, **settings: Any
    ) -> ModelSpec:
        """Build a catalog entry from what the API reports about a model.

        The context window, the output limit, and whether the model takes images and
        structured output are read from the Models API. The price is not published there,
        so you pass it. Anything in ``settings`` overrides what was read.

        ``forced_tool_choice`` defaults to ``False`` here: several current models reject a
        request that forces a tool call, and the API does not say which. Set it to ``True``
        for a model you know accepts it.
        """
        try:
            info = await self._client.models.retrieve(api_model)
        except self._sdk.APIError as exc:
            raise self._error(exc) from exc
        raw = info.capabilities
        capabilities: Any = raw.to_dict() if hasattr(raw, "to_dict") else (raw or {})

        def supported(key: str) -> bool:
            node = capabilities.get(key) if isinstance(capabilities, Mapping) else None
            return bool(node.get("supported")) if isinstance(node, Mapping) else False

        values: dict[str, Any] = {
            "id": id or api_model,
            "api_model": api_model,
            "provider": self.name,
            "price": price,
            "vision": supported("image_input"),
            "json_output": supported("structured_outputs"),
            "forced_tool_choice": False,
        }
        if info.max_input_tokens:
            values["context_tokens"] = int(info.max_input_tokens)
        if info.max_tokens:
            values["max_output_tokens"] = int(info.max_tokens)
        values.update(settings)
        return ModelSpec(**values)
