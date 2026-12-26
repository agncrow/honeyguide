"""The example scripts run, and print exactly what the documentation shows.

Each script in ``examples/quickstart``, ``examples/write-back``, ``examples/memory``,
``examples/routing``, ``examples/evals``, ``examples/mcp``, ``examples/server`` and
``examples/langgraph`` has its output recorded in the ``expected`` folder next to it. The documentation includes those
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
    "langgraph": [
        "refund_agent",
        pytest.param("kill_and_resume", marks=pytest.mark.crash),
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


def readme_blocks(text: str) -> list[str]:
    """The Python blocks of a README, in order."""
    return [part.split("```", 1)[0] for part in text.split("```python\n")[1:]]


def run_script(code: str, tmp_path: Path) -> list[str]:
    script = tmp_path / "readme.py"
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
    return result.stdout.splitlines()


README = QUICKSTART.parent.parent / "README.md"

README_LANGGRAPH_MODEL = (
    'model = "anthropic:claude-opus-5-5"  # needs langchain-anthropic and ANTHROPIC_API_KEY\n'
)

# What the LangGraph block's model is replaced by: the answers a real model would give.
README_SCRIPTED_CHAT_MODEL = """\
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage


class ScriptedChatModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


model = ScriptedChatModel(
    messages=iter(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "refund_order", "args": {"order_id": "B-7", "amount_cents": 1999}, "id": "c1"}],
            ),
            AIMessage(content="Refunded 19.99 on order B-7."),
        ]
    )
)
"""


def test_the_safe_tools_in_the_readme_run(tmp_path: Path) -> None:
    """The README's first two blocks run as one script, with a scripted model in the LangGraph agent."""
    blocks = readme_blocks(README.read_text())
    assert blocks[1].count(README_LANGGRAPH_MODEL) == 1, "the LangGraph block no longer names its model"
    code = blocks[0] + "\n" + blocks[1].replace(README_LANGGRAPH_MODEL, README_SCRIPTED_CHAT_MODEL)
    assert run_script(code, tmp_path) == [
        "awaiting_approval",
        "{'refund_id': 'R-1', 'order_id': 'A-100'}",
        "{'refund_id': 'R-1', 'order_id': 'A-100'} 1",
        "2",
    ]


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
    """The README's agent and workflow blocks run as one script, with a scripted model in place of Claude."""
    blocks = readme_blocks(README.read_text())[2:4]
    assert blocks[0].count(README_MODEL) == 1, "the README's agent block no longer names its model"
    code = blocks[0].replace(README_MODEL, README_SCRIPTED_MODEL) + "\n" + blocks[1]
    assert run_script(code, tmp_path) == ["category='billing' refund=True", "waiting", "completed True"]


def test_the_pypi_page_shows_the_code_the_readme_runs() -> None:
    """The umbrella package's README, which PyPI shows, has the README's tested blocks."""
    pypi_page = (QUICKSTART.parent.parent / "packages" / "honeyguide" / "README.md").read_text()
    assert readme_blocks(pypi_page)[:4] == readme_blocks(README.read_text())[:4]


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
