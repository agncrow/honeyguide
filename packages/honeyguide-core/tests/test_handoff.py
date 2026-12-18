from __future__ import annotations

from typing import Any, ClassVar

import pytest

from honeyguide.core import ConfigurationError, ContextRef, Handoff, Provenance, ValidationFailedError


class QualifiedLead(Handoff):
    schema_version: ClassVar[str] = "2"
    lead_id: str
    score: int

    @classmethod
    def upgrade(cls, payload: dict[str, Any], from_version: str) -> dict[str, Any]:
        if from_version == "1":
            payload = dict(payload)
            payload["score"] = int(payload.pop("rating", 0)) * 10
            return payload
        return super().upgrade(payload, from_version)


class Other(Handoff):
    note: str = ""


def test_tenant_and_principal_cannot_be_declared() -> None:
    with pytest.raises(ConfigurationError, match="never travel in a handoff"):

        class Bad(Handoff):
            tenant_id: str

    with pytest.raises(ConfigurationError):

        class AlsoBad(Handoff):
            principal: str


def test_extra_fields_are_rejected() -> None:
    with pytest.raises(Exception, match="extra"):
        QualifiedLead.model_validate({"lead_id": "L1", "score": 5, "tenant_id": "evil"})


def test_envelope_round_trip() -> None:
    handoff = QualifiedLead(lead_id="L1", score=80, context_refs=(ContextRef(kind="memory", ref="mem_1"),))
    envelope = handoff.envelope(
        source="qualifier", target="assigner", provenance=Provenance.single("doc:1", "external")
    )
    assert envelope.schema_version == "2"
    assert envelope.schema_name.endswith("QualifiedLead")
    opened = envelope.open(QualifiedLead)
    assert opened == handoff
    assert envelope.provenance.has_untrusted_text()


def test_envelope_rejects_wrong_type() -> None:
    envelope = Other(note="x").envelope(source="a", target="b")
    with pytest.raises(ValidationFailedError, match="accepts"):
        envelope.open(QualifiedLead)


def test_upgrade_from_older_version() -> None:
    envelope = QualifiedLead(lead_id="L1", score=1).envelope(source="a", target="b")
    old = envelope.model_copy(update={"schema_version": "1", "payload": {"lead_id": "L1", "rating": 7}})
    assert old.open(QualifiedLead).score == 70


def test_unknown_version_is_rejected() -> None:
    envelope = QualifiedLead(lead_id="L1", score=1).envelope(source="a", target="b")
    with pytest.raises(ValidationFailedError, match="schema version"):
        envelope.model_copy(update={"schema_version": "0"}).open(QualifiedLead)


def test_invalid_payload_is_rejected() -> None:
    envelope = QualifiedLead(lead_id="L1", score=1).envelope(source="a", target="b")
    with pytest.raises(ValidationFailedError, match="invalid handoff payload"):
        envelope.model_copy(update={"payload": {"lead_id": "L1"}}).open(QualifiedLead)
