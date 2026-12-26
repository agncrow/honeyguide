"""Procedural memory: playbooks, policies and guidance that are released like code.

A playbook is a text file in the application's repository. It is loaded when the process
starts, carries a version, and is the only kind of memory with ``system`` trust, because
it reaches production through code review and not through an agent or an inbox.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.ids import short_hash
from honeyguide.core.provenance import Provenance, TrustLevel

from .text import Bm25, content_words, tokenize

__all__ = ["Playbook", "Playbooks"]

_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n?", re.DOTALL)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-/]*$")


class Playbook(BaseModel):
    """One versioned piece of guidance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    text: str = Field(min_length=1)
    version: str = ""
    """The release of this playbook. Defaults to a short hash of the text."""
    title: str = ""
    tags: tuple[str, ...] = ()
    tenants: tuple[str, ...] = ()
    """Tenants that may read the playbook. Empty means every tenant."""

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _NAME.match(value):
            raise ValueError(f"invalid playbook name {value!r}: use letters, digits, '_', '-', '.' and '/'")
        return value

    @model_validator(mode="before")
    @classmethod
    def _default_version(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("version") and isinstance(data.get("text"), str):
            return {**data, "version": short_hash(data["text"], 8)}
        return data

    @property
    def id(self) -> str:
        return f"playbook:{self.name}@{self.version}"

    @property
    def provenance(self) -> Provenance:
        return Provenance.single(self.id, TrustLevel.SYSTEM)

    def visible_to(self, tenant_id: str) -> bool:
        return not self.tenants or tenant_id in self.tenants


def _parse(name: str, raw: str) -> Playbook:
    """Read a playbook file: an optional ``---`` header of ``key: value`` lines, then the text."""
    fields: dict[str, str] = {}
    body = raw
    match = _FRONT_MATTER.match(raw)
    if match is not None:
        body = raw[match.end() :]
        for line in match.group(1).splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition(":")
            if not separator:
                raise ConfigurationError(f"playbook {name!r}: header line {line!r} is not 'key: value'")
            fields[key.strip().lower()] = value.strip().strip("\"'")
    unknown = set(fields) - {"name", "version", "title", "tags", "tenants"}
    if unknown:
        raise ConfigurationError(f"playbook {name!r}: unknown header fields {sorted(unknown)}")

    def as_tuple(value: str) -> tuple[str, ...]:
        parts = (part.strip().strip("\"'") for part in value.strip("[]").split(","))
        return tuple(part for part in parts if part)

    text = body.strip()
    if not text:
        raise ConfigurationError(f"playbook {name!r} is empty")
    return Playbook(
        name=fields.get("name", name),
        text=text,
        version=fields.get("version", ""),
        title=fields.get("title", ""),
        tags=as_tuple(fields.get("tags", "")),
        tenants=as_tuple(fields.get("tenants", "")),
    )


class Playbooks:
    """The playbooks one process knows about.

    ::

        playbooks = Playbooks.from_directory("playbooks")
        memory = Memory(db, playbooks=playbooks)
    """

    def __init__(self, playbooks: Iterable[Playbook] = ()) -> None:
        self._items: dict[str, Playbook] = {}
        for playbook in playbooks:
            self.add(playbook)

    @classmethod
    def from_directory(cls, path: str | Path, *, pattern: str = "**/*.md") -> Playbooks:
        """Load every file under ``path`` that matches ``pattern``.

        The name of a playbook is its path below ``path`` without the extension, unless the
        file's header names it. Two files with the same name are an error.
        """
        root = Path(path)
        if not root.is_dir():
            raise ConfigurationError(f"playbook directory {str(root)!r} does not exist")
        loaded = cls()
        for file in sorted(root.glob(pattern)):
            if not file.is_file():
                continue
            name = file.relative_to(root).with_suffix("").as_posix()
            try:
                raw = file.read_text(encoding="utf-8-sig")  # without the mark some editors put first
            except UnicodeDecodeError as exc:
                raise ConfigurationError(f"playbook {name!r} is not UTF-8 text: {exc}") from exc
            loaded.add(_parse(name, raw))
        return loaded

    def add(self, playbook: Playbook) -> None:
        """Register a playbook. A second playbook with the same name is refused."""
        if playbook.name in self._items:
            raise ConfigurationError(f"playbook {playbook.name!r} is defined twice")
        self._items[playbook.name] = playbook

    def get(self, name: str, *, tenant_id: str | None = None) -> Playbook:
        """Return the playbook called ``name``. Raises ``NotFoundError`` when the tenant may not read it."""
        playbook = self._items.get(name)
        if playbook is None or (tenant_id is not None and not playbook.visible_to(tenant_id)):
            raise NotFoundError(f"no playbook named {name!r}")
        return playbook

    def names(self) -> list[str]:
        return sorted(self._items)

    def __iter__(self) -> Iterator[Playbook]:
        return iter(self._items[name] for name in sorted(self._items))

    def __len__(self) -> int:
        return len(self._items)

    def search(
        self, text: str, *, tenant_id: str, limit: int = 8, name: str | None = None, tag: str | None = None
    ) -> list[tuple[Playbook, float]]:
        """Rank the playbooks a tenant may read against ``text`` by keyword.

        Function words in ``text`` are ignored. With empty ``text`` the matching playbooks
        come back in name order with score 0.
        """
        visible = [
            playbook
            for playbook in self
            if playbook.visible_to(tenant_id)
            and (name is None or playbook.name == name)
            and (tag is None or tag in playbook.tags)
        ]
        terms = content_words(tokenize(text))
        if not terms:
            return [(playbook, 0.0) for playbook in visible[:limit]]
        documents = [
            tokenize(f"{playbook.title} {playbook.name} {' '.join(playbook.tags)} {playbook.text}")
            for playbook in visible
        ]
        scores = Bm25(documents).scores(terms)
        ranked = sorted(
            ((playbook, score) for playbook, score in zip(visible, scores, strict=True) if score > 0.0),
            key=lambda pair: (-pair[1], pair[0].name),
        )
        return ranked[:limit]
