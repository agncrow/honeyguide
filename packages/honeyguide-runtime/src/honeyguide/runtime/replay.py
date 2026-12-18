"""Replay: run workflow code again against a recorded trace.

A trace holds the result of every call a run made. Replaying a run means executing the
same graph again and serving those calls from the recording instead of making them, which
gives three tools:

* **Recorded replay** serves every call from the recording. Nothing touches a model or a
  target system, so it is fast, free and deterministic. If the code asks for a call that
  is not in the recording, the replay has *diverged*, and that is reported with the exact
  call. This is the regression test for workflow code.
* **Partial replay** serves the first ``until`` calls from the recording and runs the rest
  live. Use it to re-run only the tail of a long run.
* **Fork** replaces the result of one call and runs live from there: "what would have
  happened if the model had answered differently here?"

Serving only some kinds of call from the recording (for example tools and lookups, but not
models) re-runs a recorded case against a different model with the same evidence.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from honeyguide.core.errors import ReplayDivergenceError
from honeyguide.core.trace import CallView, Trace, visit_sort_key

__all__ = ["RecordedReplay", "ReplayHit", "ReplaySource", "ReplayStats"]


@dataclass(frozen=True)
class ReplayHit:
    """A call result served by a replay source."""

    status: Literal["completed", "failed"]
    output: Any = None
    error: Mapping[str, Any] | None = None
    source: Literal["recording", "override"] = "recording"


class ReplaySource(Protocol):
    """Decides, for each call a replayed run makes, whether to serve it from a recording."""

    def lookup(self, *, visit: str, call: int, kind: str, name: str, input_hash: str) -> ReplayHit | None:
        """Return the recorded result, ``None`` to run the call live, or raise on divergence."""
        ...


@dataclass
class ReplayStats:
    served: int = 0
    overridden: int = 0
    live: int = 0
    diverged_at: str | None = None
    """``visit#call`` of the first call that was not in the recording as expected."""
    divergence: str | None = None
    """Human-readable description of the first divergence."""
    live_calls: list[str] = field(default_factory=list)


class RecordedReplay:
    """Serves calls from a recorded :class:`~honeyguide.core.trace.Trace`.

    ``until``
        Serve only the first ``until`` calls of the recording (in canonical order) and run
        later calls live. ``None`` serves all of them.
    ``overrides``
        Results to substitute, keyed by ``"visit#call"`` or by the call's position in
        canonical order. The first overridden call is the fork point: calls after it run
        live unless ``continue_after_fork`` is set.
    ``kinds``
        Serve only these call kinds from the recording (for example ``{"tool", "lookup"}``).
    ``match``
        ``"strict"`` requires the same call with the same input. ``"position"`` requires
        only the same kind and name at the same position, which tolerates prompt changes.
    ``on_miss``
        What to do when the code makes a call the recording cannot serve: ``"error"`` raises
        :class:`ReplayDivergenceError`, ``"live"`` runs the call for real.
    """

    def __init__(
        self,
        trace: Trace,
        *,
        until: int | None = None,
        overrides: Mapping[str | int, Any] | None = None,
        kinds: Collection[str] | None = None,
        match: Literal["strict", "position"] = "strict",
        on_miss: Literal["error", "live"] = "error",
        continue_after_fork: bool = False,
    ) -> None:
        self.trace = trace
        self.until = until
        self.kinds = frozenset(kinds) if kinds is not None else None
        self.match = match
        self.on_miss = on_miss
        self.continue_after_fork = continue_after_fork
        self.stats = ReplayStats()

        ordered = trace.ordered_calls()
        self._calls: dict[str, CallView] = {call.key: call for call in ordered}
        self._position: dict[str, int] = {call.key: index for index, call in enumerate(ordered)}
        self._overrides: dict[str, Any] = {}
        for key, value in (overrides or {}).items():
            if isinstance(key, int):
                if not 0 <= key < len(ordered):
                    raise ValueError(
                        f"override position {key} is outside the recording (0..{len(ordered) - 1})"
                    )
                self._overrides[ordered[key].key] = value
            else:
                if key not in self._calls:
                    raise ValueError(f"override key {key!r} is not a call in the recording")
                self._overrides[key] = value
        self._fork_position: int | None = (
            min(self._position[key] for key in self._overrides) if self._overrides else None
        )

    # -- helpers ------------------------------------------------------------------------

    def _after_cutoff(self, visit: str, call: int) -> bool:
        """True if this call lies after the point up to which the recording is served."""
        key = f"{visit}#{call}"
        position = self._position.get(key)
        if position is None:
            # A call the recording never made. Place it by its visit: it is "after" the
            # cutoff if any cutoff applies and its visit sorts after the cutoff call.
            return self._cutoff_passed(visit, call)
        if self.until is not None and position >= self.until:
            return True
        return (
            self._fork_position is not None
            and not self.continue_after_fork
            and position > self._fork_position
        )

    def _cutoff_passed(self, visit: str, call: int) -> bool:
        cutoffs = [c for c in (self.until, self._fork_position) if c is not None]
        if not cutoffs:
            return False
        ordered = sorted(self._position, key=self._position.__getitem__)
        cutoff = min(cutoffs)
        if cutoff >= len(ordered):
            return True
        boundary = self._calls[ordered[cutoff]]
        return (visit_sort_key(visit), call) >= (visit_sort_key(boundary.visit), boundary.call)

    def _miss(self, visit: str, call: int, kind: str, name: str, expected: CallView | None, why: str) -> None:
        key = f"{visit}#{call}"
        actual = f"{kind}:{name}"
        wanted = f"{expected.kind}:{expected.name}" if expected is not None else "(no call)"
        if self.stats.diverged_at is None:
            self.stats.diverged_at = key
            self.stats.divergence = f"{key}: the code called {actual}, the recording has {wanted} ({why})"
        if self.on_miss == "error":
            raise ReplayDivergenceError(
                f"replay diverged at {key}: the code called {actual} but the recording has {wanted} ({why})",
                visit=visit,
                call_seq=call,
                expected=wanted,
                actual=actual,
            )

    # -- the protocol ---------------------------------------------------------------------

    def lookup(self, *, visit: str, call: int, kind: str, name: str, input_hash: str) -> ReplayHit | None:
        key = f"{visit}#{call}"
        if key in self._overrides:
            self.stats.overridden += 1
            return ReplayHit(status="completed", output=self._overrides[key], source="override")

        if self._after_cutoff(visit, call) or (self.kinds is not None and kind not in self.kinds):
            self.stats.live += 1
            self.stats.live_calls.append(key)
            return None

        recorded = self._calls.get(key)
        if recorded is None:
            self._miss(visit, call, kind, name, None, "the recording has no call at this position")
        elif (recorded.kind, recorded.name) != (kind, name):
            self._miss(visit, call, kind, name, recorded, "a different call was recorded here")
        elif self.match == "strict" and recorded.input_hash != input_hash:
            self._miss(visit, call, kind, name, recorded, "the call was made with different input")
        elif recorded.status == "completed":
            self.stats.served += 1
            return ReplayHit(status="completed", output=recorded.output)
        elif recorded.status == "failed":
            self.stats.served += 1
            return ReplayHit(status="failed", error=recorded.error or {})
        else:
            self._miss(visit, call, kind, name, recorded, "the recorded call never finished")

        self.stats.live += 1
        self.stats.live_calls.append(key)
        return None
