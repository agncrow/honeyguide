"""Draws the diagrams of the documentation.

``python scripts/diagrams.py`` writes one SVG file per diagram into
``docs/assets/diagrams``. The pages include those files as inline SVG. Their colours are
the theme's variables, so a diagram follows the page into dark mode, and each colour has
a fallback, so a file also reads well when it is opened on its own.

A diagram is a list of boxes on a grid of pixels and a list of arrows between them.
Change a diagram here and run the script again: ``tests/test_docs.py`` fails when the
files in the repository are not what this script writes.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "docs" / "assets" / "diagrams"
LINE = 17  # the distance between two lines of text in a box
HEAD = 7  # the size of an arrow head

STYLE = """
.hg-svg { max-width: 100%; height: auto; font-family: var(--md-text-font-family, system-ui, sans-serif); }
.hg-box { fill: var(--md-code-bg-color, #f5f5f5); stroke: var(--md-default-fg-color--lighter, #9e9e9e);
  stroke-width: 1.25; }
.hg-box--accent { fill: var(--md-primary-fg-color, #ffc107); fill-opacity: 0.22;
  stroke: var(--md-accent-fg-color, #ff6e40); stroke-width: 2; }
.hg-box--outside { fill: none; stroke: var(--md-default-fg-color--light, #616161); stroke-dasharray: 5 4; }
.hg-box--group { fill: none; stroke: var(--md-default-fg-color--lighter, #9e9e9e); stroke-dasharray: 2 4; }
.hg-title { font-size: 14px; font-weight: 700; fill: var(--md-default-fg-color, #212121); }
.hg-line { font-size: 12px; fill: var(--md-default-fg-color--light, #616161); }
.hg-edge { font-size: 11.5px; fill: var(--md-default-fg-color--light, #616161); paint-order: stroke;
  stroke: var(--md-default-bg-color, #ffffff); stroke-width: 5px; stroke-linejoin: round; }
.hg-arrow { fill: none; stroke: var(--md-default-fg-color--light, #616161); stroke-width: 1.5; }
.hg-arrow--dashed { stroke-dasharray: 5 4; }
.hg-head { fill: var(--md-default-fg-color--light, #616161); }
""".strip()


@dataclass(frozen=True)
class Box:
    """A rectangle with a title and, below it, lines of smaller text."""

    key: str
    x: int
    y: int
    w: int
    h: int
    title: str
    lines: tuple[str, ...] = ()
    kind: str = "plain"  # plain, accent, outside or group

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


@dataclass(frozen=True)
class Arrow:
    """An arrow from the middle of one box's side to the middle of another box's side.

    ``sides`` names the two sides, for example ``"bt"`` to leave at the bottom and arrive
    at the top. Without it, the sides that face each other are used. ``start_shift`` and
    ``end_shift`` move an end along its side, away from the middle.
    """

    start: str
    end: str
    label: str = ""
    both: bool = False
    sides: str = ""
    dashed: bool = False
    start_shift: int = 0
    end_shift: int = 0
    label_dx: int = 0
    label_dy: int = 0


@dataclass(frozen=True)
class Diagram:
    name: str
    title: str
    description: str
    width: int
    height: int
    boxes: tuple[Box, ...]
    arrows: tuple[Arrow, ...] = ()


def _anchor(box: Box, side: str, shift: int) -> tuple[float, float]:
    if side == "t":
        return box.cx + shift, float(box.y)
    if side == "b":
        return box.cx + shift, float(box.y + box.h)
    if side == "l":
        return float(box.x), box.cy + shift
    return float(box.x + box.w), box.cy + shift


def _facing(a: Box, b: Box) -> str:
    if b.y >= a.y + a.h:
        return "bt"
    if a.y >= b.y + b.h:
        return "tb"
    return "rl" if b.x >= a.x else "lr"


def _text(x: float, y: float, text: str, css: str) -> str:
    return f'<text class="{css}" x="{x:g}" y="{y:g}" text-anchor="middle">{html.escape(text)}</text>'


def _box(box: Box) -> list[str]:
    out = [
        f'<rect class="hg-box hg-box--{box.kind}" x="{box.x}" y="{box.y}" width="{box.w}" '
        f'height="{box.h}" rx="8"/>'
    ]
    if box.kind == "group":
        out.append(_text(box.cx, box.y + 19, box.title, "hg-line"))
        return out
    top = box.cy - LINE * len(box.lines) / 2 + 5
    out.append(_text(box.cx, top, box.title, "hg-title"))
    out.extend(_text(box.cx, top + LINE * (n + 1), line, "hg-line") for n, line in enumerate(box.lines))
    return out


def _arrow(arrow: Arrow, boxes: dict[str, Box], name: str) -> list[str]:
    a, b = boxes[arrow.start], boxes[arrow.end]
    sides = arrow.sides or _facing(a, b)
    x1, y1 = _anchor(a, sides[0], arrow.start_shift)
    x2, y2 = _anchor(b, sides[1], arrow.end_shift)
    css = "hg-arrow hg-arrow--dashed" if arrow.dashed else "hg-arrow"
    markers = f' marker-end="url(#hg-{name}-head)"'
    if arrow.both:
        markers += f' marker-start="url(#hg-{name}-tail)"'
    if x1 == x2 or y1 == y2:
        path = f"M{x1:g},{y1:g} L{x2:g},{y2:g}"
    elif sides[0] in "tb":
        mid = (y1 + y2) / 2
        path = f"M{x1:g},{y1:g} L{x1:g},{mid:g} L{x2:g},{mid:g} L{x2:g},{y2:g}"
    else:
        mid = (x1 + x2) / 2
        path = f"M{x1:g},{y1:g} L{mid:g},{y1:g} L{mid:g},{y2:g} L{x2:g},{y2:g}"
    out = [f'<path class="{css}" d="{path}"{markers}/>']
    if arrow.label:
        x = (x1 + x2) / 2 + arrow.label_dx
        y = (y1 + y2) / 2 + 4 + arrow.label_dy
        out.append(_text(x, y, arrow.label, "hg-edge"))
    return out


def render(diagram: Diagram) -> str:
    name = diagram.name
    boxes = {box.key: box for box in diagram.boxes}
    half = HEAD / 2
    parts = [
        f'<svg class="hg-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {diagram.width} '
        f'{diagram.height}" width="{diagram.width}" height="{diagram.height}" role="img" '
        f'aria-labelledby="hg-{name}-title hg-{name}-desc">',
        f'<title id="hg-{name}-title">{html.escape(diagram.title)}</title>',
        f'<desc id="hg-{name}-desc">{html.escape(diagram.description)}</desc>',
        f"<style>{STYLE}</style>",
        "<defs>",
        f'<marker id="hg-{name}-head" viewBox="0 0 {HEAD} {HEAD}" refX="{HEAD}" refY="{half:g}" '
        f'markerWidth="{HEAD}" markerHeight="{HEAD}" orient="auto">'
        f'<path class="hg-head" d="M0,0 L{HEAD},{half:g} L0,{HEAD} z"/></marker>',
        f'<marker id="hg-{name}-tail" viewBox="0 0 {HEAD} {HEAD}" refX="0" refY="{half:g}" '
        f'markerWidth="{HEAD}" markerHeight="{HEAD}" orient="auto">'
        f'<path class="hg-head" d="M{HEAD},0 L0,{half:g} L{HEAD},{HEAD} z"/></marker>',
        "</defs>",
    ]
    for box in diagram.boxes:
        if box.kind == "group":
            parts.extend(_box(box))
    arrows: list[str] = []
    labels: list[str] = []
    for arrow in diagram.arrows:
        drawn = _arrow(arrow, boxes, name)
        arrows.append(drawn[0])
        labels.extend(drawn[1:])
    parts.extend(arrows)
    for box in diagram.boxes:
        if box.kind != "group":
            parts.extend(_box(box))
    parts.extend(labels)
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


CONCEPTS = Diagram(
    name="concepts",
    title="How the concepts fit together",
    description=(
        "Your application starts a run of a workflow. A workflow is a graph of nodes over a "
        "typed state. A node is a function or an agent. Everything a node does goes through "
        "the context as a call: steps, model calls, tool calls, memory, actions, timers and "
        "signals. Every call is written to the journal. The journal gives recovery after a "
        "crash, an audit trail, traces with replay, and evaluation cases."
    ),
    width=720,
    height=560,
    boxes=(
        Box("app", 210, 12, 300, 52, "Your application", ("starts runs, sends signals",), "outside"),
        Box("workflow", 150, 104, 420, 52, "Workflow", ("a graph of nodes over a typed state",)),
        Box("function", 60, 196, 270, 52, "Function node", ("your code",)),
        Box("agent", 390, 196, 270, 52, "Agent node", ("a bounded loop of model and tool calls",)),
        Box(
            "calls",
            60,
            288,
            600,
            72,
            "Calls through the context",
            ("steps · model calls · tool calls · memory", "actions · timers · signals"),
        ),
        Box("journal", 210, 400, 300, 52, "Journal", ("every call of the run, in order",), "accent"),
        Box("recovery", 12, 496, 162, 52, "Recovery", ("after a crash",)),
        Box("audit", 190, 496, 162, 52, "Audit trail", ("who did what, and why",)),
        Box("trace", 368, 496, 162, 52, "Traces", ("and replay",)),
        Box("evals", 546, 496, 162, 52, "Evaluation", ("runs as cases",)),
    ),
    arrows=(
        Arrow("app", "workflow"),
        Arrow("workflow", "function", start_shift=-105),
        Arrow("workflow", "agent", start_shift=105),
        Arrow("function", "calls", end_shift=-165),
        Arrow("agent", "calls", end_shift=165),
        Arrow("calls", "journal"),
        Arrow("journal", "recovery", start_shift=-90),
        Arrow("journal", "audit", start_shift=-30),
        Arrow("journal", "trace", start_shift=30),
        Arrow("journal", "evals", start_shift=90),
    ),
)

ARCHITECTURE = Diagram(
    name="architecture",
    title="Five components around one journal",
    description=(
        "The journal is in the middle. The runtime writes each call to it before the run "
        "moves on, and resumes a run from what is written. Actions record every stage of a "
        "governed write in it. Context records what was retrieved and where it came from. "
        "Routing records which model answered and why. Evals read runs from it as cases and "
        "replay them."
    ),
    width=760,
    height=372,
    boxes=(
        Box(
            "runtime",
            220,
            12,
            320,
            72,
            "Runtime",
            ("writes each call before the run moves on,", "and resumes a run from what is written"),
        ),
        Box(
            "journal",
            250,
            150,
            260,
            86,
            "The journal",
            ("one ordered record per run,", "in Postgres or SQLite"),
            "accent",
        ),
        Box("actions", 12, 104, 200, 72, "Actions", ("record every stage", "of a governed write")),
        Box("context", 12, 210, 200, 72, "Context", ("records what was retrieved", "and where it came from")),
        Box("routing", 548, 104, 200, 72, "Routing", ("records which model", "answered, and why")),
        Box("evals", 548, 210, 200, 72, "Evals", ("read runs as cases", "and replay them")),
        Box(
            "uses",
            160,
            302,
            440,
            58,
            "One record, four uses",
            ("recovery · audit trail · trace · evaluation case",),
            "outside",
        ),
    ),
    arrows=(
        Arrow("runtime", "journal", both=True),
        Arrow("actions", "journal", end_shift=-22),
        Arrow("context", "journal", end_shift=22),
        Arrow("routing", "journal", end_shift=-22),
        Arrow("journal", "evals", start_shift=22),
        Arrow("journal", "uses"),
    ),
)

LIFECYCLE = Diagram(
    name="lifecycle",
    title="The states of a run",
    description=(
        "A run starts as queued. A worker claims it and it is running. A running run that "
        "has to wait for a timer, a signal or an approval becomes waiting and holds no "
        "worker, and it runs again when the wait is over. A worker that shuts down gives its "
        "runs back to the queue. A run ends as completed, stopped, escalated, failed or "
        "cancelled."
    ),
    width=800,
    height=352,
    boxes=(
        Box("start", 12, 22, 150, 52, "Your application", ("starts a run",), "outside"),
        Box("queued", 12, 150, 150, 52, "queued", ("ready for a worker",)),
        Box("running", 300, 150, 170, 52, "running", ("leased by a worker",), "accent"),
        Box("waiting", 300, 284, 170, 52, "waiting", ("no worker is held",)),
        Box("completed", 608, 12, 180, 48, "completed", ("the graph reached its end",)),
        Box("stopped", 608, 82, 180, 48, "stopped", ("ended early: a budget, Stop",)),
        Box("escalated", 608, 152, 180, 48, "escalated", ("handed to a person",)),
        Box("failed", 608, 222, 180, 48, "failed", ("a node raised an error",)),
        Box("cancelled", 608, 292, 180, 48, "cancelled", ("a caller cancelled it",)),
    ),
    arrows=(
        Arrow("start", "queued"),
        Arrow("queued", "running", "a worker claims it", start_shift=-12, end_shift=-12, label_dy=-12),
        Arrow("running", "queued", "the worker shuts down", start_shift=12, end_shift=12, label_dy=12),
        Arrow("running", "waiting", "timer, signal, approval", start_shift=-40, end_shift=-40, label_dx=-74),
        Arrow("waiting", "running", "due, or signalled", start_shift=40, end_shift=40, label_dx=56),
        Arrow("running", "completed", sides="rl", start_shift=-16),
        Arrow("running", "stopped", sides="rl", start_shift=-8),
        Arrow("running", "escalated", sides="rl"),
        Arrow("running", "failed", sides="rl", start_shift=8),
        Arrow("running", "cancelled", sides="rl", start_shift=16),
    ),
)

DEPLOYMENT = Diagram(
    name="deployment",
    title="The processes of a deployment",
    description=(
        "Your application and the operators' command line talk to one Postgres database. "
        "Any number of workers claim runs from that database and write the journal to it. "
        "The workers call the systems of record through connectors and the model providers "
        "through the router. Optionally the workers send their model calls to one gateway "
        "service, which then calls the providers. There is no Honeyguide server between the "
        "processes: they meet in the database."
    ),
    width=800,
    height=300,
    boxes=(
        Box("app", 12, 40, 172, 68, "Your application", ("starts runs, sends", "signals, approves")),
        Box("ops", 12, 192, 172, 68, "Operators", ("the honeyguide", "command line")),
        Box(
            "db",
            232,
            96,
            150,
            108,
            "Postgres",
            ("runs · journal", "ledger · memory", "spend · scores"),
            "accent",
        ),
        Box("workers", 430, 96, 156, 108, "Workers", ("honeyguide worker,", "as many as", "the load needs")),
        Box("sor", 634, 12, 154, 68, "Systems of record", ("through connectors",), "outside"),
        Box("gateway", 634, 116, 154, 68, "Gateway service", ("optional: one", "router for all workers")),
        Box("models", 634, 220, 154, 68, "Model providers", ("through the router",), "outside"),
    ),
    arrows=(
        Arrow("app", "db", both=True, end_shift=-28),
        Arrow("ops", "db", both=True, end_shift=28),
        Arrow("db", "workers", both=True),
        Arrow("workers", "sor", sides="rl", start_shift=-36),
        Arrow("workers", "gateway", dashed=True),
        Arrow("workers", "models", sides="rl", start_shift=36),
        Arrow("gateway", "models", dashed=True),
    ),
)

DIAGRAMS = (CONCEPTS, ARCHITECTURE, LIFECYCLE, DEPLOYMENT)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for diagram in DIAGRAMS:
        (OUT / f"{diagram.name}.svg").write_text(render(diagram), encoding="utf-8")
        print(f"wrote docs/assets/diagrams/{diagram.name}.svg")


if __name__ == "__main__":
    main()
