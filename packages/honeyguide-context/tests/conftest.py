"""Fixtures shared by the memory tests."""

from __future__ import annotations

import pytest

from honeyguide.context import Memory
from honeyguide.core import Scope

KNOWLEDGE = {
    "routing": (
        "Lead routing",
        "Leads from EMEA with more than 500 employees go to the enterprise team. "
        "Smaller leads go to the regional queue.",
    ),
    "refunds": (
        "Refund policy",
        "Refunds are issued within 14 days of purchase. Enterprise customers get 30 days.",
    ),
    "hours": ("Office hours", "The support desk is open from 9 to 17 on weekdays."),
    "security": (
        "Security review",
        "Every enterprise deal needs a security review before the contract is signed.",
    ),
}


@pytest.fixture
def acme() -> Scope:
    return Scope.system("acme")


@pytest.fixture
async def kb(memory: Memory, acme: Scope) -> Memory:
    """Memory with four reviewed knowledge-base articles for the tenant ``acme``."""
    for key, (title, text) in KNOWLEDGE.items():
        result = await memory.ingest(
            text, scope=acme, trust="tenant_verified", key=key, title=title, source=f"kb:{key}"
        )
        assert result.accepted and not result.quarantined
    return memory
