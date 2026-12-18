"""What the commands share: output, errors, loading objects by name, files and the database."""

from __future__ import annotations

import functools
import importlib
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import click
from pydantic import ValidationError

from honeyguide.core.db import Database, connect
from honeyguide.core.errors import HoneyguideError
from honeyguide.core.trace import Trace

P = ParamSpec("P")
R = TypeVar("R")

DATABASE_VARIABLE = "HONEYGUIDE_DATABASE_URL"
SCHEMA_VARIABLE = "HONEYGUIDE_DATABASE_SCHEMA"


class CliError(click.ClickException):
    """A mistake in what a command was given. The command ends with exit code 2."""

    exit_code = 2


def printable(text: str) -> str:
    """Text that is safe to print: control characters other than the line break become blanks.

    Names, answers and error messages come from runs, and a run holds text that other
    people wrote. Printed as it is, such text could move the cursor or recolor the
    terminal.
    """
    return "".join(
        char if char == "\n" or not (ord(char) < 32 or 127 <= ord(char) < 160) else " " for char in text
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
        envvar=SCHEMA_VARIABLE,
        metavar="NAME",
        help="The Postgres schema that holds the tables, created when it does not exist. "
        f"Read from {SCHEMA_VARIABLE} when the option is not given.",
    )
    url: Callable[[Callable[P, R]], Callable[P, R]] = click.option(
        "--db",
        "db_url",
        envvar=DATABASE_VARIABLE,
        metavar="URL",
        help="The database: postgresql://user:password@host/name or sqlite:///file.db. "
        f"Read from {DATABASE_VARIABLE} when the option is not given.",
    )
    return url(schema(command))


@asynccontextmanager
async def open_database(url: str | None, schema: str | None = None) -> AsyncIterator[Database]:
    """Open the database a command works on, and close it afterwards."""
    if not url:
        raise CliError(f"this command needs a database: give --db or set {DATABASE_VARIABLE}")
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
