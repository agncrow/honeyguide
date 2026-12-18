"""Episodic memory from the journal: a finished run becomes something later runs can find.

The episode is built from the trace by plain code. No model writes it, so it says exactly
what the journal says and it is the same every time it is built.
"""

from __future__ import annotations

import datetime as _dt

from honeyguide.core.canonical import canonical_json
from honeyguide.core.memory import MemoryLayer, MemoryWrite
from honeyguide.core.trace import Trace

__all__ = ["episode_from_trace"]

_MAX_VALUE_CHARS = 600


def _clip(text: str, limit: int = _MAX_VALUE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _when(timestamp: float | None) -> str:
    if timestamp is None:
        return "unknown"
    return _dt.datetime.fromtimestamp(timestamp, tz=_dt.UTC).strftime("%Y-%m-%d %H:%M UTC")


def episode_from_trace(trace: Trace) -> MemoryWrite:
    """Describe a run as an episodic memory write.

    The text names the workflow and how the run ended, the nodes it went through, every
    action it proposed with the outcome and the field changes, and the input and result
    (clipped). The key is ``run:<run id>``, so a run is one episode.
    """
    run = trace.run
    lines = [
        f"Run of workflow {run.workflow} (version {run.workflow_version}) ended as {run.status.value}.",
        f"Started {_when(run.started_at or run.created_at)}.",
    ]
    path = trace.node_path()
    if path:
        lines.append("Path: " + ", ".join(path))
    actions = trace.actions()
    if actions:
        lines.append("Actions:")
        for result in actions:
            line = f"- {result.action}: {result.status.value}"
            if result.diff is not None:
                line += f" ({result.diff.describe()})"
            if result.reasons:
                line += " because " + "; ".join(result.reasons[:3])
            lines.append(_clip(line))
    if run.input:
        lines.append("Input: " + _clip(canonical_json(run.input)))
    if run.result is not None:
        lines.append("Result: " + _clip(canonical_json(run.result)))
    if run.error:
        lines.append(
            "Error: " + _clip(f"{run.error.get('type', '')}: {run.error.get('message', '')}".strip(": "))
        )

    return MemoryWrite(
        layer=MemoryLayer.EPISODIC,
        content="\n".join(lines),
        key=f"run:{run.run_id}",
        title=f"{run.workflow} run, {run.status.value}",
        source=f"run:{run.run_id}",
        account_id=run.account_id,
        metadata={
            "run_id": run.run_id,
            "workflow": run.workflow,
            "workflow_version": run.workflow_version,
            "status": run.status.value,
        },
    )
