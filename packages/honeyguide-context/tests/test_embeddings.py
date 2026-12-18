"""Embedders."""

from __future__ import annotations

import math

import pytest

from honeyguide.context import GatewayEmbedder, HashingEmbedder, cosine
from honeyguide.core import Scope
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import EmbeddingRequest, EmbeddingResponse
from honeyguide.core.testing import ScriptedModel

SCOPE = Scope.system("tenant-a")


async def test_the_hashing_embedder_is_deterministic_and_normalised() -> None:
    embedder = HashingEmbedder(64)
    first, second = await embedder.embed(
        ["Assign the lead to the EMEA team", "Assign the lead to the EMEA team"], scope=SCOPE
    )
    assert first == second
    assert len(first) == 64
    assert math.isclose(math.sqrt(sum(v * v for v in first)), 1.0, abs_tol=1e-4)
    assert embedder.name == "hashing-64-v1"


async def test_texts_that_share_words_are_closer_than_unrelated_texts() -> None:
    embedder = HashingEmbedder()
    query, related, stem, unrelated = await embedder.embed(
        [
            "which team handles enterprise leads from EMEA",
            "Enterprise leads from EMEA are handled by the enterprise team",
            "lead assignment for enterprises",
            "the cafeteria serves lunch at noon",
        ],
        scope=SCOPE,
    )
    assert cosine(query, related) > 0.4
    assert cosine(query, stem) > cosine(query, unrelated)
    assert cosine(query, unrelated) < 0.1


async def test_empty_text_embeds_to_zeros_and_has_no_similarity() -> None:
    embedder = HashingEmbedder(16)
    (empty,) = await embedder.embed([""], scope=SCOPE)
    assert empty == [0.0] * 16
    assert cosine(empty, embedder.embed_one("anything")) == 0.0


def test_cosine_of_mismatched_lengths_is_zero() -> None:
    assert cosine([1.0, 0.0], [1.0, 0.0, 0.0]) == 0.0
    assert cosine([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert cosine([1.0, 0.0], [0.0, 1.0]) == 0.0


def test_a_hashing_embedder_needs_a_few_dimensions() -> None:
    with pytest.raises(ConfigurationError):
        HashingEmbedder(4)


class RecordingGateway(ScriptedModel):
    def __init__(self) -> None:
        super().__init__()
        self.embed_calls: list[EmbeddingRequest] = []

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: object = None
    ) -> EmbeddingResponse:  # type: ignore[override]
        self.embed_calls.append(request)
        return await super().embed(request, scope=scope)


async def test_the_gateway_embedder_batches_and_names_its_vector_space() -> None:
    gateway = RecordingGateway()
    embedder = GatewayEmbedder(gateway, model="embed-small", dimensions=12, batch_size=2)
    vectors = await embedder.embed(["a", "b", "c", "d", "e"], scope=SCOPE)
    assert len(vectors) == 5 and all(len(vector) == 12 for vector in vectors)
    assert [len(call.inputs) for call in gateway.embed_calls] == [2, 2, 1]
    assert all(call.model == "embed-small" and call.dimensions == 12 for call in gateway.embed_calls)
    assert embedder.name == "embed-small-12"
    assert GatewayEmbedder(gateway, dimensions=8).name == "gateway-default-8"
    assert GatewayEmbedder(gateway, dimensions=8, name="mine").name == "mine"


class WrongSizeGateway(ScriptedModel):
    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: object = None
    ) -> EmbeddingResponse:  # type: ignore[override]
        return EmbeddingResponse(vectors=[[0.1, 0.2] for _ in request.inputs])


class WrongCountGateway(ScriptedModel):
    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: object = None
    ) -> EmbeddingResponse:  # type: ignore[override]
        return EmbeddingResponse(vectors=[[0.0] * 4])


async def test_the_gateway_embedder_refuses_vectors_of_the_wrong_shape() -> None:
    with pytest.raises(ConfigurationError, match="2 dimensions, expected 4"):
        await GatewayEmbedder(WrongSizeGateway(), dimensions=4).embed(["a"], scope=SCOPE)
    with pytest.raises(ConfigurationError, match="1 vectors for 2 texts"):
        await GatewayEmbedder(WrongCountGateway(), dimensions=4).embed(["a", "b"], scope=SCOPE)


def test_the_gateway_embedder_validates_its_settings() -> None:
    with pytest.raises(ConfigurationError):
        GatewayEmbedder(ScriptedModel(), dimensions=0)
    with pytest.raises(ConfigurationError):
        GatewayEmbedder(ScriptedModel(), dimensions=8, batch_size=0)
