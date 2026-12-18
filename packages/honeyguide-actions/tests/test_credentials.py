"""Credentials are fetched just in time, per tenant, and never show up in a log."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from honeyguide.actions import (
    CallableCredentials,
    Credential,
    CredentialBroker,
    CredentialSource,
    EnvCredentials,
    StaticCredentials,
)
from honeyguide.core import Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError

A = Scope.system("tenant-a")
B = Scope.system("tenant-b")


def test_a_credential_never_prints_its_secret() -> None:
    credential = Credential(
        name="crm",
        secret=SecretStr("s3cr3t-token"),
        expires_at=1_700_000_100.0,
        attributes={"instance_url": "https://crm.example"},
    )

    for text in (repr(credential), str(credential), f"{credential}", credential.model_dump_json()):
        assert "s3cr3t-token" not in text
    assert repr(credential) == "Credential(name='crm', kind='bearer', secret='***', expires_at=1700000100.0)"
    assert credential.reveal() == "s3cr3t-token"
    assert credential.attributes["instance_url"] == "https://crm.example"


def test_a_credential_knows_when_it_must_no_longer_be_used() -> None:
    forever = Credential(name="a", secret=SecretStr("x"))
    short = Credential(name="b", secret=SecretStr("x"), expires_at=100.0)

    assert not forever.expired(10**12)
    assert not short.expired(99.0) and short.expired(100.0)
    assert short.expired(50.0, margin=60.0)


async def test_static_credentials_prefer_the_tenants_own_entry() -> None:
    source = StaticCredentials(
        {"crm": "shared", "tenant-b/crm": Credential(name="crm", secret=SecretStr("only-b"), kind="api_key")}
    )

    ours = await source.fetch("crm", A)
    theirs = await source.fetch("crm", B)

    assert ours is not None and ours.reveal() == "shared" and ours.kind == "bearer"
    assert theirs is not None and theirs.reveal() == "only-b" and theirs.kind == "api_key"
    assert await source.fetch("erp", A) is None
    assert isinstance(source, CredentialSource)


async def test_environment_credentials_are_looked_up_per_tenant_and_then_globally() -> None:
    environ = {
        "HONEYGUIDE_CRED_SALESFORCE_PROD": "global",
        "HONEYGUIDE_CRED_TENANT_B__SALESFORCE_PROD": "only-b",
        "HONEYGUIDE_CRED_EMPTY": "",
    }
    source = EnvCredentials(environ=environ)

    ours = await source.fetch("salesforce-prod", A)
    theirs = await source.fetch("salesforce-prod", B)

    assert ours is not None and ours.reveal() == "global"
    assert theirs is not None and theirs.reveal() == "only-b"
    assert await source.fetch("empty", A) is None and await source.fetch("missing", A) is None


async def test_environment_credentials_read_the_real_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_SECRET_CRM", "from-env")
    credential = await EnvCredentials(prefix="APP_SECRET_").fetch("crm", A)
    assert credential is not None and credential.reveal() == "from-env"


async def test_a_function_can_be_a_source() -> None:
    async def vault(name: str, scope: Scope) -> str | None:
        return f"{scope.tenant_id}:{name}" if name == "crm" else None

    def exchange(name: str, scope: Scope) -> Credential:
        return Credential(name=name, secret=SecretStr("fresh"), expires_at=500.0)

    from_vault = await CallableCredentials(vault).fetch("crm", A)
    assert from_vault is not None and from_vault.reveal() == "tenant-a:crm"
    assert await CallableCredentials(vault).fetch("erp", A) is None
    exchanged = await CallableCredentials(exchange).fetch("crm", A)
    assert exchanged is not None and exchanged.expires_at == 500.0


async def test_the_broker_asks_sources_in_order_and_caches_per_tenant() -> None:
    calls: list[tuple[str, str]] = []

    def vault(name: str, scope: Scope) -> str | None:
        calls.append((scope.tenant_id, name))
        return f"vault-{scope.tenant_id}" if name == "crm" else None

    broker = CredentialBroker(
        CallableCredentials(vault), StaticCredentials({"crm": "static", "erp": "static-erp"})
    )

    assert (await broker.get("crm", A)).reveal() == "vault-tenant-a"
    assert (await broker.get("crm", A)).reveal() == "vault-tenant-a"
    assert (await broker.get("crm", B)).reveal() == "vault-tenant-b"
    assert (await broker.get("erp", A)).reveal() == "static-erp"
    assert calls == [("tenant-a", "crm"), ("tenant-b", "crm"), ("tenant-a", "erp")]


async def test_the_broker_refreshes_a_credential_shortly_before_it_expires() -> None:
    clock = FakeClock(1000.0)
    issued: list[float] = []

    def token_endpoint(name: str, scope: Scope) -> Credential:
        issued.append(clock.now())
        return Credential(name=name, secret=SecretStr(f"token-{len(issued)}"), expires_at=clock.now() + 600)

    broker = CredentialBroker(CallableCredentials(token_endpoint), clock=clock, refresh_margin=60)

    assert (await broker.get("crm", A)).reveal() == "token-1"
    clock.advance(539)
    assert (await broker.get("crm", A)).reveal() == "token-1"
    clock.advance(1)  # sixty seconds before expiry
    assert (await broker.get("crm", A)).reveal() == "token-2"
    assert issued == [1000.0, 1540.0]


async def test_the_broker_skips_expired_credentials_and_reports_when_there_is_none() -> None:
    clock = FakeClock(1000.0)
    stale = StaticCredentials({"crm": Credential(name="crm", secret=SecretStr("old"), expires_at=900.0)})
    broker = CredentialBroker(stale, StaticCredentials({"crm": "good"}), clock=clock)

    assert (await broker.get("crm", A)).reveal() == "good"
    with pytest.raises(
        ConfigurationError, match="no credential named 'erp' is available for tenant 'tenant-a'"
    ):
        await broker.get("erp", A)
    with pytest.raises(ConfigurationError, match="at least one source"):
        CredentialBroker()


async def test_cached_credentials_can_be_forgotten_after_the_target_rejects_them() -> None:
    version = 1

    def source(name: str, scope: Scope) -> str:
        return f"{name}-v{version}"

    broker = CredentialBroker(CallableCredentials(source))
    for scope in (A, B):
        await broker.get("crm", scope)
        await broker.get("erp", scope)
    version = 2

    broker.invalidate("crm", tenant_id="tenant-a")
    assert (await broker.get("crm", A)).reveal() == "crm-v2"
    assert (await broker.get("crm", B)).reveal() == "crm-v1"
    broker.invalidate(tenant_id="tenant-b")
    assert (await broker.get("crm", B)).reveal() == "crm-v2" and (
        await broker.get("erp", B)
    ).reveal() == "erp-v2"
    assert (await broker.get("erp", A)).reveal() == "erp-v1"
    broker.invalidate()
    assert (await broker.get("erp", A)).reveal() == "erp-v2"
