"""``honeyguide new``: a project to start from, whose tests pass from the first minute."""

from __future__ import annotations

import keyword
import re
import sys
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

import click

from .common import NAME, CliError, handled, say

__all__ = ["TEMPLATES", "make_project", "new_command"]

TEMPLATES = {
    "agent": "an agent with a tool and an answer of a fixed shape",
    "workflow": "a durable workflow of plain functions that waits for a person",
    "write": "a workflow that proposes a write to a CRM, which a person approves",
}
"""The templates, by name, with what each makes."""

_COMMON = "_common"
_RENAMED = {"package": "{{package}}", "gitignore": ".gitignore"}
_SUFFIX = ".tmpl"
_TAKEN = {"honeyguide", "test", "tests", "pytest", "pydantic", "click", "httpx"}


def _names(name: str) -> tuple[str, str, str]:
    """The project's name, its Python package and its title."""
    # A project name of letters, digits and dashes is valid everywhere packaging looks.
    project = re.sub(r"[^0-9a-zA-Z]+", "-", name.strip()).strip("-").lower()
    package = project.replace("-", "_")
    if not package or not package.isidentifier() or keyword.iskeyword(package):
        raise CliError(f"{name!r} cannot be the name of a Python package; start it with a letter")
    if package in _TAKEN or package in sys.stdlib_module_names:
        raise CliError(f"a package named {package!r} would hide the module of that name; choose another name")
    # The title goes into a TOML string and into docstrings, which quotes and backslashes would end.
    title = re.sub(r"[-_\s\"\\\x00-\x1f\x7f]+", " ", name).strip()
    return project, package, title[:1].upper() + title[1:]


def _honeyguide_version() -> str:
    try:
        return version("honeyguide")
    except PackageNotFoundError:  # pragma: no cover - only when run from a source tree without metadata
        from honeyguide.core import __version__

        return __version__


def _walk(folder: Traversable, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Traversable]]:
    found: list[tuple[tuple[str, ...], Traversable]] = []
    for entry in sorted(folder.iterdir(), key=lambda item: item.name):
        if entry.name == "__pycache__":
            continue
        if entry.is_dir():
            found.extend(_walk(entry, (*prefix, entry.name)))
        elif entry.name.endswith(_SUFFIX):
            found.append(((*prefix, entry.name), entry))
    return found


def make_project(path: Path, template: str = "agent", *, name: str | None = None) -> list[Path]:
    """Write a project from ``template`` into ``path``, which must be empty or missing.

    Returns the files written, relative to ``path``.
    """
    if template not in TEMPLATES:
        raise CliError(f"no template {template!r}; there are {', '.join(sorted(TEMPLATES))}")
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise CliError(f"{path} already exists and is not an empty folder")
    project, package, title = _names(name or path.resolve().name)
    values = {
        "{{name}}": project,
        "{{package}}": package,
        "{{title}}": title,
        "{{version}}": _honeyguide_version(),
    }

    root = files("honeyguide.cli") / "templates"
    sources = [*_walk(root / _COMMON), *_walk(root / template)]
    written: list[Path] = []
    for parts, source in sources:
        names = [_RENAMED.get(part, part) for part in parts[:-1]]
        last = parts[-1].removesuffix(_SUFFIX)
        names.append(_RENAMED.get(last, last))
        relative = Path(*(_fill(part, values) for part in names))
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_fill(source.read_text(encoding="utf-8"), values), encoding="utf-8")
        written.append(relative)
    return written


def _fill(text: str, values: dict[str, str]) -> str:
    for placeholder, value in values.items():
        text = text.replace(placeholder, value)
    return text


@click.command("new")
@click.argument("path", type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--template",
    type=click.Choice(sorted(TEMPLATES)),
    default="agent",
    show_default=True,
    help="What the project starts with: "
    + "; ".join(f"'{key}', {value}" for key, value in sorted(TEMPLATES.items()))
    + ".",
)
@click.option("--name", type=NAME, help="The name of the project. The name of the folder when not given.")
@handled
def new_command(path: Path, template: str, name: str | None) -> None:
    """Make a project in the folder PATH: code, tests that pass, and a README.

    Nothing needs a model or an API key: the agent template answers with a scripted
    model until you name a real one.
    """
    try:
        written = make_project(path, template, name=name)
    except OSError as exc:
        raise CliError(f"cannot write the project to {path}: {exc.strerror or exc}") from exc
    package = _names(name or path.resolve().name)[1]
    say(f"made {path} from the {template} template:")
    for relative in written:
        say(f"  {relative}")
    say("")
    say("next:")
    say(f"  cd {path}")
    say("  uv sync")
    say(f"  uv run python -m {package}")
    say("  uv run pytest")
