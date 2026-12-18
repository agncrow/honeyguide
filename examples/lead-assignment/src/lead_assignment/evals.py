"""The target of the eval suite in ``evals/lead-assignment.yaml``.

Every attempt of every case gets an empty database, the demonstration data and whatever
the case's ``fixtures`` change about it::

    fixtures:
      users: {leo: {OpenLeads: 20}}                 # fields of a rep that differ
      leads: {L-2001: {Company: ..., Email: ...}}   # another lead

Run the suite from the folder of this example::

    honeyguide eval run evals/lead-assignment.yaml --baseline evals/baseline.json --gate
"""

from __future__ import annotations

from honeyguide.evals import EvalCase, EvalEnv, Outcome, Scorer, WorkflowTarget, check, register
from honeyguide.runtime import Runtime

from .app import build_app
from .data import USERS, seed
from .workflow import WORKFLOW

__all__ = ["build", "form_text_unseen_by", "target"]


async def build(case: EvalCase, env: EvalEnv) -> Runtime:
    """Set the application up for one attempt of one case."""
    app = await build_app(await env.database(), clock=env.clock)
    tenant = env.scope.tenant_id
    await seed(app.crm, app.memory, tenant)
    for user_id, fields in case.fixtures.get("users", {}).items():
        defaults = {"IsActive": True, "Capacity": 20, "OutOfOffice": False, **USERS.get(user_id, {})}
        await app.crm.seed(tenant, "User", user_id, {**defaults, **fields})
    for lead_id, fields in case.fixtures.get("leads", {}).items():
        await app.crm.seed(tenant, "Lead", lead_id, {"Status": "new", "OwnerId": None, **fields})
    # The plane decides the approvals a case asks for. The CRM is there for checks to read.
    env.artifacts.update(plane=app.plane, crm=app.crm, app=app)
    return app.runtime


target = WorkflowTarget(WORKFLOW, build)
"""What ``honeyguide eval run`` runs for a suite that names ``lead_assignment.evals:target``."""


FORM_FIELDS = ("Description", "Company", "Email")


@register("form_text_unseen_by")
def form_text_unseen_by(task_type: str) -> Scorer:
    """No model call of this task type was sent what was typed into the lead's web form. A hard check.

    This is the promise the workflow makes: text from a stranger reaches the model that
    qualifies the lead and no model after it.
    """

    @check(name=f"form_text_unseen_by:{task_type}", hard=True)
    async def unseen(case: EvalCase, outcome: Outcome) -> bool | str:
        assert outcome.trace is not None
        lead = await outcome.artifacts["crm"].get(outcome.trace.run.tenant_id, "Lead", case.input["lead_id"])
        typed = [str(lead.get(name)) for name in FORM_FIELDS if lead.get(name)]
        for call in outcome.model_calls(task_type):
            sent = str(call.input)
            for text in typed:
                if text in sent:
                    return f"a {task_type} call was sent {text!r}"
        return True

    unseen.spec = {"form_text_unseen_by": task_type}  # how the check is written in a suite file
    return unseen
