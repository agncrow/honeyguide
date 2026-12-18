"""Tokens, chunks, BM25 and near-duplicate detection."""

from __future__ import annotations

import pytest

from honeyguide.context.text import (
    FUNCTION_WORDS,
    Bm25,
    ParagraphChunker,
    content_words,
    estimate_tokens,
    jaccard,
    shingles,
    tokenize,
)


def test_tokenize_lowercases_and_splits_on_punctuation_and_underscores() -> None:
    assert tokenize("Hello, World! snake_case x2 café") == ["hello", "world", "snake", "case", "x2", "café"]


def test_tokenize_of_nothing_is_empty() -> None:
    assert tokenize("") == []
    assert tokenize(" \n\t ...") == []


def test_content_words_drops_function_words() -> None:
    assert content_words(tokenize("Who gets a large lead from EMEA?")) == ["gets", "large", "lead", "emea"]
    assert {"the", "a", "from", "who", "is"} <= FUNCTION_WORDS


def test_content_words_keeps_a_text_made_only_of_function_words() -> None:
    assert content_words(tokenize("To be or not to be")) == ["to", "be", "or", "not", "to", "be"]
    assert content_words([]) == []


def test_content_words_with_another_list_or_none() -> None:
    tokens = tokenize("wer bekommt den Lead")
    assert content_words(tokens, frozenset({"wer", "den"})) == ["bekommt", "lead"]
    assert content_words(tokenize("the lead"), frozenset()) == ["the", "lead"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("", 0), ("a", 1), ("abcd", 1), ("abcde", 2), ("x" * 400, 100), ("x" * 401, 101)],
)
def test_estimate_tokens_is_one_per_four_characters_rounded_up(text: str, expected: int) -> None:
    assert estimate_tokens(text) == expected


def test_short_text_is_one_chunk() -> None:
    assert ParagraphChunker(50).split("One paragraph.\n\nAnother one.") == ["One paragraph.\n\nAnother one."]


def test_paragraphs_are_packed_up_to_the_limit_and_never_split() -> None:
    first, second, third = "a" * 80, "b" * 80, "c" * 80  # 20 tokens each
    chunks = ParagraphChunker(45).split(f"{first}\n\n{second}\n\n{third}")
    assert chunks == [f"{first}\n\n{second}", third]


def test_a_heading_stays_with_the_paragraph_after_it() -> None:
    body = "word " * 30  # 38 tokens
    chunks = ParagraphChunker(45).split(f"{body}\n\n## Refunds\n\n{body}")
    assert len(chunks) == 2
    assert chunks[1].startswith("## Refunds\n\n")


def test_a_trailing_heading_is_kept() -> None:
    assert ParagraphChunker(50).split("Text.\n\n## The end") == ["Text.\n\n## The end"]


def test_a_long_paragraph_is_split_at_sentence_ends() -> None:
    sentence = "This sentence has exactly eight words in it."
    paragraph = " ".join([sentence] * 10)
    chunks = ParagraphChunker(30).split(paragraph)
    assert len(chunks) > 1
    assert all(estimate_tokens(chunk) <= 30 for chunk in chunks)
    assert all(chunk.endswith(".") for chunk in chunks)
    assert " ".join(chunks) == paragraph


def test_a_long_sentence_is_split_between_words() -> None:
    sentence = " ".join(f"word{i}" for i in range(200))
    chunks = ParagraphChunker(20).split(sentence)
    assert all(estimate_tokens(chunk) <= 20 for chunk in chunks)
    assert " ".join(chunks) == sentence


def test_a_single_huge_word_is_cut_by_characters() -> None:
    blob = "A" * 1000
    chunks = ParagraphChunker(25).split(blob)
    assert all(estimate_tokens(chunk) <= 25 for chunk in chunks)
    assert "".join(chunks) == blob


def test_chunking_empty_text_gives_nothing() -> None:
    assert ParagraphChunker().split("") == []
    assert ParagraphChunker().split("\n\n  \n") == []


def test_chunking_is_deterministic() -> None:
    text = "\n\n".join(f"Paragraph {i}. " + "filler words here. " * 12 for i in range(12))
    assert ParagraphChunker(60).split(text) == ParagraphChunker(60).split(text)


def test_a_chunker_needs_a_positive_limit() -> None:
    with pytest.raises(ValueError, match="max_tokens"):
        ParagraphChunker(0)


def test_a_custom_token_counter_drives_the_limit() -> None:
    chunks = ParagraphChunker(3, counter=lambda text: len(text.split())).split(
        "one two three four five six seven"
    )
    assert chunks == ["one two three", "four five six", "seven"]


def test_bm25_scores_only_documents_that_share_a_term() -> None:
    documents = [tokenize("refunds within fourteen days"), tokenize("leads go to the enterprise team"), []]
    scores = Bm25(documents).scores(tokenize("enterprise leads"))
    assert scores[0] == 0.0
    assert scores[1] > 0.0
    assert scores[2] == 0.0


def test_bm25_prefers_rare_terms_and_more_matches() -> None:
    documents = [
        tokenize("the lead is new"),
        tokenize("the lead is from emea"),
        tokenize("the weather is fine"),
        tokenize("the lead the lead the lead"),
    ]
    bm25 = Bm25(documents)
    rare = bm25.scores(["emea"])
    assert rare[1] > 0.0 and rare[0] == rare[2] == rare[3] == 0.0
    both = bm25.scores(["lead", "emea"])
    assert both[1] > both[0]


def test_bm25_repeated_query_terms_count_once() -> None:
    documents = [tokenize("alpha beta"), tokenize("alpha gamma")]
    assert Bm25(documents).scores(["alpha", "alpha"]) == Bm25(documents).scores(["alpha"])


def test_bm25_with_no_documents_or_no_terms() -> None:
    assert Bm25([]).scores(["x"]) == []
    assert Bm25([["a"]]).scores([]) == [0.0]


def test_jaccard_of_shingles() -> None:
    left = shingles(tokenize("the quick brown fox jumps over the lazy dog"))
    same = shingles(tokenize("The quick brown fox jumps over the lazy dog!"))
    other = shingles(tokenize("an entirely different sentence about something else"))
    assert jaccard(left, same) == 1.0
    assert jaccard(left, other) == 0.0
    near = shingles(tokenize("the quick brown fox jumps over the lazy cat"))
    assert 0.5 < jaccard(left, near) < 1.0


def test_shingles_of_short_and_empty_text() -> None:
    assert shingles(["one", "two"]) == frozenset({("one", "two")})
    assert shingles([]) == frozenset()
    assert jaccard(frozenset(), shingles(["a"])) == 0.0
