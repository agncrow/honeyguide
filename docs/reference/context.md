# honeyguide.context

Memory and retrieval: the `Memory` component, embedders, the write policy, playbooks,
the injection detector, ranking and the test helpers. The
[memory guide](../guides/memory.md) explains how the parts work together.

```python
from honeyguide.context import Memory, MemorySettings, Playbooks
```

The types that cross package boundaries, such as `ContextQuery`, `ContextBundle` and
`MemoryWrite`, are part of [honeyguide.core](core.md#memory).

## The memory component

::: honeyguide.context.memory.Memory

::: honeyguide.context.memory.MemorySettings

::: honeyguide.context.memory.ErasureReport

::: honeyguide.context.memory.MemoryAccessError

## Stored items

::: honeyguide.context.store.MemoryItem

::: honeyguide.context.store.ItemStatus

::: honeyguide.context.store.MemoryEvent

## The write policy

::: honeyguide.context.governance.DefaultWritePolicy
    options:
      members: false

::: honeyguide.context.governance.WritePolicy

::: honeyguide.context.governance.WriteRequest

::: honeyguide.context.governance.WriteDecision

::: honeyguide.context.governance.WriteEffect

::: honeyguide.context.governance.free_text_trust

## Embedders

::: honeyguide.context.embeddings.Embedder

::: honeyguide.context.embeddings.HashingEmbedder

::: honeyguide.context.embeddings.GatewayEmbedder
    options:
      members: false

::: honeyguide.context.embeddings.cosine

## Playbooks

::: honeyguide.context.playbooks.Playbooks

::: honeyguide.context.playbooks.Playbook

## Injection detection

::: honeyguide.context.detect.HeuristicInjectionDetector

::: honeyguide.context.detect.InjectionDetector

::: honeyguide.context.detect.NoDetector

::: honeyguide.context.detect.Detection

::: honeyguide.context.detect.Finding

## Ranking

::: honeyguide.context.ranking.reciprocal_rank_fusion

::: honeyguide.context.ranking.Reranker

::: honeyguide.context.ranking.CoverageReranker
    options:
      members: false

::: honeyguide.context.ranking.Candidate

## Text

::: honeyguide.context.text.Chunker

::: honeyguide.context.text.ParagraphChunker
    options:
      members: false

::: honeyguide.context.text.estimate_tokens

::: honeyguide.context.text.tokenize

::: honeyguide.context.text.content_words

## Episodes

::: honeyguide.context.episodes.episode_from_trace

## The store

`Memory` uses a `MemoryStore` for its tables. Application code rarely needs it directly.

::: honeyguide.context.store.MemoryStore
    options:
      members:
        - migrate
        - vector_backend
        - pgvector_version
        - create_vector_index

## Test helpers

`honeyguide.context.testing` is a pytest plugin. Enable it together with the core plugin:

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.context.testing"]
```

It provides the fixture `memory`: a migrated, empty `Memory` on the test database,
running on the fake clock, with the embedder that needs no model.

::: honeyguide.context.testing.memory_admin
