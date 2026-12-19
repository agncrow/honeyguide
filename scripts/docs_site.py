"""Put the versioned documentation together for GitHub Pages.

mike keeps every version of the documentation in a folder of the ``gh-pages`` branch:
``0.1/`` for a release, ``dev/`` for the code on ``main``, and a copy named ``latest/`` of
the newest release. Before the documentation had versions, every page lived at the root
of the site, and links to those addresses are in package pages on PyPI, in the article
about Honeyguide and elsewhere. So this script adds, at each old address, a small page
that sends the reader on to the same page of the default version, and a ``404.html``
that does the same for any other address outside a version.

The pages are written into the folder that is deployed, never into the branch, so they
always follow the pages of the current default version::

    python scripts/docs_site.py <folder holding the gh-pages branch> --base /honeyguide/
"""

from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path

REDIRECT = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Honeyguide documentation</title>
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="0; url={href}">
<script>location.replace({href_js} + location.hash);</script>
</head>
<body>
<p>This page has moved to <a href="{href}">{href}</a>.</p>
</body>
</html>
"""

NOT_FOUND = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Page not found - Honeyguide documentation</title>
<meta name="robots" content="noindex">
<script>
(function () {{
  var base = {base_js}, versions = {versions_js}, target = {target_js};
  var path = location.pathname;
  if (path.indexOf(base) !== 0) return;
  var rest = path.slice(base.length);
  if (versions.indexOf(rest.split("/")[0]) >= 0) return;
  location.replace(base + target + "/" + rest + location.search + location.hash);
}})();
</script>
</head>
<body>
<h1>Page not found</h1>
<p>There is no page at this address. <a href="{base}">Go to the Honeyguide documentation</a>.</p>
</body>
</html>
"""


def default_version(site: Path) -> tuple[str, list[str]]:
    """The folder that old addresses lead to, and the names of all version folders."""
    entries = json.loads((site / "versions.json").read_text(encoding="utf-8"))
    names = [name for entry in entries for name in (entry["version"], *entry.get("aliases", []))]
    for entry in entries:
        if "latest" in entry.get("aliases", []) and (site / "latest").is_dir():
            return "latest", names
    for entry in entries:
        if (site / entry["version"]).is_dir():
            return str(entry["version"]), names
    raise SystemExit(f"{site} has no version folder")


def address(page: Path) -> str:
    """The address of a built page, as a link to it is written: a folder for ``index.html``."""
    return page.parent.as_posix() + "/" if page.name == "index.html" else page.as_posix()


def add_redirects(site: Path, base: str) -> list[Path]:
    """Write the pages at the old addresses and ``404.html``. Returns what was written."""
    target, names = default_version(site)
    written: list[Path] = []
    for page in sorted((site / target).rglob("*.html")):
        relative = page.relative_to(site / target)
        if relative.parts[0] in names or relative.as_posix() == "404.html":
            continue
        old = site / relative
        if old.exists():
            continue  # the root index.html of mike, a version folder, or a file that is there already
        href = os.path.relpath(site / target / address(relative), old.parent)
        if address(relative).endswith("/"):
            href = href.rstrip("/") + "/"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(
            REDIRECT.format(href=html.escape(href, quote=True), href_js=json.dumps(href)), encoding="utf-8"
        )
        written.append(old)
    not_found = site / "404.html"
    if not not_found.exists():
        not_found.write_text(
            NOT_FOUND.format(
                base=html.escape(base, quote=True),
                base_js=json.dumps(base),
                versions_js=json.dumps(sorted(set(names))),
                target_js=json.dumps(target),
            ),
            encoding="utf-8",
        )
        written.append(not_found)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("site", type=Path, help="the folder that holds the gh-pages branch")
    parser.add_argument("--base", default="/honeyguide/", help="the path of the site on its host")
    arguments = parser.parse_args()
    base = "/" + arguments.base.strip("/") + "/"
    written = add_redirects(arguments.site, base)
    print(f"wrote {len(written)} pages that lead to the default version")


if __name__ == "__main__":
    main()
