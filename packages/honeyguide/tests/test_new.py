"""``honeyguide new``: every template makes a project whose own tests pass and whose code runs.

The templates are checked here on every change, so a change to Honeyguide that breaks one
fails this suite instead of a new user's first minute.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from honeyguide.cli.common import CliError
from honeyguide.cli.main import cli
from honeyguide.cli.new import TEMPLATES, make_project

EXPECTED_OUTPUT = {
    "agent": "status: completed",
    "workflow": "'receipt': 'refunded 120.00 for order A-100'",
    "write": "region of L1 now: apac",
}


def _python(project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST", "HONEYGUIDE_"))}
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("template", sorted(TEMPLATES))
def test_a_new_project_runs_and_its_tests_pass(tmp_path: Path, template: str) -> None:
    project = tmp_path / f"{template}-demo"
    written = make_project(project, template)
    package = f"{template}_demo"

    assert Path("pyproject.toml") in written and Path(package, "app.py") in written
    pyproject = (project / "pyproject.toml").read_text()
    assert f'name = "{template}-demo"' in pyproject
    assert "honeyguide~=" in pyproject
    assert "{{" not in "".join(path.read_text() for path in project.rglob("*") if path.is_file())

    tests = _python(project, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert tests.returncode == 0, tests.stdout + tests.stderr
    assert "passed" in tests.stdout and "warning" not in tests.stdout

    run = _python(project, "-m", package)
    assert run.returncode == 0, run.stdout + run.stderr
    assert EXPECTED_OUTPUT[template] in run.stdout


def test_the_command_says_what_it_made_and_what_to_do_next(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["new", str(tmp_path / "refunds"), "--template", "workflow"])

    assert result.exit_code == 0, result.output
    assert result.output.startswith(f"made {tmp_path / 'refunds'} from the workflow template:\n")
    assert "  refunds/app.py\n" in result.output
    assert "  uv run python -m refunds\n" in result.output


def test_the_name_option_names_the_project_and_its_package(tmp_path: Path) -> None:
    make_project(tmp_path / "folder", "agent", name="Support Bot")

    assert 'name = "support-bot"' in (tmp_path / "folder" / "pyproject.toml").read_text()
    assert (tmp_path / "folder" / "support_bot" / "app.py").exists()
    assert (tmp_path / "folder" / "README.md").read_text().startswith("# Support Bot\n")


def test_a_new_project_keeps_env_files_out_of_git(tmp_path: Path) -> None:
    make_project(tmp_path / "refunds", "agent")

    ignored = (tmp_path / "refunds" / ".gitignore").read_text().splitlines()
    assert {".env", ".env.*", "!.env.example"} <= set(ignored)


@pytest.mark.parametrize("template", ["agent", "workflow", "write"])
def test_a_name_with_quotes_and_backslashes_makes_files_that_can_be_read(
    tmp_path: Path, template: str
) -> None:
    make_project(tmp_path / "desk", template, name='Ada\'s "help" \\ desk\n')

    project = tomllib.loads((tmp_path / "desk" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert (project["name"], project["description"]) == (
        "ada-s-help-desk",
        "Ada's help desk, built with Honeyguide.",
    )
    for file in (tmp_path / "desk").rglob("*.py"):
        compile(file.read_text(encoding="utf-8"), str(file), "exec")


def test_a_folder_that_cannot_be_written_is_an_error_without_a_traceback(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("not a folder", encoding="utf-8")

    refused = CliRunner().invoke(cli, ["new", str(tmp_path / "file" / "desk")])

    assert refused.exit_code == 2
    assert "Error: cannot write the project to" in refused.output


def test_an_empty_folder_is_used_and_a_folder_with_files_is_not(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    make_project(empty, "agent")

    with pytest.raises(CliError, match="is not an empty folder"):
        make_project(empty, "agent")
    result = CliRunner().invoke(cli, ["new", str(empty)])
    assert result.exit_code == 2
    assert "is not an empty folder" in result.output


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("7up", "start it with a letter"),
        ("class", "start it with a letter"),
        ("json", "would hide the module"),
        ("honeyguide", "would hide the module"),
    ],
)
def test_a_name_that_cannot_be_a_package_is_refused(tmp_path: Path, name: str, message: str) -> None:
    with pytest.raises(CliError, match=message):
        make_project(tmp_path / "project", "agent", name=name)
    assert not (tmp_path / "project").exists()


def test_there_is_no_template_of_another_name(tmp_path: Path) -> None:
    with pytest.raises(CliError, match="no template 'chat'"):
        make_project(tmp_path / "project", "chat")
