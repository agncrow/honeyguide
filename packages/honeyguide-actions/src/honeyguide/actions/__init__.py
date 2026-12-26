"""Governed write-back: the only path from an agent's decision to a live system.

An agent proposes a typed action. The :class:`ActionPlane` validates it, previews the
exact field-level diff, asks policy, obtains a person's approval of that diff when policy
requires one, reserves an idempotent ledger entry, sends a conditional write, reads it
back and reconciles anything whose outcome is unknown.

:class:`SafeActions` puts the same checks in front of code that does not run on
Honeyguide: a plain function, or a tool of LangGraph and LangChain agents.
"""

from .approvals import (
    ApprovalError,
    ApprovalListener,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
    ApprovalVote,
    Delegation,
)
from .chain import ChainHead, ChainProblem, ChainReport, LedgerChain
from .credentials import (
    CallableCredentials,
    Credential,
    CredentialBroker,
    CredentialSource,
    EnvCredentials,
    StaticCredentials,
)
from .ledger import ActionEvent, ActionPruneReport, ActionRecord, ActionState, Ledger, proposal_fingerprint
from .plane import ActionPlane, BlastRadius, PlaneSettings, RunSignaller
from .policy import (
    CedarPolicy,
    CompositePolicy,
    OpaPolicy,
    PolicyEngine,
    PolicyInput,
    Rule,
    RulePolicy,
    default_policy,
)
from .registry import ActionRegistry, ActionSpec, Check, Invariant, Write
from .safe import SafeActions, SafeFunction
from .salesforce import SalesforceClientCredentials, SalesforceConnector, SalesforceOrg
from .schema import ACTION_MIGRATIONS
from .simcrm import DEFAULT_OBJECTS, SIMCRM_MIGRATIONS, Fault, FaultKind, SimulatedCrm, SimWrite

__version__ = "0.4.0"

__all__ = [
    "ACTION_MIGRATIONS",
    "DEFAULT_OBJECTS",
    "SIMCRM_MIGRATIONS",
    "ActionEvent",
    "ActionPlane",
    "ActionPruneReport",
    "ActionRecord",
    "ActionRegistry",
    "ActionSpec",
    "ActionState",
    "ApprovalError",
    "ApprovalListener",
    "ApprovalRequest",
    "ApprovalStatus",
    "ApprovalStore",
    "ApprovalVote",
    "BlastRadius",
    "CallableCredentials",
    "CedarPolicy",
    "ChainHead",
    "ChainProblem",
    "ChainReport",
    "Check",
    "CompositePolicy",
    "Credential",
    "CredentialBroker",
    "CredentialSource",
    "Delegation",
    "EnvCredentials",
    "Fault",
    "FaultKind",
    "Invariant",
    "Ledger",
    "LedgerChain",
    "OpaPolicy",
    "PlaneSettings",
    "PolicyEngine",
    "PolicyInput",
    "Rule",
    "RulePolicy",
    "RunSignaller",
    "SafeActions",
    "SafeFunction",
    "SalesforceClientCredentials",
    "SalesforceConnector",
    "SalesforceOrg",
    "SimWrite",
    "SimulatedCrm",
    "StaticCredentials",
    "Write",
    "default_policy",
    "proposal_fingerprint",
]
