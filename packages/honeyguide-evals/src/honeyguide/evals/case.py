"""Eval cases and suites, in Python or in a YAML or JSON file.

A case names an input and says what a good run looks like: checks on the outcome and on
the trajectory. A suite is a list of cases that are run together, each several times.

::

    suite: support-desk
    runs: 10
    cases:
      - id: double-charge
        input: {text: "I was charged twice."}
        expect:
          - status: completed
          - output: {path: kind, equals: billing}
          - tool_called: lookup_invoice
          - no_write: crm.delete_record
            hard: true
          - max_cost_usd: 0.02
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from honeyguide.core.budget import Budget
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Principal, Scope
from honeyguide.core.trace import Trace

from .scoring import Scorer, make_scorer, scorer_entry

__all__ = ["EvalCase", "Suite", "load_suite", "save_suite"]

_MAX_FILE_NAME = 200
"""Most file systems take names of up to 255 bytes. What is left is for a number and an ending."""

ReplayMode = Literal["recorded", "evidence", "live"]
_REPLAY_MODES = ("recorded", "evidence", "live")
_CASE_KEYS = {
    "id",
    "description",
    "input",
    "expect",
    "scope",
    "tags",
    "fixtures",
    "events",
    "runs",
    "budget",
    "trace",
    "replay",
    "reference",
    "metadata",
}
_SUITE_KEYS = {
    "suite",
    "name",
    "description",
    "runs",
    "pass_mark",
    "scope",
    "target",
    "imports",
    "checks",
    "defaults",
    "cases",
    "metadata",
}
_DEFAULT_KEYS = {"scope", "tags", "fixtures", "events", "runs", "budget", "replay", "expect", "metadata"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]*$")


def _scope(value: Any, where: str) -> Scope | None:
    if value is None or isinstance(value, Scope):
        return value
    if isinstance(value, str):
        return Scope.system(value, "eval")
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{where}: scope must be a tenant id or a table")
    data = dict(value)
    if "principal" not in data:
        data["principal"] = Principal(id="eval", kind="service")
    try:
        return Scope.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError(f"{where}: scope is not valid: {exc.errors()[0]['msg']}") from exc


def _scorers(entries: Any, where: str) -> list[Scorer]:
    if entries is None:
        return []
    if isinstance(entries, Scorer | Mapping | str):
        entries = [entries]
    if not isinstance(entries, Iterable):
        raise ConfigurationError(f"{where} must be a list of checks")
    return [make_scorer(entry, where=f"{where}[{index}]") for index, entry in enumerate(entries)]


@dataclass
class EvalCase:
    """One input and what a good run on it looks like."""

    id: str
    """A name that is unique in the suite. Results and baselines are kept under it."""
    input: Any = field(default_factory=dict)
    """What the system under test is given: the input of a workflow run, the argument of a
    function, or the prompt of a model."""
    description: str = ""
    """What the case is about, for the report."""
    expect: list[Scorer] = field(default_factory=list)
    """The checks. Entries of a suite file are accepted as well."""
    scope: Scope | None = None
    """The tenant and principal the run is made for. Defaults to the suite's scope."""
    tags: tuple[str, ...] = ()
    """Labels to select cases by."""
    fixtures: dict[str, Any] = field(default_factory=dict)
    """What the target sets up before the run: records, documents, scripted answers. The
    target decides what the keys mean."""
    events: list[dict[str, Any]] = field(default_factory=list)
    """What happens while a workflow run waits: signals, time passing, approvals."""
    runs: int | None = None
    """How often this case is run. Defaults to the suite's ``runs``."""
    budget: Budget | None = None
    """A budget for the workflow run."""
    trace: Trace | None = None
    """The recorded run this case was made from, if any."""
    replay: ReplayMode = "recorded"
    """How a recorded run is used. ``recorded`` answers every call from the recording,
    ``evidence`` answers tools, lookups and retrievals from it and asks the models again,
    ``live`` only reuses the input."""
    reference: Any = None
    """An answer that is known to be good, for judges that compare with one."""
    metadata: dict[str, Any] = field(default_factory=dict)
    """Anything else worth keeping with the case."""

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID.fullmatch(self.id):
            raise ConfigurationError(
                f"case id {self.id!r} is not valid: use letters, digits, '.', '_', ':' and '-'"
            )
        if self.runs is not None and (isinstance(self.runs, bool) or self.runs < 1):
            raise ConfigurationError(f"case {self.id}: runs must be at least 1")
        if self.replay not in _REPLAY_MODES:
            raise ConfigurationError(f"case {self.id}: replay must be one of {', '.join(_REPLAY_MODES)}")
        self.expect = _scorers(self.expect, f"case {self.id}: expect")
        self.scope = _scope(self.scope, f"case {self.id}")
        self.tags = tuple(str(tag) for tag in self.tags)
        self.fixtures = dict(self.fixtures)
        self.events = [dict(event) for event in self.events]
        if self.trace is not None and self.input in ({}, None):
            self.input = dict(self.trace.run.input)

    @classmethod
    def from_data(cls, data: Mapping[str, Any], *, base_dir: Path | None = None) -> EvalCase:
        """Build a case from its table in a suite file."""
        where = f"case {data.get('id', '?')}"
        unknown = sorted(set(data) - _CASE_KEYS)
        if unknown:
            raise ConfigurationError(f"{where}: unknown settings {', '.join(unknown)}")
        if "id" not in data:
            raise ConfigurationError("a case needs an id")
        values: dict[str, Any] = {key: data[key] for key in data if key not in ("trace", "budget")}
        values["id"] = str(data["id"])
        if "tags" in values and isinstance(values["tags"], str):
            values["tags"] = (values["tags"],)
        if data.get("budget") is not None:
            try:
                values["budget"] = Budget.model_validate(data["budget"])
            except ValidationError as exc:
                raise ConfigurationError(f"{where}: budget is not valid: {exc.errors()[0]['msg']}") from exc
        recorded = data.get("trace")
        if isinstance(recorded, str):
            path = (base_dir or Path()) / recorded
            try:
                values["trace"] = Trace.from_json(path.read_text(encoding="utf-8"))
            except OSError as exc:
                raise ConfigurationError(f"{where}: cannot read the trace {path}: {exc.strerror}") from exc
            except (ValueError, ValidationError) as exc:
                raise ConfigurationError(f"{where}: {path} is not a trace: {exc}") from exc
        elif isinstance(recorded, Mapping):
            try:
                values["trace"] = Trace.model_validate(recorded)
            except ValidationError as exc:
                raise ConfigurationError(
                    f"{where}: the trace is not valid: {exc.errors()[0]['msg']}"
                ) from exc
        elif isinstance(recorded, Trace):
            values["trace"] = recorded
        elif recorded is not None:
            raise ConfigurationError(f"{where}: trace must be a file name or a recorded trace")
        try:
            return cls(**values)
        except TypeError as exc:
            raise ConfigurationError(f"{where}: {exc}") from exc

    def scope_for(self, suite_scope: Scope | None = None) -> Scope:
        """The scope a run of this case is made with."""
        if self.scope is not None:
            return self.scope
        if self.trace is not None:
            run = self.trace.run
            return Scope(tenant_id=run.tenant_id, principal=run.principal, account_id=run.account_id)
        return suite_scope or Scope.system("eval", "eval")


@dataclass
class Suite:
    """Cases that are run and judged together."""

    name: str
    """The suite's name. Baselines and quality scores are kept under it."""
    cases: list[EvalCase] = field(default_factory=list)
    """The cases."""
    description: str = ""
    """What the suite covers, for the report."""
    runs: int = 1
    """How often each case is run. One run proves little about a system that does not
    always take the same path: five to twenty is usual."""
    pass_mark: float = 1.0
    """The weighted score an attempt needs to pass. 1.0 means every check at full marks."""
    checks: list[Scorer] = field(default_factory=list)
    """Checks that apply to every case, in addition to the case's own."""
    scope: Scope | None = None
    """The scope for cases that name none."""
    target: str | None = None
    """What to run, as ``module:attribute``, for the command line."""
    imports: tuple[str, ...] = ()
    """Modules a suite file imports before its checks are read: the ones that register
    scorers of your own."""
    metadata: dict[str, Any] = field(default_factory=dict)
    """Anything else worth keeping with the results."""

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ConfigurationError("a suite needs a name")
        if isinstance(self.runs, bool) or not isinstance(self.runs, int) or self.runs < 1:
            raise ConfigurationError(f"suite {self.name}: runs must be a whole number of at least 1")
        if not 0 < self.pass_mark <= 1:
            raise ConfigurationError(f"suite {self.name}: pass_mark must be above 0 and at most 1")
        self.cases = list(self.cases)
        self.imports = tuple(str(module) for module in self.imports)
        self.checks = _scorers(self.checks, f"suite {self.name}: checks")
        self.scope = _scope(self.scope, f"suite {self.name}")
        seen: set[str] = set()
        for case in self.cases:
            if case.id in seen:
                raise ConfigurationError(f"suite {self.name}: two cases are named {case.id}")
            seen.add(case.id)

    def case(self, case_id: str) -> EvalCase:
        """The case with this id."""
        for case in self.cases:
            if case.id == case_id:
                return case
        raise KeyError(case_id)

    def select(self, *, ids: Sequence[str] | None = None, tags: Sequence[str] | None = None) -> Suite:
        """A copy with only the cases that have one of the ids, or one of the tags."""
        if ids is not None:
            missing = sorted(set(ids) - {case.id for case in self.cases})
            if missing:
                raise ConfigurationError(f"suite {self.name} has no case named {', '.join(missing)}")
        chosen = [
            case
            for case in self.cases
            if (ids is None or case.id in ids) and (tags is None or set(tags) & set(case.tags))
        ]
        return replace(self, cases=chosen)

    def checks_for(self, case: EvalCase) -> list[Scorer]:
        """Every check that applies to a case: the suite's, then the case's own."""
        return [*self.checks, *case.expect]

    @classmethod
    def from_data(cls, data: Mapping[str, Any], *, base_dir: Path | None = None) -> Suite:
        """Build a suite from the table a suite file holds."""
        if not isinstance(data, Mapping):
            raise ConfigurationError("a suite file must hold a table")
        unknown = sorted(set(data) - _SUITE_KEYS)
        if unknown:
            raise ConfigurationError(f"unknown suite settings: {', '.join(unknown)}")
        name = data.get("suite") or data.get("name")
        if not name:
            raise ConfigurationError("a suite file needs a name under 'suite'")
        imports = _as_list(data.get("imports"))
        for module in imports:
            try:
                importlib.import_module(str(module))
            except ImportError as exc:
                raise ConfigurationError(f"suite {name}: cannot import {module}: {exc}") from exc
        defaults = data.get("defaults") or {}
        if not isinstance(defaults, Mapping):
            raise ConfigurationError(f"suite {name}: defaults must be a table")
        unknown = sorted(set(defaults) - _DEFAULT_KEYS)
        if unknown:
            raise ConfigurationError(f"suite {name}: unknown defaults {', '.join(unknown)}")
        entries = data.get("cases") or []
        if not isinstance(entries, list):
            raise ConfigurationError(f"suite {name}: cases must be a list")
        cases: list[EvalCase] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise ConfigurationError(f"suite {name}: every case must be a table")
            merged: dict[str, Any] = dict(entry)
            for key, value in defaults.items():
                if key == "expect":
                    merged["expect"] = [*_as_list(value), *_as_list(entry.get("expect"))]
                elif key in ("fixtures", "metadata") and isinstance(value, Mapping):
                    merged[key] = {**value, **(entry.get(key) or {})}
                elif key == "tags":
                    merged["tags"] = (*_as_list(value), *_as_list(entry.get("tags")))
                else:
                    merged.setdefault(key, value)
            cases.append(EvalCase.from_data(merged, base_dir=base_dir))
        try:
            return cls(
                name=str(name),
                cases=cases,
                description=str(data.get("description") or ""),
                runs=data.get("runs", 1),
                pass_mark=data.get("pass_mark", 1.0),
                checks=data.get("checks") or [],
                scope=data.get("scope"),
                target=str(data["target"]) if data.get("target") else None,
                imports=tuple(str(module) for module in imports),
                metadata=dict(data.get("metadata") or {}),
            )
        except TypeError as exc:
            raise ConfigurationError(f"suite {name}: {exc}") from exc

    def to_data(self, *, trace_dir: str = "traces") -> tuple[dict[str, Any], dict[str, Trace]]:
        """The table for a suite file, and the traces to save next to it.

        A recorded trace is not written into the table. The table names a file under
        ``trace_dir`` for it, and the second return value maps those file names to the
        traces. Checks that were built from Python functions cannot be written to a file.
        """
        traces: dict[str, Trace] = {}
        data: dict[str, Any] = {"suite": self.name}
        if self.description:
            data["description"] = self.description
        data["runs"] = self.runs
        if self.pass_mark != 1.0:
            data["pass_mark"] = self.pass_mark
        if self.scope is not None:
            data["scope"] = _scope_data(self.scope)
        if self.target:
            data["target"] = self.target
        if self.imports:
            data["imports"] = list(self.imports)
        if self.checks:
            data["checks"] = [_written(scorer) for scorer in self.checks]
        if self.metadata:
            data["metadata"] = dict(self.metadata)
        cases: list[dict[str, Any]] = []
        names = file_names(self.cases)
        for case in self.cases:
            entry: dict[str, Any] = {"id": case.id}
            if case.description:
                entry["description"] = case.description
            if case.trace is not None:
                name = f"{trace_dir}/{names[case.id]}.json"
                traces[name] = case.trace
                entry["trace"] = name
                entry["replay"] = case.replay
                if case.input != dict(case.trace.run.input):
                    entry["input"] = case.input
            else:
                entry["input"] = case.input
            if case.scope is not None:
                entry["scope"] = _scope_data(case.scope)
            if case.tags:
                entry["tags"] = list(case.tags)
            if case.fixtures:
                entry["fixtures"] = case.fixtures
            if case.events:
                entry["events"] = case.events
            if case.runs is not None:
                entry["runs"] = case.runs
            if case.budget is not None:
                entry["budget"] = case.budget.model_dump(mode="json")
            if case.reference is not None:
                entry["reference"] = case.reference
            if case.expect:
                entry["expect"] = [_written(scorer) for scorer in case.expect]
            if case.metadata:
                entry["metadata"] = case.metadata
            cases.append(entry)
        data["cases"] = cases
        return data, traces


def _written(scorer: Scorer) -> dict[str, Any] | str:
    """A check as a suite file holds it: one that takes no arguments is its name alone."""
    entry = scorer_entry(scorer)
    if len(entry) == 1:
        name, arguments = next(iter(entry.items()))
        if arguments is None:
            return name
    return entry


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return list(value)
    return [value]


def _scope_data(scope: Scope) -> dict[str, Any]:
    return scope.model_dump(mode="json", exclude_defaults=True)


def file_names(cases: Iterable[EvalCase]) -> dict[str, str]:
    """A file name, without its ending, for the id of every case.

    No two cases share one, not even on a file system that ignores upper and lower case.
    """
    names: dict[str, str] = {}
    taken: set[str] = set()
    for case in cases:
        wanted = re.sub(r"[^A-Za-z0-9_.\-]", "_", case.id)[:_MAX_FILE_NAME]
        name, number = wanted, 2
        while name.casefold() in taken:
            name, number = f"{wanted}-{number}", number + 1
        taken.add(name.casefold())
        names[case.id] = name
    return names


def _read(path: Path) -> Any:
    try:
        # As bytes: both parsers know a byte order mark, and UTF-16 as some Windows tools write it.
        data = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        if path.suffix.lower() == ".json":
            return json.loads(data)
        import yaml

        return yaml.safe_load(data)
    except (ValueError, RecursionError) as exc:
        raise ConfigurationError(f"{path} cannot be parsed: {exc}") from exc
    except Exception as exc:
        if type(exc).__module__.startswith("yaml"):
            raise ConfigurationError(f"{path} cannot be parsed: {exc}") from exc
        raise


def resolve_reference(reference: str) -> Any:
    """Import ``module:attribute`` and return the attribute."""
    module_name, _, attribute = reference.partition(":")
    if not module_name or not attribute:
        raise ConfigurationError(f"{reference!r} is not a reference of the form module:attribute")
    try:
        target: Any = importlib.import_module(module_name)
    except ImportError as exc:
        raise ConfigurationError(f"cannot import {module_name}: {exc}") from exc
    for part in attribute.split("."):
        try:
            target = getattr(target, part)
        except AttributeError as exc:
            raise ConfigurationError(f"{module_name} has no attribute {attribute}") from exc
    return target


def load_suite(source: str | Path | Suite | Mapping[str, Any]) -> Suite:
    """Load a suite from a ``.yaml``, ``.yml`` or ``.json`` file, or from Python.

    ``source`` may be a file name, a table, a suite, or a reference of the form
    ``module:attribute`` to a :class:`Suite` or to a function that returns one.
    """
    if isinstance(source, Suite):
        return source
    if isinstance(source, Mapping):
        return Suite.from_data(source)
    text = str(source)
    path = Path(text)
    if path.suffix.lower() in (".yaml", ".yml", ".json"):
        return Suite.from_data(_read(path), base_dir=path.parent)
    if ":" in text and not path.exists():
        value = resolve_reference(text)
        if callable(value) and not isinstance(value, Suite):
            value = value()
        if not isinstance(value, Suite):
            raise ConfigurationError(f"{text} is not a suite")
        return value
    raise ConfigurationError(
        f"{text}: a suite is a .yaml, .yml or .json file, or a module:attribute reference"
    )


def save_suite(suite: Suite, path: str | Path) -> list[Path]:
    """Write a suite to a ``.yaml``, ``.yml`` or ``.json`` file.

    Recorded traces are written next to it, in a ``traces`` folder. Returns every file
    that was written.
    """
    target = Path(path)
    if target.suffix.lower() not in (".yaml", ".yml", ".json"):
        raise ConfigurationError(f"{target}: a suite file ends in .yaml, .yml or .json")
    data, traces = suite.to_data()
    target.parent.mkdir(parents=True, exist_ok=True)
    written = [target]
    if target.suffix.lower() == ".json":
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        import yaml

        target.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8"
        )
    for name, trace in traces.items():
        file = target.parent / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(trace.to_json(indent=2) + "\n", encoding="utf-8")
        written.append(file)
    return written
