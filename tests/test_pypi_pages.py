"""The pages PyPI shows for the seven packages: each package's README and project links.

PyPI renders a package's README.md on its own, away from the repository, so a relative
link or image there is broken. The page of a release cannot be changed after the upload,
so these tests check what a release would show: the links are absolute and lead to pages
that exist, the programs on the pages run, and the umbrella page names the version.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = sorted(path.parent for path in ROOT.glob("packages/*/pyproject.toml"))
UMBRELLA = ROOT / "packages" / "honeyguide"
SITE = "https://agncrow.github.io/honeyguide/"
REPO = "https://github.com/agncrow/honeyguide"
LOGO = "https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg"

_FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_ATTRIBUTE = re.compile(r'\b(?:src|href)="([^"]+)"')


def readme(package: Path) -> str:
    return (package / "README.md").read_text(encoding="utf-8")


def project(package: Path) -> dict[str, Any]:
    data: dict[str, Any] = tomllib.loads((package / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]


def links(markdown: str) -> list[str]:
    """The targets of the links and images in the prose, leaving code blocks out."""
    prose = _FENCE.sub("", markdown)
    return _LINK.findall(prose) + _ATTRIBUTE.findall(prose)


def docs_page(url: str) -> Path | None:
    """The page in docs/ that a URL on the documentation site is built from."""
    path = url.removeprefix(SITE).split("#", 1)[0].strip("/")
    docs = ROOT / "docs"
    candidates = [docs / "index.md"] if not path else [docs / f"{path}.md", docs / path / "index.md"]
    return next((page for page in candidates if page.is_file()), None)


def test_every_part_carries_its_types() -> None:
    """PyPI lists the packages as typed. ``honeyguide`` is a namespace, so each part of it needs a
    marker of its own. Without one a type checker takes everything in the part for ``Any``."""
    parts = {path.parent for path in ROOT.glob("packages/*/src/honeyguide/*/__init__.py")}
    assert {part.name for part in parts} >= {"core", "runtime", "server", "cli"}
    assert [str(part) for part in sorted(parts) if not (part / "py.typed").is_file()] == []


def test_every_package_has_a_page() -> None:
    assert {package.name for package in PACKAGES} == {
        "honeyguide",
        "honeyguide-core",
        "honeyguide-runtime",
        "honeyguide-actions",
        "honeyguide-context",
        "honeyguide-routing",
        "honeyguide-evals",
    }


@pytest.mark.parametrize("package", PACKAGES, ids=lambda package: package.name)
def test_the_page_starts_with_the_logo(package: Path) -> None:
    assert f'<img src="{LOGO}"' in readme(package).splitlines()[0]
    assert (ROOT / LOGO.split("/main/", 1)[1]).is_file()


@pytest.mark.parametrize("package", PACKAGES, ids=lambda package: package.name)
def test_every_link_on_the_page_is_absolute(package: Path) -> None:
    relative = [link for link in links(readme(package)) if not link.startswith(("https://", "#"))]
    assert relative == [], "PyPI cannot follow a relative link"


@pytest.mark.parametrize("package", PACKAGES, ids=lambda package: package.name)
def test_links_to_the_documentation_lead_to_a_page(package: Path) -> None:
    urls = [*links(readme(package)), *project(package)["urls"].values()]
    missing = [url for url in urls if url.startswith(SITE) and docs_page(url) is None]
    assert missing == []


@pytest.mark.parametrize("package", PACKAGES, ids=lambda package: package.name)
def test_the_project_links(package: Path) -> None:
    urls = project(package)["urls"]
    source = REPO if package == UMBRELLA else f"{REPO}/tree/main/packages/{package.name}"
    assert urls["Homepage"] == SITE
    assert urls["Documentation"].startswith(SITE)
    assert urls["Source"] == source
    assert urls["Changelog"] == f"{SITE}project/changelog/"
    assert urls["Issues"] == f"{REPO}/issues"
    assert urls["Security"] == f"{REPO}/security/policy"
    assert (ROOT / "SECURITY.md").is_file()
    # PyPI marks a link as verified when it points into the repository that published the
    # release through trusted publishing, or into that repository's Pages site.
    assert all(url.startswith((SITE, REPO)) for url in urls.values())


# The pages that show a complete program, and what the program prints.
PROGRAMS = {
    "honeyguide-core": [],
    "honeyguide-runtime": ["waiting", "completed {'order_id': 'A-100', 'total': 42.5, 'approved': True}"],
    "honeyguide-actions": [
        "succeeded",
        "succeeded",
        "update Lead/L1 (OwnerId: None -> 'u1')",
        "proposed -> validated -> previewed -> decided -> ready -> reserved -> executing -> written -> verified",
        "1",
    ],
}


@pytest.mark.parametrize("name", list(PROGRAMS))
def test_the_program_on_the_page_runs(name: str, tmp_path: Path) -> None:
    code = readme(ROOT / "packages" / name).split("```python\n", 1)[1].split("```", 1)[0]
    script = tmp_path / "page.py"
    script.write_text(code)
    # A database named in the environment would replace the SQLite file the program opens.
    env = {key: value for key, value in os.environ.items() if key != "HONEYGUIDE_DATABASE_URL"}
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == PROGRAMS[name]


def test_the_package_pages_list_the_same_packages() -> None:
    footers = {
        readme(package).split("## Part of Honeyguide", 1)[1] for package in PACKAGES if package != UMBRELLA
    }
    assert len(footers) == 1


def test_the_umbrella_page_places_honeyguide_as_the_readme_does() -> None:
    def section(text: str) -> str:
        return text.split("## Where Honeyguide fits\n", 1)[1].split("\n## ", 1)[0]

    assert section(readme(UMBRELLA)) == section((ROOT / "README.md").read_text(encoding="utf-8"))


@pytest.mark.parametrize("page", [UMBRELLA / "README.md", ROOT / "README.md"], ids=["pypi", "github"])
def test_the_readme_names_the_version_of_the_packages(page: Path) -> None:
    version = project(UMBRELLA)["version"]
    assert f"Version {version} is an early release" in page.read_text(encoding="utf-8")
