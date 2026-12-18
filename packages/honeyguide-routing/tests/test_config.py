"""Building a gateway from configuration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError, TransientError
from honeyguide.core.llm import Message, ModelRequest
from honeyguide.core.quality import DbQualityStore, InMemoryQualityStore
from honeyguide.core.scope import Scope
from honeyguide.routing import (
    DbSpendLedger,
    InMemorySpendLedger,
    MockProvider,
    OpenAICompatibleProvider,
    RemoteGateway,
    Router,
    gateway_from_config,
)

SCOPE = Scope.system("tenant-a")
ASK = ModelRequest(messages=[Message.user("Is the invoice paid?")], task_type="billing")

CONFIG: dict[str, Any] = {
    "providers": {"local": {"type": "mock"}},
    "models": [
        {"id": "small", "provider": "local", "price": {"input": 1.0, "output": 2.0}, "quality": 0.6},
        {"id": "large", "provider": "local", "price": {"input": 5.0, "output": 10.0}, "quality": 0.9},
    ],
    "policy": {
        "default": {"max_attempts": 2},
        "tasks": {"billing": {"models": ["large"]}},
        "tenants": {"tenant-b": {"deny_models": ["small"]}},
    },
}

TOML = """
[providers.local]
type = "mock"

[[models]]
id = "small"
provider = "local"
quality = 0.6
price = { input = 1.0, output = 2.0 }

[[models]]
id = "large"
provider = "local"
quality = 0.9
price = { input = 5.0, output = 10.0 }

[policy.default]
max_attempts = 2

[policy.tasks.billing]
models = ["large"]

[policy.tenants.tenant-b]
deny_models = ["small"]
"""

YAML = """
providers:
  local:
    type: mock
models:
  - {id: small, provider: local, quality: 0.6, price: {input: 1.0, output: 2.0}}
  - {id: large, provider: local, quality: 0.9, price: {input: 5.0, output: 10.0}}
policy:
  default: {max_attempts: 2}
  tasks:
    billing: {models: [large]}
  tenants:
    tenant-b: {deny_models: [small]}
"""


def in_process(config: Any, **settings: Any) -> Router:
    gateway = gateway_from_config(config, **settings)
    assert isinstance(gateway, Router)
    return gateway


async def test_a_table_builds_a_router_that_routes_inside_the_process() -> None:
    router = in_process(CONFIG, clock=FakeClock())
    assert sorted(spec.id for spec in router.catalog) == ["large", "small"]
    assert isinstance(router.providers["local"], MockProvider)
    assert router.policy.task("billing", "tenant-a").models == ("large",)
    assert router.policy.task("other", "tenant-a").max_attempts == 2
    assert isinstance(router.ledger, InMemorySpendLedger)
    response = await router.complete(ASK, scope=SCOPE)
    assert (response.model, response.provider) == ("large", "local"), "billing may only use large"
    other = await router.complete(ASK.model_copy(update={"task_type": "other"}), scope=SCOPE)
    assert other.model == "small", "elsewhere the cheaper model scores higher"


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("gateway.toml", TOML),
        ("gateway.json", json.dumps(CONFIG)),
        ("gateway.yaml", YAML),
        ("gateway.yml", YAML),
    ],
)
async def test_the_same_configuration_can_be_read_from_a_file(tmp_path: Path, name: str, text: str) -> None:
    path = tmp_path / name
    path.write_text(text)
    for config in (path, str(path)):
        router = in_process(config, clock=FakeClock())
        assert router.policy == in_process(CONFIG).policy
        assert list(router.catalog) == list(in_process(CONFIG).catalog)
        assert (await router.complete(ASK, scope=SCOPE)).model == "large"


def test_a_file_that_cannot_be_used_says_why(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match=r"cannot read .*missing.toml: No such file"):
        gateway_from_config(tmp_path / "missing.toml")
    broken = tmp_path / "broken.toml"
    broken.write_text("[providers\n")
    with pytest.raises(ConfigurationError, match=r"broken.toml cannot be parsed"):
        gateway_from_config(broken)
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    with pytest.raises(ConfigurationError, match=r"broken.json cannot be parsed"):
        gateway_from_config(broken)
    broken = tmp_path / "broken.yaml"
    broken.write_text("a: [1\n")
    with pytest.raises(ConfigurationError, match=r"broken.yaml cannot be parsed"):
        gateway_from_config(broken)
    other = tmp_path / "gateway.ini"
    other.write_text("")
    with pytest.raises(ConfigurationError, match=r"unsupported file type '\.ini'"):
        gateway_from_config(other)
    listing = tmp_path / "list.json"
    listing.write_text("[1, 2]")
    with pytest.raises(ConfigurationError, match="the configuration must be a table"):
        gateway_from_config(listing)


# -- remote mode --------------------------------------------------------------------------------


async def test_remote_mode_builds_a_client_for_a_gateway_service() -> None:
    config = {
        "gateway": {
            "mode": "remote",
            "url": "https://models.example.test/",
            "api_key_env": "GATEWAY_KEY",
            "timeout": 30,
        },
        # the rest belongs to the service and is not looked at here
        "providers": {"local": {"type": "no such type"}},
        "models": "not even a list",
    }
    gateway = gateway_from_config(config, env={"GATEWAY_KEY": "secret"})
    assert isinstance(gateway, RemoteGateway)
    assert gateway.url == "https://models.example.test"
    assert gateway._headers == {"Authorization": "Bearer secret"}
    assert gateway._client.timeout.read == 30
    await gateway.aclose()

    open_gateway = gateway_from_config(
        {"gateway": {"mode": "remote", "url": "http://localhost:8400"}}, env={}
    )
    assert isinstance(open_gateway, RemoteGateway)
    assert open_gateway._headers == {}
    await open_gateway.aclose()


@pytest.mark.parametrize(
    ("gateway", "problem"),
    [
        ({"mode": "remote"}, "gateway: remote mode needs a url"),
        ({"mode": "remote", "url": ""}, "gateway: remote mode needs a url"),
        (
            {"mode": "remote", "url": "http://x", "api_key": "secret"},
            "api_key does not belong in a configuration file",
        ),
        (
            {"mode": "remote", "url": "http://x", "api_key_env": "NOT_SET"},
            "gateway: the environment variable NOT_SET is not set",
        ),
        (
            {"mode": "remote", "url": "http://x", "retries": 3},
            "gateway: .*unexpected keyword argument 'retries'",
        ),
        ({"mode": "sidecar"}, "gateway: mode must be in_process or remote, not 'sidecar'"),
        (
            {"mode": "in_process", "url": "http://x", "timeout": 3},
            "gateway: timeout, url only apply to remote mode",
        ),
        ({"url": "http://x"}, "gateway: url only apply to remote mode"),
        (["remote"], "gateway must be a table"),
    ],
)
def test_a_gateway_section_that_makes_no_sense_is_refused(gateway: Any, problem: str) -> None:
    with pytest.raises(ConfigurationError, match=problem):
        gateway_from_config({**CONFIG, "gateway": gateway}, env={})


# -- providers ----------------------------------------------------------------------------------


async def test_keys_are_read_from_the_environment_by_name() -> None:
    config = {
        "providers": {
            "hosted": {
                "type": "openai_compatible",
                "base_url": "https://llm.example.test/v1",
                "api_key_env": "HOSTED_KEY",
                "timeout": 20,
            }
        },
        "models": [{"id": "small", "provider": "hosted"}],
    }
    router = in_process(config, env={"HOSTED_KEY": "secret"})
    provider = router.providers["hosted"]
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.name == "hosted"
    assert provider._auth_headers() == {"Authorization": "Bearer secret"}
    assert provider._base_url == "https://llm.example.test/v1"
    assert provider._client.timeout.read == 20
    await router.aclose()

    with pytest.raises(
        ConfigurationError, match=r"providers\.hosted: the environment variable HOSTED_KEY is not set"
    ):
        gateway_from_config(config, env={})
    with pytest.raises(ConfigurationError, match="HOSTED_KEY is not set"):
        gateway_from_config(config, env={"HOSTED_KEY": ""})


def test_the_process_environment_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "providers": {
            "hosted": {"type": "openai_compatible", "base_url": "http://x", "api_key_env": "HG_TEST_KEY"}
        },
        "models": [],
    }
    monkeypatch.delenv("HG_TEST_KEY", raising=False)
    with pytest.raises(ConfigurationError, match="HG_TEST_KEY is not set"):
        gateway_from_config(config)
    monkeypatch.setenv("HG_TEST_KEY", "from-the-process")
    provider = in_process(config).providers["hosted"]
    assert provider._auth_headers() == {"Authorization": "Bearer from-the-process"}  # type: ignore[attr-defined]


@pytest.mark.parametrize("name", ["api_key", "token", "secret", "password"])
def test_a_key_written_into_the_configuration_is_refused(name: str) -> None:
    config = {"providers": {"hosted": {"type": "openai_compatible", "base_url": "http://x", name: "sk-123"}}}
    with pytest.raises(
        ConfigurationError, match=f"providers.hosted: {name} does not belong in a configuration file"
    ):
        gateway_from_config(config)


def test_the_claude_adapter_is_built_by_name() -> None:
    pytest.importorskip("anthropic")
    from honeyguide.routing import AnthropicProvider

    config = {
        "providers": {
            "anthropic": {"type": "anthropic", "api_key_env": "CLAUDE_KEY", "prompt_caching": False}
        },
        "models": [{"id": "opus", "provider": "anthropic", "api_model": "claude-opus-5-5"}],
    }
    provider = in_process(config, env={"CLAUDE_KEY": "secret"}).providers["anthropic"]
    assert isinstance(provider, AnthropicProvider)
    assert provider._client.api_key == "secret"
    assert provider._prompt_caching is False


async def test_your_own_adapter_is_named_by_module_and_class() -> None:
    config = {
        "providers": {
            "mine": {"type": "honeyguide.routing.providers.mock:MockProvider", "latency_ms": 5.0},
            "keyed": {
                "type": "honeyguide.routing:OpenAICompatibleProvider",
                "base_url": "http://x",
                "api_key_env": "K",
            },
        },
        "models": [{"id": "small", "provider": "mine"}],
    }
    router = in_process(config, env={"K": "secret"}, clock=FakeClock())
    assert isinstance(router.providers["mine"], MockProvider)
    assert router.providers["mine"].name == "mine"
    assert router.providers["keyed"]._auth_headers() == {"Authorization": "Bearer secret"}  # type: ignore[attr-defined]
    assert (await router.complete(ASK, scope=SCOPE)).provider == "mine"
    await router.aclose()


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ({}, "providers.p needs a type"),
        ({"type": 5}, "providers.p needs a type"),
        ({"type": "bedrock"}, "providers.p: unknown provider type 'bedrock'"),
        ({"type": "mock", "nope": 1}, "providers.p: .*unexpected keyword argument 'nope'"),
        ({"type": "openai_compatible"}, "providers.p: .*base_url"),
        ({"type": "no.such.module:Thing"}, "providers.p: cannot load no.such.module:Thing"),
        ({"type": "honeyguide.routing:Nope"}, "providers.p: cannot load honeyguide.routing:Nope"),
        ({"type": "builtins:str"}, "providers.p: builtins:str did not build a provider"),
        ("mock", "providers.p must be a table"),
    ],
)
def test_a_provider_that_cannot_be_built_is_refused(settings: Any, problem: str) -> None:
    with pytest.raises(ConfigurationError, match=problem):
        gateway_from_config({"providers": {"p": settings}})


async def test_adapters_built_in_code_join_the_configured_ones() -> None:
    config = {**CONFIG, "models": [*CONFIG["models"], {"id": "extra", "provider": "code", "quality": 1.0}]}
    with pytest.raises(ConfigurationError, match="models refer to providers that are not configured: code"):
        gateway_from_config(config)
    mine = MockProvider("code")
    replacement = MockProvider("local")
    router = in_process(config, providers={"code": mine, "local": replacement})
    assert router.providers == {"code": mine, "local": replacement}
    response = await router.complete(ASK.model_copy(update={"task_type": "other"}), scope=SCOPE)
    assert (response.model, response.provider) == ("extra", "code")


# -- the other sections --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"routes": {}}, "unknown configuration sections: routes"),
        ({"models": {"small": {}}}, "models must be a list"),
        ({"models": [{"provider": "local"}]}, "the configuration is not valid: .*id"),
        (
            {"models": [{"id": "a", "provider": "local", "kind": "audio"}]},
            "the configuration is not valid: .*kind",
        ),
        (
            {"policy": {"default": {"max_attempts": 0}}},
            "the configuration is not valid: default.max_attempts",
        ),
        ({"policy": {"tasks": {"x": {"cache": "always"}}}}, "the configuration is not valid: tasks.x.cache"),
        ({"policy": []}, "policy must be a table"),
        ({"breaker": {"failure_threshold": 0}}, "the configuration is not valid: failure_threshold"),
        ({"providers": []}, "providers must be a table"),
        ({"cache": {"max_entries": "many"}}, "cache takes one setting"),
        ({"cache": {"ttl": 5}}, "cache takes one setting"),
        ({"health": {"window": 0}}, "health takes two settings"),
        ({"health": {"window": 2.5}}, "health takes two settings"),
        ({"health": {"seconds": 0}}, "health takes two settings"),
        ({"health": {"seconds": "long"}}, "health takes two settings"),
        ({"health": {"minutes": 5}}, "health takes two settings"),
        ({"health": 5}, "health must be a table"),
    ],
)
def test_sections_that_are_not_valid_are_refused(change: dict[str, Any], problem: str) -> None:
    with pytest.raises(ConfigurationError, match=problem):
        gateway_from_config({**CONFIG, **change})


async def test_breaker_and_cache_settings_reach_the_router() -> None:
    config = {
        **CONFIG,
        "breaker": {"failure_threshold": 1, "cooldown_seconds": 60},
        "cache": {"max_entries": 1},
        "policy": {"default": {"cache": "exact", "max_attempts": 1}},
    }
    router = in_process(config, clock=FakeClock())
    provider = router.providers["local"]
    assert isinstance(provider, MockProvider)

    first = await router.complete(ASK, scope=SCOPE)
    assert (await router.complete(ASK, scope=SCOPE)).route.cache_hit
    await router.complete(ASK.model_copy(update={"task_type": "other"}), scope=SCOPE)
    again = await router.complete(ASK, scope=SCOPE)
    assert not again.route.cache_hit, "the cache holds one answer, and a newer one took its place"
    assert again.model == first.model

    provider.fail(again.model, TransientError("down"), times=1)
    with pytest.raises(TransientError):
        await router.complete(ModelRequest(messages=[Message.user("Something new")]), scope=SCOPE)
    assert router.stats()[again.model].breaker == "open", "one failure opens the circuit"


async def test_health_settings_reach_the_router() -> None:
    clock = FakeClock()
    config = {
        **CONFIG,
        "health": {"window": 10, "seconds": 60},
        "breaker": {"failure_threshold": 100},
        "policy": {"default": {"max_attempts": 2}},
    }
    router = in_process(config, clock=clock)
    provider = router.providers["local"]
    assert isinstance(provider, MockProvider)
    ask = ModelRequest(messages=[Message.user("Is the invoice paid?")])

    provider.fail("small", TransientError("down"), times=1)
    assert (await router.complete(ask, scope=SCOPE)).model == "large"
    assert router.stats()["small"].reliability == pytest.approx(0.5)
    clock.advance(61)
    assert router.stats()["small"].reliability == 1.0, "the failure is older than a minute"


async def test_with_a_database_spending_and_quality_are_shared(routing_db: Database) -> None:
    clock = FakeClock()
    config = {**CONFIG, "policy": {"default": {"min_runs": 5}}}
    router = in_process(config, db=routing_db, clock=clock)
    assert isinstance(router.ledger, DbSpendLedger)
    await router.complete(ASK, scope=SCOPE)
    assert (await router.complete(ASK, scope=SCOPE)).model == "small", "the cheaper model scores higher"

    # another worker, built from the same configuration, sees what the first one spent
    other = in_process(config, db=routing_db, clock=clock)
    spent = await other.spend("tenant-a")
    assert spent["small"].calls == 2
    assert spent["small"].cost_usd > 0

    # and evals that say otherwise change what both of them choose
    store = DbQualityStore(routing_db, clock)
    await store.record(task_type="billing", model="small", passes=10, runs=40)
    await store.record(task_type="billing", model="large", passes=40, runs=40)
    clock.advance(60)  # scores are read again after a short while
    assert (await other.complete(ASK, scope=SCOPE)).model == "large"
    assert (await router.complete(ASK, scope=SCOPE)).model == "large"

    # stores passed in code win over the ones the database would give
    ledger, quality = InMemorySpendLedger(), InMemoryQualityStore(clock)
    mine = in_process(config, db=routing_db, clock=clock, ledger=ledger, quality=quality)
    assert mine.ledger is ledger
    assert (await mine.complete(ASK, scope=SCOPE)).model == "small"
    assert {model: spend.calls for model, spend in (await mine.spend("tenant-a")).items()} == {"small": 1}
