"""Honeyguide core: typed contracts, the graph SDK, provenance labels, the trace format and storage.

Everything an application imports to *define* agents and workflows lives here. The
packages that *run* them build on these contracts:

* ``honeyguide.runtime``: durable execution on the journal
* ``honeyguide.actions``: governed write-back
* ``honeyguide.context``: memory and retrieval
* ``honeyguide.routing``: model routing
* ``honeyguide.evals``: evaluation, replay and the CI gate
"""

from __future__ import annotations

from .actions import (
    ACTION_SCHEMA_VERSION,
    ActionDescription,
    ActionDiff,
    ActionGateway,
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
    FieldChange,
    PolicyDecision,
    PolicyEffect,
    RiskClass,
)
from .agent import DATA_POLICY, Agent, AgentResult, AnswerCheck, HandoffTarget, Prompt
from .breaker import BreakerConfig, BreakerRegistry, BreakerState, CircuitBreaker, TokenBucket
from .budget import Budget, BudgetUsage
from .canonical import canonical_json, content_hash, from_json, to_json, to_jsonable
from .clock import Clock, FakeClock, SystemClock
from .connectors import (
    CallConnector,
    Connector,
    ConnectorCapabilities,
    DeleteConnector,
    FieldSpec,
    ObjectSpec,
    Record,
    WriteReceipt,
)
from .context import Context, RunMode
from .controls import CORE_MIGRATIONS, ControlRecord, ControlStore, control_keys
from .crashpoints import crashpoint
from .errors import (
    BudgetExceededError,
    CallFailedError,
    CircuitOpenError,
    ConcurrentUpdateError,
    ConfigurationError,
    GraphError,
    HoneyguideError,
    KillSwitchEngagedError,
    LeaseLostError,
    NonDeterminismError,
    NotFoundError,
    PermanentError,
    RateLimitedError,
    ReplayDivergenceError,
    RunCancelledError,
    TenantIsolationError,
    TransientError,
    UncertainOutcomeError,
    ValidationFailedError,
    VersionConflictError,
    VersionUnavailableError,
)
from .graph import END, START, Command, CompiledGraph, Escalate, Graph, Send, Stop
from .handoff import Handoff, HandoffEnvelope
from .hooks import ModelCall, ModelHook, RedactPII
from .ids import new_id, stable_id
from .journal import CallKind, EventType, JournalEvent, RunRecord, RunStatus
from .jsonschema import extract_json, schema_errors
from .llm import (
    CallContext,
    DataBlock,
    EmbeddingRequest,
    EmbeddingResponse,
    Message,
    ModelDelta,
    ModelGateway,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    RouteAttempt,
    RouteInfo,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from .memory import (
    ContextBundle,
    ContextItem,
    ContextProvider,
    ContextQuery,
    LookupSpec,
    MemoryLayer,
    MemoryWrite,
    MemoryWriteResult,
)
from .patterns import add_parallel, sequential, supervisor
from .plain import SyncContext
from .provenance import Label, Labeled, Provenance, TrustLevel
from .quality import DbQualityStore, InMemoryQualityStore, QualityScore, QualityStore
from .redaction import Redactor
from .refs import ContextRef
from .scope import DEFAULT_TENANT, Principal, Scope
from .state import Reducer, add, append, keep_last, merge_dict, union
from .step import RetryPolicy, StepFunction, step
from .tools import Tool, tool
from .trace import TRACE_SCHEMA_VERSION, CallView, Divergence, Span, Trace, VisitView

__version__ = "0.3.0"

__all__ = [
    "ACTION_SCHEMA_VERSION",
    "CORE_MIGRATIONS",
    "DATA_POLICY",
    "DEFAULT_TENANT",
    "END",
    "START",
    "TRACE_SCHEMA_VERSION",
    "ActionDescription",
    "ActionDiff",
    "ActionGateway",
    "ActionOrigin",
    "ActionProposal",
    "ActionResult",
    "ActionStatus",
    "Agent",
    "AgentResult",
    "AnswerCheck",
    "BreakerConfig",
    "BreakerRegistry",
    "BreakerState",
    "Budget",
    "BudgetExceededError",
    "BudgetUsage",
    "CallConnector",
    "CallContext",
    "CallFailedError",
    "CallKind",
    "CallView",
    "CircuitBreaker",
    "CircuitOpenError",
    "Clock",
    "Command",
    "CompiledGraph",
    "ConcurrentUpdateError",
    "ConfigurationError",
    "Connector",
    "ConnectorCapabilities",
    "Context",
    "ContextBundle",
    "ContextItem",
    "ContextProvider",
    "ContextQuery",
    "ContextRef",
    "ControlRecord",
    "ControlStore",
    "DataBlock",
    "DbQualityStore",
    "DeleteConnector",
    "Divergence",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "Escalate",
    "EventType",
    "FakeClock",
    "FieldChange",
    "FieldSpec",
    "Graph",
    "GraphError",
    "Handoff",
    "HandoffEnvelope",
    "HandoffTarget",
    "HoneyguideError",
    "InMemoryQualityStore",
    "JournalEvent",
    "KillSwitchEngagedError",
    "Label",
    "Labeled",
    "LeaseLostError",
    "LookupSpec",
    "MemoryLayer",
    "MemoryWrite",
    "MemoryWriteResult",
    "Message",
    "ModelCall",
    "ModelDelta",
    "ModelGateway",
    "ModelHook",
    "ModelRequest",
    "ModelRequirements",
    "ModelResponse",
    "NonDeterminismError",
    "NotFoundError",
    "ObjectSpec",
    "PermanentError",
    "PolicyDecision",
    "PolicyEffect",
    "Principal",
    "Prompt",
    "Provenance",
    "QualityScore",
    "QualityStore",
    "RateLimitedError",
    "Record",
    "RedactPII",
    "Redactor",
    "Reducer",
    "ReplayDivergenceError",
    "RetryPolicy",
    "RiskClass",
    "RouteAttempt",
    "RouteInfo",
    "RunCancelledError",
    "RunMode",
    "RunRecord",
    "RunStatus",
    "Scope",
    "Send",
    "Span",
    "StepFunction",
    "Stop",
    "SyncContext",
    "SystemClock",
    "TenantIsolationError",
    "TokenBucket",
    "TokenUsage",
    "Tool",
    "ToolCall",
    "ToolSpec",
    "Trace",
    "TransientError",
    "TrustLevel",
    "UncertainOutcomeError",
    "ValidationFailedError",
    "VersionConflictError",
    "VersionUnavailableError",
    "VisitView",
    "WriteReceipt",
    "add",
    "add_parallel",
    "append",
    "canonical_json",
    "content_hash",
    "control_keys",
    "crashpoint",
    "extract_json",
    "from_json",
    "keep_last",
    "merge_dict",
    "new_id",
    "schema_errors",
    "sequential",
    "stable_id",
    "step",
    "supervisor",
    "to_json",
    "to_jsonable",
    "tool",
    "union",
]
