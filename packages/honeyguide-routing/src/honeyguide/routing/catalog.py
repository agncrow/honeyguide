"""The model catalog: what each model can do, where it runs and what it costs.

The router only considers models that are in the catalog. An entry is configuration that
you own: prices change and providers add regions, so nothing here is built in.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import TokenUsage

__all__ = ["PRIVACY_LEVELS", "ModelCatalog", "ModelSpec", "Pricing"]

PRIVACY_LEVELS: tuple[str, ...] = ("standard", "no_training", "zero_retention")
"""Privacy guarantees from weakest to strongest. A model meets a requirement when its own
level is the same or further right."""


class Pricing(BaseModel):
    """What a model costs, in US dollars per million tokens."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: float = Field(default=0.0, ge=0)
    """Price of input tokens."""
    output: float = Field(default=0.0, ge=0)
    """Price of output tokens."""
    cache_read: float | None = Field(default=None, ge=0)
    """Price of input tokens read from the provider's prompt cache. Defaults to ``input``."""
    cache_write: float | None = Field(default=None, ge=0)
    """Price of input tokens written to the provider's prompt cache. Defaults to ``input``."""

    def cost(self, usage: TokenUsage) -> float:
        """The price of a call with this usage, in US dollars."""
        cache_read = min(usage.cache_read_tokens, usage.input_tokens)
        cache_write = min(usage.cache_write_tokens, usage.input_tokens - cache_read)
        plain = usage.input_tokens - cache_read - cache_write
        read_price = self.input if self.cache_read is None else self.cache_read
        write_price = self.input if self.cache_write is None else self.cache_write
        total = (
            plain * self.input
            + cache_read * read_price
            + cache_write * write_price
            + usage.output_tokens * self.output
        )
        return total / 1_000_000

    def estimate(self, input_tokens: int, output_tokens: int) -> float:
        """The price of a call with these token counts and no cache hits, in US dollars."""
        return (input_tokens * self.input + output_tokens * self.output) / 1_000_000


class ModelSpec(BaseModel):
    """One model at one provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    """The name used in requests, pins, quality scores and traces. Yours to choose."""
    provider: str = Field(min_length=1)
    """Name of the provider that serves it, as registered with the router."""
    api_model: str | None = None
    """The provider's own name for the model. Defaults to ``id``."""
    kind: Literal["chat", "embedding"] = "chat"
    """``chat`` models answer requests. ``embedding`` models turn text into vectors."""

    tools: bool = True
    """Can call tools."""
    json_output: bool = True
    """Can be held to a JSON Schema (structured output)."""
    vision: bool = False
    """Accepts images."""
    streaming: bool = True
    """Can stream its answer."""
    forced_tool_choice: bool = True
    """Accepts ``tool_choice`` values that force a tool call (``required`` or a tool name)."""
    context_tokens: int = Field(default=128_000, ge=1)
    """Size of the context window: input and output together."""
    max_output_tokens: int | None = Field(default=None, ge=1)
    """The most tokens one answer may have, when the provider sets a limit."""

    regions: tuple[str, ...] = ()
    """The data residency requirements this entry satisfies, for example ``("eu",)``. List
    a region only when every call made through this entry is processed inside it. A request
    that requires a region is only sent to models that list it. Empty means unknown, and an
    unknown region satisfies no requirement."""
    privacy: Literal["standard", "no_training", "zero_retention"] = "standard"
    """The strongest guarantee your contract with the provider gives for this model."""

    price: Pricing = Field(default_factory=Pricing)
    """What it costs."""
    latency_ms: float | None = Field(default=None, gt=0)
    """Typical time for one call. Used until the router has measured the model itself."""
    quality: float | None = Field(default=None, ge=0, le=1)
    """Expected pass rate between 0 and 1. Used for a task type until evaluation runs have
    measured the model on it."""
    tier: int = 0
    """Strength rank for escalation: a cascade moves from lower to higher tiers."""

    dimensions: int | None = Field(default=None, ge=1)
    """Length of the vectors of an embedding model."""
    vector_space: str | None = None
    """Embedding models with the same value produce comparable vectors (the same weights
    served by two providers). Defaults to ``id``, so nothing is interchangeable."""

    options: dict[str, Any] = Field(default_factory=dict)
    """Settings passed to the provider adapter for this model. Each adapter documents the
    keys it reads."""
    enabled: bool = True
    """Set to false to take a model out of rotation without deleting its entry."""

    @property
    def name_at_provider(self) -> str:
        """The model name to send to the provider."""
        return self.api_model or self.id

    @property
    def space(self) -> str:
        """The vector space of an embedding model."""
        return self.vector_space or self.id


class ModelCatalog:
    """The set of models the router may use.

    ::

        catalog = ModelCatalog(
            [
                ModelSpec(id="small", provider="local", price=Pricing(input=0.2, output=0.6), tier=1),
                ModelSpec(id="large", provider="hosted", price=Pricing(input=3, output=15), tier=2),
            ]
        )
    """

    def __init__(self, models: Iterable[ModelSpec] = ()) -> None:
        self._models: dict[str, ModelSpec] = {}
        for model in models:
            self.add(model)

    def add(self, model: ModelSpec) -> ModelSpec:
        """Add a model. A second model with the same id is an error."""
        if model.id in self._models:
            raise ConfigurationError(f"the catalog already has a model with the id {model.id!r}")
        if model.kind == "embedding" and model.dimensions is None:
            raise ConfigurationError(f"embedding model {model.id!r} needs dimensions")
        self._models[model.id] = model
        return model

    def replace(self, model: ModelSpec) -> ModelSpec:
        """Add a model or replace the entry with the same id (a new price, for example)."""
        self._models.pop(model.id, None)
        return self.add(model)

    def remove(self, model_id: str) -> None:
        """Take a model out of the catalog. Unknown ids are ignored."""
        self._models.pop(model_id, None)

    def get(self, model_id: str) -> ModelSpec | None:
        """The model with this id, or ``None``."""
        return self._models.get(model_id)

    def resolve(self, name: str) -> ModelSpec | None:
        """The model a name refers to, or ``None``.

        A name is a model's ``id``, or its provider and the provider's own name for it
        written as ``provider:name``, for example ``anthropic:claude-sonnet-5-5``. The
        second form finds a model only when exactly one entry matches it.
        """
        spec = self._models.get(name)
        if spec is not None:
            return spec
        provider, separator, api_model = name.partition(":")
        if not separator:
            return None
        matches = [
            model
            for model in self._models.values()
            if model.provider == provider and model.name_at_provider == api_model
        ]
        return matches[0] if len(matches) == 1 else None

    def models(self, kind: Literal["chat", "embedding"] | None = None) -> list[ModelSpec]:
        """All models, in the order they were added, optionally of one kind."""
        return [model for model in self._models.values() if kind is None or model.kind == kind]

    def providers(self) -> set[str]:
        """Names of the providers the catalog refers to."""
        return {model.provider for model in self._models.values()}

    def __contains__(self, model_id: object) -> bool:
        return model_id in self._models

    def __iter__(self) -> Iterator[ModelSpec]:
        return iter(self._models.values())

    def __len__(self) -> int:
        return len(self._models)

    @classmethod
    def from_data(cls, models: Iterable[Mapping[str, Any]]) -> ModelCatalog:
        """Build a catalog from plain data, as read from JSON, YAML or TOML."""
        return cls(ModelSpec.model_validate(dict(entry)) for entry in models)

    @classmethod
    def from_file(cls, path: str | Path) -> ModelCatalog:
        """Load a catalog from a ``.json``, ``.toml``, ``.yaml`` or ``.yml`` file.

        The file holds a list of models, or a table with a ``models`` list. YAML needs
        PyYAML to be installed.
        """
        data = load_data_file(path)
        entries = data.get("models") if isinstance(data, Mapping) else data
        if not isinstance(entries, list):
            raise ConfigurationError(f"{path}: expected a list of models or a table with a 'models' list")
        return cls.from_data(entries)


def load_data_file(path: str | Path) -> Any:
    """Read a JSON, TOML or YAML file into plain data."""
    file = Path(path)
    suffix = file.suffix.lower()
    if suffix not in (".json", ".toml", ".yaml", ".yml"):
        raise ConfigurationError(
            f"{path}: unsupported file type {suffix!r} (use .json, .toml, .yaml or .yml)"
        )
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        if suffix == ".json":
            return json.loads(text)
        if suffix == ".toml":
            import tomllib

            return tomllib.loads(text)
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ConfigurationError(
                'reading YAML needs PyYAML: pip install "honeyguide-routing[yaml]"'
            ) from exc
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(str(exc)) from exc
    except ValueError as exc:
        raise ConfigurationError(f"{path} cannot be parsed: {exc}") from exc
