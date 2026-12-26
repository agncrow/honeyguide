"""Graphs: the explicit path through a workflow.

A :class:`Graph` is a set of named nodes and the edges between them. A node is an async
function, an agent, or another graph. Execution proceeds in *supersteps*: all nodes that
are due run in parallel, their state updates are merged through reducers, and the edges
decide which nodes run next. The runtime checkpoints after every superstep and journals
every call inside a node, so a crashed run resumes at the exact call it was making.

Sequential pipelines, parallel fan-out and fan-in, supervisors and hierarchies are all
written with this one primitive (see :mod:`honeyguide.core.patterns`).
"""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Generic, Literal, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

from .budget import Budget
from .context import Context
from .errors import GraphError
from .handoff import Handoff
from .plain import SyncContext, is_async_callable

__all__ = [
    "END",
    "START",
    "Command",
    "CompiledGraph",
    "ConditionalEdge",
    "Escalate",
    "Graph",
    "Join",
    "NodeFn",
    "NodeResult",
    "NodeRunnable",
    "NodeSpec",
    "PlainNodeFn",
    "Send",
    "Stop",
    "TaskSpec",
    "resolve_next",
]

START: Final = "__start__"
END: Final = "__end__"

S = TypeVar("S", bound=BaseModel)


@dataclass(frozen=True)
class Send:
    """Run ``node`` once with its own handoff. Several ``Send`` to one node fan out (map)."""

    node: str
    handoff: Any = None
    """A :class:`~honeyguide.core.handoff.Handoff` instance for the target node."""


@dataclass(frozen=True)
class Command:
    """A node result that both updates state and chooses where to go next."""

    update: Mapping[str, Any] | BaseModel | None = None
    goto: str | Send | Sequence[str | Send] | None = None
    handoff: Handoff | None = None
    """Typed message for the ``goto`` target (when ``goto`` is a single node name)."""


@dataclass(frozen=True)
class Stop:
    """End the run in the ``stopped`` state: the work was ended on purpose before the goal was reached."""

    reason: str = ""
    update: Mapping[str, Any] | BaseModel | None = None


@dataclass(frozen=True)
class Escalate:
    """End the run in the ``escalated`` state: a person (or another system) must take over."""

    reason: str
    to: str = "human"
    update: Mapping[str, Any] | BaseModel | None = None


NodeResult = None | Mapping[str, Any] | BaseModel | Command | Stop | Escalate
NodeFn = Callable[[Context, Any], Awaitable[NodeResult]]
PlainNodeFn = Callable[[SyncContext, Any], NodeResult]
"""A node written as a plain function. It runs in a worker thread with a :class:`SyncContext`."""
AnyNodeFn = TypeVar("AnyNodeFn", bound=NodeFn | PlainNodeFn)


@runtime_checkable
class NodeRunnable(Protocol):
    """An object that can act as a node (agents implement this)."""

    name: str

    async def run_node(self, ctx: Context, state: Any) -> NodeResult: ...

    def destinations(self) -> Sequence[str]:
        """Nodes this runnable may route to on its own (handoff targets)."""
        ...


@dataclass(frozen=True)
class NodeSpec:
    name: str
    kind: Literal["function", "agent", "subgraph"]
    fn: NodeFn | PlainNodeFn | None = None
    plain: bool = False
    """A plain function node, run in a worker thread with a :class:`SyncContext`."""
    runnable: NodeRunnable | None = None
    subgraph: CompiledGraph[Any] | None = None
    accepts: type[Handoff] | None = None
    destinations: tuple[str, ...] = ()
    timeout: float | None = None
    subgraph_input: Callable[[Any], Mapping[str, Any]] | None = None
    subgraph_output: Callable[[Any], Mapping[str, Any]] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


Router = Callable[[Any], "str | Send | Sequence[str | Send] | None"]


@dataclass(frozen=True)
class ConditionalEdge:
    source: str
    router: Router
    mapping: Mapping[str, str] | None
    targets: tuple[str, ...]


@dataclass(frozen=True)
class Join:
    """``target`` runs once every node in ``sources`` has completed since it last ran."""

    sources: tuple[str, ...]
    target: str

    @property
    def key(self) -> str:
        return "+".join(self.sources) + "->" + self.target


@dataclass(frozen=True)
class TaskSpec:
    """One node visit that is due in the next superstep."""

    node: str
    handoff: Any = None
    """A :class:`Handoff`, or a :class:`HandoffEnvelope` once the runtime has sealed it."""
    source: str | None = None


def _source_of(obj: Any) -> str:
    try:
        return inspect.getsource(obj)
    except (OSError, TypeError):
        return repr(getattr(obj, "__qualname__", obj))


class CompiledGraph(Generic[S]):
    """A validated, immutable graph that the runtime can execute."""

    def __init__(
        self,
        *,
        name: str,
        version: str,
        state_model: type[S],
        nodes: Mapping[str, NodeSpec],
        edges: Mapping[str, tuple[str, ...]],
        conditional: Mapping[str, tuple[ConditionalEdge, ...]],
        joins: tuple[Join, ...],
        budget: Budget | None,
        max_supersteps: int,
        description: str,
    ) -> None:
        self.name = name
        self.version = version
        self.state_model = state_model
        self.nodes = dict(nodes)
        self.edges = dict(edges)
        self.conditional = dict(conditional)
        self.joins = joins
        self.budget = budget
        self.max_supersteps = max_supersteps
        self.description = description
        self.code_hash = self._compute_code_hash()

    @property
    def entry(self) -> tuple[str, ...]:
        return self.edges.get(START, ())

    def _compute_code_hash(self) -> str:
        digest = hashlib.sha256()
        digest.update(f"{self.name}\x1f{self.version}\x1f".encode())
        digest.update(
            repr(sorted(self.state_model.model_json_schema().items(), key=lambda kv: kv[0])).encode()
        )
        for name in sorted(self.nodes):
            spec = self.nodes[name]
            digest.update(f"\x1enode:{name}:{spec.kind}:".encode())
            if spec.fn is not None:
                digest.update(_source_of(spec.fn).encode())
            if spec.runnable is not None:
                fingerprint = getattr(spec.runnable, "fingerprint", None)
                digest.update((fingerprint() if callable(fingerprint) else repr(spec.runnable)).encode())
            if spec.subgraph is not None:
                digest.update(spec.subgraph.code_hash.encode())
        for source in sorted(self.edges):
            digest.update(f"\x1eedge:{source}->{','.join(self.edges[source])}".encode())
        for source in sorted(self.conditional):
            for cond in self.conditional[source]:
                digest.update(
                    f"\x1econd:{source}:{_source_of(cond.router)}:{','.join(cond.targets)}".encode()
                )
        for join in self.joins:
            digest.update(f"\x1ejoin:{join.key}".encode())
        return digest.hexdigest()

    def describe(self) -> dict[str, Any]:
        """A JSON description of the graph, for documentation and the trace viewer."""
        return {
            "name": self.name,
            "version": self.version,
            "code_hash": self.code_hash,
            "state": self.state_model.__name__,
            "nodes": [
                {
                    "name": spec.name,
                    "kind": spec.kind,
                    "accepts": spec.accepts.__name__ if spec.accepts else None,
                    "destinations": list(spec.destinations),
                }
                for spec in self.nodes.values()
            ],
            "edges": [{"source": s, "target": t} for s, targets in self.edges.items() for t in targets],
            "conditional": [
                {"source": s, "targets": list(cond.targets)}
                for s, conds in self.conditional.items()
                for cond in conds
            ],
            "joins": [{"sources": list(j.sources), "target": j.target} for j in self.joins],
        }

    def initial_tasks(self) -> list[TaskSpec]:
        return [TaskSpec(node=name, source=START) for name in self.entry if name != END]


def resolve_next(
    graph: CompiledGraph[Any],
    completed: Sequence[tuple[str, tuple[str | Send, ...] | None, Any]],
    state: BaseModel,
    join_progress: Mapping[str, Sequence[str]],
) -> tuple[list[TaskSpec], dict[str, list[str]]]:
    """Decide which node visits run in the next superstep.

    ``completed`` lists the visits that just finished, in task order, as
    ``(node, goto, handoff)``. ``goto`` is ``None`` when the node did not choose a
    destination itself, in which case the graph's edges decide.

    Returns the next tasks and the updated join progress. Plain node targets are
    de-duplicated: a node reached from several predecessors in one superstep runs once.
    ``Send`` targets are never merged.
    """
    progress: dict[str, list[str]] = {key: list(done) for key, done in join_progress.items()}
    tasks: list[TaskSpec] = []
    seen_plain: set[str] = set()

    def add_plain(target: str, source: str, handoff: Any = None) -> None:
        if target == END:
            return
        if target not in graph.nodes:
            raise GraphError(f"node {source!r} routed to unknown node {target!r} in graph {graph.name!r}")
        if handoff is None:
            if target in seen_plain:
                return
            seen_plain.add(target)
        tasks.append(TaskSpec(node=target, handoff=handoff, source=source))

    def add_target(target: str | Send, source: str, handoff: Any = None) -> None:
        if isinstance(target, Send):
            if target.node == END:
                return
            if target.node not in graph.nodes:
                raise GraphError(
                    f"node {source!r} sent to unknown node {target.node!r} in graph {graph.name!r}"
                )
            tasks.append(TaskSpec(node=target.node, handoff=target.handoff, source=source))
        else:
            add_plain(target, source, handoff)

    for node, goto, handoff in completed:
        if goto is not None:
            single = len(goto) == 1 and isinstance(goto[0], str)
            for target in goto:
                add_target(target, node, handoff if single else None)
        else:
            for target in graph.edges.get(node, ()):
                add_plain(target, node)
            for cond in graph.conditional.get(node, ()):
                chosen = cond.router(state)
                if chosen is None:
                    continue
                items: Sequence[str | Send] = [chosen] if isinstance(chosen, str | Send) else list(chosen)
                for item in items:
                    if isinstance(item, Send):
                        add_target(item, node)
                        continue
                    mapped = cond.mapping.get(item) if cond.mapping is not None else item
                    if mapped is None:
                        raise GraphError(
                            f"router for {node!r} returned {item!r}, which is not in its mapping "
                            f"{sorted(cond.mapping or {})}"
                        )
                    add_plain(mapped, node)
        for join in graph.joins:
            if node in join.sources:
                done = progress.setdefault(join.key, [])
                if node not in done:
                    done.append(node)
                if set(done) >= set(join.sources):
                    progress[join.key] = []
                    add_plain(join.target, node)

    return tasks, {key: done for key, done in progress.items() if done}


class Graph(Generic[S]):
    """Builder for a workflow graph.

    ::

        graph = Graph("lead_assignment", LeadState, version="1")
        graph.add_node("intake", intake)
        graph.add_node("qualify", qualifier_agent)
        graph.add_edge(START, "intake")
        graph.add_edge("intake", "qualify")
        graph.add_edge("qualify", END)
        compiled = graph.compile()
    """

    def __init__(
        self,
        name: str,
        state: type[S],
        *,
        version: str = "1",
        budget: Budget | None = None,
        max_supersteps: int = 200,
        description: str = "",
    ) -> None:
        if not name or not name.replace("_", "").replace("-", "").replace(".", "").isalnum():
            raise GraphError(f"invalid graph name {name!r}: use letters, digits, '_', '-' and '.'")
        if not (isinstance(state, type) and issubclass(state, BaseModel)):
            raise GraphError("graph state must be a pydantic model class")
        if max_supersteps < 1:
            raise GraphError("max_supersteps must be at least 1")
        self.name = name
        self.state_model = state
        self.version = str(version)
        self.budget = budget
        self.max_supersteps = max_supersteps
        self.description = description
        self._nodes: dict[str, NodeSpec] = {}
        self._edges: dict[str, list[str]] = {}
        self._conditional: dict[str, list[ConditionalEdge]] = {}
        self._joins: list[Join] = []

    # -- nodes ------------------------------------------------------------------------

    def add_node(
        self,
        name: str | NodeRunnable,
        node: NodeFn | PlainNodeFn | NodeRunnable | Graph[Any] | CompiledGraph[Any] | None = None,
        *,
        accepts: type[Handoff] | None = None,
        destinations: Sequence[str] = (),
        timeout: float | None = None,
        input: Callable[[Any], Mapping[str, Any]] | None = None,
        output: Callable[[Any], Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Graph[S]:
        """Add a node. ``node`` may be a function, an agent, or another graph.

        A function takes the context and the state. An async function gets a
        :class:`~honeyguide.core.Context`; a plain function runs in a worker thread and
        gets a :class:`~honeyguide.core.SyncContext`, whose methods need no ``await``.

        ``accepts`` declares the handoff type the node takes. ``destinations`` lists nodes
        the node may route to with ``Command(goto=...)`` so the graph can be validated.
        For a subgraph, ``input`` maps the parent state to the child's input and ``output``
        maps the child's final state to a parent update.
        """
        if node is None:
            if isinstance(name, str):
                raise GraphError("add_node(name) needs a function, agent or graph as the second argument")
            node = name
            name = name.name
        assert isinstance(name, str)
        if name in (START, END):
            raise GraphError(f"{name!r} is reserved")
        if name in self._nodes:
            raise GraphError(f"node {name!r} is already defined in graph {self.name!r}")
        if "/" in name or ":" in name or not name:
            raise GraphError(f"invalid node name {name!r}: '/' and ':' are not allowed")

        meta = dict(metadata or {})
        if isinstance(node, Graph):
            node = node.compile()
        if isinstance(node, CompiledGraph):
            spec = NodeSpec(
                name=name,
                kind="subgraph",
                subgraph=node,
                accepts=accepts,
                destinations=tuple(destinations),
                timeout=timeout,
                subgraph_input=input,
                subgraph_output=output,
                metadata=meta,
            )
        elif isinstance(node, NodeRunnable):
            runnable_accepts = accepts or getattr(node, "accepts", None)
            spec = NodeSpec(
                name=name,
                kind="agent",
                runnable=node,
                accepts=runnable_accepts,
                destinations=tuple(dict.fromkeys([*destinations, *node.destinations()])),
                timeout=timeout,
                metadata=meta,
            )
        elif callable(node):
            spec = NodeSpec(
                name=name,
                kind="function",
                fn=node,
                plain=not is_async_callable(node),
                accepts=accepts,
                destinations=tuple(destinations),
                timeout=timeout,
                metadata=meta,
            )
        else:
            raise GraphError(f"node {name!r} must be a function, an agent or a graph")
        self._nodes[name] = spec
        return self

    def node(
        self,
        name: str | None = None,
        *,
        accepts: type[Handoff] | None = None,
        destinations: Sequence[str] = (),
        timeout: float | None = None,
    ) -> Callable[[AnyNodeFn], AnyNodeFn]:
        """Decorator form of :meth:`add_node`."""

        def register(fn: AnyNodeFn) -> AnyNodeFn:
            self.add_node(
                name or fn.__name__,
                fn,
                accepts=accepts,
                destinations=destinations,
                timeout=timeout,
            )
            return fn

        return register

    # -- edges ------------------------------------------------------------------------

    def add_edge(self, source: str | Sequence[str], target: str) -> Graph[S]:
        """Add an edge. A list of sources makes ``target`` wait for all of them (a join)."""
        if isinstance(source, str):
            if source == END:
                raise GraphError("END cannot be the source of an edge")
            if target == START:
                raise GraphError("START cannot be the target of an edge")
            targets = self._edges.setdefault(source, [])
            if target not in targets:
                targets.append(target)
        else:
            sources = tuple(source)
            if len(sources) < 2:
                raise GraphError("a join needs at least two source nodes")
            if START in sources or END in sources or target in (START, END):
                raise GraphError("joins connect ordinary nodes")
            join = Join(sources=sources, target=target)
            if join not in self._joins:  # like an edge, a join that is added twice counts once
                self._joins.append(join)
        return self

    def add_conditional_edges(
        self,
        source: str,
        router: Router,
        mapping: Mapping[str, str] | Sequence[str] | None = None,
    ) -> Graph[S]:
        """Route from ``source`` using ``router(state)``.

        ``router`` returns a key (or keys). With a dict ``mapping`` the keys are translated
        to node names. With a list, or without a mapping, the router returns node names
        directly; pass the list of possible targets so the graph can be validated.
        """
        if source == END:
            raise GraphError("END cannot be the source of an edge")
        if source == START:
            raise GraphError(
                "START cannot have conditional edges: start with a node that does nothing "
                "(return None) and route from it"
            )
        if isinstance(mapping, Mapping):
            edge = ConditionalEdge(
                source=source, router=router, mapping=dict(mapping), targets=tuple(mapping.values())
            )
        else:
            edge = ConditionalEdge(source=source, router=router, mapping=None, targets=tuple(mapping or ()))
        self._conditional.setdefault(source, []).append(edge)
        return self

    def set_entry(self, node: str) -> Graph[S]:
        return self.add_edge(START, node)

    # -- compile ----------------------------------------------------------------------

    def compile(self) -> CompiledGraph[S]:
        """Validate the graph and freeze it."""
        errors: list[str] = []
        nodes = self._nodes

        def known(name: str) -> bool:
            return name in nodes or name in (START, END)

        if not self._edges.get(START):
            errors.append("the graph has no entry point: add_edge(START, <node>) or set_entry(<node>)")
        for source, targets in self._edges.items():
            if not known(source):
                errors.append(f"edge source {source!r} is not a node")
            for target in targets:
                if not known(target):
                    errors.append(f"edge target {target!r} (from {source!r}) is not a node")
        for source, conds in self._conditional.items():
            if not known(source) or source == END:
                errors.append(f"conditional edge source {source!r} is not a node")
            for cond in conds:
                for target in cond.targets:
                    if not known(target):
                        errors.append(f"conditional edge target {target!r} (from {source!r}) is not a node")
        for join in self._joins:
            for name in (*join.sources, join.target):
                if name not in nodes:
                    errors.append(f"join {join.key} refers to unknown node {name!r}")
        for spec in nodes.values():
            for target in spec.destinations:
                if not known(target):
                    errors.append(f"node {spec.name!r} declares unknown destination {target!r}")

        # reachability
        reachable: set[str] = set()
        frontier = list(self._edges.get(START, []))
        while frontier:
            current = frontier.pop()
            if current in reachable or current == END or current not in nodes:
                continue
            reachable.add(current)
            frontier.extend(self._edges.get(current, []))
            for cond in self._conditional.get(current, []):
                frontier.extend(cond.targets)
            frontier.extend(nodes[current].destinations)
            for join in self._joins:
                if current in join.sources:
                    frontier.append(join.target)
        # A conditional edge without declared targets can reach any node.
        open_routing = any(not cond.targets for conds in self._conditional.values() for cond in conds)
        if not open_routing:
            for name in nodes:
                if name not in reachable:
                    errors.append(f"node {name!r} is not reachable from START")

        if errors:
            raise GraphError(f"graph {self.name!r} is invalid:\n  - " + "\n  - ".join(errors))

        return CompiledGraph(
            name=self.name,
            version=self.version,
            state_model=self.state_model,
            nodes=dict(nodes),
            edges={source: tuple(targets) for source, targets in self._edges.items()},
            conditional={source: tuple(conds) for source, conds in self._conditional.items()},
            joins=tuple(self._joins),
            budget=self.budget,
            max_supersteps=self.max_supersteps,
            description=self.description,
        )
