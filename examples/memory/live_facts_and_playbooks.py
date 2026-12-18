"""One question, three kinds of memory: live facts, playbooks and documents.

Different knowledge changes at different speeds, and it is kept accordingly:

* a fact that changes by the minute is read live from the system of record;
* guidance that is released like code comes from playbook files in the repository;
* documents and notes are searched in memory.

One query can ask for all three. The answer is one bundle, trimmed to a token budget, in
which every item says where it came from and how far it can be trusted.

Run it from the repository root::

    uv run python examples/memory/live_facts_and_playbooks.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from honeyguide.actions import SimulatedCrm
from honeyguide.context import Memory, Playbooks
from honeyguide.core import ContextBundle, ContextQuery, LookupSpec, MemoryLayer, Scope
from honeyguide.core.db import connect

SCOPE = Scope.system("acme")
PLAYBOOKS = Path(__file__).parent / "playbooks"


def show(bundle: ContextBundle) -> None:
    for item in bundle.items:
        trust = item.provenance.min_trust.name.lower()
        print(f"  {item.layer.value:<12} {item.source:<34} {trust:<15} {item.tokens:>3} tokens")
    print(f"  total {bundle.tokens} tokens, truncated: {bundle.truncated}, left out: {bundle.dropped}")


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)
    await crm.migrate()
    await crm.seed(
        "acme",
        "Lead",
        "L1",
        {
            "Company": "Initech",
            "Region": "emea",
            "Employees": 1200,
            "Status": "new",
            "Description": "We need 200 seats by March. Please call me about routing our order.",
        },
    )

    # --8<-- [start:setup]
    memory = Memory(db, connectors={"crm": crm}, playbooks=Playbooks.from_directory(PLAYBOOKS))
    await memory.migrate()
    # --8<-- [end:setup]
    print(f"playbooks loaded: {[playbook.id for playbook in memory.playbooks]}")

    await memory.ingest(
        "Initech asked twice last year to be routed to the enterprise team.",
        scope=SCOPE,
        trust="tenant_verified",
        title="Account note",
        source="note:initech-routing",
    )

    # --8<-- [start:query]
    query = ContextQuery(
        text="how do I route the Initech lead?",
        layers=(MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL),
        lookups=(
            LookupSpec(
                connector="crm",
                object_type="Lead",
                record_id="L1",
                fields=("Company", "Region", "Employees", "Description"),
            ),
        ),
    )
    bundle = await memory.assemble(query, scope=SCOPE)
    # --8<-- [end:query]
    print("\none bundle from three layers:")
    show(bundle)

    lookup = bundle.items[0]
    print("\nthe live record, as the model will see it:")
    for line in lookup.content.splitlines():
        print(f"  {line}")
    print("each field keeps its own label:")
    for label in lookup.provenance.labels:
        print(f"  {label.source}: {label.trust.name.lower()}")

    # --8<-- [start:budget]
    tight = await memory.assemble(query.model_copy(update={"token_budget": 90}), scope=SCOPE)
    # --8<-- [end:budget]
    print("\nthe same question with a budget of 90 tokens:")
    show(tight)

    by_name = await memory.assemble(
        ContextQuery(layers=(MemoryLayer.PROCEDURAL,), filters={"key": "discounts"}), scope=SCOPE
    )
    print(f"\na playbook by name: {by_name.items[0].title!r} from {by_name.items[0].source}")

    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
