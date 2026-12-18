"""One worker process of ``test_crash_in_processes.py``.

::

    python crash_worker.py DATABASE_URL SCHEMA LEAD_ID CALLS_FILE [FAULT]

It assigns one lead of the reference application on a database that outlives the
process, and prints a report as its last line of output. The test starts it with
``HONEYGUIDE_CRASHPOINT`` set, so that it dies at a chosen place, and starts it again to
take the run over. ``FAULT`` makes the simulated CRM misbehave once on its next update.

Every call that reaches the model gateway is noted in ``CALLS_FILE`` before it is passed
on. The journal says what was recorded. The file says what was done, and the test
compares the two.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from typing import Any

from honeyguide.actions import PlaneSettings
from honeyguide.core import Principal, RunStatus, Scope
from honeyguide.core.db import connect
from honeyguide.core.llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelGateway,
    ModelRequest,
    ModelResponse,
)
from honeyguide.runtime import RuntimeSettings
from lead_assignment.app import build_app, build_router
from lead_assignment.data import LEADS, seed
from lead_assignment.workflow import WORKFLOW

TENANT = "acme"
SCOPE = Scope.system(TENANT, "lead-router")
DANA = Scope(tenant_id=TENANT, principal=Principal(id="dana", roles=("approver",)))

# A dead worker keeps its run for the length of a lease, and its write for the length of a
# claim. Both are short here, so that the process that takes over does not wait long.
LEASE_SECONDS = 0.6
PATIENCE_SECONDS = 60.0


class Noted:
    """A model gateway that writes every call to a file before it passes the call on."""

    def __init__(self, inner: ModelGateway, path: str) -> None:
        self._inner = inner
        self._path = path

    def _note(self, request: ModelRequest) -> None:
        line = json.dumps({"pid": os.getpid(), "task_type": request.task_type})
        with open(self._path, "a", encoding="utf-8") as file:
            file.write(line + "\n")
            file.flush()
            os.fsync(file.fileno())

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        self._note(request)
        return await self._inner.complete(request, scope=scope, context=context)

    def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        self._note(request)
        return self._inner.stream(request, scope=scope, context=context)

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        return await self._inner.embed(request, scope=scope, context=context)


async def work(db_url: str, schema: str, lead_id: str, calls_file: str, fault: str) -> dict[str, Any]:
    options = {"schema": schema} if schema else {}
    database = connect(db_url, **options)
    await database.open()
    router = build_router(database)
    app = await build_app(
        database,
        model=Noted(router, calls_file),
        runtime_settings=RuntimeSettings(lease_seconds=LEASE_SECONDS, heartbeat_seconds=LEASE_SECONDS / 3),
        plane_settings=PlaneSettings(claim_seconds=LEASE_SECONDS, write_timeout=LEASE_SECONDS / 2),
    )
    try:
        if await app.crm.get(TENANT, "Lead", next(iter(LEADS))) is None:
            await seed(app.crm, app.memory, TENANT)
            if fault:
                await app.crm.inject(fault, operation="update")  # type: ignore[arg-type]

        # The key makes the second process find the run of the first.
        record = await app.runtime.start(
            WORKFLOW, {"lead_id": lead_id}, scope=SCOPE, idempotency_key=f"lead:{lead_id}"
        )
        give_up = time.monotonic() + PATIENCE_SECONDS
        while time.monotonic() < give_up:
            record = await app.runtime.drive(record.run_id)
            if record.status.terminal:
                break
            if record.status is RunStatus.WAITING:
                for request in await app.plane.approvals.inbox(DANA):
                    if request.run_id == record.run_id:
                        await app.plane.approvals.approve(request.approval_id, scope=DANA)
            # Still running or queued: the lease of the process that died has not run out yet.
            await asyncio.sleep(0.05)

        trace = await app.runtime.trace(record.run_id)
        actions = await app.plane.list_actions(scope=SCOPE, run_id=record.run_id)
        approvals = await app.plane.approvals.list_requests(tenant_id=TENANT, status=None)
        writes = await app.crm.writes(TENANT)
        lead = await app.crm.get(TENANT, "Lead", lead_id)
        return {
            "status": record.status.value,
            "error": record.error,
            "state": {
                key: record.state.get(key)
                for key in ("segment", "region", "rating", "score", "owner_id", "outcome")
            },
            "node_path": trace.node_path(),
            "calls": [[call.kind, call.name, call.status] for call in trace.calls()],
            "actions": sorted(
                [action.proposal.action, action.state.value, action.proposal.params] for action in actions
            ),
            "approvals": sorted([request.action, request.status.value] for request in approvals),
            "writes": [
                [
                    write.object_type,
                    write.record_id,
                    write.operation,
                    write.changes,
                    write.version_before,
                    write.version_after,
                ]
                for write in writes
            ],
            "lead": {"fields": lead.fields, "version": lead.version} if lead is not None else None,
            "faults_waiting": [waiting.kind for waiting in await app.crm.faults()],
        }
    finally:
        await router.aclose()
        await app.close()


if __name__ == "__main__":
    url, schema_name, lead, calls, *rest = sys.argv[1:]
    report = asyncio.run(work(url, schema_name, lead, calls, rest[0] if rest else ""))
    print(json.dumps(report, sort_keys=True, default=str))
