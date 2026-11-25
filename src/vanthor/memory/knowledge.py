"""The knowledge storage interface and deterministic chunking (ADR-0017).

Project knowledge is text the user chose to store: documents, cut into
chunks, which a later run can retrieve by relevance. This module says *what*
a knowledge store does and has no SQL in it, like :mod:`vanthor.memory.store`
does for sessions. The two rules of that module hold here too:

* **Every call is scoped.** A :class:`~vanthor.memory.store.Scope` is the
  first argument of every method. A document in another scope is "not found".
* **Stored content is untrusted.** A document is whatever was in a file. It
  may contain text written to look like instructions. Nothing here interprets
  it, and the context builder hands it to a model as delimited reference
  data, never as instructions.

Three things are kept apart on purpose (ADR-0009): this module stores,
:mod:`vanthor.memory.retrieval` ranks, and :mod:`vanthor.context` decides
what a model is shown.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# A chunk is the unit of retrieval: what is ranked, and what is put in front
# of a model. About 300 tokens: big enough to hold a paragraph or two with
# its heading, small enough that five of them are a modest part of a prompt.
DEFAULT_CHUNK_CHARS = 1200
MIN_CHUNK_CHARS = 200
MAX_CHUNK_CHARS = 8000
MAX_SOURCE_CHARS = 1024
MAX_DOCUMENT_TITLE_CHARS = 200
# A model name as an embedding backend spells it ("nomic-embed-text:latest").
MAX_EMBEDDING_MODEL_CHARS = 200

_BLANK_LINES = re.compile(r"\n[ \t]*(?:\n[ \t]*)+")
_PIECE = re.compile(r"\S+\s*")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DocumentRecord(_Frozen):
    """One stored document, without its chunks."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    # Where the text came from: the file's absolute path. It identifies the
    # document inside its scope, so adding the same file again replaces it.
    source: str = Field(min_length=1, max_length=MAX_SOURCE_CHARS)
    # The short name shown to people and to the model. Never the full path.
    title: str = Field(min_length=1, max_length=MAX_DOCUMENT_TITLE_CHARS)
    content_hash: str
    char_count: int = Field(ge=0)
    chunk_count: int = Field(ge=0)
    created_at: datetime
    updated_at: datetime


class Chunk(_Frozen):
    """One piece of a document. ``position`` is its index in the document."""

    position: int = Field(ge=0)
    text: str = Field(min_length=1)


class ChunkHit(_Frozen):
    """A chunk a lexical search matched. A higher score is a better match."""

    document_id: str
    position: int = Field(ge=0)
    score: float


class ChunkVector(_Frozen):
    """The stored embedding of one chunk."""

    document_id: str
    position: int = Field(ge=0)
    vector: tuple[float, ...]


class AddOutcome(StrEnum):
    ADDED = "added"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


class AddResult(_Frozen):
    record: DocumentRecord
    outcome: AddOutcome


def content_hash(text: str) -> str:
    """The identity of a document's text: SHA-256 of its UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_text(text: str) -> str:
    """One spelling of a text file's content, whatever platform wrote it.

    Windows line endings become ``\\n`` and a leading byte-order mark is
    dropped, so the same document has the same hash and the same chunks on
    every machine.
    """
    return text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")


def chunk_text(text: str, *, max_chars: int = DEFAULT_CHUNK_CHARS) -> tuple[str, ...]:
    """Cut ``text`` into chunks of at most ``max_chars`` characters.

    Deterministic: the same text and limit always give the same chunks, so a
    chunk's position is a stable address ("chunk 3 of deploy.md").

    The rule, in order:

    1. The text is split into **blocks** at blank lines (paragraphs, list
       groups, headings).
    2. Blocks are packed into a chunk, joined by one blank line, while the
       chunk stays within ``max_chars``.
    3. A Markdown **heading** starts a new chunk once the current one is at
       least a quarter full, so a heading stays with the text under it
       instead of ending the chunk above it.
    4. A block longer than ``max_chars`` is cut between words. A single
       "word" longer than the limit (a long URL, a base64 blob) is cut hard.

    Nothing is dropped and nothing is repeated: the chunks, in order, contain
    every non-blank character of the text exactly once. There is no overlap
    between chunks. Overlap helps when a fact straddles a boundary, and costs
    duplicated text in the context when both neighbors are retrieved. Cutting
    at paragraph boundaries makes the straddling case rare.
    """
    if not MIN_CHUNK_CHARS <= max_chars <= MAX_CHUNK_CHARS:
        raise ValueError(
            f"max_chars must be between {MIN_CHUNK_CHARS} and {MAX_CHUNK_CHARS}, not {max_chars}"
        )
    blocks = [block.strip() for block in _BLANK_LINES.split(normalize_text(text))]
    chunks: list[str] = []
    current = ""
    for block in blocks:
        if not block:
            continue
        for piece in _split_long(block, max_chars):
            joined = f"{current}\n\n{piece}" if current else piece
            heading_break = piece.startswith("#") and len(current) >= max_chars // 4
            if current and (len(joined) > max_chars or heading_break):
                chunks.append(current)
                current = piece
            else:
                current = joined
    if current:
        chunks.append(current)
    return tuple(chunks)


def _split_long(block: str, max_chars: int) -> list[str]:
    """``block`` itself if it fits, otherwise pieces of it cut between words."""
    if len(block) <= max_chars:
        return [block]
    pieces: list[str] = []
    current = ""
    for match in _PIECE.finditer(block):
        word = match.group()
        if len((current + word).rstrip()) <= max_chars:
            current += word
            continue
        if current.strip():
            pieces.append(current.rstrip())
        current = word
        while len(current.rstrip()) > max_chars:
            # One unbroken run longer than a whole chunk.
            pieces.append(current[:max_chars])
            current = current[max_chars:]
    if current.strip():
        pieces.append(current.rstrip())
    return pieces


@runtime_checkable
class KnowledgeStore(Protocol):
    """Durable documents and their chunks, isolated by scope.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage itself fails. "Not found" is ``None``, ``False`` or empty.
    """

    def put_document(
        self, scope: Scope, *, source: str, title: str, text: str, chunks: Sequence[str]
    ) -> AddResult:
        """Store a document, or replace the one with the same ``source``.

        The document's identity inside a scope is its source. If a document
        with that source already holds exactly this text (same content hash),
        nothing changes and the outcome is ``UNCHANGED``. Otherwise its chunks
        are replaced, all or none, and every embedding of the old chunks is
        removed with them: a vector must never outlive the text it describes.
        """
        ...

    def put_vectors(
        self, scope: Scope, document_id: str, *, model: str, vectors: Sequence[Sequence[float]]
    ) -> None:
        """Store one embedding per chunk, replacing any the document had.

        ``vectors[i]`` belongs to chunk ``i``, so there must be exactly as
        many as the document has chunks. ``model`` names what computed them.
        """
        ...

    def has_vectors(self, scope: Scope, document_id: str, *, model: str) -> bool:
        """Whether every chunk of the document has an embedding from ``model``."""
        ...

    def get_document(self, scope: Scope, document_id: str) -> DocumentRecord | None: ...

    def list_documents(self, scope: Scope, *, limit: int = 100) -> tuple[DocumentRecord, ...]:
        """This scope's documents, most recently changed first."""
        ...

    def count_documents(self, scope: Scope) -> int: ...

    def get_chunks(self, scope: Scope, document_id: str) -> tuple[Chunk, ...]:
        """The document's chunks in order. Empty if it doesn't exist."""
        ...

    def get_chunk(self, scope: Scope, document_id: str, position: int) -> Chunk | None: ...

    def remove_document(self, scope: Scope, document_id: str) -> bool:
        """Remove the document, its chunks, its index entries and its embeddings."""
        ...

    def search(
        self, scope: Scope, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[ChunkHit, ...]:
        """The chunks of this scope that contain any of ``terms``, best first.

        ``terms`` are plain words, not a query language: an adapter must not
        let one of them act as an operator.
        """
        ...

    def load_vectors(self, scope: Scope, *, model: str) -> tuple[ChunkVector, ...]:
        """Every stored embedding of this scope that ``model`` computed.

        Embeddings from any other model are never returned: vectors from two
        models live in different spaces and comparing them is meaningless.
        """
        ...
