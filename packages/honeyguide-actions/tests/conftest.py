"""Fixtures for the action plane tests: a small set of lead actions and a seeded simulated CRM."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    ApprovalStore,
    Check,
    SafeActions,
    SimulatedCrm,
    Write,
)
from honeyguide.core import Principal, RunRecord, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, connect
from honeyguide.core.errors import NotFoundError
from honeyguide.core.testing import PG_DSN_ENV


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


class SetRating(BaseModel):
    lead_id: str
    rating: str


class Qualify(BaseModel):
    lead_id: str
    status: str
    score: int
    reason: str = ""


class MoveRegion(BaseModel):
    lead_id: str
    region: str


class Purge(BaseModel):
    lead_id: str


class CreateTask(BaseModel):
    subject: str
    owner_id: str
    who_id: str
    task_id: str | None = None


def build_registry() -> ActionRegistry:
    registry = ActionRegistry()

    @registry.action(
        "lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="medium"
    )
    def assign_owner(p: AssignOwner) -> Write:
        """Assign the lead to a sales rep."""
        return Write.update(p.lead_id, {"OwnerId": p.owner_id})

    @assign_owner.invariant
    async def owner_is_active(check: Check[AssignOwner]) -> str | None:
        owner = await check.read("User", check.params.owner_id)
        if owner is None or not owner.get("IsActive"):
            return "the new owner must be an active user"
        return None

    @assign_owner.invariant
    def lead_is_open(check: Check[AssignOwner]) -> str | None:
        if check.record is not None and check.record.get("Status") == "converted":
            return "a converted lead cannot be reassigned"
        return None

    @registry.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
    def set_rating(p: SetRating) -> Write:
        """Rate the lead hot, warm or cold."""
        return Write.update(p.lead_id, {"Rating": p.rating})

    @registry.action(
        "lead.qualify", connector="crm", object_type="Lead", fields=["Status", "Score", "RoutingReason"]
    )
    def qualify(p: Qualify) -> Write:
        """Record the outcome of qualification."""
        return Write.update(p.lead_id, {"Status": p.status, "Score": p.score, "RoutingReason": p.reason})

    @registry.action(
        "lead.move_region",
        connector="crm",
        object_type="Lead",
        fields=["Region"],
        risk="high",
        batch_key="region-moves",
    )
    def move_region(p: MoveRegion) -> Write:
        """Move the lead to another sales region."""
        return Write.update(p.lead_id, {"Region": p.region})

    @registry.action(
        "lead.purge",
        connector="crm",
        object_type="Lead",
        fields=["Status"],
        risk="critical",
        reversible=False,
    )
    def purge(p: Purge) -> Write:
        """Mark the lead as unqualified for good."""
        return Write.update(p.lead_id, {"Status": "unqualified"})

    @registry.action("task.create", connector="crm", object_type="Task")
    def create_task(p: CreateTask) -> Write:
        """Create a follow-up task for the lead's owner."""
        return Write.create(
            {"Subject": p.subject, "OwnerId": p.owner_id, "WhoId": p.who_id, "Status": "open"},
            record_id=p.task_id,
        )

    return registry


class RecordingSignaller:
    """Stands in for the runtime: remembers the signals the plane sent to runs, and knows which runs ended."""

    def __init__(self) -> None:
        self.signals: list[tuple[str, str, Any, str | None]] = []
        self.fail = False
        self.ended: dict[str, RunStatus] = {}
        self.deleted: set[str] = set()
        self.lookups: list[str] = []

    async def signal(
        self, run_id: str, name: str, payload: Any = None, *, dedupe_key: str | None = None
    ) -> bool:
        if self.fail:
            raise RuntimeError("the runtime is not reachable")
        if run_id in self.ended:
            return False
        if any(seen[3] == dedupe_key and dedupe_key is not None for seen in self.signals):
            return False
        self.signals.append((run_id, name, payload, dedupe_key))
        return True

    async def get(self, run_id: str) -> RunRecord:
        self.lookups.append(run_id)
        if self.fail:
            raise RuntimeError("the runtime is not reachable")
        if run_id in self.deleted:
            raise NotFoundError(f"run {run_id!r} not found")
        return RunRecord(
            run_id=run_id,
            tenant_id="tenant-a",
            principal=Principal(id="system"),
            workflow="routing",
            workflow_version="1",
            status=self.ended.get(run_id, RunStatus.WAITING),
        )


@pytest.fixture
def registry() -> ActionRegistry:
    return build_registry()


@pytest.fixture
def signaller() -> RecordingSignaller:
    return RecordingSignaller()


@pytest.fixture
async def world(crm: SimulatedCrm) -> SimulatedCrm:
    """The simulated CRM with a few users and leads for two tenants."""
    await crm.seed_many(
        "tenant-a",
        "User",
        {
            "u1": {"Name": "Ada", "IsActive": True, "Role": "ae", "Segment": "enterprise", "Region": "emea"},
            "u2": {"Name": "Grace", "IsActive": True, "Role": "ae", "Segment": "smb", "Region": "amer"},
            "u3": {"Name": "Linus", "IsActive": False, "Role": "ae", "Segment": "smb", "Region": "amer"},
        },
    )
    await crm.seed_many(
        "tenant-a",
        "Lead",
        {
            "L1": {
                "Company": "Acme",
                "Status": "new",
                "OwnerId": None,
                "Rating": "cold",
                "Score": 10,
                "Region": "emea",
                "Description": "Please call me about pricing.",
            },
            "L2": {"Company": "Globex", "Status": "new", "OwnerId": "u2", "Rating": "warm", "Region": "amer"},
            "L3": {"Company": "Initech", "Status": "converted", "OwnerId": "u2", "Region": "amer"},
        },
    )
    await crm.seed("tenant-b", "User", "u1", {"Name": "Bea", "IsActive": True})
    await crm.seed("tenant-b", "Lead", "L1", {"Company": "Other", "Status": "new", "OwnerId": None})
    return crm


PlaneFactory = Callable[..., Awaitable[ActionPlane]]


@pytest.fixture
def make_plane(
    db: Database, fake_clock: FakeClock, world: SimulatedCrm, registry: ActionRegistry
) -> PlaneFactory:
    """Build a migrated action plane on the test database. Keyword arguments go to ``ActionPlane``."""

    async def make(**options: Any) -> ActionPlane:
        options.setdefault("registry", registry)
        options.setdefault("connectors", {"crm": world})
        options.setdefault("clock", fake_clock)
        plane = ActionPlane(db, **options)
        await plane.migrate()
        return plane

    return make


@pytest.fixture
async def plane(make_plane: PlaneFactory) -> ActionPlane:
    return await make_plane()


@pytest.fixture(
    params=[
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            "postgres",
            id="postgres",
            marks=pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set"),
        ),
    ]
)
def ledger_url(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    """The URL of an empty database, which other processes can open too."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'ledger.db'}"
        return
    dsn = os.environ[PG_DSN_ENV]
    schema = f"hgtest_{uuid.uuid4().hex[:12]}"

    async def run(statement: str) -> None:
        async with connect(dsn) as db:
            await db.execute(statement)

    asyncio.run(run(f'CREATE SCHEMA "{schema}"'))
    yield f"{dsn}{'&' if '?' in dsn else '?'}search_path={schema}"
    asyncio.run(run(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture
def new_safe(ledger_url: str) -> Iterator[Callable[..., SafeActions]]:
    """Make a ``SafeActions`` on the test's database, the same one each time. They are closed at the end."""
    made: list[SafeActions] = []

    def make(**options: Any) -> SafeActions:
        options.setdefault("sweep_interval", None)
        made.append(SafeActions(ledger_url, migrate=True, **options))
        return made[-1]

    yield make
    for safe in made:
        safe.close()


@pytest.fixture
def approve_elsewhere(ledger_url: str) -> Callable[[str | None], None]:
    """Approve a request as another process does, such as ``honeyguide approvals approve``."""

    def approve(approval_id: str | None) -> None:
        assert approval_id is not None

        async def decide() -> None:
            async with connect(ledger_url) as db:
                dana = Scope(tenant_id="default", principal=Principal(id="dana", roles=("approver",)))
                await ApprovalStore(db).approve(approval_id, scope=dana)

        asyncio.run(decide())

    return approve
