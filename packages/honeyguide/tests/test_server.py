"""Runs, run events and approvals over HTTP, on the lead-assignment example.

The service is driven in process through httpx's ASGI transport, so nothing listens on a
port. Runs are executed by draining the queue in the test, as a worker would.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, connect
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.provenance import Provenance, TrustLevel
from honeyguide.runtime import Runtime
from honeyguide.server import ApiKey, api_app
from lead_assignment.app import App, build_app
from lead_assignment.data import seed

KEY = "key-for-acme-0123456789"
FRONT_END = "key-for-the-approvals-page-0123"
OTHER = "key-for-globex-0123456789"
WORKFLOW = "lead-assignment"


@pytest.fixture
async def app(db: Database) -> AsyncIterator[App]:
    built = await build_app(db, clock=FakeClock())
    await seed(built.crm, built.memory, "acme")
    try:
        yield built
    finally:
        assert built.router is not None
        await built.router.aclose()


@pytest.fixture
async def client(app: App) -> AsyncIterator[httpx.AsyncClient]:
    service = api_app(
        app.runtime,
        plane=app.plane,
        api_keys=[
            ApiKey(KEY, tenant="acme"),
            ApiKey(FRONT_END, tenant="acme", principal="approvals-page", acts_for_users=True),
            ApiKey(OTHER, tenant="globex"),
        ],
    )
    service._poll_interval = 0.01
    transport = httpx.ASGITransport(app=service)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://honeyguide.test", headers={"authorization": f"Bearer {KEY}"}
    ) as http:
        yield http


def as_dana() -> dict[str, str]:
    return {"authorization": f"Bearer {FRONT_END}", "honeyguide-user": "dana", "honeyguide-roles": "approver"}


async def start(client: httpx.AsyncClient, lead_id: str, **extra: Any) -> dict[str, Any]:
    response = await client.post(
        "/v1/runs", json={"workflow": WORKFLOW, "input": {"lead_id": lead_id}, **extra}
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def sse(text: str) -> list[dict[str, Any]]:
    """Server-sent events as dictionaries with their id, event and parsed data."""
    events = []
    for block in text.strip().split("\n\n"):
        fields: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            name, _, value = line.partition(": ")
            fields[name] = json.loads(value) if name == "data" else value
        if fields:
            events.append(fields)
    return events


# -- keys and tenants ------------------------------------------------------------------------------


async def test_the_health_check_needs_no_key_and_everything_else_does(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/health", headers={"authorization": ""})).json() == {"status": "ok"}

    missing = await client.get("/v1/runs", headers={"authorization": ""})
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.json()["error"]["type"] == "unauthorized"
    assert (await client.get("/v1/runs", headers={"authorization": "Bearer wrong"})).status_code == 401
    assert (await client.get("/v1/nothing")).status_code == 404
    wrong_method = await client.delete("/v1/runs")
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "GET, POST"


async def test_a_key_keeps_its_tenant_and_only_a_front_end_may_name_a_user(app: App) -> None:
    service = api_app(
        app.runtime,
        api_keys=[ApiKey(KEY, tenant="acme"), ApiKey(OTHER, tenant=None, principal="admin")],
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service), base_url="http://t") as http:
        acme = {"authorization": f"Bearer {KEY}"}
        assert (await http.get("/v1/runs", headers={**acme, "honeyguide-tenant": "acme"})).status_code == 200
        other = await http.get("/v1/runs", headers={**acme, "honeyguide-tenant": "globex"})
        assert other.status_code == 403
        user = await http.get("/v1/runs", headers={**acme, "honeyguide-user": "dana"})
        assert (user.status_code, user.json()["error"]["message"]) == (403, "this key may not act for a user")

        any_tenant = {"authorization": f"Bearer {OTHER}"}
        assert (await http.get("/v1/runs", headers=any_tenant)).status_code == 400
        assert (await http.get("/v1/runs", headers={**any_tenant, "honeyguide-tenant": "globex"})).json() == {
            "runs": []
        }

    with pytest.raises(ConfigurationError, match="at least one API key"):
        api_app(app.runtime)
    with pytest.raises(ConfigurationError, match="the same"):
        api_app(app.runtime, api_keys=[KEY, KEY])
    anonymous = api_app(app.runtime, allow_anonymous=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=anonymous), base_url="http://t") as http:
        assert (await http.get("/v1/runs")).json() == {"runs": []}


# -- runs ------------------------------------------------------------------------------------------


async def test_a_run_is_started_executed_and_shown_to_its_own_tenant_only(
    app: App, client: httpx.AsyncClient
) -> None:
    run = await start(client, "L-1001", tags={"source": "api"})
    assert (run["status"], run["tenant_id"], run["principal"]["id"]) == ("queued", "acme", "api")
    assert run["tags"] == {"source": "api"}

    await app.runtime.drain()

    shown = (await client.get(f"/v1/runs/{run['run_id']}")).json()
    assert shown["status"] == "completed"
    assert shown["result"]["owner_id"] == "ada"
    listed = (await client.get("/v1/runs", params={"status": "completed"})).json()["runs"]
    assert [item["run_id"] for item in listed] == [run["run_id"]]
    assert (await client.get("/v1/runs", params={"status": "queued"})).json() == {"runs": []}
    assert (await client.get("/v1/runs", params={"status": "sleeping"})).status_code == 400
    assert (await client.get("/v1/runs", params={"limit": "0"})).status_code == 400

    globex = {"authorization": f"Bearer {OTHER}"}
    hidden = await client.get(f"/v1/runs/{run['run_id']}", headers=globex)
    assert (hidden.status_code, hidden.json()["error"]["type"]) == (404, "not_found")
    assert (await client.get("/v1/runs", headers=globex)).json() == {"runs": []}
    assert (await client.get(f"/v1/runs/{run['run_id']}/events", headers=globex)).status_code == 404


async def test_one_idempotency_key_gives_one_run(client: httpx.AsyncClient) -> None:
    first = await start(client, "L-1002", idempotency_key="lead:L-1002")
    again = await client.post(
        "/v1/runs",
        json={"workflow": WORKFLOW, "input": {"lead_id": "L-1002"}},
        headers={"idempotency-key": "lead:L-1002"},
    )
    assert again.json()["run_id"] == first["run_id"]
    assert len((await client.get("/v1/runs")).json()["runs"]) == 1


async def test_input_is_the_callers_own_unless_it_says_it_came_from_outside(
    app: App, client: httpx.AsyncClient
) -> None:
    user = await start(client, "L-1001")
    external = await start(client, "L-1002", input_trust="external")
    trust = {}
    for run in (external, user):
        stored = await app.runtime.store.get_run(run["run_id"])
        trust[run["run_id"]] = Provenance.model_validate(stored.checkpoint.taint["lead_id"]).min_trust
    assert trust == {user["run_id"]: TrustLevel.USER, external["run_id"]: TrustLevel.EXTERNAL}


async def test_requests_that_cannot_start_a_run_say_why(client: httpx.AsyncClient) -> None:
    unknown = await client.post("/v1/runs", json={"workflow": "nope"})
    assert (unknown.status_code, unknown.json()["error"]["type"]) == (404, "not_found")
    bad_input = await client.post("/v1/runs", json={"workflow": WORKFLOW, "input": {"lead": 1}})
    assert (bad_input.status_code, bad_input.json()["error"]["type"]) == (422, "invalid_input")
    extra = await client.post("/v1/runs", json={"workflow": WORKFLOW, "colour": "blue"})
    assert extra.status_code == 422
    assert "colour" in extra.json()["error"]["message"]
    not_json = await client.post("/v1/runs", content=b"{nope", headers={"content-type": "application/json"})
    assert (not_json.status_code, not_json.json()["error"]["message"]) == (400, "the body is not JSON")
    a_list = await client.post("/v1/runs", json=[1, 2])
    assert a_list.status_code == 400


@pytest.mark.parametrize(
    ("path", "body", "status", "said"),
    [
        ("/v1/runs", '{"workflow": "x", "input": {"a": %s}}' % ("[" * 100_000), 400, "nested too deeply"),
        ("/v1/runs", '{"workflow": "lead-assignment", "start_at": NaN}', 400, "not JSON"),
        ("/v1/runs", '{"workflow": "lead-assignment", "input": {"lead_id": Infinity}}', 400, "not JSON"),
        (
            "/v1/runs",
            '{"workflow": "lead-assignment", "input": {"lead_id": "L-1"}, "start_at": 1e999}',
            422,
            "time",
        ),
        (
            "/v1/runs",
            '{"workflow": "lead-assignment", "input": {"lead_id": "L-1"}, "priority": 1%s}' % ("0" * 12),
            422,
            "32 bits",
        ),
        (
            "/v1/runs",
            '{"workflow": "lead-assignment", "idempotency_key": "%s"}' % ("é" * 501),
            422,
            "at most 1000 bytes",
        ),
        (
            "/v1/runs/run_1/signals",
            '{"name": "go", "dedupe_key": "%s"}' % ("k" * 1001),
            422,
            "at most 1000 bytes",
        ),
        ("/v1/events/lead.created", '{"dedupe_key": "%s"}' % ("k" * 1001), 422, "at most 1000 bytes"),
        (
            "/v1/runs",
            r'{"workflow": "lead-assignment", "idempotency_key": "\ud83d"}',
            422,
            "half of a surrogate pair",
        ),
    ],
    ids=[
        "deep",
        "nan",
        "infinity",
        "never",
        "priority",
        "key",
        "signal-key",
        "event-key",
        "half-a-character",
    ],
)
async def test_a_body_nobody_should_send_is_refused_and_not_a_failure(
    client: httpx.AsyncClient, path: str, body: str, status: int, said: str
) -> None:
    answer = await client.post(path, content=body.encode())
    assert (answer.status_code, said in answer.json()["error"]["message"]) == (status, True), answer.text


async def test_a_key_in_a_header_has_the_same_limit(client: httpx.AsyncClient) -> None:
    body = {"workflow": WORKFLOW, "input": {"lead_id": "L-1001"}}
    fits = await client.post("/v1/runs", json=body, headers={"idempotency-key": "k" * 1000})
    assert fits.status_code == 201
    long = await client.post("/v1/runs", json=body, headers={"idempotency-key": "k" * 1001})
    assert (long.status_code, "at most 1000 bytes" in long.text) == (422, True)


async def test_a_last_event_id_that_is_not_one_of_ours_is_ignored(
    app: App, client: httpx.AsyncClient
) -> None:
    run = await start(client, "L-1001")
    await app.runtime.drain()
    url = f"/v1/runs/{run['run_id']}/events"
    whole = sse((await client.get(url, headers={"accept": "text/event-stream"})).text)
    assert whole[-1]["event"] == "end"
    for strange in ("²", "9" * 5000, "9" * 30, "-1", "soon"):
        answer = await client.get(
            url, headers=[(b"accept", b"text/event-stream"), (b"last-event-id", strange.encode("latin-1"))]
        )
        assert answer.status_code == 200
        assert sse(answer.text) == whole


async def test_characters_that_look_like_line_ends_do_not_cut_an_event_in_two(
    app: App, client: httpx.AsyncClient
) -> None:
    """Python's splitlines, and httpx with it, ends a line at U+2028, U+2029 and U+0085."""
    odd = "L-1001\u2028\u2029\u0085"
    run = await start(client, odd)
    await app.runtime.drain()
    headers = {"accept": "text/event-stream"}
    async with client.stream("GET", f"/v1/runs/{run['run_id']}/events", headers=headers) as stream:
        lines = [line async for line in stream.aiter_lines() if line.startswith("data: ")]
    events = [json.loads(line.removeprefix("data: ")) for line in lines]
    assert events[0]["type"] == "run.created"
    assert odd in json.dumps(events, ensure_ascii=False)


async def test_a_runs_events_come_as_json_and_as_a_stream(app: App, client: httpx.AsyncClient) -> None:
    run = await start(client, "L-1001")
    run_id = run["run_id"]

    # The stream is opened before the run executes and follows it to the end.
    stream, _ = await asyncio.gather(
        client.get(f"/v1/runs/{run_id}/events", headers={"accept": "text/event-stream"}),
        app.runtime.drain(),
    )
    assert stream.headers["content-type"] == "text/event-stream"
    events = sse(stream.text)
    assert events[0]["event"] == "run.created"
    assert events[-1]["event"] == "end"
    assert events[-1]["data"]["status"] == "completed"
    seqs = [int(event["id"]) for event in events[:-1]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert events[-2]["event"] == "run.completed"

    listed = (await client.get(f"/v1/runs/{run_id}/events")).json()
    assert listed["status"] == "completed"
    assert [event["seq"] for event in listed["events"]] == seqs
    tail = (await client.get(f"/v1/runs/{run_id}/events", params={"after": seqs[-3]})).json()["events"]
    assert [event["seq"] for event in tail] == seqs[-2:]

    # A broken stream resumes after the last event it received.
    resumed = await client.get(
        f"/v1/runs/{run_id}/events", headers={"accept": "text/event-stream", "last-event-id": str(seqs[-2])}
    )
    assert [event.get("id") for event in sse(resumed.text)] == [str(seqs[-1]), None]

    trace = (await client.get(f"/v1/runs/{run_id}/trace")).json()
    assert trace["run"]["run_id"] == run_id
    assert len(trace["events"]) == len(seqs)


async def test_runs_are_signalled_cancelled_and_retried(app: App, client: httpx.AsyncClient) -> None:
    queued = await start(client, "L-1001")
    cancelled = await client.post(f"/v1/runs/{queued['run_id']}/cancel")
    assert cancelled.json() == {"cancelled": True}
    await app.runtime.drain()
    assert (await client.get(f"/v1/runs/{queued['run_id']}")).json()["status"] == "cancelled"

    signal = await client.post(f"/v1/runs/{queued['run_id']}/signals", json={"name": "nudge"})
    assert signal.json() == {"delivered": False}, "the run has ended"
    assert (await client.post(f"/v1/runs/{queued['run_id']}/retry")).json() == {"requeued": False}
    assert (await client.post("/v1/runs/run_missing/cancel")).status_code == 404
    assert (await client.post(f"/v1/runs/{queued['run_id']}/signals", json={})).status_code == 422


async def test_an_application_event_starts_the_workflows_that_listen_once(
    app: App, client: httpx.AsyncClient
) -> None:
    app.runtime.on_event("lead.created", WORKFLOW)
    body = {"payload": {"lead_id": "L-1002"}, "dedupe_key": "crm-event-7"}
    first = (await client.post("/v1/events/lead.created", json=body)).json()["runs"]
    again = (await client.post("/v1/events/lead.created", json=body)).json()["runs"]
    assert len(first) == 1
    assert again[0]["run_id"] == first[0]["run_id"]
    assert first[0]["tags"] == {"trigger": "event:lead.created"}
    assert (await client.post("/v1/events/nobody.listens", json={})).json() == {"runs": []}


# -- approvals -------------------------------------------------------------------------------------


async def test_a_person_approves_the_exact_change_and_rejects_the_next(
    app: App, client: httpx.AsyncClient
) -> None:
    run = await start(client, "L-1005")
    await app.runtime.drain()
    assert (await client.get(f"/v1/runs/{run['run_id']}")).json()["status"] == "waiting"

    (pending,) = (await client.get("/v1/approvals")).json()["approvals"]
    assert pending["action"] == "lead.set_qualification"
    assert pending["risk"] == "low"
    assert pending["remaining"] == 1
    assert pending["diff"]["operation"] == "update"
    # The service key may not decide; the person signed in to the front end may.
    assert (await client.get("/v1/approvals/inbox")).json() == {"approvals": []}
    inbox = (await client.get("/v1/approvals/inbox", headers=as_dana())).json()["approvals"]
    assert [request["approval_id"] for request in inbox] == [pending["approval_id"]]
    refused = await client.post(f"/v1/approvals/{pending['approval_id']}/approve", json={})
    assert (refused.status_code, refused.json()["error"]["type"]) == (403, "forbidden")

    url = f"/v1/approvals/{pending['approval_id']}/approve"
    stale = await client.post(url, json={"diff_hash": "0" * 64}, headers=as_dana())
    assert (stale.status_code, stale.json()["error"]["type"]) == (409, "conflict")
    approved = await client.post(
        url, json={"diff_hash": pending["diff_hash"], "comment": "checked"}, headers=as_dana()
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["decisions"][0]["approver"] == "dana"
    twice = await client.post(url, json={}, headers=as_dana())
    assert (twice.status_code, twice.json()["error"]["message"]) == (409, "the request is already approved")

    await app.runtime.drain()
    (second,) = (await client.get("/v1/approvals")).json()["approvals"]
    assert second["action"] == "lead.assign_owner"
    rejected = await client.post(
        f"/v1/approvals/{second['approval_id']}/reject", json={"comment": "not now"}, headers=as_dana()
    )
    assert rejected.json()["status"] == "rejected"
    await app.runtime.drain()

    final = (await client.get(f"/v1/runs/{run['run_id']}")).json()
    assert final["status"] == "completed"
    assert final["result"]["outcome"] == "unassigned"
    everything = (await client.get("/v1/approvals", params={"status": "all"})).json()["approvals"]
    assert {request["action"]: request["status"] for request in everything} == {
        "lead.set_qualification": "approved",
        "lead.assign_owner": "rejected",
    }
    shown = (await client.get(f"/v1/approvals/{second['approval_id']}")).json()
    assert shown["decisions"][0]["comment"] == "not now"
    globex = {"authorization": f"Bearer {OTHER}"}
    assert (await client.get(f"/v1/approvals/{second['approval_id']}", headers=globex)).status_code == 404
    assert (await client.get("/v1/approvals", params={"status": "maybe"})).status_code == 400


# -- the approvals page ----------------------------------------------------------------------------


async def test_the_approvals_page_is_served_with_a_strict_policy_and_can_be_turned_off(
    app: App, client: httpx.AsyncClient
) -> None:
    page = await client.get("/inbox", headers={"authorization": ""})
    assert page.status_code == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    policy = page.headers["content-security-policy"]
    assert (
        "default-src 'none'" in policy
        and "script-src 'self'" in policy
        and "frame-ancestors 'none'" in policy
    )
    assert (page.headers["x-frame-options"], page.headers["x-content-type-options"]) == ("DENY", "nosniff")
    assert '<script src="inbox/app.js" defer></script>' in page.text
    assert "<script>" not in page.text and "style=" not in page.text, "the policy allows no inline code"
    script = await client.get("/inbox/app.js", headers={"authorization": ""})
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert "innerHTML" not in script.text, "request contents are shown as text only"
    style = await client.get("/inbox/app.css", headers={"authorization": ""})
    assert style.headers["content-type"] == "text/css; charset=utf-8"
    slash = await client.get("/inbox/", headers={"authorization": ""})
    assert (slash.status_code, slash.headers["location"]) == (308, "../inbox")
    assert (await client.get("/inbox/other.js")).status_code == 404
    assert (await client.post("/inbox")).status_code == 405

    without = api_app(app.runtime, api_keys=[KEY], approvals_page=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=without), base_url="http://t") as http:
        assert (await http.get("/inbox")).status_code == 404


async def test_the_page_learns_who_signed_in_and_other_sites_are_refused(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/me")).json() == {
        "tenant": "acme",
        "principal": {"id": "api", "kind": "service", "roles": []},
    }
    assert (await client.get("/v1/me", headers=as_dana())).json() == {
        "tenant": "acme",
        "principal": {"id": "dana", "kind": "user", "roles": ["approver"]},
    }
    assert (await client.get("/v1/me", headers={"authorization": ""})).status_code == 401

    same = await client.get("/v1/approvals", headers={"sec-fetch-site": "same-origin"})
    assert same.status_code == 200
    for site in ("cross-site", "same-site"):
        refused = await client.post(
            "/v1/approvals/apr_1/approve", json={}, headers={**as_dana(), "sec-fetch-site": site}
        )
        assert (refused.status_code, refused.json()["error"]["message"]) == (
            403,
            "requests from other sites are refused",
        )
    # A link to the page from Slack or an email is a navigation from another site: it opens.
    assert (await client.get("/inbox", headers={"sec-fetch-site": "cross-site"})).status_code == 200


# -- honeyguide serve ------------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _serve(url: str, app: str, port: int, *paths: Path) -> subprocess.Popen[str]:
    """``honeyguide serve --worker`` as a process of its own."""
    path = os.pathsep.join([*map(str, paths), os.environ.get("PYTHONPATH", "")])
    env = {
        **os.environ,
        "HONEYGUIDE_API_KEY": KEY,
        "HONEYGUIDE_DATABASE_URL": url,
        "HONEYGUIDE_APP": app,
        "PYTHONPATH": path,
    }
    command = [
        sys.executable,
        "-m",
        "honeyguide.cli.main",
        "serve",
        "--port",
        str(port),
        "--tenant",
        "acme",
        "--worker",
    ]
    return subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _wait_until_it_answers(process: subprocess.Popen[str], base: str, deadline: float) -> None:
    while True:
        try:
            if httpx.get(f"{base}/v1/health", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        assert process.poll() is None, process.communicate()[0]
        assert time.monotonic() < deadline, "the service did not start"
        time.sleep(0.1)


def test_honeyguide_serve_answers_on_a_port_and_executes_runs_with_worker(tmp_path: Path) -> None:
    from lead_assignment.__main__ import main as demo

    url = f"sqlite:///{tmp_path / 'leads.db'}"
    asyncio.run(demo(url, seed_only=True))
    port = _free_port()
    process = _serve(url, "lead_assignment.app:build_app", port)
    base = f"http://127.0.0.1:{port}"
    headers = {"authorization": f"Bearer {KEY}"}
    try:
        deadline = time.monotonic() + 30
        _wait_until_it_answers(process, base, deadline)
        started = httpx.post(
            f"{base}/v1/runs", json={"workflow": WORKFLOW, "input": {"lead_id": "L-1001"}}, headers=headers
        )
        assert started.status_code == 201, started.text
        run_id = started.json()["run_id"]
        while (
            status := httpx.get(f"{base}/v1/runs/{run_id}", headers=headers).json()["status"]
        ) != "completed":
            assert status in ("queued", "running"), status
            assert time.monotonic() < deadline, "the run did not finish"
            time.sleep(0.1)
        assert httpx.get(f"{base}/v1/runs", headers={"authorization": "Bearer nope"}).status_code == 401
        page = httpx.get(f"{base}/inbox")
        assert (page.status_code, page.headers["content-type"]) == (200, "text/html; charset=utf-8")
    finally:
        process.send_signal(signal.SIGINT)
        output = process.communicate(timeout=30)[0]
    assert process.returncode == 0, output
    assert f"serving lead-assignment for tenant acme on http://127.0.0.1:{port}" in output
    assert f"approvals page at http://127.0.0.1:{port}/inbox" in output
    assert output.rstrip().endswith("stopped")


SERVICE = """
import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, step
from honeyguide.runtime import Runtime, RuntimeSettings


class State(BaseModel):
    done: str = ""


@step
async def count() -> str:
    await asyncio.sleep(1.0)
    return "counted"


async def work(ctx: Context, state: State) -> dict[str, Any]:
    return {"done": await count(ctx)}


async def wait(ctx: Context, state: State) -> dict[str, Any]:
    return {"done": await ctx.wait_signal("go")}


def build(db):
    runtime = Runtime(db, settings=RuntimeSettings(on_code_change="error"))
    for name, node in (("work", work), ("wait", wait)):
        graph = Graph(name, State)
        graph.add_node(name, node)
        graph.add_edge(START, name)
        graph.add_edge(name, END)
        runtime.register(graph)
    return runtime
"""


def test_sigterm_ends_the_service_once_its_worker_has_finished(tmp_path: Path) -> None:
    """SIGTERM is how systemd, Docker and Kubernetes stop a service. While a client followed a
    run that waits, the service never stopped. Without such a client it was gone at once, and
    the runs its worker was executing waited for their leases to run out."""
    (tmp_path / "service.py").write_text(SERVICE)
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    asyncio.run(_migrated(url))
    port = _free_port()
    process = _serve(url, "service:build", port, tmp_path)
    headers = {"authorization": f"Bearer {KEY}"}
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=10) as http:
            deadline = time.monotonic() + 30
            _wait_until_it_answers(process, str(http.base_url), deadline)
            waiting = http.post("/v1/runs", json={"workflow": "wait"}).json()["run_id"]
            follow = {"accept": "text/event-stream"}
            with http.stream("GET", f"/v1/runs/{waiting}/events", headers=follow) as stream:
                lines = stream.iter_lines()
                assert next(lines) == "id: 1"
                working = http.post("/v1/runs", json={"workflow": "work"}).json()["run_id"]
                while not any(
                    event["type"] == "call.started"
                    for event in http.get(f"/v1/runs/{working}/events").json()["events"]
                ):
                    assert time.monotonic() < deadline, "the run did not start"
                    time.sleep(0.02)
                process.send_signal(signal.SIGTERM)
                rest = list(lines)  # the server ends the stream, without the event that says the run ended
        output = process.communicate(timeout=15)[0]
    finally:
        process.kill()
    assert process.returncode == 0, output
    assert output.rstrip().endswith("stopped")
    assert "event: end" not in rest
    assert asyncio.run(_statuses(url)) == {waiting: "waiting", working: "completed"}


def test_a_worker_that_cannot_start_ends_the_service(tmp_path: Path) -> None:
    """The service went on without it, and took runs that nobody executed."""
    (tmp_path / "service.py").write_text(SERVICE)
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    asyncio.run(_migrated(url, unfinished="wait"))
    process = _serve(url, "service:build", _free_port(), tmp_path)
    try:
        output = process.communicate(timeout=15)[0]
    finally:
        process.kill()
    assert process.returncode not in (0, None), output
    assert "workflow 'wait' version '1' has different code" in output


class _State(BaseModel):
    done: str = ""


async def _other_code(ctx: Context, state: _State) -> dict[str, Any]:
    return {}


async def _migrated(url: str, unfinished: str | None = None) -> None:
    """Create the tables, and a run of the workflow ``unfinished`` from before its code changed."""
    async with connect(url) as db:
        runtime = Runtime(db)
        await runtime.migrate()
        if unfinished is not None:
            graph = Graph(unfinished, _State)
            graph.add_node("wait", _other_code)
            graph.add_edge(START, "wait")
            graph.add_edge("wait", END)
            runtime.register(graph)
            await runtime.start(unfinished, {})


async def _statuses(url: str) -> dict[str, str]:
    async with connect(url) as db:
        rows = await db.fetch_all("SELECT run_id, status FROM hg_runs")
        return {row["run_id"]: row["status"] for row in rows}


def test_honeyguide_serve_needs_a_key(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from honeyguide.cli.main import cli

    result = CliRunner().invoke(cli, ["serve"], env={"HONEYGUIDE_API_KEY": ""})
    assert result.exit_code == 2
    assert "set HONEYGUIDE_API_KEY" in result.output
