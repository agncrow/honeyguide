"""Helpers for the release workflow.

``python scripts/release.py version`` prints the version of the packages. It fails if
the packages do not all carry the same version, or if one of them pins another at a
different version: the seven packages are released together.

``python scripts/release.py notes 0.1.0`` prints the section of ``CHANGELOG.md`` for that
version, which becomes the text of the GitHub release. It fails if there is none.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_PIN = re.compile(r"^(honeyguide(?:-[a-z]+)?)(?:\[[^\]]*\])?==(.+)$")


def version() -> str:
    """The one version every package carries."""
    versions: dict[str, str] = {}
    pins: list[tuple[str, str, str]] = []
    for path in sorted(ROOT.glob("packages/*/pyproject.toml")):
        project = tomllib.loads(path.read_text(encoding="utf-8"))["project"]
        versions[project["name"]] = project["version"]
        requirements = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        for requirement in requirements:
            pin = _PIN.match(requirement.replace(" ", ""))
            if pin:
                pins.append((project["name"], pin.group(1), pin.group(2)))
    if not versions:
        raise SystemExit("no packages found under packages/")
    if len(set(versions.values())) != 1:
        raise SystemExit(f"the packages carry different versions: {versions}")
    (found,) = set(versions.values())
    for package, dependency, pinned in pins:
        if pinned != found:
            raise SystemExit(f"{package} pins {dependency} at {pinned}, but the packages are version {found}")
    return found


def notes(wanted: str) -> str:
    """The section of the changelog for one version, without its heading."""
    lines = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    heading = re.compile(r"^## \[?" + re.escape(wanted) + r"\]?(\s|$)")
    section: list[str] | None = None
    for line in lines:
        if line.startswith("## "):
            if section is not None:
                break
            if heading.match(line):
                section = []
            continue
        if section is not None:
            section.append(line)
    if section is None:
        raise SystemExit(f"CHANGELOG.md has no section for version {wanted}")
    text = "\n".join(section).strip()
    if not text:
        raise SystemExit(f"the section of CHANGELOG.md for version {wanted} is empty")
    return text


def main(arguments: list[str]) -> None:
    match arguments:
        case ["version"]:
            print(version())
        case ["notes", wanted]:
            print(notes(wanted))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
