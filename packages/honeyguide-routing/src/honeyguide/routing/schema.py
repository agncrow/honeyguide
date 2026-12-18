"""Database schema for routing: the spend ledger that budgets are checked against."""

from __future__ import annotations

from honeyguide.core.db import Migration, MigrationSet

__all__ = ["ROUTING_MIGRATIONS"]

ROUTING_MIGRATIONS = MigrationSet(
    package="routing",
    migrations=(
        Migration(
            version=1,
            name="spend",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_routing_spend (
                    tenant_id TEXT NOT NULL,
                    workflow TEXT NOT NULL,
                    model TEXT NOT NULL,
                    bucket DOUBLE PRECISION NOT NULL,
                    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                    tokens BIGINT NOT NULL DEFAULT 0,
                    calls BIGINT NOT NULL DEFAULT 0,
                    PRIMARY KEY (tenant_id, workflow, model, bucket)
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_routing_spend_window ON hg_routing_spend (tenant_id, bucket)",
            ),
        ),
    ),
)
"""Migrations for the routing tables. Apply them with :func:`honeyguide.core.db.migrate`."""
