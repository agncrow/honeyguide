"""Policy engines: Python rules, Open Policy Agent, Cedar, and combinations of them."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from honeyguide.actions import (
    ActionPlane,
    CedarPolicy,
    CompositePolicy,
    OpaPolicy,
    PolicyInput,
    RulePolicy,
    SimulatedCrm,
    default_policy,
)
from honeyguide.core import (
    ActionDiff,
    ActionOrigin,
    ActionStatus,
    FieldChange,
    PolicyDecision,
    PolicyEffect,
    Principal,
    Provenance,
    RiskClass,
    Scope,
    TrustLevel,
)
from honeyguide.core.errors import ConfigurationError

PlaneFactory = Callable[..., Awaitable[ActionPlane]]

WEB_FORM = Provenance.single("crm:Lead/L1#Description", TrustLevel.EXTERNAL)
FLAGGED = Provenance.single("doc:kb/42", TrustLevel.TENANT_VERIFIED, flags=["injection_suspected"])


def request(
    risk: RiskClass | str = RiskClass.LOW,
    *,
    action: str = "lead.assign_owner",
    provenance: Provenance | None = None,
    roles: tuple[str, ...] = (),
    record: dict[str, Any] | None = None,
    blast_radius: dict[str, int] | None = None,
    compensates: str | None = None,
    mode: Any = "live",
) -> PolicyInput:
    diff = ActionDiff(
        connector="crm",
        object_type="Lead",
        record_id="L1",
        record_version="3",
        changes=(FieldChange(field="OwnerId", before=None, after="u1"),),
    )
    return PolicyInput(
        tenant_id="tenant-a",
        principal=Principal(id="agent-7", kind="agent", roles=roles),
        action=action,
        risk=RiskClass.parse(risk),
        connector="crm",
        object_type="Lead",
        record_id="L1",
        params={"lead_id": "L1", "owner_id": "u1"},
        diff=diff,
        record=record or {"Company": "Acme", "OwnerId": None},
        provenance=provenance or Provenance.empty(),
        origin=ActionOrigin(run_id="run-1", workflow="routing", mode=mode),
        blast_radius=blast_radius or {"tenant_last_hour": 4, "workflow_last_hour": 2, "run": 1},
        compensates=compensates,
        now=1_700_000_000.0,
    )


# -- Python rules -----------------------------------------------------------------------------------------


async def test_with_no_matching_rule_the_default_applies() -> None:
    allow = await RulePolicy().decide(request())
    deny = await RulePolicy(default="deny", name="allowlist").decide(request())

    assert allow == PolicyDecision(effect=PolicyEffect.ALLOW, engine="python")
    assert deny.effect is PolicyEffect.DENY and deny.engine == "allowlist"
    assert deny.reasons == ["no policy rule allows this action"]


async def test_the_most_restrictive_matching_rule_decides() -> None:
    policy = RulePolicy(default="deny")
    policy.allow("leads", when=lambda r: r.object_type == "Lead", reason="lead changes are routine")
    policy.require_approval(
        "ownership",
        when=lambda r: "OwnerId" in r.changed_fields(),
        reason="ownership changes need a second pair of eyes",
        approvers=["role:sales-ops"],
    )
    policy.require_approval(
        "busy-run",
        when=lambda r: r.blast_radius["run"] >= 1,
        reason="the run has already changed a record",
        approvers=["role:sales-ops", "user:mona"],
        required_approvals=2,
    )
    policy.deny("frozen", when=lambda r: r.record.get("Frozen") is True, reason="the record is frozen")

    approval = await policy.decide(request())
    assert approval.effect is PolicyEffect.REQUIRE_APPROVAL
    assert approval.rule_ids == ["ownership", "busy-run"]
    assert approval.reasons == [
        "ownership changes need a second pair of eyes",
        "the run has already changed a record",
    ]
    assert approval.approvers == ["role:sales-ops", "user:mona"] and approval.required_approvals == 2

    denied = await policy.decide(request(record={"Frozen": True}))
    assert denied.effect is PolicyEffect.DENY
    assert (denied.rule_ids, denied.reasons, denied.approvers) == (["frozen"], ["the record is frozen"], [])

    allowed = await policy.decide(
        request(action="lead.set_rating", blast_radius={"run": 0}).model_copy(update={"diff": None})
    )
    assert allowed.effect is PolicyEffect.ALLOW and allowed.rule_ids == ["leads"]
    assert allowed.required_approvals == 1


async def test_a_rule_that_cannot_be_evaluated_denies() -> None:
    policy = RulePolicy()
    policy.allow("typo", when=lambda r: r.record["NoSuchField"] == 1)

    decision = await policy.decide(request())

    assert decision.effect is PolicyEffect.DENY
    assert decision.reasons == ["policy rule 'typo' could not be evaluated: KeyError"]
    assert decision.rule_ids == ["typo"]


def test_rules_need_unique_ids_and_at_least_one_approval() -> None:
    policy = RulePolicy().deny("a", when=lambda r: True, reason="no")
    with pytest.raises(ConfigurationError, match="'a' is defined twice"):
        policy.allow("a", when=lambda r: True)
    with pytest.raises(ConfigurationError, match="at least 1"):
        policy.require_approval("b", when=lambda r: True, reason="x", required_approvals=0)


@pytest.mark.parametrize(
    ("risk", "provenance", "effect", "rule"),
    [
        ("low", None, PolicyEffect.ALLOW, None),
        ("low", WEB_FORM, PolicyEffect.ALLOW, None),
        ("low", FLAGGED, PolicyEffect.REQUIRE_APPROVAL, "suspected-injection"),
        ("medium", None, PolicyEffect.ALLOW, None),
        ("medium", WEB_FORM, PolicyEffect.REQUIRE_APPROVAL, "untrusted-text"),
        ("medium", WEB_FORM.constrained(), PolicyEffect.ALLOW, None),
        ("medium", Provenance.single("user:chat", TrustLevel.USER), PolicyEffect.ALLOW, None),
        ("high", None, PolicyEffect.REQUIRE_APPROVAL, "high-risk"),
        ("critical", None, PolicyEffect.DENY, "critical-risk"),
        ("critical", FLAGGED, PolicyEffect.DENY, "critical-risk"),
    ],
)
async def test_the_default_policy(
    risk: str, provenance: Provenance | None, effect: PolicyEffect, rule: str | None
) -> None:
    decision = await default_policy(approvers=["role:ops"]).decide(request(risk, provenance=provenance))

    assert decision.effect is effect and decision.engine == "default"
    assert decision.rule_ids == ([rule] if rule else [])
    assert decision.approvers == (["role:ops"] if effect is PolicyEffect.REQUIRE_APPROVAL else [])


# -- the input document ---------------------------------------------------------------------------------------


def test_the_input_is_available_as_plain_json_for_engines_outside_python() -> None:
    document = request("medium", provenance=WEB_FORM, roles=("sdr",), compensates="act_1").document()

    assert json.loads(json.dumps(document)) == document
    assert document["tenant_id"] == "tenant-a"
    assert document["principal"]["id"] == "agent-7" and document["principal"]["roles"] == ["sdr"]
    assert (document["risk"], document["risk_level"]) == ("medium", 2)
    assert document["changes"] == [{"field": "OwnerId", "before": None, "after": "u1"}]
    assert document["changed_fields"] == ["OwnerId"]
    assert document["record"] == {"Company": "Acme", "OwnerId": None}
    assert document["provenance"] == {
        "min_trust": "external",
        "has_untrusted_text": True,
        "flags": [],
        "sources": ["crm:Lead/L1#Description"],
        "min_trust_level": 0,
        "has_external": True,
    }
    assert document["origin"]["workflow"] == "routing" and document["origin"]["mode"] == "live"
    assert document["blast_radius"] == {"tenant_last_hour": 4, "workflow_last_hour": 2, "run": 1}
    assert document["compensates"] == "act_1" and document["approved"] is False


# -- Open Policy Agent ----------------------------------------------------------------------------------------


def opa(handler: Callable[[httpx.Request], httpx.Response], **options: Any) -> OpaPolicy:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpaPolicy("http://opa.internal:8181/", client=client, **options)


async def test_opa_is_asked_with_the_input_document_and_its_answer_is_used() -> None:
    seen: list[httpx.Request] = []

    def handler(http: httpx.Request) -> httpx.Response:
        seen.append(http)
        return httpx.Response(
            200,
            json={
                "result": {
                    "effect": "require_approval",
                    "reasons": ["untrusted text influenced a medium-risk change"],
                    "rule_ids": ["untrusted"],
                    "approvers": ["role:sales-ops"],
                    "required_approvals": 2,
                }
            },
        )

    policy = opa(handler, headers={"Authorization": "Bearer t0ken"})
    decision = await policy.decide(request("medium", provenance=WEB_FORM))

    assert decision == PolicyDecision(
        effect=PolicyEffect.REQUIRE_APPROVAL,
        reasons=["untrusted text influenced a medium-risk change"],
        rule_ids=["untrusted"],
        approvers=["role:sales-ops"],
        required_approvals=2,
        engine="opa",
    )
    (http,) = seen
    assert str(http.url) == "http://opa.internal:8181/v1/data/honeyguide/actions/decision"
    assert http.method == "POST" and http.headers["Authorization"] == "Bearer t0ken"
    body = json.loads(http.content)
    assert body["input"]["risk_level"] == 2 and body["input"]["provenance"]["has_untrusted_text"] is True


@pytest.mark.parametrize(
    ("result", "effect", "reasons"),
    [
        ({"effect": "allow"}, PolicyEffect.ALLOW, []),
        ({"effect": "DENY", "reasons": ["blocked region"]}, PolicyEffect.DENY, ["blocked region"]),
        (True, PolicyEffect.ALLOW, []),
        (False, PolicyEffect.DENY, ["denied by policy"]),
        (
            {"effect": "maybe"},
            PolicyEffect.DENY,
            ["policy engine unavailable: the policy returned an unknown effect 'maybe'"],
        ),
        ("allow", PolicyEffect.DENY, ["policy engine unavailable: the policy returned an unexpected value"]),
    ],
)
async def test_opa_answers_are_read_strictly(result: Any, effect: PolicyEffect, reasons: list[str]) -> None:
    policy = opa(lambda http: httpx.Response(200, json={"result": result}), path="/custom/rule/")

    decision = await policy.decide(request())

    assert (decision.effect, decision.reasons) == (effect, reasons)
    assert policy.url == "http://opa.internal:8181/v1/data/custom/rule"


@pytest.mark.parametrize(
    "handler",
    [
        lambda http: httpx.Response(500, text="boom"),
        lambda http: httpx.Response(200, json={}),
        lambda http: httpx.Response(200, text="not json"),
        lambda http: (_ for _ in ()).throw(httpx.ConnectError("refused")),
    ],
    ids=["http-500", "no-decision", "not-json", "unreachable"],
)
async def test_an_unavailable_opa_never_becomes_permission_to_write(handler: Any) -> None:
    closed = await opa(handler).decide(request())
    softer = await opa(handler, fail_closed=False).decide(request())

    assert closed.effect is PolicyEffect.DENY
    assert closed.reasons[0].startswith("policy engine unavailable")
    assert softer.effect is PolicyEffect.REQUIRE_APPROVAL  # a person decides while the engine is down


# -- Cedar ----------------------------------------------------------------------------------------------------

CEDAR = """
permit(principal, action, resource) when { context.risk <= 1 };
permit(principal, action, resource) when { context.risk == 2 && !context.has_untrusted_text };
permit(principal, action, resource) when { context.risk <= 3 && context.approved };
forbid(principal, action, resource) when { context.flags.contains("injection_suspected") }
    unless { context.approved };
"""


@pytest.mark.parametrize(
    ("risk", "provenance", "effect"),
    [
        ("low", None, PolicyEffect.ALLOW),
        ("medium", None, PolicyEffect.ALLOW),
        ("medium", WEB_FORM, PolicyEffect.REQUIRE_APPROVAL),
        ("high", None, PolicyEffect.REQUIRE_APPROVAL),
        ("critical", None, PolicyEffect.DENY),
        ("low", FLAGGED, PolicyEffect.REQUIRE_APPROVAL),
        ("critical", FLAGGED, PolicyEffect.DENY),
    ],
)
async def test_cedar_policies_allow_deny_or_ask_for_approval(
    risk: str, provenance: Provenance | None, effect: PolicyEffect
) -> None:
    policy = CedarPolicy(CEDAR, approvers=["role:sales-ops"])

    decision = await policy.decide(request(risk, provenance=provenance))

    assert decision.effect is effect and decision.engine == "cedar"
    if effect is PolicyEffect.REQUIRE_APPROVAL:
        assert decision.approvers == ["role:sales-ops"]
        assert decision.reasons == ["Cedar policy allows this action only with approval"]
    if effect is PolicyEffect.DENY:
        assert decision.reasons == ["denied by Cedar policy"]
    if effect is PolicyEffect.ALLOW:
        assert decision.rule_ids


async def test_cedar_sees_who_acts_what_changes_and_how_much_was_changed_already() -> None:
    policy = CedarPolicy(
        """
        permit(principal == User::"agent-7", action == Action::"lead.assign_owner", resource == Record::"Lead/L1")
        when {
            context.tenant == "tenant-a" && context.roles.contains("sdr")
            && context.changed_fields.contains("OwnerId") && context.operation == "update"
            && context.connector == "crm" && context.object_type == "Lead" && context.mode == "live"
            && context.run_writes < 3 && context.tenant_writes_last_hour < 10
            && context.workflow_writes_last_hour < 5 && context.min_trust >= 2 && !context.compensation
        };
        """
    )

    assert (
        await policy.decide(request(roles=("sdr",), provenance=Provenance.single("crm:x", "tenant_verified")))
    ).effect is PolicyEffect.ALLOW
    assert (await policy.decide(request(roles=("ae",)))).effect is PolicyEffect.DENY
    assert (await policy.decide(request(roles=("sdr",), blast_radius={"run": 3}))).effect is PolicyEffect.DENY
    assert (await policy.decide(request(roles=("sdr",), compensates="act_1"))).effect is PolicyEffect.DENY
    assert (await policy.decide(request(roles=("sdr",), action="lead.purge"))).effect is PolicyEffect.DENY


def test_cedar_policies_that_do_not_parse_are_refused_at_start_up() -> None:
    with pytest.raises(ConfigurationError, match="invalid Cedar policies"):
        CedarPolicy("permit(principal, action, resource) when { context.risk <= };")


async def test_a_cedar_policy_that_fails_to_evaluate_denies() -> None:
    policy = CedarPolicy(
        """
        permit(principal, action, resource);
        forbid(principal, action, resource) when { context.no_such_attribute == 1 };
        """
    )

    decision = await policy.decide(request())

    assert decision.effect is PolicyEffect.DENY
    assert decision.reasons[0].startswith("policy engine error")


# -- combinations ---------------------------------------------------------------------------------------------


async def test_engines_are_combined_and_the_most_restrictive_answer_wins() -> None:
    company = RulePolicy(name="company")
    company.require_approval(
        "owners", when=lambda r: True, reason="ownership changes", approvers=["role:ops"]
    )
    team = RulePolicy(name="team")
    team.require_approval(
        "owners-too",
        when=lambda r: True,
        reason="ownership changes",
        approvers=["user:mona"],
        required_approvals=2,
    )
    team.deny("purges", when=lambda r: r.action == "lead.purge", reason="never purge")
    combined = CompositePolicy([default_policy(), company, team])

    approval = await combined.decide(request())
    assert combined.name == "default+company+team" and approval.engine == "default+company+team"
    assert approval.effect is PolicyEffect.REQUIRE_APPROVAL
    assert approval.reasons == ["ownership changes"]  # the same reason is kept once
    assert approval.approvers == ["role:ops", "user:mona"] and approval.required_approvals == 2
    assert approval.rule_ids == ["owners", "owners-too"]

    denied = await combined.decide(request(action="lead.purge"))
    assert (denied.effect, denied.reasons, denied.approvers) == (PolicyEffect.DENY, ["never purge"], [])

    with pytest.raises(ConfigurationError, match="at least one engine"):
        CompositePolicy([])
    assert CompositePolicy([company], name="org").name == "org"


# -- engines behind the plane -----------------------------------------------------------------------------------


async def test_the_plane_works_with_opa(make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope) -> None:
    def handler(http: httpx.Request) -> httpx.Response:
        document = json.loads(http.content)["input"]
        if document["changed_fields"] == ["Rating"] and document["record"]["Company"] == "Acme":
            return httpx.Response(200, json={"result": {"effect": "allow"}})
        return httpx.Response(200, json={"result": {"effect": "deny", "reasons": ["only Acme ratings"]}})

    plane = await make_plane(policy=opa(handler))

    allowed = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="a"
    )
    denied = await plane.propose(
        "lead.set_rating", {"lead_id": "L2", "rating": "hot"}, scope=scope, idempotency_key="b"
    )

    assert allowed.status is ActionStatus.SUCCEEDED
    assert denied.status is ActionStatus.DENIED and denied.reasons == ["only Acme ratings"]
    assert denied.decision is not None and denied.decision.engine == "opa"
    assert await world.write_count() == 1


async def test_the_plane_works_with_cedar(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make_plane(policy=CedarPolicy(CEDAR, approvers=["role:approver"]))
    params = {"lead_id": "L1", "owner_id": "u1"}

    clean = await plane.propose("lead.assign_owner", params, scope=scope, idempotency_key="a")
    await world.human_edit("tenant-a", "Lead", "L1", {"OwnerId": None})
    tainted = await plane.propose(
        "lead.assign_owner", params, scope=scope, idempotency_key="b", provenance=WEB_FORM
    )
    critical = await plane.propose("lead.purge", {"lead_id": "L1"}, scope=scope, idempotency_key="c")

    assert clean.status is ActionStatus.SUCCEEDED
    assert tainted.status is ActionStatus.AWAITING_APPROVAL
    assert critical.status is ActionStatus.DENIED and critical.reasons == ["denied by Cedar policy"]
    assert await world.write_count() == 1
