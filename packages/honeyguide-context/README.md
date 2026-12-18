# honeyguide-context

Memory and retrieval for agents, on the same database as the journal.

- **Retrieval** that starts from who is asking: tenant, access list and account are part
  of the search, and row-level security backs them on Postgres.
- **Keyword and vector search** merged into one ranking, with an optional reranker,
  de-duplication and a token budget. Full-text search and pgvector on Postgres, pure
  Python on SQLite.
- **Six layers**: the run's state, episodes of past runs, documents, precomputed
  summaries with a time to live, playbook files, and live lookups in a system of record.
- **Governed writes**: a write from a run is validated, scanned for injected
  instructions, decided by a policy, versioned, attributed, and stored once.
- **Provenance**: every item keeps the trust label it was stored with, and retrieved
  text carries that label into the policy decision about the next write.
- **Forgetting**: erasure of everything about one person, retention per layer.

```python
from honeyguide.context import Memory
from honeyguide.runtime import Runtime

memory = Memory(db)
runtime = Runtime(db, memory=memory)
await runtime.migrate()
await memory.migrate()

await memory.ingest("Refunds are possible within 30 days.", scope=scope, trust="tenant_verified")


async def answer(ctx, state):
    bundle = await ctx.retrieve(state.question, top_k=3)
    return {"sources": bundle.citations()}
```

Part of [Honeyguide](https://github.com/agncrow/honeyguide), an open-source framework for reliable AI agents. See the [memory guide](https://agncrow.github.io/honeyguide/guides/memory/) and the [API reference](https://agncrow.github.io/honeyguide/reference/context/).

Licensed under either of the MIT licence ([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache licence, version 2.0 ([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your option.
