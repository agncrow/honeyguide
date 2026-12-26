"""Run one agent without writing a graph: what :meth:`Agent.run <honeyguide.core.Agent.run>` does.

The agent becomes the only node of a graph whose state is the text it is given and the
answer it gives. The graph runs on a runtime with a database in memory, so the run is
journaled and traced like any other, and nothing of it is left once the call returns.
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from pydantic import BaseModel

from honeyguide.core.agent import Agent, AgentResult
from honeyguide.core.budget import Budget
from honeyguide.core.errors import CallFailedError, ConfigurationError
from honeyguide.core.graph import END, START, Graph
from honeyguide.core.handoff import Handoff
from honeyguide.core.journal import EventType, RunStatus
from honeyguide.core.llm import ModelGateway
from honeyguide.core.scope import DEFAULT_TENANT, Scope
from honeyguide.core.state import load_state
from honeyguide.core.trace import Trace

from .runtime import Runtime

__all__ = ["AgentRunState", "run_agent"]


class AgentRunState(BaseModel):
    """The state of a run of one agent: the text it is given and the answer it gives."""

    input: str
    """The text the agent is given."""
    output: Any = None
    """The agent's answer, as JSON data."""


def _given_text(state: AgentRunState, handoff: Handoff | None) -> str:
    return state.input


def _workflow_name(agent: Agent) -> str:
    """The agent's name as the name of a workflow and its node, which allow fewer characters."""
    name = "".join(char if char.isalnum() or char in "_-." else "-" for char in agent.name)
    return name if any(char.isalnum() for char in name) else "agent"


def _not_supported(agent: Agent) -> list[str]:
    parts = []
    if agent.handoffs:
        parts.append("hands off to other agents")
    if agent.actions:
        parts.append("proposes actions, which need an action plane")
    if agent.context is not None:
        parts.append("reads memory, which needs a memory store")
    return parts


_ENDINGS = (EventType.RUN_STOPPED.value, EventType.RUN_ESCALATED.value)


def _reason(trace: Trace) -> str | None:
    """The reason the journal gives for a run that ended without an answer."""
    for event in reversed(trace.events):
        if event.type in _ENDINGS:
            reason = event.payload.get("reason")
            return str(reason) if reason else None
    return None


async def run_agent(
    agent: Agent,
    input: str,
    *,
    model: ModelGateway | str | None = None,
    scope: Scope | None = None,
    budget: Budget | None = None,
) -> AgentResult:
    """Run ``agent`` once on ``input`` and return its answer. See :meth:`Agent.run`."""
    if not isinstance(input, str):
        raise ConfigurationError(f"agent {agent.name!r} takes text, not {type(input).__name__}")
    refused = _not_supported(agent)
    if refused:
        raise ConfigurationError(
            f"agent {agent.name!r} {' and '.join(refused)}. Run it in a graph on a runtime "
            "instead of with run()"
        )

    node = copy.copy(agent)
    node.input = _given_text
    node.output_key = "output"
    gateway: ModelGateway | str
    if model is None:
        if agent.model is None or ":" not in agent.model:
            raise ConfigurationError(
                f"agent {agent.name!r} has no model to run on. Name one, as in "
                "Agent(..., model='anthropic:claude-sonnet-5-5'), or pass model= to run()"
            )
        gateway = agent.model
    else:
        gateway = model
        if isinstance(model, str):
            # The router built from this name knows no other model.
            node.model = None

    name = _workflow_name(agent)
    graph = Graph(name, AgentRunState)
    graph.add_node(name, node)
    graph.add_edge(START, name)
    graph.add_edge(name, END)

    runtime = await Runtime.open("sqlite://", model=gateway)
    try:
        runtime.register(graph)
        record = await runtime.run(
            name,
            {"input": input},
            scope=scope or Scope.system(DEFAULT_TENANT),
            budget=budget,
        )
        # A model that asks to be left alone for a while parks the run. Wait it out.
        while record.status is RunStatus.WAITING and record.wake_at is not None:
            await asyncio.sleep(max(0.0, record.wake_at - runtime.clock.now()))
            record = await runtime.drive(record.run_id)
        trace = await runtime.trace(record.run_id)
    finally:
        await runtime.close()

    if record.status is RunStatus.FAILED:
        error = record.error or {}
        raise CallFailedError(
            agent.name,
            str(error.get("type") or "Error"),
            str(error.get("message") or "the run failed"),
            details={"run_id": record.run_id},
        )
    output: Any = None
    reason: str | None = None
    if record.status is RunStatus.COMPLETED:
        output = (record.result or {}).get("output")
        if agent.output_type is not None and output is not None:
            output = load_state(agent.output_type, output)
    else:
        reason = _reason(trace)
    return AgentResult(status=record.status, output=output, reason=reason, run_id=record.run_id, trace=trace)
