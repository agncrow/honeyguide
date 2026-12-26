"""The exact and the semantic answer cache."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from honeyguide.core.llm import (
    DataBlock,
    Message,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ToolCall,
    ToolSpec,
)
from honeyguide.core.scope import Scope
from honeyguide.routing import InMemoryResponseCache, SemanticCache, exact_key, semantic_parts

SCOPE = Scope.system("tenant-a")


def request(text: str = "What is our refund policy?", **fields: object) -> ModelRequest:
    return ModelRequest(messages=[Message.system("You answer briefly."), Message.user(text)], **fields)  # type: ignore[arg-type]


# -- keys --------------------------------------------------------------------------------------


def test_the_same_request_has_the_same_key() -> None:
    assert exact_key(request()) == exact_key(request())
    assert exact_key(request(metadata={"trace": "1"})) == exact_key(request(metadata={"trace": "2"}))


@pytest.mark.parametrize(
    "other",
    [
        request("What is our return policy?"),
        request(task_type="support"),
        request(max_tokens=10),
        request(temperature=0.5),
        request(seed=7),
        request(stop=["\n"]),
        request(tools=[ToolSpec(name="lookup")]),
        request(tool_choice="none"),
        request(response_schema={"type": "object"}),
        request(requirements=ModelRequirements(data_residency="eu")),
        ModelRequest(
            messages=[Message.system("You answer at length."), Message.user("What is our refund policy?")]
        ),
        ModelRequest(
            messages=[
                Message.system("You answer briefly."),
                Message.user("What is our refund policy?", data=[DataBlock(id="d1", content="30 days")]),
            ]
        ),
    ],
)
def test_anything_that_changes_the_answer_changes_the_key(other: ModelRequest) -> None:
    assert exact_key(other) != exact_key(request())


def test_a_pinned_call_has_its_own_key() -> None:
    assert exact_key(request(), "large") != exact_key(request())
    assert exact_key(request(), "large") != exact_key(request(), "small")


# -- the exact cache ---------------------------------------------------------------------------


async def test_the_exact_cache_returns_what_was_stored_until_it_expires() -> None:
    cache = InMemoryResponseCache()
    answer = ModelResponse(content="30 days")
    await cache.put(tenant_id="t", key="k", response=answer, expires_at=100.0)
    assert await cache.get(tenant_id="t", key="k", now=99.0) == answer
    assert await cache.get(tenant_id="t", key="k", now=100.0) is None
    assert len(cache) == 0


async def test_tenants_do_not_share_entries() -> None:
    cache = InMemoryResponseCache()
    await cache.put(tenant_id="a", key="k", response=ModelResponse(content="a's"), expires_at=100.0)
    assert await cache.get(tenant_id="b", key="k", now=0.0) is None
    assert await cache.get(tenant_id="a", key="other", now=0.0) is None


async def test_the_least_recently_used_entry_makes_room() -> None:
    cache = InMemoryResponseCache(max_entries=2)
    for key in ("one", "two"):
        await cache.put(tenant_id="t", key=key, response=ModelResponse(content=key), expires_at=100.0)
    assert await cache.get(tenant_id="t", key="one", now=0.0) is not None
    await cache.put(tenant_id="t", key="three", response=ModelResponse(content="three"), expires_at=100.0)
    assert await cache.get(tenant_id="t", key="two", now=0.0) is None
    assert await cache.get(tenant_id="t", key="one", now=0.0) is not None
    assert await cache.get(tenant_id="t", key="three", now=0.0) is not None
    with pytest.raises(ValueError, match="at least 1"):
        InMemoryResponseCache(max_entries=0)


async def test_clear_drops_one_tenant_or_everything() -> None:
    cache = InMemoryResponseCache()
    for tenant in ("a", "a2", "b"):
        await cache.put(tenant_id=tenant[0], key=tenant, response=ModelResponse(), expires_at=100.0)
    assert await cache.clear("a") == 2
    assert len(cache) == 1
    assert await cache.clear() == 1
    assert await cache.clear() == 0


# -- what may vary in a semantic match -----------------------------------------------------------


def test_only_the_wording_of_the_conversation_may_vary() -> None:
    first = semantic_parts(request("What is our refund policy?"))
    second = semantic_parts(request("How do refunds work?"))
    assert first is not None
    assert second is not None
    assert first[0] == second[0]
    assert first[1] == "user: What is our refund policy?"
    assert second[1] == "user: How do refunds work?"


@pytest.mark.parametrize(
    "other",
    [
        ModelRequest(
            messages=[Message.system("Another prompt."), Message.user("What is our refund policy?")]
        ),
        ModelRequest(
            messages=[
                Message.system("You answer briefly."),
                Message.user("What is our refund policy?", data=[DataBlock(id="d1", content="for ACME")]),
            ]
        ),
        request(response_schema={"type": "object"}),
        request(task_type="support"),
        request(max_tokens=50),
        ModelRequest(
            messages=[
                Message.system("You answer briefly."),
                Message.user("hi"),
                Message.assistant("hello"),
                Message.user("What is our refund policy?"),
            ]
        ),
    ],
)
def test_everything_else_must_be_identical(other: ModelRequest) -> None:
    base = semantic_parts(request())
    parts = semantic_parts(other)
    assert base is not None
    assert parts is not None
    assert parts[0] != base[0]


def test_a_pin_is_part_of_the_fixed_part() -> None:
    plain, pinned = semantic_parts(request()), semantic_parts(request(), "large")
    assert plain is not None
    assert pinned is not None
    assert plain[0] != pinned[0]


def test_requests_with_tools_are_never_matched_by_meaning() -> None:
    assert semantic_parts(request(tools=[ToolSpec(name="lookup")])) is None
    in_a_tool_loop = ModelRequest(
        messages=[
            Message.user("look it up"),
            Message.assistant(tool_calls=[ToolCall(id="c1", name="lookup")]),
            Message.tool("c1", "found"),
        ]
    )
    assert semantic_parts(in_a_tool_loop) is None
    assert semantic_parts(ModelRequest(messages=[Message.system("only a system prompt")])) is None


# -- the semantic cache --------------------------------------------------------------------------


class WordEmbedder:
    """Counts a few known words, so the tests can control how close two texts are."""

    words = ("refund", "policy", "invoice", "weather", "return")

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
        self.calls += 1
        return [[float(text.lower().count(word)) for word in self.words] for text in texts]


async def test_a_close_wording_gets_the_stored_answer() -> None:
    cache = SemanticCache(WordEmbedder(), threshold=0.7)
    answer = ModelResponse(content="30 days")
    await cache.put(
        scope=SCOPE, group="g", text="what is the refund policy", response=answer, expires_at=100.0
    )
    assert await cache.get(scope=SCOPE, group="g", text="refund policy please", now=0.0) == answer
    assert await cache.get(scope=SCOPE, group="g", text="is there a refund", now=0.0) == answer
    assert await cache.get(scope=SCOPE, group="g", text="how is the weather", now=0.0) is None
    assert await cache.get(scope=SCOPE, group="g", text="nothing known", now=0.0) is None


async def test_the_closest_stored_wording_wins() -> None:
    cache = SemanticCache(WordEmbedder(), threshold=0.5)
    await cache.put(
        scope=SCOPE, group="g", text="refund", response=ModelResponse(content="refund"), expires_at=100.0
    )
    await cache.put(
        scope=SCOPE, group="g", text="refund policy", response=ModelResponse(content="both"), expires_at=100.0
    )
    found = await cache.get(scope=SCOPE, group="g", text="the refund policy", now=0.0)
    assert found is not None
    assert found.content == "both"


async def test_entries_are_kept_per_tenant_account_and_group() -> None:
    cache = SemanticCache(WordEmbedder(), threshold=0.9)
    await cache.put(scope=SCOPE, group="g", text="refund policy", response=ModelResponse(), expires_at=100.0)
    assert await cache.get(scope=Scope.system("tenant-b"), group="g", text="refund policy", now=0.0) is None
    assert (
        await cache.get(scope=SCOPE.for_account("acct-1"), group="g", text="refund policy", now=0.0) is None
    )
    assert await cache.get(scope=SCOPE, group="other", text="refund policy", now=0.0) is None
    assert await cache.get(scope=SCOPE, group="g", text="refund policy", now=0.0) is not None


async def test_semantic_entries_expire_and_groups_are_bounded() -> None:
    embedder = WordEmbedder()
    cache = SemanticCache(embedder, threshold=0.9, max_entries_per_group=2, max_groups=2)
    await cache.put(
        scope=SCOPE, group="g", text="refund", response=ModelResponse(content="1"), expires_at=10.0
    )
    assert await cache.get(scope=SCOPE, group="g", text="refund", now=10.0) is None
    calls = embedder.calls
    assert await cache.get(scope=SCOPE, group="g", text="refund", now=10.0) is None
    assert embedder.calls == calls, "an empty group needs no embedding call"

    for text in ("refund", "policy", "invoice"):
        await cache.put(
            scope=SCOPE, group="g", text=text, response=ModelResponse(content=text), expires_at=100.0
        )
    assert await cache.get(scope=SCOPE, group="g", text="refund", now=0.0) is None
    assert await cache.get(scope=SCOPE, group="g", text="invoice", now=0.0) is not None

    await cache.put(scope=SCOPE, group="h", text="refund", response=ModelResponse(), expires_at=100.0)
    await cache.put(scope=SCOPE, group="i", text="refund", response=ModelResponse(), expires_at=100.0)
    assert await cache.get(scope=SCOPE, group="g", text="invoice", now=0.0) is None
    assert await cache.clear("tenant-a") == 2
    assert await cache.clear() == 0


@pytest.mark.parametrize("meanwhile", ["expired", "cleared", "replaced"])
async def test_a_group_can_change_while_a_wording_is_embedded(meanwhile: str) -> None:
    """Another call expired the last entry in that time, and this one failed on the empty group."""
    embedder = WordEmbedder()
    cache = SemanticCache(embedder, threshold=0.9, max_groups=1)
    answer = ModelResponse(content="30 days")
    await cache.put(scope=SCOPE, group="g", text="refund", response=answer, expires_at=10.0)

    class Interrupted(WordEmbedder):
        async def embed(self, texts: Sequence[str], *, scope: Scope) -> list[list[float]]:
            cache._embedder = embedder
            if meanwhile == "expired":
                assert await cache.get(scope=SCOPE, group="g", text="refund", now=10.0) is None
            elif meanwhile == "cleared":
                assert await cache.clear() == 1
            else:
                await cache.put(scope=SCOPE, group="h", text="x", response=answer, expires_at=10.0)
            return await super().embed(texts, scope=scope)

    cache._embedder = Interrupted()
    assert await cache.get(scope=SCOPE, group="g", text="refund", now=9.9) == answer
    assert await cache.get(scope=SCOPE, group="g", text="refund", now=10.0) is None


def test_a_threshold_must_be_a_similarity() -> None:
    with pytest.raises(ValueError, match="between 0 and 1"):
        SemanticCache(WordEmbedder(), threshold=0)
    with pytest.raises(ValueError, match="between 0 and 1"):
        SemanticCache(WordEmbedder(), threshold=1.5)
