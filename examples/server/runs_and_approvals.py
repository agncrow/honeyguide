"""Runs and approvals over HTTP: start a run, approve its change, and get told when it ends.

A CRM sync service starts a run with its own key. The run proposes a high-risk change, so
it waits for a person. Dana, an approver with a key of her own, finds the request in her
inbox, sees the exact change and approves it, sending the hash of the change she was
shown. A webhook receiver is told that an approval was asked for, that it was given, and
that the run completed, and it checks the signature of every request.

The service is driven in this process through httpx's ASGI transport, and the webhook
receiver is a function in this process too, so nothing listens on a port. The queue is
drained in the script, as a worker would.

Run it from the repository root::

    uv run python examples/server/runs_and_approvals.py
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, SimulatedCrm, Write
from honeyguide.core import END, START, Context, Graph
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime
from honeyguide.server import ApiKey, Webhook, WebhookDispatcher, api_app, verify_signature

actions = ActionRegistry()


class MoveRegion(BaseModel):
    lead_id: str
    region: str


@actions.action("lead.move_region", connector="crm", object_type="Lead", fields=["Region"], risk="high")
def move_region(p: MoveRegion) -> Write:
    """Move the lead to another sales region."""
    return Write.update(p.lead_id, {"Region": p.region})


class State(BaseModel):
    lead_id: str
    region: str
    outcome: str = ""


async def move(ctx: Context, state: State) -> dict[str, Any]:
    result = await ctx.propose(
        "lead.move_region",
        {"lead_id": state.lead_id, "region": state.region},
        rationale="The company moved its headquarters to Singapore.",
    )
    return {"outcome": result.status.value}


# --8<-- [start:keys]
api_keys = [
    # A service that starts runs. Its requests act for the tenant acme as the principal "api".
    ApiKey("key-for-the-crm-sync-0123", tenant="acme"),
    # A person who decides approvals, on the approvals page or through the API.
    ApiKey("key-for-dana-0123456789", tenant="acme", principal="dana", roles=("approver",)),
]
# --8<-- [end:keys]
SERVICE = {"authorization": "Bearer key-for-the-crm-sync-0123"}
DANA = {"authorization": "Bearer key-for-dana-0123456789"}

SECRET = "a-webhook-secret-of-32-characters"
received: list[str] = []


def receiver(request: httpx.Request) -> httpx.Response:
    """A webhook receiver, as your service would have it."""
    # --8<-- [start:receiver]
    body = request.content  # the raw body, before any JSON parsing
    if not verify_signature(
        SECRET,
        body,
        signature=request.headers["honeyguide-signature"],
        timestamp=request.headers["honeyguide-timestamp"],
    ):
        return httpx.Response(401)
    event = json.loads(body)
    # --8<-- [end:receiver]
    data = event["data"]
    about = data.get("summary") or f"run of {data.get('workflow')}"
    received.append(f"{event['type']}: {about}")
    return httpx.Response(204)


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm})
    runtime = Runtime(db, actions=plane, connectors={"crm": crm})
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    graph = Graph("move", State)
    graph.add_node("move", move)
    graph.add_edge(START, "move")
    graph.add_edge("move", END)
    runtime.register(graph)
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "Region": "emea"})

    # --8<-- [start:app]
    app = api_app(runtime, plane=plane, api_keys=api_keys)
    # --8<-- [end:app]
    # api_app sends webhooks from a dispatcher like this one. Here it posts to the function above.
    webhooks = WebhookDispatcher(
        db,
        [Webhook("https://ops.example.com/honeyguide", secret=SECRET)],
        client=httpx.AsyncClient(transport=httpx.MockTransport(receiver)),
    )
    await webhooks.migrate()
    await webhooks.tick()  # its first round: what happens from now on is sent

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://honeyguide") as http:
        print("== The CRM sync service starts a run ==")
        # --8<-- [start:start]
        response = await http.post(
            "/v1/runs",
            headers=SERVICE,
            json={
                "workflow": "move",
                "input": {"lead_id": "L1", "region": "apac"},
                "idempotency_key": "crm-sync-4711",
            },
        )
        run = response.json()
        # --8<-- [end:start]
        print(f"POST /v1/runs answers {response.status_code}: run {run['status']}")
        again = await http.post(
            "/v1/runs",
            headers=SERVICE,
            json={
                "workflow": "move",
                "input": {"lead_id": "L1", "region": "apac"},
                "idempotency_key": "crm-sync-4711",
            },
        )
        print(f"sent again with the same key: the same run, {again.json()['run_id'] == run['run_id']}")
        no_key = await http.get(f"/v1/runs/{run['run_id']}")
        print(f"a request without a key: {no_key.status_code} {no_key.json()['error']['type']}")

        await runtime.drain()  # what a worker does
        waiting = (await http.get(f"/v1/runs/{run['run_id']}", headers=SERVICE)).json()
        print(f"the run is {waiting['status']}")
        await webhooks.tick()

        print("\n== Dana decides ==")
        # --8<-- [start:approve]
        inbox = (await http.get("/v1/approvals/inbox", headers=DANA)).json()["approvals"]
        request = inbox[0]
        decided = await http.post(
            f"/v1/approvals/{request['approval_id']}/approve",
            headers=DANA,
            json={"diff_hash": request["diff_hash"], "comment": "Checked with the account owner."},
        )
        # --8<-- [end:approve]
        print(f"in her inbox: {request['summary']} ({request['risk']} risk)")
        print(f"  because: {request['reasons'][0]}")
        for change in request["diff"]["changes"]:
            print(f"  the change: {change['field']} from {change['before']!r} to {change['after']!r}")
        print(f"POST /v1/approvals/.../approve answers {decided.status_code}: {decided.json()['status']}")
        stale = await http.post(
            f"/v1/approvals/{request['approval_id']}/reject", headers=DANA, json={"comment": "Too late."}
        )
        print(f"deciding it again: {stale.status_code} {stale.json()['error']['message']}")
        await webhooks.tick()

        await runtime.drain()
        # --8<-- [start:events]
        answer = (await http.get(f"/v1/runs/{run['run_id']}/events", headers=SERVICE)).json()
        # --8<-- [end:events]
        types = [event["type"] for event in answer["events"]]
        print(f"\n== The run ==\nGET /v1/runs/.../events: {answer['status']}, from {types[0]} to {types[-1]}")
        done = (await http.get(f"/v1/runs/{run['run_id']}", headers=SERVICE)).json()
        print(f"result: {done['result']}")
        lead = await crm.get("acme", "Lead", "L1")
        assert lead is not None
        print(f"the lead's region in the CRM: {lead.fields['Region']}")
        await webhooks.tick()

    print("\n== What the webhook receiver was told ==")
    for line in received:
        print(line)
    await webhooks.aclose()
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
