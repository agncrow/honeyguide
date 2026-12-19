"""What the load test runs: two workflows, and a model that takes a fixed time to answer.

``support``
    A support ticket goes through an agent that looks the customer's orders up with a tool
    and returns a typed triage, then a model writes the reply, then a step saves it. Three
    model calls, one tool call and one step in three supersteps. It measures the runtime
    and its journal, with nothing else on the database.

``leads``
    The reference application in ``examples/lead-assignment``, unchanged: two agents, a
    company look-up tool, reads from the simulated CRM, a search of the tenant's memory,
    two governed writes through the action plane, and the router with its spending kept in
    the database. Every part of Honeyguide is on the path of each run.

The model is scripted in both. It waits a fixed time before it answers, the way a real
model keeps a run waiting, and it keeps counters only, so it can serve millions of calls.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Agent,
    Budget,
    Context,
    Graph,
    Message,
    ModelRequest,
    ModelResponse,
    Scope,
    step,
    tool,
)
from honeyguide.core.llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    TokenUsage,
    ToolCall,
)

SUPPORT = "loadtest-support"
TOOL_LATENCY = 0.05
"""Seconds the order look-up takes, like a call to another service."""


@dataclass
class ModelStats:
    """Counters of a scripted model, read by the worker's stats reporter."""

    calls: int = 0
    in_flight: int = 0
    peak_in_flight: int = 0

    def begin(self) -> None:
        self.calls += 1
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)

    def end(self) -> None:
        self.in_flight -= 1


class LatencyModel:
    """A model gateway that answers after ``latency`` seconds.

    With ``jitter``, each call takes a time drawn evenly between ``latency * (1 - jitter)``
    and ``latency * (1 + jitter)``, as real models vary. The answer records the time it
    took in ``latency_ms``, so that the analysis can subtract it.

    It answers an agent that has tools with a call of its first tool, then with the
    smallest answer that fits the agent's output type, and any other request with a line
    of text.
    """

    def __init__(self, latency: float, jitter: float = 0.0) -> None:
        self.latency = latency
        self.jitter = jitter
        self.stats = ModelStats()
        self._random = random.Random()

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        self.stats.begin()
        try:
            seconds = self.latency
            if self.jitter > 0:
                seconds *= self._random.uniform(1 - self.jitter, 1 + self.jitter)
            if seconds > 0:
                await asyncio.sleep(seconds)
            return _answer(request).model_copy(update={"latency_ms": seconds * 1000})
        finally:
            self.stats.end()

    async def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        response = await self.complete(request, scope=scope, context=context)
        yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        raise NotImplementedError("the load test makes no embedding calls")


def _answer(request: ModelRequest) -> ModelResponse:
    text = "".join(message.text() for message in request.messages)
    # A real gateway names the model that answered, and the runtime pins it for the run.
    common: dict[str, Any] = {
        "model": "scripted-model",
        "provider": "scripted",
        "usage": TokenUsage(input_tokens=max(1, len(text) // 4), output_tokens=40),
    }
    called = any(message.role == "tool" for message in request.messages)
    if request.tools and not called:
        found = re.search(r"ticket ([A-Za-z0-9_-]+)", text)
        arguments = {"ticket_id": found.group(1) if found else "unknown"}
        call = ToolCall(id="call_1", name=request.tools[0].name, arguments=arguments)
        return ModelResponse(tool_calls=[call], finish_reason="tool_calls", **common)
    if request.response_schema is not None:
        answer = {"category": "billing", "priority": "normal", "summary": "The customer was charged twice."}
        return ModelResponse(content=json.dumps(answer), parsed=answer, **common)
    return ModelResponse(content="Sorry about the double charge. We have refunded one of them.", **common)


# -- the support workflow ------------------------------------------------------------------


class Ticket(BaseModel):
    ticket_id: str
    text: str
    triage: dict[str, Any] | None = None
    reply: str = ""
    saved: str = ""


class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    priority: Literal["low", "normal", "urgent"]
    summary: str


@tool
async def order_history(ticket_id: str) -> dict[str, Any]:
    """Look up the recent orders of the customer who wrote the ticket."""
    await asyncio.sleep(TOOL_LATENCY)
    return {"ticket_id": ticket_id, "orders": [{"id": "A-100", "status": "charged twice", "amount": 42.5}]}


triage = Agent(
    "triage",
    instructions="You triage support tickets. Look up the customer's orders before you answer.",
    tools=[order_history],
    output_type=Triage,
    output_key="triage",
    input=lambda state, handoff: f"Triage ticket {state.ticket_id}: {state.text}",
    budget=Budget(max_iterations=4),
)


async def write_reply(ctx: Context, state: Ticket) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[
                Message.system("Write a short, friendly reply to the customer."),
                Message.user(json.dumps(state.triage)),
            ],
            task_type="reply",
        )
    )
    return {"reply": response.content}


@step
async def store_reply(ticket_id: str, reply: str) -> str:
    return f"reply-{ticket_id}-{len(reply)}"


async def save(ctx: Context, state: Ticket) -> dict[str, Any]:
    return {"saved": await store_reply(ctx, state.ticket_id, state.reply)}


def support_graph() -> Graph[Ticket]:
    graph = Graph(SUPPORT, Ticket)
    graph.add_node(triage)
    graph.add_node("write_reply", write_reply)
    graph.add_node("save", save)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", "write_reply")
    graph.add_edge("write_reply", "save")
    graph.add_edge("save", END)
    return graph


def support_input(index: int) -> dict[str, Any]:
    return {"ticket_id": f"T-{index:07d}", "text": "I was charged twice for my last order."}


# -- the lead-assignment workload ----------------------------------------------------------

COUNTRIES = ("US", "CA", "BR", "GB", "DE", "FR", "IN", "SG", "AU", "JP")
SOURCES = ("referral", "partner", "event", "outbound", "web")
TITLES = ("VP Operations", "Owner", "Head of Sales Operations", "Director of IT", "Buyer", "Analyst")
DOMAINS = ("initech.example", "brightbakery.example", "tanaka-hi.example", "northwind.example")


def lead_id(index: int) -> str:
    return f"L-{index:07d}"


def lead_fields(index: int) -> dict[str, Any]:
    """An inbound lead with no owner yet. Leads differ in country, source, title and company."""
    domain = DOMAINS[index % len(DOMAINS)]
    return {
        "FirstName": "Alex",
        "LastName": f"Lead{index}",
        "Title": TITLES[index % len(TITLES)],
        "Company": domain.split(".")[0].title(),
        "Email": f"alex.{index}@{domain}",
        "Country": COUNTRIES[index % len(COUNTRIES)],
        "LeadSource": SOURCES[index % len(SOURCES)],
        "Description": "We would like a quote for our team.",
        "Status": "new",
        "OwnerId": None,
    }
