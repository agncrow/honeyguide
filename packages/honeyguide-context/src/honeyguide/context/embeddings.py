"""Embedders: turn text into vectors for similarity search.

:class:`HashingEmbedder` needs no model and no network, so retrieval works out of the box
and tests are deterministic. :class:`GatewayEmbedder` asks a model gateway (the router
from ``honeyguide-routing`` or any other :class:`~honeyguide.core.ModelGateway`).
"""

from __future__ import annotations

import hashlib
import itertools
import math
from collections import Counter
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import EmbeddingRequest, ModelGateway
from honeyguide.core.scope import Scope

from .text import FUNCTION_WORDS, tokenize

__all__ = ["Embedder", "GatewayEmbedder", "HashingEmbedder", "cosine"]

_FEATURE_WEIGHTS = {"word": 1.0, "pair": 0.5, "piece": 0.3}


def _stem(word: str) -> str:
    """Fold a plural into its singular, so "leads" and "lead" are one feature. Nothing cleverer."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("sses"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


@runtime_checkable
class Embedder(Protocol):
    """Anything that can embed text.

    ``name`` identifies the vector space. Vectors from embedders with different names are
    never compared with each other, so changing the embedder does not corrupt search: old
    chunks are ignored by vector search until :meth:`~honeyguide.context.Memory.reindex`
    embeds them again.
    """

    name: str
    dimensions: int

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
        """Return one vector of length ``dimensions`` per text."""
        ...


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine similarity of two vectors, 0 when either is all zeros or the lengths differ."""
    if len(left) != len(right):
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right, strict=True):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


class HashingEmbedder:
    """A dependency-free embedder based on feature hashing.

    Words, pairs of neighbouring words and three-letter pieces of words are hashed into a
    fixed number of buckets, after common English function words are dropped and plurals
    are folded into singulars. Texts that share words, phrases or parts of words get
    similar vectors. It does not understand meaning the way a trained model does ("car"
    and "automobile" are unrelated to it), so use a model-based embedder in production
    and keep this one for development, tests and as a fallback.
    """

    def __init__(self, dimensions: int = 512) -> None:
        if dimensions < 8:
            raise ConfigurationError("a hashing embedder needs at least 8 dimensions")
        self.dimensions = dimensions
        self.name = f"hashing-{dimensions}-v1"

    def embed_one(self, text: str) -> list[float]:
        """Embed one text. The result is normalised to length 1 (or all zeros for empty text)."""
        words = [_stem(word) for word in tokenize(text) if word not in FUNCTION_WORDS]
        words = [word for word in words if word not in FUNCTION_WORDS]
        counts: Counter[tuple[str, str]] = Counter()
        for word in words:
            counts[("word", word)] += 1
            if len(word) > 3:
                for start in range(len(word) - 2):
                    counts[("piece", word[start : start + 3])] += 1
        for first, second in itertools.pairwise(words):
            counts[("pair", f"{first} {second}")] += 1

        vector = [0.0] * self.dimensions
        for (kind, feature), count in counts.items():
            digest = hashlib.blake2b(f"{kind}:{feature}".encode(), digest_size=8).digest()
            bucket = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[bucket] += sign * _FEATURE_WEIGHTS[kind] * (1.0 + math.log(count))
        norm = math.sqrt(sum(value * value for value in vector))
        if norm <= 0.0:
            return vector
        return [round(value / norm, 6) for value in vector]

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]


class GatewayEmbedder:
    """Embeds through a model gateway, in batches.

    ::

        embedder = GatewayEmbedder(gateway, model="my-embedding-model", dimensions=1024)
        memory = Memory(db, embedder=embedder)

    ``gateway`` is anything with the ``embed`` method of
    :class:`~honeyguide.core.ModelGateway`. ``dimensions`` must be the length of the
    vectors the model returns: a vector of another length is an error. The embedder's
    ``name`` is stored with every vector, and a search only compares vectors of the same
    name, so vectors from two models are never mixed.
    """

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        dimensions: int,
        model: str | None = None,
        batch_size: int = 64,
        name: str | None = None,
    ) -> None:
        if dimensions < 1:
            raise ConfigurationError("dimensions must be at least 1")
        if batch_size < 1:
            raise ConfigurationError("batch_size must be at least 1")
        self._gateway = gateway
        self._model = model
        self._batch_size = batch_size
        self.dimensions = dimensions
        self.name = name or f"{model or 'gateway-default'}-{dimensions}"

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = list(texts[start : start + self._batch_size])
            response = await self._gateway.embed(
                EmbeddingRequest(inputs=batch, model=self._model, dimensions=self.dimensions), scope=scope
            )
            if len(response.vectors) != len(batch):
                raise ConfigurationError(
                    f"the gateway returned {len(response.vectors)} vectors for {len(batch)} texts"
                )
            for vector in response.vectors:
                if len(vector) != self.dimensions:
                    raise ConfigurationError(
                        f"the gateway returned a vector of {len(vector)} dimensions, expected {self.dimensions}"
                    )
                vectors.append([float(value) for value in vector])
        return vectors
