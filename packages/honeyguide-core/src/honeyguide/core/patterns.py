"""Multi-agent patterns as helpers over the one graph primitive.

Sequential pipelines, parallel fan-out and fan-in, and supervisors are not separate
engines. Each helper below only adds nodes and edges to a :class:`Graph`, so a system can
mix patterns freely and every pattern gets the same durability and tracing. Hierarchies
of teams need no helper: add a graph as a node of another graph.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypeVar

from pydantic import BaseModel

from .budget import Budget
from .errors import GraphError
from .graph import END, START, Graph, NodeFn, NodeRunnable, PlainNodeFn

__all__ = ["add_parallel", "sequential", "supervisor"]

S = TypeVar("S", bound=BaseModel)

NodeLike = NodeFn | PlainNodeFn | NodeRunnable | Graph[Any]


def _name_of(node: Any) -> str:
    name = getattr(node, "name", None) or getattr(node, "__name__", None)
    if not isinstance(name, str) or not name:
        raise GraphError(f"cannot derive a node name from {node!r}; pass (name, node) pairs")
    return name


def _named(nodes: Sequence[NodeLike | tuple[str, NodeLike]]) -> list[tuple[str, NodeLike]]:
    result: list[tuple[str, NodeLike]] = []
    for item in nodes:
        if isinstance(item, tuple):
            result.append(item)
        else:
            result.append((_name_of(item), item))
    return result


def sequential(
    name: str,
    state: type[S],
    steps: Sequence[NodeLike | tuple[str, NodeLike]],
    *,
    version: str = "1",
    budget: Budget | None = None,
) -> Graph[S]:
    """A pipeline: each node runs after the previous one."""
    named = _named(steps)
    if not named:
        raise GraphError("a sequential graph needs at least one step")
    graph: Graph[S] = Graph(name, state, version=version, budget=budget)
    previous = START
    for node_name, node in named:
        graph.add_node(node_name, node)
        graph.add_edge(previous, node_name)
        previous = node_name
    graph.add_edge(previous, END)
    return graph


def add_parallel(
    graph: Graph[S],
    source: str,
    branches: Sequence[NodeLike | tuple[str, NodeLike]],
    *,
    join: str,
) -> Graph[S]:
    """Fan out from ``source`` to ``branches`` and fan in at ``join``.

    The branches run in the same superstep. ``join`` (an existing node) runs once after
    all of them have completed. State fields written by more than one branch need a reducer.
    """
    named = _named(branches)
    if len(named) < 2:
        raise GraphError("a parallel block needs at least two branches")
    for node_name, node in named:
        graph.add_node(node_name, node)
        graph.add_edge(source, node_name)
    graph.add_edge([node_name for node_name, _ in named], join)
    return graph


def supervisor(
    name: str,
    state: type[S],
    *,
    supervisor: NodeRunnable,
    workers: Mapping[str, NodeLike],
    version: str = "1",
    budget: Budget | None = None,
    max_supersteps: int = 40,
) -> Graph[S]:
    """A supervisor that routes work among specialists.

    The supervisor is an agent whose handoff targets are the workers. Each worker returns
    control to the supervisor, which either hands off again or finishes. The loop is
    bounded twice: by the supervisor's own budget and by ``max_supersteps``.
    """
    if not workers:
        raise GraphError("a supervisor needs at least one worker")
    declared = set(supervisor.destinations())
    unknown = declared - set(workers)
    if unknown:
        raise GraphError(f"supervisor {supervisor.name!r} hands off to unknown workers {sorted(unknown)}")
    graph: Graph[S] = Graph(name, state, version=version, budget=budget, max_supersteps=max_supersteps)
    graph.add_node(supervisor.name, supervisor)
    graph.add_edge(START, supervisor.name)
    for worker_name, worker in workers.items():
        graph.add_node(worker_name, worker)
        graph.add_edge(worker_name, supervisor.name)
    return graph
