from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Graph, GraphError, Handoff, Send, add_parallel, sequential
from honeyguide.core.graph import resolve_next
from honeyguide.core.state import append


class S(BaseModel):
    route: str = "a"
    items: Annotated[list[str], append] = []


async def noop(ctx: Any, state: S) -> None:
    return None


class Job(Handoff):
    item: str


def build() -> Graph[S]:
    g = Graph("g", S)
    for name in ("a", "b", "c", "d"):
        g.add_node(name, noop)
    return g


def test_compile_requires_entry() -> None:
    g = build()
    with pytest.raises(GraphError, match="no entry point"):
        g.compile()


def test_compile_rejects_unknown_targets_and_unreachable_nodes() -> None:
    g = Graph("g", S)
    g.add_node("a", noop)
    g.add_node("orphan", noop)
    g.add_edge(START, "a")
    g.add_edge("a", "missing")
    with pytest.raises(GraphError) as excinfo:
        g.compile()
    message = str(excinfo.value)
    assert "'missing'" in message
    assert "'orphan' is not reachable" in message


def test_a_node_may_be_a_plain_function() -> None:
    g = Graph("g", S)

    def plain_node(ctx: Any, state: S) -> None:
        return None

    async def async_node(ctx: Any, state: S) -> None:
        return None

    g.add_node("a", plain_node)
    g.add_node("b", async_node)
    with pytest.raises(GraphError, match="must be a function, an agent or a graph"):
        g.add_node("c", 42)  # type: ignore[arg-type]
    assert g._nodes["a"].plain is True
    assert g._nodes["b"].plain is False


def test_reserved_and_duplicate_names() -> None:
    g = Graph("g", S)
    g.add_node("a", noop)
    with pytest.raises(GraphError, match="already defined"):
        g.add_node("a", noop)
    with pytest.raises(GraphError, match="reserved"):
        g.add_node(START, noop)
    with pytest.raises(GraphError, match="invalid node name"):
        g.add_node("a/b", noop)


def test_state_must_be_a_model() -> None:
    with pytest.raises(GraphError):
        Graph("g", dict)  # type: ignore[type-var]


def test_static_edges_and_dedup() -> None:
    g = build()
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("a", "c")
    g.add_edge("b", "d")
    g.add_edge("c", "d")
    g.add_edge("d", END)
    compiled = g.compile()
    assert [t.node for t in compiled.initial_tasks()] == ["a"]
    tasks, joins = resolve_next(compiled, [("a", None, None)], S(), {})
    assert [t.node for t in tasks] == ["b", "c"]
    # b and c both lead to d in the same superstep: d runs once
    tasks, joins = resolve_next(compiled, [("b", None, None), ("c", None, None)], S(), joins)
    assert [t.node for t in tasks] == ["d"]
    tasks, joins = resolve_next(compiled, [("d", None, None)], S(), joins)
    assert tasks == []
    assert joins == {}


def test_conditional_edges_with_mapping() -> None:
    g = build()
    g.add_edge(START, "a")
    g.add_conditional_edges("a", lambda s: s.route, {"a": "b", "c": "c", "end": END})
    g.add_edge("b", "d")
    g.add_edge("c", "d")
    compiled = g.compile()
    tasks, _ = resolve_next(compiled, [("a", None, None)], S(route="a"), {})
    assert [t.node for t in tasks] == ["b"]
    tasks, _ = resolve_next(compiled, [("a", None, None)], S(route="end"), {})
    assert tasks == []
    with pytest.raises(GraphError, match="not in its mapping"):
        resolve_next(compiled, [("a", None, None)], S(route="zzz"), {})


def test_join_waits_for_all_sources() -> None:
    g = build()
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("a", "c")
    g.add_edge(["b", "c"], "d")
    compiled = g.compile()
    tasks, joins = resolve_next(compiled, [("b", None, None)], S(), {})
    assert tasks == []
    assert joins == {"b+c->d": ["b"]}
    tasks, joins = resolve_next(compiled, [("c", None, None)], S(), joins)
    assert [t.node for t in tasks] == ["d"]
    assert joins == {}


def test_goto_overrides_edges_and_send_fans_out() -> None:
    g = build()
    g.add_node("worker", noop, accepts=Job)
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_conditional_edges("a", lambda s: None, ["c", "d", "worker"])
    compiled = g.compile()
    sends = (Send("worker", Job(item="x")), Send("worker", Job(item="y")))
    tasks, _ = resolve_next(compiled, [("a", sends, None)], S(), {})
    assert [(t.node, t.handoff.item) for t in tasks] == [("worker", "x"), ("worker", "y")]  # type: ignore[union-attr]
    tasks, _ = resolve_next(compiled, [("a", ("c",), Job(item="z"))], S(), {})
    assert [(t.node, t.handoff) for t in tasks] == [("c", Job(item="z"))]
    tasks, _ = resolve_next(compiled, [("a", (END,), None)], S(), {})
    assert tasks == []
    with pytest.raises(GraphError, match="unknown node"):
        resolve_next(compiled, [("a", ("nowhere",), None)], S(), {})


def test_patterns() -> None:
    g = sequential("pipe", S, [("one", noop), ("two", noop)]).compile()
    assert g.entry == ("one",)
    assert g.edges["one"] == ("two",)
    assert g.edges["two"] == (END,)

    g2 = Graph("fan", S)
    g2.add_node("start", noop)
    g2.add_node("merge", noop)
    g2.add_edge(START, "start")
    add_parallel(g2, "start", [("x", noop), ("y", noop)], join="merge")
    compiled = g2.compile()
    assert compiled.edges["start"] == ("x", "y")
    assert compiled.joins[0].target == "merge"


def test_subgraph_node_and_describe() -> None:
    child = sequential("child", S, [("inner", noop)])
    g = Graph("parent", S, version="7")
    g.add_node("team", child, input=lambda s: {"route": s.route}, output=lambda s: {"items": s.items})
    g.add_edge(START, "team")
    compiled = g.compile()
    assert compiled.nodes["team"].kind == "subgraph"
    description = compiled.describe()
    assert description["version"] == "7"
    assert description["nodes"][0]["kind"] == "subgraph"


def test_code_hash_changes_with_code_and_structure() -> None:
    async def one(ctx: Any, state: S) -> None:
        return None

    async def two(ctx: Any, state: S) -> dict[str, Any]:
        return {"items": ["x"]}

    def make(fn: Any, extra_edge: bool = False) -> str:
        g = Graph("g", S)
        g.add_node("a", fn)
        g.add_node("b", noop)
        g.add_edge(START, "a")
        g.add_edge("a", "b")
        if extra_edge:
            g.add_edge("b", "a")
        return g.compile().code_hash

    assert make(one) == make(one)
    assert make(one) != make(two)
    assert make(one) != make(one, extra_edge=True)


def test_a_join_added_twice_counts_once() -> None:
    g = build()
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("a", "c")
    g.add_edge(["b", "c"], "d")
    g.add_edge(["b", "c"], "d")
    compiled = g.compile()

    tasks, progress = resolve_next(compiled, [("b", None, None), ("c", None, None)], S(), {})

    assert [task.node for task in tasks] == ["d"]
    assert progress == {}  # nothing is left over that would start d early the next time


def test_conditional_edges_from_the_start_are_refused() -> None:
    g = build()
    with pytest.raises(GraphError, match="START cannot have conditional edges"):
        g.add_conditional_edges(START, lambda state: state.route, ["a", "b"])
