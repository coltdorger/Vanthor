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
import unicodedata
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

# Characters that are invisible and are not in Unicode's "format" category,
# which clean_text removes as a whole: the combining grapheme joiner, the
# Hangul and Khmer fillers, the Mongolian variation selectors, and the
# variation selectors of the supplementary plane (which carry no meaning in
# plain text and have been used to smuggle hidden text past a reader).
_INVISIBLE = frozenset(
    {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F, 0x3164, 0xFFA0}
    | set(range(0xE0100, 0xE01F0))
)
# Line breaks that are not "\n": next line (a C1 control), and the line and
# paragraph separators.
_LINE_BREAKS = str.maketrans({0x85: "\n", 0x2028: "\n", 0x2029: "\n"})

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


def clean_text(text: str) -> str:
    """``text`` in one canonical spelling, with nothing in it a reader can't see.

    Stored knowledge is shown to a model between delimiters, and the same
    visible text can be spelled in many ways: with fullwidth letters, with a
    zero-width space in the middle of a word, with bidirectional controls
    that reorder what is displayed. Each is a way to write something that
    looks like one thing to a person (or to a check for a marker) and reads
    as another to a model. So, in this order:

    1. Unusual line breaks become ``\\n``.
    2. The text is normalized to NFKC, which folds compatibility spellings
       (fullwidth and other styled letters, ligatures) into the plain ones.
    3. Format characters (Unicode category ``Cf``: zero-width spaces and
       joiners, bidirectional controls, the soft hyphen, tag characters, a
       byte-order mark), the C1 controls and a few other invisible
       characters are removed.

    Used when a document is stored and again when it is shown to a model, so
    a database edited by hand gets the same treatment. The cost is real and
    accepted: NFKC also rewrites a few visible characters (a superscript 2
    becomes "2"), and removing the zero-width joiner splits emoji sequences
    and loses a distinction some scripts make with it.

    The C0 controls (below U+0020) are left alone: ingestion rejects a file
    that has any besides tab, line feed and form feed.
    """
    normalized = unicodedata.normalize("NFKC", text.translate(_LINE_BREAKS))
    return "".join(
        ch
        for ch in normalized
        if unicodedata.category(ch) != "Cf"
        and not 0x80 <= ord(ch) <= 0x9F
        and ord(ch) not in _INVISIBLE
    )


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
        self,
        scope: Scope,
        document_id: str,
        *,
        model: str,
        vectors: Sequence[Sequence[float]],
        expected_hash: str | None = None,
    ) -> None:
        """Store one embedding per chunk, replacing any the document had.

        ``vectors[i]`` belongs to chunk ``i``, so there must be exactly as
        many as the document has chunks. ``model`` names what computed them.

        ``expected_hash`` is the ``content_hash`` of the text the vectors
        were computed from. Embedding takes seconds and happens outside any
        transaction, so the document can be replaced in the meantime. When a
        hash is given and the stored document no longer has it, nothing is
        stored and :class:`~vanthor.core.errors.StorageError` is raised, in
        the same transaction as the check. Callers that embed text they read
        earlier should always pass it.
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
