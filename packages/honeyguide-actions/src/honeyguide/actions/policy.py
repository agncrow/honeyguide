"""Policy: deciding whether a proposed write is allowed, denied, or needs a person.

Policy is deterministic code or a policy language, never a model. Every engine receives
the same :class:`PolicyInput`: who is acting, for which tenant, what exactly would change,
how risky the action is, how much has already been changed recently, and the provenance of
the data that influenced the proposal.

Three engines are included:

* :class:`RulePolicy`: rules written in Python.
* :class:`OpaPolicy`: an Open Policy Agent server queried over HTTP.
* :class:`CedarPolicy`: Cedar policies evaluated in process (needs the ``cedar`` extra).

:class:`CompositePolicy` combines engines; the most restrictive answer wins.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.actions import ActionDiff, ActionOrigin, PolicyDecision, PolicyEffect, RiskClass
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.provenance import Provenance, TrustLevel
from honeyguide.core.scope import Principal

__all__ = [
    "CedarPolicy",
    "CompositePolicy",
    "OpaPolicy",
    "PolicyEngine",
    "PolicyInput",
    "Rule",
    "RulePolicy",
    "default_policy",
]

log = logging.getLogger("honeyguide.actions.policy")

_SEVERITY = {PolicyEffect.ALLOW: 0, PolicyEffect.REQUIRE_APPROVAL: 1, PolicyEffect.DENY: 2}


class PolicyInput(BaseModel):
    """Everything a policy may base its decision on."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    principal: Principal
    action: str
    risk: RiskClass
    connector: str
    object_type: str
    record_id: str | None = None
    operation: str = "update"
    """``update``, ``create``, ``call``, ``delete``, or ``several`` for an action that writes
    several records (see :meth:`operations` for what those writes are)."""
    params: dict[str, Any] = Field(default_factory=dict)
    diff: ActionDiff | None = None
    record: dict[str, Any] = Field(default_factory=dict)
    """Current field values of the record being changed (empty for a create, and for an
    action that writes several records: their diffs are in ``diff.parts``)."""
    provenance: Provenance = Field(default_factory=Provenance.empty)
    """Labels of the data that influenced the proposal, as observed by the runtime."""
    origin: ActionOrigin = Field(default_factory=ActionOrigin)
    blast_radius: dict[str, int] = Field(default_factory=dict)
    """Records already changed: ``tenant_last_hour``, ``workflow_last_hour`` and ``run``."""
    approved: bool = False
    """Set by engines that ask "would this be allowed if a person approved it?"."""
    compensates: str | None = None
    """Id of the action this one undoes, when it is a compensation started by an operator."""
    now: float = 0.0

    def changed_fields(self) -> frozenset[str]:
        """The names of the fields the write would change, over all writes of the action.

        The fields of a record being deleted are not changed fields: see :meth:`operations`.
        """
        if self.diff is None:
            return frozenset()
        return frozenset(
            change.field
            for write in self.diff.each_write()
            if write.operation != "delete"
            for change in write.changes
        )

    def operations(self) -> frozenset[str]:
        """What the action does: the operation of each of its writes, such as ``{"delete"}``."""
        if self.diff is None:
            return frozenset({self.operation})
        return frozenset(write.operation for write in self.diff.each_write())

    def writes(self) -> int:
        """How many records the action changes."""
        return self.diff.writes if self.diff is not None else 1

    def document(self) -> dict[str, Any]:
        """The input as plain JSON, for engines that live outside Python."""
        provenance = self.provenance.summary()
        return {
            "tenant_id": self.tenant_id,
            "principal": self.principal.model_dump(mode="json"),
            "action": self.action,
            "risk": self.risk.name.lower(),
            "risk_level": int(self.risk),
            "connector": self.connector,
            "object_type": self.object_type,
            "record_id": self.record_id,
            "operation": self.operation,
            "operations": sorted(self.operations()),
            "params": self.params,
            "changes": [c.model_dump(mode="json") for c in self.diff.changes]
            if self.diff is not None
            else [],
            "writes": [
                {
                    "operation": write.operation,
                    "object_type": write.object_type,
                    "record_id": write.record_id,
                    "changes": [c.model_dump(mode="json") for c in write.changes],
                }
                for write in self.diff.each_write()
            ]
            if self.diff is not None
            else [],
            "changed_fields": sorted(self.changed_fields()),
            "record": self.record,
            "provenance": {
                **provenance,
                "min_trust_level": int(self.provenance.min_trust),
                "has_external": self.provenance.has(TrustLevel.EXTERNAL),
            },
            "origin": self.origin.model_dump(mode="json"),
            "blast_radius": self.blast_radius,
            "approved": self.approved,
            "compensates": self.compensates,
            "now": self.now,
        }


class PolicyEngine(Protocol):
    """Anything that can decide on a :class:`PolicyInput`."""

    name: str

    async def decide(self, request: PolicyInput) -> PolicyDecision: ...


# -- Python rules ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """One rule of a :class:`RulePolicy`: an effect, and the condition under which it applies."""

    id: str
    effect: PolicyEffect
    when: Callable[[PolicyInput], bool]
    reason: str = ""
    approvers: tuple[str, ...] = ()
    required_approvals: int = 1


class RulePolicy:
    """Policy as Python rules.

    Every rule whose condition holds contributes. A matching ``deny`` wins over a matching
    ``require_approval``, which wins over ``allow``. If no rule matches, ``default``
    applies. Use ``default="deny"`` for an allowlist policy.

    ::

        policy = RulePolicy(default="allow")
        policy.deny(
            "no-critical",
            when=lambda r: r.risk >= RiskClass.CRITICAL,
            reason="critical actions are never automated",
        )
        policy.require_approval(
            "untrusted-text",
            when=lambda r: r.risk >= RiskClass.MEDIUM and r.provenance.has_untrusted_text(),
            reason="free text from outside the tenant influenced this change",
            approvers=["role:sales-ops"],
        )
    """

    def __init__(
        self,
        rules: Sequence[Rule] = (),
        *,
        default: PolicyEffect | str = PolicyEffect.ALLOW,
        name: str = "python",
    ) -> None:
        self.name = name
        self.default = PolicyEffect(default)
        self.rules: list[Rule] = list(rules)

    def _add(
        self,
        rule_id: str,
        effect: PolicyEffect,
        when: Callable[[PolicyInput], bool],
        reason: str,
        approvers: Sequence[str] = (),
        required_approvals: int = 1,
    ) -> RulePolicy:
        if any(rule.id == rule_id for rule in self.rules):
            raise ConfigurationError(f"policy rule {rule_id!r} is defined twice")
        if required_approvals < 1:
            raise ConfigurationError("required_approvals must be at least 1")
        self.rules.append(
            Rule(
                id=rule_id,
                effect=effect,
                when=when,
                reason=reason,
                approvers=tuple(approvers),
                required_approvals=required_approvals,
            )
        )
        return self

    def allow(self, rule_id: str, *, when: Callable[[PolicyInput], bool], reason: str = "") -> RulePolicy:
        """Allow the action when ``when`` holds and no stricter rule matches."""
        return self._add(rule_id, PolicyEffect.ALLOW, when, reason)

    def deny(self, rule_id: str, *, when: Callable[[PolicyInput], bool], reason: str) -> RulePolicy:
        """Deny the action when ``when`` holds. The reason is reported to the caller."""
        return self._add(rule_id, PolicyEffect.DENY, when, reason)

    def require_approval(
        self,
        rule_id: str,
        *,
        when: Callable[[PolicyInput], bool],
        reason: str,
        approvers: Sequence[str] = (),
        required_approvals: int = 1,
    ) -> RulePolicy:
        """Ask a person when ``when`` holds.

        ``approvers`` are identities such as ``role:sales-ops``. ``required_approvals`` is
        the number of different people who have to agree.
        """
        return self._add(rule_id, PolicyEffect.REQUIRE_APPROVAL, when, reason, approvers, required_approvals)

    async def decide(self, request: PolicyInput) -> PolicyDecision:
        matched: list[Rule] = []
        for rule in self.rules:
            try:
                if rule.when(request):
                    matched.append(rule)
            except Exception as exc:
                # A rule that cannot be evaluated must not fail open.
                log.exception("policy rule %s raised", rule.id)
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reasons=[f"policy rule {rule.id!r} could not be evaluated: {type(exc).__name__}"],
                    rule_ids=[rule.id],
                    engine=self.name,
                )
        if not matched:
            reasons = [] if self.default is PolicyEffect.ALLOW else ["no policy rule allows this action"]
            return PolicyDecision(effect=self.default, reasons=reasons, engine=self.name)
        effect = max((rule.effect for rule in matched), key=_SEVERITY.__getitem__)
        deciding = [rule for rule in matched if rule.effect is effect]
        approvers: list[str] = []
        for rule in deciding:
            approvers.extend(a for a in rule.approvers if a not in approvers)
        return PolicyDecision(
            effect=effect,
            reasons=[rule.reason for rule in deciding if rule.reason],
            rule_ids=[rule.id for rule in deciding],
            approvers=approvers if effect is PolicyEffect.REQUIRE_APPROVAL else [],
            required_approvals=max(rule.required_approvals for rule in deciding)
            if effect is PolicyEffect.REQUIRE_APPROVAL
            else 1,
            engine=self.name,
        )


def default_policy(*, approvers: Sequence[str] = ("role:approver",)) -> RulePolicy:
    """A conservative starting policy.

    * critical actions are denied;
    * high-risk actions need approval;
    * deletes need approval;
    * anything influenced by data a detector flagged as a suspected injection needs approval;
    * medium-risk actions need approval when free text from outside the tenant influenced them;
    * everything else is allowed.
    """
    policy = RulePolicy(default=PolicyEffect.ALLOW, name="default")
    policy.deny(
        "critical-risk",
        when=lambda r: r.risk >= RiskClass.CRITICAL,
        reason="critical actions are not automated",
    )
    policy.require_approval(
        "high-risk",
        when=lambda r: r.risk >= RiskClass.HIGH,
        reason="high-risk actions need a person's approval",
        approvers=approvers,
    )
    policy.require_approval(
        "delete",
        when=lambda r: "delete" in r.operations(),
        reason="a delete cannot be undone, so a person approves it",
        approvers=approvers,
    )
    policy.require_approval(
        "suspected-injection",
        when=lambda r: r.provenance.has_flag("injection_suspected"),
        reason="the data behind this proposal was flagged as a suspected prompt injection",
        approvers=approvers,
    )
    policy.require_approval(
        "untrusted-text",
        when=lambda r: r.risk >= RiskClass.MEDIUM and r.provenance.has_untrusted_text(),
        reason="free text from outside the tenant influenced this change",
        approvers=approvers,
    )
    return policy


# -- Open Policy Agent ------------------------------------------------------------------------


class OpaPolicy:
    """Asks an Open Policy Agent server.

    The input document (see :meth:`PolicyInput.document`) is posted to
    ``{base_url}/v1/data/{path}``. The Rego rule at that path returns an object::

        package honeyguide.actions

        default decision := {"effect": "deny", "reasons": ["no rule matched"]}

        decision := {"effect": "allow"} if input.risk_level <= 1

        decision := {
            "effect": "require_approval",
            "reasons": ["untrusted text influenced a medium-risk change"],
            "approvers": ["role:sales-ops"],
        } if {
            input.risk_level == 2
            input.provenance.has_untrusted_text
        }

    If the server cannot be reached or returns no decision, the answer is ``deny``
    (``fail_closed=True``, the default) so an outage of the policy engine never becomes
    permission to write.
    """

    def __init__(
        self,
        base_url: str,
        *,
        path: str = "honeyguide/actions/decision",
        client: httpx.AsyncClient | None = None,
        timeout: float = 2.0,
        fail_closed: bool = True,
        headers: Mapping[str, str] | None = None,
        name: str = "opa",
    ) -> None:
        self.name = name
        self.url = f"{base_url.rstrip('/')}/v1/data/{path.strip('/')}"
        self.timeout = timeout
        self.fail_closed = fail_closed
        self.headers = dict(headers or {})
        self._client = client

    def _unavailable(self, why: str) -> PolicyDecision:
        effect = PolicyEffect.DENY if self.fail_closed else PolicyEffect.REQUIRE_APPROVAL
        return PolicyDecision(effect=effect, reasons=[f"policy engine unavailable: {why}"], engine=self.name)

    async def decide(self, request: PolicyInput) -> PolicyDecision:
        body = {"input": request.document()}
        try:
            if self._client is not None:
                response = await self._client.post(
                    self.url, json=body, headers=self.headers, timeout=self.timeout
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(self.url, json=body, headers=self.headers)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            log.warning("OPA query failed: %s", exc)
            return self._unavailable(type(exc).__name__)
        result = payload.get("result") if isinstance(payload, Mapping) else None
        if result is None:
            return self._unavailable("the policy returned no decision")
        return self._parse(result)

    def _parse(self, result: Any) -> PolicyDecision:
        if isinstance(result, bool):
            return PolicyDecision(
                effect=PolicyEffect.ALLOW if result else PolicyEffect.DENY,
                reasons=[] if result else ["denied by policy"],
                engine=self.name,
            )
        if not isinstance(result, Mapping):
            return self._unavailable("the policy returned an unexpected value")
        try:
            effect = PolicyEffect(str(result.get("effect", "")).lower())
        except ValueError:
            return self._unavailable(f"the policy returned an unknown effect {result.get('effect')!r}")
        return PolicyDecision(
            effect=effect,
            reasons=[str(r) for r in result.get("reasons") or []],
            rule_ids=[str(r) for r in result.get("rule_ids") or []],
            approvers=[str(a) for a in result.get("approvers") or []],
            required_approvals=max(1, int(result.get("required_approvals") or 1)),
            engine=self.name,
        )


# -- Cedar ----------------------------------------------------------------------------------------


class CedarPolicy:
    """Evaluates Cedar policies in process.

    The request maps to Cedar as principal ``User::"<principal id>"``, action
    ``Action::"<action name>"`` and resource ``Record::"<object type>/<record id>"``. The
    context carries ``risk`` (1-4), ``tenant``, ``roles``, ``changed_fields``,
    ``has_untrusted_text``, ``min_trust`` (0-3), ``flags``, ``mode``, the blast-radius counters
    (``tenant_writes_last_hour``, ``workflow_writes_last_hour``, ``run_writes``),
    ``compensation`` (true when the action undoes an earlier one) and ``approved``.

    Cedar answers allow or deny. Approval is expressed with ``context.approved``: the
    request is evaluated as it is, and if it is denied it is evaluated again with
    ``approved`` set. If that is allowed, the decision is ``require_approval``. A policy
    that fails to evaluate (for example because it reads an attribute the context does
    not have) denies the request::

        permit(principal, action, resource) when { context.risk <= 1 };
        permit(principal, action, resource) when { context.risk == 2 && !context.has_untrusted_text };
        permit(principal, action, resource) when { context.risk <= 3 && context.approved };
        forbid(principal, action, resource) when { context.flags.contains("injection_suspected") }
            unless { context.approved };
    """

    def __init__(
        self,
        policies: str,
        *,
        entities: Sequence[Mapping[str, Any]] = (),
        approvers: Sequence[str] = (),
        name: str = "cedar",
    ) -> None:
        try:
            import cedarpy
        except ImportError as exc:  # pragma: no cover - exercised only without the extra
            raise ConfigurationError(
                "CedarPolicy needs the 'cedar' extra: pip install 'honeyguide-actions[cedar]'"
            ) from exc
        self.name = name
        self._cedar = cedarpy
        self._policies = policies
        self._entities = [dict(entity) for entity in entities]
        self._approvers = list(approvers)
        problems = self._check(policies)
        if problems:
            raise ConfigurationError(f"invalid Cedar policies: {problems}")

    def _check(self, policies: str) -> str:
        # Written like the requests of `decide`, so a cedarpy that cannot read them says so now.
        probe = {
            "principal": {"type": "User", "id": "probe"},
            "action": {"type": "Action", "id": "probe"},
            "resource": {"type": "Record", "id": "probe"},
            "context": {},
        }
        try:
            result = self._cedar.is_authorized(probe, policies, [])
        except Exception as exc:
            return str(exc)
        errors = [str(e) for e in result.diagnostics.errors]
        # Evaluation errors against the empty probe context are expected; parse errors are not.
        return "; ".join(e for e in errors if "parse" in e.lower())

    def _request(self, request: PolicyInput, *, approved: bool) -> dict[str, Any]:
        summary = request.provenance.summary()
        return {
            "principal": {"type": "User", "id": request.principal.id},
            "action": {"type": "Action", "id": request.action},
            "resource": {"type": "Record", "id": f"{request.object_type}/{request.record_id or 'new'}"},
            "context": {
                "tenant": request.tenant_id,
                "risk": int(request.risk),
                "roles": sorted(request.principal.roles),
                "connector": request.connector,
                "object_type": request.object_type,
                "operation": request.operation,
                "operations": sorted(request.operations()),
                "writes": request.writes(),
                "changed_fields": sorted(request.changed_fields()),
                "has_untrusted_text": bool(summary["has_untrusted_text"]),
                "min_trust": int(request.provenance.min_trust),
                "flags": list(summary["flags"]),
                "mode": request.origin.mode,
                "tenant_writes_last_hour": int(request.blast_radius.get("tenant_last_hour", 0)),
                "workflow_writes_last_hour": int(request.blast_radius.get("workflow_last_hour", 0)),
                "run_writes": int(request.blast_radius.get("run", 0)),
                "compensation": request.compensates is not None,
                "approved": approved,
            },
        }

    def _failed(self, why: str) -> PolicyDecision:
        return PolicyDecision(
            effect=PolicyEffect.DENY, reasons=[f"policy engine error: {why}"], engine=self.name
        )

    async def decide(self, request: PolicyInput) -> PolicyDecision:
        try:
            first = self._cedar.is_authorized(
                self._request(request, approved=False), self._policies, self._entities
            )
            # Cedar skips a policy that fails to evaluate. A skipped ``forbid`` would let a
            # write through, so any evaluation error denies.
            if first.diagnostics.errors:
                return self._failed(str(first.diagnostics.errors[0]))
            if first.allowed:
                return PolicyDecision(
                    effect=PolicyEffect.ALLOW,
                    rule_ids=[str(r) for r in first.diagnostics.reasons],
                    engine=self.name,
                )
            second = self._cedar.is_authorized(
                self._request(request, approved=True), self._policies, self._entities
            )
            if second.diagnostics.errors:
                return self._failed(str(second.diagnostics.errors[0]))
        except Exception as exc:
            log.exception("Cedar evaluation failed")
            return self._failed(type(exc).__name__)
        if second.allowed:
            return PolicyDecision(
                effect=PolicyEffect.REQUIRE_APPROVAL,
                reasons=["Cedar policy allows this action only with approval"],
                rule_ids=[str(r) for r in second.diagnostics.reasons],
                approvers=list(self._approvers),
                engine=self.name,
            )
        return PolicyDecision(
            effect=PolicyEffect.DENY,
            reasons=["denied by Cedar policy"],
            rule_ids=[str(r) for r in first.diagnostics.reasons],
            engine=self.name,
        )


# -- combination ----------------------------------------------------------------------------------


class CompositePolicy:
    """Asks several engines. The most restrictive answer wins and all its reasons are kept."""

    def __init__(self, engines: Sequence[PolicyEngine], *, name: str | None = None) -> None:
        if not engines:
            raise ConfigurationError("a composite policy needs at least one engine")
        self.engines = list(engines)
        self.name = name or "+".join(engine.name for engine in self.engines)

    async def decide(self, request: PolicyInput) -> PolicyDecision:
        decisions = [await engine.decide(request) for engine in self.engines]
        effect = max((d.effect for d in decisions), key=_SEVERITY.__getitem__)
        deciding = [d for d in decisions if d.effect is effect]
        approvers: list[str] = []
        reasons: list[str] = []
        rule_ids: list[str] = []
        for decision in deciding:
            approvers.extend(a for a in decision.approvers if a not in approvers)
            reasons.extend(r for r in decision.reasons if r not in reasons)
            rule_ids.extend(r for r in decision.rule_ids if r not in rule_ids)
        return PolicyDecision(
            effect=effect,
            reasons=reasons,
            rule_ids=rule_ids,
            approvers=approvers,
            required_approvals=max(d.required_approvals for d in deciding),
            engine=self.name,
        )
