from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from honeyguide.core.provenance import Label, Labeled, Provenance, TrustLevel

labels = st.builds(
    Label,
    source=st.sampled_from(["doc:1", "doc:2", "crm:Lead/1#Description", "tool:search", "user:input"]),
    trust=st.sampled_from(list(TrustLevel)),
    constrained=st.booleans(),
)
provenances = st.lists(labels, max_size=5).map(lambda items: Provenance(labels=tuple(items)))


def test_empty_provenance_is_fully_trusted() -> None:
    empty = Provenance.empty()
    assert not empty
    assert empty.min_trust is TrustLevel.SYSTEM
    assert not empty.has_untrusted_text()


def test_min_trust_and_queries() -> None:
    p = Provenance.single("doc:1", "external") | Provenance.single(
        "crm:Lead/1#OwnerId", TrustLevel.TENANT_VERIFIED
    )
    assert p.min_trust is TrustLevel.EXTERNAL
    assert p.has(TrustLevel.EXTERNAL)
    assert p.has("tenant_verified")
    assert not p.has(TrustLevel.USER)
    assert p.has_untrusted_text()
    assert set(p.sources) == {"doc:1", "crm:Lead/1#OwnerId"}


def test_constrained_external_is_not_untrusted_text() -> None:
    p = Provenance.single("doc:1", "external").constrained()
    assert p.has(TrustLevel.EXTERNAL, constrained=True)
    assert not p.has_untrusted_text()
    # adding raw external text brings the flag back
    assert (p | Provenance.single("doc:2", "external")).has_untrusted_text()


def test_flags() -> None:
    p = Provenance.single("doc:1", "external").flagged("injection_suspected")
    assert p.has_flag("injection_suspected")
    assert p.summary()["flags"] == ["injection_suspected"]


def test_serialization_round_trip_is_stable() -> None:
    p = Provenance(
        labels=(Label(source="b", trust=TrustLevel.USER), Label(source="a", trust=TrustLevel.EXTERNAL))
    )
    dumped = p.model_dump(mode="json")
    assert [label["source"] for label in dumped["labels"]] == ["a", "b"]
    assert Provenance.model_validate(dumped) == p
    assert (
        Provenance.model_validate({"labels": [{"source": "a", "trust": "external"}]}).min_trust
        is TrustLevel.EXTERNAL
    )


@given(provenances, provenances)
def test_union_is_commutative_and_idempotent(a: Provenance, b: Provenance) -> None:
    assert a | b == b | a
    assert a | a == a
    assert (a | b).min_trust == min(a.min_trust, b.min_trust)


@given(provenances, provenances, provenances)
def test_union_is_associative(a: Provenance, b: Provenance, c: Provenance) -> None:
    assert (a | b) | c == a | (b | c)


@given(provenances, provenances)
def test_union_never_raises_trust(a: Provenance, b: Provenance) -> None:
    merged = Provenance.merge(a, b)
    assert merged.min_trust <= a.min_trust
    assert set(a.labels) <= set(merged.labels)


def test_labeled_map_keeps_provenance() -> None:
    value = Labeled[str](value="acme", provenance=Provenance.single("doc:1", "external"))
    derived = value.map(len(value.value))
    assert derived.value == 4
    assert derived.provenance == value.provenance
