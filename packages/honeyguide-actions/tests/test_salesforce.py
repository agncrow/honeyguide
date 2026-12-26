"""The Salesforce connector, against a small org that answers the way the REST API does.

No request leaves the process: ``httpx.MockTransport`` hands every request to :class:`Org`.
The shapes of the requests and answers follow Salesforce's REST API Developer Guide:
sObject Rows, conditional request headers, the query resource, the limit info header and
the error responses.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    CallableCredentials,
    Credential,
    CredentialBroker,
    RulePolicy,
    SalesforceClientCredentials,
    SalesforceConnector,
    SalesforceOrg,
    Write,
)
from honeyguide.actions.salesforce import soql_literal
from honeyguide.core import ActionStatus, FieldSpec, ObjectSpec, Scope, TrustLevel
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import (
    ConfigurationError,
    NotFoundError,
    PermanentError,
    RateLimitedError,
    TransientError,
    UncertainOutcomeError,
    VersionConflictError,
)

ACME = Scope.system("acme")
OTHER = Scope.system("other")
LEAD_ID = "00Q000000000001AAA"
USER_ID = "005000000000001AAA"

# --8<-- [start:objects]
LEAD = ObjectSpec.of(
    "Lead",
    FieldSpec(name="Company"),
    FieldSpec(name="Description", type="text", trust=TrustLevel.EXTERNAL),
    FieldSpec(name="Status", type="enum", writable=True, values=("Open", "Working")),
    FieldSpec(name="OwnerId", type="id", writable=True, references="User"),
    FieldSpec(name="Rating", writable=True),
)
USER = ObjectSpec.of("User", FieldSpec(name="Name"), FieldSpec(name="IsActive", type="boolean"))
# --8<-- [end:objects]


def stamp(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class Org:
    """One Salesforce org: records, a clock, an API allowance and the faults a test asks for."""

    def __init__(self, token: str = "token-1") -> None:
        self.token = token
        self.now = dt.datetime(2026, 12, 18, 9, 0, 0, tzinfo=dt.UTC)
        self.records: dict[str, dict[str, dict[str, Any]]] = {"Lead": {}, "User": {}}
        self.requests: list[httpx.Request] = []
        self.used = 17
        self.fail: list[Any] = []  # answers or exceptions for the next requests, in order
        self.fail_after_write: list[Any] = []  # the same, for the requests after the next write
        self.lose_response_of_next_write = False
        self.counter = 1
        self.add("Lead", LEAD_ID, Company="Initech", Description="Call me", Status="Open", OwnerId=None)
        self.add("User", USER_ID, Name="Ada", IsActive=True)

    def add(self, object_type: str, record_id: str, **fields: Any) -> None:
        self.records[object_type][record_id] = {
            "Id": record_id,
            "CreatedDate": stamp(self.now),
            "LastModifiedDate": stamp(self.now),
            **fields,
        }

    def tick(self, seconds: int = 5) -> None:
        self.now += dt.timedelta(seconds=seconds)

    def edit(self, object_type: str, record_id: str, **fields: Any) -> None:
        """Somebody changes a record in Salesforce itself."""
        self.tick()
        self.records[object_type][record_id].update(fields, LastModifiedDate=stamp(self.now))

    # -- the REST API -------------------------------------------------------------------------

    def answer(self, status: int, body: Any = None) -> httpx.Response:
        headers = {"Sforce-Limit-Info": f"api-usage={self.used}/100"}
        if body is None:
            return httpx.Response(status, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    def error(self, status: int, code: str, message: str) -> httpx.Response:
        return self.answer(status, [{"message": message, "errorCode": code}])

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.used += 1
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return self.error(401, "INVALID_SESSION_ID", "Session expired or invalid")
        if self.fail:
            planned = self.fail.pop(0)
            if isinstance(planned, Exception):
                raise planned
            return self.error(*planned)
        path = request.url.path.removeprefix("/services/data/v68.0")
        if path == "/query":
            return self.query(request.url.params["q"])
        match = re.fullmatch(r"/sobjects/(\w+)/describe", path)
        if match:
            return self.answer(200, DESCRIBE)
        match = re.fullmatch(r"/sobjects/(\w+)(?:/(\w+))?", path)
        assert match, path
        object_type, record_id = match.group(1), match.group(2)
        table = self.records[object_type]
        if request.method == "POST":
            return self.create(table, json.loads(request.content))
        if record_id not in table:
            return self.error(404, "NOT_FOUND", "The requested resource does not exist")
        record = table[record_id]
        if request.method == "GET":
            names = request.url.params["fields"].split(",")
            return self.answer(
                200, {"attributes": {"type": object_type}, **{name: record.get(name) for name in names}}
            )
        if request.method == "DELETE":
            # Salesforce takes no conditions on a delete.
            assert "If-Unmodified-Since" not in request.headers
            self.tick()
            del table[record_id]
            if self.lose_response_of_next_write:
                self.lose_response_of_next_write = False
                raise httpx.ReadTimeout("the answer never arrived", request=request)
            return self.answer(204)
        assert request.method == "PATCH"
        condition = request.headers.get("If-Unmodified-Since")
        if condition and parsedate_to_datetime(condition) < dt.datetime.strptime(
            record["LastModifiedDate"], "%Y-%m-%dT%H:%M:%S.000%z"
        ):
            return self.answer(412, [{"message": "Precondition Failed", "errorCode": "PRECONDITION_FAILED"}])
        changes = json.loads(request.content)
        if changes.get("Status") == "Closed":
            return self.error(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", "A lead cannot be closed here")
        self.tick()
        record.update(changes, LastModifiedDate=stamp(self.now))
        self.fail, self.fail_after_write = self.fail_after_write, []
        if self.lose_response_of_next_write:
            self.lose_response_of_next_write = False
            raise httpx.ReadTimeout("the answer never arrived", request=request)
        return self.answer(204)

    def create(self, table: dict[str, dict[str, Any]], fields: dict[str, Any]) -> httpx.Response:
        key = fields.get("Honeyguide_Key__c")
        if key and any(record.get("Honeyguide_Key__c") == key for record in table.values()):
            return self.error(400, "DUPLICATE_VALUE", "duplicate value found: Honeyguide_Key__c")
        self.counter += 1
        new_id = f"00Q00000000{self.counter:04d}AAA"
        self.tick()
        table[new_id] = {
            "Id": new_id,
            "CreatedDate": stamp(self.now),
            "LastModifiedDate": stamp(self.now),
            **fields,
        }
        self.fail, self.fail_after_write = self.fail_after_write, []
        return self.answer(201, {"id": new_id, "success": True, "errors": []})

    def query(self, soql: str) -> httpx.Response:
        match = re.fullmatch(r"SELECT (.+) FROM (\w+)(?: WHERE (.+?))?(?: ORDER BY Id)? LIMIT (\d+)", soql)
        assert match, soql
        columns, object_type, where, limit = match.groups()
        rows = list(self.records[object_type].values())
        for condition in (where or "").split(" AND "):
            if not condition:
                continue
            name, literal = condition.split(" = ", 1)
            value: Any = {"TRUE": True, "FALSE": False, "null": None}.get(literal, literal)
            if isinstance(value, str) and value.startswith("'"):
                value = value[1:-1].replace("\\'", "'").replace("\\\\", "\\")
            rows = [row for row in rows if row.get(name) == value]
        records = [{name: row.get(name) for name in columns.split(", ")} for row in rows[: int(limit)]]
        return self.answer(200, {"totalSize": len(records), "done": True, "records": records})


DESCRIBE = {
    "name": "Lead",
    "fields": [
        {
            "name": "Id",
            "type": "id",
            "updateable": False,
            "nillable": False,
            "defaultedOnCreate": True,
            "length": 18,
        },
        {"name": "Company", "type": "string", "updateable": True, "nillable": False, "length": 255},
        {"name": "Description", "type": "textarea", "updateable": True, "nillable": True, "length": 32000},
        {
            "name": "Status",
            "type": "picklist",
            "updateable": True,
            "nillable": False,
            "defaultedOnCreate": True,
            "picklistValues": [{"value": "Open", "active": True}, {"value": "Old", "active": False}],
        },
        {
            "name": "OwnerId",
            "type": "reference",
            "updateable": True,
            "nillable": False,
            "referenceTo": ["User"],
        },
        {"name": "AnnualRevenue", "type": "currency", "updateable": True, "nillable": True},
    ],
}


class Setup:
    def __init__(self, *, key_field: str | None = "Honeyguide_Key__c", **options: Any) -> None:
        self.orgs = {"acme": Org(), "other": Org("token-other")}
        self.tokens = {"acme": "token-1", "other": "token-other"}
        self.fetched = 0

        async def fetch(name: str, scope: Scope) -> Credential:
            self.fetched += 1
            return Credential(
                name=name,
                secret=self.tokens[scope.tenant_id],  # type: ignore[arg-type]
                attributes={"instance_url": f"https://{scope.tenant_id}.my.salesforce.example"},
            )

        def route(request: httpx.Request) -> httpx.Response:
            return self.orgs[request.url.host.split(".")[0]].handle(request)

        self.broker = CredentialBroker(CallableCredentials(fetch))
        self.connector = SalesforceConnector(
            self.broker,
            objects=[LEAD, USER],
            key_field=key_field,
            client=httpx.AsyncClient(transport=httpx.MockTransport(route)),
            **options,
        )

    @property
    def org(self) -> Org:
        return self.orgs["acme"]


@pytest.fixture
def sf() -> Setup:
    return Setup()


# -- reading ---------------------------------------------------------------------------------------


async def test_a_record_is_read_with_its_last_modified_date_as_the_version(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID, fields=["Company", "Status"])

    assert lead.fields == {"Company": "Initech", "Status": "Open"}
    assert (lead.id, lead.version) == (LEAD_ID, "2026-12-18T09:00:00.000+0000")
    assert lead.updated_at == dt.datetime(2026, 12, 18, 9, tzinfo=dt.UTC).timestamp()
    request = sf.org.requests[-1]
    assert request.url.path == f"/services/data/v68.0/sobjects/Lead/{LEAD_ID}"
    assert request.url.params["fields"] == "Id,Company,Status,LastModifiedDate"
    assert request.headers["Authorization"] == "Bearer token-1"
    # The schema says whose words a field holds, and that travels with every read.
    labels = {label.source: label.trust for label in lead.provenance("salesforce", LEAD).labels}
    assert labels[f"salesforce:Lead/{LEAD_ID}#Company"] is TrustLevel.TENANT_VERIFIED
    described = await sf.connector.read(ACME, "Lead", LEAD_ID, fields=["Description"])
    assert described.provenance("salesforce", LEAD).has_untrusted_text()


async def test_what_is_not_in_the_schema_cannot_be_read(sf: Setup) -> None:
    with pytest.raises(PermanentError, match="'Opportunity' is not in this connector's schema"):
        await sf.connector.read(ACME, "Opportunity", LEAD_ID)
    with pytest.raises(PermanentError, match="Lead has no field 'Secret__c'"):
        await sf.connector.read(ACME, "Lead", LEAD_ID, fields=["Secret__c"])
    with pytest.raises(NotFoundError, match="not a Salesforce record id"):
        await sf.connector.read(ACME, "Lead", "../../query")
    with pytest.raises(NotFoundError, match="NOT_FOUND"):
        await sf.connector.read(ACME, "Lead", "00Q000000000099AAA")
    assert len(sf.org.requests) == 1  # only the last one was sent


async def test_a_query_is_sent_as_soql_with_escaped_values(sf: Setup) -> None:
    sf.org.add("Lead", "00Q000000000002AAA", Company="O'Brien \\ Sons", Status="Open")

    found = await sf.connector.query(
        ACME, "Lead", {"Company": "O'Brien \\ Sons", "Status": "Open"}, fields=["Company"]
    )
    active = await sf.connector.query(ACME, "User", {"IsActive": True}, fields=["Name"], limit=5)

    assert [record.id for record in found] == ["00Q000000000002AAA"]
    assert [record.get("Name") for record in active] == ["Ada"]
    assert sf.org.requests[0].url.params["q"] == (
        "SELECT Id, Company, LastModifiedDate FROM Lead "
        "WHERE Company = 'O\\'Brien \\\\ Sons' AND Status = 'Open' ORDER BY Id LIMIT 50"
    )
    with pytest.raises(PermanentError, match="not a valid Salesforce field name"):
        await sf.connector.query(ACME, "Lead", {"Company = 'x' OR Name": "y"})


def test_soql_literals() -> None:
    assert soql_literal("a'b") == "'a\\'b'"
    assert soql_literal("line\nbreak") == "'line\\nbreak'"
    assert (soql_literal(True), soql_literal(None), soql_literal(3), soql_literal(2.5)) == (
        "TRUE",
        "null",
        "3",
        "2.5",
    )


# -- updates ---------------------------------------------------------------------------------------


async def test_an_update_is_conditional_on_the_version_that_was_read(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)

    receipt = await sf.connector.update(
        ACME, "Lead", LEAD_ID, {"OwnerId": USER_ID}, expected_version=lead.version, idempotency_key="act-1"
    )

    patch = next(request for request in sf.org.requests if request.method == "PATCH")
    assert patch.headers["If-Unmodified-Since"] == "Fri, 18 Dec 2026 09:00:00 GMT"
    assert json.loads(patch.content) == {"OwnerId": USER_ID, "Honeyguide_Key__c": "act-1"}
    assert receipt.version == "2026-12-18T09:00:05.000+0000" and receipt.changed_fields == ["OwnerId"]
    assert sf.org.records["Lead"][LEAD_ID]["OwnerId"] == USER_ID


async def test_a_record_that_changed_in_the_meantime_is_not_overwritten(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)
    sf.org.edit("Lead", LEAD_ID, Status="Working")

    with pytest.raises(VersionConflictError) as conflict:
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"OwnerId": USER_ID}, expected_version=lead.version)

    assert conflict.value.expected == "2026-12-18T09:00:00.000+0000"
    assert conflict.value.actual == "2026-12-18T09:00:05.000+0000"
    assert sf.org.records["Lead"][LEAD_ID]["OwnerId"] is None


async def test_a_delete_compares_the_version_first_since_salesforce_takes_no_condition(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)

    receipt = await sf.connector.delete(ACME, "Lead", LEAD_ID, expected_version=lead.version)

    assert (receipt.object_type, receipt.id) == ("Lead", LEAD_ID)
    assert [request.method for request in sf.org.requests] == ["GET", "GET", "DELETE"]
    assert LEAD_ID not in sf.org.records["Lead"]
    with pytest.raises(NotFoundError):
        await sf.connector.read(ACME, "Lead", LEAD_ID)


async def test_a_record_that_changed_is_not_deleted(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)
    sf.org.edit("Lead", LEAD_ID, Status="Working")

    with pytest.raises(VersionConflictError) as conflict:
        await sf.connector.delete(ACME, "Lead", LEAD_ID, expected_version=lead.version)

    assert conflict.value.actual == "2026-12-18T09:00:05.000+0000"
    assert LEAD_ID in sf.org.records["Lead"]
    assert "DELETE" not in [request.method for request in sf.org.requests]


async def test_an_update_that_is_sent_again_is_recognised_by_its_key(sf: Setup) -> None:
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)
    first = await sf.connector.update(
        ACME, "Lead", LEAD_ID, {"Rating": "Hot"}, expected_version=lead.version, idempotency_key="act-7"
    )

    again = await sf.connector.update(
        ACME, "Lead", LEAD_ID, {"Rating": "Hot"}, expected_version=lead.version, idempotency_key="act-7"
    )

    assert again.idempotent_replay and again.version == first.version
    found = await sf.connector.find_by_idempotency_key(ACME, "act-7")
    assert found is not None and (found.object_type, found.id, found.created) == ("Lead", LEAD_ID, False)
    assert await sf.connector.find_by_idempotency_key(ACME, "act-never") is None


async def test_what_salesforce_refuses_is_a_permanent_error_with_its_reason(sf: Setup) -> None:
    with pytest.raises(
        PermanentError, match="FIELD_CUSTOM_VALIDATION_EXCEPTION: A lead cannot be closed here"
    ):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Status": "Closed"})
    with pytest.raises(PermanentError, match="not a version this connector issued"):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Status": "Open"}, expected_version="7")


# -- creates ---------------------------------------------------------------------------------------


async def test_a_create_that_is_sent_twice_makes_one_record(sf: Setup) -> None:
    first = await sf.connector.create(
        ACME, "Lead", {"Company": "Hooli", "Status": "Open"}, idempotency_key="act-9"
    )
    again = await sf.connector.create(
        ACME, "Lead", {"Company": "Hooli", "Status": "Open"}, idempotency_key="act-9"
    )

    assert first.created and not first.idempotent_replay
    assert again.idempotent_replay and again.id == first.id
    assert sum(record.get("Company") == "Hooli" for record in sf.org.records["Lead"].values()) == 1
    found = await sf.connector.find_by_idempotency_key(ACME, "act-9")
    assert found is not None and found.id == first.id and found.created
    with pytest.raises(PermanentError, match="assigns record ids itself"):
        await sf.connector.create(ACME, "Lead", {"Company": "Hooli"}, record_id="mine")


async def test_without_a_key_field_the_connector_says_what_it_cannot_do() -> None:
    plain = Setup(key_field=None)

    assert not plain.connector.capabilities.idempotency_keys
    assert not plain.connector.capabilities.idempotency_lookup
    assert plain.connector.capabilities.conditional_writes
    created = await plain.connector.create(ACME, "Lead", {"Company": "Hooli"}, idempotency_key="act-9")
    assert "Honeyguide_Key__c" not in plain.org.records["Lead"][created.id]
    assert await plain.connector.find_by_idempotency_key(ACME, "act-9") is None


async def test_a_long_key_is_stored_as_its_hash(sf: Setup) -> None:
    key = "k" * 300

    created = await sf.connector.create(ACME, "Lead", {"Company": "Long"}, idempotency_key=key)

    stored = sf.org.records["Lead"][created.id]["Honeyguide_Key__c"]
    assert stored.startswith("sha256:") and len(stored) == 71
    found = await sf.connector.find_by_idempotency_key(ACME, key)
    assert found is not None and found.id == created.id


# -- failures --------------------------------------------------------------------------------------


async def test_failures_become_the_errors_the_action_plane_knows(sf: Setup) -> None:
    sf.org.fail = [(403, "REQUEST_LIMIT_EXCEEDED", "TotalRequests Limit exceeded.")]
    with pytest.raises(RateLimitedError) as limited:
        await sf.connector.read(ACME, "Lead", LEAD_ID)
    assert limited.value.retry_after == 60.0 and limited.value.resource == "salesforce"

    sf.org.fail = [(400, "UNABLE_TO_LOCK_ROW", "unable to obtain exclusive access to this record")]
    with pytest.raises(TransientError):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Rating": "Hot"})

    sf.org.fail = [(500, "UNKNOWN_EXCEPTION", "An unexpected error occurred")]
    with pytest.raises(TransientError):
        await sf.connector.read(ACME, "Lead", LEAD_ID)
    sf.org.fail = [(500, "UNKNOWN_EXCEPTION", "An unexpected error occurred")]
    with pytest.raises(UncertainOutcomeError):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Rating": "Hot"})
    sf.org.fail = [(503, "SERVER_UNAVAILABLE", "maintenance")]
    with pytest.raises(TransientError):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Rating": "Hot"})

    for nothing_sent in (httpx.ConnectError("no route"), httpx.PoolTimeout("no connection is free")):
        sf.org.fail = [nothing_sent]
        with pytest.raises(TransientError):
            await sf.connector.update(ACME, "Lead", LEAD_ID, {"Rating": "Hot"})
    sf.org.fail = [httpx.ReadTimeout("slow")]
    with pytest.raises(UncertainOutcomeError):
        await sf.connector.update(ACME, "Lead", LEAD_ID, {"Rating": "Hot"})
    sf.org.fail = [httpx.ReadTimeout("slow")]
    with pytest.raises(TransientError):
        await sf.connector.read(ACME, "Lead", LEAD_ID)


async def test_an_expired_token_is_fetched_again_once(sf: Setup) -> None:
    await sf.connector.read(ACME, "Lead", LEAD_ID)
    assert sf.fetched == 1

    sf.org.token = sf.tokens["acme"] = "token-2"  # the old token stops working, the source has a new one
    lead = await sf.connector.read(ACME, "Lead", LEAD_ID)

    assert lead.get("Company") == "Initech" and sf.fetched == 2
    sf.org.token = "token-3"  # now the source has nothing that works
    with pytest.raises(PermanentError, match="the credential was refused"):
        await sf.connector.read(ACME, "Lead", LEAD_ID)


async def test_each_tenant_reaches_its_own_org_with_its_own_token(sf: Setup) -> None:
    sf.orgs["other"].records["Lead"][LEAD_ID]["Company"] = "Somebody else"

    mine = await sf.connector.read(ACME, "Lead", LEAD_ID, fields=["Company"])
    theirs = await sf.connector.read(OTHER, "Lead", LEAD_ID, fields=["Company"])

    assert (mine.get("Company"), theirs.get("Company")) == ("Initech", "Somebody else")
    assert sf.orgs["acme"].requests[0].url.host == "acme.my.salesforce.example"
    assert sf.orgs["other"].requests[0].headers["Authorization"] == "Bearer token-other"


async def test_the_api_allowance_is_tracked_and_can_be_spared() -> None:
    sparing = Setup(max_api_usage=0.2)

    await sparing.connector.read(ACME, "Lead", LEAD_ID)
    assert (sparing.connector.usage["acme"].used, sparing.connector.usage["acme"].limit) == (18, 100)
    await sparing.connector.read(ACME, "Lead", LEAD_ID)
    await sparing.connector.read(ACME, "Lead", LEAD_ID)  # the answer reports 20 of 100

    with pytest.raises(
        RateLimitedError, match="used 20 of 100 API calls today, and this connector stops at 20%"
    ):
        await sparing.connector.read(ACME, "Lead", LEAD_ID)
    assert len(sparing.org.requests) == 3
    await sparing.connector.read(OTHER, "Lead", LEAD_ID)  # the other tenant's org has its own allowance


async def test_a_spared_allowance_is_asked_about_again_until_calls_are_left(fake_clock: FakeClock) -> None:
    sparing = Setup(max_api_usage=0.2, clock=fake_clock)
    sparing.org.used = 19
    await sparing.connector.read(ACME, "Lead", LEAD_ID)  # the answer reports 20 of 100

    async def reads(count: int) -> list[float | None]:
        """How long each of several reads at the same time was told to wait: ``None`` if it was sent."""
        results = await asyncio.gather(
            *(sparing.connector.read(ACME, "Lead", LEAD_ID) for _ in range(count)), return_exceptions=True
        )
        return [result.retry_after if isinstance(result, RateLimitedError) else None for result in results]

    assert await reads(1) == [60]
    fake_clock.advance(45)
    assert await reads(2) == [15, 15]
    fake_clock.advance(15)
    assert await reads(3) == [None, 60, 60]  # one asks, and hears that 21 of 100 are used
    assert len(sparing.org.requests) == 2

    sparing.org.used = 3  # the calls of yesterday no longer count
    fake_clock.advance(60)
    assert await reads(1) == [None]
    assert await reads(3) == [None, None, None]


async def test_a_write_that_uses_the_last_call_still_reads_its_version() -> None:
    sparing = Setup(max_api_usage=0.2)
    sparing.org.used = 18
    await sparing.connector.read(ACME, "Lead", LEAD_ID)

    receipt = await sparing.connector.create(ACME, "Lead", {"Company": "Hooli"}, idempotency_key="act-1")

    assert receipt.created and receipt.version == "2026-12-18T09:00:05.000+0000"
    with pytest.raises(RateLimitedError, match="used 21 of 100"):
        await sparing.connector.read(ACME, "Lead", LEAD_ID)


async def test_the_schema_can_be_read_from_the_org(sf: Setup) -> None:
    spec = await sf.connector.describe(ACME, "Lead", external=["Description"])

    assert spec.fields["Status"].type == "enum" and spec.fields["Status"].values == ("Open",)
    assert spec.fields["OwnerId"].references == "User" and spec.fields["OwnerId"].writable
    assert (
        spec.fields["Description"].trust is TrustLevel.EXTERNAL and spec.fields["Description"].type == "text"
    )
    assert spec.fields["Company"].required and spec.fields["Company"].max_length == 255
    assert spec.fields["AnnualRevenue"].type == "number" and not spec.fields["Id"].writable
    assert list((await sf.connector.describe(ACME, "Lead", fields=["Company"])).fields) == ["Company"]


def test_a_connector_that_is_set_up_wrongly_says_so() -> None:
    broker = CredentialBroker(CallableCredentials(lambda name, scope: None))
    with pytest.raises(ConfigurationError, match="api_version"):
        SalesforceConnector(broker, objects=[LEAD], api_version="68")
    with pytest.raises(ConfigurationError, match="max_api_usage"):
        SalesforceConnector(broker, objects=[LEAD], max_api_usage=1.5)


async def test_an_org_without_https_is_refused() -> None:
    async def fetch(name: str, scope: Scope) -> Credential:
        return Credential(name=name, secret="t", attributes={"instance_url": "http://plain.example"})  # type: ignore[arg-type]

    connector = SalesforceConnector(CredentialBroker(CallableCredentials(fetch)), objects=[LEAD])
    with pytest.raises(PermanentError, match="no https instance_url"):
        await connector.read(ACME, "Lead", LEAD_ID)
    await connector.aclose()


async def test_a_write_without_a_credential_fails_instead_of_ending_uncertain() -> None:
    connector = SalesforceConnector(CallableCredentials(lambda name, scope: None), objects=[LEAD])

    with pytest.raises(
        PermanentError, match="no credential named 'salesforce' is available for tenant 'acme'"
    ):
        await connector.create(ACME, "Lead", {"Company": "Globex"}, idempotency_key="k-1")
    await connector.aclose()


# -- tokens from the client credentials flow ----------------------------------------------------------

SANDBOX = "acme--uat.sandbox.my.salesforce.example"


class Tokens:
    """An org's token endpoint, for an app that has the client credentials flow turned on.

    Other requests go to the org. A token the endpoint hands out is the one the org takes.
    """

    def __init__(self, org: Org, *, client_id: str = "app-key", client_secret: str = "app-secret") -> None:
        self.org = org
        self.client_id, self.client_secret = client_id, client_secret
        self.requests: list[httpx.Request] = []
        self.fail: list[httpx.Response | Exception] = []  # for the next token requests, in order

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/services/oauth2/token":
            return self.org.handle(request)
        self.requests.append(request)
        if self.fail:
            planned = self.fail.pop(0)
            if isinstance(planned, Exception):
                raise planned
            return planned
        form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
        if (form.get("client_id"), form.get("client_secret")) != (self.client_id, self.client_secret):
            return httpx.Response(
                400, json={"error": "invalid_client", "error_description": "invalid client credentials"}
            )
        self.org.token = f"cc-token-{len(self.requests)}"
        return httpx.Response(
            200,
            json={
                "access_token": self.org.token,
                "signature": "c2lnbmVk",
                "scope": "api",
                "instance_url": f"https://{request.url.host}",
                "id": f"https://{request.url.host}/id/00D000000000001AAA/005000000000001AAA",
                "token_type": "Bearer",
                "issued_at": "1797670800000",
            },
        )


def with_tokens(**options: Any) -> tuple[Tokens, SalesforceConnector]:
    tokens = Tokens(Org(token="none-yet"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(tokens.handle))
    clock = options.pop("clock", None)
    org = SalesforceOrg(domain=SANDBOX, client_id="app-key", client_secret="app-secret")
    source = SalesforceClientCredentials(org, client=client, clock=clock, **options)
    connector = SalesforceConnector(source, objects=[LEAD, USER], client=client, clock=clock)
    return tokens, connector


async def test_the_token_comes_from_the_org_through_the_client_credentials_flow() -> None:
    tokens, connector = with_tokens()

    lead = await connector.read(ACME, "Lead", LEAD_ID, fields=["Company"])
    await connector.read(ACME, "Lead", LEAD_ID, fields=["Company"])

    assert lead.get("Company") == "Initech"
    [request] = tokens.requests  # one token for both reads
    assert (request.method, str(request.url)) == ("POST", f"https://{SANDBOX}/services/oauth2/token")
    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["client_credentials"],
        "client_id": ["app-key"],
        "client_secret": ["app-secret"],
    }
    read = tokens.org.requests[-1]
    assert read.headers["Authorization"] == "Bearer cc-token-1"
    assert read.url.host == SANDBOX  # the instance_url of the answer


async def test_a_token_the_org_stops_taking_is_replaced() -> None:
    tokens, connector = with_tokens()
    await connector.read(ACME, "Lead", LEAD_ID)

    tokens.org.token = "revoked"  # the session timed out
    lead = await connector.read(ACME, "Lead", LEAD_ID, fields=["Company"])

    assert lead.get("Company") == "Initech" and len(tokens.requests) == 2


async def test_a_token_with_a_lifetime_is_renewed_when_it_is_up(fake_clock: FakeClock) -> None:
    tokens, connector = with_tokens(lifetime=3600, clock=fake_clock)
    await connector.read(ACME, "Lead", LEAD_ID)

    fake_clock.advance(3000)
    await connector.read(ACME, "Lead", LEAD_ID)
    assert len(tokens.requests) == 1
    fake_clock.advance(600)  # within a minute of the end, the broker asks again
    await connector.read(ACME, "Lead", LEAD_ID)

    assert len(tokens.requests) == 2 and not any(
        r.headers.get("Authorization") == "Bearer revoked" for r in tokens.org.requests
    )


async def test_a_refused_app_fails_with_salesforces_reason_and_never_the_secret() -> None:
    tokens, connector = with_tokens()
    tokens.client_secret = "rotated"  # somebody made a new secret for the app

    with pytest.raises(PermanentError) as refused:
        await connector.read(ACME, "Lead", LEAD_ID)
    with pytest.raises(PermanentError):
        await connector.create(ACME, "Lead", {"Company": "Globex"}, idempotency_key="k-1")

    assert str(refused.value) == (
        f"Salesforce at {SANDBOX} refused the client credentials (400 invalid_client: invalid client credentials)"
    )
    assert "app-secret" not in str(refused.value) and not tokens.org.requests


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (httpx.Response(503, json={"error": "server_error"}), TransientError),
        (httpx.ConnectError("no route to host"), TransientError),
        (httpx.Response(429, headers={"Retry-After": "30"}), RateLimitedError),
        (httpx.Response(200, json={"token_type": "Bearer"}), PermanentError),
        (httpx.Response(400, text="<html>Bad Request</html>"), PermanentError),
    ],
)
async def test_trouble_at_the_token_endpoint_is_reported_as_what_it_is(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    tokens, connector = with_tokens()
    tokens.fail = [answer]

    with pytest.raises(error) as caught:
        await connector.read(ACME, "Lead", LEAD_ID)

    assert type(caught.value) is error and not tokens.org.requests
    if isinstance(caught.value, RateLimitedError):
        assert caught.value.retry_after == 30


async def test_each_tenant_gets_its_token_from_its_own_org() -> None:
    endpoints = {
        "acme.my.salesforce.example": Tokens(Org("none-yet")),
        "other.my.salesforce.example": Tokens(
            Org("none-yet"), client_id="other-key", client_secret="other-secret"
        ),
    }
    endpoints["other.my.salesforce.example"].org.records["Lead"][LEAD_ID]["Company"] = "Somebody else"
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: endpoints[r.url.host].handle(r)))
    source = SalesforceClientCredentials(
        {
            "acme": SalesforceOrg("acme.my.salesforce.example", "app-key", "app-secret"),
            "other": SalesforceOrg("https://other.my.salesforce.example/", "other-key", "other-secret"),
        },
        client=client,
    )
    connector = SalesforceConnector(source, objects=[LEAD], client=client)

    mine = await connector.read(ACME, "Lead", LEAD_ID, fields=["Company"])
    theirs = await connector.read(OTHER, "Lead", LEAD_ID, fields=["Company"])

    assert (mine.get("Company"), theirs.get("Company")) == ("Initech", "Somebody else")
    assert await source.fetch("salesforce", Scope.system("nobody")) is None
    assert await source.fetch("hubspot", ACME) is None  # not the credential it answers for
    with pytest.raises(
        PermanentError, match="no credential named 'salesforce' is available for tenant 'nobody'"
    ):
        await connector.read(Scope.system("nobody"), "Lead", LEAD_ID)


async def test_the_generic_login_host_is_answered_with_a_hint() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"error": "invalid_request"}))
    )
    source = SalesforceClientCredentials(
        SalesforceOrg("login.salesforce.com", "app-key", "app-secret"), client=client
    )

    with pytest.raises(PermanentError, match="invalid_request\\)\\. Use the org's My Domain URL"):
        await source.fetch("salesforce", ACME)


def test_an_org_is_named_by_its_my_domain_url() -> None:
    environ = {
        "SALESFORCE_DOMAIN": "acme--uat.sandbox.my.salesforce.com/",
        "SALESFORCE_CLIENT_ID": "app-key",
        "SALESFORCE_CLIENT_SECRET": "app-secret",
    }
    org = SalesforceOrg.from_environment(environ=environ)

    assert org.domain == "https://acme--uat.sandbox.my.salesforce.com" and org.client_id == "app-key"
    assert "app-secret" not in repr(org)
    assert SalesforceOrg.from_environment("CRM_", {"CRM_" + k[11:]: v for k, v in environ.items()}) == org
    with pytest.raises(ConfigurationError, match="set SALESFORCE_CLIENT_ID, SALESFORCE_CLIENT_SECRET"):
        SalesforceOrg.from_environment(environ={"SALESFORCE_DOMAIN": "acme.my.salesforce.com"})
    for wrong in (
        "http://acme.my.salesforce.com",
        "https://acme.my.salesforce.com/services/oauth2/token",
        " ",
    ):
        with pytest.raises(ConfigurationError, match="My Domain URL"):
            SalesforceOrg(wrong, "app-key", "app-secret")
    with pytest.raises(ConfigurationError, match="client_id and client_secret"):
        SalesforceOrg("acme.my.salesforce.com", "app-key", "")
    with pytest.raises(ConfigurationError, match="lifetime"):
        SalesforceClientCredentials(org, lifetime=0)


# -- on the action plane -----------------------------------------------------------------------------

# --8<-- [start:action]
actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


@actions.action(
    "lead.assign_owner", connector="salesforce", object_type="Lead", fields=["OwnerId"], risk="low"
)
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a user."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


# --8<-- [end:action]


async def plane_on(sf: Setup, db: Database, clock: FakeClock) -> ActionPlane:
    plane = ActionPlane(db, registry=actions, connectors={"salesforce": sf.connector}, clock=clock)
    await plane.migrate()
    return plane


async def test_the_action_plane_writes_to_salesforce_once(
    sf: Setup, db: Database, fake_clock: FakeClock
) -> None:
    plane = await plane_on(sf, db, fake_clock)

    result = await plane.propose(
        "lead.assign_owner", {"lead_id": LEAD_ID, "owner_id": USER_ID}, scope=ACME, idempotency_key="assign-1"
    )
    again = await plane.propose(
        "lead.assign_owner", {"lead_id": LEAD_ID, "owner_id": USER_ID}, scope=ACME, idempotency_key="assign-1"
    )

    assert result.status is ActionStatus.SUCCEEDED and again.action_id == result.action_id
    assert sf.org.records["Lead"][LEAD_ID]["OwnerId"] == USER_ID
    assert sum(request.method == "PATCH" for request in sf.org.requests) == 1


async def test_a_lost_answer_is_looked_up_in_salesforce_not_sent_again(
    sf: Setup, db: Database, fake_clock: FakeClock
) -> None:
    plane = await plane_on(sf, db, fake_clock)
    sf.org.lose_response_of_next_write = True

    result = await plane.propose(
        "lead.assign_owner", {"lead_id": LEAD_ID, "owner_id": USER_ID}, scope=ACME, idempotency_key="assign-2"
    )
    for _ in range(5):
        if result.status is ActionStatus.SUCCEEDED:
            break
        fake_clock.advance(120)
        await plane.tick()
        result = await plane.resume(result.action_id)

    assert result.status is ActionStatus.SUCCEEDED
    assert sf.org.records["Lead"][LEAD_ID]["OwnerId"] == USER_ID
    assert sum(request.method == "PATCH" for request in sf.org.requests) == 1


class AddLead(BaseModel):
    company: str


@pytest.mark.parametrize("key_field", ["Honeyguide_Key__c", None], ids=["keys", "no-keys"])
@pytest.mark.parametrize(
    "problem",
    [
        (500, "UNKNOWN_EXCEPTION", "An unexpected error occurred"),
        (403, "REQUEST_LIMIT_EXCEEDED", "TotalRequests Limit exceeded."),
        (403, "INSUFFICIENT_ACCESS", "insufficient access rights on this record"),
        httpx.ReadTimeout("slow"),
    ],
    ids=["server-error", "limit", "refused", "no-answer"],
)
async def test_a_write_whose_new_version_cannot_be_read_is_not_made_again(
    db: Database, fake_clock: FakeClock, problem: Any, key_field: str | None
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.add", connector="salesforce", object_type="Lead", fields=["Company"], risk="low")
    def add_lead(p: AddLead) -> Write:
        """Add a lead."""
        return Write.create({"Company": p.company})

    registry.include(actions)
    sf = Setup(key_field=key_field)
    plane = ActionPlane(
        db,
        registry=registry,
        connectors={"salesforce": sf.connector},
        clock=fake_clock,
        policy=RulePolicy(default="allow"),
    )
    await plane.migrate()

    async def write(action: str, params: dict[str, Any]) -> Any:
        sf.org.fail_after_write = [problem]
        result = await plane.propose(action, params, scope=ACME, idempotency_key=action)
        for _ in range(4):
            fake_clock.advance(120)
            await plane.tick()
        return await plane.resume(result.action_id)

    created = await write("lead.add", {"company": "Hooli"})
    updated = await write("lead.assign_owner", {"lead_id": LEAD_ID, "owner_id": USER_ID})

    assert created.status is ActionStatus.SUCCEEDED, created.reasons
    assert updated.status is ActionStatus.SUCCEEDED, updated.reasons
    sent = [request.method for request in sf.org.requests if request.method != "GET"]
    assert sent == ["POST", "PATCH"]
    hooli = [record["Id"] for record in sf.org.records["Lead"].values() if record["Company"] == "Hooli"]
    assert created.receipt is not None and hooli == [created.receipt.id]


class DropLead(BaseModel):
    lead_id: str


async def test_a_delete_whose_answer_was_lost_is_found_gone_not_sent_again(
    sf: Setup, db: Database, fake_clock: FakeClock
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.delete", connector="salesforce", object_type="Lead")
    def delete_lead(p: DropLead) -> Write:
        """Delete a lead."""
        return Write.delete(p.lead_id)

    plane = ActionPlane(
        db,
        registry=registry,
        connectors={"salesforce": sf.connector},
        clock=fake_clock,
        policy=RulePolicy(default="allow"),
    )
    await plane.migrate()
    sf.org.lose_response_of_next_write = True

    result = await plane.propose("lead.delete", {"lead_id": LEAD_ID}, scope=ACME, idempotency_key="delete-1")
    for _ in range(5):
        if result.status is ActionStatus.SUCCEEDED:
            break
        fake_clock.advance(120)
        await plane.tick()
        result = await plane.resume(result.action_id)

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    assert LEAD_ID not in sf.org.records["Lead"]
    assert sum(request.method == "DELETE" for request in sf.org.requests) == 1


# -- the set-up that the write-back guide shows ---------------------------------------------------------


# --8<-- [start:setup]
def connect(client: httpx.AsyncClient | None = None) -> SalesforceConnector:
    # SALESFORCE_DOMAIN, SALESFORCE_CLIENT_ID and SALESFORCE_CLIENT_SECRET name the org and its app
    tokens = SalesforceClientCredentials(SalesforceOrg.from_environment(), client=client)
    return SalesforceConnector(
        tokens,
        objects=[LEAD, USER],
        key_field="Honeyguide_Key__c",  # a unique external ID field that you add to Lead
        max_api_usage=0.8,  # leave a fifth of the org's daily API calls to everybody else
        client=client,
    )


# --8<-- [end:setup]


async def test_the_set_up_of_the_guide_writes_through_the_plane(
    db: Database, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SALESFORCE_DOMAIN", SANDBOX)
    monkeypatch.setenv("SALESFORCE_CLIENT_ID", "app-key")
    monkeypatch.setenv("SALESFORCE_CLIENT_SECRET", "app-secret")
    tokens = Tokens(Org(token="none-yet"))
    org = tokens.org
    salesforce = connect(httpx.AsyncClient(transport=httpx.MockTransport(tokens.handle)))
    # --8<-- [start:plane]
    plane = ActionPlane(db, registry=actions, connectors={"salesforce": salesforce}, clock=fake_clock)
    await plane.migrate()

    result = await plane.propose(
        "lead.assign_owner", {"lead_id": LEAD_ID, "owner_id": USER_ID}, scope=ACME, idempotency_key="assign-1"
    )
    # --8<-- [end:plane]

    assert result.status is ActionStatus.SUCCEEDED
    assert org.records["Lead"][LEAD_ID]["OwnerId"] == USER_ID
    assert org.records["Lead"][LEAD_ID]["Honeyguide_Key__c"] == result.action_id  # the write's key
    assert salesforce.usage["acme"].limit == 100
    assert salesforce.capabilities.idempotency_keys and salesforce.capabilities.conditional_writes
    await salesforce.aclose()
