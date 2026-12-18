"""Credentials for connectors, fetched just in time.

Agents never hold a credential. A connector asks the :class:`CredentialBroker` for the
secret it needs at the moment it makes a call, scoped to the tenant it is acting for. The
broker caches each credential until shortly before it expires, and a credential's
``repr`` never shows the secret, so it cannot leak into a log or a trace by accident.
"""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Scope

__all__ = [
    "CallableCredentials",
    "Credential",
    "CredentialBroker",
    "CredentialSource",
    "EnvCredentials",
    "StaticCredentials",
]


class Credential(BaseModel):
    """A secret and what is known about it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    secret: SecretStr
    kind: Literal["bearer", "api_key", "basic", "oauth_client"] = "bearer"
    expires_at: float | None = None
    """Epoch seconds after which the secret must not be used. ``None`` means it does not expire."""
    attributes: dict[str, str] = Field(default_factory=dict)
    """Non-secret details that go with the credential, for example ``instance_url``."""

    def reveal(self) -> str:
        """The secret value. Call this only where the value is put on the wire."""
        return self.secret.get_secret_value()

    def expired(self, now: float, margin: float = 0.0) -> bool:
        return self.expires_at is not None and self.expires_at - margin <= now

    def __repr__(self) -> str:
        expiry = f", expires_at={self.expires_at}" if self.expires_at is not None else ""
        return f"Credential(name={self.name!r}, kind={self.kind!r}, secret='***'{expiry})"

    __str__ = __repr__


@runtime_checkable
class CredentialSource(Protocol):
    """Somewhere credentials come from: a vault, a token endpoint, the environment."""

    async def fetch(self, name: str, scope: Scope) -> Credential | None:
        """Return the credential called ``name`` for the scope's tenant, or ``None`` if this source has none."""
        ...


class StaticCredentials:
    """Credentials given in code. For tests and local development.

    Keys are either a credential name (used for every tenant) or ``"<tenant>/<name>"``.
    """

    def __init__(self, values: Mapping[str, str | Credential]) -> None:
        self._values = dict(values)

    async def fetch(self, name: str, scope: Scope) -> Credential | None:
        value = self._values.get(f"{scope.tenant_id}/{name}", self._values.get(name))
        if value is None:
            return None
        if isinstance(value, Credential):
            return value
        return Credential(name=name, secret=SecretStr(value))


def _env_key(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").upper()


class EnvCredentials:
    """Credentials from environment variables.

    ``HONEYGUIDE_CRED_<NAME>`` applies to every tenant and
    ``HONEYGUIDE_CRED_<TENANT>__<NAME>`` to one tenant. Names are upper-cased and anything
    that is not a letter or digit becomes ``_``.
    """

    def __init__(self, prefix: str = "HONEYGUIDE_CRED_", environ: Mapping[str, str] | None = None) -> None:
        self.prefix = prefix
        self._environ = environ

    async def fetch(self, name: str, scope: Scope) -> Credential | None:
        environ = self._environ if self._environ is not None else os.environ
        for key in (
            f"{self.prefix}{_env_key(scope.tenant_id)}__{_env_key(name)}",
            f"{self.prefix}{_env_key(name)}",
        ):
            value = environ.get(key)
            if value:
                return Credential(name=name, secret=SecretStr(value))
        return None


Fetcher = Callable[[str, Scope], "Awaitable[Credential | str | None] | Credential | str | None"]


class CallableCredentials:
    """Credentials from a function, for example one that calls a vault or exchanges a refresh token."""

    def __init__(self, fetcher: Fetcher) -> None:
        self._fetcher = fetcher

    async def fetch(self, name: str, scope: Scope) -> Credential | None:
        result: Any = self._fetcher(name, scope)
        if inspect.isawaitable(result):
            result = await result
        if result is None or isinstance(result, Credential):
            return result
        return Credential(name=name, secret=SecretStr(str(result)))


class CredentialBroker:
    """Hands out credentials from the first source that has them, with a per-tenant cache."""

    def __init__(
        self, *sources: CredentialSource, clock: Clock | None = None, refresh_margin: float = 60.0
    ) -> None:
        if not sources:
            raise ConfigurationError("a credential broker needs at least one source")
        self._sources = list(sources)
        self._clock: Clock = clock or SystemClock()
        self._margin = refresh_margin
        self._cache: dict[tuple[str, str], Credential] = {}

    async def get(self, name: str, scope: Scope) -> Credential:
        """The credential ``name`` for the scope's tenant. Raises ``ConfigurationError`` if no source has it."""
        key = (scope.tenant_id, name)
        cached = self._cache.get(key)
        now = self._clock.now()
        if cached is not None and not cached.expired(now, self._margin):
            return cached
        for source in self._sources:
            credential = await source.fetch(name, scope)
            if credential is None:
                continue
            if credential.expired(now):
                continue
            self._cache[key] = credential
            return credential
        self._cache.pop(key, None)
        raise ConfigurationError(f"no credential named {name!r} is available for tenant {scope.tenant_id!r}")

    def invalidate(self, name: str | None = None, *, tenant_id: str | None = None) -> None:
        """Forget cached credentials, for example after the target answered 401."""
        for key in list(self._cache):
            if (tenant_id is None or key[0] == tenant_id) and (name is None or key[1] == name):
                del self._cache[key]
