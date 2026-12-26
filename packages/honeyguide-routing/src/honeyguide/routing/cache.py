"""Response caches: serve an answer again instead of paying for it twice.

Two caches, both scoped to a tenant so that one tenant never receives another's answer:

* the exact cache returns an answer when the same request is made again;
* the semantic cache also returns it when the wording changed a little and everything
  else is the same. It is off unless you configure one.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from honeyguide.core.canonical import content_hash
from honeyguide.core.llm import ModelRequest, ModelResponse
from honeyguide.core.scope import Scope

__all__ = [
    "InMemoryResponseCache",
    "ResponseCache",
    "SemanticCache",
    "TextEmbedder",
    "exact_key",
    "semantic_parts",
]


def _message_view(request: ModelRequest) -> list[dict[str, object]]:
    return [
        {
            "role": message.role,
            "content": message.content,
            "data": [[block.id, block.source, block.content] for block in message.data],
            "tool_calls": [[call.id, call.name, call.arguments] for call in message.tool_calls],
            "tool_call_id": message.tool_call_id,
            "name": message.name,
        }
        for message in request.messages
    ]


def _shape(request: ModelRequest, pinned: str | None) -> dict[str, object]:
    """Everything about a request that changes the answer, apart from the messages."""
    return {
        "task_type": request.task_type,
        "model": pinned,
        "tools": [tool.model_dump() for tool in request.tools],
        "tool_choice": request.tool_choice,
        "response_schema": request.response_schema,
        "max_tokens": request.max_tokens,
        "temperature": request.temperature,
        "stop": list(request.stop),
        "seed": request.seed,
        "requirements": request.requirements.model_dump(),
    }


def exact_key(request: ModelRequest, pinned: str | None = None) -> str:
    """The key of a request in the exact cache.

    Two requests share a key when their messages, tools, schema, parameters, task type
    and pinned model are the same. ``metadata`` is not part of the key.
    """
    return content_hash({"shape": _shape(request, pinned), "messages": _message_view(request)})


def semantic_parts(request: ModelRequest, pinned: str | None = None) -> tuple[str, str] | None:
    """Split a request into the part that must match exactly and the text that may vary.

    Returns ``None`` for a request that must not be served from the semantic cache: one
    that offers tools or continues a tool conversation, where a similar question can
    need a different action.

    The exact part holds the system prompt, every data block, the schema and the
    parameters. Retrieved data is in the exact part on purpose: an answer written from one
    account's data is never served for another's, however similar the question.
    """
    if request.tools or any(message.role == "tool" or message.tool_calls for message in request.messages):
        return None
    fixed = {
        "shape": _shape(request, pinned),
        "system": [message.content for message in request.messages if message.role == "system"],
        "data": [
            [block.id, block.source, block.content] for message in request.messages for block in message.data
        ],
        "roles": [message.role for message in request.messages if message.role != "system"],
    }
    text = "\n".join(
        f"{message.role}: {message.content}" for message in request.messages if message.role != "system"
    )
    if not text.strip():
        return None
    return content_hash(fixed), text


@runtime_checkable
class ResponseCache(Protocol):
    """Storage for the exact cache."""

    async def get(self, *, tenant_id: str, key: str, now: float) -> ModelResponse | None:
        """The cached answer, or ``None`` when there is none or it has expired."""
        ...

    async def put(self, *, tenant_id: str, key: str, response: ModelResponse, expires_at: float) -> None:
        """Store an answer until ``expires_at``."""
        ...

    async def clear(self, tenant_id: str | None = None) -> int:
        """Drop one tenant's entries, or all entries. Returns how many were dropped."""
        ...


class InMemoryResponseCache:
    """An exact cache in memory. The least recently used entries make room for new ones."""

    def __init__(self, max_entries: int = 10_000) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max = max_entries
        self._entries: OrderedDict[tuple[str, str], tuple[float, ModelResponse]] = OrderedDict()

    async def get(self, *, tenant_id: str, key: str, now: float) -> ModelResponse | None:
        entry = self._entries.get((tenant_id, key))
        if entry is None:
            return None
        expires_at, response = entry
        if expires_at <= now:
            del self._entries[(tenant_id, key)]
            return None
        self._entries.move_to_end((tenant_id, key))
        return response

    async def put(self, *, tenant_id: str, key: str, response: ModelResponse, expires_at: float) -> None:
        self._entries[(tenant_id, key)] = (expires_at, response)
        self._entries.move_to_end((tenant_id, key))
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    async def clear(self, tenant_id: str | None = None) -> int:
        if tenant_id is None:
            count = len(self._entries)
            self._entries.clear()
            return count
        keys = [key for key in self._entries if key[0] == tenant_id]
        for key in keys:
            del self._entries[key]
        return len(keys)

    def __len__(self) -> int:
        return len(self._entries)


@runtime_checkable
class TextEmbedder(Protocol):
    """Anything that turns texts into vectors. The embedders of ``honeyguide-context`` fit."""

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]: ...


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norms = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norms if norms > 0 else 0.0


class SemanticCache:
    """Serves a stored answer for a request whose wording is close to an earlier one.

    ::

        cache = SemanticCache(HashingEmbedder(), threshold=0.92)
        router = Router(catalog, providers, semantic_cache=cache)

    A request is served from this cache only when it asks for ``cache="semantic"`` (or
    its task policy does) and the tenant allows caching. Entries are kept per tenant and
    per account, and only requests whose fixed part is identical are compared: see
    :func:`semantic_parts`. Entries live in memory, in this process.

    ``threshold`` is the cosine similarity two wordings need. Set it by looking at real
    pairs with your embedder: too low and different questions share an answer.
    """

    def __init__(
        self,
        embedder: TextEmbedder,
        *,
        threshold: float = 0.95,
        max_entries_per_group: int = 200,
        max_groups: int = 5_000,
    ) -> None:
        if not 0 < threshold <= 1:
            raise ValueError("threshold must be between 0 and 1")
        self._embedder = embedder
        self.threshold = threshold
        self._per_group = max(1, max_entries_per_group)
        self._max_groups = max(1, max_groups)
        self._groups: OrderedDict[tuple[str, str, str], list[tuple[list[float], float, ModelResponse]]] = (
            OrderedDict()
        )

    @staticmethod
    def _key(scope: Scope, group: str) -> tuple[str, str, str]:
        return (scope.tenant_id, scope.account_id or "", group)

    async def get(self, *, scope: Scope, group: str, text: str, now: float) -> ModelResponse | None:
        """The stored answer whose wording is closest to ``text``, if it is close enough."""
        key = self._key(scope, group)
        # A list of its own: other calls add, expire and clear entries while this one waits.
        entries = [entry for entry in self._groups.get(key, ()) if entry[1] > now]
        if not entries:
            self._groups.pop(key, None)
            return None
        self._groups[key][:] = entries
        vector = (await self._embedder.embed([text], scope=scope))[0]
        best = max(entries, key=lambda entry: _cosine(vector, entry[0]))
        if _cosine(vector, best[0]) < self.threshold:
            return None
        if key in self._groups:
            self._groups.move_to_end(key)
        return best[2]

    async def put(
        self, *, scope: Scope, group: str, text: str, response: ModelResponse, expires_at: float
    ) -> None:
        """Store an answer under the wording that produced it."""
        vector = (await self._embedder.embed([text], scope=scope))[0]
        key = self._key(scope, group)
        entries = self._groups.setdefault(key, [])
        entries.append((vector, expires_at, response))
        del entries[: max(0, len(entries) - self._per_group)]
        self._groups.move_to_end(key)
        while len(self._groups) > self._max_groups:
            self._groups.popitem(last=False)

    async def clear(self, tenant_id: str | None = None) -> int:
        """Drop one tenant's entries, or all entries. Returns how many were dropped."""
        keys = [key for key in self._groups if tenant_id is None or key[0] == tenant_id]
        count = sum(len(self._groups[key]) for key in keys)
        for key in keys:
            del self._groups[key]
        return count
