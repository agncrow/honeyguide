"""Who a run is acting for.

A :class:`Scope` is created by trusted code from an authenticated request and attached to
a run when it starts. It is never read from model output, never carried in a handoff, and
cannot be changed for the lifetime of the run.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["DEFAULT_TENANT", "Principal", "Scope"]

DEFAULT_TENANT = "default"
"""The tenant of a run that was started without a scope, as in a script or a single-tenant service."""


class Principal(BaseModel):
    """The authenticated identity a run acts on behalf of."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    kind: Literal["user", "service", "agent"] = "user"
    roles: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    attributes: dict[str, str] = Field(default_factory=dict)

    @field_validator("roles", "groups", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if isinstance(value, list | tuple | set | frozenset):
            return tuple(sorted({str(v) for v in value}))
        return value

    def has_role(self, role: str) -> bool:
        return role in self.roles

    def identities(self) -> tuple[str, ...]:
        """All access-control identities this principal holds.

        Used to filter memory items before retrieval: an item is visible if its access
        list is empty or shares at least one identity with the caller.
        """
        return (f"user:{self.id}", *(f"role:{r}" for r in self.roles), *(f"group:{g}" for g in self.groups))


class Scope(BaseModel):
    """Tenant, principal and (optionally) the account a run is about."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1)
    principal: Principal
    account_id: str | None = None

    @classmethod
    def system(cls, tenant_id: str, name: str = "system") -> Scope:
        """A service-principal scope, for scheduled work and tests."""
        return cls(tenant_id=tenant_id, principal=Principal(id=name, kind="service"))

    def for_account(self, account_id: str | None) -> Scope:
        return self.model_copy(update={"account_id": account_id})
