"""The assistant's memory as retrieval sees it (ADR-0024, section 14.3).

:class:`~vanthor.memory.retrieval.KnowledgeRetriever` asks a store four
questions. :class:`RecallView` answers them for the facts of one workspace
and the recalled turns of **one session**, so the ranking and the merge of
the two layers are the code project knowledge uses, not a copy of it.

A view is bound to its session when it is made, by ``cli/chat.py``. No
method takes a session: what was said in one conversation can't be found
from another through this class.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from vanthor.memory.assistant import Found
from vanthor.memory.knowledge import Chunk, ChunkHit, ChunkVector, DocumentRecord, content_hash
from vanthor.memory.store import Scope


class _Store(Protocol):
    def search(
        self, scope: Scope, session_id: str, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[Found, ...]: ...

    def get_found(self, scope: Scope, session_id: str, ref_id: str) -> Found | None: ...

    def load_vectors(
        self, scope: Scope, session_id: str, *, model: str
    ) -> tuple[ChunkVector, ...]: ...


def title_of(found: Found) -> str:
    """How a found text is attributed: what it is, who wrote it, its ID and
    its date. The harness's own words: they go on a delimiter line, where
    no stored text can put any (ADR-0024, decision 102)."""
    if found.kind == "fact":
        what = "fact a person approved"
    elif found.role == "person":
        what = "earlier turn of this conversation, SAID BY THE PERSON"
    elif found.role == "assistant":
        what = "earlier turn of this conversation, WRITTEN BY THE ASSISTANT (a model)"
    else:
        what = "earlier turn of this conversation"
    return f"{what}, {found.id}, {found.when:%Y-%m-%d}"


class RecallView:
    def __init__(self, store: _Store, session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    def search(
        self, scope: Scope, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[ChunkHit, ...]:
        return tuple(
            ChunkHit(document_id=found.id, position=0, score=found.score)
            for found in self._store.search(scope, self._session_id, terms, limit=limit)
        )

    def load_vectors(self, scope: Scope, *, model: str) -> tuple[ChunkVector, ...]:
        return self._store.load_vectors(scope, self._session_id, model=model)

    def get_document(self, scope: Scope, document_id: str) -> DocumentRecord | None:
        found = self._store.get_found(scope, self._session_id, document_id)
        if found is None:
            return None
        return DocumentRecord(
            id=found.id,
            scope=scope,
            source=f"assistant:{found.kind}:{found.id}",
            title=title_of(found),
            content_hash=content_hash(found.text),
            char_count=len(found.text),
            chunk_count=1,
            created_at=found.when,
            updated_at=found.when,
        )

    def get_chunk(self, scope: Scope, document_id: str, position: int) -> Chunk | None:
        if position != 0:
            return None
        found = self._store.get_found(scope, self._session_id, document_id)
        return None if found is None else Chunk(position=0, text=found.text)
