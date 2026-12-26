"""Cases made from recorded runs.

Every run leaves a trace: its input, every call it made and what came back. That is a
complete eval case. When a run in production did the right thing, or the wrong one, its
trace can go into a suite as it is and be run again after every change:

* answered entirely from the recording, it shows whether the code still takes the same
  path (``replay="recorded"``);
* with the models asked again on the same evidence, it shows whether a new prompt or
  model still reaches the same result (``replay="evidence"``);
* with only the input reused, it is an ordinary case (``replay="live"``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.trace import Trace

from .case import EvalCase, ReplayMode, Suite, file_names, load_suite, save_suite
from .checks import matches_recording
from .scoring import Scorer, make_scorer

__all__ = ["add_trace", "case_from_trace", "suite_from_traces"]


def _trace(source: Trace | str | Path) -> Trace:
    if isinstance(source, Trace):
        return source
    path = Path(source)
    try:
        return Trace.from_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigurationError(f"cannot read the trace {path}: {exc.strerror or exc}") from exc
    except (ValueError, ValidationError) as exc:
        raise ConfigurationError(f"{path} is not a trace: {exc}") from exc


def case_from_trace(
    trace: Trace | str | Path,
    *,
    id: str | None = None,
    description: str = "",
    expect: Iterable[Scorer | dict[str, Any] | str] | None = None,
    compare: Sequence[str] = ("status", "output", "writes"),
    replay: ReplayMode = "recorded",
    tags: Sequence[str] = (),
    **settings: Any,
) -> EvalCase:
    """Make an eval case from a recorded run.

    * ``trace``: the trace, or the name of a file that holds one.
    * ``id``: the case's id. The run's id by default.
    * ``expect``: the checks. By default the new run has to come out like the recorded
      one: :func:`~honeyguide.evals.checks.matches_recording` on what ``compare`` lists.
      Give checks of your own for a run that went wrong and must not go wrong again.
    * ``replay``: how the recording is used, see :class:`~honeyguide.evals.EvalCase`.

    Other keyword arguments are settings of the case, such as ``runs`` or ``events``.

    A trace holds what the run read and wrote. Before a trace from production goes into a
    repository, remove what must not be there: ``trace.redacted()`` applies a redactor.
    """
    recorded = _trace(trace)
    case_id = id or re.sub(r"[^A-Za-z0-9_.:\-]", "_", recorded.run.run_id)
    if expect is not None:
        checks = [make_scorer(entry, where="case_from_trace: expect") for entry in expect]
    else:
        checks = [matches_recording(tuple(compare))]
    return EvalCase(
        id=case_id,
        input=dict(recorded.run.input),
        description=description or f"recorded run of {recorded.run.workflow}",
        expect=checks,
        tags=tuple(tags),
        trace=recorded,
        replay=replay,
        **settings,
    )


def suite_from_traces(name: str, traces: Iterable[Trace | str | Path], **settings: Any) -> Suite:
    """A suite with one case per recorded run. ``settings`` go to every case."""
    return Suite(name=name, cases=[case_from_trace(trace, **settings) for trace in traces])


def add_trace(suite_file: str | Path, trace: Trace | str | Path, **settings: Any) -> EvalCase:
    """Add a recorded run to a suite file as a new case, and return the case.

    The file is created when it does not exist, with the file's name as the suite's
    name. The trace is written to the ``traces`` folder next to the file. The file is
    written anew, so comments in it are lost and its ``defaults`` are written out in
    every case.

    A recording that is already there, such as one of another suite in the same folder, is
    not overwritten: the case is refused and needs another ``id``.
    """
    path = Path(suite_file)
    suite = load_suite(path) if path.exists() else Suite(name=path.stem)
    case = case_from_trace(trace, **settings)
    if any(existing.id == case.id for existing in suite.cases):
        raise ConfigurationError(f"suite {suite.name} already has a case named {case.id}")
    suite.cases.append(case)
    file = path.parent / f"traces/{file_names(suite.cases)[case.id]}.json"
    if case.trace is not None and file.exists() and _trace(file) != case.trace:
        raise ConfigurationError(f"{file} holds another recording: give the case another id")
    save_suite(suite, path)
    return case
