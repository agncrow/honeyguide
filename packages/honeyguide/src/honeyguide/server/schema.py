"""Database schema for the HTTP service: webhook deliveries, where the scans stand, Slack messages."""

from __future__ import annotations

from honeyguide.core.db import Migration, MigrationSet

__all__ = ["SERVER_MIGRATIONS"]

SERVER_MIGRATIONS = MigrationSet(
    package="server",
    migrations=(
        Migration(
            version=1,
            name="webhooks",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_webhook_deliveries (
                    webhook_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload {JSON} NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at DOUBLE PRECISION NOT NULL,
                    claimed_until DOUBLE PRECISION,
                    last_status INTEGER,
                    last_error TEXT,
                    created_at DOUBLE PRECISION NOT NULL,
                    delivered_at DOUBLE PRECISION,
                    PRIMARY KEY (webhook_id, event_id)
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_webhook_deliveries_due ON hg_webhook_deliveries (status, next_attempt_at)",
                """
                CREATE TABLE IF NOT EXISTS hg_webhook_cursors (
                    source TEXT PRIMARY KEY,
                    position DOUBLE PRECISION NOT NULL,
                    floor DOUBLE PRECISION NOT NULL
                )
                """,
            ),
        ),
        Migration(
            version=2,
            name="slack_messages",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_slack_messages (
                    approval_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    posted_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (approval_id, channel)
                )
                """,
            ),
        ),
    ),
)
"""Migrations for the webhook tables. ``honeyguide db migrate`` applies them, and so does
:meth:`WebhookDispatcher.migrate <honeyguide.server.WebhookDispatcher.migrate>`."""
