"""Host App B: Lightweight PydanticAI + FastAPI + pgvector/BM25 Policy RAG Service."""

from examples.rag_service_pydantic_ai.app import (
    PolicyAnswer,
    RagQueryRequest,
    RagQueryResponse,
    Reranker,
    build_rag_agent,
    create_rag_app,
)
from examples.rag_service_pydantic_ai.retriever import (
    HybridRetriever,
    InMemoryHybridRetriever,
    PgVectorHybridRetriever,
    PolicyChunk,
    default_policy_corpus,
    hash_embed,
)

__all__ = [
    "HybridRetriever",
    "InMemoryHybridRetriever",
    "PgVectorHybridRetriever",
    "PolicyAnswer",
    "PolicyChunk",
    "RagQueryRequest",
    "RagQueryResponse",
    "Reranker",
    "build_rag_agent",
    "create_rag_app",
    "default_policy_corpus",
    "hash_embed",
]
