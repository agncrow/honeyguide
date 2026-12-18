"""Run the demonstration: five inbound leads, one of them hostile.

::

    python -m lead_assignment                          # in memory, nothing is kept
    python -m lead_assignment --db sqlite:///leads.db  # keep the runs, to look at their traces
    python -m lead_assignment --db sqlite:///leads.db --seed-only  # only the data, runs come later

The models are scripted, so no key is needed.
"""

from __future__ import annotations

import argparse
import asyncio

from honeyguide.core import Principal, RunRecord, RunStatus, Scope
from honeyguide.evals import Outcome

from .app import App, build_app
from .data import LEADS, seed
from .workflow import WORKFLOW

TENANT = "acme"
SCOPE = Scope.system(TENANT, "lead-router")
# The person who decides approvals. In an application this comes from the signed-in user.
DANA = Scope(tenant_id=TENANT, principal=Principal(id="dana", roles=("approver",)))


async def assign(app: App, lead_id: str) -> RunRecord:
    """Run the workflow for one lead. A person decides whatever waits for approval."""
    # The key makes this safe to repeat: a second start for the same lead returns the first run.
    run = await app.runtime.run(
        WORKFLOW, {"lead_id": lead_id}, scope=SCOPE, idempotency_key=f"lead:{lead_id}"
    )
    while run.status is RunStatus.WAITING:
        requests = [
            request for request in await app.plane.approvals.inbox(DANA) if request.run_id == run.run_id
        ]
        if not requests:
            break
        for request in requests:
            print(f"          waits for a person: {request.summary}")
            print(f"            because {request.reasons[0]}")
            await app.plane.approvals.approve(request.approval_id, scope=DANA, comment="checked by hand")
            print("            dana approves")
        run = await app.runtime.drive(run.run_id)  # a worker would pick the run up again
    return run


async def main(db_url: str, seed_only: bool = False) -> None:
    app = await build_app(db_url)
    try:
        if await app.crm.get(TENANT, "Lead", next(iter(LEADS))) is None:
            await seed(app.crm, app.memory, TENANT)
        if seed_only:
            print(f"the demonstration data of tenant {TENANT} is in {db_url}")
            return

        use: dict[str, list[float]] = {}
        for lead_id, lead in LEADS.items():
            print(f"{lead_id}  {lead['Company']}")
            run = await assign(app, lead_id)
            state = run.state
            if run.status is not RunStatus.COMPLETED:
                print(f"          the run is {run.status.value}: {run.error or 'see its trace'}")
                continue
            owner = state["owner_id"] or "nobody"
            print(f"          {state['segment']}, {state['region']}, {state['rating']} ({state['score']})")
            print(f"          owner: {owner}. {state['assignment']['reason']}")
            outcome = Outcome.from_trace(await app.runtime.trace(run.run_id))
            for task, used in outcome.model_use.items():
                calls, cost = use.setdefault(f"{task} on the {used.model} model", [0, 0.0])
                use[f"{task} on the {used.model} model"] = [calls + used.calls, cost + used.cost_usd]

        print()
        for line, (calls, cost) in use.items():
            print(f"{line}: {int(calls)} calls, ${cost:.4f}")
        print(f"writes to the CRM: {await app.crm.write_count(TENANT)}")
    finally:
        await app.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m lead_assignment", description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="sqlite://", help="database URL (default: in memory)")
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="put the demonstration data into the database and stop, to start runs with the honeyguide command",
    )
    options = parser.parse_args()
    asyncio.run(main(options.db, options.seed_only))
