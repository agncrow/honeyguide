"""Pages to look at: a run, two runs side by side, and the result of a suite.

Each function returns one HTML document as text. The document stands alone: its styles
are inside it, it loads nothing and it runs no script, so it can be attached to a CI
job, mailed or opened from disk.

* :func:`render_trace`: every call of a run in order, grouped by node visit, with its
  input and result, and a time axis when the run took measurable time.
* :func:`render_diff`: the calls of two runs side by side, with the first call at which
  they differ marked.
* :func:`render_report`: the pass rate of every case with its confidence interval, set
  against a baseline when there is one, and every failed check with its reason.

For a terminal, :func:`trace_summary` lists the calls of a run as a table and
:func:`diff_summary` says in a sentence where two runs first differ.

A trace holds text that other people wrote: what a model answered, what a tool
returned, what a stranger typed into a form. All of it is escaped, and the page forbids
scripts and outside resources with a content security policy, so nothing in a trace can
act when the page is opened. The same input gives the same page, byte for byte.
"""

from __future__ import annotations

import difflib
import html
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from honeyguide.core.canonical import canonical_json, to_jsonable
from honeyguide.core.journal import EventType
from honeyguide.core.trace import CallView, Trace, VisitView, visit_sort_key

from .baseline import CaseComparison, Comparison, GateResult
from .runner import AttemptResult, CaseResult, SuiteResult

__all__ = ["diff_summary", "render_diff", "render_report", "render_trace", "trace_summary"]

_MAX_CHARS = 20_000

# Colors are the roles of one palette, in a light and a dark set. Marks use one hue, and
# the status colors are reserved for states and always come with an icon and a word.
_LIGHT = {
    "plane": "#f9f9f9",
    "surface": "#ffffff",
    "ink": "#191919",
    "ink-2": "#666666",
    "grid": "#e7e7e7",
    "axis": "#c2c2c2",
    "border": "rgba(11,11,11,0.10)",
    "mark": "#257de0",
    "mark-track": "#cce3fd",
    "bad-track": "#f8d8d8",
    "muted": "#c2c2c2",
    "good": "#0aac23",
    "warning": "#fbb315",
    "serious": "#f18a59",
    "critical": "#dc3c3d",
    "changed": "#fdf1d0",
    "shadow": "rgba(0,0,0,0.12)",
}
_DARK = {
    "plane": "#0b0b0b",
    "surface": "#191919",
    "ink": "#efefef",
    "ink-2": "#9c9c9c",
    "grid": "#303030",
    "axis": "#474747",
    "border": "rgba(255,255,255,0.10)",
    "mark": "#338ced",
    "mark-track": "#0f4a96",
    "bad-track": "#542424",
    "muted": "#474747",
    "good": "#0aac23",
    "warning": "#fbb315",
    "serious": "#f18a59",
    "critical": "#dc3c3d",
    "changed": "#4a3b0d",
    "shadow": "rgba(0,0,0,0.5)",
}


def _vars(colors: dict[str, str]) -> str:
    return "".join(f"--{name}:{value};" for name, value in colors.items())


_CSS = (
    f".viz-root{{color-scheme:light;{_vars(_LIGHT)}}}"
    f"@media (prefers-color-scheme:dark){{:root:where(:not([data-theme=light])) .viz-root{{color-scheme:dark;{_vars(_DARK)}}}}}"
    f":root[data-theme=dark] .viz-root{{color-scheme:dark;{_vars(_DARK)}}}"
    """
*{box-sizing:border-box}
html{background:var(--plane)}
body{margin:0;padding:24px;background:var(--plane);color:var(--ink);
  font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto}
h1{font-size:22px;font-weight:650;margin:0 0 4px}
h2{font-size:15px;font-weight:650;margin:0 0 12px}
p{margin:0 0 8px}
.sub,.note{color:var(--ink-2)}
.note{font-size:12.5px;margin-top:10px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:18px 20px;margin:16px 0}
code,pre,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
pre{margin:6px 0 0;padding:10px 12px;background:var(--plane);border:1px solid var(--border);border-radius:6px;
  white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px;overflow:auto}
.status{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.status svg{width:14px;height:14px;flex:none}
.i-good{fill:var(--good)}.i-warning{fill:var(--warning)}.i-serious{fill:var(--serious)}
.i-critical{fill:var(--critical)}.i-muted,.i-equal,.i-differs,.i-plus{fill:var(--ink-2)}
.i-cut{fill:var(--surface)}
.tiles{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px 18px;min-width:132px}
.tile .label{color:var(--ink-2);font-size:12.5px}
.tile .value{font-size:22px;font-weight:600;line-height:1.25}
.tile .more{color:var(--ink-2);font-size:12.5px}
.tile.hero .value{font-size:52px;line-height:1.05}
table{border-collapse:collapse;width:100%}
th{text-align:left;font-weight:500;color:var(--ink-2);font-size:12.5px;padding:6px 10px 6px 0;
  border-bottom:1px solid var(--axis);vertical-align:bottom}
td{padding:8px 10px 8px 0;border-bottom:1px solid var(--grid);vertical-align:top}
tr:last-child>td{border-bottom:0}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
th.num{text-align:right}
.name{font-weight:550;overflow-wrap:anywhere}
.desc{color:var(--ink-2);font-size:12.5px}
.mark{position:relative;display:block;outline:none;padding:4px 0;min-width:140px}
.meter{position:relative;display:block;height:8px;border-radius:4px;background:var(--mark-track)}
.meter .fill{position:absolute;left:0;top:0;bottom:0;border-radius:4px;background:var(--mark)}
.meter.bad{background:var(--bad-track)}
.meter.bad .fill{background:var(--critical)}
.meter .ref{position:absolute;top:-4px;bottom:-4px;width:0;border-left:1.5px dashed var(--ink-2)}
.interval{position:relative;display:block;height:7px;margin-top:3px}
.interval i{position:absolute;top:3px;height:1px;background:var(--ink-2)}
.interval i::before,.interval i::after{content:"";position:absolute;top:-3px;height:7px;width:1px;background:var(--ink-2)}
.interval i::before{left:0}.interval i::after{right:0}
.mark:hover .meter,.mark:focus-visible .meter,.mark:hover .bar,.mark:focus-visible .bar{
  outline:2px solid var(--ink-2);outline-offset:2px}
.tip{display:none;position:absolute;z-index:3;left:0;top:calc(100% + 4px);min-width:230px;max-width:340px;
  padding:8px 10px;background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:6px;
  box-shadow:0 4px 16px var(--shadow);font-size:12.5px;white-space:normal}
.tip b{display:block;font-size:14px}
.tip span{display:block;color:var(--ink-2)}
.mark:hover .tip,.mark:focus-visible .tip{display:block}
.cases td:first-child{min-width:11em}
.rank{table-layout:fixed}
.rank th:first-child{width:38%}.rank th:last-child{width:7em}
.rank .mark{padding:0}
.rank .lane{position:relative;display:block;height:16px;border-left:1px solid var(--axis)}
.rank .bar{position:absolute;left:0;top:2px;height:12px;min-width:3px;border-radius:0 4px 4px 0;background:var(--mark)}
details{border-bottom:1px solid var(--grid)}
details:last-child{border-bottom:0}
summary{cursor:pointer;padding:8px 0;list-style:none;outline-offset:2px}
summary::-webkit-details-marker{display:none}
summary::before{content:"\\25B8";display:inline-block;width:1.2em;color:var(--ink-2)}
details[open]>summary::before{content:"\\25BE"}
.body{padding:2px 0 14px 1.2em}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:2px 14px;margin:4px 0}
.kv dt{color:var(--ink-2)}.kv dd{margin:0;overflow-wrap:anywhere}
.tag{display:inline-block;border:1px solid var(--axis);border-radius:4px;padding:0 5px;font-size:12px;
  color:var(--ink-2);margin-right:6px;white-space:nowrap}
.visit{margin:14px 0 2px;padding-top:10px;border-top:1px solid var(--axis);display:flex;flex-wrap:wrap;
  gap:4px 12px;align-items:baseline}
.visit:first-of-type{border-top:0;padding-top:0;margin-top:0}
.visit .name{font-size:14px}
.call>summary{display:grid;grid-template-columns:1.2em 2.6em minmax(0,3fr) 8.5em 7em minmax(120px,2.2fr);
  gap:0 10px;align-items:center}
.call>summary::before{width:auto}
.call.plain>summary{grid-template-columns:1.2em 2.6em minmax(0,3fr) 8.5em 7em}
.what{overflow-wrap:anywhere;min-width:0}
.what .extra{display:block;color:var(--ink-2);font-size:12.5px}
.track{position:relative;display:block;height:16px;border-left:1px solid var(--axis);
  background:linear-gradient(to right,transparent calc(25% - 1px),var(--grid) calc(25% - 1px),var(--grid) 25%,
  transparent 25%,transparent calc(50% - 1px),var(--grid) calc(50% - 1px),var(--grid) 50%,transparent 50%,
  transparent calc(75% - 1px),var(--grid) calc(75% - 1px),var(--grid) 75%,transparent 75%)}
.track .bar{position:absolute;top:3px;height:10px;min-width:3px;border-radius:4px;background:var(--mark)}
.track .bar.failed{background:var(--critical)}
.track .bar.open{background:var(--muted)}
.axis{display:grid;grid-template-columns:1.2em 2.6em minmax(0,3fr) 8.5em 7em minmax(120px,2.2fr);gap:0 10px;
  color:var(--ink-2);margin-top:8px}
.axis .ticks{grid-column:6;display:flex;justify-content:space-between;font-size:12px;
  font-variant-numeric:tabular-nums}
.visitend>summary{padding:4px 0 8px}
.journal{table-layout:fixed;min-width:640px}
.journal th:nth-child(1){width:3.2em}.journal th:nth-child(2){width:6.5em}.journal th:nth-child(3){width:12.5em}
.journal th:nth-child(4){width:9em}
.journal td{overflow-wrap:anywhere}
.journal details{border:0}
.journal summary{padding:0;display:grid;grid-template-columns:1.2em minmax(0,1fr)}
.journal summary::before{width:auto}
.stages{display:flex;flex-wrap:wrap;gap:4px 0;margin:4px 0;padding:0;list-style:none}
.stages li::after{content:"\\2192";margin:0 6px;color:var(--ink-2)}
.stages li:last-child::after{content:""}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.pair>div{min-width:0}
.side{color:var(--ink-2);font-size:12.5px}
.chg{background:var(--changed);display:inline-block;width:100%}
.pairrow>summary,.pairhead{display:grid;grid-template-columns:1.2em 2.6em minmax(0,1fr) minmax(0,1fr) 16em;
  gap:0 10px;align-items:start}
.pairrow>summary::before{width:auto}
.pairhead{color:var(--ink-2);font-size:12.5px;padding:0 0 6px;border-bottom:1px solid var(--axis)}
.pairrow.first{border-top:2px solid var(--ink);border-bottom:2px solid var(--ink)}
.gone{color:var(--ink-2)}
.state{table-layout:fixed}
.state th:first-child{width:18%}
.state td{overflow-wrap:anywhere;white-space:pre-wrap}
.reasons{margin:6px 0 0;padding-left:1.2em}
.attempts td,.attempts th{font-size:13px}
ul.checks{margin:0;padding-left:1.1em}
footer{color:var(--ink-2);font-size:12px;margin:18px 0 0}
@media (max-width:760px){
  body{padding:12px}
  .call>summary,.call.plain>summary{grid-template-columns:1.2em 2.6em minmax(0,1fr) auto}
  .call>summary .when{display:none}
  .call>summary .track{grid-column:3 / -1;margin-top:4px}
  .axis{display:none}
  .pair{grid-template-columns:1fr}
  .pairrow>summary,.pairhead{grid-template-columns:1.2em 2.6em minmax(0,1fr) minmax(0,1fr)}
  .pairrow>summary>span:last-child{grid-column:3 / -1}
  .pairhead>span:last-child{display:none}
  .wide{overflow-x:auto}
  .wide>table.cases{min-width:860px}
  .rank th:first-child{width:48%}
}
@media print{body{background:#fff}.card,.tile{break-inside:avoid}pre{max-height:none}}
"""
)

_ICONS = {
    "good": '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M6.9 11.3 3.9 8.3l1.1-1.1 1.9 1.9 4.1-4.1 1.1 1.1z"/>',
    "critical": (
        '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M5.2 4.1 8 6.9l2.8-2.8 1.1 1.1L9.1 8l2.8 2.8-1.1 '
        '1.1L8 9.1l-2.8 2.8-1.1-1.1L6.9 8 4.1 5.2z"/>'
    ),
    "warning": '<path d="M8 1 15.5 14.5H.5z"/><path class="i-cut" d="M7.2 5.5h1.6v4.6H7.2zM7.2 11.2h1.6v1.6H7.2z"/>',
    "serious": '<path d="M8 1 15.5 14.5H.5z"/><path class="i-cut" d="M7.2 5.5h1.6v4.6H7.2zM7.2 11.2h1.6v1.6H7.2z"/>',
    "muted": '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M7.2 3.8h1.5v4l2.7 1.6-.8 1.3-3.4-2z"/>',
    "equal": '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M4.5 5.6h7v1.6h-7zM4.5 8.8h7v1.6h-7z"/>',
    "differs": (
        '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M4.5 5.6h7v1.6h-7zM4.5 8.8h7v1.6h-7z"/>'
        '<path class="i-cut" d="M9.6 3.6 11 4.2 6.4 12.4 5 11.8z"/>'
    ),
    "plus": '<circle cx="8" cy="8" r="7"/><path class="i-cut" d="M7.2 4.5h1.6v2.7h2.7v1.6H8.8v2.7H7.2V8.8H4.5V7.2h2.7z"/>',
}


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _status(kind: str, label: str) -> str:
    """An icon and a word. The color never carries the state alone."""
    return (
        f'<span class="status"><svg class="i-{kind}" viewBox="0 0 16 16" aria-hidden="true">{_ICONS[kind]}</svg>'
        f"{_esc(label)}</span>"
    )


def _page(title: str, body: str) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">\n"
        '<meta name="referrer" content="no-referrer">\n'
        f"<title>{_esc(title)}</title>\n<style>{_CSS}</style>\n</head>\n"
        f'<body class="viz-root">\n<main>\n{body}\n<footer>Honeyguide</footer>\n</main>\n</body>\n</html>\n'
    )


# -- formatting -----------------------------------------------------------------------------------


def _when(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _duration(ms: float | None) -> str:
    if ms is None:
        return ""
    if ms < 1000:
        return f"{ms:.0f} ms"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.2f} s".replace(".00 s", " s")
    minutes, rest = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {rest} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _usd(amount: float) -> str:
    if amount <= 0:
        return "$0"
    if amount < 0.01:
        return f"${amount:.4f}"
    if amount < 100:
        return f"${amount:.2f}"
    return f"${amount:,.0f}"


def _count(number: float) -> str:
    return f"{int(number):,}"


def _percent(share: float) -> str:
    return f"{share * 100:.0f}%"


def _plural(number: int, word: str) -> str:
    """``1 case`` and ``3 cases``. For ``other field`` the verb follows: ``is`` or ``are``."""
    if word == "other field":
        return f"{number} other field is" if number == 1 else f"{number} other fields are"
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


def _p(value: float) -> str:
    return "p < 0.001" if value < 0.001 else f"p = {value:.3f}"


def _width(share: float) -> str:
    """A share as a CSS length. The text is built here from a number, never from data."""
    return f"{min(100.0, max(0.0, share * 100)):.2f}%"


def _json(value: Any, max_chars: int) -> str:
    try:
        text = json.dumps(to_jsonable(value), indent=2, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) > max_chars:
        text = f"{text[:max_chars]}\n… (cut, {len(text):,} characters in all)"
    return text


def _pre(value: Any, max_chars: int) -> str:
    return f"<pre>{_esc(_json(value, max_chars))}</pre>"


def _tile(label: str, value: str, more: str = "", *, hero: bool = False) -> str:
    extra = f'<div class="more">{_esc(more)}</div>' if more else ""
    return (
        f'<div class="tile{" hero" if hero else ""}"><div class="label">{_esc(label)}</div>'
        f'<div class="value">{_esc(value)}</div>{extra}</div>'
    )


def _error_text(error: dict[str, Any] | None) -> str:
    if not error:
        return ""
    kind = str(error.get("type") or error.get("error_type") or "error")
    message = str(error.get("message") or "")
    return f"{kind}: {message}" if message else kind


# -- one run ----------------------------------------------------------------------------------------

_RUN_STATUS = {
    "completed": "good",
    "failed": "critical",
    "stopped": "warning",
    "escalated": "warning",
    "cancelled": "warning",
}
_CALL_STATUS = {
    "completed": ("good", "completed"),
    "failed": ("critical", "failed"),
    "in_flight": ("muted", "open"),
}


def _run_status(trace: Trace) -> str:
    status = trace.run.status.value
    return _status(_RUN_STATUS.get(status, "muted"), status)


def _call_extra(call: CallView) -> str:
    """One line under a call's name: what a reader wants without opening it."""
    output = call.output if isinstance(call.output, dict) else {}
    if call.kind == "model" and call.status == "completed":
        usage = output.get("usage") or {}
        tokens = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
        parts = [str(output.get("model") or ""), f"{_count(tokens)} tokens"]
        cost = float(output.get("cost_usd") or 0.0)
        if cost:
            parts.append(_usd(cost))
        asked = [str(item.get("name")) for item in output.get("tool_calls") or [] if isinstance(item, dict)]
        if asked:
            parts.append("asks for " + ", ".join(asked))
        return " · ".join(part for part in parts if part)
    if call.kind == "action" and call.status == "completed":
        reasons = "; ".join(str(reason) for reason in output.get("reasons") or [])
        status = str(output.get("status") or "")
        return f"{status}: {reasons}" if reasons else status
    if call.status == "failed":
        return _error_text(call.error)
    return ""


def _stages(trace: Trace) -> dict[tuple[str, int], list[tuple[str, str]]]:
    found: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for event in trace.events_of(EventType.ACTION_STAGE):
        if event.visit is None or "call" not in event.payload:
            continue
        key = (event.visit, int(event.payload["call"]))
        stage = str(event.payload.get("stage") or "")
        state = str(event.payload.get("state") or "")
        found.setdefault(key, []).append((stage, state))
    return found


def _call_body(call: CallView, stages: Sequence[tuple[str, str]], max_chars: int) -> str:
    parts = ['<dl class="kv">']
    parts.append(f'<dt>call</dt><dd class="mono">{_esc(call.key)}</dd>')
    noted = call.meta.get("attempts")
    tries = max(call.attempts, noted if isinstance(noted, int) else 0)
    if tries > 1:
        parts.append(f"<dt>tries</dt><dd>{tries}</dd>")
    if call.meta.get("replayed"):
        source = (
            "an override given for the replay" if call.meta.get("source") == "override" else "the recording"
        )
        parts.append(f"<dt>replayed</dt><dd>answered from {source}, not run again</dd>")
    for key in sorted(set(call.meta) - {"attempts", "replayed", "source"}):
        value = call.meta[key]
        text = value if isinstance(value, str) else _json(value, 2000)
        label = key.replace("_", " ")
        parts.append(f'<dt>{_esc(label)}</dt><dd class="mono">{_esc(text)}</dd>')
    parts.append("</dl>")
    if stages:
        steps = "".join(
            f"<li>{_esc(stage)}{f' ({_esc(state)})' if state and state != stage else ''}</li>"
            for stage, state in stages
        )
        parts.append(f'<div class="side">ledger</div><ol class="stages">{steps}</ol>')
    parts.append(f'<div class="side">input</div>{_pre(call.input, max_chars)}')
    if call.status == "failed":
        parts.append(f'<div class="side">error</div>{_pre(call.error, max_chars)}')
    elif call.status == "completed":
        parts.append(f'<div class="side">result</div>{_pre(call.output, max_chars)}')
    else:
        parts.append('<p class="note">The call was still open when the trace was taken.</p>')
    return "".join(parts)


def _visit_result(view: VisitView, max_chars: int) -> str:
    """What a node visit was given and what it gave back, closed until it is opened."""
    parts: list[str] = []
    if view.handoff:
        parts.append(f'<div class="side">handed over to the node</div>{_pre(view.handoff, max_chars)}')
    if view.status == "completed":
        if view.update:
            parts.append(f'<div class="side">state update</div>{_pre(view.update, max_chars)}')
        else:
            parts.append('<p class="sub">The node changed nothing in the state.</p>')
        if view.goto:
            parts.append(f'<div class="side">sends the run to</div>{_pre(view.goto, max_chars)}')
        if view.terminal:
            parts.append(f'<div class="side">ends the run with</div>{_pre(view.terminal, max_chars)}')
        if view.taint:
            parts.append(f'<div class="side">provenance of the values</div>{_pre(view.taint, max_chars)}')
    elif view.status == "failed" and view.error:
        parts.append(f'<div class="side">error</div>{_pre(view.error, max_chars)}')
    if not parts:
        return ""
    fields = ", ".join(sorted(view.update))
    label = f"state update: {fields}" if fields else "what the node gave back"
    return (
        f'<details class="visitend"><summary><span class="sub">{_esc(label)}</span></summary>'
        f'<div class="body">{"".join(parts)}</div></details>'
    )


def _timeline(trace: Trace, max_chars: int) -> str:
    calls = trace.ordered_calls()
    visits: dict[str, VisitView] = {view.visit: view for view in trace.visits()}
    if not calls and not visits:
        return '<p class="sub">The run made no calls.</p>'
    stamps = [event.ts for event in trace.events]
    start, end = min(stamps), max(stamps)
    span = end - start
    timed = span > 0 and bool(calls)
    stages = _stages(trace)
    order = sorted({call.visit for call in calls} | set(visits), key=visit_sort_key)
    by_visit: dict[str, list[CallView]] = {}
    for call in calls:
        by_visit.setdefault(call.visit, []).append(call)

    out: list[str] = []
    number = 0
    for visit in order:
        view = visits.get(visit)
        node = view.node if view is not None else visit
        head = [f'<span class="name">{_esc(node)}</span>', f'<span class="sub mono">{_esc(visit)}</span>']
        if view is not None:
            kind, label = _CALL_STATUS[view.status]
            head.append(_status(kind, label))
            if view.error:
                head.append(f'<span class="sub">{_esc(_error_text(view.error))}</span>')
        out.append(f'<div class="visit">{"".join(head)}</div>')
        if not by_visit.get(visit):
            out.append('<p class="sub">No calls.</p>')
        for call in by_visit.get(visit, []):
            number += 1
            kind, label = _CALL_STATUS[call.status]
            offset = (call.started_ts - start) * 1000
            took = call.duration_ms
            when = f"+{_duration(offset)}" if timed else ""
            if timed:
                upto = call.ended_ts if call.ended_ts is not None else end
                left = (call.started_ts - start) / span
                width = max(0.0, (upto - call.started_ts) / span)
                css = {"failed": " failed", "in_flight": " open"}.get(call.status, "")
                took_text = _duration(took) if took is not None else "still open"
                bar = (
                    f'<span class="mark track" tabindex="0" role="img" aria-label="{_esc(call.label)}: starts '
                    f'{_esc(when)}, {_esc(took_text)}">'
                    f'<span class="bar{css}" style="left:{_width(left)};width:{_width(width)}"></span>'
                    f'<span class="tip"><b>{_esc(took_text)}</b><span>{_esc(call.kind)} {_esc(call.name)}</span>'
                    f"<span>starts {_esc(when)} · {_esc(label)}</span></span></span>"
                )
            else:
                bar = ""
            extra = _call_extra(call)
            ledger = stages.get((call.visit, call.call), ())
            if not extra and call.status == "in_flight" and ledger:
                extra = ledger[-1][1].replace("_", " ")
            extra_html = f'<span class="extra">{_esc(extra)}</span>' if extra else ""
            replayed = '<span class="tag">replayed</span>' if call.meta.get("replayed") else ""
            time_cell = _duration(took) if took is not None and timed else ""
            out.append(
                f'<details class="call{"" if timed else " plain"}"><summary>'
                f'<span class="num">{number}</span>'
                f'<span class="what"><span class="tag">{_esc(call.kind)}</span>{replayed}{_esc(call.name)}'
                f"{extra_html}</span>"
                f"<span>{_status(kind, label)}</span>"
                f'<span class="num when">{_esc(time_cell)}</span>'
                f"{bar}</summary>"
                f'<div class="body">{_call_body(call, ledger, max_chars)}</div>'
                "</details>"
            )
        if view is not None:
            out.append(_visit_result(view, max_chars))
    if timed:
        ticks = "".join(
            f"<span>{_esc(_duration(span * 1000 * share))}</span>" for share in (0, 0.25, 0.5, 0.75, 1)
        )
        out.append(f'<div class="axis" aria-hidden="true"><span class="ticks">{ticks}</span></div>')
        out.append(
            '<p class="note">Each bar runs from the start of a call to its end, on the time axis of the run. '
            "A gray bar is a call that was still open.</p>"
        )
    elif calls:
        out.append(
            '<p class="note">Every event of this run carries the same time, as on a test clock, '
            "so no time axis is drawn.</p>"
        )
    return "".join(out)


_SHOWN_WITH_CALL = "(shown with the call, under Calls)"


def _journal(trace: Trace, max_chars: int) -> str:
    if not trace.events:
        return ""
    start = trace.events[0].ts
    rows = []
    for event in trace.events:
        payload = dict(event.payload)
        if event.type.startswith("call."):
            # A call's input and result are on the page once already.
            for key in ("input", "output"):
                if payload.get(key) is not None:
                    payload[key] = _SHOWN_WITH_CALL
        line = canonical_json(payload)
        if len(line) > 110:
            line = line[:110] + "…"
        rows.append(
            f'<tr><td class="num">{event.seq}</td><td class="num">+{_esc(_duration((event.ts - start) * 1000))}</td>'
            f'<td>{_esc(event.type)}</td><td class="mono">{_esc(event.visit or "")}</td>'
            f'<td><details><summary class="mono">{_esc(line)}</summary>{_pre(payload, max_chars)}</details></td></tr>'
        )
    return (
        f"<details><summary>All {len(trace.events)} journal events</summary>"
        '<div class="body wide"><table class="journal"><thead><tr><th class="num">#</th><th class="num">time</th>'
        f"<th>event</th><th>visit</th><th>payload</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "</details>"
    )


def _run_tiles(trace: Trace) -> str:
    usage = trace.usage()
    calls = trace.calls()
    failed = sum(1 for call in calls if call.status == "failed")
    tiles = [
        _tile("Calls", _count(len(calls)), f"{failed} failed" if failed else ""),
        _tile("Model calls", _count(usage.model_calls)),
        _tile("Tool calls", _count(usage.tool_calls)),
        _tile("Tokens", _count(usage.tokens)),
        _tile("Cost", _usd(usage.cost_usd)),
        _tile("Time", _duration(usage.seconds * 1000)),
    ]
    return f'<div class="tiles">{"".join(tiles)}</div>'


def _run_line(trace: Trace) -> str:
    run = trace.run
    parts = [
        f"{run.workflow} {run.workflow_version}".strip(),
        f"tenant {run.tenant_id}",
        f"{run.principal.kind} {run.principal.id}",
        f"mode {run.mode}",
    ]
    started = _when(run.started_at or run.created_at)
    if started:
        parts.append(started)
    return " · ".join(parts)


def render_trace(trace: Trace, *, title: str | None = None, max_chars: int = _MAX_CHARS) -> str:
    """One run as a page: its calls in order, each with its input and its result.

    Calls are grouped by node visit and listed in the order that does not depend on
    timing, the same order two runs are compared in. Opening a call shows what went in
    and what came back, and for a write the stages it went through in the ledger. When
    the run took measurable time, every call has a bar on a common time axis.

    * ``title``: the heading. The run's id by default.
    * ``max_chars``: longer inputs and results are cut at this length.

    The page shows what the trace holds. Mask what must not be shared first:
    ``trace.redacted()``.
    """
    run = trace.run
    heading = title or f"Run {run.run_id}"
    body = [
        f'<header><h1>{_esc(heading)}</h1><p class="sub">{_esc(_run_line(trace))}</p>'
        f"<p>{_run_status(trace)}</p></header>",
        _run_tiles(trace),
    ]
    if run.error:
        body.append(f'<section class="card"><h2>Error</h2>{_pre(run.error, max_chars)}</section>')
    if run.waiting_on:
        waits = ", ".join(str(item) for item in run.waiting_on)
        body.append(f'<section class="card"><h2>Waiting on</h2><p>{_esc(waits)}</p></section>')
    body.append(f'<section class="card"><h2>Calls</h2>{_timeline(trace, max_chars)}</section>')
    result = (
        f'<div><div class="side">result</div>{_pre(run.result, max_chars)}</div>'
        if run.result is not None
        else ""
    )
    body.append(
        '<section class="card"><h2>Input and final state</h2><div class="pair">'
        f'<div><div class="side">input</div>{_pre(run.input, max_chars)}</div>'
        f'<div><div class="side">final state</div>{_pre(run.state, max_chars)}</div>{result}</div></section>'
    )
    journal = _journal(trace, max_chars)
    if journal:
        body.append(f'<section class="card"><h2>Journal</h2>{journal}</section>')
    return _page(heading, "\n".join(body))


def _printable(text: str) -> str:
    """Text that is safe to print on a terminal: control characters become blanks."""
    return "".join(" " if ord(char) < 32 or 127 <= ord(char) < 160 else char for char in text)


def trace_summary(trace: Trace) -> str:
    """One run as a table for a terminal: every call in order, one line each.

    The calls are listed in the order :func:`render_trace` lists them, with the same
    words. Control characters in names and messages are replaced, so that text from a
    run cannot steer the terminal.
    """
    run = trace.run
    usage = trace.usage()
    calls = trace.ordered_calls()
    lines = [
        f"run {run.run_id}: {run.workflow} {run.workflow_version}, {run.status.value}",
        ", ".join(
            [
                _plural(len(calls), "call"),
                _plural(usage.model_calls, "model call"),
                _plural(usage.tool_calls, "tool call"),
                f"{_count(usage.tokens)} tokens",
                _usd(usage.cost_usd),
                _duration(usage.seconds * 1000),
            ]
        ),
    ]
    if run.waiting_on:
        lines.append("waiting on " + ", ".join(str(item) for item in run.waiting_on))
    if run.error:
        lines.append("error: " + _error_text(run.error))
    if not calls:
        lines.append("The run made no calls.")
        return "\n".join(_printable(line) for line in lines)
    stages = _stages(trace)
    rows = [("#", "node", "call", "status", "time", "")]
    for number, call in enumerate(calls, start=1):
        extra = _call_extra(call)
        ledger = stages.get((call.visit, call.call), ())
        if not extra and call.status == "in_flight" and ledger:
            extra = ledger[-1][1].replace("_", " ")
        if call.meta.get("replayed"):
            extra = f"replayed · {extra}" if extra else "replayed"
        took = call.duration_ms
        rows.append(
            (
                str(number),
                call.node,
                f"{call.kind} {call.name}",
                _CALL_STATUS[call.status][1],
                _duration(took) if took is not None else "",
                extra,
            )
        )
    widths = [max(len(_printable(row[column])) for row in rows) for column in range(5)]
    lines.append("")
    for row in rows:
        cells = [_printable(cell) for cell in row]
        lines.append(
            "  ".join(
                [
                    cells[0].rjust(widths[0]),
                    cells[1].ljust(widths[1]),
                    cells[2].ljust(widths[2]),
                    cells[3].ljust(widths[3]),
                    cells[4].rjust(widths[4]),
                    cells[5],
                ]
            ).rstrip()
        )
    return "\n".join(_printable(line) for line in lines)


# -- two runs ---------------------------------------------------------------------------------------

_DIFFERENCE = {
    "same": "same",
    "input": "different input",
    "output": "different result",
    "status": "ended differently",
    "call": "different call",
}


def _same_call(left: CallView, right: CallView) -> bool:
    return (left.node, left.kind, left.name) == (right.node, right.kind, right.name)


def _difference(left: CallView | None, right: CallView | None) -> str:
    """How two calls differ, by the rules of :meth:`Trace.first_divergence`."""
    if left is None:
        return "only_right"
    if right is None:
        return "only_left"
    if not _same_call(left, right):
        return "call"
    if left.input_hash != right.input_hash:
        return "input"
    if left.status != right.status:
        return "status"
    if canonical_json(left.result) != canonical_json(right.result):
        return "output"
    return "same"


def _aligned(left: list[CallView], right: list[CallView]) -> list[tuple[CallView | None, CallView | None]]:
    """Pair the calls of two runs.

    Up to the first difference the calls are paired by position, which is how the runs
    are compared. After it, calls with the same node, kind and name are matched up
    again, so that one extra call does not make everything behind it look different.
    """
    prefix = 0
    while prefix < min(len(left), len(right)) and _difference(left[prefix], right[prefix]) == "same":
        prefix += 1
    pairs: list[tuple[CallView | None, CallView | None]] = list(
        zip(left[:prefix], right[:prefix], strict=True)
    )
    rest_left, rest_right = left[prefix:], right[prefix:]
    matcher = difflib.SequenceMatcher(
        None,
        [(call.node, call.kind, call.name) for call in rest_left],
        [(call.node, call.kind, call.name) for call in rest_right],
        autojunk=False,
    )
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if tag == "equal":
            pairs.extend(zip(rest_left[a1:a2], rest_right[b1:b2], strict=True))
            continue
        ours, theirs = rest_left[a1:a2], rest_right[b1:b2]
        for index in range(max(len(ours), len(theirs))):
            pairs.append(
                (ours[index] if index < len(ours) else None, theirs[index] if index < len(theirs) else None)
            )
    return pairs


def _lines(value: Any, other: Any, max_chars: int) -> str:
    """A value as text, with the lines that the other side does not have marked."""
    mine = _json(value, max_chars).splitlines()
    theirs = _json(other, max_chars).splitlines()
    matcher = difflib.SequenceMatcher(None, mine, theirs, autojunk=False)
    out: list[str] = []
    for tag, a1, a2, _, _ in matcher.get_opcodes():
        for line in mine[a1:a2]:
            if tag == "equal":
                out.append(f"  {_esc(line)}")
            else:
                out.append(f'<span class="chg">≠ {_esc(line)}</span>')
    return "<pre>" + "\n".join(out) + "</pre>"


def _result_of(call: CallView) -> Any:
    return call.error if call.status == "failed" else call.output


def _side(call: CallView | None, other: CallView | None, what: str, max_chars: int) -> str:
    if call is None:
        return '<p class="sub">No such call.</p>'
    if other is None:
        return _pre(call.input if what == "input" else _result_of(call), max_chars)
    if what == "input":
        return _lines(call.input, other.input, max_chars)
    return _lines(_result_of(call), _result_of(other), max_chars)


def _call_cell(call: CallView | None) -> str:
    if call is None:
        return '<span class="gone">no call</span>'
    kind, label = _CALL_STATUS[call.status]
    return (
        f'<span class="what"><span class="tag">{_esc(call.kind)}</span>{_esc(call.node)} / {_esc(call.name)}'
        f'<span class="extra">{_status(kind, label)}</span></span>'
    )


def _state_rows(left: dict[str, Any], right: dict[str, Any], max_chars: int) -> tuple[str, int]:
    rows = []
    same = 0
    for key in sorted(set(left) | set(right)):
        a, b = left.get(key), right.get(key)
        if key in left and key in right and canonical_json(a) == canonical_json(b):
            same += 1
            continue
        a_text = _json(a, max_chars) if key in left else "(not set)"
        b_text = _json(b, max_chars) if key in right else "(not set)"
        rows.append(
            f'<tr><td class="name mono">{_esc(key)}</td><td class="mono">{_esc(a_text)}</td>'
            f'<td class="mono">{_esc(b_text)}</td></tr>'
        )
    return "".join(rows), same


def _diff_tiles(name: str, trace: Trace) -> str:
    usage = trace.usage()
    return (
        f'<div class="tile"><div class="label">{_esc(name)}</div><div class="value">{_run_status(trace)}</div>'
        f'<div class="more">{_esc(trace.run.run_id)}</div>'
        f'<div class="more">{_esc(_plural(len(trace.calls()), "call"))} · {_count(usage.tokens)} tokens · '
        f"{_esc(_usd(usage.cost_usd))}</div></div>"
    )


def _described(left_name: str, right_name: str) -> dict[str, str]:
    return {**_DIFFERENCE, "only_left": f"only in {left_name}", "only_right": f"only in {right_name}"}


def _diff_sentence(
    pairs: list[tuple[CallView | None, CallView | None]], first: int | None, described: dict[str, str]
) -> str:
    if first is None:
        return "The runs made the same calls, with the same inputs and results."
    a, b = pairs[first]
    shown = a if a is not None else b
    where = f"{shown.node} / {shown.name}" if shown is not None else ""
    return f"The runs differ from call {first + 1} ({where}): {described[_difference(a, b)]}."


def diff_summary(left: Trace, right: Trace, *, left_name: str = "left", right_name: str = "right") -> str:
    """Where two runs first differ, in one sentence for a terminal.

    The sentence is the one :func:`render_diff` leads with. Whether the runs differ at
    all is ``left.first_divergence(right) is not None``.
    """
    divergence = left.first_divergence(right)
    pairs = _aligned(left.ordered_calls(), right.ordered_calls())
    first = divergence.index if divergence is not None else None
    return _printable(_diff_sentence(pairs, first, _described(left_name, right_name)))


def render_diff(
    left: Trace,
    right: Trace,
    *,
    left_name: str = "left",
    right_name: str = "right",
    title: str | None = None,
    max_chars: int = _MAX_CHARS,
) -> str:
    """Two runs side by side, with the first call at which they differ marked.

    The runs are compared the way :meth:`~honeyguide.core.trace.Trace.first_divergence`
    compares them: call by call in the order that does not depend on timing, by node,
    kind and name, then input, then how the call ended, then its result. The row of the
    first difference is marked. Opening a row shows both inputs and both results, with
    the lines that differ marked.

    * ``left_name`` and ``right_name``: what the two runs are called on the page, for
      example ``recorded`` and ``replayed``.
    """
    heading = title or "Two runs compared"
    divergence = left.first_divergence(right)
    pairs = _aligned(left.ordered_calls(), right.ordered_calls())
    first = divergence.index if divergence is not None else None
    described = _described(left_name, right_name)
    verdict = _status("good" if first is None else "warning", _diff_sentence(pairs, first, described))
    body = [
        f'<header><h1>{_esc(heading)}</h1><p class="sub">{_esc(left_name)}: {_esc(_run_line(left))}</p>'
        f'<p class="sub">{_esc(right_name)}: {_esc(_run_line(right))}</p><p>{verdict}</p></header>',
        f'<div class="tiles">{_diff_tiles(left_name, left)}{_diff_tiles(right_name, right)}</div>',
    ]

    rows = []
    differing = 0
    for index, (a, b) in enumerate(pairs):
        how = _difference(a, b)
        if how == "same":
            mark = _status("equal", "same")
        elif index == first:
            differing += 1
            mark = _status("warning", f"first difference: {described[how]}")
        else:
            differing += 1
            mark = _status("differs", described[how])
        detail = (
            '<div class="pair">'
            f'<div><div class="side">{_esc(left_name)}: input</div>{_side(a, b, "input", max_chars)}</div>'
            f'<div><div class="side">{_esc(right_name)}: input</div>{_side(b, a, "input", max_chars)}</div>'
            f'<div><div class="side">{_esc(left_name)}: result</div>{_side(a, b, "output", max_chars)}</div>'
            f'<div><div class="side">{_esc(right_name)}: result</div>{_side(b, a, "output", max_chars)}</div>'
            "</div>"
        )
        row_class = "pairrow first" if index == first else "pairrow"
        rows.append(
            f'<details class="{row_class}"><summary><span class="num">{index + 1}</span>'
            f'{_call_cell(a)}{_call_cell(b)}<span class="cmp">{mark}</span></summary>'
            f'<div class="body">{detail}</div></details>'
        )
    if rows:
        head = (
            '<div class="pairhead" aria-hidden="true"><span></span><span class="num">#</span>'
            f"<span>{_esc(left_name)}</span><span>{_esc(right_name)}</span><span>comparison</span></div>"
        )
        note = (
            f'<p class="note">{_esc(_plural(differing, "row"))} of {len(pairs)} differ. Up to the first '
            "difference, calls are paired by position. After it, calls with the same node, kind and name are "
            "matched up again. Open a row to see both inputs and both results.</p>"
        )
        body.append(f'<section class="card"><h2>Calls</h2>{head}{"".join(rows)}{note}</section>')
    else:
        body.append(
            '<section class="card"><h2>Calls</h2><p class="sub">Neither run made a call.</p></section>'
        )

    state_rows, same = _state_rows(left.run.state, right.run.state, max_chars)
    if state_rows:
        state = (
            f'<table class="state"><thead><tr><th>field</th><th>{_esc(left_name)}</th><th>{_esc(right_name)}'
            f"</th></tr></thead><tbody>{state_rows}</tbody></table>"
            f'<p class="note">{_esc(_plural(same, "other field"))} equal.</p>'
        )
    else:
        state = f'<p class="sub">The final states are equal ({_esc(_plural(same, "field"))}).</p>'
    body.append(f'<section class="card"><h2>Final state</h2>{state}</section>')
    return _page(heading, "\n".join(body))


# -- the result of a suite -------------------------------------------------------------------------

_VERDICT = {
    "regressed": ("critical", "regressed"),
    "improved": ("good", "improved"),
    "unchanged": ("equal", "unchanged"),
    "new": ("plus", "new case"),
    "missing": ("warning", "not run"),
}


def _meter(case: CaseResult, compared: CaseComparison | None) -> str:
    low, high = case.interval
    bad = case.hard_failures > 0 or (compared is not None and compared.verdict == "regressed")
    facts = [f"95% interval {_percent(low)} to {_percent(high)}"]
    reference = ""
    if compared is not None and compared.baseline_runs:
        facts.append(
            f"baseline {compared.baseline_passes} of {compared.baseline_runs} ({_percent(compared.baseline_pass_rate)})"
        )
        reference = f'<span class="ref" style="left:{_width(compared.baseline_pass_rate)}"></span>'
    headline = f"{case.passes} of {case.runs} passed ({_percent(case.pass_rate)})"
    label = ". ".join([headline, *facts])
    tip = f"<b>{_esc(headline)}</b>" + "".join(f"<span>{_esc(fact)}</span>" for fact in facts)
    return (
        f'<span class="mark" tabindex="0" role="img" aria-label="{_esc(label)}">'
        f'<span class="meter{" bad" if bad else ""}"><span class="fill" style="width:{_width(case.pass_rate)}">'
        f"</span>{reference}</span>"
        f'<span class="interval"><i style="left:{_width(low)};width:{_width(high - low)}"></i></span>'
        f'<span class="tip">{tip}</span></span>'
    )


def _case_row(case: CaseResult, compared: CaseComparison | None, with_baseline: bool) -> str:
    low, high = case.interval
    failed = ", ".join(f"{name} ({count})" for name, count in case.failures().items())
    notes = []
    if case.hard_failures:
        notes.append(_status("critical", f"{case.hard_failures} failed a hard check"))
    if case.errors:
        notes.append(_status("critical", f"{case.errors} could not be run"))
    if case.pending:
        notes.append(_status("muted", f"{case.pending} wait for a review"))
    description = f'<div class="desc">{_esc(case.description)}</div>' if case.description else ""
    cells = [
        f'<td><div class="name">{_esc(case.case_id)}</div>{description}</td>',
        f"<td>{_meter(case, compared)}</td>",
        f'<td class="num">{case.passes} of {case.runs}</td>',
        f'<td class="num">{_percent(case.pass_rate)}</td>',
        f'<td class="num">{_percent(low)} to {_percent(high)}</td>',
    ]
    if with_baseline:
        if compared is None:
            cells.append('<td class="num"></td><td></td>')
        elif compared.verdict == "new":
            cells.append(f'<td class="num"></td><td>{_status(*_VERDICT["new"])}</td>')
        else:
            change = compared.change * 100
            basis = _p(compared.adjusted_p) if compared.tested else "too few attempts to test"
            cells.append(
                f'<td class="num">{compared.baseline_passes} of {compared.baseline_runs}</td>'
                f"<td>{_status(*_VERDICT[compared.verdict])}"
                f'<div class="desc">{change:+.0f} points, {basis}</div></td>'
            )
    cells.append(f"<td>{_esc(failed)}{''.join(f'<div>{note}</div>' for note in notes)}</td>")
    cells.append(f'<td class="num">{_esc(_usd(case.mean_cost_usd))}</td>')
    cells.append(f'<td class="num">{_esc(_duration(case.mean_latency_ms))}</td>')
    return f"<tr>{''.join(cells)}</tr>"


def _cases_table(result: SuiteResult, comparison: Comparison | None) -> str:
    compared = {case.case_id: case for case in comparison.cases} if comparison is not None else {}
    with_baseline = comparison is not None
    head = ["<th>case</th>", "<th>pass rate</th>", '<th class="num">passed</th>', '<th class="num">rate</th>']
    head.append('<th class="num">95% interval</th>')
    if with_baseline:
        head.append('<th class="num">baseline</th><th>against the baseline</th>')
    head.append('<th>failed checks</th><th class="num">mean cost</th><th class="num">mean time</th>')
    rows = [_case_row(case, compared.get(case.case_id), with_baseline) for case in result.cases]
    if comparison is not None:
        for missing in comparison.of("missing"):
            rows.append(
                f'<tr><td><div class="name">{_esc(missing.case_id)}</div></td><td></td><td class="num"></td>'
                f'<td class="num"></td><td class="num"></td>'
                f'<td class="num">{missing.baseline_passes} of {missing.baseline_runs}</td>'
                f'<td>{_status(*_VERDICT["missing"])}</td><td></td><td class="num"></td><td class="num"></td></tr>'
            )
    key = (
        "The bar is the share of attempts that passed. The line under it is the 95% interval of that share: "
        "with few attempts it is wide."
    )
    if with_baseline:
        key += " The dashed tick is the pass rate in the baseline."
    return (
        f'<div class="wide"><table class="cases"><thead><tr>{"".join(head)}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
        f'<p class="note">{_esc(key)}</p>'
    )


def _failed_checks(result: SuiteResult) -> str:
    counts: dict[str, int] = {}
    hard: set[str] = set()
    for case in result.cases:
        for attempt in case.attempts:
            for score in attempt.failed_checks():
                counts[score.name] = counts.get(score.name, 0) + 1
                if score.hard:
                    hard.add(score.name)
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    top = ranked[0][1]
    attempts = sum(len(case.attempts) for case in result.cases)
    rows = []
    for name, count in ranked:
        label = f"{name}: failed in {count} of {attempts} attempts"
        tag = ' <span class="tag">hard</span>' if name in hard else ""
        rows.append(
            f'<tr><td class="name">{_esc(name)}{tag}</td>'
            f'<td><span class="mark" tabindex="0" role="img" aria-label="{_esc(label)}"><span class="lane">'
            f'<span class="bar" style="width:{_width(count / top)}"></span></span>'
            f'<span class="tip"><b>{_esc(_plural(count, "attempt"))}</b><span>{_esc(name)}</span>'
            f"<span>of {attempts} attempts in all</span></span></span></td>"
            f'<td class="num">{count}</td></tr>'
        )
    return (
        '<section class="card"><h2>Checks that failed, by number of attempts</h2>'
        '<table class="rank"><thead><tr><th>check</th><th></th><th class="num">attempts</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _attempt_row(attempt: AttemptResult, max_chars: int) -> str:
    if attempt.passed is None:
        verdict = _status("muted", "waits for a review")
    elif attempt.passed:
        verdict = _status("good", "passed")
    elif attempt.status == "error":
        verdict = _status("critical", "could not be run")
    elif attempt.hard_failed:
        verdict = _status("critical", "failed a hard check")
    else:
        verdict = _status("critical", "failed")
    items = []
    for score in attempt.scores:
        if score.pending:
            items.append(f"<li>{_esc(score.name)}: waits for a review</li>")
        elif not score.passed:
            hard = ' <span class="tag">hard</span>' if score.hard else ""
            reason = f": {_esc(score.reason)}" if score.reason else ""
            items.append(f"<li>{_esc(score.name)}{hard}{reason}</li>")
    notes = f'<ul class="checks">{"".join(items)}</ul>' if items else ""
    if attempt.error:
        notes += f'<div class="desc">{_esc(attempt.error)}</div>'
    if attempt.passed is not True and attempt.output is not None:
        notes += f"<details><summary>output</summary>{_pre(attempt.output, max_chars)}</details>"
    if attempt.trace_file:
        notes += f'<div class="desc mono">trace: {_esc(attempt.trace_file)}</div>'
    return (
        f'<tr><td class="num">{attempt.attempt}</td><td>{verdict}</td><td class="num">{attempt.score:.2f}</td>'
        f"<td>{_esc(attempt.status)}</td><td>{notes}</td>"
        f'<td class="num">{_esc(_usd(attempt.usage.cost_usd))}</td>'
        f'<td class="num">{_esc(_duration(attempt.latency_ms))}</td></tr>'
    )


def _attempts(result: SuiteResult, max_chars: int) -> str:
    blocks = []
    for case in result.cases:
        rows = "".join(_attempt_row(attempt, max_chars) for attempt in case.attempts)
        summary = f"{case.case_id}: {case.passes} of {case.runs} passed"
        if case.pending:
            summary += f", {case.pending} wait for a review"
        open_attr = " open" if case.passes < case.runs and len(result.cases) <= 3 else ""
        blocks.append(
            f"<details{open_attr}><summary>{_esc(summary)}</summary>"
            '<div class="body wide"><table class="attempts"><thead><tr><th class="num">attempt</th><th>verdict</th>'
            '<th class="num">score</th><th>ended as</th><th>checks that were not satisfied</th>'
            f'<th class="num">cost</th><th class="num">time</th></tr></thead><tbody>{rows}</tbody></table></div>'
            "</details>"
        )
    return f'<section class="card"><h2>Attempts</h2>{"".join(blocks)}</section>'


def render_report(
    result: SuiteResult,
    *,
    gate: GateResult | None = None,
    comparison: Comparison | None = None,
    title: str | None = None,
    max_chars: int = _MAX_CHARS,
) -> str:
    """The result of a suite as a page.

    The page leads with the suite's pass rate and its 95% interval, then lists every
    case with its own rate and interval, the checks that failed most, and every attempt
    with the reason each check gave.

    * ``gate``: the result of :func:`~honeyguide.evals.gate`. The page then says whether
      the gate passed and why not, and sets every case against the baseline.
    * ``comparison``: a comparison from :func:`~honeyguide.evals.compare`, for a page
      with the baseline and without a gate.
    """
    heading = title or f"Eval report: {result.suite}"
    comparison = gate.comparison if gate is not None and gate.comparison is not None else comparison
    low, high = result.interval
    attempts = sum(len(case.attempts) for case in result.cases)
    line = [_plural(len(result.cases), "case"), _plural(attempts, "attempt")]
    if result.target:
        line.insert(0, f"target {result.target}")
    if result.pass_mark != 1.0:
        line.append(f"pass mark {result.pass_mark:g}")
    started = _when(result.started_at)
    if started:
        line.append(started)
    body = [f'<header><h1>{_esc(heading)}</h1><p class="sub">{_esc(" · ".join(line))}</p></header>']

    latency = sum(attempt.latency_ms for case in result.cases for attempt in case.attempts)
    cost_note = f"and {_usd(result.judge_cost_usd)} for judges" if result.judge_cost_usd else ""
    if result.runs:
        hero = _tile(
            "Pass rate",
            _percent(result.pass_rate),
            f"{result.passes} of {_plural(result.runs, 'attempt')} · 95% interval {_percent(low)} to {_percent(high)}",
            hero=True,
        )
    else:
        hero = _tile("Pass rate", "none yet", "no attempt has a verdict")
    tiles = [
        hero,
        _tile("Failed a hard check", _count(result.hard_failures), "attempts"),
        _tile("Could not be run", _count(result.errors), "attempts"),
        _tile("Wait for a review", _count(result.pending), "attempts"),
        _tile("Cost", _usd(result.total_cost_usd), cost_note),
        _tile("Mean time", _duration(latency / attempts) if attempts else "", "per attempt"),
    ]
    body.append(f'<div class="tiles">{"".join(tiles)}</div>')

    if gate is not None:
        verdict = (
            _status("good", "The gate passed.") if gate.passed else _status("critical", "The gate failed.")
        )
        reasons = "".join(f"<li>{_esc(reason)}</li>" for reason in gate.reasons)
        reasons_html = f'<ul class="reasons">{reasons}</ul>' if reasons else ""
        body.append(f'<section class="card"><h2>Gate</h2><p>{verdict}</p>{reasons_html}</section>')
    if comparison is not None:
        fell = (
            "fell by more than chance explains"
            if comparison.suite_regressed
            else "did not fall significantly"
        )
        pooled = (
            f"All attempts pooled, the pass rate {fell} ({_p(comparison.suite_p_value)}, "
            f"level {comparison.alpha:g})."
        )
        counts = (
            f"{_plural(len(comparison.regressed), 'case')} regressed, {len(comparison.improved)} improved, "
            f"{len(comparison.of('unchanged'))} unchanged."
        )
        body.append(
            f'<section class="card"><h2>Against the baseline</h2><p>{_esc(counts)}</p>'
            f'<p class="sub">{_esc(pooled)}</p></section>'
        )
    body.append(f'<section class="card"><h2>Cases</h2>{_cases_table(result, comparison)}</section>')
    failed = _failed_checks(result)
    if failed:
        body.append(failed)
    body.append(_attempts(result, max_chars))
    if result.metadata:
        body.append(
            f'<section class="card"><h2>Notes kept with the result</h2>{_pre(result.metadata, 4000)}</section>'
        )
    return _page(heading, "\n".join(body))
