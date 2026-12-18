"""A Griffe extension that turns the reStructuredText habits in docstrings into Markdown.

Honeyguide's docstrings use a few reStructuredText forms: roles such as
``:class:`~honeyguide.core.graph.Graph```, and literal blocks introduced by ``::``. The
documentation site renders docstrings as Markdown, where those forms would show up as
plain text. This extension rewrites them while the API reference is built:

* a role becomes inline code, shortened to its last name when it starts with ``~``;
* a literal block becomes a fenced code block, highlighted as Python when it parses.

It is used only by the documentation build (see ``mkdocs.yml``).
"""

from __future__ import annotations

import ast
import re
import textwrap
from typing import Any

import griffe

_ROLE = re.compile(r":(?:py:)?(class|meth|func|attr|mod|exc|data|obj):`([^`]+)`")
_TITLED = re.compile(r"^(?P<title>.*?)\s*<(?P<target>[^>]+)>$")


def _role(match: re.Match[str]) -> str:
    kind, body = match.group(1), match.group(2).strip()
    titled = _TITLED.match(body)
    if titled:
        name = titled.group("title")
    elif body.startswith("~"):
        name = body[1:].rsplit(".", 1)[-1]
    else:
        name = body
    if kind in ("meth", "func") and not name.endswith(")"):
        name += "()"
    return f"`{name}`"


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _language(code: str) -> str:
    try:
        ast.parse(code)
    except SyntaxError:
        return "text"
    return "python"


def _literal_blocks(text: str) -> str:
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.rstrip().endswith("::"):
            out.append(line)
            i += 1
            continue
        base = _indent(line)
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j >= len(lines) or _indent(lines[j]) <= base:
            out.append(line)  # "::" that introduces nothing: leave it alone
            i += 1
            continue
        end = j
        while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > base):
            end += 1
        block = lines[j:end]
        while block and not block[-1].strip():
            block.pop()
        code = textwrap.dedent("\n".join(block))

        head = line.rstrip()[:-2].rstrip()
        if head.strip():
            out.append(head + ":")
        pad = " " * base
        out.append("")
        out.append(f"{pad}```{_language(code)}")
        out.extend(pad + code_line if code_line else "" for code_line in code.split("\n"))
        out.append(f"{pad}```")
        out.append("")
        i = end
    return "\n".join(out)


def to_markdown(text: str) -> str:
    """Convert the reStructuredText forms used in Honeyguide docstrings to Markdown."""
    return _literal_blocks(_ROLE.sub(_role, text))


class RstToMarkdown(griffe.Extension):
    """Rewrites every docstring once the object tree is complete."""

    def on_object(self, *, obj: griffe.Object, **kwargs: Any) -> None:
        if obj.docstring is not None:
            obj.docstring.value = to_markdown(obj.docstring.value)
