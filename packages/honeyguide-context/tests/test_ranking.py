"""Rank fusion and the coverage reranker."""

from __future__ import annotations

import pytest

from honeyguide.context import Candidate, CoverageReranker, reciprocal_rank_fusion


def test_an_id_found_by_both_searches_beats_one_found_by_a_single_search() -> None:
    fused = reciprocal_rank_fusion({"keyword": ["a", "b", "c"], "vector": ["c", "a", "d"]})
    assert [identifier for identifier, _ in fused] == ["a", "c", "b", "d"]
    scores = dict(fused)
    assert scores["a"] == pytest.approx(1 / 61 + 1 / 62)
    assert scores["d"] == pytest.approx(1 / 63)


def test_fusion_is_deterministic_on_ties() -> None:
    fused = reciprocal_rank_fusion({"keyword": ["b"], "vector": ["a"]})
    assert [identifier for identifier, _ in fused] == ["a", "b"]


def test_weights_scale_a_ranking_and_zero_switches_it_off() -> None:
    rankings = {"keyword": ["k"], "vector": ["v"]}
    assert reciprocal_rank_fusion(rankings, weights={"vector": 2.0})[0][0] == "v"
    assert reciprocal_rank_fusion(rankings, weights={"vector": 0.0}) == [("k", pytest.approx(1 / 61))]


def test_duplicates_inside_one_ranking_count_once() -> None:
    assert reciprocal_rank_fusion({"keyword": ["a", "a", "b"]}, k=1) == [
        ("a", 0.5),
        ("b", pytest.approx(1 / 3)),
    ]


def test_fusion_of_nothing_is_empty() -> None:
    assert reciprocal_rank_fusion({}) == []
    assert reciprocal_rank_fusion({"keyword": []}) == []


async def test_the_coverage_reranker_prefers_candidates_that_cover_the_query() -> None:
    candidates = [
        Candidate(id="partial", content="Leads are assigned weekly.", score=0.9),
        Candidate(
            id="full", content="Enterprise leads from EMEA are assigned to the enterprise team.", score=0.5
        ),
        Candidate(id="title", content="See the table below.", title="EMEA enterprise leads", score=0.1),
        Candidate(id="none", content="The cafeteria serves lunch.", score=1.0),
    ]
    scores = await CoverageReranker().rerank("enterprise leads EMEA", candidates)
    order = [
        candidate.id
        for candidate, _ in sorted(zip(candidates, scores, strict=True), key=lambda pair: -pair[1])
    ]
    assert order == ["full", "title", "partial", "none"]


async def test_the_coverage_reranker_does_not_reward_function_words() -> None:
    candidates = [
        Candidate(id="filler", content="This is what the team does for all of them.", score=1.0),
        Candidate(id="answer", content="Refunds need a finance manager.", score=0.5),
    ]
    scores = await CoverageReranker().rerank("what is the rule for refunds?", candidates)
    assert scores[1] > scores[0]


async def test_the_coverage_reranker_keeps_the_first_stage_order_without_query_words() -> None:
    candidates = [Candidate(id="a", content="x", score=0.2), Candidate(id="b", content="y", score=0.7)]
    assert await CoverageReranker().rerank("...", candidates) == [0.2, 0.7]
    assert await CoverageReranker().rerank("anything", []) == []
