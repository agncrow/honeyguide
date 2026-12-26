"""The graph registry: which workflow versions this process can execute.

A run is pinned to the workflow version it started with. A worker executes a run only if
it has that exact version registered, so deploying new code never changes the path of a
run that is already in flight. Old versions stay registered until their runs have drained
or have been migrated explicitly.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from honeyguide.core.errors import ConfigurationError, VersionUnavailableError
from honeyguide.core.graph import CompiledGraph, Graph

__all__ = ["GraphRegistry"]


def _version_key(version: str) -> tuple[tuple[int, int | str], ...]:
    """Order versions so that ``10`` sorts after ``9`` and ``1.10`` after ``1.9``."""
    parts: list[tuple[int, int | str]] = []
    for part in version.replace("-", ".").split("."):
        parts.append((0, int(part)) if part.isdigit() else (1, part))
    return tuple(parts)


class GraphRegistry:
    """Compiled graphs by name and version."""

    def __init__(self) -> None:
        self._graphs: dict[str, dict[str, CompiledGraph[Any]]] = {}
        self._default: dict[str, str] = {}
        self._chosen: set[str] = set()
        """Workflows whose default version was chosen with ``default=True``."""

    def register(
        self, graph: Graph[Any] | CompiledGraph[Any], *, default: bool | None = None
    ) -> CompiledGraph[Any]:
        """Register a graph version.

        New runs start on the default version of a workflow. By default that is the highest
        registered version; pass ``default=True`` or ``default=False`` to choose explicitly
        (for example to keep new runs on the old version while a new one is being tested).
        A version chosen with ``default=True`` stays the default, whatever is registered after
        it, until another one is chosen.
        """
        compiled = graph.compile() if isinstance(graph, Graph) else graph
        versions = self._graphs.setdefault(compiled.name, {})
        existing = versions.get(compiled.version)
        if existing is not None and existing.code_hash != compiled.code_hash:
            raise ConfigurationError(
                f"workflow {compiled.name!r} version {compiled.version!r} is already registered with "
                "different code; give the changed graph a new version"
            )
        versions[compiled.version] = compiled
        if default is True:
            self._default[compiled.name] = compiled.version
            self._chosen.add(compiled.name)
        elif default is None and compiled.name not in self._chosen:
            current = self._default.get(compiled.name)
            if current is None or _version_key(compiled.version) >= _version_key(current):
                self._default[compiled.name] = compiled.version
        elif compiled.name not in self._default:
            self._default[compiled.name] = compiled.version
        return compiled

    def get(self, workflow: str, version: str | None = None) -> CompiledGraph[Any]:
        """The graph for a workflow version (the default version when ``version`` is ``None``)."""
        versions = self._graphs.get(workflow)
        if not versions:
            raise VersionUnavailableError(f"workflow {workflow!r} is not registered in this process")
        wanted = version if version is not None else self._default[workflow]
        graph = versions.get(wanted)
        if graph is None:
            raise VersionUnavailableError(
                f"workflow {workflow!r} version {wanted!r} is not registered in this process "
                f"(registered: {sorted(versions, key=_version_key)})"
            )
        return graph

    def has(self, workflow: str, version: str | None = None) -> bool:
        versions = self._graphs.get(workflow)
        if not versions:
            return False
        return version is None or version in versions

    def default_version(self, workflow: str) -> str:
        if workflow not in self._default:
            raise VersionUnavailableError(f"workflow {workflow!r} is not registered in this process")
        return self._default[workflow]

    def versions(self, workflow: str) -> list[str]:
        return sorted(self._graphs.get(workflow, {}), key=_version_key)

    def workflows(self) -> list[str]:
        return sorted(self._graphs)

    def __iter__(self) -> Iterator[CompiledGraph[Any]]:
        for versions in self._graphs.values():
            yield from versions.values()

    def __len__(self) -> int:
        return sum(len(versions) for versions in self._graphs.values())
