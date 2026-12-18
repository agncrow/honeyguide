"""Run branches in parallel, fan out over a list, and join the results.

Run it from the repository root::

    uv run python examples/quickstart/parallel_branches.py
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, ClassVar

from pydantic import BaseModel

from honeyguide.core import END, START, Command, Context, Graph, Handoff, Scope, Send, append, step
from honeyguide.runtime import Runtime


class ResearchState(BaseModel):
    company: str
    # Branches that run in parallel write to the same field. The reducer says how to combine them.
    findings: Annotated[list[str], append] = []
    summary: str = ""


@step
async def search(source: str, company: str) -> str:
    return f"{source}: nothing unusual about {company}"


async def news(ctx: Context, state: ResearchState) -> dict[str, Any]:
    return {"findings": [await search(ctx, "news", state.company)]}


async def filings(ctx: Context, state: ResearchState) -> dict[str, Any]:
    return {"findings": [await search(ctx, "filings", state.company)]}


# --8<-- [start:fanout]
class Region(Handoff):
    """The typed message each fan-out visit receives."""

    schema_version: ClassVar[str] = "1"
    name: str


async def plan_regions(ctx: Context, state: ResearchState) -> Command:
    # Decide at run time how many visits to start: one "region" visit per item.
    return Command(goto=[Send("region", Region(name=name)) for name in ("emea", "apac")])


async def region(ctx: Context, state: ResearchState) -> dict[str, Any]:
    assert isinstance(ctx.handoff, Region)
    return {"findings": [await search(ctx, f"sales in {ctx.handoff.name}", state.company)]}


# --8<-- [end:fanout]


async def summarise(ctx: Context, state: ResearchState) -> dict[str, Any]:
    return {"summary": f"{len(state.findings)} findings about {state.company}"}


def build_graph() -> Graph[ResearchState]:
    graph = Graph("research", ResearchState)
    graph.add_node("news", news)
    graph.add_node("filings", filings)
    graph.add_node("plan_regions", plan_regions, destinations=["region"])
    graph.add_node("region", region, accepts=Region)
    graph.add_node("summarise", summarise)
    # Three edges from START: the three nodes run in the same superstep.
    graph.add_edge(START, "news")
    graph.add_edge(START, "filings")
    graph.add_edge(START, "plan_regions")
    # A list of sources is a join: "summarise" waits for all of them.
    graph.add_edge(["news", "filings", "region"], "summarise")
    graph.add_edge("summarise", END)
    return graph


async def main(database_url: str = "sqlite://") -> None:
    runtime = await Runtime.open(database_url)
    await runtime.migrate()
    runtime.register(build_graph())

    record = await runtime.run("research", {"company": "Acme"}, scope=Scope.system("acme"))
    result = record.result or {}
    print(f"status: {record.status.value}")
    print(f"summary: {result.get('summary')}")
    for finding in sorted(result.get("findings", [])):
        print(f"  {finding}")

    trace = await runtime.trace(record.run_id)
    print("visits:", ", ".join(visit.visit for visit in trace.visits()))
    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
