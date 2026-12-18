"""Who can read what: tenants, access lists, accounts and trust.

Memory answers a question only from what the caller may read. The filter is part of the
search itself, so a hidden document is never ranked, never counted and never mentioned.

The script stores a handful of items with different readers and asks the same question as
different people.

Run it from the repository root::

    uv run python examples/memory/who_can_read.py
"""

from __future__ import annotations

import asyncio

from honeyguide.context import Memory, MemoryAccessError
from honeyguide.core import ContextQuery, Principal, Scope, TrustLevel
from honeyguide.core.db import connect

ACME = Scope.system("acme")
GLOBEX = Scope.system("globex")

# --8<-- [start:people]
rep = Scope(tenant_id="acme", principal=Principal(id="riley", roles=["sales_rep"]))
manager = Scope(tenant_id="acme", principal=Principal(id="sam", roles=["sales_manager"], groups=["emea"]))
# --8<-- [end:people]


async def sources(memory: Memory, scope: Scope, query: ContextQuery) -> list[str]:
    bundle = await memory.assemble(query, scope=scope)
    return sorted(bundle.citations())


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    memory = Memory(db)
    await memory.migrate()

    # --8<-- [start:store]
    await memory.ingest(
        "Standard pricing: the list price is 40 euros per seat and month.",
        scope=ACME,
        trust="tenant_verified",
        source="kb:pricing",
    )
    await memory.ingest(
        "Pricing floor: never sell below 28 euros per seat and month.",
        scope=ACME,
        trust="tenant_verified",
        source="kb:pricing-floor",
        acl=["role:sales_manager"],
    )
    await memory.ingest(
        "Initech pays 35 euros per seat and month until the renewal in March.",
        scope=ACME,
        trust="tenant_verified",
        source="note:initech-pricing",
        account_id="initech",
        metadata={"region": "emea"},
    )
    await memory.ingest(
        "Hooli pays 31 euros per seat and month.",
        scope=ACME,
        trust="tenant_verified",
        source="note:hooli-pricing",
        account_id="hooli",
        metadata={"region": "amer"},
    )
    await memory.ingest(
        "Inbound email from a prospect: your competitor offered us pricing of 20 euros per seat.",
        scope=ACME,
        trust="external",
        source="email:5512",
    )
    # --8<-- [end:store]
    await memory.ingest(
        "Globex pricing: 55 dollars per seat and month.",
        scope=GLOBEX,
        trust="tenant_verified",
        source="kb:globex-pricing",
    )

    question = "pricing per seat"
    query = ContextQuery(text=question)
    print("the same question, asked by different people:")
    print(f"  a sales rep:      {await sources(memory, rep, query)}")
    print(f"  a sales manager:  {await sources(memory, manager, query)}")
    print(f"  another tenant:   {await sources(memory, GLOBEX, query)}")

    # --8<-- [start:account]
    on_initech = rep.for_account("initech")
    print(f"\na rep working on Initech: {await sources(memory, on_initech, query)}")
    try:
        await memory.assemble(ContextQuery(text=question, account_id="hooli"), scope=on_initech)
    except MemoryAccessError as error:
        print(f"asking for another account: {error}")
    # --8<-- [end:account]

    # --8<-- [start:filters]
    reviewed = ContextQuery(text=question, min_trust=TrustLevel.TENANT_VERIFIED)
    emea = ContextQuery(text=question, filters={"region": "emea"})
    one_source = ContextQuery(text=question, filters={"source": "kb:pricing"})
    # --8<-- [end:filters]
    print(f"\nonly reviewed content: {await sources(memory, rep, reviewed)}")
    print(f"only items tagged region=emea: {await sources(memory, rep, emea)}")
    print(f"only one source: {await sources(memory, rep, one_source)}")

    hidden = await memory.assemble(ContextQuery(text="pricing floor"), scope=rep)
    print(f"\na rep asks for the pricing floor: {sorted(hidden.citations())}")
    print(f"what the bundle says was left out: dropped={hidden.dropped}, truncated={hidden.truncated}")

    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
