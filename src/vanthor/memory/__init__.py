"""Durable storage for conversations and project knowledge (ADR-0009, ADR-0016, ADR-0017)."""

from vanthor.memory.knowledge import (
    AddOutcome,
    AddResult,
    Chunk,
    ChunkHit,
    ChunkVector,
    DocumentRecord,
    KnowledgeStore,
    chunk_text,
    clean_text,
    content_hash,
    normalize_text,
)
from vanthor.memory.retrieval import (
    Embedder,
    KnowledgeRetriever,
    RetrievalResult,
    RetrievedChunk,
    Retriever,
)
from vanthor.memory.sqlite import SQLiteSessionStore
from vanthor.memory.sqlite_knowledge import SQLiteKnowledgeStore, count_stored_documents
from vanthor.memory.store import (
    MAX_TITLE_CHARS,
    NO_REVISION,
    LoadedSession,
    Scope,
    SessionRecord,
    SessionStore,
    StoredMessage,
    title_from,
)

__all__ = [
    "MAX_TITLE_CHARS",
    "NO_REVISION",
    "AddOutcome",
    "AddResult",
    "Chunk",
    "ChunkHit",
    "ChunkVector",
    "DocumentRecord",
    "Embedder",
    "KnowledgeRetriever",
    "KnowledgeStore",
    "LoadedSession",
    "RetrievalResult",
    "RetrievedChunk",
    "Retriever",
    "SQLiteKnowledgeStore",
    "SQLiteSessionStore",
    "Scope",
    "SessionRecord",
    "SessionStore",
    "StoredMessage",
    "chunk_text",
    "clean_text",
    "content_hash",
    "count_stored_documents",
    "normalize_text",
    "title_from",
]
