"""What the commands share: output, errors, loading objects by name, files and the database."""

from __future__ import annotations

import datetime as dt
import functools
import importlib
import inspect
import json
import os
import re
import signal
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ParamSpec, TypeVar
from urllib.parse import urlsplit, urlunsplit

import click
from pydantic import ValidationError

from honeyguide.core.canonical import to_jsonable
from honeyguide.core.db import DATABASE_URL_VARIABLE, DEFAULT_DATABASE_URL, Database, connect
from honeyguide.core.errors import HoneyguideError
from honeyguide.core.scope import Principal, Scope
from honeyguide.core.trace import Trace
from honeyguide.runtime import Runtime

P = ParamSpec("P")
R = TypeVar("R")

DATABASE_VARIABLE = DATABASE_URL_VARIABLE
DEFAULT_DATABASE_FILE = DEFAULT_DATABASE_URL.removeprefix("sqlite:///")
SCHEMA_VARIABLE = "HONEYGUIDE_DATABASE_SCHEMA"
APP_VARIABLE = "HONEYGUIDE_APP"
STOP_SECONDS = 10
"""How long a server that is told to stop waits for the answers it is still sending."""


class CliError(click.ClickException):
    """A mistake in what a command was given. The command ends with exit code 2."""

    exit_code = 2


class _Name(click.types.StringParamType):
    """The type of an option that names something, such as a tenant. It cannot be empty.

    An empty name is most often a shell variable that is not set. Taken as an option that
    was not given, ``kill-switch release --tenant "$TENANT"`` would release the switch
    that stops every write.
    """

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> str:
        text = str(super().convert(value, param, ctx))
        if not text.strip():
            self.fail("the name is empty; is the variable that should hold it set?", param, ctx)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            self.fail("the name is not valid UTF-8 text", param, ctx)
        return text


NAME = _Name()


def printable(text: str) -> str:
    """Text that is safe to print: control characters other than the line break become blanks.

    Names, answers and error messages come from runs, and a run holds text that other
    people wrote. Printed as it is, such text could move the cursor or recolor the
    terminal. Bytes of an argument that are no text, which no terminal could print, become
    question marks.
    """
    return (
        "".join(
            char if char == "\n" or not (ord(char) < 32 or 127 <= ord(char) < 160) else " " for char in text
        )
        .encode("utf-8", "replace")
        .decode("utf-8")
    )


def say(text: str = "", *, err: bool = False) -> None:
    """Print a line of output, made safe for a terminal."""
    click.echo(printable(text), err=err)


def handled(command: Callable[P, R]) -> Callable[P, R]:
    """Turn the framework's own errors into a message and exit code 2, without a traceback."""

    @functools.wraps(command)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return command(*args, **kwargs)
        except HoneyguideError as exc:
            raise CliError(printable(str(exc))) from exc

    return wrapper


def shown_url(url: str) -> str:
    """A URL as it can be printed: without a user name, password or query."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def use_working_folder() -> None:
    """Make the folder the command is run in importable, as it is for ``python -m``.

    Suites, targets and checks of your own are named as ``module:attribute``, and they
    usually live in the project the command is run in.
    """
    here = os.getcwd()
    if here not in sys.path:
        sys.path.insert(0, here)


def load_object(spec: str, *, what: str) -> Any:
    """Import the object named ``module:attribute``."""
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise CliError(f"{what} must be given as module:attribute, got {spec!r}")
    use_working_folder()
    try:
        value: Any = importlib.import_module(module_name)
    except ImportError as exc:
        raise CliError(f"{what}: cannot import {module_name}: {exc}") from exc
    for part in attribute.split("."):
        try:
            value = getattr(value, part)
        except AttributeError:
            raise CliError(f"{what}: {module_name} has nothing named {attribute}") from None
    return value


def read_trace(path: Path) -> Trace:
    """Read a trace from a JSON file."""
    try:
        return Trace.from_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except (ValueError, ValidationError) as exc:
        problem = str(exc).splitlines()[0]
        raise CliError(f"{path} is not a trace: {problem}") from exc


def write_file(path: Path, text: str) -> None:
    """Write a text file, creating its folder when needed."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise CliError(f"cannot write {path}: {exc.strerror or exc}") from exc


def database_options(command: Callable[P, R]) -> Callable[P, R]:
    """The ``--db`` and ``--schema`` options. The environment variable keeps a password out of the process list."""
    schema: Callable[[Callable[P, R]], Callable[P, R]] = click.option(
        "--schema",
        "db_schema",
        type=NAME,
        envvar=SCHEMA_VARIABLE,
        metavar="NAME",
        help="The Postgres schema that holds the tables, created when it does not exist. "
        f"Read from {SCHEMA_VARIABLE} when the option is not given.",
    )
    url: Callable[[Callable[P, R]], Callable[P, R]] = click.option(
        "--db",
        "db_url",
        type=NAME,
        envvar=DATABASE_VARIABLE,
        metavar="URL",
        help="The database: postgresql://user:password@host/name or sqlite:///file.db. "
        f"Read from {DATABASE_VARIABLE} when the option is not given, and {DEFAULT_DATABASE_FILE} "
        "in the current folder when neither is set.",
    )
    return url(schema(command))


def _default_url(*, create: bool) -> str:
    if not create and not Path(DEFAULT_DATABASE_FILE).is_file():
        raise CliError(
            f"there is no {DEFAULT_DATABASE_FILE} in this folder: run the command where your runs "
            f"are kept, give --db, or set {DATABASE_VARIABLE}"
        )
    return DEFAULT_DATABASE_URL


@asynccontextmanager
async def open_database(
    url: str | None, schema: str | None = None, *, create: bool = False
) -> AsyncIterator[Database]:
    """Open the database a command works on, and close it afterwards.

    Without a URL the command works on ``honeyguide.db`` in the current folder, the file
    that ``Runtime.open()`` uses when it is given no database. Only a command that sets the
    database up passes ``create``; the others report a missing file instead of creating an
    empty one.
    """
    url = url or _default_url(create=create)
    if schema and not url.startswith(("postgresql://", "postgres://")):
        raise CliError("--schema applies to Postgres only")
    database = connect(url, schema=schema) if schema else connect(url)
    try:
        await database.open()
    except HoneyguideError:
        raise
    except Exception as exc:
        raise CliError(f"cannot open the database: {printable(str(exc))}") from exc
    try:
        yield database
    finally:
        await database.close()


# -- the application ----------------------------------------------------------------------------


def app_option(command: Callable[P, R]) -> Callable[P, R]:
    """The ``--app`` option: where the workflows, the models and the action plane come from."""
    option: Callable[[Callable[P, R]], Callable[P, R]] = click.option(
        "--app",
        "app_spec",
        type=NAME,
        envvar=APP_VARIABLE,
        metavar="MODULE:ATTRIBUTE",
        help="Your application: a function that takes the opened database and returns a Runtime, "
        "or an object with a 'runtime' and, when it writes, a 'plane'. "
        f"Read from {APP_VARIABLE} when the option is not given.",
    )
    return option(command)


@dataclass
class Loaded:
    """What a command works with."""

    database: Database
    runtime: Runtime
    plane: Any = None
    """The action plane of the application, when it has one."""
    app: Any = None
    """What the ``--app`` function returned."""


@asynccontextmanager
async def open_app(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None = None,
    *,
    needed_for: str | None = None,
) -> AsyncIterator[Loaded]:
    """Open the database and build the application on it.

    Without ``--app`` the command gets a runtime that knows no workflows, which is enough
    to look at runs and to steer them. ``needed_for`` names what cannot be done without
    the application.
    """
    if needed_for and not app_spec:
        raise CliError(
            f"{needed_for} needs your application: give --app MODULE:ATTRIBUTE or set {APP_VARIABLE}"
        )
    async with open_database(db_url, db_schema) as database:
        built: Any = None
        if app_spec:
            factory = load_object(app_spec, what="--app")
            built = factory(database) if callable(factory) else factory
            if inspect.isawaitable(built):
                built = await built
            runtime = built if isinstance(built, Runtime) else getattr(built, "runtime", None)
            if not isinstance(runtime, Runtime):
                raise CliError(
                    "--app must name a function that takes the database and returns a Runtime, "
                    "or an object with a 'runtime' attribute"
                )
        else:
            runtime = Runtime(database)
        plane = getattr(built, "plane", None) or runtime.services.actions
        yield Loaded(database=database, runtime=runtime, plane=plane, app=built)


def http_server(service: Any, *, host: str, port: int, on_stop: Callable[[], None] | None = None) -> Any:
    """A uvicorn server for ``service`` that stops on Ctrl-C and SIGTERM, and then returns.

    ``on_stop`` is called first, before the server waits for its open answers. A client that
    does not read its answer cannot hold the server up for longer than ``STOP_SECONDS``.
    """
    import uvicorn

    class Server(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            if on_stop is not None:
                on_stop()
            await super().shutdown(sockets)

        @contextmanager
        def capture_signals(self) -> Iterator[None]:
            if threading.current_thread() is not threading.main_thread():
                yield  # only the main thread can listen for signals
                return
            # uvicorn raises the signal again once the server has stopped. SIGTERM then ended
            # the process there and then, before the worker had handed its runs back.
            stops = (signal.SIGINT, signal.SIGTERM)
            before = {number: signal.signal(number, self.handle_exit) for number in stops}
            try:
                yield
            finally:
                for number, handler in before.items():
                    signal.signal(number, handler)

    return Server(
        uvicorn.Config(
            service,
            host=host,
            port=port,
            lifespan="on",
            log_level="info",
            timeout_graceful_shutdown=STOP_SECONDS,
        )
    )


# -- who, what and how it is shown ----------------------------------------------------------------


def acting_scope(tenant: str, user: str | None = None, roles: Sequence[str] = ()) -> Scope:
    """The scope a command acts with: a named person, or the command line as a system principal."""
    if user:
        return Scope(tenant_id=tenant, principal=Principal(id=user, roles=tuple(roles)))
    return Scope.system(tenant, "cli")


def read_json(value: str | None, *, what: str) -> Any:
    """Parse an option that holds JSON, or ``@file`` for JSON in a file."""
    if value is None:
        return None
    text: str | bytes = value
    if value.startswith("@"):
        try:
            # As bytes, so that a file in UTF-16, as some Windows shells write it, is read too.
            text = Path(value[1:]).read_bytes()
        except (OSError, ValueError) as exc:
            raise CliError(
                f"{what}: cannot read {value[1:]}: {getattr(exc, 'strerror', None) or exc}"
            ) from exc
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise CliError(f"{what} is not JSON: {exc}") from exc


def key_values(pairs: Sequence[str], *, what: str) -> dict[str, str]:
    """Parse repeated ``KEY=VALUE`` options."""
    found: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not key:
            raise CliError(f"{what} must be given as KEY=VALUE, got {pair!r}")
        found[key] = value
    return found


def say_json(value: Any) -> None:
    """Print a value as JSON, for scripts."""
    click.echo(json.dumps(to_jsonable(value), indent=2, sort_keys=True, default=str))


_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86_400.0, "w": 604_800.0}


def duration(ctx: click.Context, param: click.Parameter, value: str | None) -> float | None:
    """A length of time such as ``180d``, ``12h``, ``90m`` or ``2w``, as seconds. A click callback."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*", value.lower())
    if match is None:
        raise click.BadParameter(f"{value!r} is not a length of time such as 180d, 12h or 2w")
    return float(match.group(1)) * _UNITS[match.group(2)]


def when(timestamp: float | None) -> str:
    """A point in time as text, in UTC."""
    if not timestamp:
        return "-"
    return dt.datetime.fromtimestamp(timestamp, dt.UTC).strftime("%Y-%m-%d %H:%M:%S")


def table(rows: Sequence[Sequence[Any]], headers: Sequence[str]) -> str:
    """Rows as aligned columns."""
    cells = [[str(header) for header in headers], *[[str(cell) for cell in row] for row in rows]]
    widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in cells
    )
