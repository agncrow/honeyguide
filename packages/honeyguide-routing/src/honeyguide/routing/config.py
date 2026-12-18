"""Build a gateway from configuration.

One configuration decides whether model calls are routed inside the worker process or
sent to a gateway service. Everything else in an application talks to the
:class:`~honeyguide.core.llm.ModelGateway` interface, so moving from one to the other is a
change of configuration and nothing else.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from honeyguide.core.breaker import BreakerConfig
from honeyguide.core.clock import Clock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.quality import DbQualityStore, QualityStore

from .budgets import DbSpendLedger, SpendLedger
from .cache import InMemoryResponseCache, SemanticCache
from .catalog import ModelCatalog, load_data_file
from .policy import RoutingPolicy
from .providers.base import Provider
from .providers.mock import MockProvider
from .providers.openai_compatible import OpenAICompatibleProvider
from .remote import RemoteGateway
from .router import Router

__all__ = ["gateway_from_config"]

_TOP_LEVEL = {"gateway", "providers", "models", "policy", "breaker", "cache", "health"}
_SECRET_KEYS = {"api_key", "token", "secret", "password"}


def _table(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{where} must be a table")
    return dict(value)


def _secret(settings: dict[str, Any], where: str, env: Mapping[str, str]) -> str | None:
    """Read the key a section names by environment variable. Keys in the file are refused."""
    for name in _SECRET_KEYS & settings.keys():
        raise ConfigurationError(
            f"{where}: {name} does not belong in a configuration file. Put the key in an "
            "environment variable and name the variable in api_key_env"
        )
    variable = settings.pop("api_key_env", None)
    if variable is None:
        return None
    value = env.get(str(variable))
    if not value:
        raise ConfigurationError(f"{where}: the environment variable {variable} is not set")
    return value


def _provider(name: str, settings: dict[str, Any], env: Mapping[str, str], clock: Clock | None) -> Provider:
    where = f"providers.{name}"
    kind = settings.pop("type", None)
    if not isinstance(kind, str):
        raise ConfigurationError(f"{where} needs a type: mock, openai_compatible, anthropic or module:Class")
    key = _secret(settings, where, env)
    try:
        if kind == "mock":
            return MockProvider(name, clock=clock, **settings)
        if kind == "openai_compatible":
            return OpenAICompatibleProvider(name, api_key=key, **settings)
        if kind == "anthropic":
            from .providers.anthropic import AnthropicProvider

            return AnthropicProvider(name, api_key=key, **settings)
        if ":" in kind:
            module_name, _, attribute = kind.partition(":")
            factory = getattr(importlib.import_module(module_name), attribute)
            if key is not None:
                settings["api_key"] = key
            provider = factory(name, **settings)
            if not isinstance(provider, Provider):
                raise ConfigurationError(f"{where}: {kind} did not build a provider")
            return provider
    except TypeError as exc:
        raise ConfigurationError(f"{where}: {exc}") from exc
    except (ImportError, AttributeError) as exc:
        raise ConfigurationError(f"{where}: cannot load {kind}: {exc}") from exc
    raise ConfigurationError(f"{where}: unknown provider type {kind!r}")


def gateway_from_config(
    config: Mapping[str, Any] | str | Path,
    *,
    db: Database | None = None,
    clock: Clock | None = None,
    providers: Mapping[str, Provider] | None = None,
    quality: QualityStore | None = None,
    ledger: SpendLedger | None = None,
    semantic_cache: SemanticCache | None = None,
    env: Mapping[str, str] | None = None,
) -> Router | RemoteGateway:
    """Build the model gateway an application should use.

    ``config`` is a table, or the path of a ``.toml``, ``.json`` or ``.yaml`` file that
    holds one. Its sections:

    * ``gateway``: ``mode`` is ``in_process`` (the default) or ``remote``. A remote
      gateway needs ``url`` and takes ``api_key_env`` and ``timeout``.
    * ``providers``: one table per provider name with a ``type`` (``mock``,
      ``openai_compatible``, ``anthropic``, or ``module:Class`` for your own adapter) and
      that adapter's settings. A key is named by environment variable in ``api_key_env``;
      a key written into the configuration is refused.
    * ``models``: the catalog, a list of :class:`ModelSpec` tables.
    * ``policy``: a :class:`RoutingPolicy` table.
    * ``breaker``: circuit breaker settings.
    * ``cache``: ``max_entries`` of the in-memory answer cache.
    * ``health``: what counts as recent when a model's reliability is worked out:
      ``window``, a number of calls (50), and ``seconds`` (300).

    In remote mode only the ``gateway`` section is used: the service has the rest.

    With ``db``, spending is recorded in the database and quality scores are read from
    it, so every worker shares them. Run the migrations first (``CORE_MIGRATIONS`` and
    ``ROUTING_MIGRATIONS``). ``providers`` adds adapters built in code, ``env`` replaces
    the process environment when reading keys, and ``quality``, ``ledger`` and
    ``semantic_cache`` are passed to the router as they are.
    """
    data = _table(load_data_file(config) if isinstance(config, str | Path) else config, "the configuration")
    unknown = sorted(set(data) - _TOP_LEVEL)
    if unknown:
        raise ConfigurationError(
            f"unknown configuration sections: {', '.join(unknown)} (expected {', '.join(sorted(_TOP_LEVEL))})"
        )
    environment = os.environ if env is None else env

    gateway = _table(data.get("gateway"), "gateway")
    mode = gateway.pop("mode", "in_process")
    if mode == "remote":
        url = gateway.pop("url", None)
        if not isinstance(url, str) or not url:
            raise ConfigurationError("gateway: remote mode needs a url")
        key = _secret(gateway, "gateway", environment)
        try:
            return RemoteGateway(url, api_key=key, **gateway)
        except TypeError as exc:
            raise ConfigurationError(f"gateway: {exc}") from exc
    if mode != "in_process":
        raise ConfigurationError(f"gateway: mode must be in_process or remote, not {mode!r}")
    if gateway:
        raise ConfigurationError(f"gateway: {', '.join(sorted(gateway))} only apply to remote mode")

    built: dict[str, Provider] = {}
    for name, settings in _table(data.get("providers"), "providers").items():
        built[name] = _provider(name, _table(settings, f"providers.{name}"), environment, clock)
    for name, provider in (providers or {}).items():
        built[name] = provider

    models = data.get("models") or []
    if not isinstance(models, list):
        raise ConfigurationError("models must be a list")
    try:
        catalog = ModelCatalog.from_data(models)
        policy = RoutingPolicy.model_validate(_table(data.get("policy"), "policy"))
        breaker = BreakerConfig.model_validate(_table(data.get("breaker"), "breaker"))
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()[:5]
        )
        raise ConfigurationError(f"the configuration is not valid: {problems}") from exc
    missing = sorted(catalog.providers() - built.keys())
    if missing:
        raise ConfigurationError(f"models refer to providers that are not configured: {', '.join(missing)}")

    cache = _table(data.get("cache"), "cache")
    max_entries = cache.pop("max_entries", 10_000)
    if cache or not isinstance(max_entries, int):
        raise ConfigurationError("cache takes one setting: max_entries, a whole number")
    health = _table(data.get("health"), "health")
    window = health.pop("window", 50)
    seconds = health.pop("seconds", 300.0)
    if (
        health
        or isinstance(window, bool)
        or not isinstance(window, int)
        or window < 1
        or isinstance(seconds, bool)
        or not isinstance(seconds, int | float)
        or seconds <= 0
    ):
        raise ConfigurationError(
            "health takes two settings: window, a whole number of calls, and seconds, a positive number"
        )
    if db is not None:
        ledger = DbSpendLedger(db) if ledger is None else ledger
        quality = DbQualityStore(db, clock) if quality is None else quality
    return Router(
        catalog,
        built,
        policy=policy,
        quality=quality,
        ledger=ledger,
        cache=InMemoryResponseCache(max_entries),
        semantic_cache=semantic_cache,
        clock=clock,
        breaker=breaker,
        health_window=window,
        health_seconds=float(seconds),
    )
