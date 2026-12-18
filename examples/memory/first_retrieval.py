"""Give a workflow something to read: store documents, then retrieve them from a node.

Four knowledge-base articles go into memory. A workflow node asks a question and gets
back the passages that answer it, each with its source, its rank and the trust label it
was stored with. The retrieval is one journaled call, so a replay of the run sees the same
passages again even after memory has changed.

Memory lives in the same SQLite database as the journal, and the default embedder needs no
model, so the script needs no server and no API key.

Run it from the repository root::

    uv run python examples/memory/first_retrieval.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.context import Memory
from honeyguide.core import END, START, CallKind, Context, ContextQuery, Graph, Scope
from honeyguide.core.db import connect
from honeyguide.runtime import RecordedReplay, Runtime

SCOPE = Scope.system("acme")

ARTICLES = [
    (
        "kb:lead-routing",
        "Lead routing",
        "Leads from EMEA with more than 500 employees go to the enterprise team. "
        "Smaller leads from EMEA go to the regional queue and are assigned round robin.",
    ),
    (
        "kb:refunds",
        "Refund policy",
        "A customer can ask for a refund within 30 days of the invoice date. "
        "Refunds above 5,000 euros need the approval of a finance manager.",
    ),
    (
        "kb:discounts",
        "Discount approval",
        "A sales rep may give up to 10 percent discount. "
        "Anything above that needs the approval of the regional sales director.",
    ),
    (
        "kb:travel",
        "Travel expenses",
        "Book train tickets through the travel portal. Hotels are reimbursed up to the city rate.",
    ),
]


# --8<-- [start:node]
class State(BaseModel):
    question: str
    sources: list[str] = []
    passages: list[str] = []


async def research(ctx: Context, state: State) -> dict[str, Any]:
    bundle = await ctx.retrieve(state.question, top_k=2)
    return {"sources": bundle.citations(), "passages": [item.content for item in bundle.items]}


# --8<-- [end:node]


def build_graph() -> Graph[State]:
    graph = Graph("research", State)
    graph.add_node("research", research)
    graph.add_edge(START, "research")
    graph.add_edge("research", END)
    return graph


# --8<-- [start:setup]
async def build(database_url: str = "sqlite://") -> tuple[Runtime, Memory]:
    db = connect(database_url)
    await db.open()
    memory = Memory(db)
    runtime = Runtime(db, memory=memory)
    await runtime.migrate()
    await memory.migrate()
    runtime.register(build_graph())
    return runtime, memory


# --8<-- [end:setup]


async def main() -> None:
    runtime, memory = await build()

    # --8<-- [start:ingest]
    for source, title, text in ARTICLES:
        await memory.ingest(text, scope=SCOPE, trust="tenant_verified", title=title, source=source)
    # --8<-- [end:ingest]

    question = {"question": "who gets a large lead from EMEA?"}
    run = await runtime.run("research", question, scope=SCOPE)
    assert run.result is not None
    print(f"run {run.status.value}")
    for source, passage in zip(run.result["sources"], run.result["passages"], strict=True):
        print(f"  {source}: {passage}")

    # --8<-- [start:bundle]
    query = ContextQuery(text="who approves refunds and discounts?", top_k=3)
    bundle = await memory.assemble(query, scope=SCOPE)
    print("\nthe bundle for another question:")
    for item in bundle.items:
        found_by = ", ".join(f"{name} #{rank}" for name, rank in item.metadata["memory"]["ranks"].items())
        trust = item.provenance.min_trust.name.lower()
        print(f"  {item.source} [{item.layer.value}, {trust}, {item.tokens} tokens] found by {found_by}")
    print(f"tokens used: {bundle.tokens}, searched with: {bundle.diagnostics['backends']}")
    # --8<-- [end:bundle]

    other_words = await memory.assemble(ContextQuery(text="can I get my money back?"), scope=SCOPE)
    print(f"a question in words no article uses: {other_words.citations()}")

    # --8<-- [start:journal]
    trace = await runtime.trace(run.run_id)
    (call,) = trace.calls(CallKind.RETRIEVE)
    print(f"\nin the journal: {trace.trajectory()}, asked {call.input}")
    # --8<-- [end:journal]

    # Memory moves on: the routing article is replaced by a new rule.
    await memory.ingest(
        "Since January every lead from EMEA goes to the regional queue.",
        scope=SCOPE,
        trust="tenant_verified",
        title="Lead routing 2027",
        source="kb:lead-routing-2027",
    )
    # --8<-- [start:replay]
    replay = RecordedReplay(trace)
    replayed = await runtime.run("research", question, scope=SCOPE, mode="replay", replay=replay)
    assert replayed.result is not None
    print(f"replayed after memory changed: {replayed.result['sources']} (searches run: {replay.stats.live})")
    # --8<-- [end:replay]
    live = await runtime.run("research", question, scope=SCOPE)
    assert live.result is not None
    print(f"a new run: {live.result['sources']}")

    await runtime.db.close()


if __name__ == "__main__":
    asyncio.run(main())
