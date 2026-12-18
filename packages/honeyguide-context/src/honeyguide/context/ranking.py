"""Combining and reordering search results.

Keyword search and vector search each return their own ranked list. Reciprocal rank
fusion merges them without having to compare their scores, which are on different
scales. A reranker may then reorder the merged candidates with a more careful (and more
expensive) judgement.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from .text import content_words, tokenize

__all__ = ["Candidate", "CoverageReranker", "Reranker", "reciprocal_rank_fusion"]


def reciprocal_rank_fusion(
    rankings: Mapping[str, Sequence[str]], *, k: int = 60, weights: Mapping[str, float] | None = None
) -> list[tuple[str, float]]:
    """Merge ranked lists of ids into one list, best first.

    An id scores ``weight / (k + rank)`` for every list it appears in, with ranks starting
    at 1. ``k`` damps the difference between neighbouring ranks: the default of 60 is the
    value from the original paper and works well without tuning. Ties are broken by id so
    the result is deterministic.
    """
    scores: dict[str, float] = {}
    for name, ranked in rankings.items():
        weight = 1.0 if weights is None else float(weights.get(name, 1.0))
        if weight <= 0.0:
            continue
        seen: set[str] = set()
        rank = 0
        for identifier in ranked:
            if identifier in seen:
                continue
            seen.add(identifier)
            rank += 1
            scores[identifier] = scores.get(identifier, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


class Candidate(BaseModel):
    """A retrieved piece of text offered to a reranker."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    content: str
    title: str = ""
    score: float = 0.0
    """The fused score from the first stage."""


@runtime_checkable
class Reranker(Protocol):
    """Gives each candidate a new score for the query. Higher is better."""

    async def rerank(self, query: str, candidates: Sequence[Candidate]) -> list[float]:
        """Return one score per candidate, in the same order."""
        ...


class CoverageReranker:
    """Prefers candidates that cover more of the query's distinct words.

    The score is the share of query words found in the candidate, with words in the title
    counted too, plus a small part of the first-stage score to keep its order among
    candidates that cover the query equally. Function words in the query do not count. It
    needs no model. Use a model-based reranker when ranking quality matters more than
    latency.
    """

    def __init__(self, *, first_stage_weight: float = 0.2) -> None:
        self.first_stage_weight = first_stage_weight

    async def rerank(self, query: str, candidates: Sequence[Candidate]) -> list[float]:
        terms = set(content_words(tokenize(query)))
        if not terms:
            return [candidate.score for candidate in candidates]
        top = max((candidate.score for candidate in candidates), default=0.0)
        scores: list[float] = []
        for candidate in candidates:
            words = set(tokenize(f"{candidate.title} {candidate.content}"))
            coverage = len(terms & words) / len(terms)
            first_stage = candidate.score / top if top > 0.0 else 0.0
            scores.append(coverage + self.first_stage_weight * first_stage)
        return scores
