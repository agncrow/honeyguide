"""The documentation includes code from the examples. These tests keep the includes intact.

A page pulls a file, or a named section of one, into a code block with a snippet marker::

    --8 < --"examples/quickstart/first_workflow.py:workflow"

A marker that is slightly wrong is not an error for the site generator: the page is built
and shows the marker instead of the code. So the markers are checked here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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
