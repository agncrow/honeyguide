"""Text helpers for retrieval: tokens, chunks, BM25 and near-duplicate detection.

Everything here is deterministic and has no dependencies, so the same text always gives
the same chunks and the same scores on every machine.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import Protocol, runtime_checkable

__all__ = [
    "FUNCTION_WORDS",
    "Bm25",
    "Chunker",
    "ParagraphChunker",
    "TokenCounter",
    "content_words",
    "estimate_tokens",
    "jaccard",
    "shingles",
    "tokenize",
]

TokenCounter = Callable[[str], int]

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_PARAGRAPH = re.compile(r"\n[ \t]*\n+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")


def tokenize(text: str) -> list[str]:
    """Split text into lower-case word tokens. Punctuation and underscores separate words."""
    return _WORD.findall(text.lower())


# Words that say nothing about a text's subject. Leaving them out keeps two unrelated
# texts from looking alike just because both contain "the" and "is".
FUNCTION_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "of",
        "at",
        "by",
        "for",
        "with",
        "about",
        "to",
        "from",
        "in",
        "on",
        "into",
        "onto",
        "over",
        "under",
        "up",
        "down",
        "out",
        "off",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "am",
        "do",
        "does",
        "did",
        "done",
        "have",
        "has",
        "had",
        "having",
        "will",
        "would",
        "can",
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "as",
        "than",
        "then",
        "so",
        "such",
        "not",
        "no",
        "nor",
        "only",
        "own",
        "same",
        "too",
        "very",
        "just",
        "also",
        "there",
        "here",
        "i",
        "you",
        "he",
        "she",
        "we",
        "they",
        "them",
        "their",
        "our",
        "your",
        "my",
        "me",
        "him",
        "her",
        "us",
        "who",
        "whom",
        "whose",
        "which",
        "what",
        "when",
        "where",
        "why",
        "how",
        "any",
        "all",
        "each",
        "every",
        "some",
        "more",
        "most",
        "other",
        "both",
        "few",
        "many",
        "much",
        "get",
        "got",
    }
)
"""English function words that keyword queries and the hashing embedder ignore."""


def content_words(tokens: Sequence[str], ignore: frozenset[str] = FUNCTION_WORDS) -> list[str]:
    """Drop the words in ``ignore`` from ``tokens``.

    When nothing else is left, the tokens come back unchanged, so a query made only of
    function words still searches for something.
    """
    kept = [token for token in tokens if token not in ignore]
    return kept or list(tokens)


def estimate_tokens(text: str) -> int:
    """Estimate the number of model tokens in ``text`` as one token per four characters.

    The estimate is deliberately simple and model-neutral. Pass your own counter to
    :class:`~honeyguide.context.Memory` when a budget has to match one tokenizer exactly.
    """
    if not text:
        return 0
    return max(1, -(-len(text) // 4))


@runtime_checkable
class Chunker(Protocol):
    """Splits a document into the pieces that are indexed and retrieved."""

    def split(self, text: str) -> list[str]:
        """Return the chunks of ``text`` in order. Every chunk is non-empty."""
        ...


class ParagraphChunker:
    """Packs whole paragraphs into chunks of at most ``max_tokens``.

    A heading stays with the paragraph that follows it. A paragraph that is too long on its
    own is split at sentence ends, and a sentence that is still too long is split between
    words.
    """

    def __init__(self, max_tokens: int = 200, *, counter: TokenCounter = estimate_tokens) -> None:
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        self.max_tokens = max_tokens
        self._count = counter

    def split(self, text: str) -> list[str]:
        paragraphs = self._paragraphs(text)
        chunks: list[str] = []
        current: list[str] = []
        size = 0
        for paragraph in paragraphs:
            tokens = self._count(paragraph)
            if tokens > self.max_tokens:
                if current:
                    chunks.append("\n\n".join(current))
                    current, size = [], 0
                chunks.extend(self._split_long(paragraph))
                continue
            if current and size + tokens > self.max_tokens:
                chunks.append("\n\n".join(current))
                current, size = [], 0
            current.append(paragraph)
            size += tokens
        if current:
            chunks.append("\n\n".join(current))
        return chunks

    def _paragraphs(self, text: str) -> list[str]:
        raw = [part.strip() for part in _PARAGRAPH.split(text.replace("\r\n", "\n")) if part.strip()]
        merged: list[str] = []
        pending_heading: str | None = None
        for part in raw:
            if pending_heading is not None:
                part = f"{pending_heading}\n\n{part}"
                pending_heading = None
            if _HEADING.match(part) and "\n" not in part:
                pending_heading = part
                continue
            merged.append(part)
        if pending_heading is not None:
            merged.append(pending_heading)
        return merged

    def _split_long(self, paragraph: str) -> list[str]:
        pieces: list[str] = []
        current: list[str] = []
        size = 0
        for sentence in _SENTENCE.split(paragraph):
            sentence = sentence.strip()
            if not sentence:
                continue
            tokens = self._count(sentence)
            if tokens > self.max_tokens:
                if current:
                    pieces.append(" ".join(current))
                    current, size = [], 0
                pieces.extend(self._split_words(sentence))
                continue
            if current and size + tokens > self.max_tokens:
                pieces.append(" ".join(current))
                current, size = [], 0
            current.append(sentence)
            size += tokens
        if current:
            pieces.append(" ".join(current))
        return pieces

    def _split_words(self, sentence: str) -> list[str]:
        pieces: list[str] = []
        current: list[str] = []
        for word in sentence.split():
            candidate = " ".join([*current, word])
            if current and self._count(candidate) > self.max_tokens:
                pieces.append(" ".join(current))
                current = [word]
            else:
                current.append(word)
        if current:
            pieces.append(" ".join(current))
        # A single "word" can still be too long (a base64 blob, a minified line): cut it by characters.
        final: list[str] = []
        for piece in pieces:
            if self._count(piece) <= self.max_tokens:
                final.append(piece)
                continue
            width = max(1, self.max_tokens * 4)
            final.extend(piece[start : start + width] for start in range(0, len(piece), width))
        return final


class Bm25:
    """Okapi BM25 over a small set of tokenized documents.

    Used where the database has no full-text index of its own (SQLite) and for playbooks,
    which live in the process.
    """

    def __init__(self, documents: Sequence[Sequence[str]], *, k1: float = 1.2, b: float = 0.75) -> None:
        self._k1 = k1
        self._b = b
        self._frequencies = [Counter(document) for document in documents]
        self._lengths = [len(document) for document in documents]
        self._average = (sum(self._lengths) / len(self._lengths)) if self._lengths else 0.0
        self._document_frequency: Counter[str] = Counter()
        for frequencies in self._frequencies:
            self._document_frequency.update(frequencies.keys())

    def scores(self, terms: Iterable[str]) -> list[float]:
        """Score every document against the query terms. A document with no query term scores 0."""
        unique = list(dict.fromkeys(terms))
        count = len(self._frequencies)
        scores = [0.0] * count
        if not unique or not count:
            return scores
        for term in unique:
            matching = self._document_frequency.get(term, 0)
            if not matching:
                continue
            idf = math.log(1.0 + (count - matching + 0.5) / (matching + 0.5))
            for index, frequencies in enumerate(self._frequencies):
                frequency = frequencies.get(term, 0)
                if not frequency:
                    continue
                norm = (
                    1.0 - self._b + self._b * (self._lengths[index] / self._average if self._average else 1.0)
                )
                scores[index] += idf * (frequency * (self._k1 + 1.0)) / (frequency + self._k1 * norm)
        return scores


def shingles(tokens: Sequence[str], size: int = 3) -> frozenset[tuple[str, ...]]:
    """The set of ``size``-word windows of a token list. Short texts give one shingle."""
    if len(tokens) <= size:
        return frozenset({tuple(tokens)}) if tokens else frozenset()
    return frozenset(tuple(tokens[index : index + size]) for index in range(len(tokens) - size + 1))


def jaccard(left: frozenset[tuple[str, ...]], right: frozenset[tuple[str, ...]]) -> float:
    """Overlap of two shingle sets, from 0 (nothing shared) to 1 (identical)."""
    if not left or not right:
        return 0.0
    shared = len(left & right)
    return shared / (len(left) + len(right) - shared)
