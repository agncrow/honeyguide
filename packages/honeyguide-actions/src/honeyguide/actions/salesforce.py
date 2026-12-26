"""A connector to Salesforce, over its REST API.

The connector reads and writes sObject records for the action plane and for lookups. It
uses what the REST API offers for safe writes:

* **Conditional updates.** An update carries ``If-Unmodified-Since`` with the record's
  last modified date as it was when the change was previewed. Salesforce answers
  ``412 Precondition Failed`` when the record changed in the meantime, and the connector
  raises ``VersionConflictError``. HTTP dates have a resolution of one second, so a
  second edit in the same second as the read is not seen by the condition. The action
  plane reads the record back after every write for that reason.
* **Deletes.** Salesforce takes no conditions on a ``DELETE``, so the connector reads the
  record's last modified date just before it deletes and raises ``VersionConflictError``
  when the record changed since the preview. A change in the moment between that read and
  the delete is not seen. A deleted record goes to the org's recycle bin and reads as
  gone, which is how a delete whose response was lost is found to have been made.
* **Writes that happen once.** Salesforce has no idempotency keys of its own. Give the
  connector a custom text field that is unique and an external ID (``key_field``), and it
  stamps every write with the action's idempotency key. A create that is sent twice is
  then refused by the unique field and answered with the first record, and a write whose
  response was lost can be looked up.
* **The org's API allowance.** Every response carries ``Sforce-Limit-Info``. The
  connector keeps the latest figures per tenant in :attr:`SalesforceConnector.usage`,
  and with ``max_api_usage`` it stops sending before the allowance of the day is used up.
  One request every ``retry_after`` seconds still goes out then, to learn when the org
  has calls left again.

Each tenant has its own org. The access token and the instance URL come from a
credential source, per tenant, at the moment of each call. :class:`SalesforceClientCredentials`
asks the org for them with the OAuth 2.0 client credentials flow::

    tokens = SalesforceClientCredentials(SalesforceOrg.from_environment())
    salesforce = SalesforceConnector(tokens, objects=[LEAD, USER], key_field="Honeyguide_Key__c")
    plane = ActionPlane(db, registry=actions, connectors={"salesforce": salesforce})

Any other source works as well, if its credential holds the access token and has the
org's URL in ``attributes["instance_url"]``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from email.utils import format_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import SecretStr

from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import ConnectorCapabilities, FieldSpec, ObjectSpec, Record, WriteReceipt
from honeyguide.core.errors import (
    ConfigurationError,
    NotFoundError,
    PermanentError,
    RateLimitedError,
    TransientError,
    UncertainOutcomeError,
    VersionConflictError,
)
from honeyguide.core.provenance import TrustLevel
from honeyguide.core.scope import Scope

from .credentials import Credential, CredentialBroker, CredentialSource

__all__ = [
    "API_VERSION",
    "ApiUsage",
    "SalesforceClientCredentials",
    "SalesforceConnector",
    "SalesforceOrg",
    "soql_literal",
]

log = logging.getLogger("honeyguide.actions.salesforce")

API_VERSION = "v68.0"
"""The REST API version the connector asks for unless told otherwise."""

_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_RECORD_ID = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")
_USAGE = re.compile(r"api-usage=(\d+)/(\d+)")
_KEY_LENGTH = 255

# Error codes of the REST API that say "try again", as opposed to "this will never work".
_RETRYABLE = {"UNABLE_TO_LOCK_ROW", "SERVER_UNAVAILABLE", "REQUEST_RUNNING_TOO_LONG"}
_LIMITS = {"REQUEST_LIMIT_EXCEEDED"}  # arrives with status 403

# Field types of a describe result, mapped to the types of a FieldSpec.
_TYPES = {
    "boolean": "boolean",
    "int": "number",
    "double": "number",
    "currency": "number",
    "percent": "number",
    "long": "number",
    "date": "datetime",
    "datetime": "datetime",
    "id": "id",
    "reference": "id",
    "email": "email",
    "picklist": "enum",
    "textarea": "text",
}


class ApiUsage(tuple[int, int]):
    """How much of the org's daily API allowance is used: ``(used, limit)``."""

    __slots__ = ()

    @property
    def used(self) -> int:
        return self[0]

    @property
    def limit(self) -> int:
        return self[1]

    @property
    def share(self) -> float:
        return self[0] / self[1] if self[1] else 0.0


def soql_literal(value: Any) -> str:
    """A Python value as a SOQL literal. Text is quoted and escaped."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | float):
        return repr(value)
    text = str(value)
    for raw, escaped in (
        ("\\", "\\\\"),
        ("'", "\\'"),
        ('"', '\\"'),
        ("\n", "\\n"),
        ("\r", "\\r"),
        ("\t", "\\t"),
    ):
        text = text.replace(raw, escaped)
    return f"'{text}'"


def _identifier(name: str, what: str) -> str:
    if not _IDENTIFIER.match(name):
        raise PermanentError(f"{name!r} is not a valid Salesforce {what} name")
    return name


def _timestamp(value: Any) -> float | None:
    """Epoch seconds of a Salesforce datetime such as ``2026-12-18T15:30:00.000+0000``."""
    if not isinstance(value, str):
        return None
    for layout in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return dt.datetime.strptime(value, layout).timestamp()
        except ValueError:
            continue
    return None


def _http_date(version: str) -> str | None:
    stamp = _timestamp(version)
    if stamp is None:
        return None
    return format_datetime(dt.datetime.fromtimestamp(stamp, dt.UTC), usegmt=True)


def _errors(response: httpx.Response) -> list[dict[str, Any]]:
    """The error entries of a response: Salesforce sends a list of ``{message, errorCode, fields}``."""
    try:
        body = response.json()
    except ValueError:
        return []
    if isinstance(body, dict):
        body = body.get("errors") or [body]
    return [entry for entry in body if isinstance(entry, dict)] if isinstance(body, list) else []


def _describe_errors(response: httpx.Response) -> tuple[set[str], str]:
    entries = _errors(response)
    codes = {str(entry.get("errorCode") or entry.get("statusCode") or "") for entry in entries}
    messages = "; ".join(
        f"{entry.get('errorCode') or entry.get('statusCode')}: {entry.get('message')}" for entry in entries
    )
    return codes, messages or f"HTTP {response.status_code}"


class SalesforceConnector:
    """Reads and writes Salesforce records through the REST API.

    * ``credentials``: a credential broker, or a source to build one from. The credential
      named ``credential`` holds the access token as its secret and the org's
      ``instance_url`` in its attributes.
    * ``objects``: the schema of every object type the connector may touch. A type that
      is not listed cannot be read or written. :meth:`describe` builds a schema from the
      org.
    * ``key_field``: the API name of a custom text field that is unique and an external
      ID, on every object the connector writes, or a mapping from object type to field.
      With it, writes are stamped with their idempotency key. Without it the connector
      cannot tell whether a create whose response was lost has happened.
    * ``instance_url``: the org's URL, for a deployment with one org. Otherwise the
      credential's ``instance_url`` attribute is used.
    * ``max_api_usage``: a share between 0 and 1. Once the org has used that share of its
      daily API allowance the connector raises ``RateLimitedError`` instead of sending,
      which leaves the rest to people and to other integrations. Every ``retry_after``
      seconds one request goes through, since only an answer says how much is used now.
    """

    simulated = False

    def __init__(
        self,
        credentials: CredentialBroker | CredentialSource,
        *,
        objects: Iterable[ObjectSpec],
        name: str = "salesforce",
        credential: str = "salesforce",
        key_field: str | Mapping[str, str] | None = None,
        instance_url: str | None = None,
        api_version: str = API_VERSION,
        version_field: str = "LastModifiedDate",
        max_api_usage: float | None = None,
        retry_after: float = 60.0,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        if not re.fullmatch(r"v\d+\.\d", api_version):
            raise ConfigurationError(f"api_version must look like {API_VERSION!r}, got {api_version!r}")
        if max_api_usage is not None and not 0 < max_api_usage <= 1:
            raise ConfigurationError("max_api_usage must be a share above 0 and at most 1")
        self.name = name
        self.clock: Clock = clock or SystemClock()
        self._broker = (
            credentials
            if isinstance(credentials, CredentialBroker)
            else CredentialBroker(credentials, clock=self.clock)
        )
        self._credential = credential
        self._objects = {spec.name: spec for spec in objects}
        self._instance_url = instance_url.rstrip("/") if instance_url else None
        self._version = api_version
        self._version_field = _identifier(version_field, "field")
        self._max_usage = max_api_usage
        self._retry_after = retry_after
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        if isinstance(key_field, str):
            self._key_fields = dict.fromkeys(self._objects, key_field)
        else:
            self._key_fields = dict(key_field or {})
        for key_name in self._key_fields.values():
            _identifier(key_name, "field")
        keyed = bool(self._key_fields)
        self.capabilities = ConnectorCapabilities(
            conditional_writes=True,
            idempotency_keys=keyed,
            idempotency_lookup=keyed,
            version_kind="timestamp",
            version_resolution_seconds=1.0,
        )
        self.usage: dict[str, ApiUsage] = {}
        """The API allowance of each tenant's org, as its latest response reported it."""
        self._usage_asked: dict[str, float] = {}  # when each org was last asked how much is used

    async def aclose(self) -> None:
        """Close the HTTP connections the connector opened itself."""
        if self._owns_client:
            await self._client.aclose()

    # -- schema -----------------------------------------------------------------------------------

    def object_spec(self, object_type: str) -> ObjectSpec | None:
        return self._objects.get(object_type)

    def _spec(self, object_type: str) -> ObjectSpec:
        spec = self._objects.get(object_type)
        if spec is None:
            raise PermanentError(
                f"{self.name}: the object type {object_type!r} is not in this connector's schema"
            )
        _identifier(object_type, "object")
        return spec

    async def describe(
        self,
        scope: Scope,
        object_type: str,
        *,
        fields: Sequence[str] | None = None,
        external: Iterable[str] = (),
    ) -> ObjectSpec:
        """Build the schema of an object type from the org's own description of it.

        ``fields`` keeps only these fields. ``external`` names the fields whose content
        people outside the tenant can write, such as the description of a web-to-lead
        form. They are labelled as untrusted. Salesforce cannot tell you which fields
        those are, so name them.
        """
        _identifier(object_type, "object")
        response = await self._request(scope, "GET", f"/sobjects/{object_type}/describe")
        outside = set(external)
        wanted = set(fields) if fields is not None else None
        specs = []
        for entry in response.json().get("fields", []):
            name = str(entry.get("name"))
            if wanted is not None and name not in wanted:
                continue
            kind = _TYPES.get(str(entry.get("type")), "string")
            values = tuple(
                str(item.get("value"))
                for item in entry.get("picklistValues") or []
                if item.get("active", True)
            )
            references = entry.get("referenceTo") or []
            specs.append(
                FieldSpec(
                    name=name,
                    type=kind,
                    writable=bool(entry.get("updateable")),
                    trust=TrustLevel.EXTERNAL if name in outside else TrustLevel.TENANT_VERIFIED,
                    values=values if kind == "enum" else (),
                    references=str(references[0]) if kind == "id" and len(references) == 1 else None,
                    required=not entry.get("nillable", True) and not entry.get("defaultedOnCreate", False),
                    max_length=int(entry["length"]) if entry.get("length") else None,
                )
            )
        return ObjectSpec.of(object_type, *specs)

    def add_object(self, spec: ObjectSpec, *, key_field: str | None = None) -> None:
        """Add an object type to the schema, for example one built by :meth:`describe`."""
        self._objects[spec.name] = spec
        if key_field is not None:
            self._key_fields[spec.name] = _identifier(key_field, "field")

    # -- reading ----------------------------------------------------------------------------------

    def _columns(self, spec: ObjectSpec, fields: Sequence[str] | None) -> list[str]:
        names = list(fields) if fields is not None else list(spec.fields)
        for name in names:
            _identifier(name, "field")
            if spec.fields and name not in spec.fields:
                raise PermanentError(
                    f"{self.name}: {spec.name} has no field {name!r} in this connector's schema"
                )
        return names

    def _record(self, object_type: str, data: Mapping[str, Any], names: Sequence[str]) -> Record:
        version = data.get(self._version_field)
        return Record(
            object_type=object_type,
            id=str(data.get("Id")),
            fields={name: data.get(name) for name in names},
            version=str(version) if version is not None else "",
            updated_at=_timestamp(version),
        )

    async def read(
        self, scope: Scope, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        spec = self._spec(object_type)
        names = self._columns(spec, fields)
        columns = ",".join(dict.fromkeys(["Id", *names, self._version_field]))
        response = await self._request(
            scope, "GET", f"/sobjects/{object_type}/{self._id(record_id)}", params={"fields": columns}
        )
        return self._record(object_type, response.json(), names)

    async def query(
        self,
        scope: Scope,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        spec = self._spec(object_type)
        names = self._columns(spec, fields)
        for name in where:
            _identifier(name, "field")
            if spec.fields and name not in spec.fields and name != "Id":
                raise PermanentError(
                    f"{self.name}: {object_type} has no field {name!r} in this connector's schema"
                )
        columns = ", ".join(dict.fromkeys(["Id", *names, self._version_field]))
        soql = f"SELECT {columns} FROM {object_type}"  # noqa: S608 - names are checked, values are escaped
        if where:
            soql += " WHERE " + " AND ".join(
                f"{name} = {soql_literal(value)}" for name, value in where.items()
            )
        soql += f" ORDER BY Id LIMIT {max(1, min(int(limit), 2000))}"
        return [self._record(object_type, row, names) for row in await self._soql(scope, soql, limit)]

    async def _soql(self, scope: Scope, soql: str, limit: int) -> list[dict[str, Any]]:
        response = await self._request(scope, "GET", "/query", params={"q": soql})
        body = response.json()
        rows: list[dict[str, Any]] = list(body.get("records", []))
        while not body.get("done", True) and body.get("nextRecordsUrl") and len(rows) < limit:
            response = await self._request(scope, "GET", str(body["nextRecordsUrl"]), absolute=True)
            body = response.json()
            rows.extend(body.get("records", []))
        return rows[:limit]

    # -- writing ----------------------------------------------------------------------------------

    def _key(self, object_type: str, idempotency_key: str | None) -> tuple[str, str] | None:
        key_name = self._key_fields.get(object_type)
        if key_name is None or not idempotency_key:
            return None
        if len(idempotency_key) > _KEY_LENGTH:
            idempotency_key = "sha256:" + hashlib.sha256(idempotency_key.encode()).hexdigest()
        return key_name, idempotency_key

    async def update(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        self._spec(object_type)
        record_id = self._id(record_id)
        body = {_identifier(name, "field"): value for name, value in changes.items()}
        key = self._key(object_type, idempotency_key)
        if key is not None:
            body[key[0]] = key[1]
        headers = {}
        if expected_version:
            condition = _http_date(expected_version)
            if condition is None:
                raise PermanentError(
                    f"{self.name}: {expected_version!r} is not a version this connector issued"
                )
            headers["If-Unmodified-Since"] = condition
        try:
            await self._request(
                scope, "PATCH", f"/sobjects/{object_type}/{record_id}", json=body, headers=headers, write=True
            )
        except VersionConflictError as conflict:
            current = await self._stamp(scope, object_type, record_id, key)
            if key is not None and current.get(key[0]) == key[1]:
                # The record changed because this very write was applied before.
                return WriteReceipt(
                    object_type=object_type,
                    id=record_id,
                    version=str(current.get(self._version_field) or ""),
                    changed_fields=sorted(changes),
                    idempotent_replay=True,
                )
            conflict.expected = expected_version
            conflict.actual = str(current.get(self._version_field) or "") or None
            raise
        return WriteReceipt(
            object_type=object_type,
            id=record_id,
            version=await self._version_after(scope, object_type, record_id),
            changed_fields=sorted(changes),
        )

    async def _stamp(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        key: tuple[str, str] | None,
        *,
        after_write: bool = False,
    ) -> dict[str, Any]:
        """The version of a record, and its write key when the object has a key field."""
        columns = [self._version_field] + ([key[0]] if key is not None else [])
        response = await self._request(
            scope,
            "GET",
            f"/sobjects/{object_type}/{record_id}",
            params={"fields": ",".join(columns)},
            after_write=after_write,
        )
        data: dict[str, Any] = response.json()
        return data

    async def _version_after(self, scope: Scope, object_type: str, record_id: str) -> str:
        """The version a write that was just accepted gave the record, or ``""`` if the org does not say.

        Salesforce answers a write without the new version, so it takes a read. The write
        is made whatever becomes of that read. An error here would pass for a failed write:
        the plane would send it again, or report it as refused.
        """
        try:
            current = await self._stamp(scope, object_type, record_id, None, after_write=True)
            return str(current.get(self._version_field) or "")
        except Exception as exc:
            log.warning(
                "%s: %s/%s was written, but reading its new version failed: %s",
                self.name,
                object_type,
                record_id,
                exc,
            )
            return ""

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        self._spec(object_type)
        if record_id is not None:
            raise PermanentError(
                f"{self.name}: Salesforce assigns record ids itself, so a create cannot name one"
            )
        body = {_identifier(name, "field"): value for name, value in fields.items()}
        key = self._key(object_type, idempotency_key)
        if key is not None:
            body[key[0]] = key[1]
        try:
            response = await self._request(scope, "POST", f"/sobjects/{object_type}", json=body, write=True)
        except PermanentError as refused:
            if key is None or "DUPLICATE_VALUE" not in str(refused):
                raise
            # The unique key field refused a second record: this create was applied before.
            existing = await self._by_key(scope, object_type, key)
            if existing is None:
                raise
            return existing.model_copy(update={"changed_fields": sorted(fields), "idempotent_replay": True})
        new_id = str(response.json().get("id"))
        return WriteReceipt(
            object_type=object_type,
            id=new_id,
            version=await self._version_after(scope, object_type, new_id),
            changed_fields=sorted(fields),
            created=True,
        )

    async def delete(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Delete a record. Salesforce takes no conditions on a delete: with
        ``expected_version`` the connector compares the record's last modified date first."""
        self._spec(object_type)
        record_id = self._id(record_id)
        if expected_version:
            current = await self._stamp(scope, object_type, record_id, None)
            version = str(current.get(self._version_field) or "")
            if version != expected_version:
                raise VersionConflictError(
                    f"{self.name}: {object_type}/{record_id} changed since it was read",
                    expected=expected_version,
                    actual=version or None,
                )
        await self._request(scope, "DELETE", f"/sobjects/{object_type}/{record_id}", write=True)
        return WriteReceipt(object_type=object_type, id=record_id, version="")

    async def _by_key(self, scope: Scope, object_type: str, key: tuple[str, str]) -> WriteReceipt | None:
        soql = (
            f"SELECT Id, {self._version_field}, CreatedDate FROM {object_type} "  # noqa: S608
            f"WHERE {key[0]} = {soql_literal(key[1])} LIMIT 1"
        )
        rows = await self._soql(scope, soql, 1)
        if not rows:
            return None
        row = rows[0]
        version = str(row.get(self._version_field) or "")
        return WriteReceipt(
            object_type=object_type,
            id=str(row.get("Id")),
            version=version,
            created=bool(version) and version == str(row.get("CreatedDate") or ""),
            idempotent_replay=True,
        )

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        """The record whose latest write carried ``key``, among the objects that have a key field."""
        for object_type in self._key_fields:
            stamped = self._key(object_type, key)
            if stamped is None:
                continue
            found = await self._by_key(scope, object_type, stamped)
            if found is not None:
                return found
        return None

    # -- HTTP -------------------------------------------------------------------------------------

    @staticmethod
    def _id(record_id: str) -> str:
        if not _RECORD_ID.match(record_id):
            raise NotFoundError(f"{record_id!r} is not a Salesforce record id")
        return record_id

    async def _target(self, scope: Scope) -> tuple[Credential, str]:
        """The tenant's token and org URL.

        Nothing has been sent when this fails, so a missing credential is a permanent error
        and not an unknown outcome: a write that cannot get a token fails with the reason.
        """
        try:
            credential = await self._broker.get(self._credential, scope)
        except ConfigurationError as exc:
            raise PermanentError(f"{self.name}: {exc}") from exc
        instance = self._instance_url or credential.attributes.get("instance_url", "").rstrip("/")
        if not instance.startswith("https://"):
            raise PermanentError(
                f"{self.name}: no https instance_url for tenant {scope.tenant_id!r}: pass instance_url "
                "or put it into the credential's attributes"
            )
        return credential, instance

    async def _request(
        self,
        scope: Scope,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        write: bool = False,
        after_write: bool = False,
        absolute: bool = False,
    ) -> httpx.Response:
        """Send one request for the tenant of ``scope`` and turn a failure into the framework's errors.

        ``after_write`` marks the read that completes a write: it is sent even when that
        write used the last call the connector may make.
        """
        if not after_write:
            self._spare_allowance(scope.tenant_id)
        for attempt in (1, 2):
            credential, instance = await self._target(scope)
            url = instance + (path if absolute else f"/services/data/{self._version}{quote(path, safe='/')}")
            try:
                response = await self._client.request(
                    method,
                    url,
                    params=params,
                    json=json,
                    headers={
                        "Authorization": f"Bearer {credential.reveal()}",
                        "Accept": "application/json",
                        **(headers or {}),
                    },
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError) as exc:
                # No connection, so nothing was sent.
                raise TransientError(f"{self.name}: could not connect ({type(exc).__name__})") from exc
            except httpx.TransportError as exc:
                # The request may have reached Salesforce. For a write nobody knows what happened.
                if write:
                    raise UncertainOutcomeError(
                        f"{self.name}: no answer to the write ({type(exc).__name__})"
                    ) from exc
                raise TransientError(f"{self.name}: no answer ({type(exc).__name__})") from exc
            self._note_usage(scope, response)
            if response.status_code == 401 and attempt == 1:
                # The token expired or was revoked: ask the source for a fresh one, once.
                self._broker.invalidate(self._credential, tenant_id=scope.tenant_id)
                continue
            if response.status_code < 300:
                return response
            self._raise(response, write)
        raise PermanentError(f"{self.name}: the credential was refused twice")  # pragma: no cover

    def _spare_allowance(self, tenant_id: str) -> None:
        """Refuse to send while the org has used the share of its allowance the connector may use.

        The figure comes with an answer, and it goes down again as time passes. So every
        ``retry_after`` seconds one request is let through to ask.
        """
        usage = self.usage.get(tenant_id)
        if self._max_usage is None or usage is None or usage.share < self._max_usage:
            return
        now = self.clock.now()
        wait = self._usage_asked.setdefault(tenant_id, now) + self._retry_after - now
        if wait <= 0:
            self._usage_asked[tenant_id] = now  # the requests beside this one wait for its answer
            return
        raise RateLimitedError(
            f"{self.name}: the org has used {usage.used} of {usage.limit} API calls today, "
            f"and this connector stops at {self._max_usage:.0%}",
            retry_after=wait,
            resource=self.name,
        )

    def _note_usage(self, scope: Scope, response: httpx.Response) -> None:
        match = _USAGE.search(response.headers.get("Sforce-Limit-Info", ""))
        if match:
            self.usage[scope.tenant_id] = ApiUsage((int(match.group(1)), int(match.group(2))))
            self._usage_asked[scope.tenant_id] = self.clock.now()

    def _raise(self, response: httpx.Response, write: bool) -> None:
        status = response.status_code
        codes, text = _describe_errors(response)
        message = f"{self.name}: {text}"
        if status == 412:
            raise VersionConflictError(f"{self.name}: the record changed since it was read")
        if status == 404 or codes & {"NOT_FOUND", "ENTITY_IS_DELETED"}:
            raise NotFoundError(message)
        if codes & _LIMITS or status == 429:
            retry_after = response.headers.get("Retry-After", "")
            raise RateLimitedError(
                message,
                retry_after=float(retry_after) if retry_after.isdigit() else self._retry_after,
                resource=self.name,
            )
        if codes & _RETRYABLE or status == 503:
            raise TransientError(message)
        if status >= 500:
            # 500 and 502 do not say whether the request was carried out.
            if write:
                raise UncertainOutcomeError(message)
            raise TransientError(message)
        if status == 401:
            raise PermanentError(f"{self.name}: the credential was refused ({text})")
        raise PermanentError(message)


# -- access tokens -------------------------------------------------------------------------------

_LOGIN_HOSTS = {"login.salesforce.com", "test.salesforce.com"}


def _my_domain(value: str) -> str:
    """``https://<host>`` for a My Domain URL given with or without its scheme."""
    text = value.strip().rstrip("/")
    if text and "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.username:
        raise ConfigurationError(
            "the Salesforce domain is the org's My Domain URL, such as https://acme.my.salesforce.com "
            f"or https://acme--uat.sandbox.my.salesforce.com, not {value!r}"
        )
    return f"https://{parts.netloc}"


@dataclass(frozen=True)
class SalesforceOrg:
    """An org, and the app in it that hands out tokens through the client credentials flow.

    * ``domain``: the org's My Domain URL, with or without ``https://``. A sandbox has a
      URL such as ``acme--uat.sandbox.my.salesforce.com``.
    * ``client_id`` and ``client_secret``: the consumer key and secret of the connected
      app (or external client app) that has the client credentials flow turned on and a
      "Run As" user. Every call runs as that user, with that user's permissions.
    """

    domain: str
    client_id: str
    client_secret: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "domain", _my_domain(self.domain))
        if not self.client_id or not self.client_secret:
            raise ConfigurationError("a Salesforce org needs the client_id and client_secret of its app")

    @property
    def host(self) -> str:
        return self.domain.removeprefix("https://")

    @classmethod
    def from_environment(
        cls, prefix: str = "SALESFORCE_", environ: Mapping[str, str] | None = None
    ) -> SalesforceOrg:
        """The org named by ``SALESFORCE_DOMAIN``, ``SALESFORCE_CLIENT_ID`` and ``SALESFORCE_CLIENT_SECRET``."""
        env = os.environ if environ is None else environ
        names = [f"{prefix}{part}" for part in ("DOMAIN", "CLIENT_ID", "CLIENT_SECRET")]
        missing = [name for name in names if not env.get(name)]
        if missing:
            raise ConfigurationError(f"set {', '.join(missing)} to reach the Salesforce org")
        domain, client_id, client_secret = (env[name] for name in names)
        return cls(domain=domain, client_id=client_id, client_secret=client_secret)


class SalesforceClientCredentials:
    """Access tokens from Salesforce, through the OAuth 2.0 client credentials flow.

    A credential source for :class:`SalesforceConnector`. It answers for the credential
    named ``credential``, and only for the tenants it has an org for: give it one
    :class:`SalesforceOrg` for every tenant, or a mapping from tenant to org.

    It posts the app's key and secret to the org's token endpoint
    (``https://<My Domain>/services/oauth2/token``) and returns the access token, with the
    ``instance_url`` from the answer in its attributes. Salesforce does not say when a
    token expires, so it is kept until Salesforce refuses it, and the connector then asks
    for a new one. Give ``lifetime`` in seconds to ask for a new token sooner.

    A refusal by the token endpoint raises ``PermanentError`` with Salesforce's reason,
    a 429 ``RateLimitedError``, and no answer or a 5xx ``TransientError``. The secret is
    never part of an error.
    """

    def __init__(
        self,
        orgs: SalesforceOrg | Mapping[str, SalesforceOrg],
        *,
        credential: str = "salesforce",
        lifetime: float | None = None,
        retry_after: float = 60.0,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        if lifetime is not None and lifetime <= 0:
            raise ConfigurationError("lifetime must be a number of seconds above 0")
        self.credential = credential
        self._orgs = orgs if isinstance(orgs, SalesforceOrg) else dict(orgs)
        self._lifetime = lifetime
        self._retry_after = retry_after
        self._timeout = timeout
        self._client = client
        self.clock: Clock = clock or SystemClock()

    def org(self, tenant_id: str) -> SalesforceOrg | None:
        """The org of a tenant, if this source has one."""
        if isinstance(self._orgs, SalesforceOrg):
            return self._orgs
        return self._orgs.get(tenant_id)

    async def fetch(self, name: str, scope: Scope) -> Credential | None:
        org = self.org(scope.tenant_id) if name == self.credential else None
        if org is None:
            return None
        response = await self._post(org)
        body = _json_object(response)
        if response.status_code == 200:
            token, instance = body.get("access_token"), body.get("instance_url")
            if not isinstance(token, str) or not token or not isinstance(instance, str) or not instance:
                raise PermanentError(
                    f"Salesforce at {org.host} answered without an access token and instance_url"
                )
            expires = None if self._lifetime is None else self.clock.now() + self._lifetime
            return Credential(
                name=name,
                secret=SecretStr(token),
                expires_at=expires,
                attributes={"instance_url": instance.rstrip("/")},
            )
        status = response.status_code
        reason = ": ".join(str(body[key]) for key in ("error", "error_description") if body.get(key))
        answer = f"({status} {reason})" if reason else f"({status})"
        if status == 429:
            retry_after = response.headers.get("Retry-After", "")
            raise RateLimitedError(
                f"Salesforce at {org.host} asks for fewer token requests {answer}",
                retry_after=float(retry_after) if retry_after.isdigit() else self._retry_after,
                resource=f"salesforce-token:{org.host}",
            )
        if status >= 500:
            raise TransientError(f"Salesforce at {org.host} could not hand out a token {answer}")
        message = f"Salesforce at {org.host} refused the client credentials {answer}"
        if org.host in _LOGIN_HOSTS:
            message += ". Use the org's My Domain URL, such as https://acme.my.salesforce.com"
        raise PermanentError(message)

    async def _post(self, org: SalesforceOrg) -> httpx.Response:
        form = {
            "grant_type": "client_credentials",
            "client_id": org.client_id,
            "client_secret": org.client_secret,
        }
        url = f"{org.domain}/services/oauth2/token"
        headers = {"Accept": "application/json"}
        try:
            if self._client is not None:
                return await self._client.post(url, data=form, headers=headers)
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.post(url, data=form, headers=headers)
        except httpx.TransportError as exc:
            raise TransientError(f"Salesforce at {org.host} gave no token ({type(exc).__name__})") from exc


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
