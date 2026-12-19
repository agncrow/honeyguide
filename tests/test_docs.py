"""The documentation includes code from the examples. These tests keep the includes intact.

A page pulls a file, or a named section of one, into a code block with a snippet marker::

    --8 < --"examples/quickstart/first_workflow.py:workflow"

A marker that is slightly wrong is not an error for the site generator: the page is built
and shows the marker instead of the code. So the markers are checked here.

The command line page is checked against the commands themselves: every command and every
option is on it, and it names no option that does not exist.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import click
import pytest

from honeyguide.cli.main import cli

ROOT = Path(__file__).resolve().parent.parent
PAGES = sorted((ROOT / "docs").rglob("*.md"))
MARKER = re.compile(r'^\s*--8<-- "(?P<path>[^":]+)(?::(?P<section>[\w-]+))?"$')


def _marker_lines(page: Path) -> list[tuple[int, str]]:
    lines = page.read_text().splitlines()
    return [(number, line) for number, line in enumerate(lines, start=1) if "--8" in line.replace(" ", "")]


def test_the_documentation_has_pages_with_includes() -> None:
    assert PAGES
    assert any(_marker_lines(page) for page in PAGES)


@pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def test_every_include_points_at_code_that_exists(page: Path) -> None:
    for number, line in _marker_lines(page):
        where = f"{page.relative_to(ROOT)}:{number}"
        match = MARKER.match(line)
        assert match is not None, f"{where}: not a snippet marker the site generator understands: {line!r}"
        source = ROOT / match["path"]
        assert source.is_file(), f"{where}: {match['path']} does not exist"
        section = match["section"]
        if section is not None:
            text = source.read_text()
            assert f"[start:{section}]" in text, f"{where}: {match['path']} has no section {section!r}"
            assert f"[end:{section}]" in text, (
                f"{where}: section {section!r} of {match['path']} is not closed"
            )


# -- the command line page ------------------------------------------------------------------------

COMMANDS_PAGE = ROOT / "docs" / "guides" / "commands.md"
SHARED_OPTIONS = {"--app", "--db", "--schema"}
OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")


def _leaves(
    command: click.Command, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], click.Command]]:
    if isinstance(command, click.Group):
        context = click.Context(command)
        for name in command.list_commands(context):
            sub = command.get_command(context, name)
            assert sub is not None
            yield from _leaves(sub, (*path, name))
    else:
        yield path, command


def _long_options(command: click.Command) -> set[str]:
    names: set[str] = set()
    for parameter in command.params:
        if isinstance(parameter, click.Option):
            names.update(
                name for name in (*parameter.opts, *parameter.secondary_opts) if name.startswith("--")
            )
    return names


def _sections(page: str) -> dict[str, str]:
    """The text under every second-level heading, by the heading's text without its anchor."""
    sections: dict[str, str] = {}
    for part in re.split(r"^## ", page, flags=re.MULTILINE)[1:]:
        heading, _, body = part.partition("\n")
        sections[heading.split("{")[0].strip()] = body
    return sections


LEAVES = list(_leaves(cli))


def test_the_command_line_page_has_a_section_for_every_command_group() -> None:
    sections = _sections(COMMANDS_PAGE.read_text())
    for name in cli.list_commands(click.Context(cli)):
        assert f"honeyguide {name}" in sections, f"docs/guides/commands.md has no section for {name}"


@pytest.mark.parametrize(("path", "command"), LEAVES, ids=[" ".join(path) for path, _ in LEAVES])
def test_the_command_line_page_names_every_command_and_option(
    path: tuple[str, ...], command: click.Command
) -> None:
    page = COMMANDS_PAGE.read_text()
    section = _sections(page)[f"honeyguide {path[0]}"]
    name = "honeyguide " + " ".join(path)
    assert name in section, f"the section of {path[0]} does not name `{name}`"
    for option in sorted(_long_options(command)):
        if option in SHARED_OPTIONS:
            assert f"`{option}" in _sections(page)["Your application and the database"]
        else:
            assert f"`{option}`" in section, f"the section of {path[0]} does not explain {option} of `{name}`"


def test_the_command_line_page_names_no_option_that_does_not_exist() -> None:
    known = {"--help", "--version"}
    for _, command in LEAVES:
        known |= _long_options(command)
    named = set(OPTION.findall(COMMANDS_PAGE.read_text()))
    assert named <= known, f"docs/guides/commands.md names options no command has: {sorted(named - known)}"


def test_the_diagrams_are_what_their_script_draws(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("diagrams", ROOT / "scripts" / "diagrams.py")
    assert spec is not None
    assert spec.loader is not None
    diagrams = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "diagrams", diagrams)  # dataclasses look their module up
    spec.loader.exec_module(diagrams)
    for diagram in diagrams.DIAGRAMS:
        path = diagrams.OUT / f"{diagram.name}.svg"
        assert path.read_text(encoding="utf-8") == diagrams.render(diagram), (
            f"{path.relative_to(ROOT)} is out of date: run python scripts/diagrams.py"
        )


def test_the_published_report_pages_are_what_the_viewer_writes(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("reports", ROOT / "scripts" / "reports.py")
    assert spec is not None
    assert spec.loader is not None
    reports = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reports)
    for page in reports.write_reports(tmp_path):
        published = reports.REPORTS / page.name
        assert published.read_bytes() == page.read_bytes(), (
            f"{published.relative_to(ROOT)} is out of date: run python scripts/reports.py"
        )


def _docs_site() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docs_site", ROOT / "scripts" / "docs_site.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _page(path: Path, text: str = "<html>page</html>") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_old_addresses_lead_to_the_same_page_of_the_latest_release(tmp_path: Path) -> None:
    """The site's pages lived at its root before it had versions, and links to them are out there."""
    versions = [
        {"version": "dev", "title": "dev (unreleased)", "aliases": []},
        {"version": "0.1", "title": "0.1", "aliases": ["latest"]},
    ]
    (tmp_path / "versions.json").write_text(json.dumps(versions), encoding="utf-8")
    root_index = _page(tmp_path / "index.html", "mike's redirect to latest/")
    for folder in ("dev", "0.1", "latest"):
        _page(tmp_path / folder / "index.html")
        _page(tmp_path / folder / "status" / "index.html")
        _page(tmp_path / folder / "reports" / "run.html")
        _page(tmp_path / folder / "404.html")
    before = {path: path.read_text() for path in tmp_path.rglob("*") if path.is_file()}

    written = _docs_site().add_redirects(tmp_path, "/honeyguide/")

    assert sorted(path.relative_to(tmp_path).as_posix() for path in written) == [
        "404.html",
        "reports/run.html",
        "status/index.html",
    ]
    assert all(path.read_text() == text for path, text in before.items()), "a page that was there changed"
    assert root_index.read_text() == "mike's redirect to latest/"
    status = (tmp_path / "status" / "index.html").read_text()
    assert 'url=../latest/status/"' in status and 'location.replace("../latest/status/"' in status
    assert 'url=../latest/reports/run.html"' in (tmp_path / "reports" / "run.html").read_text()
    not_found = (tmp_path / "404.html").read_text()
    assert 'base = "/honeyguide/"' in not_found and '["0.1", "dev", "latest"]' in not_found


def test_before_a_release_old_addresses_lead_to_dev(tmp_path: Path) -> None:
    (tmp_path / "versions.json").write_text(
        json.dumps([{"version": "dev", "title": "dev", "aliases": []}]), encoding="utf-8"
    )
    _page(tmp_path / "dev" / "status" / "index.html")

    _docs_site().add_redirects(tmp_path, "/honeyguide/")

    assert 'url=../dev/status/"' in (tmp_path / "status" / "index.html").read_text()


def test_the_site_has_a_version_menu_and_a_banner_for_other_versions() -> None:
    config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    assert "provider: mike" in config and "default: latest" in config and "custom_dir: overrides" in config
    assert "{% block outdated %}" in (ROOT / "overrides" / "main.html").read_text(encoding="utf-8")
