"""Storage and search for memory items.

One class talks to the database, and it writes SQL that runs on Postgres and on SQLite.
Search differs by database:

* Postgres ranks keywords with its full-text index and, when the ``vector`` extension is
  installed, ranks embeddings with pgvector.
* SQLite (and Postgres without pgvector) loads the chunks the caller may see and ranks
  them in Python. That is exact and fine for development and small tenants.

Either way the access filter is part of the same statement that selects the candidates,
so a chunk the caller may not read is never ranked, counted or returned.
"""

# ruff: noqa: S608
# The statements below are assembled from constant fragments, validated names and integers.
# Every value that comes from a caller travels as a bound parameter.

from __future__ import annotations

import enum
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.clock import Clock
from honeyguide.core.db import Database, expand_in, migrate
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.memory import MemoryLayer
from honeyguide.core.provenance import Provenance, TrustLevel

from .embeddings import cosine
from .schema import CONTEXT_MIGRATIONS
from .text import FUNCTION_WORDS, Bm25, content_words, tokenize

__all__ = [
    "Chunk",
    "ItemStatus",
    "MemoryEvent",
    "MemoryItem",
    "MemoryStore",
    "ScoredChunk",
    "Visibility",
]

VectorBackend = Literal["pgvector", "python"]
KeywordBackend = Literal["postgres-fts", "bm25"]

_CONFIG_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
_MAX_QUERY_TERMS = 32
_WORD_INDEX = 2
"""The way words are put into the full-text index. It changes when :func:`_words` does."""

_ITEM_COLUMNS = (
    "id",
    "tenant_id",
    "layer",
    "item_key",
    "version",
    "status",
    "account_id",
    "subject_id",
    "title",
    "source",
    "content",
    "content_hash",
    "tokens",
    "trust",
    "open_access",
    "acl",
    "provenance",
    "flags",
    "metadata",
    "origin",
    "created_by",
    "reasons",
    "created_at",
    "updated_at",
    "expires_at",
    "invalidated_at",
    "reviewed_by",
    "reviewed_at",
)
_ITEM_SELECT = ", ".join(f"i.{column} AS {column}" for column in _ITEM_COLUMNS)


class ItemStatus(enum.StrEnum):
    ACTIVE = "active"
    """Stored and retrievable."""
    QUARANTINED = "quarantined"
    """Stored, but held back from retrieval until a reviewer releases it."""
    SUPERSEDED = "superseded"
    """An older version of a keyed item. Kept as history."""
    REJECTED = "rejected"
    """A reviewer turned the item down. Kept as a record, never retrieved."""


class MemoryItem(BaseModel):
    """One stored version of a memory item, with everything known about where it came from."""

    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    layer: MemoryLayer
    key: str | None = None
    version: int = 1
    status: ItemStatus = ItemStatus.ACTIVE
    account_id: str | None = None
    subject_id: str | None = None
    title: str = ""
    source: str = ""
    content: str
    content_hash: str = ""
    tokens: int = 0
    trust: TrustLevel = TrustLevel.EXTERNAL
    """The lowest trust level among the item's labels."""
    acl: tuple[str, ...] = ()
    provenance: Provenance = Field(default_factory=Provenance.empty)
    flags: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)
    origin: str = ""
    """What wrote the item, for example ``run_…/0.0:summarise#2``. The same origin is never stored twice."""
    created_by: str = ""
    reasons: list[str] = Field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0
    expires_at: float | None = None
    invalidated_at: float | None = None
    reviewed_by: str | None = None
    reviewed_at: float | None = None

    def is_stale(self, now: float) -> bool:
        """True when the item is past its time to live or was invalidated."""
        return self.invalidated_at is not None or (self.expires_at is not None and self.expires_at <= now)


class MemoryEvent(BaseModel):
    """One entry of an item's audit trail. Events never contain the item's content."""

    model_config = ConfigDict(extra="forbid")

    id: int
    item_id: str | None = None
    ts: float
    kind: str
    actor: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class Chunk:
    """One indexed piece of an item."""

    id: str
    item_id: str
    seq: int
    content: str
    content_hash: str
    tokens: int
    embedding: list[float] | None = None


@dataclass(frozen=True)
class OutdatedChunk:
    """A chunk whose indexes do not match the current settings, and what it needs."""

    chunk: Chunk
    title: str
    """The title of the chunk's item. The full-text index covers it too."""
    needs_words: bool
    needs_vector: bool


@dataclass(frozen=True)
class ScoredChunk:
    chunk_id: str
    score: float


@dataclass(frozen=True)
class Visibility:
    """The access filter for one caller and one query. It is applied inside every search statement."""

    tenant_id: str
    identities: tuple[str, ...]
    layers: tuple[str, ...]
    now: float
    account_id: str | None = None
    subject_id: str | None = None
    min_trust: int | None = None
    include_stale: bool = False
    key: str | None = None
    source: str | None = None
    metadata: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def chunk_id(item_id: str, seq: int) -> str:
    return f"{item_id}#{seq}"


def item_id_of(reference: str) -> str:
    """The item id inside an item id or a chunk id."""
    return reference.split("#", 1)[0]


def _words(title: str, content: str) -> str:
    """The text that goes into the full-text index: the words that a query is split into.

    Left to itself, Postgres keeps an email address, a host, a path or ``v2.3.1`` as one
    word and reads the number in ``INV-1042`` as a negative one, so a query for a part of
    them, or for all of them, finds nothing.
    """
    return " ".join(tokenize(f"{title}\n{content}" if title else content))


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


class MemoryStore:
    """Reads and writes memory tables. Callers open the tenant-scoped transaction."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        *,
        fts_config: str = "simple",
        vector_backend: Literal["auto", "pgvector", "python"] = "auto",
        ignore_words: frozenset[str] = FUNCTION_WORDS,
    ) -> None:
        if not _CONFIG_NAME.match(fts_config):
            raise ConfigurationError(f"invalid text search configuration {fts_config!r}")
        self.db = db
        self.clock = clock
        self._fts_config = fts_config
        self._ignore_words = ignore_words
        self._requested_vectors = vector_backend
        self._vectors: VectorBackend | None = None
        self._pgvector_version: tuple[int, ...] = ()

    # -- setup --------------------------------------------------------------------------------

    async def migrate(self) -> None:
        """Create or upgrade the tables, and the pgvector column when the extension can be used."""
        await migrate(self.db, CONTEXT_MIGRATIONS)
        self._vectors = None
        if self.db.dialect != "postgres" or self._requested_vectors == "python":
            return
        if not await self._has_vector_type():
            try:
                await self.db.execute("CREATE EXTENSION IF NOT EXISTS vector")
            except Exception as exc:
                if self._requested_vectors == "pgvector":
                    raise ConfigurationError(
                        "vector_backend='pgvector' needs the pgvector extension, and it could not be "
                        f"created: {exc}"
                    ) from exc
                return
        if await self._has_vector_type():
            await self.db.execute("ALTER TABLE hg_memory_chunks ADD COLUMN IF NOT EXISTS embedding vector")

    async def _has_vector_type(self) -> bool:
        return bool(await self.db.fetch_val("SELECT to_regtype('vector') IS NOT NULL"))

    async def vector_backend(self) -> VectorBackend:
        """Which engine ranks embeddings on this database. Decided once per process."""
        if self._vectors is not None:
            return self._vectors
        backend: VectorBackend = "python"
        if self.db.dialect == "postgres" and self._requested_vectors != "python":
            column = await self.db.fetch_val(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'hg_memory_chunks'
                  AND column_name = 'embedding'
                """
            )
            if column:
                backend = "pgvector"
                version = await self.db.fetch_val(
                    "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
                )
                self._pgvector_version = tuple(
                    int(part) for part in re.findall(r"\d+", str(version or ""))[:3]
                )
            elif self._requested_vectors == "pgvector":
                raise ConfigurationError(
                    "vector_backend='pgvector' but the embedding column does not exist; run migrate() "
                    "on a database where the pgvector extension is installed"
                )
        self._vectors = backend
        return backend

    @property
    def keyword_backend(self) -> KeywordBackend:
        return "postgres-fts" if self.db.dialect == "postgres" else "bm25"

    @property
    def word_index(self) -> str:
        """What the full-text index of a new chunk is made with, stored next to it. Empty on SQLite, which has none."""
        return f"{self._fts_config}/{_WORD_INDEX}" if self.db.dialect == "postgres" else ""

    async def pgvector_version(self) -> tuple[int, ...]:
        await self.vector_backend()
        return self._pgvector_version

    async def create_vector_index(self, dims: int, *, m: int = 16, ef_construction: int = 64) -> str:
        """Create an approximate (HNSW) index for vectors of ``dims`` dimensions. Returns its name.

        Without an index pgvector compares the query with every chunk the caller may see,
        which is exact. An approximate index is faster on large tables. It needs pgvector
        0.8 or later, where a filtered index scan keeps going until it has enough rows.
        """
        if await self.vector_backend() != "pgvector":
            raise ConfigurationError("an approximate vector index needs Postgres with the pgvector extension")
        if self._pgvector_version < (0, 8, 0):
            found = ".".join(str(part) for part in self._pgvector_version) or "unknown"
            raise ConfigurationError(
                f"an approximate vector index needs pgvector 0.8.0 or later (found {found}): older "
                "versions can return too few rows when a filter is applied after the index scan"
            )
        dims, m, ef_construction = int(dims), int(m), int(ef_construction)
        name = f"hg_memory_chunks_hnsw_{dims}"
        await self.db.execute(
            f"CREATE INDEX IF NOT EXISTS {name} ON hg_memory_chunks "
            f"USING hnsw ((embedding::vector({dims})) vector_cosine_ops) "
            f"WITH (m = {m}, ef_construction = {ef_construction}) WHERE dims = {dims}"
        )
        return name

    # -- rows ---------------------------------------------------------------------------------

    @staticmethod
    def _item(row: Mapping[str, Any]) -> MemoryItem:
        return MemoryItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            layer=MemoryLayer(row["layer"]),
            key=row["item_key"],
            version=int(row["version"]),
            status=ItemStatus(row["status"]),
            account_id=row["account_id"],
            subject_id=row["subject_id"],
            title=row["title"],
            source=row["source"],
            content=row["content"],
            content_hash=row["content_hash"],
            tokens=int(row["tokens"]),
            trust=TrustLevel(int(row["trust"])),
            acl=tuple(from_json(row["acl"]) or ()),
            provenance=Provenance.model_validate(from_json(row["provenance"]) or {}),
            flags=tuple(from_json(row["flags"]) or ()),
            metadata=dict(from_json(row["metadata"]) or {}),
            origin=row["origin"],
            created_by=row["created_by"],
            reasons=list(from_json(row["reasons"]) or []),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            expires_at=None if row["expires_at"] is None else float(row["expires_at"]),
            invalidated_at=None if row["invalidated_at"] is None else float(row["invalidated_at"]),
            reviewed_by=row["reviewed_by"],
            reviewed_at=None if row["reviewed_at"] is None else float(row["reviewed_at"]),
        )

    # -- writes -------------------------------------------------------------------------------

    async def insert_item(
        self, item: MemoryItem, chunks: Sequence[Chunk], *, embed_model: str = "", dims: int = 0
    ) -> None:
        """Insert one item version with its access list and chunks."""
        await self.db.execute(
            f"""
            INSERT INTO hg_memory_items ({", ".join(_ITEM_COLUMNS)})
            VALUES ({", ".join(":" + column for column in _ITEM_COLUMNS)})
            """,
            {
                "id": item.id,
                "tenant_id": item.tenant_id,
                "layer": item.layer.value,
                "item_key": item.key,
                "version": item.version,
                "status": item.status.value,
                "account_id": item.account_id,
                "subject_id": item.subject_id,
                "title": item.title,
                "source": item.source,
                "content": item.content,
                "content_hash": item.content_hash,
                "tokens": item.tokens,
                "trust": int(item.trust),
                "open_access": 0 if item.acl else 1,
                "acl": to_json(list(item.acl)),
                "provenance": to_json(item.provenance.model_dump(mode="json")),
                "flags": to_json(list(item.flags)),
                "metadata": to_json(item.metadata),
                "origin": item.origin,
                "created_by": item.created_by,
                "reasons": to_json(item.reasons),
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "expires_at": item.expires_at,
                "invalidated_at": item.invalidated_at,
                "reviewed_by": item.reviewed_by,
                "reviewed_at": item.reviewed_at,
            },
        )
        for identity in dict.fromkeys(item.acl):
            await self.db.execute(
                "INSERT INTO hg_memory_acl (item_id, tenant_id, identity) VALUES (:item_id, :tenant, :identity)",
                {"item_id": item.id, "tenant": item.tenant_id, "identity": identity},
            )
        await self.insert_chunks(item, chunks, embed_model=embed_model, dims=dims)

    async def insert_chunks(
        self, item: MemoryItem, chunks: Sequence[Chunk], *, embed_model: str, dims: int
    ) -> None:
        backend = await self.vector_backend()
        columns = [
            "id",
            "item_id",
            "tenant_id",
            "seq",
            "content",
            "content_hash",
            "tokens",
            "embed_model",
            "dims",
        ]
        values = [f":{column}" for column in columns]
        if backend == "pgvector":
            columns.append("embedding")
            values.append("CAST(CAST(:embedding AS TEXT) AS vector)")
        else:
            columns.append("embedding_json")
            values.append(":embedding")
        if self.db.dialect == "postgres":
            columns.extend(("tsv", "word_index"))
            values.extend((f"to_tsvector('{self._fts_config}', :words)", ":word_index"))
        sql = f"INSERT INTO hg_memory_chunks ({', '.join(columns)}) VALUES ({', '.join(values)})"
        for chunk in chunks:
            params: dict[str, Any] = {
                "id": chunk.id,
                "item_id": item.id,
                "tenant_id": item.tenant_id,
                "seq": chunk.seq,
                "content": chunk.content,
                "content_hash": chunk.content_hash,
                "tokens": chunk.tokens,
                "embed_model": embed_model if chunk.embedding is not None else "",
                "dims": dims if chunk.embedding is not None else 0,
                "embedding": None if chunk.embedding is None else _vector_literal(chunk.embedding),
            }
            if self.db.dialect == "postgres":
                params["words"] = _words(item.title, chunk.content)
                params["word_index"] = self.word_index
            await self.db.execute(sql, params)

    async def set_embedding(
        self, tenant_id: str, chunk: str, vector: Sequence[float], *, embed_model: str, dims: int
    ) -> None:
        """Replace the embedding of one chunk."""
        backend = await self.vector_backend()
        target = (
            "embedding = CAST(CAST(:embedding AS TEXT) AS vector), embedding_json = NULL"
            if backend == "pgvector"
            else "embedding_json = :embedding"
        )
        await self.db.execute(
            f"UPDATE hg_memory_chunks SET {target}, embed_model = :model, dims = :dims "
            "WHERE tenant_id = :tenant AND id = :id",
            {
                "embedding": _vector_literal(vector),
                "model": embed_model,
                "dims": dims,
                "tenant": tenant_id,
                "id": chunk,
            },
        )

    async def set_words(self, tenant_id: str, chunk: str, *, title: str, content: str) -> None:
        """Rebuild the full-text index of one chunk (Postgres only)."""
        await self.db.execute(
            f"UPDATE hg_memory_chunks SET tsv = to_tsvector('{self._fts_config}', :words), "
            "word_index = :word_index WHERE tenant_id = :tenant AND id = :id",
            {
                "words": _words(title, content),
                "word_index": self.word_index,
                "tenant": tenant_id,
                "id": chunk,
            },
        )

    async def outdated_chunks(
        self, tenant_id: str, embed_model: str, *, limit: int = 500
    ) -> list[OutdatedChunk]:
        """Chunks of live items without a vector of this embedder, or with a full-text index made another way."""
        backend = await self.vector_backend()
        missing = "c.embedding IS NULL" if backend == "pgvector" else "c.embedding_json IS NULL"
        rows = await self.db.fetch_all(
            f"""
            SELECT c.id AS id, c.item_id AS item_id, c.seq AS seq, c.content AS content,
                   c.content_hash AS content_hash, c.tokens AS tokens, i.title AS title,
                   CASE WHEN c.word_index <> :word_index THEN 1 ELSE 0 END AS needs_words,
                   CASE WHEN c.embed_model <> :model OR {missing} THEN 1 ELSE 0 END AS needs_vector
            FROM hg_memory_chunks c
            JOIN hg_memory_items i ON i.id = c.item_id
            WHERE c.tenant_id = :tenant AND i.tenant_id = :tenant
              AND i.status IN ('active', 'quarantined')
              AND (c.word_index <> :word_index OR c.embed_model <> :model OR {missing})
            ORDER BY c.id
            LIMIT :limit
            """,
            {"tenant": tenant_id, "model": embed_model, "word_index": self.word_index, "limit": limit},
        )
        return [
            OutdatedChunk(
                chunk=Chunk(
                    id=row["id"],
                    item_id=row["item_id"],
                    seq=int(row["seq"]),
                    content=row["content"],
                    content_hash=row["content_hash"],
                    tokens=int(row["tokens"]),
                ),
                title=row["title"],
                needs_words=bool(row["needs_words"]),
                needs_vector=bool(row["needs_vector"]),
            )
            for row in rows
        ]

    async def update_item(
        self,
        tenant_id: str,
        item_id: str,
        changes: Mapping[str, Any],
        *,
        expected_status: ItemStatus | None = None,
    ) -> bool:
        """Change columns of one item. With ``expected_status`` the change only applies in that status."""
        allowed = {
            "status",
            "trust",
            "provenance",
            "flags",
            "reasons",
            "expires_at",
            "invalidated_at",
            "reviewed_by",
            "reviewed_at",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ConfigurationError(f"cannot update memory item columns {sorted(unknown)}")
        params: dict[str, Any] = {"tenant": tenant_id, "id": item_id, "now": self.clock.now()}
        assignments = ["updated_at = :now"]
        for column, value in changes.items():
            if isinstance(value, enum.Enum):
                value = value.value
            elif column in ("provenance", "flags", "reasons"):
                value = to_json(value)
            params[f"set_{column}"] = value
            assignments.append(f"{column} = :set_{column}")
        sql = f"UPDATE hg_memory_items SET {', '.join(assignments)} WHERE tenant_id = :tenant AND id = :id"
        if expected_status is not None:
            sql += " AND status = :expected"
            params["expected"] = expected_status.value
        return await self.db.execute(sql, params) > 0

    async def add_event(
        self,
        tenant_id: str,
        item_id: str | None,
        kind: str,
        actor: str,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        await self.db.execute(
            "INSERT INTO hg_memory_events (tenant_id, item_id, ts, kind, actor, data) "
            "VALUES (:tenant, :item_id, :ts, :kind, :actor, :data)",
            {
                "tenant": tenant_id,
                "item_id": item_id,
                "ts": self.clock.now(),
                "kind": kind,
                "actor": actor,
                "data": to_json(dict(data or {})),
            },
        )

    async def delete_matching(
        self, tenant_id: str, condition: str, params: Mapping[str, Any]
    ) -> tuple[int, int]:
        """Delete every item of the tenant that matches ``condition`` (a clause over ``hg_memory_items``).

        Chunks, embeddings, access lists and audit entries of those items go with them.
        Returns the number of items and chunks removed.
        """
        merged = {"tenant": tenant_id, **params}
        selection = f"SELECT id FROM hg_memory_items WHERE tenant_id = :tenant AND ({condition})"
        chunks = await self.db.execute(
            f"DELETE FROM hg_memory_chunks WHERE tenant_id = :tenant AND item_id IN ({selection})", merged
        )
        await self.db.execute(
            f"DELETE FROM hg_memory_acl WHERE tenant_id = :tenant AND item_id IN ({selection})", merged
        )
        await self.db.execute(
            f"DELETE FROM hg_memory_events WHERE tenant_id = :tenant AND item_id IN ({selection})", merged
        )
        items = await self.db.execute(
            f"DELETE FROM hg_memory_items WHERE tenant_id = :tenant AND ({condition})", merged
        )
        return items, chunks

    async def record_erasure(
        self,
        erasure_id: str,
        tenant_id: str,
        subject_hash: str,
        items: int,
        chunks: int,
        by: str,
        reason: str,
    ) -> None:
        await self.db.execute(
            "INSERT INTO hg_memory_erasures (id, tenant_id, subject_hash, items, chunks, requested_by, reason, erased_at) "
            "VALUES (:id, :tenant, :subject_hash, :items, :chunks, :by, :reason, :now)",
            {
                "id": erasure_id,
                "tenant": tenant_id,
                "subject_hash": subject_hash,
                "items": items,
                "chunks": chunks,
                "by": by,
                "reason": reason,
                "now": self.clock.now(),
            },
        )

    async def erasures(self, tenant_id: str, subject_hash: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, subject_hash, items, chunks, requested_by, reason, erased_at "
            "FROM hg_memory_erasures WHERE tenant_id = :tenant"
        )
        params: dict[str, Any] = {"tenant": tenant_id}
        if subject_hash is not None:
            sql += " AND subject_hash = :subject_hash"
            params["subject_hash"] = subject_hash
        return await self.db.fetch_all(sql + " ORDER BY erased_at, id", params)

    # -- reads --------------------------------------------------------------------------------

    async def get(self, tenant_id: str, item_id: str) -> MemoryItem | None:
        row = await self.db.fetch_one(
            f"SELECT {_ITEM_SELECT} FROM hg_memory_items i WHERE i.tenant_id = :tenant AND i.id = :id",
            {"tenant": tenant_id, "id": item_id},
        )
        return self._item(row) if row is not None else None

    async def find_by_origin(self, tenant_id: str, origin: str) -> MemoryItem | None:
        row = await self.db.fetch_one(
            f"SELECT {_ITEM_SELECT} FROM hg_memory_items i WHERE i.tenant_id = :tenant AND i.origin = :origin",
            {"tenant": tenant_id, "origin": origin},
        )
        return self._item(row) if row is not None else None

    async def versions(self, tenant_id: str, layer: MemoryLayer, key: str) -> list[MemoryItem]:
        """Every stored version of a keyed item, oldest first."""
        rows = await self.db.fetch_all(
            f"""
            SELECT {_ITEM_SELECT} FROM hg_memory_items i
            WHERE i.tenant_id = :tenant AND i.layer = :layer AND i.item_key = :key
            ORDER BY i.version
            """,
            {"tenant": tenant_id, "layer": layer.value, "key": key},
        )
        return [self._item(row) for row in rows]

    async def list_items(
        self,
        tenant_id: str,
        *,
        layer: MemoryLayer | None = None,
        status: ItemStatus | None = None,
        key: str | None = None,
        account_id: str | None = None,
        subject_id: str | None = None,
        limit: int = 100,
    ) -> list[MemoryItem]:
        clauses = ["i.tenant_id = :tenant"]
        params: dict[str, Any] = {"tenant": tenant_id, "limit": limit}
        for column, value in (
            ("layer", layer.value if layer is not None else None),
            ("status", status.value if status is not None else None),
            ("item_key", key),
            ("account_id", account_id),
            ("subject_id", subject_id),
        ):
            if value is not None:
                clauses.append(f"i.{column} = :{column}")
                params[column] = value
        rows = await self.db.fetch_all(
            f"SELECT {_ITEM_SELECT} FROM hg_memory_items i WHERE {' AND '.join(clauses)} "
            "ORDER BY i.created_at DESC, i.id LIMIT :limit",
            params,
        )
        return [self._item(row) for row in rows]

    async def events(self, tenant_id: str, item_id: str) -> list[MemoryEvent]:
        rows = await self.db.fetch_all(
            "SELECT id, item_id, ts, kind, actor, data FROM hg_memory_events "
            "WHERE tenant_id = :tenant AND item_id = :item_id ORDER BY id",
            {"tenant": tenant_id, "item_id": item_id},
        )
        return [
            MemoryEvent(
                id=int(row["id"]),
                item_id=row["item_id"],
                ts=float(row["ts"]),
                kind=row["kind"],
                actor=row["actor"],
                data=dict(from_json(row["data"]) or {}),
            )
            for row in rows
        ]

    async def item_acl(self, tenant_id: str, item_id: str) -> tuple[str, ...]:
        rows = await self.db.fetch_all(
            "SELECT identity FROM hg_memory_acl WHERE tenant_id = :tenant AND item_id = :item_id ORDER BY identity",
            {"tenant": tenant_id, "item_id": item_id},
        )
        return tuple(row["identity"] for row in rows)

    # -- the access filter ----------------------------------------------------------------------

    def _where(self, visibility: Visibility) -> tuple[str, dict[str, Any]]:
        """The clause over ``hg_memory_items i`` that every search statement includes."""
        clauses = ["i.tenant_id = :tenant", "i.status = 'active'"]
        params: dict[str, Any] = {"tenant": visibility.tenant_id}

        layer_sql, layer_params = expand_in("layer", list(visibility.layers))
        clauses.append(f"i.layer IN ({layer_sql})")
        params.update(layer_params)

        identity_sql, identity_params = expand_in("identity", list(visibility.identities))
        clauses.append(
            "(i.open_access = 1 OR EXISTS (SELECT 1 FROM hg_memory_acl a WHERE a.item_id = i.id "
            f"AND a.tenant_id = :tenant AND a.identity IN ({identity_sql})))"
        )
        params.update(identity_params)
        if visibility.account_id is not None:
            clauses.append("(i.account_id IS NULL OR i.account_id = :account)")
            params["account"] = visibility.account_id
        if visibility.subject_id is not None:
            clauses.append("i.subject_id = :subject")
            params["subject"] = visibility.subject_id
        if visibility.min_trust is not None:
            clauses.append("i.trust >= :min_trust")
            params["min_trust"] = visibility.min_trust
        if not visibility.include_stale:
            clauses.append("(i.expires_at IS NULL OR i.expires_at > :now)")
            clauses.append("i.invalidated_at IS NULL")
            params["now"] = visibility.now
        if visibility.key is not None:
            clauses.append("i.item_key = :item_key")
            params["item_key"] = visibility.key
        if visibility.source is not None:
            clauses.append("i.source = :item_source")
            params["item_source"] = visibility.source
        for index, (name, value) in enumerate(visibility.metadata):
            params[f"meta_value_{index}"] = value
            if self.db.dialect == "postgres":
                params[f"meta_name_{index}"] = name
                clauses.append(f"(i.metadata ->> CAST(:meta_name_{index} AS TEXT)) = :meta_value_{index}")
            else:
                # SQLite gives 1 and 0 for true and false. Postgres gives the words.
                path = f"i.metadata, :meta_name_{index}"
                params[f"meta_name_{index}"] = "$." + json.dumps(name)
                clauses.append(
                    f"(CASE json_type({path}) WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' "
                    f"ELSE CAST(json_extract({path}) AS TEXT) END) = :meta_value_{index}"
                )
        return " AND ".join(clauses), params

    # -- search ---------------------------------------------------------------------------------

    async def keyword_search(self, visibility: Visibility, text: str, *, limit: int) -> list[ScoredChunk]:
        """Rank the visible chunks by keyword. Chunks that share no word with ``text`` are left out.

        Function words in ``text`` are ignored, unless it consists of nothing else.
        """
        terms = list(dict.fromkeys(content_words(tokenize(text), self._ignore_words)))[:_MAX_QUERY_TERMS]
        if not terms:
            return []
        where, params = self._where(visibility)
        if self.db.dialect == "postgres":
            rows = await self.db.fetch_all(
                f"""
                SELECT c.id AS chunk_id, ts_rank_cd(c.tsv, q.query, 32) AS score
                FROM hg_memory_chunks c
                JOIN hg_memory_items i ON i.id = c.item_id
                CROSS JOIN to_tsquery('{self._fts_config}', :tsquery) AS q(query)
                WHERE c.tenant_id = :tenant AND {where} AND c.tsv @@ q.query
                ORDER BY score DESC, c.id
                LIMIT :limit
                """,
                {**params, "tsquery": " | ".join(terms), "limit": limit},
            )
            return [ScoredChunk(row["chunk_id"], float(row["score"])) for row in rows]

        rows = await self.db.fetch_all(
            f"""
            SELECT c.id AS chunk_id, c.content AS content, i.title AS title
            FROM hg_memory_chunks c
            JOIN hg_memory_items i ON i.id = c.item_id
            WHERE c.tenant_id = :tenant AND {where}
            ORDER BY c.id
            """,
            params,
        )
        documents = [tokenize(f"{row['title']}\n{row['content']}") for row in rows]
        scores = Bm25(documents).scores(terms)
        ranked = sorted(
            (
                ScoredChunk(row["chunk_id"], score)
                for row, score in zip(rows, scores, strict=True)
                if score > 0.0
            ),
            key=lambda hit: (-hit.score, hit.chunk_id),
        )
        return ranked[:limit]

    async def vector_search(
        self,
        visibility: Visibility,
        vector: Sequence[float],
        *,
        embed_model: str,
        limit: int,
        min_similarity: float = 0.0,
    ) -> list[ScoredChunk]:
        """Rank the visible chunks by cosine similarity to ``vector``, within one embedder's space.

        Chunks whose similarity is not above ``min_similarity`` are left out.
        """
        if not any(vector):
            return []
        where, params = self._where(visibility)
        dims = len(vector)
        if await self.vector_backend() == "pgvector":
            if (0, 8, 0) <= self._pgvector_version < (1, 0, 0) and self.db.in_transaction():
                # From 1.0 a filtered index scan continues by default until it has enough rows.
                await self.db.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            query_vector = f"CAST(CAST(:query_vector AS TEXT) AS vector({dims}))"
            rows = await self.db.fetch_all(
                f"""
                SELECT c.id AS chunk_id, 1 - (c.embedding::vector({dims}) <=> {query_vector}) AS score
                FROM hg_memory_chunks c
                JOIN hg_memory_items i ON i.id = c.item_id
                WHERE c.tenant_id = :tenant AND {where}
                  AND c.embedding IS NOT NULL AND c.embed_model = :embed_model AND c.dims = {dims}
                ORDER BY c.embedding::vector({dims}) <=> {query_vector}
                LIMIT :limit
                """,
                {
                    **params,
                    "query_vector": _vector_literal(vector),
                    "embed_model": embed_model,
                    "limit": limit,
                },
            )
            hits = [ScoredChunk(row["chunk_id"], float(row["score"])) for row in rows]
        else:
            rows = await self.db.fetch_all(
                f"""
                SELECT c.id AS chunk_id, c.embedding_json AS embedding
                FROM hg_memory_chunks c
                JOIN hg_memory_items i ON i.id = c.item_id
                WHERE c.tenant_id = :tenant AND {where}
                  AND c.embedding_json IS NOT NULL AND c.embed_model = :embed_model AND c.dims = :dims
                """,
                {**params, "embed_model": embed_model, "dims": dims},
            )
            hits = [
                ScoredChunk(row["chunk_id"], cosine(vector, json.loads(row["embedding"]))) for row in rows
            ]
        floor = max(0.0, min_similarity)
        ranked = sorted(
            (hit for hit in hits if hit.score > floor), key=lambda hit: (-hit.score, hit.chunk_id)
        )
        return ranked[:limit]

    async def recent(self, visibility: Visibility, *, limit: int) -> list[ScoredChunk]:
        """The newest visible chunks, for a query that has filters but no text."""
        where, params = self._where(visibility)
        rows = await self.db.fetch_all(
            f"""
            SELECT c.id AS chunk_id
            FROM hg_memory_chunks c
            JOIN hg_memory_items i ON i.id = c.item_id
            WHERE c.tenant_id = :tenant AND {where}
            ORDER BY i.created_at DESC, i.id, c.seq
            LIMIT :limit
            """,
            {**params, "limit": limit},
        )
        return [ScoredChunk(row["chunk_id"], 0.0) for row in rows]

    async def load_chunks(
        self, visibility: Visibility, chunk_ids: Sequence[str]
    ) -> dict[str, tuple[Chunk, MemoryItem]]:
        """Load chunks with their items. The access filter is applied again here."""
        if not chunk_ids:
            return {}
        where, params = self._where(visibility)
        id_sql, id_params = expand_in("chunk", list(chunk_ids))
        rows = await self.db.fetch_all(
            f"""
            SELECT c.id AS chunk_id, c.seq AS chunk_seq, c.content AS chunk_content,
                   c.content_hash AS chunk_hash, c.tokens AS chunk_tokens, {_ITEM_SELECT}
            FROM hg_memory_chunks c
            JOIN hg_memory_items i ON i.id = c.item_id
            WHERE c.tenant_id = :tenant AND {where} AND c.id IN ({id_sql})
            """,
            {**params, **id_params},
        )
        loaded: dict[str, tuple[Chunk, MemoryItem]] = {}
        for row in rows:
            item = self._item(row)
            loaded[row["chunk_id"]] = (
                Chunk(
                    id=row["chunk_id"],
                    item_id=item.id,
                    seq=int(row["chunk_seq"]),
                    content=row["chunk_content"],
                    content_hash=row["chunk_hash"],
                    tokens=int(row["chunk_tokens"]),
                ),
                item,
            )
        return loaded

    # -- freshness ------------------------------------------------------------------------------

    async def invalidate(
        self,
        tenant_id: str,
        layer: MemoryLayer,
        *,
        key: str | None = None,
        source: str | None = None,
        account_id: str | None = None,
    ) -> list[str]:
        """Mark the matching live items as stale. Returns their ids."""
        clauses = ["tenant_id = :tenant", "layer = :layer", "status = 'active'", "invalidated_at IS NULL"]
        params: dict[str, Any] = {"tenant": tenant_id, "layer": layer.value}
        for column, value in (("item_key", key), ("source", source), ("account_id", account_id)):
            if value is not None:
                clauses.append(f"{column} = :{column}")
                params[column] = value
        where = " AND ".join(clauses)
        rows = await self.db.fetch_all(f"SELECT id FROM hg_memory_items WHERE {where} ORDER BY id", params)
        ids = [row["id"] for row in rows]
        if ids:
            now = self.clock.now()
            await self.db.execute(
                f"UPDATE hg_memory_items SET invalidated_at = :now, updated_at = :now WHERE {where}",
                {**params, "now": now},
            )
        return ids
