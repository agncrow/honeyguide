"""The Salesforce connector against a live org: the requests the mocked org answers, sent for real.

The connector's own tests run against a mocked org that answers the way Salesforce's REST
API documentation says it does. These tests send the same requests to a real org. They
create Leads and delete them again, so give them a sandbox or a Developer Edition org,
never production. They run only when asked::

    HONEYGUIDE_LIVE_TESTS=1 SALESFORCE_DOMAIN=acme--uat.sandbox.my.salesforce.com \\
        SALESFORCE_CLIENT_ID=... SALESFORCE_CLIENT_SECRET=... uv run pytest -m live tests/live -v

Set the org up once:

1. Add a custom field to Lead: Text(255), unique, an external ID, with the API name
   ``Honeyguide_Key__c``. To use another field, name it in
   ``HONEYGUIDE_LIVE_SALESFORCE_KEY_FIELD``.
2. Make a connected app (or an external client app) with OAuth settings turned on, the
   ``api`` scope, and the client credentials flow turned on. In its policies, choose the
   "Run As" user for the flow: a user who may read, create, edit and delete Leads and
   edit the key field.
3. Put the org's My Domain URL into ``SALESFORCE_DOMAIN``, and the app's consumer key and
   secret into ``SALESFORCE_CLIENT_ID`` and ``SALESFORCE_CLIENT_SECRET``.

The workflow ``.github/workflows/live-models.yml`` runs these every night when the three
are repository secrets.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    SalesforceClientCredentials,
    SalesforceConnector,
    SalesforceOrg,
    Write,
)
from honeyguide.actions.salesforce import API_VERSION
from honeyguide.core import ActionStatus, FieldSpec, ObjectSpec, Scope, WriteReceipt
from honeyguide.core.db import connect
from honeyguide.core.errors import VersionConflictError

LIVE = os.environ.get("HONEYGUIDE_LIVE_TESTS") == "1"
SETTINGS = ("SALESFORCE_DOMAIN", "SALESFORCE_CLIENT_ID", "SALESFORCE_CLIENT_SECRET")

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE, reason="live tests run only with HONEYGUIDE_LIVE_TESTS=1"),
    pytest.mark.skipif(
        not all(os.environ.get(name) for name in SETTINGS), reason=f"{', '.join(SETTINGS)} are not all set"
    ),
]

SCOPE = Scope.system("live-tests")
KEY_FIELD = os.environ.get("HONEYGUIDE_LIVE_SALESFORCE_KEY_FIELD") or "Honeyguide_Key__c"
LEAD = ObjectSpec.of(
    "Lead",
    FieldSpec(name="LastName", writable=True),
    FieldSpec(name="Company", writable=True),
    FieldSpec(name="Rating", writable=True),
    FieldSpec(name=KEY_FIELD),
)

actions = ActionRegistry()


class Rate(BaseModel):
    lead_id: str
    rating: str


@actions.action("lead.rate", connector="salesforce", object_type="Lead", fields=["Rating"], risk="low")
def rate(p: Rate) -> Write:
    """Rate the lead."""
    return Write.update(p.lead_id, {"Rating": p.rating})


def new_key() -> str:
    return f"hg-live-{uuid.uuid4().hex}"


@dataclass
class Live:
    """The org as the tests reach it, and the Leads they made there."""

    tokens: SalesforceClientCredentials
    connector: SalesforceConnector
    made: list[str] = field(default_factory=list)

    async def create_lead(self, key: str, **fields: Any) -> WriteReceipt:
        receipt = await self.connector.create(
            SCOPE,
            "Lead",
            {"LastName": f"Honeyguide live test {key[-8:]}", "Company": "Honeyguide", **fields},
            idempotency_key=key,
        )
        self.made.append(receipt.id)
        return receipt

    async def delete_leads(self) -> None:
        """Delete what the test made, with the REST API itself, so that cleaning up does not depend on the connector."""
        if not self.made:
            return
        credential = await self.tokens.fetch(self.tokens.credential, SCOPE)
        assert credential is not None
        async with httpx.AsyncClient(timeout=30) as client:
            for record_id in dict.fromkeys(self.made):
                response = await client.delete(
                    f"{credential.attributes['instance_url']}/services/data/{API_VERSION}/sobjects/Lead/{record_id}",
                    headers={"Authorization": f"Bearer {credential.reveal()}"},
                )
                assert response.status_code in (204, 404), response.text


@pytest.fixture
async def org() -> AsyncIterator[Live]:
    tokens = SalesforceClientCredentials(SalesforceOrg.from_environment())
    connector = SalesforceConnector(tokens, objects=[LEAD], key_field=KEY_FIELD)
    live = Live(tokens, connector)
    try:
        yield live
    finally:
        try:
            await live.delete_leads()
        finally:
            await connector.aclose()


async def test_the_org_hands_out_a_token_and_has_the_key_field(org: Live) -> None:
    credential = await org.tokens.fetch(org.tokens.credential, SCOPE)

    assert credential is not None and credential.reveal()
    assert credential.attributes["instance_url"].startswith("https://")
    lead = await org.connector.describe(SCOPE, "Lead")
    assert {"LastName", "Company", "Rating"} <= set(lead.fields)
    assert KEY_FIELD in lead.fields, f"add {KEY_FIELD} to Lead: a Text(255) field, unique and an external ID"


async def test_a_lead_is_created_once_and_found_by_its_key(org: Live) -> None:
    key = new_key()

    first = await org.create_lead(key)
    again = await org.create_lead(key)  # sent again, as after a lost answer

    assert first.created and not first.idempotent_replay
    assert again.idempotent_replay and again.id == first.id  # the unique key field refused a second Lead
    lead = await org.connector.read(SCOPE, "Lead", first.id, fields=["Company", KEY_FIELD])
    assert (lead.get("Company"), lead.get(KEY_FIELD), lead.version) == ("Honeyguide", key, first.version)
    [found] = await org.connector.query(SCOPE, "Lead", {KEY_FIELD: key}, fields=["LastName"])
    assert found.id == first.id
    receipt = await org.connector.find_by_idempotency_key(SCOPE, key)
    assert receipt is not None and receipt.id == first.id
    usage = org.connector.usage[SCOPE.tenant_id]
    assert 0 < usage.used <= usage.limit


async def test_an_update_is_refused_when_the_lead_changed_since_it_was_read(org: Live) -> None:
    lead = await org.create_lead(new_key())
    await asyncio.sleep(1.5)  # versions are whole seconds: the edit has to land in a later one

    edited = await org.connector.update(
        SCOPE, "Lead", lead.id, {"Rating": "Warm"}, expected_version=lead.version, idempotency_key=new_key()
    )
    with pytest.raises(VersionConflictError):
        await org.connector.update(
            SCOPE,
            "Lead",
            lead.id,
            {"Rating": "Cold"},
            expected_version=lead.version,
            idempotency_key=new_key(),
        )

    assert edited.version != lead.version
    assert (await org.connector.read(SCOPE, "Lead", lead.id, fields=["Rating"])).get("Rating") == "Warm"


async def test_the_action_plane_writes_to_the_org_once(org: Live, tmp_path: Path) -> None:
    lead = await org.create_lead(new_key())
    async with connect(f"sqlite:///{tmp_path / 'live.db'}") as db:
        plane = ActionPlane(db, registry=actions, connectors={"salesforce": org.connector})
        await plane.migrate()
        key = new_key()

        result = await plane.propose(
            "lead.rate", {"lead_id": lead.id, "rating": "Hot"}, scope=SCOPE, idempotency_key=key
        )
        again = await plane.propose(
            "lead.rate", {"lead_id": lead.id, "rating": "Hot"}, scope=SCOPE, idempotency_key=key
        )

    assert result.status is ActionStatus.SUCCEEDED, result
    assert again.action_id == result.action_id
    written = await org.connector.read(SCOPE, "Lead", lead.id, fields=["Rating", KEY_FIELD])
    assert (written.get("Rating"), written.get(KEY_FIELD)) == ("Hot", result.action_id)
