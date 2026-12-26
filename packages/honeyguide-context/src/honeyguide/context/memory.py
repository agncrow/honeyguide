"""Memory: one pipeline that assembles context, and one governed path that stores it.

::

    memory = Memory(db, connectors={"crm": crm}, playbooks=Playbooks.from_directory("playbooks"))
    await memory.migrate()
    runtime = Runtime(db, memory=memory, ...)

Reading (:meth:`Memory.assemble`, reached from a node through ``ctx.retrieve``) always
runs in the same order:

1. start from the authenticated scope: tenant, principal and account;
2. apply the access filter inside the search statements, so nothing the caller may not
   read is ever ranked;
3. search by keyword and by embedding, and merge the two rankings;
4. rerank, remove duplicates and near-duplicates;
5. add the live lookups the query asked for;
6. trim to the token budget;
7. return every surviving item with its source, age and provenance labels.

Writing (:meth:`Memory.remember`, reached through ``ctx.remember``) treats the write as a
proposal: it is validated, scanned, decided by a deterministic policy, attributed, stored
as a new version and never applied twice for the same origin.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import clean_text, to_json
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import Connector, Record
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError, HoneyguideError, NotFoundError, ValidationFailedError
from honeyguide.core.ids import new_id, stable_id
from honeyguide.core.memory import (
    ContextBundle,
    ContextItem,
    ContextQuery,
    LookupSpec,
    MemoryLayer,
    MemoryWrite,
    MemoryWriteResult,
)
from honeyguide.core.provenance import Label, Provenance, TrustLevel
from honeyguide.core.scope import Scope
from honeyguide.core.trace import Trace

from .detect import INJECTION_FLAG, Detection, HeuristicInjectionDetector, InjectionDetector
from .embeddings import Embedder, HashingEmbedder
from .episodes import episode_from_trace
from .governance import DefaultWritePolicy, WriteEffect, WritePolicy, WriteRequest
from .playbooks import Playbook, Playbooks
from .ranking import Candidate, Reranker, reciprocal_rank_fusion
from .store import (
    Chunk,
    ItemStatus,
    MemoryEvent,
    MemoryItem,
    MemoryStore,
    Visibility,
    chunk_id,
    item_id_of,
)
from .text import (
    FUNCTION_WORDS,
    Chunker,
    ParagraphChunker,
    TokenCounter,
    estimate_tokens,
    jaccard,
    shingles,
    tokenize,
)

__all__ = ["ErasureReport", "Memory", "MemoryAccessError", "MemorySettings"]

REVIEWED_FLAG = "reviewed"
_STORED_LAYERS = (MemoryLayer.EPISODIC, MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED)
_IDENTITY = re.compile(r"(user|role|group):\S+")
_FILTER_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_RESERVED_FILTERS = ("key", "source")


class MemoryAccessError(HoneyguideError):
    """The caller may not do this with memory (wrong account, missing role, own item)."""


class MemorySettings(BaseModel):
    """Tuning for :class:`Memory`. The defaults suit development and small tenants."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_content_chars: int = Field(default=200_000, ge=1)
    """Longest content one write may carry."""
    max_metadata_chars: int = Field(default=16_000, ge=0)
    """Largest metadata one write may carry, as JSON."""
    chunk_tokens: int = Field(default=200, ge=1)
    """Target size of an indexed chunk."""
    candidates: int = Field(default=40, ge=1)
    """How many results each search contributes before the rankings are merged."""
    rrf_k: int = Field(default=60, ge=1)
    """The constant of reciprocal rank fusion."""
    keyword_weight: float = Field(default=1.0, ge=0.0)
    """Weight of the keyword ranking in the merge. 0 switches keyword search off."""
    vector_weight: float = Field(default=1.0, ge=0.0)
    """Weight of the vector ranking in the merge. 0 switches vector search off."""
    procedural_weight: float = Field(default=1.0, ge=0.0)
    """Weight of the playbook ranking in the merge."""
    min_similarity: float = Field(default=0.15, ge=0.0, le=1.0)
    """Vector search ignores chunks whose cosine similarity to the query is not above this."""
    max_chunks_per_item: int = Field(default=3, ge=1)
    """At most this many chunks of one item appear in one bundle."""
    near_duplicate: float = Field(default=0.9, ge=0.0, le=1.0)
    """Chunks whose wording overlaps at least this much count as duplicates. 0 switches the check off."""
    fts_config: str = "simple"
    """Postgres text search configuration, for example ``english`` to get stemming."""
    ignore_words: frozenset[str] | None = None
    """Words a keyword query ignores. ``None`` means the built-in English function words
    (:data:`~honeyguide.context.text.FUNCTION_WORDS`); an empty set keeps every word."""
    vector_backend: Literal["auto", "pgvector", "python"] = "auto"
    """``auto`` uses pgvector when the database has it. ``pgvector`` fails without it. ``python`` never uses it."""
    retention: dict[MemoryLayer, float] = Field(default_factory=dict)
    """Default time to live per layer, in seconds, for writes that do not set their own."""
    admin_roles: tuple[str, ...] = ("memory_admin",)
    """Roles that may review, revert, forget, erase and inspect memory."""
    allow_self_review: bool = False
    """Whether the principal that wrote an item may review it."""
    scan_on_read: bool = True
    """Run the injection detector on retrieved text as well, not only on writes."""
    drop_flagged: bool = False
    """Leave flagged text out of the bundle instead of returning it with the flag."""
    writer_trust: TrustLevel = TrustLevel.TENANT_VERIFIED
    """The most trust an item written by a run can have, whatever the data behind it."""


class ErasureReport(BaseModel):
    """What an erasure removed. It holds a hash of the subject, never the subject itself."""

    model_config = ConfigDict(extra="forbid")

    id: str
    subject_hash: str
    items: int
    chunks: int
    requested_by: str
    reason: str = ""
    erased_at: float


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def subject_hash(tenant_id: str, subject_id: str) -> str:
    """The value the erasure log stores in place of the subject's identifier."""
    return _sha256(f"{tenant_id}\x1f{clean_text(subject_id)}")


def _optional(text: str | None) -> str | None:
    return None if text is None else clean_text(text)


def _as_stored(write: MemoryWrite) -> MemoryWrite:
    """``write`` with the text that the database will hold, so hashes and comparisons are about that text."""
    return write.model_copy(
        update={
            "content": clean_text(write.content),
            "key": _optional(write.key),
            "title": clean_text(write.title),
            "source": clean_text(write.source),
            "account_id": _optional(write.account_id),
            "subject_id": _optional(write.subject_id),
            "acl": tuple(clean_text(identity) for identity in write.acl),
        }
    )


def _of_account(versions: Sequence[MemoryItem], account_id: str | None) -> list[MemoryItem]:
    """The versions that one account has under a key. Each account has its own, and so does the whole tenant."""
    return [item for item in versions if item.account_id == account_id]


def _render_value(value: Any) -> str:
    if value is None:
        return "(empty)"
    if isinstance(value, str):
        return value
    return to_json(value)


class Memory:
    """Layered agent memory on one database. Implements :class:`~honeyguide.core.ContextProvider`."""

    def __init__(
        self,
        db: Database,
        *,
        embedder: Embedder | None = None,
        connectors: Mapping[str, Connector] | None = None,
        playbooks: Playbooks | None = None,
        detector: InjectionDetector | None = None,
        reranker: Reranker | None = None,
        policy: WritePolicy | None = None,
        chunker: Chunker | None = None,
        clock: Clock | None = None,
        settings: MemorySettings | None = None,
        token_counter: TokenCounter | None = None,
    ) -> None:
        self.db = db
        self.clock: Clock = clock or SystemClock()
        self.settings = settings or MemorySettings()
        self.embedder: Embedder = embedder or HashingEmbedder()
        self.connectors: dict[str, Connector] = dict(connectors or {})
        self.playbooks = playbooks if playbooks is not None else Playbooks()
        self.detector: InjectionDetector = detector or HeuristicInjectionDetector()
        self.reranker = reranker
        self.policy: WritePolicy = policy or DefaultWritePolicy()
        self._count: TokenCounter = token_counter or estimate_tokens
        self.chunker: Chunker = chunker or ParagraphChunker(self.settings.chunk_tokens, counter=self._count)
        self.store = MemoryStore(
            db,
            self.clock,
            fts_config=self.settings.fts_config,
            vector_backend=self.settings.vector_backend,
            ignore_words=FUNCTION_WORDS if self.settings.ignore_words is None else self.settings.ignore_words,
        )

    # -- setup ----------------------------------------------------------------------------------

    async def migrate(self) -> None:
        """Create or upgrade the memory tables. Safe to call from several processes at once."""
        await self.store.migrate()

    async def create_vector_index(self, *, m: int = 16, ef_construction: int = 64) -> str:
        """Create an approximate index for the current embedder's vectors (Postgres with pgvector 0.8+)."""
        return await self.store.create_vector_index(
            self.embedder.dimensions, m=m, ef_construction=ef_construction
        )

    # -- helpers --------------------------------------------------------------------------------

    def _is_admin(self, scope: Scope) -> bool:
        return any(role in self.settings.admin_roles for role in scope.principal.roles)

    def _require_admin(self, scope: Scope, what: str) -> None:
        if not self._is_admin(scope):
            roles = " or ".join(self.settings.admin_roles) or "(none configured)"
            raise MemoryAccessError(f"{what} needs the role {roles}")

    @staticmethod
    def _account(scope: Scope, requested: str | None) -> str | None:
        if scope.account_id is not None and requested is not None and requested != scope.account_id:
            raise MemoryAccessError(
                f"this scope is limited to account {scope.account_id!r}; it cannot use account {requested!r}"
            )
        return requested if requested is not None else scope.account_id

    async def _lock(self, tenant: str, layer: MemoryLayer, name: str) -> None:
        """Keep others from changing the versions of one item until the transaction ends."""
        await self.db.advisory_lock(f"honeyguide.memory.key:{tenant}:{layer.value}:{name}")

    async def _get_locked(self, tenant: str, item_id: str) -> MemoryItem:
        """An item to change. What a write, a review or a deletion did meanwhile has been read."""
        item = await self.store.get(tenant, item_id_of(item_id))
        if item is not None:
            await self._lock(tenant, item.layer, item.key or item.id)
            item = await self.store.get(tenant, item.id)
        if item is None:
            raise NotFoundError(f"no memory item {item_id!r}")
        return item

    # -- reading --------------------------------------------------------------------------------

    async def assemble(self, query: ContextQuery, *, scope: Scope) -> ContextBundle:
        """Assemble context for one model call, applying access filters before retrieval."""
        settings = self.settings
        now = self.clock.now()
        account_id = self._account(scope, query.account_id)
        text = query.text.strip()

        filters = dict(query.filters)
        key = filters.pop("key", None)
        source = filters.pop("source", None)
        for name in filters:
            if not _FILTER_NAME.match(name):
                raise ValidationFailedError(f"invalid filter name {name!r}", errors=[name])

        stored_layers = tuple(layer.value for layer in query.layers if layer in _STORED_LAYERS)
        limit = max(settings.candidates, query.top_k * 4)
        visibility = Visibility(
            tenant_id=scope.tenant_id,
            identities=scope.principal.identities(),
            layers=stored_layers,
            now=now,
            account_id=account_id,
            subject_id=query.subject_id,
            min_trust=None if query.min_trust is None else int(query.min_trust),
            include_stale=query.include_stale,
            key=key,
            source=source,
            metadata=tuple(sorted(filters.items())),
        )

        query_vector: list[float] | None = None
        if text and stored_layers and settings.vector_weight > 0.0:
            query_vector = (await self.embedder.embed([text], scope=scope))[0]

        rankings: dict[str, list[str]] = {}
        loaded: dict[str, tuple[Chunk, MemoryItem]] = {}
        playbooks: dict[str, Playbook] = {}

        if (
            MemoryLayer.PROCEDURAL in query.layers
            and not filters
            and query.subject_id is None
            and source is None
        ):
            hits = self.playbooks.search(text, tenant_id=scope.tenant_id, limit=limit, name=key)
            playbooks = {playbook.id: playbook for playbook, _ in hits}
            if hits:
                rankings["procedural"] = [playbook.id for playbook, _ in hits]

        vector_backend = "none"
        if stored_layers:
            async with self.db.transaction(tenant=scope.tenant_id):
                vector_backend = await self.store.vector_backend()
                if text:
                    if settings.keyword_weight > 0.0:
                        found = await self.store.keyword_search(visibility, text, limit=limit)
                        if found:
                            rankings["keyword"] = [hit.chunk_id for hit in found]
                    if query_vector is not None:
                        found = await self.store.vector_search(
                            visibility,
                            query_vector,
                            embed_model=self.embedder.name,
                            limit=limit,
                            min_similarity=settings.min_similarity,
                        )
                        if found:
                            rankings["vector"] = [hit.chunk_id for hit in found]
                else:
                    found = await self.store.recent(visibility, limit=limit)
                    if found:
                        rankings["recent"] = [hit.chunk_id for hit in found]
                fused = reciprocal_rank_fusion(
                    rankings,
                    k=settings.rrf_k,
                    weights={
                        "keyword": settings.keyword_weight,
                        "vector": settings.vector_weight,
                        "procedural": settings.procedural_weight,
                    },
                )[:limit]
                loaded = await self.store.load_chunks(
                    visibility, [identifier for identifier, _ in fused if identifier not in playbooks]
                )
        else:
            fused = reciprocal_rank_fusion(
                rankings, k=settings.rrf_k, weights={"procedural": settings.procedural_weight}
            )[:limit]

        ranks = {
            name: {identifier: position for position, identifier in enumerate(ranked, start=1)}
            for name, ranked in rankings.items()
        }
        ordered = [
            (identifier, score)
            for identifier, score in fused
            if identifier in loaded or identifier in playbooks
        ]

        if self.reranker is not None and text and ordered:
            candidates = [
                Candidate(
                    id=identifier,
                    content=loaded[identifier][0].content
                    if identifier in loaded
                    else playbooks[identifier].text,
                    title=loaded[identifier][1].title
                    if identifier in loaded
                    else playbooks[identifier].title,
                    score=score,
                )
                for identifier, score in ordered
            ]
            scores = await self.reranker.rerank(text, candidates)
            if len(scores) != len(candidates):
                raise ConfigurationError("the reranker must return one score per candidate")
            ordered = sorted(
                ((candidate.id, float(score)) for candidate, score in zip(candidates, scores, strict=True)),
                key=lambda pair: (-pair[1], pair[0]),
            )

        # De-duplicate, cap the chunks per item and stop at top_k.
        items: list[ContextItem] = []
        seen_hashes: set[str] = set()
        seen_shingles: list[frozenset[tuple[str, ...]]] = []
        per_item: dict[str, int] = {}
        duplicates = 0
        flagged = 0
        dropped_flagged = 0
        for identifier, score in ordered:
            if len(items) >= query.top_k:
                break
            if identifier in playbooks:
                playbook = playbooks[identifier]
                items.append(
                    ContextItem(
                        id=playbook.id,
                        layer=MemoryLayer.PROCEDURAL,
                        content=playbook.text,
                        source=playbook.id,
                        title=playbook.title or playbook.name,
                        score=round(score, 6),
                        tokens=self._count(playbook.text),
                        provenance=playbook.provenance,
                        metadata={
                            "memory": {
                                "playbook": playbook.name,
                                "version": playbook.version,
                                "tags": list(playbook.tags),
                            }
                        },
                    )
                )
                continue
            chunk, item = loaded[identifier]
            if chunk.content_hash in seen_hashes or per_item.get(item.id, 0) >= settings.max_chunks_per_item:
                duplicates += 1
                continue
            signature = shingles(tokenize(chunk.content))
            if settings.near_duplicate > 0.0 and any(
                jaccard(signature, other) >= settings.near_duplicate for other in seen_shingles
            ):
                duplicates += 1
                continue

            provenance = item.provenance
            is_flagged = INJECTION_FLAG in item.flags
            # An item a reviewer released has been judged by a person; it is not scanned again.
            if not is_flagged and settings.scan_on_read and item.reviewed_at is None:
                detection = await self.detector.scan(chunk.content)
                if detection.suspected:
                    is_flagged = True
                    provenance = provenance.flagged(INJECTION_FLAG)
            if is_flagged:
                flagged += 1
                if settings.drop_flagged:
                    dropped_flagged += 1
                    continue

            seen_hashes.add(chunk.content_hash)
            seen_shingles.append(signature)
            per_item[item.id] = per_item.get(item.id, 0) + 1
            items.append(
                ContextItem(
                    id=chunk.id,
                    layer=item.layer,
                    content=chunk.content,
                    source=item.source or f"memory:{item.id}",
                    title=item.title,
                    score=round(score, 6),
                    tokens=self._count(chunk.content),
                    created_at=item.created_at,
                    stale=item.is_stale(now),
                    provenance=provenance,
                    metadata={
                        **item.metadata,
                        "memory": {
                            "item_id": item.id,
                            "chunk": chunk.seq,
                            "version": item.version,
                            "key": item.key,
                            "ranks": {
                                name: ranks[name][identifier] for name in ranks if identifier in ranks[name]
                            },
                        },
                    },
                )
            )

        # Live lookups come first: they are the facts a decision must not get wrong.
        lookup_items: list[ContextItem] = []
        missing: list[str] = []
        if MemoryLayer.JUST_IN_TIME in query.layers or query.lookups:
            for spec in query.lookups:
                looked_up = await self._lookup(spec, scope=scope, min_trust=query.min_trust, now=now)
                if looked_up is None:
                    missing.append(f"{spec.connector}:{spec.object_type}/{spec.record_id}")
                    continue
                if looked_up.provenance.has_flag(INJECTION_FLAG):
                    flagged += 1
                lookup_items.append(looked_up)

        # Trim to the token budget.
        kept: list[ContextItem] = []
        used = 0
        over_budget = 0
        for candidate_item in [*lookup_items, *items]:
            if used + candidate_item.tokens > query.token_budget:
                over_budget += 1
                continue
            kept.append(candidate_item)
            used += candidate_item.tokens

        return ContextBundle(
            items=kept,
            tokens=used,
            truncated=over_budget > 0,
            dropped=over_budget + duplicates,
            diagnostics={
                "backends": {
                    "keyword": self.store.keyword_backend if stored_layers else "none",
                    "vector": vector_backend,
                    "embedder": self.embedder.name,
                },
                "candidates": {name: len(ranked) for name, ranked in sorted(rankings.items())},
                "duplicates": duplicates,
                "over_budget": over_budget,
                "flagged": flagged,
                "dropped_flagged": dropped_flagged,
                "lookups": {"found": len(lookup_items), "missing": missing},
                "reranker": type(self.reranker).__name__ if self.reranker is not None else None,
            },
        )

    async def _lookup(
        self, spec: LookupSpec, *, scope: Scope, min_trust: TrustLevel | None, now: float
    ) -> ContextItem | None:
        connector = self.connectors.get(spec.connector)
        if connector is None:
            raise ConfigurationError(
                f"the query asks for a lookup in {spec.connector!r}, but memory has no such connector; "
                "pass connectors={...} to Memory"
            )
        try:
            record: Record = await connector.read(
                scope, spec.object_type, spec.record_id, fields=list(spec.fields) or None
            )
        except NotFoundError:
            return None
        object_spec = connector.object_spec(spec.object_type)
        labels: list[Label] = []
        lines = [f"{record.object_type} {record.id} (version {record.version})"]
        shown: dict[str, Any] = {}
        for name in sorted(record.fields):
            trust = object_spec.field_trust(name) if object_spec is not None else TrustLevel.TENANT_VERIFIED
            if min_trust is not None and trust < min_trust:
                continue
            value = record.fields[name]
            flags: tuple[str, ...] = ()
            if (
                self.settings.scan_on_read
                and trust is TrustLevel.EXTERNAL
                and isinstance(value, str)
                and (await self.detector.scan(value)).suspected
            ):
                flags = (INJECTION_FLAG,)
            labels.append(
                Label(
                    source=f"{spec.connector}:{record.object_type}/{record.id}#{name}",
                    trust=trust,
                    flags=flags,
                )
            )
            lines.append(f"{name}: {_render_value(value)}")
            shown[name] = value
        content = "\n".join(lines)
        identifier = f"{spec.connector}:{record.object_type}/{record.id}"
        return ContextItem(
            id=identifier,
            layer=MemoryLayer.JUST_IN_TIME,
            content=content,
            source=identifier,
            title=f"{record.object_type} {record.id}",
            score=1.0,
            tokens=self._count(content),
            created_at=now,
            provenance=Provenance(labels=tuple(labels)),
            metadata={
                "memory": {"record_version": record.version, "fetched_at": now, "fields": sorted(shown)}
            },
        )

    # -- writing --------------------------------------------------------------------------------

    async def remember(
        self, write: MemoryWrite, *, scope: Scope, provenance: Provenance, origin: str = ""
    ) -> MemoryWriteResult:
        """Validate and store a memory item, attributed to ``origin`` and labelled with ``provenance``.

        ``provenance`` is the set of labels of the data that influenced the content: for a
        write from a run, the labels of everything the node has read. The stored item keeps
        them, so retrieving it later brings the same labels back. Calling this again with
        the same ``origin`` returns the first result and stores nothing.
        """
        trust = min(provenance.min_trust, self.settings.writer_trust)
        return await self._write(write, scope=scope, upstream=provenance, own_trust=trust, origin=origin)

    async def ingest(
        self,
        content: str,
        *,
        scope: Scope,
        trust: TrustLevel | str,
        layer: Literal[
            MemoryLayer.EPISODIC, MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED
        ] = MemoryLayer.SEMANTIC,
        key: str | None = None,
        title: str = "",
        source: str = "",
        account_id: str | None = None,
        subject_id: str | None = None,
        acl: Sequence[str] = (),
        ttl_seconds: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        origin: str = "",
    ) -> MemoryWriteResult:
        """Store a document on behalf of trusted application code, for example an import job.

        ``trust`` says how far the document's author can be trusted, and has no default on
        purpose: pass ``"external"`` for anything written outside the tenant (inbound email,
        web pages, uploads) and ``"tenant_verified"`` for content the tenant has reviewed.
        ``system`` is reserved for playbooks, which are released with the code.
        """
        level = TrustLevel.parse(trust)
        if level > TrustLevel.TENANT_VERIFIED:
            raise ConfigurationError(
                "ingested documents can be at most tenant_verified; system trust is reserved for playbooks"
            )
        # A document from outside may hold half of a surrogate pair, which a model refuses.
        write = MemoryWrite(
            layer=layer,
            content=clean_text(content),
            key=_optional(key),
            title=clean_text(title),
            source=clean_text(source),
            account_id=_optional(account_id),
            subject_id=_optional(subject_id),
            acl=tuple(clean_text(identity) for identity in acl),
            ttl_seconds=ttl_seconds,
            metadata=dict(metadata or {}),
        )
        return await self._write(
            write, scope=scope, upstream=Provenance.empty(), own_trust=level, origin=origin
        )

    def _validate(self, write: MemoryWrite, scope: Scope) -> list[str]:
        problems: list[str] = []
        if len(write.content) > self.settings.max_content_chars:
            problems.append(
                f"content has {len(write.content)} characters, more than the limit of {self.settings.max_content_chars}"
            )
        if not write.content.strip():
            problems.append("content is empty")
        if write.key is not None and (not write.key.strip() or len(write.key) > 300 or "\n" in write.key):
            problems.append("key must be a non-empty single line of at most 300 characters")
        for identity in write.acl:
            if not _IDENTITY.fullmatch(identity):
                problems.append(f"access list entry {identity!r} is not user:…, role:… or group:…")
        if write.ttl_seconds is not None and write.ttl_seconds <= 0:
            problems.append("ttl_seconds must be positive")
        try:
            if len(to_json(write.metadata)) > self.settings.max_metadata_chars:
                problems.append(f"metadata is larger than {self.settings.max_metadata_chars} characters")
        except TypeError as exc:
            problems.append(f"metadata is not JSON: {exc}")
        if "memory" in write.metadata:
            problems.append("the metadata name 'memory' is reserved")
        if (
            scope.account_id is not None
            and write.account_id is not None
            and write.account_id != scope.account_id
        ):
            problems.append(
                f"this scope is limited to account {scope.account_id!r}; it cannot write for account {write.account_id!r}"
            )
        return problems

    @staticmethod
    def _replayed(existing: MemoryItem) -> MemoryWriteResult:
        return MemoryWriteResult(
            accepted=True,
            item_id=existing.id,
            version=existing.version,
            quarantined=existing.status is ItemStatus.QUARANTINED,
            reasons=list(existing.reasons),
        )

    async def _reject(
        self, write: MemoryWrite, scope: Scope, origin: str, reasons: Sequence[str]
    ) -> MemoryWriteResult:
        async with self.db.transaction(tenant=scope.tenant_id):
            await self.store.add_event(
                scope.tenant_id,
                None,
                "rejected",
                scope.principal.id,
                {
                    "layer": write.layer.value,
                    "key": write.key,
                    "origin": origin,
                    "content_hash": _sha256(write.content),
                    "reasons": list(reasons),
                },
            )
        return MemoryWriteResult(accepted=False, reasons=list(reasons))

    async def _write(
        self,
        write: MemoryWrite,
        *,
        scope: Scope,
        upstream: Provenance,
        own_trust: TrustLevel,
        origin: str,
        skip_policy: bool = False,
        event: str = "written",
        event_data: Mapping[str, Any] | None = None,
    ) -> MemoryWriteResult:
        tenant = scope.tenant_id
        write, origin = _as_stored(write), clean_text(origin)
        problems = self._validate(write, scope)
        if problems:
            return await self._reject(write, scope, origin, problems)
        account_id = self._account(scope, write.account_id)
        taken = f"episodic memory is append-only: key {write.key!r} already exists"

        async with self.db.transaction(tenant=tenant):
            if origin:
                existing = await self.store.find_by_origin(tenant, origin)
                if existing is not None:
                    return self._replayed(existing)
            versions = await self.store.versions(tenant, write.layer, write.key) if write.key else []
        versions = _of_account(versions, account_id)
        if write.layer is MemoryLayer.EPISODIC and versions:
            return await self._reject(write, scope, origin, [taken])

        detection = Detection()
        reasons: list[str] = []
        status = ItemStatus.ACTIVE
        if not skip_policy:
            detection = await self.detector.scan(
                f"{write.title}\n{write.content}" if write.title else write.content
            )
            decision = self.policy.decide(
                WriteRequest(
                    write=write,
                    scope=scope,
                    provenance=upstream if upstream else Provenance.single("memory:write", own_trust),
                    detection=detection,
                    origin=origin,
                    replaces_version=versions[-1].version if versions else None,
                )
            )
            reasons = list(decision.reasons)
            if decision.effect is WriteEffect.REJECT:
                return await self._reject(
                    write, scope, origin, reasons or ["refused by the memory write policy"]
                )
            if decision.effect is WriteEffect.QUARANTINE:
                status = ItemStatus.QUARANTINED

        item_id = stable_id("mem", tenant, origin) if origin else new_id("mem")
        flags = (INJECTION_FLAG,) if detection.suspected else ()
        own_label = Label(source=write.source or f"memory:{item_id}", trust=own_trust, flags=flags)
        provenance = Provenance(labels=(*upstream.labels, own_label))

        pieces = self.chunker.split(write.content) or [write.content]
        vectors = await self.embedder.embed(pieces, scope=scope)
        if len(vectors) != len(pieces):
            raise ConfigurationError("the embedder must return one vector per text")
        chunks = [
            Chunk(
                id=chunk_id(item_id, seq),
                item_id=item_id,
                seq=seq,
                content=piece,
                content_hash=_sha256(piece),
                tokens=self._count(piece),
                embedding=vector,
            )
            for seq, (piece, vector) in enumerate(zip(pieces, vectors, strict=True))
        ]

        now = self.clock.now()
        ttl = write.ttl_seconds if write.ttl_seconds is not None else self.settings.retention.get(write.layer)
        async with self.db.transaction(tenant=tenant):
            if origin:
                await self.db.advisory_lock(f"honeyguide.memory.origin:{tenant}:{origin}")
                existing = await self.store.find_by_origin(tenant, origin)
                if existing is not None:
                    return self._replayed(existing)
            version = 1
            if write.key:
                await self._lock(tenant, write.layer, write.key)
                # The numbers go on across accounts, so (key, version) always names one item.
                stored = await self.store.versions(tenant, write.layer, write.key)
                version = stored[-1].version + 1 if stored else 1
                versions = _of_account(stored, account_id)
                if write.layer is MemoryLayer.EPISODIC and versions:
                    return await self._reject(write, scope, origin, [taken])  # stored meanwhile
            item = MemoryItem(
                id=item_id,
                tenant_id=tenant,
                layer=write.layer,
                key=write.key,
                version=version,
                status=status,
                account_id=account_id,
                subject_id=write.subject_id,
                title=write.title,
                source=write.source,
                content=write.content,
                content_hash=_sha256(write.content),
                tokens=self._count(write.content),
                trust=provenance.min_trust,
                acl=tuple(dict.fromkeys(write.acl)),
                provenance=provenance,
                flags=flags,
                metadata=dict(write.metadata),
                origin=origin,
                created_by=scope.principal.id,
                reasons=reasons,
                created_at=now,
                updated_at=now,
                expires_at=None if ttl is None else now + ttl,
            )
            await self.store.insert_item(
                item, chunks, embed_model=self.embedder.name, dims=self.embedder.dimensions
            )
            if status is ItemStatus.ACTIVE:
                for previous in versions:
                    if previous.status is ItemStatus.ACTIVE:
                        await self.store.update_item(tenant, previous.id, {"status": ItemStatus.SUPERSEDED})
                        await self.store.add_event(
                            tenant,
                            previous.id,
                            "superseded",
                            scope.principal.id,
                            {"by": item_id, "version": version},
                        )
            await self.store.add_event(
                tenant,
                item_id,
                "quarantined" if status is ItemStatus.QUARANTINED else event,
                scope.principal.id,
                {
                    "layer": write.layer.value,
                    "key": write.key,
                    "version": version,
                    "origin": origin,
                    "content_hash": item.content_hash,
                    "chunks": len(chunks),
                    "trust": provenance.min_trust.name.lower(),
                    "reasons": reasons,
                    "rules": detection.rules,
                    **dict(event_data or {}),
                },
            )
        return MemoryWriteResult(
            accepted=True,
            item_id=item_id,
            version=version,
            quarantined=status is ItemStatus.QUARANTINED,
            reasons=reasons,
        )

    async def record_episode(
        self,
        trace: Trace,
        *,
        scope: Scope | None = None,
        trust: TrustLevel | str = TrustLevel.EXTERNAL,
        subject_id: str | None = None,
        acl: Sequence[str] = (),
    ) -> MemoryWriteResult:
        """Store a finished run as an episode, so later runs can find what happened and why.

        The episode is a short text built from the trace: the workflow, its path, the
        actions it proposed with their outcomes, and how the run ended. ``trust`` labels it.
        The default is ``external``, the safe choice when the run read anything written
        outside the tenant. Recording the same run twice stores it once.

        Pass ``subject_id`` when the run was about one person, so that
        :meth:`erase_subject` finds the episode, and ``acl`` to limit who may retrieve it.
        """
        run_scope = scope or trace.run.scope
        if run_scope.tenant_id != trace.run.tenant_id:
            raise MemoryAccessError("a run can only be recorded as an episode in its own tenant")
        write = episode_from_trace(trace).model_copy(update={"subject_id": subject_id, "acl": tuple(acl)})
        return await self._write(
            write,
            scope=run_scope,
            upstream=Provenance.empty(),
            own_trust=min(TrustLevel.parse(trust), self.settings.writer_trust),
            origin=f"episode:{trace.run.run_id}",
        )

    # -- inspection -----------------------------------------------------------------------------

    async def get(self, item_id: str, *, scope: Scope) -> MemoryItem:
        """Return one stored item by its id or by the id of one of its chunks.

        Administrators see every item of their tenant in any status. Everyone else sees
        only live items their identities and account may read. Anything else is reported
        as not found, so the answer does not reveal that a hidden item exists.
        """
        async with self.db.transaction(tenant=scope.tenant_id):
            item = await self.store.get(scope.tenant_id, item_id_of(item_id))
        if item is None:
            raise NotFoundError(f"no memory item {item_id!r}")
        if self._is_admin(scope):
            return item
        readable = not item.acl or bool(set(item.acl) & set(scope.principal.identities()))
        in_account = scope.account_id is None or item.account_id in (None, scope.account_id)
        if item.status is not ItemStatus.ACTIVE or not readable or not in_account:
            raise NotFoundError(f"no memory item {item_id!r}")
        return item

    async def list_items(
        self,
        *,
        scope: Scope,
        layer: MemoryLayer | None = None,
        status: ItemStatus | str | None = None,
        key: str | None = None,
        account_id: str | None = None,
        subject_id: str | None = None,
        limit: int = 100,
    ) -> list[MemoryItem]:
        """List stored items, newest first (administrators only). Use ``status="quarantined"`` for the review queue."""
        self._require_admin(scope, "listing memory items")
        async with self.db.transaction(tenant=scope.tenant_id):
            return await self.store.list_items(
                scope.tenant_id,
                layer=layer,
                status=None if status is None else ItemStatus(status),
                key=key,
                account_id=account_id,
                subject_id=subject_id,
                limit=limit,
            )

    async def history(
        self, key: str, *, scope: Scope, layer: MemoryLayer = MemoryLayer.SEMANTIC
    ) -> list[MemoryItem]:
        """Every stored version of a keyed item, oldest first (administrators only).

        When several accounts have an item under this key, their versions are all listed:
        ``account_id`` tells them apart.
        """
        self._require_admin(scope, "reading the history of a memory item")
        async with self.db.transaction(tenant=scope.tenant_id):
            return await self.store.versions(scope.tenant_id, layer, key)

    async def events(self, item_id: str, *, scope: Scope) -> list[MemoryEvent]:
        """The audit trail of one item: who wrote, reviewed, superseded or invalidated it (administrators only)."""
        self._require_admin(scope, "reading the audit trail of a memory item")
        async with self.db.transaction(tenant=scope.tenant_id):
            return await self.store.events(scope.tenant_id, item_id_of(item_id))

    # -- governance -----------------------------------------------------------------------------

    async def review(
        self,
        item_id: str,
        *,
        scope: Scope,
        approve: bool,
        comment: str = "",
        trust: TrustLevel | str | None = None,
    ) -> MemoryItem:
        """Release a quarantined item into retrieval, or turn it down.

        Releasing keeps the item's labels unless ``trust`` is given. With ``trust`` the
        reviewer vouches for the content: its labels are replaced by one label at that
        level (at most ``tenant_verified``). A released item no longer carries the
        injection flag, because a person has now looked at it.
        """
        self._require_admin(scope, "reviewing a memory item")
        tenant = scope.tenant_id
        level = None if trust is None else TrustLevel.parse(trust)
        if level is not None and level > TrustLevel.TENANT_VERIFIED:
            raise ConfigurationError("a review can raise an item to tenant_verified at most")
        async with self.db.transaction(tenant=tenant):
            item = await self._get_locked(tenant, item_id)
            if item.status is not ItemStatus.QUARANTINED:
                raise ValidationFailedError(
                    f"only a quarantined item can be reviewed; {item.id} is {item.status.value}"
                )
            if item.created_by == scope.principal.id and not self.settings.allow_self_review:
                raise MemoryAccessError("the principal that wrote an item cannot review it")
            now = self.clock.now()
            if not approve:
                await self.store.update_item(
                    tenant,
                    item.id,
                    {"status": ItemStatus.REJECTED, "reviewed_by": scope.principal.id, "reviewed_at": now},
                    expected_status=ItemStatus.QUARANTINED,
                )
                await self.store.add_event(
                    tenant, item.id, "review_rejected", scope.principal.id, {"comment": comment}
                )
            else:
                if level is not None:
                    provenance = Provenance.single(
                        item.source or f"memory:{item.id}", level, flags=[REVIEWED_FLAG]
                    )
                else:
                    provenance = Provenance(
                        labels=tuple(
                            label.model_copy(
                                update={
                                    "flags": (
                                        *(
                                            flag
                                            for flag in label.flags
                                            if flag not in (INJECTION_FLAG, REVIEWED_FLAG)
                                        ),
                                        REVIEWED_FLAG,
                                    )
                                }
                            )
                            for label in item.provenance.labels
                        )
                    )
                versions = await self.store.versions(tenant, item.layer, item.key) if item.key else []
                versions = _of_account(versions, item.account_id)
                newer_live = any(
                    other.version > item.version and other.status is ItemStatus.ACTIVE for other in versions
                )
                status = ItemStatus.SUPERSEDED if newer_live else ItemStatus.ACTIVE
                await self.store.update_item(
                    tenant,
                    item.id,
                    {
                        "status": status,
                        "provenance": provenance.model_dump(mode="json"),
                        "trust": int(provenance.min_trust),
                        "flags": [flag for flag in item.flags if flag != INJECTION_FLAG],
                        "reviewed_by": scope.principal.id,
                        "reviewed_at": now,
                    },
                    expected_status=ItemStatus.QUARANTINED,
                )
                if status is ItemStatus.ACTIVE:
                    for other in versions:
                        if other.id != item.id and other.status is ItemStatus.ACTIVE:
                            await self.store.update_item(tenant, other.id, {"status": ItemStatus.SUPERSEDED})
                            await self.store.add_event(
                                tenant,
                                other.id,
                                "superseded",
                                scope.principal.id,
                                {"by": item.id, "version": item.version},
                            )
                await self.store.add_event(
                    tenant,
                    item.id,
                    "released",
                    scope.principal.id,
                    {"comment": comment, "trust": provenance.min_trust.name.lower(), "status": status.value},
                )
            updated = await self.store.get(tenant, item.id)
        assert updated is not None
        return updated

    async def revert(
        self,
        key: str,
        *,
        scope: Scope,
        to_version: int,
        layer: Literal[MemoryLayer.SEMANTIC, MemoryLayer.PRECOMPUTED] = MemoryLayer.SEMANTIC,
        reason: str = "",
    ) -> MemoryWriteResult:
        """Make an earlier version of a keyed item current again, as a new version.

        Nothing is rewritten: the history gains one more version whose content, labels,
        account and access list equal those of ``to_version``.
        """
        self._require_admin(scope, "reverting a memory item")
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            versions = await self.store.versions(tenant, layer, key)
        target = next((item for item in versions if item.version == to_version), None)
        if target is None:
            raise NotFoundError(f"{layer.value} item {key!r} has no version {to_version}")
        if target.status not in (ItemStatus.ACTIVE, ItemStatus.SUPERSEDED):
            raise ValidationFailedError(
                f"version {to_version} of {key!r} is {target.status.value} and cannot be made current"
            )
        if scope.account_id is not None and target.account_id != scope.account_id:
            raise MemoryAccessError(
                f"this scope is limited to account {scope.account_id!r}; version {to_version} of {key!r} "
                "does not belong to it"
            )
        latest = versions[-1].version
        write = MemoryWrite(
            layer=layer,
            content=target.content,
            key=key,
            title=target.title,
            source=target.source,
            account_id=target.account_id,
            subject_id=target.subject_id,
            acl=target.acl,
            metadata=target.metadata,
        )
        own = next(
            (
                label
                for label in target.provenance.labels
                if label.source == (target.source or f"memory:{target.id}")
            ),
            None,
        )
        upstream = Provenance(labels=tuple(label for label in target.provenance.labels if label is not own))
        return await self._write(
            write,
            scope=scope,
            upstream=upstream,
            own_trust=own.trust if own is not None else target.trust,
            origin=f"revert:{target.id}:{latest}",
            skip_policy=True,
            event="reverted",
            event_data={"to_version": to_version, "from_version": latest, "reason": reason},
        )

    async def forget(self, item_id: str, *, scope: Scope, reason: str = "") -> int:
        """Delete an item with every version, chunk, embedding and audit entry. Returns the number of versions removed.

        An item that another account has under the same key stays.
        """
        self._require_admin(scope, "forgetting a memory item")
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            item = await self._get_locked(tenant, item_id)
            if item.key is not None:
                condition = "layer = :layer AND item_key = :key AND account_id IS NULL"
                params = {"layer": item.layer.value, "key": item.key}
                if item.account_id is not None:
                    condition = "layer = :layer AND item_key = :key AND account_id = :account"
                    params["account"] = item.account_id
                items, chunks = await self.store.delete_matching(tenant, condition, params)
            else:
                items, chunks = await self.store.delete_matching(tenant, "id = :id", {"id": item.id})
            await self.store.add_event(
                tenant,
                None,
                "forgotten",
                scope.principal.id,
                {"layer": item.layer.value, "items": items, "chunks": chunks, "reason": reason},
            )
        return items

    async def erase_subject(self, subject_id: str, *, scope: Scope, reason: str = "") -> ErasureReport:
        """Erase everything stored about one person or entity, in every layer and version.

        Content, chunks, embeddings, access lists and audit entries of the matching items
        are deleted. What remains is a record that an erasure happened, holding a hash of
        the subject and the counts.
        """
        self._require_admin(scope, "erasing a subject")
        if not subject_id:
            raise ValidationFailedError("subject_id is required")
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            items, chunks = await self.store.delete_matching(
                tenant, "subject_id = :subject", {"subject": subject_id}
            )
            report = ErasureReport(
                id=new_id("era"),
                subject_hash=subject_hash(tenant, subject_id),
                items=items,
                chunks=chunks,
                requested_by=scope.principal.id,
                reason=reason,
                erased_at=self.clock.now(),
            )
            await self.store.record_erasure(
                report.id, tenant, report.subject_hash, items, chunks, report.requested_by, reason
            )
        return report

    async def erasures(self, *, scope: Scope, subject_id: str | None = None) -> list[ErasureReport]:
        """The erasures carried out for this tenant, oldest first (administrators only)."""
        self._require_admin(scope, "reading the erasure log")
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            rows = await self.store.erasures(
                tenant, None if subject_id is None else subject_hash(tenant, subject_id)
            )
        return [
            ErasureReport(
                id=row["id"],
                subject_hash=row["subject_hash"],
                items=int(row["items"]),
                chunks=int(row["chunks"]),
                requested_by=row["requested_by"],
                reason=row["reason"],
                erased_at=float(row["erased_at"]),
            )
            for row in rows
        ]

    # -- freshness and upkeep ---------------------------------------------------------------------

    async def invalidate(
        self,
        *,
        scope: Scope,
        key: str | None = None,
        source: str | None = None,
        account_id: str | None = None,
        layer: MemoryLayer = MemoryLayer.PRECOMPUTED,
    ) -> int:
        """Mark items stale because what they were computed from has changed. Returns how many.

        A stale item is left out of retrieval unless the query sets ``include_stale``, and
        then it is returned with ``stale=True``. Writing the key again replaces it.
        """
        if key is None and source is None and account_id is None:
            raise ValidationFailedError("invalidate needs at least one of key, source or account_id")
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            ids = await self.store.invalidate(tenant, layer, key=key, source=source, account_id=account_id)
            for identifier in ids:
                await self.store.add_event(tenant, identifier, "invalidated", scope.principal.id, {})
        return len(ids)

    async def purge_expired(self, *, scope: Scope, grace_seconds: float = 0.0) -> int:
        """Delete this tenant's items whose time to live ran out more than ``grace_seconds`` ago."""
        tenant = scope.tenant_id
        async with self.db.transaction(tenant=tenant):
            items, chunks = await self.store.delete_matching(
                tenant,
                "expires_at IS NOT NULL AND expires_at <= :cutoff",
                {"cutoff": self.clock.now() - grace_seconds},
            )
            if items:
                await self.store.add_event(
                    tenant, None, "purged", scope.principal.id, {"items": items, "chunks": chunks}
                )
        return items

    async def reindex(self, *, scope: Scope, batch_size: int = 200) -> int:
        """Bring this tenant's search indexes up to date. Returns how many chunks it changed.

        A chunk without a vector from the current embedder is embedded. On Postgres, a chunk
        whose words were indexed by an earlier release, or under another ``fts_config``, is
        indexed again. Run it after changing one of them, after installing pgvector on a
        database that was used without it, and after an upgrade whose notes ask for it.
        """
        tenant = scope.tenant_id
        total = 0
        while True:
            async with self.db.transaction(tenant=tenant):
                pending = await self.store.outdated_chunks(tenant, self.embedder.name, limit=batch_size)
            if not pending:
                return total
            bare = [entry.chunk for entry in pending if entry.needs_vector]
            vectors = (
                await self.embedder.embed([chunk.content for chunk in bare], scope=scope) if bare else []
            )
            async with self.db.transaction(tenant=tenant):
                for chunk, vector in zip(bare, vectors, strict=True):
                    await self.store.set_embedding(
                        tenant,
                        chunk.id,
                        vector,
                        embed_model=self.embedder.name,
                        dims=self.embedder.dimensions,
                    )
                for entry in pending:
                    if entry.needs_words:
                        await self.store.set_words(
                            tenant, entry.chunk.id, title=entry.title, content=entry.chunk.content
                        )
            total += len(pending)
