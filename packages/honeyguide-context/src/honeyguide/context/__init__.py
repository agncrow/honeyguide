"""Memory and retrieval: what an agent knows at the moment it decides.

:class:`Memory` keeps layered memory on the same database as the journal, assembles
context through one access-filtered pipeline, and stores new memory only through a
governed, attributed write. Every item carries labels that say where it came from and how
far that source can be trusted, and those labels follow the data into any action it
influences.
"""

from .detect import (
    INJECTION_FLAG,
    Detection,
    Finding,
    HeuristicInjectionDetector,
    InjectionDetector,
    NoDetector,
)
from .embeddings import Embedder, GatewayEmbedder, HashingEmbedder, cosine
from .episodes import episode_from_trace
from .governance import (
    DefaultWritePolicy,
    WriteDecision,
    WriteEffect,
    WritePolicy,
    WriteRequest,
    free_text_trust,
)
from .memory import ErasureReport, Memory, MemoryAccessError, MemorySettings
from .playbooks import Playbook, Playbooks
from .ranking import Candidate, CoverageReranker, Reranker, reciprocal_rank_fusion
from .schema import CONTEXT_MIGRATIONS
from .store import ItemStatus, MemoryEvent, MemoryItem, MemoryStore
from .text import Bm25, Chunker, ParagraphChunker, estimate_tokens, tokenize

__version__ = "0.1.2"

__all__ = [
    "CONTEXT_MIGRATIONS",
    "INJECTION_FLAG",
    "Bm25",
    "Candidate",
    "Chunker",
    "CoverageReranker",
    "DefaultWritePolicy",
    "Detection",
    "Embedder",
    "ErasureReport",
    "Finding",
    "GatewayEmbedder",
    "HashingEmbedder",
    "HeuristicInjectionDetector",
    "InjectionDetector",
    "ItemStatus",
    "Memory",
    "MemoryAccessError",
    "MemoryEvent",
    "MemoryItem",
    "MemorySettings",
    "MemoryStore",
    "NoDetector",
    "ParagraphChunker",
    "Playbook",
    "Playbooks",
    "Reranker",
    "WriteDecision",
    "WriteEffect",
    "WritePolicy",
    "WriteRequest",
    "cosine",
    "episode_from_trace",
    "estimate_tokens",
    "free_text_trust",
    "reciprocal_rank_fusion",
    "tokenize",
]
