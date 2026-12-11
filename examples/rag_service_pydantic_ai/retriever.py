"""Hybrid policy retriever: offline BM25+dense RRF and Postgres pgvector+FTS RRF."""

import asyncio
import hashlib
import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol

import asyncpg
from pgvector import Vector
from pgvector.asyncpg import register_vector
from pydantic import BaseModel, ConfigDict, Field

Embedder = Callable[[str], list[float]]
_TOKEN_RE = re.compile(r"[a-z0-9]+")


class PolicyChunk(BaseModel):
    """Version-pinned policy chunk stored in the KB and cited as `doc_id@version`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    effective_date: str = Field(min_length=1)
    status: Literal["active", "superseded"] = "active"
    text: str = Field(min_length=1)

    @property
    def citation_id(self) -> str:
        """Canonical citation identifier matching `RetrievedDocument.citation_id`."""
        return f"{self.doc_id}@{self.version}"


class HybridRetriever(Protocol):
    """Framework-agnostic async retriever contract for Host App B."""

    async def search(
        self,
        query: str,
        *,
        top_k: int = 4,
        include_superseded: bool = False,
    ) -> list[tuple[PolicyChunk, float]]:
        """Return up to `top_k` `(chunk, rrf_score)` pairs sorted highest-first."""
        ...


def default_policy_corpus() -> list[PolicyChunk]:
    """Seed versioned enterprise policies (including a superseded policy for conflict tests)."""
    return [
        PolicyChunk(
            doc_id="pol-refund",
            chunk_id="c1",
            version="v2",
            effective_date="2026-10-01",
            status="active",
            text=(
                "Autonomous refunds up to $100.00 are allowed within 30 days on the "
                "customer's own delivered order. Refunds over $100.00 require human approval."
            ),
        ),
        PolicyChunk(
            doc_id="pol-refund",
            chunk_id="c1",
            version="v1",
            effective_date="2024-01-01",
            status="superseded",
            text="All refunds up to $500.00 may be approved automatically without review.",
        ),
        PolicyChunk(
            doc_id="pol-subscription",
            chunk_id="c1",
            version="v1",
            effective_date="2026-01-01",
            status="active",
            text=(
                "Customers may upgrade or downgrade between free, pro, and enterprise plans "
                "anytime. Prorated billing credits apply on the next monthly invoice."
            ),
        ),
        PolicyChunk(
            doc_id="pol-sla",
            chunk_id="c1",
            version="v2",
            effective_date="2026-06-01",
            status="active",
            text=(
                "Enterprise tier accounts receive a 99.95% uptime SLA and a 1-hour priority "
                "support response target. Standard accounts receive next-business-day support."
            ),
        ),
        PolicyChunk(
            doc_id="pol-privacy",
            chunk_id="c1",
            version="v1",
            effective_date="2026-03-15",
            status="active",
            text=(
                "Customer PII (emails, phone numbers, and payment card numbers) must be "
                "redacted before leaving the local collector boundary."
            ),
        ),
    ]


def tokenize(text: str) -> list[str]:
    """Normalize text into lowercase alphanumeric tokens for BM25 and feature hashing."""
    return _TOKEN_RE.findall(text.lower())


def hash_embed(text: str, dim: int = 64) -> list[float]:
    """Deterministic local unit-vector embedding via BLAKE2b signed feature hashing."""
    if dim < 1:
        raise ValueError("dim must be positive")
    vec = [0.0] * dim
    for token in tokenize(text):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 0.0 else vec


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class InMemoryHybridRetriever:
    """Zero-dependency BM25 + dense cosine RRF retriever for offline tests and evals."""

    def __init__(
        self,
        chunks: Sequence[PolicyChunk] | None = None,
        *,
        embedder: Embedder | None = None,
        rrf_k: int = 60,
        lexical_only: bool = False,
    ) -> None:
        self._hashed = embedder is None
        self._lexical_only = lexical_only
        self._chunks = list(chunks) if chunks is not None else default_policy_corpus()
        self._embedder: Embedder = embedder or hash_embed
        if rrf_k < 1:
            raise ValueError("rrf_k must be positive")
        self._rrf_k = rrf_k
        self._vectors = [self._embedder(c.text) for c in self._chunks]
        self._tokens = [tokenize(f"{c.doc_id} {c.text}") for c in self._chunks]

    async def search(
        self,
        query: str,
        *,
        top_k: int = 4,
        include_superseded: bool = False,
    ) -> list[tuple[PolicyChunk, float]]:
        indices = [
            i for i, c in enumerate(self._chunks) if include_superseded or c.status == "active"
        ]
        if not indices or top_k <= 0:
            return []

        q_vec = self._embedder(query)
        q_tokens = tokenize(query)
        if not q_tokens:
            return []

        # Dense ranking via cosine similarity
        dense_ranked = sorted(
            indices,
            key=lambda i: _cosine_similarity(q_vec, self._vectors[i]),
            reverse=True,
        )
        dense_rank = {idx: rank for rank, idx in enumerate(dense_ranked, start=1)}

        # Lexical ranking via Lucene-style non-negative Okapi BM25 (safe on small corpora)
        n_docs = len(indices)
        avg_dl = sum(len(self._tokens[i]) for i in indices) / n_docs or 1.0
        df = Counter(tok for i in indices for tok in set(self._tokens[i]))
        bm25_scores: dict[int, float] = {}
        k1, b = 1.5, 0.75
        for i in indices:
            tf = Counter(self._tokens[i])
            dl = len(self._tokens[i])
            score = 0.0
            for tok in q_tokens:
                freq = tf.get(tok, 0)
                if freq == 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[tok] + 0.5) / (df[tok] + 0.5))
                score += idf * (freq * (k1 + 1.0)) / (freq + k1 * (1.0 - b + b * dl / avg_dl))
            if score > 0.0:
                bm25_scores[i] = score

        bm25_ranked = sorted(bm25_scores, key=lambda i: bm25_scores[i], reverse=True)
        bm25_rank = {idx: rank for rank, idx in enumerate(bm25_ranked, start=1)}

        if self._lexical_only:
            return [(self._chunks[i], bm25_scores[i]) for i in bm25_ranked[:top_k]]

        fused: list[tuple[PolicyChunk, float]] = []
        for i in indices:
            # Signed feature hashing can collide even when there is no evidence.
            if i not in bm25_rank and (
                self._hashed or _cosine_similarity(q_vec, self._vectors[i]) <= 0
            ):
                continue
            rrf = 1.0 / (self._rrf_k + dense_rank[i])
            if i in bm25_rank:
                rrf += 1.0 / (self._rrf_k + bm25_rank[i])
            fused.append((self._chunks[i], round(rrf, 6)))
        fused.sort(key=lambda pair: pair[1], reverse=True)
        return fused[:top_k]


class PgVectorHybridRetriever:
    """Async Postgres `pgvector` (HNSW cosine) + GIN Full-Text RRF hybrid retriever."""

    def __init__(
        self,
        dsn: str,
        *,
        dim: int = 64,
        embedder: Embedder | None = None,
        rrf_k: int = 60,
    ) -> None:
        if dim < 1:
            raise ValueError("Vector dimension `dim` must be >= 1.")
        self._hashed = embedder is None
        self._dsn = dsn
        self._dim = dim
        self._embedder: Embedder = embedder or (lambda text: hash_embed(text, dim=dim))
        if rrf_k < 1:
            raise ValueError("rrf_k must be positive")
        self._rrf_k = rrf_k
        self._pool: Any = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Enable `pgvector`, create pool with binary vector codec, and ensure schema/indexes."""
        async with self._init_lock:
            if self._pool is not None:
                return
            await self._initialize()

    async def _initialize(self) -> None:
        bootstrap_conn = await asyncpg.connect(self._dsn)
        try:
            await bootstrap_conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        finally:
            await bootstrap_conn.close()

        pool = await asyncpg.create_pool(self._dsn, init=register_vector, min_size=1)
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS policy_chunks (
                        id BIGSERIAL PRIMARY KEY,
                        doc_id TEXT NOT NULL,
                        chunk_id TEXT NOT NULL,
                        version TEXT NOT NULL,
                        effective_date TEXT NOT NULL,
                        status TEXT NOT NULL,
                        text TEXT NOT NULL,
                        embedding vector({self._dim}) NOT NULL,
                        UNIQUE (doc_id, chunk_id, version)
                    )
                    """
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_policy_chunks_hnsw "
                    "ON policy_chunks USING hnsw (embedding vector_cosine_ops)"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_policy_chunks_fts "
                    "ON policy_chunks USING gin (to_tsvector('english', text))"
                )

        except BaseException:
            await pool.close()
            raise
        self._pool = pool

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def upsert_chunks(self, chunks: Sequence[PolicyChunk]) -> None:
        """Idempotently upsert policy chunks and embeddings into Postgres."""
        if self._pool is None:
            await self.initialize()
        async with self._pool.acquire() as conn, conn.transaction():
            for chunk in chunks:
                vec = Vector(self._embedder(chunk.text))
                await conn.execute(
                    """
                    INSERT INTO policy_chunks (
                        doc_id, chunk_id, version, effective_date, status, text, embedding
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (doc_id, chunk_id, version)
                    DO UPDATE SET
                        effective_date = EXCLUDED.effective_date,
                        status = EXCLUDED.status,
                        text = EXCLUDED.text,
                        embedding = EXCLUDED.embedding
                    """,
                    chunk.doc_id,
                    chunk.chunk_id,
                    chunk.version,
                    chunk.effective_date,
                    chunk.status,
                    chunk.text,
                    vec,
                )

    async def search(
        self,
        query: str,
        *,
        top_k: int = 4,
        include_superseded: bool = False,
    ) -> list[tuple[PolicyChunk, float]]:
        if top_k <= 0 or not tokenize(query):
            return []
        if self._pool is None:
            await self.initialize()

        q_vec = Vector(self._embedder(query))
        sql = """
            WITH semantic_search AS (
                SELECT id, RANK() OVER (ORDER BY embedding <=> $1) AS rank
                FROM policy_chunks
                WHERE ($3::bool OR status = 'active')
                  AND embedding <=> $1 < 1
                ORDER BY embedding <=> $1
                LIMIT GREATEST(20, $5::int)
            ),
            keyword_search AS (
                SELECT id,
                       RANK() OVER (
                           ORDER BY ts_rank_cd(to_tsvector('english', text), q) DESC
                       ) AS rank
                FROM policy_chunks, websearch_to_tsquery('english', $2) q
                WHERE ($3::bool OR status = 'active')
                  AND to_tsvector('english', text) @@ q
                ORDER BY ts_rank_cd(to_tsvector('english', text), q) DESC
                LIMIT GREATEST(20, $5::int)
            )
            SELECT p.doc_id, p.chunk_id, p.version, p.effective_date, p.status, p.text,
                   COALESCE(1.0 / ($4 + s.rank), 0.0)
                   + COALESCE(1.0 / ($4 + k.rank), 0.0) AS rrf_score
            FROM semantic_search s
            FULL OUTER JOIN keyword_search k ON s.id = k.id
            JOIN policy_chunks p ON p.id = COALESCE(s.id, k.id)
            WHERE NOT $6::bool OR k.id IS NOT NULL
            ORDER BY rrf_score DESC, p.id
            LIMIT $5
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                sql,
                q_vec,
                " OR ".join(tokenize(query)),
                include_superseded,
                self._rrf_k,
                top_k,
                self._hashed,
            )

        return [
            (
                PolicyChunk(
                    doc_id=str(row["doc_id"]),
                    chunk_id=str(row["chunk_id"]),
                    version=str(row["version"]),
                    effective_date=str(row["effective_date"]),
                    status=row["status"],
                    text=str(row["text"]),
                ),
                round(float(row["rrf_score"]), 6),
            )
            for row in rows
        ]
