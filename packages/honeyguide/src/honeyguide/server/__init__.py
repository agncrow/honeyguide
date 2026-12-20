"""Honeyguide over HTTP: runs, run events and approvals, webhooks, approvals in Slack, traces.

::

    from honeyguide.server import ApiKey, Webhook, api_app

    app = api_app(
        runtime,
        api_keys=[ApiKey(key, tenant="acme")],
        webhooks=[Webhook("https://ops.example.com/hooks", secret=secret)],
    )

``app`` is an ASGI application. ``honeyguide serve --app module:function`` runs it with
uvicorn, which ``pip install "honeyguide[server]"`` installs.
"""

from __future__ import annotations

from .app import ApiApp, ApiKey, api_app
from .otlp import OtlpExporter
from .schema import SERVER_MIGRATIONS
from .slack import SlackApprovals, slack_signature
from .webhooks import (
    EVENT_TYPES,
    Delivery,
    DeliveryPruneReport,
    DeliveryRefused,
    Target,
    Webhook,
    WebhookDispatcher,
    WebhookTick,
    sign_payload,
    verify_signature,
)

__all__ = [
    "EVENT_TYPES",
    "SERVER_MIGRATIONS",
    "ApiApp",
    "ApiKey",
    "Delivery",
    "DeliveryPruneReport",
    "DeliveryRefused",
    "OtlpExporter",
    "SlackApprovals",
    "Target",
    "Webhook",
    "WebhookDispatcher",
    "WebhookTick",
    "api_app",
    "sign_payload",
    "slack_signature",
    "verify_signature",
]
