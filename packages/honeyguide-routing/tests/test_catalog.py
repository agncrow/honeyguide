"""The model catalog and its prices."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import TokenUsage
from honeyguide.routing import ModelCatalog, ModelSpec, Pricing


def test_a_price_is_per_million_tokens() -> None:
    price = Pricing(input=2.0, output=10.0)
    assert price.cost(TokenUsage(input_tokens=1_000_000, output_tokens=500_000)) == pytest.approx(7.0)
    assert price.estimate(1_000, 200) == pytest.approx((1_000 * 2.0 + 200 * 10.0) / 1_000_000)


def test_cached_tokens_are_priced_at_their_own_rate() -> None:
    price = Pricing(input=2.0, output=10.0, cache_read=0.2, cache_write=2.5)
    usage = TokenUsage(input_tokens=1_000, output_tokens=100, cache_read_tokens=600, cache_write_tokens=300)
    plain = 1_000 - 600 - 300
    expected = (plain * 2.0 + 600 * 0.2 + 300 * 2.5 + 100 * 10.0) / 1_000_000
    assert price.cost(usage) == pytest.approx(expected)


def test_without_cache_prices_cached_tokens_cost_like_input() -> None:
    price = Pricing(input=2.0, output=10.0)
    cached = TokenUsage(input_tokens=1_000, output_tokens=0, cache_read_tokens=400, cache_write_tokens=100)
    assert price.cost(cached) == pytest.approx(price.cost(TokenUsage(input_tokens=1_000)))


def test_cache_counts_larger_than_the_input_cannot_make_a_price_negative() -> None:
    price = Pricing(input=2.0, output=0.0, cache_read=0.0)
    usage = TokenUsage(input_tokens=100, cache_read_tokens=500, cache_write_tokens=500)
    assert price.cost(usage) == 0.0


def test_a_price_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        Pricing(input=-1.0)


def test_a_model_defaults_to_a_chat_model_named_like_its_id() -> None:
    model = ModelSpec(id="small", provider="local")
    assert model.kind == "chat"
    assert model.name_at_provider == "small"
    assert model.space == "small"
    assert model.tools and model.json_output and model.streaming and model.forced_tool_choice
    assert not model.vision
    assert model.regions == ()
    assert model.privacy == "standard"
    assert model.enabled


def test_the_provider_name_and_vector_space_can_differ_from_the_id() -> None:
    model = ModelSpec(
        id="embed-eu",
        provider="hosted",
        api_model="text-embed-3",
        kind="embedding",
        dimensions=256,
        vector_space="text-embed-3",
    )
    assert model.name_at_provider == "text-embed-3"
    assert model.space == "text-embed-3"


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ModelSpec.model_validate({"id": "small", "provider": "local", "colour": "blue"})


def test_the_catalog_keeps_models_in_order_and_by_kind() -> None:
    catalog = ModelCatalog(
        [
            ModelSpec(id="small", provider="a"),
            ModelSpec(id="embed", provider="b", kind="embedding", dimensions=8),
            ModelSpec(id="large", provider="b"),
        ]
    )
    assert [model.id for model in catalog] == ["small", "embed", "large"]
    assert [model.id for model in catalog.models("chat")] == ["small", "large"]
    assert [model.id for model in catalog.models("embedding")] == ["embed"]
    assert catalog.providers() == {"a", "b"}
    assert len(catalog) == 3
    assert "small" in catalog
    assert "missing" not in catalog
    assert catalog.get("missing") is None


def test_two_models_cannot_share_an_id() -> None:
    catalog = ModelCatalog([ModelSpec(id="small", provider="a")])
    with pytest.raises(ConfigurationError, match="already has a model"):
        catalog.add(ModelSpec(id="small", provider="b"))


def test_replace_changes_an_entry_and_remove_deletes_it() -> None:
    catalog = ModelCatalog([ModelSpec(id="small", provider="a")])
    catalog.replace(ModelSpec(id="small", provider="a", price=Pricing(input=1.0)))
    found = catalog.get("small")
    assert found is not None
    assert found.price.input == 1.0
    catalog.remove("small")
    catalog.remove("small")
    assert len(catalog) == 0


def test_an_embedding_model_needs_dimensions() -> None:
    with pytest.raises(ConfigurationError, match="needs dimensions"):
        ModelCatalog([ModelSpec(id="embed", provider="a", kind="embedding")])


MODELS = [
    {"id": "small", "provider": "local", "price": {"input": 0.2, "output": 0.8}, "tier": 1},
    {"id": "large", "provider": "hosted", "regions": ["eu"], "privacy": "zero_retention"},
]


def test_a_catalog_can_be_built_from_plain_data() -> None:
    catalog = ModelCatalog.from_data(MODELS)
    large = catalog.get("large")
    assert large is not None
    assert large.regions == ("eu",)
    assert large.privacy == "zero_retention"


def test_a_catalog_loads_from_json_toml_and_yaml(tmp_path: Path) -> None:
    as_json = tmp_path / "models.json"
    as_json.write_text(json.dumps(MODELS))
    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(json.dumps({"models": MODELS}))
    as_toml = tmp_path / "models.toml"
    as_toml.write_text(
        """
[[models]]
id = "small"
provider = "local"
tier = 1
[models.price]
input = 0.2
output = 0.8

[[models]]
id = "large"
provider = "hosted"
regions = ["eu"]
privacy = "zero_retention"
"""
    )
    as_yaml = tmp_path / "models.yaml"
    as_yaml.write_text(
        """
models:
  - id: small
    provider: local
    tier: 1
    price: {input: 0.2, output: 0.8}
  - id: large
    provider: hosted
    regions: [eu]
    privacy: zero_retention
"""
    )
    expected = [model.model_dump() for model in ModelCatalog.from_data(MODELS)]
    for path in (as_json, wrapped, as_toml, as_yaml):
        assert [model.model_dump() for model in ModelCatalog.from_file(path)] == expected, path.name


def test_a_file_that_holds_no_list_of_models_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"small": {}}))
    with pytest.raises(ConfigurationError, match="expected a list of models"):
        ModelCatalog.from_file(path)
    other = tmp_path / "models.ini"
    other.write_text("")
    with pytest.raises(ConfigurationError, match="unsupported file type"):
        ModelCatalog.from_file(other)
