"""The journal: one ordered record of everything a run did.

Every step, tool call, model call, policy decision and write is recorded once, in order,
in one store. Durability, audit, tracing, replay and evaluation are all views of it.
"""

from __future__ import annotations

import enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .budget import Budget, BudgetUsage
from .scope import Principal, Scope

__all__ = ["HOLD_TAG", "CallKind", "EventType", "JournalEvent", "RunRecord", "RunStatus"]

HOLD_TAG = "legal_hold"
"""The run tag that keeps a run, and the writes it made, from being pruned however old they are.

Its value can say why, such as a case number.
"""


class RunStatus(enum.StrEnum):
    QUEUED = "queued"
    """Ready to run as soon as a worker claims it (and ``wake_at`` has passed)."""
    RUNNING = "running"
    """Leased by a worker."""
    WAITING = "waiting"
    """Parked on a timer or a signal. No worker is held."""
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    """Ended on purpose before the goal was reached (for example a budget limit)."""
    ESCALATED = "escalated"
    """Handed to a person or another system."""
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.STOPPED,
            RunStatus.ESCALATED,
            RunStatus.CANCELLED,
        )


class EventType(enum.StrEnum):
    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    RUN_PARKED = "run.parked"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_STOPPED = "run.stopped"
    RUN_ESCALATED = "run.escalated"
    RUN_CANCELLED = "run.cancelled"
    RUN_MIGRATED = "run.migrated"
    RUN_RETRIED = "run.retried"
    PIN_SET = "pin.set"
    SUPERSTEP_STARTED = "superstep.started"
    SUPERSTEP_COMMITTED = "superstep.committed"
    NODE_STARTED = "node.started"
    NODE_COMPLETED = "node.completed"
    NODE_FAILED = "node.failed"
    CALL_STARTED = "call.started"
    CALL_RETRY = "call.retry"
    CALL_COMPLETED = "call.completed"
    CALL_FAILED = "call.failed"
    ACTION_STAGE = "action.stage"
    TAINT_RELEASED = "taint.released"
    CUSTOM = "custom"


class CallKind(enum.StrEnum):
    """What kind of effect a journaled call was."""

    STEP = "step"
    MODEL = "model"
    TOOL = "tool"
    ACTION = "action"
    LOOKUP = "lookup"
    QUERY = "query"
    RETRIEVE = "retrieve"
    REMEMBER = "remember"
    TIMER = "timer"
    SIGNAL = "signal"
    TIME = "time"
    SUBGRAPH = "subgraph"


class JournalEvent(BaseModel):
    """One entry in a run's journal."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    seq: int
    ts: float
    type: str
    visit: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class RunRecord(BaseModel):
    """The header of a run: who it is for, what it runs, and where it stands."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    tenant_id: str
    principal: Principal
    account_id: str | None = None
    workflow: str
    workflow_version: str
    status: RunStatus
    mode: str = "live"
    input: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    """The state as of the last committed superstep."""
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    pins: dict[str, Any] = Field(default_factory=dict)
    """Versions this run is pinned to: prompts, models and configuration."""
    budget: Budget | None = None
    usage: BudgetUsage = Field(default_factory=BudgetUsage)
    tags: dict[str, str] = Field(default_factory=dict)
    parent_run_id: str | None = None
    idempotency_key: str | None = None
    superstep: int = 0
    attempts: int = 0
    wake_at: float | None = None
    waiting_on: list[str] = Field(default_factory=list)
    created_at: float = 0.0
    started_at: float | None = None
    ended_at: float | None = None
    updated_at: float = 0.0

    @property
    def scope(self) -> Scope:
        return Scope(tenant_id=self.tenant_id, principal=self.principal, account_id=self.account_id)
