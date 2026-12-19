<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

# honeyguide-context

Memory and retrieval for AI agents, on the same database as the journal. A search
returns only what the caller may read, and every passage keeps the trust label it was
stored with, so policy knows when text from outside influenced a write.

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

## Install

```bash
pip install honeyguide-context
pip install "honeyguide-context[postgres]"  # with the Postgres driver
```

Most projects install [`honeyguide`](https://pypi.org/project/honeyguide/), which brings
every Honeyguide package and the `honeyguide` command.

## A quick look

Memory next to the runtime, a document stored with its trust label, and a workflow node
that retrieves from it:

```python
from honeyguide.context import Memory
from honeyguide.runtime import Runtime

memory = Memory(db)
runtime = Runtime(db, memory=memory)
await runtime.migrate()
await memory.migrate()

await memory.ingest(
    "Refunds are possible within 30 days.", scope=scope, trust="tenant_verified"
)


async def answer(ctx, state):
    bundle = await ctx.retrieve(state.question, top_k=3)
    return {"sources": bundle.citations()}
```

Retrieval is one journaled call, so a replay of the run sees the same passages again,
even after memory has changed. The
[memory examples](https://agncrow.github.io/honeyguide/examples/memory/) are complete
scripts that need no server and no key.

## Learn more

- [Memory and retrieval](https://agncrow.github.io/honeyguide/guides/memory/)
- [Tutorial: memory and retrieval](https://agncrow.github.io/honeyguide/tutorials/memory/)
- [Examples: access lists, governed writes, untrusted text, erasure](https://agncrow.github.io/honeyguide/examples/memory/)
- [Security model](https://agncrow.github.io/honeyguide/architecture/security/)
- [API reference](https://agncrow.github.io/honeyguide/reference/context/)

## Part of Honeyguide

Honeyguide is an open-source Python framework for reliable AI agents: durable workflows,
safe actions, memory, evaluation and model routing, on one runtime and one execution
journal. It is an early release, and the
[status page](https://agncrow.github.io/honeyguide/status/) says what is available and
the known limits.

| Package | What it holds |
|---|---|
| [`honeyguide`](https://pypi.org/project/honeyguide/) | All of the packages below, and the `honeyguide` command |
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | Graphs, state, agents, tools, steps and the journal's records |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | Durable execution, workers, schedules, traces and replay |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | Safe actions: governed writes to systems of record |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | Memory and retrieval |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | The model router and the provider adapters |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | Eval suites, gates and the pages that show traces |

## Licence

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
