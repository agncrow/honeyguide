"""Honeyguide over HTTP: runs, run events and approvals, and webhooks to other systems.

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
from .schema import SERVER_MIGRATIONS
from .webhooks import EVENT_TYPES, Webhook, WebhookDispatcher, WebhookTick, sign_payload, verify_signature

__all__ = [
    "EVENT_TYPES",
    "SERVER_MIGRATIONS",
    "ApiApp",
    "ApiKey",
    "Webhook",
    "WebhookDispatcher",
    "WebhookTick",
    "api_app",
    "sign_payload",
    "verify_signature",
]
