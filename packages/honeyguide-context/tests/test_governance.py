"""The default memory write policy."""

from __future__ import annotations

from honeyguide.context import (
    DefaultWritePolicy,
    Detection,
    Finding,
    WriteDecision,
    WriteEffect,
    WriteRequest,
    free_text_trust,
)
from honeyguide.core import Scope
from honeyguide.core.memory import MemoryLayer, MemoryWrite
from honeyguide.core.provenance import Label, Provenance, TrustLevel

SCOPE = Scope.system("tenant-a")
EXTERNAL = Provenance.single("crm:Lead/1#Description", TrustLevel.EXTERNAL)
VERIFIED = Provenance.single("crm:Lead/1#Company", TrustLevel.TENANT_VERIFIED)
FLAGGED = Detection(suspected=True, score=1.0, findings=(Finding(rule="override_instructions", weight=1.0),))


def request(
    layer: MemoryLayer = MemoryLayer.SEMANTIC,
    provenance: Provenance = VERIFIED,
    detection: Detection | None = None,
) -> WriteRequest:
    return WriteRequest(
        write=MemoryWrite(layer=layer, content="text"),  # type: ignore[arg-type]
        scope=SCOPE,
        provenance=provenance,
        detection=detection or Detection(),
    )


def test_ordinary_writes_are_accepted() -> None:
    assert DefaultWritePolicy().decide(request()) == WriteDecision.accept()
    assert DefaultWritePolicy().decide(request(provenance=EXTERNAL)).effect is WriteEffect.ACCEPT


def test_flagged_content_is_held_for_review() -> None:
    decision = DefaultWritePolicy().decide(request(detection=FLAGGED))
    assert decision.effect is WriteEffect.QUARANTINE
    assert decision.reasons == ("the content looks like a prompt injection (override_instructions)",)
    assert (
        DefaultWritePolicy(quarantine_flagged=False).decide(request(detection=FLAGGED)).effect
        is WriteEffect.ACCEPT
    )


def test_untrusted_text_can_be_held_for_review() -> None:
    policy = DefaultWritePolicy(quarantine_untrusted=True)
    decision = policy.decide(request(provenance=EXTERNAL))
    assert decision.effect is WriteEffect.QUARANTINE
    assert decision.reasons == ("free text from outside the tenant influenced this content",)
    assert policy.decide(request(provenance=VERIFIED)).effect is WriteEffect.ACCEPT
    assert policy.decide(request(provenance=EXTERNAL.constrained())).effect is WriteEffect.ACCEPT


def test_a_layer_can_have_a_trust_floor() -> None:
    policy = DefaultWritePolicy(min_trust={MemoryLayer.PRECOMPUTED: TrustLevel.TENANT_VERIFIED})
    user = Provenance.single("input", TrustLevel.USER)
    held = policy.decide(request(MemoryLayer.PRECOMPUTED, user))
    assert held.effect is WriteEffect.QUARANTINE
    assert held.reasons == (
        "the precomputed layer needs tenant_verified trust or better, and user free text influenced this content",
    )
    assert policy.decide(request(MemoryLayer.PRECOMPUTED, VERIFIED)).effect is WriteEffect.ACCEPT
    assert policy.decide(request(MemoryLayer.PRECOMPUTED, user.constrained())).effect is WriteEffect.ACCEPT
    assert policy.decide(request(MemoryLayer.SEMANTIC, user)).effect is WriteEffect.ACCEPT


def test_reasons_accumulate() -> None:
    policy = DefaultWritePolicy(quarantine_untrusted=True, min_trust={MemoryLayer.SEMANTIC: TrustLevel.USER})
    decision = policy.decide(request(provenance=EXTERNAL, detection=FLAGGED))
    assert decision.effect is WriteEffect.QUARANTINE
    assert len(decision.reasons) == 3


def test_a_read_only_layer_refuses_writes() -> None:
    policy = DefaultWritePolicy(read_only_layers=(MemoryLayer.PRECOMPUTED,))
    decision = policy.decide(request(MemoryLayer.PRECOMPUTED))
    assert decision.effect is WriteEffect.REJECT
    assert decision.reasons == ("the precomputed layer does not accept writes here",)
    assert policy.decide(request(MemoryLayer.SEMANTIC)).effect is WriteEffect.ACCEPT


def test_free_text_trust_ignores_constrained_labels() -> None:
    assert free_text_trust(Provenance.empty()) is TrustLevel.SYSTEM
    mixed = Provenance(
        labels=(
            Label(source="a", trust=TrustLevel.EXTERNAL, constrained=True),
            Label(source="b", trust=TrustLevel.USER),
            Label(source="c", trust=TrustLevel.TENANT_VERIFIED),
        )
    )
    assert free_text_trust(mixed) is TrustLevel.USER
    assert free_text_trust(mixed.constrained()) is TrustLevel.SYSTEM
