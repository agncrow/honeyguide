"""The router: the one place every model call goes through.

:class:`Router` implements :class:`~honeyguide.core.llm.ModelGateway`. Agents and
workflows hand it a provider-neutral request, and it decides which model answers:

1. a deterministic rule, when code can answer without a model;
2. the cache, when the same request was answered before;
3. otherwise the models that pass the hard filters, tried in order of their score until
   one gives an acceptable answer.

Every response says how it was routed in :attr:`ModelResponse.route`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from honeyguide.core.breaker import BreakerConfig, BreakerState
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.errors import (
    BudgetExceededError,
    ConfigurationError,
    PermanentError,
    RateLimitedError,
)
from honeyguide.core.jsonschema import extract_json, schema_errors
from honeyguide.core.llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    RouteAttempt,
    RouteInfo,
    TokenUsage,
)
from honeyguide.core.quality import QualityScore, QualityStore
from honeyguide.core.scope import Scope

from .budgets import InMemorySpendLedger, Spend, SpendLedger
from .cache import InMemoryResponseCache, ResponseCache, SemanticCache, exact_key, semantic_parts
from .catalog import ModelCatalog, ModelSpec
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
from .health import HealthTracker, ModelStats
from .policy import RoutingPolicy, SpendLimit, TenantPolicy, _ResolvedTask
from .providers.base import Provider, estimate_tokens, request_tokens
from .rules import Rule, RuleFunction
from .selection import Candidate, Remaining, Selection, need_for, need_for_embedding, select

__all__ = ["CheckResult", "OutputCheck", "Router"]

logger = logging.getLogger("honeyguide.routing")

CheckResult = bool | str | None
"""The verdict of an output check: ``False`` or a reason as text turns the answer down.
``True`` and ``None`` accept it."""

OutputCheck = Callable[[ModelRequest, ModelResponse], "CheckResult | Awaitable[CheckResult]"]
"""A function that decides whether a model's final answer is good enough."""

_MIN_LATENCY_SAMPLES = 5
"""How many calls the router wants to have timed before its own measurement of a model's
speed replaces the catalog's figure."""
_HEALTH_TIMEOUT_SECONDS = 10.0


@dataclass(eq=False)
class _Try:
    """What happened with one model during a call."""

    attempt: RouteAttempt
    response: ModelResponse | None = None
    """The answer, whenever the provider gave one. An answer was paid for even if it is turned down."""
    accepted: bool = False
    called: bool = True
    """False when the model was passed over without a call."""
    transient: bool = False
    """The failure may pass, so trying again later can work."""
    rate_limited: bool = False
    retry_after: float | None = None
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _BudgetLine:
    label: str
    limit: SpendLimit
    spent: Spend


@dataclass
class _Plan:
    request: ModelRequest
    scope: Scope
    context: CallContext
    tenant: TenantPolicy
    task: _ResolvedTask
    pinned: str | None
    selection: Selection
    chain: list[Candidate]
    cascade: bool


@dataclass(frozen=True)
class _CacheSlot:
    """Where the answer to a request belongs in the caches."""

    key: str
    ttl: float
    group: str | None = None
    text: str = ""


def _text(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:300]


def _is_final_answer(response: ModelResponse) -> bool:
    return response.finish_reason == "stop" and not response.tool_calls


class Router:
    """Routes model calls across providers.

    ::

        catalog = ModelCatalog([...])
        router = Router(catalog, [MockProvider("mock")], policy=RoutingPolicy(...))
        response = await router.complete(request, scope=scope)

    Pass it to the runtime as ``Runtime(..., model=router)``.

    * ``catalog``: the models that may be used.
    * ``providers``: the adapters that reach them, as a list or as a mapping from the name
      the catalog uses to the adapter.
    * ``policy``: how to choose. Without one, every model is eligible and the default
      weights apply.
    * ``quality``: where evaluation runs record pass rates. With it, the quality term of
      the score is measured on your own cases.
    * ``ledger``: where spending is recorded. In memory unless you pass a
      :class:`DbSpendLedger`.
    * ``cache`` and ``semantic_cache``: answer stores. The exact cache is in memory by
      default; there is no semantic cache unless you pass one.
    * ``breaker``: when a failing model is taken out of rotation.
    * ``health_window`` and ``health_seconds``: what counts as recent for the reliability
      term of the score: a model's last 50 calls, and none older than five minutes.

    The object's ``catalog``, ``policy`` and ``providers`` can be changed while it runs:
    the next call uses the new values.
    """

    def __init__(
        self,
        catalog: ModelCatalog,
        providers: Mapping[str, Provider] | Iterable[Provider],
        *,
        policy: RoutingPolicy | None = None,
        quality: QualityStore | None = None,
        ledger: SpendLedger | None = None,
        cache: ResponseCache | None = None,
        semantic_cache: SemanticCache | None = None,
        rules: Iterable[Rule] = (),
        clock: Clock | None = None,
        breaker: BreakerConfig | None = None,
        health_window: int = 50,
        health_seconds: float = 300.0,
    ) -> None:
        self.catalog = catalog
        self.policy = policy or RoutingPolicy()
        self.providers: dict[str, Provider] = {}
        if isinstance(providers, Mapping):
            self.providers.update(providers)
        else:
            for provider in providers:
                self.add_provider(provider)
        # "is None", not "or": an empty cache counts as false.
        self.ledger: SpendLedger = InMemorySpendLedger() if ledger is None else ledger
        self.cache: ResponseCache = InMemoryResponseCache() if cache is None else cache
        self.semantic_cache = semantic_cache
        self._quality_store = quality
        self._quality_cache: dict[tuple[str, str], tuple[float, Mapping[str, QualityScore]]] = {}
        self._clock = clock or SystemClock()
        self._health = HealthTracker(self._clock, breaker, health_window, health_seconds)
        self._rules: list[Rule] = list(rules)
        self._checks: dict[str, list[tuple[str, OutputCheck]]] = {}

    @classmethod
    def for_model(cls, name: str, **options: Any) -> Router:
        """A router for one model, named as ``provider:model``.

        ::

            router = Router.for_model("anthropic:claude-sonnet-5-5")

        Two providers can be named this way:

        * ``anthropic``: the Claude API. It needs ``honeyguide-routing[anthropic]``, and the
          SDK finds the key itself, in ``ANTHROPIC_API_KEY`` for example.
        * ``openai``: OpenAI's API, with the key in ``OPENAI_API_KEY``.

        The catalog then holds one entry, whose id is the name itself. The entry has no
        price, so a call costs nothing as far as a limit in money can tell, while limits in
        tokens still apply. For prices, for several models with fallbacks, or for another
        provider, build a :class:`ModelCatalog`. ``options`` are passed to the router as
        they are.

        ``Runtime(db, model="anthropic:claude-sonnet-5-5")`` and an agent whose ``model``
        is such a name build this router themselves.
        """
        provider_name, separator, api_model = name.partition(":")
        if not separator or not provider_name or not api_model:
            example = name if name.startswith("claude") else "claude-sonnet-5-5"
            raise ConfigurationError(
                f"name the model as provider:model, for example 'anthropic:{example}', not {name!r}"
            )
        provider: Provider
        if provider_name == "anthropic":
            from .providers.anthropic import AnthropicProvider

            provider = AnthropicProvider()
            # Several current models reject a request that forces a tool call.
            spec = ModelSpec(id=name, provider="anthropic", api_model=api_model, forced_tool_choice=False)
        elif provider_name == "openai":
            from .providers.openai_compatible import OpenAICompatibleProvider

            provider = OpenAICompatibleProvider(
                "openai",
                base_url="https://api.openai.com/v1",
                api_key_env="OPENAI_API_KEY",
                max_tokens_param="max_completion_tokens",
            )
            spec = ModelSpec(id=name, provider="openai", api_model=api_model)
        else:
            raise ConfigurationError(
                f"unknown provider {provider_name!r} in {name!r}: a model named by a string "
                "starts with 'anthropic:' or 'openai:'. For another provider, build a "
                "ModelCatalog and a Router"
            )
        return cls(ModelCatalog([spec]), [provider], **options)

    # -- set-up -----------------------------------------------------------------------------

    def add_provider(self, provider: Provider, name: str | None = None) -> None:
        """Register a provider adapter under its own name, or under ``name``."""
        key = name or provider.name
        if key in self.providers:
            raise ConfigurationError(f"a provider named {key!r} is already registered")
        self.providers[key] = provider

    def add_rule(self, name: str, answer: RuleFunction, *, task_types: Iterable[str] = ()) -> Rule:
        """Register a deterministic rule. Rules are asked in the order they were added."""
        if any(rule.name == name for rule in self._rules):
            raise ConfigurationError(f"a rule named {name!r} is already registered")
        rule = Rule(name=name, answer=answer, task_types=frozenset(task_types))
        self._rules.append(rule)
        return rule

    def rule(
        self, name: str | None = None, *, task_type: str | Iterable[str] | None = None
    ) -> Callable[[RuleFunction], RuleFunction]:
        """Register a function as a deterministic rule.

        ::

            @router.rule(task_type="lead_qualification")
            def free_mail(request: ModelRequest) -> dict[str, str] | None:
                if "@gmail.com" in request.messages[-1].content:
                    return {"segment": "consumer"}
                return None  # not my case: ask a model

        The function gets the request and returns the answer (text, structured data or a
        whole response), or ``None`` to let a model answer. A request that names its model
        is never answered by a rule.
        """
        if task_type is None:
            task_types: tuple[str, ...] = ()
        elif isinstance(task_type, str):
            task_types = (task_type,)
        else:
            task_types = tuple(task_type)

        def register(function: RuleFunction) -> RuleFunction:
            self.add_rule(name or getattr(function, "__name__", "rule"), function, task_types=task_types)
            return function

        return register

    def add_check(self, task_type: str, check: OutputCheck, *, name: str | None = None) -> None:
        """Register an output check for a task type. See :meth:`check`."""
        label = name or getattr(check, "__name__", "check")
        self._checks.setdefault(task_type, []).append((label, check))

    def check(self, task_type: str, *, name: str | None = None) -> Callable[[OutputCheck], OutputCheck]:
        """Register a function that decides whether a final answer is good enough.

        ::

            @router.check("account_summary")
            def cites_a_source(request: ModelRequest, response: ModelResponse) -> bool | str:
                return "[" in response.content or "the summary cites no source"

        The check runs on every final answer for the task type, after the schema check. An
        answer it turns down is not used: the router moves on to the next model, which in
        a cascade is the next stronger one. Answers that ask for a tool call are not checked.
        """

        def register(function: OutputCheck) -> OutputCheck:
            self.add_check(task_type, function, name=name)
            return function

        return register

    def refresh_quality(self) -> None:
        """Forget the quality scores held in memory, so the next call reads them again."""
        self._quality_cache.clear()

    # -- the gateway interface ---------------------------------------------------------------

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        """Answer a request with the best model that is allowed and available.

        Raises:
            NoRouteError: no model may serve the request.
            BudgetExceededError: the tenant's or the workflow's budget does not cover the call.
            ModelsRateLimitedError: every eligible model is rate limited right now.
            ModelsUnavailableError: every model that was tried failed, and trying later may work.
            AllModelsFailedError: every model that was tried rejected the request.
            InvalidOutputError: the answer does not fit the schema and the policy says to raise.
        """
        context = context or CallContext()
        started = self._clock.now()
        tenant = self.policy.tenant(scope.tenant_id)
        task = self.policy.task(request.task_type, scope.tenant_id)
        pinned = self._pin(request, context)

        ruled = await self._ask_rules(request)
        if ruled is not None:
            return ruled.model_copy(update={"latency_ms": self._elapsed_ms(started)})
        slot = self._cache_slot(request, scope, tenant, task, pinned)
        if slot is not None:
            cached = await self._cache_get(slot, scope, pinned, started)
            if cached is not None:
                return cached

        plan = await self._plan(request, scope, context, tenant, task, pinned, streaming=False)
        tries: list[_Try] = []
        try:
            winner, hedged = await self._run_chain(plan, tries)
        finally:
            # Also when the call is cancelled or a check raises: an answer that arrived was paid for.
            await self._record_spend(plan.scope, plan.context, tries)
        response = self._final_response(plan, tries, winner, hedged, started)
        if slot is not None and winner is not None:
            await self._cache_put(slot, scope, response)
        return response

    async def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        """Answer a request piece by piece.

        The router falls back to another model only until the first piece has arrived. A
        failure after that raises :class:`StreamInterruptedError`, because the caller has
        already seen part of the answer. Streams are not hedged and do not cascade. The
        policy's timeout applies to the wait for the first piece.
        """
        context = context or CallContext()
        started = self._clock.now()
        tenant = self.policy.tenant(scope.tenant_id)
        task = self.policy.task(request.task_type, scope.tenant_id)
        pinned = self._pin(request, context)

        ready = await self._ask_rules(request)
        slot = None
        if ready is None:
            slot = self._cache_slot(request, scope, tenant, task, pinned)
            if slot is not None:
                ready = await self._cache_get(slot, scope, pinned, started)
        if ready is not None:
            if ready.content:
                yield ModelDelta(content=ready.content)
            yield ModelDelta(done=True, response=ready, tool_calls=list(ready.tool_calls))
            return

        plan = await self._plan(request, scope, context, tenant, task, pinned, streaming=True)
        tries: list[_Try] = []
        calls = 0
        for candidate in plan.chain:
            if calls >= task.max_attempts:
                break
            spec = candidate.spec
            passed_over = self._gate(spec)
            if passed_over is not None:
                tries.append(passed_over)
                continue
            calls += 1
            call_started = self._clock.now()
            iterator = self.providers[spec.provider].stream(spec, request).__aiter__()
            try:
                async with asyncio.timeout(task.timeout_seconds):
                    first = await anext(iterator)
            except asyncio.CancelledError:
                self._health.breaker(spec.id).release()
                raise
            except StopAsyncIteration:
                self._health.failure(spec.id)
                tries.append(
                    _Try(
                        RouteAttempt(
                            model=spec.id,
                            provider=spec.provider,
                            outcome="error",
                            error="the stream ended before it delivered anything",
                        ),
                        transient=True,
                    )
                )
                continue
            except Exception as exc:
                tries.append(self._failed(spec, exc, call_started, task.timeout_seconds))
                continue

            # From here on the caller has seen part of this model's answer: no more fallback.
            settled = False
            pieces: list[str] = []
            final: ModelResponse | None = None
            try:
                delta: ModelDelta | None = first
                while delta is not None:
                    if delta.done:
                        final = delta.response
                        break
                    pieces.append(delta.content)
                    yield delta
                    try:
                        delta = await anext(iterator)
                    except StopAsyncIteration:
                        delta = None
                if final is None:
                    final = ModelResponse(content="".join(pieces))
                latency_ms = self._elapsed_ms(call_started)
                self._health.success(spec.id, latency_ms)
                settled = True
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as exc:
                self._health.failure(spec.id)
                settled = True
                raise StreamInterruptedError(
                    f"{spec.id} failed after part of the answer was delivered: {_text(exc)}"
                ) from exc
            finally:
                if not settled:
                    # The caller stopped listening. The provider did answer.
                    self._health.answered(spec.id)
                close = getattr(iterator, "aclose", None)
                if close is not None:
                    await close()

            answer = self._normalise(spec, request, final)
            verdict, problems, parsed = await self._judge(plan, answer, allow_refusal_fallback=False)
            answer = answer.model_copy(update={"parsed": parsed})
            attempt = RouteAttempt(
                model=spec.id,
                provider=spec.provider,
                outcome=verdict,
                error="; ".join(problems[:3]),
                latency_ms=latency_ms,
            )
            current = _Try(attempt, response=answer, accepted=verdict == "ok", problems=problems)
            tries.append(current)
            await self._record_spend(scope, context, tries)
            response = self._final_response(
                plan, tries, current if current.accepted else None, False, started
            )
            if slot is not None and current.accepted:
                await self._cache_put(slot, scope, response)
            yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))
            return
        raise self._failure(tries)

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        """Turn texts into vectors.

        Vectors from different models cannot be compared, so the router never mixes them:
        it falls back only to an entry with the same ``vector_space``, and when the
        eligible models span more than one space it refuses to choose. Name the model in
        the request, or restrict the task policy for ``embedding`` to one space.
        """
        context = context or CallContext()
        tenant = self.policy.tenant(scope.tenant_id)
        task = self.policy.task(request.task_type, scope.tenant_id)
        named = self._model_id(request.model)
        remaining, lines = await self._budget(scope.tenant_id, context.workflow, tenant)
        selection = select(
            self.catalog.models("embedding"),
            need=need_for_embedding(request, tenant),
            tenant=tenant,
            task=task,
            task_type=request.task_type,
            providers=self.providers,
            quality=await self._quality(request.task_type, scope.tenant_id),
            default_quality=self.policy.default_quality,
            reliability=self._reliability(),
            latency=self._latency(),
            remaining=remaining,
            pinned=named,
        )
        chain = selection.candidates
        if named is not None and (not chain or chain[0].spec.id != named):
            if named in selection.over_budget:
                raise self._no_candidates(request.task_type, scope, selection, lines)
            reason = selection.filtered.get(named, "not an embedding model in the catalog")
            raise NoRouteError(f"the embedding model {named!r} cannot be used", filtered={named: reason})
        if not chain:
            raise self._no_candidates(request.task_type, scope, selection, lines)
        if named is None:
            spaces = sorted({candidate.spec.space for candidate in chain})
            if len(spaces) > 1:
                raise NoRouteError(
                    "the eligible embedding models produce vectors that cannot be compared "
                    f"(vector spaces: {', '.join(spaces)}); name one model in the request or "
                    "restrict the task policy to one space",
                    filtered=selection.filtered,
                )
        first = chain[0].spec
        chain = [
            candidate
            for candidate in chain
            if candidate.spec.space == first.space and candidate.spec.dimensions == first.dimensions
        ]
        if not request.inputs:
            return EmbeddingResponse(vectors=[], model=first.id, provider=first.provider)

        tries: list[_Try] = []
        calls = 0
        for candidate in chain:
            if calls >= task.max_attempts:
                break
            spec = candidate.spec
            passed_over = self._gate(spec)
            if passed_over is not None:
                tries.append(passed_over)
                continue
            calls += 1
            call_started = self._clock.now()
            try:
                async with asyncio.timeout(task.timeout_seconds):
                    result = await self.providers[spec.provider].embed(spec, request)
                if len(result.vectors) != len(request.inputs):
                    raise PermanentError(
                        f"returned {len(result.vectors)} vectors for {len(request.inputs)} texts"
                    )
                if any(len(vector) != spec.dimensions for vector in result.vectors):
                    raise PermanentError(f"returned vectors that do not have {spec.dimensions} dimensions")
            except asyncio.CancelledError:
                self._health.breaker(spec.id).release()
                raise
            except Exception as exc:
                tries.append(self._failed(spec, exc, call_started, task.timeout_seconds))
                continue
            self._health.success(spec.id, self._elapsed_ms(call_started))
            usage = result.usage
            if usage.total == 0:
                usage = TokenUsage(input_tokens=sum(estimate_tokens(text) for text in request.inputs))
            cost = spec.price.cost(usage)
            await self._record(scope, context, spec.id, cost, usage.total)
            return result.model_copy(
                update={"model": spec.id, "provider": spec.provider, "usage": usage, "cost_usd": cost}
            )
        raise self._failure(tries)

    # -- looking inside ----------------------------------------------------------------------

    async def explain(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> RouteInfo:
        """Say how a request would be routed, without calling a model.

        The result lists the models that would be tried in order, their scores, every
        model that was ruled out with the reason, and the rule that would answer instead
        when there is one. A budget that is used up shows as the reason on every model.
        """
        context = context or CallContext()
        tenant = self.policy.tenant(scope.tenant_id)
        task = self.policy.task(request.task_type, scope.tenant_id)
        pinned = self._pin(request, context)
        if request.model is None:
            for rule in self._rules:
                if rule.applies_to(request.task_type) and await rule.run(request) is not None:
                    return RouteInfo(rule=rule.name)
        try:
            plan = await self._plan(request, scope, context, tenant, task, pinned, streaming=False)
        except NoRouteError as exc:
            return RouteInfo(filtered=dict(exc.filtered), pinned=pinned is not None)
        except BudgetExceededError as exc:
            reason = str(exc)
            return RouteInfo(
                filtered={spec.id: reason for spec in self.catalog.models("chat")}, pinned=pinned is not None
            )
        return self._route_info(plan, [], hedged=False, escalated=False)

    async def check_health(self) -> dict[str, str | None]:
        """Ask every provider whether it is reachable.

        Returns ``None`` for a provider that answered and the error text for one that did
        not. The result is a report: it does not change how calls are routed.
        """

        async def probe(provider: Provider) -> str | None:
            try:
                async with asyncio.timeout(_HEALTH_TIMEOUT_SECONDS):
                    await provider.health()
            except Exception as exc:
                return _text(exc)
            return None

        names = list(self.providers)
        results = await asyncio.gather(*(probe(self.providers[name]) for name in names))
        return dict(zip(names, results, strict=True))

    def stats(self) -> dict[str, ModelStats]:
        """What this router has seen of each model in the catalog: calls, failures, speed,
        circuit breaker state and rate-limit cool-down."""
        return {spec.id: self._health.stats(spec.id) for spec in self.catalog}

    async def spend(self, tenant_id: str, *, window_seconds: float = 86_400.0) -> dict[str, Spend]:
        """A tenant's spending per model over the last ``window_seconds`` (a day by default)."""
        return await self.ledger.by_model(tenant_id=tenant_id, since=self._clock.now() - window_seconds)

    async def aclose(self) -> None:
        """Close every provider's connections."""
        for provider in self.providers.values():
            await provider.aclose()

    # -- before any model: rules and caches ---------------------------------------------------

    def _pin(self, request: ModelRequest, context: CallContext) -> str | None:
        return self._model_id(request.model) or context.pinned_models.get(request.task_type)

    def _model_id(self, name: str | None) -> str | None:
        """The catalog id of the model a request names, by its id or as ``provider:name``."""
        if name is None:
            return None
        spec = self.catalog.resolve(name)
        return spec.id if spec is not None else name

    def _elapsed_ms(self, started: float) -> float:
        return max(0.0, (self._clock.now() - started) * 1000)

    async def _ask_rules(self, request: ModelRequest) -> ModelResponse | None:
        if request.model is not None:
            return None
        for rule in self._rules:
            if rule.applies_to(request.task_type):
                response = await rule.run(request)
                if response is not None:
                    return response
        return None

    def _cache_slot(
        self,
        request: ModelRequest,
        scope: Scope,
        tenant: TenantPolicy,
        task: _ResolvedTask,
        pinned: str | None,
    ) -> _CacheSlot | None:
        mode = request.cache if request.cache != "off" else task.cache
        if mode == "off" or not tenant.allow_cache:
            return None
        key = exact_key(request, pinned)
        if mode == "semantic" and self.semantic_cache is not None:
            parts = semantic_parts(request, pinned)
            if parts is not None:
                return _CacheSlot(key=key, ttl=task.cache_ttl_seconds, group=parts[0], text=parts[1])
        return _CacheSlot(key=key, ttl=task.cache_ttl_seconds)

    async def _cache_get(
        self, slot: _CacheSlot, scope: Scope, pinned: str | None, started: float
    ) -> ModelResponse | None:
        now = self._clock.now()
        found = await self.cache.get(tenant_id=scope.tenant_id, key=slot.key, now=now)
        if found is None and slot.group is not None and self.semantic_cache is not None:
            found = await self.semantic_cache.get(scope=scope, group=slot.group, text=slot.text, now=now)
        if found is None:
            return None
        return found.model_copy(
            deep=True,
            update={
                "usage": TokenUsage(),
                "cost_usd": 0.0,
                "latency_ms": self._elapsed_ms(started),
                "route": RouteInfo(cache_hit=True, pinned=pinned is not None),
            },
        )

    async def _cache_put(self, slot: _CacheSlot, scope: Scope, response: ModelResponse) -> None:
        if response.finish_reason not in ("stop", "tool_calls"):
            return
        stored = response.model_copy(deep=True)
        expires_at = self._clock.now() + slot.ttl
        await self.cache.put(tenant_id=scope.tenant_id, key=slot.key, response=stored, expires_at=expires_at)
        if slot.group is not None and self.semantic_cache is not None:
            await self.semantic_cache.put(
                scope=scope, group=slot.group, text=slot.text, response=stored, expires_at=expires_at
            )

    # -- choosing ----------------------------------------------------------------------------

    def _reliability(self) -> dict[str, float]:
        return {spec.id: self._health.reliability(spec.id) for spec in self.catalog}

    def _latency(self) -> dict[str, float | None]:
        return {spec.id: self._health.latency(spec.id, _MIN_LATENCY_SAMPLES) for spec in self.catalog}

    async def _quality(self, task_type: str, tenant_id: str) -> Mapping[str, QualityScore]:
        if self._quality_store is None:
            return {}
        key = (task_type, tenant_id)
        now = self._clock.now()
        held = self._quality_cache.get(key)
        if held is not None and now - held[0] < self.policy.quality_ttl_seconds:
            return held[1]
        window = self.policy.quality_window_seconds
        try:
            scores = await self._quality_store.scores(
                task_type, tenant_id=tenant_id, since=now - window if window else None
            )
        except Exception:
            # Routing keeps working on the last known scores when the store cannot be read.
            logger.warning("could not read quality scores for task type %s", task_type, exc_info=True)
            return held[1] if held is not None else {}
        self._quality_cache[key] = (now, scores)
        return scores

    async def _budget(
        self, tenant_id: str, workflow: str | None, tenant: TenantPolicy
    ) -> tuple[Remaining, list[_BudgetLine]]:
        """What is left of the budgets for a call. Raises when one of them is used up."""
        now = self._clock.now()
        lines: list[_BudgetLine] = []
        if tenant.budget is not None:
            spent = await self.ledger.spent(tenant_id=tenant_id, since=now - tenant.budget.window_seconds)
            lines.append(_BudgetLine(f"tenant {tenant_id}", tenant.budget, spent))
        limit = self.policy.workflow_budget(tenant_id, workflow)
        if limit is not None and workflow:
            spent = await self.ledger.spent(
                tenant_id=tenant_id, since=now - limit.window_seconds, workflow=workflow
            )
            lines.append(_BudgetLine(f"workflow {workflow} of tenant {tenant_id}", limit, spent))
        cost: float | None = None
        tokens: int | None = None
        for line in lines:
            if line.limit.max_cost_usd is not None:
                left = line.limit.max_cost_usd - line.spent.cost_usd
                if left <= 0:
                    raise BudgetExceededError(
                        "cost_usd",
                        used=line.spent.cost_usd,
                        allowed=line.limit.max_cost_usd,
                        scope=line.label,
                    )
                cost = left if cost is None else min(cost, left)
            if line.limit.max_tokens is not None:
                tokens_left = line.limit.max_tokens - line.spent.tokens
                if tokens_left <= 0:
                    raise BudgetExceededError(
                        "tokens", used=line.spent.tokens, allowed=line.limit.max_tokens, scope=line.label
                    )
                tokens = tokens_left if tokens is None else min(tokens, tokens_left)
        return Remaining(cost_usd=cost, tokens=tokens), lines

    @staticmethod
    def _no_candidates(
        task_type: str, scope: Scope, selection: Selection, lines: list[_BudgetLine]
    ) -> Exception:
        if selection.over_budget:
            # Name the limit with the least room: that is the one the call ran into.
            def room(line: _BudgetLine) -> float:
                if line.limit.max_cost_usd is None:
                    return float("inf")
                return line.limit.max_cost_usd - line.spent.cost_usd

            for line in sorted(lines, key=room):
                if line.limit.max_cost_usd is not None:
                    return CallOverBudgetError(
                        "cost_usd",
                        used=line.spent.cost_usd,
                        allowed=line.limit.max_cost_usd,
                        scope=line.label,
                    )
            for line in lines:
                if line.limit.max_tokens is not None:
                    return CallOverBudgetError(
                        "tokens", used=line.spent.tokens, allowed=line.limit.max_tokens, scope=line.label
                    )
        return NoRouteError(
            f"no model can serve task type {task_type!r} for tenant {scope.tenant_id!r}",
            filtered=selection.filtered,
        )

    async def _plan(
        self,
        request: ModelRequest,
        scope: Scope,
        context: CallContext,
        tenant: TenantPolicy,
        task: _ResolvedTask,
        pinned: str | None,
        *,
        streaming: bool,
    ) -> _Plan:
        remaining, lines = await self._budget(scope.tenant_id, context.workflow, tenant)
        cascade = task.cascade is not None and pinned is None and not streaming
        selection = select(
            self.catalog.models("chat"),
            need=need_for(request, tenant, task, streaming=streaming),
            tenant=tenant,
            task=task,
            task_type=request.task_type,
            providers=self.providers,
            quality=await self._quality(request.task_type, scope.tenant_id),
            default_quality=self.policy.default_quality,
            reliability=self._reliability(),
            latency=self._latency(),
            remaining=remaining,
            latency_class=request.latency_class,
            pinned=pinned,
            cascade=cascade,
        )
        chain = list(selection.candidates)
        if pinned is not None:
            usable = bool(chain) and chain[0].spec.id == pinned
            if usable and not task.pinned_fallback:
                chain = chain[:1]
            elif not usable and not task.pinned_fallback:
                if pinned in selection.over_budget:
                    raise self._no_candidates(request.task_type, scope, selection, lines)
                if self.catalog.get(pinned) is None:
                    reason = "not in the catalog"
                else:
                    reason = selection.filtered.get(pinned, "cannot serve this request")
                raise NoRouteError(
                    f"the call is pinned to {pinned!r}, which cannot be used", filtered={pinned: reason}
                )
        if not chain:
            raise self._no_candidates(request.task_type, scope, selection, lines)
        return _Plan(
            request=request,
            scope=scope,
            context=context,
            tenant=tenant,
            task=task,
            pinned=pinned,
            selection=selection,
            chain=chain,
            cascade=cascade,
        )

    # -- calling -----------------------------------------------------------------------------

    def _gate(self, spec: ModelSpec) -> _Try | None:
        """Pass over a model that is cooling down or whose circuit breaker is open."""
        cooldown = self._health.cooldown(spec.id)
        if cooldown > 0:
            return _Try(
                RouteAttempt(
                    model=spec.id,
                    provider=spec.provider,
                    outcome="skipped",
                    error=f"rate limited, {cooldown:.0f}s of cool-down left",
                ),
                called=False,
                transient=True,
                rate_limited=True,
                retry_after=cooldown,
            )
        breaker = self._health.breaker(spec.id)
        if not breaker.allow():
            wait = breaker.retry_after
            return _Try(
                RouteAttempt(
                    model=spec.id,
                    provider=spec.provider,
                    outcome="circuit_open",
                    error=f"circuit breaker open after repeated failures, next trial in {wait:.0f}s",
                ),
                called=False,
                transient=True,
                retry_after=wait,
            )
        return None

    def _failed(self, spec: ModelSpec, exc: BaseException, started: float, timeout: float) -> _Try:
        """Turn a provider failure into a record, and tell the health tracker about it."""
        latency_ms = self._elapsed_ms(started)

        def attempt(outcome: Literal["error", "rate_limited", "timeout"], error: str) -> RouteAttempt:
            return RouteAttempt(
                model=spec.id, provider=spec.provider, outcome=outcome, error=error, latency_ms=latency_ms
            )

        if isinstance(exc, RateLimitedError):
            wait = self._health.rate_limit(spec.id, exc.retry_after)
            return _Try(
                attempt("rate_limited", _text(exc)), transient=True, rate_limited=True, retry_after=wait
            )
        if isinstance(exc, TimeoutError):
            self._health.failure(spec.id)
            return _Try(attempt("timeout", str(exc) or f"no answer within {timeout:g}s"), transient=True)
        if isinstance(exc, ProviderAccessError):
            self._health.failure(spec.id)
            return _Try(attempt("error", _text(exc)))
        if isinstance(exc, PermanentError):
            # The provider is up and turned this request down. That is not a health problem.
            self._health.answered(spec.id)
            return _Try(attempt("error", _text(exc)))
        self._health.failure(spec.id)
        return _Try(attempt("error", _text(exc)), transient=True)

    @staticmethod
    def _normalise(spec: ModelSpec, request: ModelRequest, response: ModelResponse) -> ModelResponse:
        usage = response.usage
        if usage.total == 0:
            # The provider reported no usage. Budgets still need a number.
            output = response.content + "".join(json.dumps(call.arguments) for call in response.tool_calls)
            usage = TokenUsage(input_tokens=request_tokens(request), output_tokens=estimate_tokens(output))
        return response.model_copy(update={"model": spec.id, "provider": spec.provider, "usage": usage})

    async def _judge(
        self, plan: _Plan, response: ModelResponse, *, allow_refusal_fallback: bool = True
    ) -> tuple[Literal["ok", "invalid_output", "refused"], list[str], Any]:
        """Decide whether an answer is used. Returns the verdict, the problems and the parsed output."""
        request = plan.request
        if response.finish_reason == "content_filter":
            if plan.task.on_refusal == "fallback" and allow_refusal_fallback:
                return "refused", ["the model declined the request"], None
            return "ok", [], None
        if not _is_final_answer(response):
            return "ok", [], response.parsed
        parsed = response.parsed
        if request.response_schema is not None:
            if parsed is None:
                try:
                    parsed = extract_json(response.content)
                except ValueError:
                    return "invalid_output", ["the answer is not JSON"], None
            errors = schema_errors(parsed, request.response_schema)
            if errors:
                return "invalid_output", errors, None
        checked = response.model_copy(update={"parsed": parsed})
        for name, check in self._checks.get(request.task_type, ()):
            verdict = check(request, checked)
            if inspect.isawaitable(verdict):
                verdict = await verdict
            if verdict is False:
                return "invalid_output", [f"check {name} turned the answer down"], parsed
            if isinstance(verdict, str) and verdict:
                return "invalid_output", [f"check {name}: {verdict}"], parsed
        return "ok", [], parsed

    async def _try(self, plan: _Plan, candidate: Candidate) -> _Try:
        """Call one model once. Provider failures come back as a record, never as an exception."""
        spec = candidate.spec
        passed_over = self._gate(spec)
        if passed_over is not None:
            return passed_over
        started = self._clock.now()
        try:
            async with asyncio.timeout(plan.task.timeout_seconds):
                response = await self.providers[spec.provider].complete(spec, plan.request)
        except asyncio.CancelledError:
            self._health.breaker(spec.id).release()
            raise
        except Exception as exc:
            return self._failed(spec, exc, started, plan.task.timeout_seconds)
        latency_ms = self._elapsed_ms(started)
        self._health.success(spec.id, latency_ms)
        response = self._normalise(spec, plan.request, response)
        verdict, problems, parsed = await self._judge(plan, response)
        response = response.model_copy(update={"parsed": parsed})
        return _Try(
            RouteAttempt(
                model=spec.id,
                provider=spec.provider,
                outcome=verdict,
                error="; ".join(problems[:3]),
                latency_ms=latency_ms,
            ),
            response=response,
            accepted=verdict == "ok",
            problems=problems,
        )

    def _hedge(self, plan: _Plan) -> tuple[Candidate, Candidate, float] | None:
        """The two models to race and the delay before the second starts, when hedging applies."""
        hedge = plan.task.hedge
        if (
            hedge is None
            or plan.request.latency_class != "interactive"
            or plan.pinned is not None
            or plan.cascade
            or plan.task.max_attempts < 2
            or len(plan.chain) < 2
        ):
            return None

        def available(candidate: Candidate) -> bool:
            model = candidate.spec.id
            return (
                self._health.cooldown(model) == 0
                and self._health.breaker(model).state is not BreakerState.OPEN
            )

        first = plan.chain[0]
        if not available(first):
            return None
        second = next(
            (
                candidate
                for candidate in plan.chain[1:]
                if available(candidate)
                and (hedge.same_provider or candidate.spec.provider != first.spec.provider)
            ),
            None,
        )
        if second is None:
            return None
        delay_ms = hedge.delay_ms
        if hedge.adaptive:
            measured = self._health.latency(first.spec.id, min_samples=_MIN_LATENCY_SAMPLES)
            if measured is not None:
                delay_ms = hedge.factor * measured
        return first, second, delay_ms

    async def _hedged(
        self, plan: _Plan, first: Candidate, second: Candidate, delay_ms: float, tries: list[_Try]
    ) -> bool:
        """Call the first model, and the second as well if the first is slow.

        Adds what happened to ``tries`` and returns whether the second model was started.
        """
        primary = asyncio.ensure_future(self._try(plan, first))
        # Like the timeout, the hedge delay is real time whatever clock the router was given.
        timer = asyncio.ensure_future(asyncio.sleep(delay_ms / 1000))
        backup: asyncio.Future[_Try] | None = None
        try:
            await asyncio.wait({primary, timer}, return_when=asyncio.FIRST_COMPLETED)
            if primary.done():
                tries.append(primary.result())
                return False
            backup = asyncio.ensure_future(self._try(plan, second))
            pending: set[asyncio.Future[_Try]] = {primary, backup}
            won = False
            while pending and not won:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in (primary, backup):
                    if task in done:
                        result = task.result()
                        tries.append(result)
                        won = won or result.accepted
            for task, candidate in ((primary, first), (backup, second)):
                if task not in pending:
                    continue
                task.cancel()
                await asyncio.wait({task})
                if not task.cancelled():
                    # It finished in the same moment. Its answer was paid for, so it is kept.
                    tries.append(task.result())
                    continue
                tries.append(
                    _Try(
                        RouteAttempt(
                            model=candidate.spec.id,
                            provider=candidate.spec.provider,
                            outcome="skipped",
                            error="cancelled: the other model answered first",
                        )
                    )
                )
            return True
        finally:
            leftovers: tuple[asyncio.Future[Any] | None, ...] = (primary, timer, backup)
            for leftover in leftovers:
                if leftover is not None and not leftover.done():
                    leftover.cancel()

    async def _run_chain(self, plan: _Plan, tries: list[_Try]) -> tuple[_Try | None, bool]:
        """Try the models of a plan in order until one answer is accepted.

        What happens is added to ``tries`` as it happens, so the caller still has the
        record when the call is cancelled half way. Returns the accepted try, if any, and
        whether a second model was raced against the first.
        """
        chain = list(plan.chain)
        hedged = False
        pair = self._hedge(plan)
        if pair is not None:
            first, second, delay_ms = pair
            hedged = await self._hedged(plan, first, second, delay_ms, tries)
            raced = {first.spec.id, second.spec.id} if hedged else {first.spec.id}
            chain = [candidate for candidate in chain if candidate.spec.id not in raced]

        for candidate in chain:
            calls = sum(1 for current in tries if current.called)
            if calls >= plan.task.max_attempts or any(current.accepted for current in tries):
                break
            tries.append(await self._try(plan, candidate))
        return next((current for current in tries if current.accepted), None), hedged

    # -- after the call ----------------------------------------------------------------------

    async def _record(
        self, scope: Scope, context: CallContext, model: str, cost_usd: float, tokens: int
    ) -> None:
        try:
            await self.ledger.record(
                tenant_id=scope.tenant_id,
                workflow=context.workflow or "",
                model=model,
                cost_usd=cost_usd,
                tokens=tokens,
                at=self._clock.now(),
            )
        except Exception:
            # The answer is already paid for. Losing it as well would only cost more.
            logger.warning("could not record the spending of a call to %s", model, exc_info=True)

    async def _record_spend(self, scope: Scope, context: CallContext, tries: list[_Try]) -> None:
        for current in tries:
            if current.response is not None:
                spec = self.catalog.get(current.response.model)
                cost = spec.price.cost(current.response.usage) if spec is not None else 0.0
                current.response = current.response.model_copy(update={"cost_usd": cost})
                await self._record(scope, context, current.response.model, cost, current.response.usage.total)

    def _route_info(self, plan: _Plan, tries: list[_Try], *, hedged: bool, escalated: bool) -> RouteInfo:
        return RouteInfo(
            attempts=[current.attempt for current in tries],
            candidates=[candidate.spec.id for candidate in plan.chain],
            filtered=dict(plan.selection.filtered),
            scores={candidate.spec.id: round(candidate.score, 4) for candidate in plan.chain},
            pinned=plan.pinned is not None,
            hedged=hedged,
            escalated=escalated,
        )

    def _failure(self, tries: list[_Try]) -> Exception:
        """The error for a call in which no model gave an answer."""
        attempts = [current.attempt for current in tries]
        if any(current.transient and not current.rate_limited for current in tries):
            waits = [
                current.retry_after
                for current in tries
                if current.retry_after is not None and not current.rate_limited
            ]
            return ModelsUnavailableError(attempts, retry_after=min(waits) if waits else None)
        if any(current.rate_limited for current in tries):
            waits = [current.retry_after for current in tries if current.retry_after is not None]
            return ModelsRateLimitedError(attempts, retry_after=min(waits) if waits else None)
        return AllModelsFailedError(attempts)

    def _final_response(
        self, plan: _Plan, tries: list[_Try], winner: _Try | None, hedged: bool, started: float
    ) -> ModelResponse:
        """Build the response of a call from what happened, or raise the right error."""
        answered = [current for current in tries if current.response is not None]
        chosen = winner
        if chosen is None:
            if not answered:
                raise self._failure(tries)
            # No answer was accepted. The caller gets the last one and can see why in the route.
            chosen = answered[-1]
            if chosen.attempt.outcome == "invalid_output" and plan.task.on_invalid_output == "raise":
                raise InvalidOutputError(
                    chosen.attempt.model, chosen.problems, [current.attempt for current in tries]
                )
        response = chosen.response
        if response is None:  # pragma: no cover - a chosen try always has a response
            raise self._failure(tries)
        usage = TokenUsage()
        cost = 0.0
        for current in answered:
            if current.response is not None:
                usage = usage.add(current.response.usage)
                cost += current.response.cost_usd
        position = tries.index(chosen)
        escalated = plan.cascade and any(
            earlier.response is not None and not earlier.accepted for earlier in tries[:position]
        )
        return response.model_copy(
            update={
                "usage": usage,
                "cost_usd": cost,
                "latency_ms": self._elapsed_ms(started),
                "route": self._route_info(plan, tries, hedged=hedged, escalated=escalated),
            }
        )
