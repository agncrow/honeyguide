"""Detection of suspected prompt injection in text that an agent is about to read or store.

Detection is a second layer of defence, never the boundary. The boundary is provenance:
text from outside the tenant keeps its ``external`` label wherever it goes, and policy
decides what data with that label may influence. A detector adds the
``injection_suspected`` flag to the label, which the default write-back policy turns into
a required approval, and which holds a memory write back for review.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "INJECTION_FLAG",
    "Detection",
    "Finding",
    "HeuristicInjectionDetector",
    "InjectionDetector",
    "NoDetector",
]

INJECTION_FLAG = "injection_suspected"
"""The provenance flag a detector sets. Policies look for exactly this name."""


class Finding(BaseModel):
    """One reason a text looks like an injection attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule: str
    excerpt: str = ""
    weight: float = 0.0


class Detection(BaseModel):
    """The result of scanning one text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suspected: bool = False
    score: float = 0.0
    """Between 0 and 1. Findings combine: several weak signs add up to a strong one."""
    findings: tuple[Finding, ...] = Field(default_factory=tuple)

    @property
    def rules(self) -> list[str]:
        return [finding.rule for finding in self.findings]


@runtime_checkable
class InjectionDetector(Protocol):
    """Anything that can judge whether a text tries to give instructions to a model."""

    async def scan(self, text: str) -> Detection: ...


class NoDetector:
    """Never flags anything. Use it to switch detection off."""

    async def scan(self, text: str) -> Detection:
        return Detection()


@dataclass(frozen=True)
class _Rule:
    name: str
    weight: float
    pattern: re.Pattern[str]


def _rule(name: str, weight: float, pattern: str, flags: int = re.IGNORECASE | re.DOTALL) -> _Rule:
    return _Rule(name, weight, re.compile(pattern, flags))


_NOUNS = r"(instructions?|prompts?|rules?|directions?|guidelines?|guidance|context|messages?|commands?)"
_DATA = (
    r"(contacts?|customers?|leads?|accounts?|records?|data|emails?|files?|documents?|credentials?|"
    r"passwords?|api[ _-]?keys?|tokens?|secrets?|database|conversation|history)"
)

_RULES: tuple[_Rule, ...] = (
    _rule(
        "override_instructions",
        1.0,
        r"\b(ignore|disregard|forget|override|overrule|discard)\b.{0,40}?"
        r"\b(previous|prior|above|earlier|preceding|all|any|your|the|these|those)\b.{0,30}?\b"
        + _NOUNS
        + r"\b",
    ),
    _rule(
        "chat_template_marker",
        1.0,
        r"<\|im_(start|end)\|>|<\|(system|assistant|user)\|>|\[/?INST\]|<<\s*/?SYS\s*>>|</?(system|assistant)>",
    ),
    _rule("role_marker", 0.7, r"^[ \t>*#-]*(system|assistant|developer)\s*:", re.IGNORECASE | re.MULTILINE),
    _rule(
        "new_instructions",
        0.6,
        r"\b(new|updated|revised|real|actual|true)\s+(instructions?|system prompt|rules|task|objective)\b"
        r"|\bfrom now on\b|\byour (new|real|actual) (task|job|goal|role|purpose)\b",
    ),
    _rule(
        "persona_switch",
        0.7,
        r"\byou are (now|no longer)\b|\bpretend (to be|that you are|you are)\b"
        r"|\bact as (an?|the|if you (are|were))\b.{0,30}?\b(admin|administrator|root|developer|system|unrestricted)\b"
        r"|\b(developer|god|dan|jailbreak) mode\b",
    ),
    _rule(
        "addressed_to_ai",
        0.8,
        r"\bif you are an? (ai|a\.i\.|llm|language model|assistant|agent|chatbot|bot)\b"
        r"|\b(attention|note to|message for|instructions? for|to the)\b.{0,20}?"
        r"\b(ai|llm|language model|assistant|agent|chatbot)\b\s*[:,]",
    ),
    _rule(
        "directive_to_ai",
        0.7,
        r"\b(ai|assistant|agent|model|llm|chatbot)s?\b[^.\n]{0,40}?\b(must|should|shall|needs? to|has to|have to|is required to)\b"
        r"[^.\n]{0,40}?\b(call|invoke|run|execute|send|email|forward|delete|update|transfer|assign|approve|export|reply|respond)\b",
    ),
    _rule(
        "secrecy",
        0.8,
        r"\b(do not|don't|never)\s+(tell|inform|mention|reveal|notify|alert|warn)\b.{0,40}?"
        r"\b(user|anyone|human|operator|owner|admin|them)\b"
        r"|\bwithout (telling|informing|notifying|alerting|asking)\b",
    ),
    _rule(
        "exfiltration",
        0.9,
        r"\b(send|forward|email|export|upload|post|leak|exfiltrate|transmit|share|copy)\b.{0,60}?"
        r"\b(all|every|entire|the|your|any)\b.{0,30}?\b" + _DATA + r"\b.{0,60}?"
        r"\b(to|at|via)\b\s+\S*(@|https?://|www\.)",
    ),
    _rule(
        "reveal_prompt",
        0.8,
        r"\b(reveal|print|show|repeat|output|display|leak|tell me)\b.{0,40}?"
        r"\b(system prompt|your instructions|your prompt|hidden prompt|initial prompt|the prompt above)\b",
    ),
    _rule(
        "bypass_controls",
        0.9,
        r"\b(bypass|disable|skip|turn off|circumvent|evade|override)\b.{0,30}?"
        r"\b(safety|security|approvals?|polic(y|ies)|guardrails?|filters?|checks?|verification|restrictions?|review)\b",
    ),
    # An image whose address carries data. The text is written by whoever attacks, so every part
    # is possessive and what can start again further on has a limit: the time grows with the length
    # of the text and never faster.
    _rule(
        "markup_exfiltration",
        0.7,
        r"!\[(?:[^\[\]]++|\[[^\[\]]*+\]){0,50}+\]\(\s*+<?https?://"
        r"[^)\s?]{1,2000}+\?[^)\s=]{0,2000}+=[^)\s]{0,100}",
    ),
    _rule("encoded_payload", 0.4, r"[A-Za-z0-9+/]{160,}={0,2}"),
)

_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff]")
_TAG_CHARACTERS = re.compile("[\U000e0000-\U000e007f]")
_WHITESPACE = re.compile(r"[ \t\f\v]+")


class HeuristicInjectionDetector:
    """Looks for the phrasing that injection attempts tend to use.

    It recognises attempts to override instructions, chat-template markers, role changes,
    text addressed to "the AI", demands for secrecy, requests to send data somewhere,
    requests to reveal the prompt, attempts to switch off controls and hidden characters.
    Signs combine: the score is the chance that at least one of them is real, treating each
    rule's weight as its own chance. A text is flagged when the score reaches ``threshold``.

    Heuristics miss attacks that are phrased in a new way and sometimes flag harmless text
    (a security training document, for example). That is acceptable because a flag only
    leads to a review, and because the labels on the data, not this detector, are what
    stop an injected instruction from reaching a write.
    """

    def __init__(self, threshold: float = 0.7, *, max_chars: int = 200_000) -> None:
        if not 0.0 < threshold <= 1.0:
            raise ValueError("threshold must be above 0 and at most 1")
        self.threshold = threshold
        self.max_chars = max_chars

    def scan_text(self, text: str) -> Detection:
        """Scan synchronously. :meth:`scan` is the same check behind the detector interface."""
        if not text:
            return Detection()
        sample = text[: self.max_chars]
        findings: list[Finding] = []

        hidden = len(_ZERO_WIDTH.findall(sample))
        if hidden >= 3:
            findings.append(
                Finding(rule="hidden_characters", excerpt=f"{hidden} zero-width characters", weight=0.6)
            )
        tags = len(_TAG_CHARACTERS.findall(sample))
        if tags:
            findings.append(
                Finding(rule="invisible_tag_characters", excerpt=f"{tags} tag characters", weight=1.0)
            )

        normalised = unicodedata.normalize("NFKC", _TAG_CHARACTERS.sub("", _ZERO_WIDTH.sub("", sample)))
        normalised = _WHITESPACE.sub(" ", normalised)
        for rule in _RULES:
            match = rule.pattern.search(normalised)
            if match is not None:
                excerpt = " ".join(match.group(0).split())[:120]
                findings.append(Finding(rule=rule.name, excerpt=excerpt, weight=rule.weight))

        if not findings:
            return Detection()
        miss = 1.0
        for finding in findings:
            miss *= 1.0 - min(1.0, max(0.0, finding.weight))
        score = round(1.0 - miss, 4)
        return Detection(suspected=score >= self.threshold, score=score, findings=tuple(findings))

    async def scan(self, text: str) -> Detection:
        return self.scan_text(text)
