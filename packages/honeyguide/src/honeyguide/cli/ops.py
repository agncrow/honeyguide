"""``honeyguide approvals`` and ``honeyguide kill-switch``: what a person decides about writes."""

from __future__ import annotations

import asyncio
from typing import Any

import click

from honeyguide.actions import ApprovalRequest, ApprovalStatus, ApprovalStore
from honeyguide.core import DEFAULT_TENANT, ControlRecord, ControlStore

from .common import (
    NAME,
    CliError,
    Loaded,
    acting_scope,
    app_option,
    database_options,
    handled,
    open_app,
    say,
    say_json,
    table,
    when,
)


def _store(app: Loaded) -> ApprovalStore:
    """The approvals of the application's action plane, or the tables themselves without one."""
    approvals = getattr(app.plane, "approvals", None)
    return approvals if isinstance(approvals, ApprovalStore) else ApprovalStore(app.database)


def _risk(request: ApprovalRequest) -> str:
    name = getattr(request.risk, "name", None)
    return str(name).lower() if name else str(request.risk)


def _describe(request: ApprovalRequest) -> str:
    lines = [f"approval {request.approval_id}: {request.status.value}"]
    lines.append(f"  action     {request.action} ({_risk(request)} risk), run {request.run_id or '-'}")
    lines.append(f"  change     {request.summary}")
    for part in request.diff.each_write():
        if part.operation == "delete":  # the summary names the record, and these are what it holds
            record = f"{part.object_type}/{part.record_id} " if len(request.diff.parts) > 1 else ""
            lines.extend(f"  deletes    {record}{item.field}: {item.before!r}" for item in part.changes)
    if request.rationale:
        lines.append(f"  reason     {' '.join(request.rationale.split())}")
    for reason in request.reasons:
        lines.append(f"  asked for  {reason}")
    lines.append(
        f"  needs      {request.required} of {', '.join(request.approvers) or 'nobody'}; "
        f"asked {when(request.requested_at)} UTC, expires {when(request.expires_at)}"
    )
    for vote in request.decisions:
        note = f": {' '.join(vote.comment.split())}" if vote.comment else ""
        lines.append(f"  {vote.decision:<10} by {vote.approver} at {when(vote.ts)} UTC{note}")
    return "\n".join(lines)


@click.group("approvals")
def approvals_group() -> None:
    """Decide the writes that wait for a person."""


@approvals_group.command("list")
@app_option
@database_options
@click.option(
    "--tenant",
    type=NAME,
    default=DEFAULT_TENANT,
    show_default=True,
    help="The tenant whose requests are listed.",
)
@click.option(
    "--status",
    type=click.Choice([status.value for status in ApprovalStatus] + ["all"]),
    default="pending",
    show_default=True,
)
@click.option("--limit", type=click.IntRange(min=1), default=100, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the requests as JSON.")
@handled
def list_command(
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str,
    status: str,
    limit: int,
    as_json: bool,
) -> None:
    """List the approval requests of a tenant."""

    async def main() -> list[ApprovalRequest]:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await _store(app).list_requests(
                tenant_id=tenant, status=None if status == "all" else status, limit=limit
            )

    requests = asyncio.run(main())
    if as_json:
        say_json([request.model_dump(mode="json") for request in requests])
        return
    if not requests:
        say("no requests")
        return
    rows = [
        (request.approval_id, request.status.value, request.action, _risk(request), request.summary)
        for request in requests
    ]
    say(table(rows, ("approval", "status", "action", "risk", "change")))


@approvals_group.command("show")
@click.argument("approval_id")
@app_option
@database_options
@click.option(
    "--tenant",
    type=NAME,
    default=DEFAULT_TENANT,
    show_default=True,
    help="The tenant the request belongs to.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the request as JSON.")
@handled
def show_command(
    approval_id: str,
    app_spec: str | None,
    db_url: str | None,
    db_schema: str | None,
    tenant: str,
    as_json: bool,
) -> None:
    """Show one request: the exact change, why it needs a person, and who decided."""

    async def main() -> ApprovalRequest:
        async with open_app(app_spec, db_url, db_schema) as app:
            return await _store(app).get(approval_id, tenant_id=tenant)

    request = asyncio.run(main())
    if as_json:
        say_json(request.model_dump(mode="json"))
    else:
        say(_describe(request))


def _decide(decision: str) -> Any:
    @click.argument("approval_id")
    @app_option
    @database_options
    @click.option(
        "--tenant",
        type=NAME,
        default=DEFAULT_TENANT,
        show_default=True,
        help="The tenant the request belongs to.",
    )
    @click.option("--as", "user", type=NAME, required=True, metavar="USER", help="Who decides.")
    @click.option(
        "--role",
        "roles",
        type=NAME,
        multiple=True,
        help="A role of that person. May be given again.  [default: approver]",
    )
    @click.option("--comment", default="", help="A note that is kept with the decision.")
    @handled
    def command(
        approval_id: str,
        app_spec: str | None,
        db_url: str | None,
        db_schema: str | None,
        tenant: str,
        user: str,
        roles: tuple[str, ...],
        comment: str,
    ) -> None:
        scope = acting_scope(tenant, user, roles or ("approver",))

        async def main() -> ApprovalRequest:
            async with open_app(app_spec, db_url, db_schema) as app:
                store = _store(app)
                if decision == "approve":
                    request = await store.approve(approval_id, scope=scope, comment=comment)
                else:
                    request = await store.reject(approval_id, scope=scope, comment=comment)
                if app.plane is not None and hasattr(app.plane, "tick"):
                    await app.plane.tick()  # continue the write, or tell the run, right away
                return request

        request = asyncio.run(main())
        say(
            f"{user} {'approved' if decision == 'approve' else 'rejected'} {approval_id}: the request is {request.status.value}"
        )
        if request.status is ApprovalStatus.PENDING:
            say(f"  {request.remaining} more approval{'' if request.remaining == 1 else 's'} needed")

    return command


approve_command = approvals_group.command(
    "approve",
    help="Approve the exact change of a request. The approval does not apply to any other change.",
)(_decide("approve"))
reject_command = approvals_group.command("reject", help="Reject a request. The write is not made.")(
    _decide("reject")
)


# -- kill switches ------------------------------------------------------------------------------


def _switch_key(tenant: str | None, connector: str | None, workflow: str | None, action: str | None) -> str:
    chosen = [
        f"{kind}:{value}"
        for kind, value in (
            ("tenant", tenant),
            ("connector", connector),
            ("workflow", workflow),
            ("action", action),
        )
        if value
    ]
    if len(chosen) > 1:
        raise CliError("name one of --tenant, --connector, --workflow and --action, or none for every write")
    return chosen[0] if chosen else "global"


def _switch_options(command: Any) -> Any:
    for option in (
        click.option("--by", default="", help="Who sets the switch, for the record."),
        click.option("--reason", default="", help="Why, for the record and for the refusals it causes."),
        click.option("--action", type=NAME, help="Only writes of this action."),
        click.option("--workflow", type=NAME, help="Only writes made by runs of this workflow."),
        click.option("--connector", type=NAME, help="Only writes to this connector."),
        click.option("--tenant", type=NAME, help="Only writes of this tenant."),
    ):
        command = option(command)
    return command


def _set_switch(engage: bool) -> Any:
    @database_options
    @_switch_options
    @handled
    def command(
        db_url: str | None,
        db_schema: str | None,
        tenant: str | None,
        connector: str | None,
        workflow: str | None,
        action: str | None,
        reason: str,
        by: str,
    ) -> None:
        key = _switch_key(tenant, connector, workflow, action)

        async def main() -> None:
            async with open_app(None, db_url, db_schema) as app:
                store = ControlStore(app.database)
                if engage:
                    await store.engage(key, reason=reason, by=by)
                else:
                    await store.release(key, reason=reason, by=by)

        asyncio.run(main())
        if key == "global":
            effect = "every write is refused" if engage else "every write may go on"
        else:
            effect = f"writes of {key.replace(':', ' ')} {'are refused' if engage else 'may go on'}"
        say(f"kill switch {key} is {'engaged' if engage else 'released'}: {effect}")

    return command


@click.group("kill-switch")
def kill_switch_group() -> None:
    """Stop writes at once: all of them, or those of a tenant, a connector, a workflow or an action.

    An engaged switch makes the action plane refuse the writes it covers before anything
    is sent. Runs go on, and their proposals come back as blocked.
    """


engage_command = kill_switch_group.command("engage", help="Refuse the writes the switch covers from now on.")(
    _set_switch(True)
)
release_command = kill_switch_group.command("release", help="Let the writes the switch covers go on again.")(
    _set_switch(False)
)


@kill_switch_group.command("list")
@database_options
@click.option("--json", "as_json", is_flag=True, help="Print the switches as JSON.")
@handled
def list_switches_command(db_url: str | None, db_schema: str | None, as_json: bool) -> None:
    """List the kill switches that were ever set, and whether they are engaged."""

    async def main() -> list[ControlRecord]:
        async with open_app(None, db_url, db_schema) as app:
            return await ControlStore(app.database).list()

    records = asyncio.run(main())
    if as_json:
        say_json([record.model_dump(mode="json") for record in records])
        return
    if not records:
        say("no kill switch was ever set")
        return
    rows = [
        (
            record.scope_key,
            "engaged" if record.engaged else "released",
            when(record.set_at),
            record.set_by,
            record.reason,
        )
        for record in records
    ]
    say(table(rows, ("switch", "state", "set (UTC)", "by", "reason")))
