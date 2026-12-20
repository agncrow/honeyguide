"""Send the trace of every run that ends to an OpenTelemetry collector.

::

    exporter = OtlpExporter("http://collector:4318/v1/traces")
    app = api_app(runtime, api_keys=[...], targets=[exporter])

Or set the standard variables, and ``honeyguide serve`` and ``honeyguide worker`` send
traces by themselves::

    export OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318
    export OTEL_EXPORTER_OTLP_HEADERS="x-api-key=..."   # when the collector wants one
    export OTEL_SERVICE_NAME=lead-router                # "honeyguide" when not set
    export OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=production

Each run that ends (completed, failed, stopped, escalated or cancelled) is sent once, as
the spans of :meth:`Trace.spans <honeyguide.core.trace.Trace.spans>`: the run, its node
visits and its calls, following the OpenTelemetry conventions for generative AI. Spans
carry names, times, models, token counts and costs. They carry no inputs, outputs or
prompts, so what people typed and what models answered stays in the database.

The exporter is a target of the :class:`~honeyguide.server.WebhookDispatcher`: a collector
that is down gets the traces when it is back, retried as webhooks are, and a collector that
refuses a trace (any answer but 408, 429, 502, 503 or 504) is not asked again. Honeyguide
speaks OTLP over HTTP with JSON (``http/json``), which collectors take on their HTTP port,
4318 by default.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.journal import JournalEvent
from honeyguide.core.trace import Trace
from honeyguide.runtime.store import RunStore

from .webhooks import Delivery, DeliveryRefused

__all__ = ["OtlpExporter"]

log = logging.getLogger("honeyguide.server.otlp")

_RETRYABLE = frozenset({408, 429, 502, 503, 504})
_PAGE = 1000


@dataclass(frozen=True)
class OtlpExporter:
    """Send the trace of each run that ends to ``endpoint``, an OTLP/HTTP traces URL.

    * ``endpoint``: the full URL, such as ``http://collector:4318/v1/traces``.
    * ``headers``: sent with every request, such as an API key.
    * ``service_name``: the ``service.name`` of the spans.
    * ``resource``: more attributes of the resource that sends the spans, such as
      ``{"deployment.environment.name": "production"}``.
    * ``tenants``: only runs of these tenants; every tenant when empty.
    * ``compression``: ``"gzip"`` to compress the requests.
    * ``max_spans``: a run with more spans is sent in several requests.

    :meth:`from_environment` builds one from the standard OpenTelemetry variables.
    """

    endpoint: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    service_name: str = "honeyguide"
    resource: Mapping[str, str] = field(default_factory=dict)
    tenants: Collection[str] = ()
    compression: Literal["none", "gzip"] = "none"
    name: str | None = None
    timeout: float = 10.0
    max_spans: int = 1000

    def __post_init__(self) -> None:
        parts = urlsplit(self.endpoint)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ConfigurationError(f"an OTLP endpoint must be an http or https URL, not {self.endpoint!r}")
        if self.compression not in ("none", "gzip"):
            raise ConfigurationError(f"OTLP compression must be 'none' or 'gzip', not {self.compression!r}")
        if self.max_spans < 1:
            raise ConfigurationError("max_spans must be at least 1")
        object.__setattr__(self, "headers", dict(self.headers))
        object.__setattr__(self, "resource", dict(self.resource))
        object.__setattr__(self, "tenants", frozenset(self.tenants))

    @property
    def id(self) -> str:
        return self.name or "otlp:" + hashlib.sha256(self.endpoint.encode()).hexdigest()[:24]

    def wants(self, event_type: str, tenant_id: str) -> bool:
        return event_type.startswith("run.") and (not self.tenants or tenant_id in self.tenants)

    async def deliver(self, delivery: Delivery) -> tuple[int | None, str | None]:
        """Send the run's spans. A collector's refusal raises :class:`DeliveryRefused`."""
        run_id = str(delivery.body.get("data", {}).get("run_id", ""))
        store = RunStore(delivery.db, delivery.clock)
        try:
            stored = await store.get_run(run_id)
        except NotFoundError:
            return 200, None  # pruned since it ended: nothing is left to send
        events: list[JournalEvent] = []
        while True:
            page = await store.load_events(run_id, after_seq=events[-1].seq if events else 0, limit=_PAGE)
            events.extend(page)
            if len(page) < _PAGE:
                break
        payload = Trace(run=stored.record, events=events).to_otlp(service_name=self.service_name)
        payload["resourceSpans"][0]["resource"]["attributes"].extend(
            {"key": key, "value": {"stringValue": value}}
            for key, value in self.resource.items()
            if key != "service.name"
        )
        status: int | None = None
        for request in self._split(payload):
            body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
            headers = {"content-type": "application/json", **self.headers}
            if self.compression == "gzip":
                body = gzip.compress(body)
                headers["content-encoding"] = "gzip"
            response = await delivery.client.post(
                self.endpoint, content=body, headers=headers, timeout=self.timeout
            )
            status = response.status_code
            if status in _RETRYABLE:
                return status, f"the collector answered {status}"
            if not 200 <= status < 300:
                raise DeliveryRefused(
                    f"the collector refused the trace with {status}: {response.text[:200]}", status
                )
            self._note_partial(response, run_id)
        return status, None

    def _split(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """The request, or several when the run has more than ``max_spans`` spans."""
        (resource,) = payload["resourceSpans"]
        (scope,) = resource["scopeSpans"]
        spans = scope["spans"]
        return [
            {
                "resourceSpans": [
                    {
                        "resource": resource["resource"],
                        "scopeSpans": [
                            {"scope": scope["scope"], "spans": spans[start : start + self.max_spans]}
                        ],
                    }
                ]
            }
            for start in range(0, max(len(spans), 1), self.max_spans)
        ]

    @staticmethod
    def _note_partial(response: Any, run_id: str) -> None:
        """A collector that took only part of a trace says so; asking again would not help."""
        try:
            answer = response.json()
        except ValueError:
            return
        partial = answer.get("partialSuccess") if isinstance(answer, dict) else None
        if isinstance(partial, dict) and (partial.get("rejectedSpans") or partial.get("errorMessage")):
            log.warning(
                "the collector rejected %s spans of run %s: %s",
                partial.get("rejectedSpans", 0),
                run_id,
                partial.get("errorMessage", ""),
            )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> OtlpExporter | None:
        """An exporter configured by the standard OpenTelemetry variables, or ``None``.

        ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` is used as it is;
        ``OTEL_EXPORTER_OTLP_ENDPOINT`` gets ``/v1/traces`` added. Headers come from
        ``OTEL_EXPORTER_OTLP_TRACES_HEADERS`` or ``OTEL_EXPORTER_OTLP_HEADERS``
        (``key=value,key=value``), compression from the ``..._COMPRESSION`` variables, the
        service name from ``OTEL_SERVICE_NAME`` or the ``service.name`` of
        ``OTEL_RESOURCE_ATTRIBUTES``, the other resource attributes from that variable.
        ``OTEL_SDK_DISABLED=true`` turns it off.
        """
        env = os.environ if environ is None else environ

        def setting(name: str) -> str:
            return (
                env.get(f"OTEL_EXPORTER_OTLP_TRACES_{name}") or env.get(f"OTEL_EXPORTER_OTLP_{name}") or ""
            ).strip()

        if env.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
            return None
        traces = (env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or "").strip()
        base = (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
        if traces:
            endpoint = traces if urlsplit(traces).path else traces + "/"
        elif base:
            endpoint = base.rstrip("/") + "/v1/traces"
        else:
            return None
        if setting("PROTOCOL") == "grpc":
            raise ConfigurationError(
                "Honeyguide sends traces over OTLP/HTTP with JSON, not gRPC: point the endpoint at the "
                "collector's HTTP port (4318 by default) and set OTEL_EXPORTER_OTLP_PROTOCOL=http/json"
            )
        compression = setting("COMPRESSION").lower() or "none"
        if compression not in ("none", "gzip"):
            raise ConfigurationError(f"OTLP compression must be 'none' or 'gzip', not {compression!r}")
        resource = _pairs(env.get("OTEL_RESOURCE_ATTRIBUTES") or "", what="resource attribute")
        return cls(
            endpoint,
            headers={key.lower(): value for key, value in _pairs(setting("HEADERS"), what="header").items()},
            service_name=(env.get("OTEL_SERVICE_NAME") or "").strip()
            or resource.pop("service.name", "")
            or "honeyguide",
            resource=resource,
            compression="gzip" if compression == "gzip" else "none",
        )


def _pairs(text: str, *, what: str) -> dict[str, str]:
    """``key=value,key=value``, with values percent-encoded where they need to be."""
    pairs: dict[str, str] = {}
    for item in text.split(","):
        if not item.strip():
            continue
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ConfigurationError(f"an OTLP {what} must be key=value, not {item.strip()!r}")
        pairs[key.strip()] = unquote(value.strip())
    return pairs
