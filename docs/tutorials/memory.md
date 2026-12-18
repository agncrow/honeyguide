# Memory and retrieval

**Goal:** a workflow that retrieves passages from memory, each with its source and its
trust label.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](../getting-started/installation.md).

An agent decides on what it is shown. Memory lives in the same database as the journal,
so a retrieval is one more call in the run's record.

## Store documents

Application code stores documents and says how far their author can be trusted:

```python title="examples/memory/first_retrieval.py"
--8<-- "examples/memory/first_retrieval.py:ingest"
```

`tenant_verified` says that the tenant wrote or reviewed these articles. Text from
outside, such as an e-mail or a web form, is stored as `external`.

## Retrieve from a node

A node asks a question and gets the passages that answer it:

```python
--8<-- "examples/memory/first_retrieval.py:node"
```

```bash
uv run python examples/memory/first_retrieval.py
```

```text
--8<-- "examples/memory/expected/first_retrieval.txt"
```

## What happened

Every passage came back with its source and its trust label, found by keyword search, by
vector search or by both. Here the search runs in SQLite with a small embedder that needs
no model, so the example runs anywhere. On Postgres, keyword search is full-text search,
and vector search uses pgvector when the extension is installed.

The retrieval is one call in the journal, with the question that was asked. So the replay
at the end returns the recorded passage, even though memory has changed since. A new run
sees the new article.

The trust label travels with the passage. When an agent proposes a change on the strength
of `external` text, policy sees that, and can ask a person first.

## Next

- [Memory and retrieval](../guides/memory.md) covers who can read what, live facts from a
  system of record, playbooks, writes to memory that are reviewed before they are used,
  and forgetting.
- [Model routing](model-routing.md): choose a model for each call.
