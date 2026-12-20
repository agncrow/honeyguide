"""Honeyguide routing: one model interface over many providers.

The :class:`Router` is a :class:`~honeyguide.core.llm.ModelGateway`. It picks a model for
every call from a catalog you own: hard filters first (tenant rules, data residency,
privacy, capabilities, budget, a quality gate), then a score of measured quality, cost,
latency and reliability. Around that sit fallback chains, circuit breakers, rate-limit
cool-downs, hedging, cascades, deterministic rules, two caches and per-tenant budgets.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .budgets import DbSpendLedger, InMemorySpendLedger, Spend, SpendLedger
from .cache import (
    InMemoryResponseCache,
    ResponseCache,
    SemanticCache,
    TextEmbedder,
    exact_key,
    semantic_parts,
)
from .catalog import PRIVACY_LEVELS, ModelCatalog, ModelSpec, Pricing
from .config import gateway_from_config
from .errors import (
    AllModelsFailedError,
    CallOverBudgetError,
    InvalidOutputError,
    ModelsRateLimitedError,
    ModelsUnavailableError,
    NoRouteError,
    ProviderAccessError,
    StreamInterruptedError,
)
from .health import ModelStats
from .policy import (
    CascadePolicy,
    HedgePolicy,
    RoutingPolicy,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
    Weights,
)
from .providers import (
    GEMINI_BASE_URL,
    BaseProvider,
    MockCall,
    MockProvider,
    OpenAICompatibleProvider,
    Provider,
    estimate_tokens,
    request_tokens,
)
from .remote import RemoteGateway
from .router import CheckResult, OutputCheck, Router
from .rules import Rule, RuleFunction, RuleResult
from .schema import ROUTING_MIGRATIONS
from .selection import Candidate, Need, Remaining, Selection, select
from .server import GatewayApp, gateway_app

if TYPE_CHECKING:
    from .providers.anthropic import AnthropicProvider

__version__ = "0.2.0"

__all__ = [
    "GEMINI_BASE_URL",
    "PRIVACY_LEVELS",
    "ROUTING_MIGRATIONS",
    "AllModelsFailedError",
    "AnthropicProvider",
    "BaseProvider",
    "CallOverBudgetError",
    "Candidate",
    "CascadePolicy",
    "CheckResult",
    "DbSpendLedger",
    "GatewayApp",
    "HedgePolicy",
    "InMemoryResponseCache",
    "InMemorySpendLedger",
    "InvalidOutputError",
    "MockCall",
    "MockProvider",
    "ModelCatalog",
    "ModelSpec",
    "ModelStats",
    "ModelsRateLimitedError",
    "ModelsUnavailableError",
    "Need",
    "NoRouteError",
    "OpenAICompatibleProvider",
    "OutputCheck",
    "Pricing",
    "Provider",
    "ProviderAccessError",
    "Remaining",
    "RemoteGateway",
    "ResponseCache",
    "Router",
    "RoutingPolicy",
    "Rule",
    "RuleFunction",
    "RuleResult",
    "Selection",
    "SemanticCache",
    "Spend",
    "SpendLedger",
    "SpendLimit",
    "StreamInterruptedError",
    "TaskPolicy",
    "TenantPolicy",
    "TextEmbedder",
    "Weights",
    "__version__",
    "estimate_tokens",
    "exact_key",
    "gateway_app",
    "gateway_from_config",
    "request_tokens",
    "select",
    "semantic_parts",
]


def __getattr__(name: str) -> object:
    # The Anthropic adapter needs the optional `anthropic` package, so it is imported on first use.
    if name == "AnthropicProvider":
        from .providers.anthropic import AnthropicProvider

        return AnthropicProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
