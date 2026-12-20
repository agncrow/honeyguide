"""The example scripts run, and print exactly what the documentation shows.

Each script in ``examples/quickstart``, ``examples/write-back``, ``examples/memory``,
``examples/routing``, ``examples/evals``, ``examples/mcp`` and ``examples/server`` has its
output recorded in the ``expected`` folder next to it. The documentation includes those
files, so this test is what keeps the documentation true. After changing an example on
purpose, record its output again::

    uv run python examples/quickstart/<name>.py > examples/quickstart/expected/<name>.txt
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES_ROOT = Path(__file__).resolve().parent.parent / "examples"
QUICKSTART = EXAMPLES_ROOT / "quickstart"

EXAMPLES: dict[str, list[object]] = {
    "quickstart": [
        "first_workflow",
        "wait_for_a_person",
        "parallel_branches",
        "first_agent",
        "agent_with_tools",
        "two_agents",
        "replay_a_run",
        pytest.param("crash_and_resume", marks=pytest.mark.crash),
    ],
    "write-back": [
        "first_action",
        "approve_a_change",
        "untrusted_text",
        "constrained_values",
        "outside_a_workflow",
        "when_the_target_misbehaves",
        "merge_duplicates",
        pytest.param("crash_during_a_write", marks=pytest.mark.crash),
    ],
    "memory": [
        "first_retrieval",
        "who_can_read",
        "governed_writes",
        "untrusted_context",
        "live_facts_and_playbooks",
        "precomputed_summaries",
        "episodes_and_erasure",
        "agent_with_memory",
    ],
    "routing": [
        "first_route",
        "when_models_fail",
        "policies",
        "budgets",
        "structured",
        "rules_and_caches",
        "speed",
        "quality",
        "on_the_runtime",
        "gateway_service",
        "streaming_and_embeddings",
        "real_providers",
        "real_model",
    ],
    "evals": [
        "first_suite",
        "scores_and_rubric",
        "baseline_and_gate",
        "recorded_runs",
        "judges_and_reviews",
        "models_for_a_task",
        "evaluate_an_agent",
        "live_traffic",
    ],
    "mcp": [
        "governed_tools",
        "governed_proxy",
        "workflow_tools",
    ],
    "server": [
        "runs_and_approvals",
    ],
}


def _name(example: object) -> str:
    return example if isinstance(example, str) else example.values[0]  # type: ignore[attr-defined,no-any-return]


def _cases() -> list[object]:
    cases: list[object] = []
    for folder, examples in EXAMPLES.items():
        for example in examples:
            marks = () if isinstance(example, str) else example.marks  # type: ignore[attr-defined]
            cases.append(pytest.param(folder, _name(example), marks=marks, id=f"{folder}/{_name(example)}"))
    return cases


# A database named in the environment would replace the SQLite file a script opens by default.
_NOT_PASSED_ON = {"HONEYGUIDE_CRASHPOINT", "HONEYGUIDE_DATABASE_URL"}


def script_environment() -> dict[str, str]:
    """The environment an example runs in: this one, without the variables that change what it does."""
    return {key: value for key, value in os.environ.items() if key not in _NOT_PASSED_ON}


def run_example(folder: str, name: str, workdir: Path) -> str:
    result = subprocess.run(
        [sys.executable, str(EXAMPLES_ROOT / folder / f"{name}.py")],
        cwd=workdir,
        env=script_environment(),
        capture_output=True,
        text=True,
        timeout=150,
        check=False,
    )
    assert result.returncode == 0, f"{folder}/{name}.py failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


@pytest.mark.parametrize(("folder", "name"), _cases())
def test_example_prints_what_the_documentation_shows(folder: str, name: str, tmp_path: Path) -> None:
    expected = (EXAMPLES_ROOT / folder / "expected" / f"{name}.txt").read_text()
    assert run_example(folder, name, tmp_path) == expected


def _steady(output: str) -> str:
    """The crash demo's output without what changes from run to run: process ids and the version."""
    output = re.sub(r"(pid |kill -9 )\d+", r"\g<1>N", output)
    return re.sub(r"^Honeyguide \S+:", "Honeyguide X:", output, flags=re.MULTILINE)


@pytest.mark.crash
def test_the_crash_demo_prints_what_its_page_shows(tmp_path: Path) -> None:
    """examples/crash-demo kills a real worker process. Only process ids and the version differ."""
    expected = (EXAMPLES_ROOT / "crash-demo" / "expected" / "crash_demo.txt").read_text()
    assert _steady(run_example("crash-demo", "crash_demo", tmp_path)) == _steady(expected)


@pytest.mark.parametrize("folder", list(EXAMPLES))
def test_every_example_is_covered(folder: str) -> None:
    scripts = {path.stem for path in (EXAMPLES_ROOT / folder).glob("*.py")}
    recorded = {path.stem for path in (EXAMPLES_ROOT / folder / "expected").glob("*.txt")}
    listed = {_name(example) for example in EXAMPLES[folder]}
    assert scripts == recorded == listed


README_MODEL = 'model = "anthropic:claude-opus-5-5"  # reads ANTHROPIC_API_KEY\n'

# What the README's model is replaced by: the answers a real model would give, twice.
README_SCRIPTED_MODEL = """\
from honeyguide.core import ModelResponse
from honeyguide.core.testing import ScriptedModel, tool_call

answers = [
    ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
    {"category": "billing", "refund": True},
]
model = ScriptedModel(answers * 2)
"""


def test_the_quick_look_in_the_readme_runs(tmp_path: Path) -> None:
    """The README's two blocks run as one script, with a scripted model in place of Claude."""
    readme = (QUICKSTART.parent.parent / "README.md").read_text()
    blocks = [part.split("```", 1)[0] for part in readme.split("```python\n")[1:3]]
    assert blocks[0].count(README_MODEL) == 1, "the README's first block no longer names its model"
    code = blocks[0].replace(README_MODEL, README_SCRIPTED_MODEL) + "\n" + blocks[1]
    script = tmp_path / "quick_look.py"
    script.write_text(code)
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=script_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["category='billing' refund=True", "waiting", "completed True"]


def test_the_pypi_page_shows_the_code_the_readme_runs() -> None:
    """The umbrella package's README, which PyPI shows, has the README's two tested blocks."""
    readme = (QUICKSTART.parent.parent / "README.md").read_text()
    pypi_page = (QUICKSTART.parent.parent / "packages" / "honeyguide" / "README.md").read_text()

    def first_two_blocks(text: str) -> list[str]:
        return [part.split("```", 1)[0] for part in text.split("```python\n")[1:3]]

    assert first_two_blocks(pypi_page) == first_two_blocks(readme)


# The scripts on the first agent page that call a real provider. The line that names the
# model is replaced by a scripted model, so the rest of each script runs as it is shown.
PROVIDER_SCRIPTS = {
    "first_agent_claude": 'model = "anthropic:claude-opus-5-5"  # the SDK reads the key from ANTHROPIC_API_KEY\n',
    "first_agent_openai": 'model = "openai:gpt-6.2-sol"  # the key comes from OPENAI_API_KEY\n',
    "first_agent_local": "model = Router(catalog, [server])\n",
}

PROVIDER_SCRIPTED_MODEL = """\
from honeyguide.core import ModelResponse
from honeyguide.core.testing import ScriptedModel, tool_call

model = ScriptedModel(
    [
        ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
        {"category": "billing", "reply": "We refund one of the two charges."},
    ]
)
"""


@pytest.mark.parametrize("name", list(PROVIDER_SCRIPTS))
def test_the_first_agent_runs_as_shown_for_every_provider(name: str, tmp_path: Path) -> None:
    source = (EXAMPLES_ROOT / "providers" / f"{name}.py").read_text()
    line = PROVIDER_SCRIPTS[name]
    assert source.count(line) == 1, f"{name}.py no longer names its model as this test expects"
    script = tmp_path / f"{name}.py"
    script.write_text(source.replace(line, PROVIDER_SCRIPTED_MODEL))
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=script_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "completed",
        "category='billing' reply='We refund one of the two charges.'",
    ]


def test_every_provider_script_is_covered() -> None:
    assert {path.stem for path in (EXAMPLES_ROOT / "providers").glob("*.py")} == set(PROVIDER_SCRIPTS)
