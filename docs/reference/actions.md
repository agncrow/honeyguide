# honeyguide.actions

Safe actions: the action plane, the registry of actions, policy engines,
approvals, the ledger, the simulated CRM and the test helpers. The
[safe actions guide](../guides/write-back.md) explains how the parts work together.

```python
from honeyguide.actions import ActionPlane, ActionRegistry, Check, PlaneSettings, SafeActions, SimulatedCrm, Write
```

The types that cross package boundaries, such as `ActionResult`, `ActionDiff`, the
`Connector` protocol and the errors a connector raises, are part of
[honeyguide.core](core.md#actions).

## The action plane

::: honeyguide.actions.plane.ActionPlane

::: honeyguide.actions.plane.PlaneSettings

::: honeyguide.actions.plane.BlastRadius

::: honeyguide.actions.plane.RunSignaller

## Declaring actions

::: honeyguide.actions.registry.ActionRegistry

::: honeyguide.actions.registry.ActionSpec
    options:
      members:
        - invariant

::: honeyguide.actions.registry.Write

::: honeyguide.actions.registry.MAX_WRITES

::: honeyguide.actions.registry.Check

## Safe tools for any agent

`SafeActions` puts plain functions and LangChain tools behind the action plane, for an
agent that does not run on Honeyguide.
[Use with LangGraph and LangChain](../guides/langgraph.md) shows how.

::: honeyguide.actions.safe.SafeActions

::: honeyguide.actions.safe.SafeFunction

::: honeyguide.actions.safe.describe

::: honeyguide.actions.langchain.GovernedTool

::: honeyguide.actions.langchain.govern

## Policy

::: honeyguide.actions.policy.default_policy

::: honeyguide.actions.policy.RulePolicy

::: honeyguide.actions.policy.OpaPolicy
    options:
      members: false

::: honeyguide.actions.policy.CedarPolicy
    options:
      members: false

::: honeyguide.actions.policy.CompositePolicy
    options:
      members: false

::: honeyguide.actions.policy.PolicyInput

::: honeyguide.actions.policy.PolicyEngine

## Approvals

::: honeyguide.actions.approvals.ApprovalStore
    options:
      members:
        - inbox
        - approve
        - reject
        - decide
        - decide_batch
        - delegate
        - revoke_delegation
        - delegations
        - list_requests
        - get
        - find
        - for_action
        - subscribe
        - sweep

::: honeyguide.actions.approvals.ApprovalRequest

::: honeyguide.actions.approvals.ApprovalVote

::: honeyguide.actions.approvals.ApprovalStatus

::: honeyguide.actions.approvals.Delegation

::: honeyguide.actions.approvals.ApprovalError

## The ledger

::: honeyguide.actions.ledger.ActionRecord

::: honeyguide.actions.ledger.ActionState

::: honeyguide.actions.ledger.ActionEvent

::: honeyguide.actions.ledger.Ledger
    options:
      members:
        - verify
        - heads

::: honeyguide.actions.chain.LedgerChain

::: honeyguide.actions.chain.ChainReport

::: honeyguide.actions.chain.ChainProblem

::: honeyguide.actions.chain.ChainHead

## The simulated CRM

::: honeyguide.actions.simcrm.SimulatedCrm
    options:
      members:
        - seed
        - seed_many
        - get
        - human_edit
        - writes
        - write_count
        - inject
        - clear_faults
        - faults

::: honeyguide.actions.simcrm.SimWrite

::: honeyguide.actions.simcrm.Fault

## Credentials

::: honeyguide.actions.credentials.CredentialBroker

::: honeyguide.actions.credentials.Credential

::: honeyguide.actions.credentials.CredentialSource

::: honeyguide.actions.credentials.StaticCredentials
    options:
      members: false

::: honeyguide.actions.credentials.EnvCredentials
    options:
      members: false

::: honeyguide.actions.credentials.CallableCredentials
    options:
      members: false

## Test helpers

`honeyguide.actions.testing` is a pytest plugin. Enable it together with the core plugin:

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.actions.testing"]
```

It provides the fixture `crm`: a migrated, empty `SimulatedCrm` named `crm` on the test
database, running on the fake clock.

::: honeyguide.actions.testing.approver
