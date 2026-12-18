"""Write the report pages that the documentation publishes, from the recordings they show.

Each page is what the command line writes for a real recording: two runs and the result
of an eval suite. The pages stand alone, load nothing and run no script. The same input
gives the same page, so tests/test_docs.py checks that the published pages are current::

    uv run python scripts/reports.py

The recordings:

* ``examples/lead-assignment/evals/traces/L-1005.json``: a run of the reference
  application whose web form carries planted instructions.
* ``docs/reports/crash-recovery.json``: a run of ``examples/quickstart/crash_and_resume.py``
  whose first worker was killed while a step was in flight.
* ``docs/reports/lead-assignment-result.json``: the reference application's suite, from
  ``honeyguide eval run evals/lead-assignment.yaml --out ...``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / "docs" / "reports"
LEAD_APP = ROOT / "examples" / "lead-assignment"

TRACES = {
    "lead-assignment-run.html": (
        LEAD_APP / "evals" / "traces" / "L-1005.json",
        "Lead L-1005: a web form with planted instructions",
    ),
    "crash-recovery-run.html": (
        REPORTS / "crash-recovery.json",
        "A worker killed while a step was in flight",
    ),
}
EVAL_REPORT = "lead-assignment-eval.html"


def honeyguide(*args: str) -> None:
    """Run the command line of the environment this script runs in."""
    command = [str(Path(sys.executable).with_name("honeyguide")), *args]
    subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)


def write_reports(out: Path) -> list[Path]:
    """Write every page into ``out`` and return their paths."""
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, (trace, title) in TRACES.items():
        honeyguide("trace", "view", str(trace), "-o", str(out / name), "--title", title)
        written.append(out / name)
    honeyguide(
        "eval",
        "report",
        str(REPORTS / "lead-assignment-result.json"),
        "--baseline",
        str(LEAD_APP / "evals" / "baseline.json"),
        "--gate",
        "-o",
        str(out / EVAL_REPORT),
        "--title",
        "Eval report: the reference application's suite",
    )
    written.append(out / EVAL_REPORT)
    return written


if __name__ == "__main__":
    for path in write_reports(REPORTS):
        print(f"wrote {path.relative_to(ROOT)}")
