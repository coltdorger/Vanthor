"""The SQLite knowledge store (ADR-0017).

Documents, their chunks and the chunks' embeddings, in the same file as the
sessions (:mod:`vanthor.memory.sqlite`), behind the
:class:`~vanthor.memory.knowledge.KnowledgeStore` protocol. The connection
rules are that module's: one connection per operation, explicit transactions,
bound parameters only, the scope in every key and every statement.

What is specific to knowledge:

* **Lexical search is SQLite's FTS5** with BM25 ranking. An index is
  *derived* data: it can always be rebuilt from the ``chunks`` table, so it
  is not part of the versioned schema. This store creates one when it is
  missing and fills it from ``chunks``. That keeps FTS5 a requirement of
  knowledge only: a Python whose SQLite was built without it can still use
  sessions, and gets a clear error here.
* **One index per scope.** BM25 weighs a word by how rare it is in the index
  and a chunk by how long it is next to the index's average. In one shared
  index those numbers would come from everybody's text, so a score, and the
  order of two results, would say something about what other scopes have
  stored. Each scope therefore has its own FTS5 table, named after a hash of
  the scope (:func:`index_name`), and a search reads no other.
* **Search terms are data.** FTS5 has a query language (``AND``, ``NEAR``,
  ``column:``, ``*``). A term is only ever sent inside double quotes, with
  any quote in it doubled, which FTS5 reads as a plain string.
* **Embeddings are float32 arrays** (``array('f')``, little-endian), never
  pickled objects. Each row records its model and its dimension count, and a
  blob whose length disagrees with them is a storage error.
"""

from __future__ import annotations

import hashlib
import math
import sys
import uuid
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from re import fullmatch

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.knowledge import (
    MAX_DOCUMENT_TITLE_CHARS,
    MAX_EMBEDDING_MODEL_CHARS,
    MAX_SOURCE_CHARS,
    AddOutcome,
    AddResult,
    Chunk,
    ChunkHit,
    ChunkVector,
    DocumentRecord,
    content_hash,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.store import Scope

MAX_SEARCH_TERMS = 32
MAX_VECTOR_DIMENSIONS = 8192

# The full-text indexes. "porter" stems English words, so "deploy" also finds
# "deployed" and "deployment". "unicode61" splits on anything that isn't a
# letter or a digit and folds case and accents. Only ``text`` is searchable:
# the UNINDEXED columns ride along so that a search can say which chunk it
# found without joining another table, and so that every statement still
# names the scope even though the table already belongs to one.
#
# There is one index per scope, so these five statements are templates: the
# only thing ever put into ``{index}`` is :func:`index_name`'s result, which
# is "chunks_fts_" and 32 hexadecimal digits. Every value is still bound.
_INDEX_NAME_PATTERN = r"chunks_fts_[0-9a-f]{32}"
_FTS_CREATE = (
    "CREATE VIRTUAL TABLE {index} USING fts5("
    "text, user_id UNINDEXED, workspace_id UNINDEXED, document_id UNINDEXED, "
    "position UNINDEXED, tokenize = 'porter unicode61 remove_diacritics 2')"
)
# Copies one scope's chunks into its new, empty index.
_FTS_FILL = (
    "INSERT INTO {index} (user_id, workspace_id, document_id, position, text) "
    "SELECT user_id, workspace_id, document_id, position, text FROM chunks "
    "WHERE user_id = ? AND workspace_id = ?"
)
_FTS_INSERT = (
    "INSERT INTO {index} (user_id, workspace_id, document_id, position, text) "
    "VALUES (?, ?, ?, ?, ?)"
)
_FTS_DELETE = "DELETE FROM {index} WHERE user_id = ? AND workspace_id = ? AND document_id = ?"
# bm25() is smaller for a better match (it is negative), so ascending order
# is best first. The tie-break makes the order the same on every run.
_FTS_SEARCH = (
    "SELECT document_id, position, bm25({index}) FROM {index} "
    "WHERE user_id = ? AND workspace_id = ? AND {index} MATCH ? "
    "ORDER BY bm25({index}), document_id, position LIMIT ?"
)
_DDL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
# Maintenance, not queries: the two statements here without a scope filter.
# The first finds out whose chunks exist, so that each scope's index can be
# rebuilt from them. The second removes the single index that every scope
# shared before each had its own.
_DDL_SCOPES_WITH_CHUNKS = "SELECT DISTINCT user_id, workspace_id FROM chunks"
_LEGACY_INDEX_NAME = "chunks_fts"
_DDL_DROP_LEGACY_INDEX = "DROP TABLE chunks_fts"

_SQL_DOCUMENT_COLUMNS = (
    "id, source, title, content_hash, char_count, chunk_count, created_at, updated_at"
)
_SQL_GET_DOCUMENT = (
    f"SELECT {_SQL_DOCUMENT_COLUMNS} FROM documents "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_FIND_DOCUMENT = (
    f"SELECT {_SQL_DOCUMENT_COLUMNS} FROM documents "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND source = ?"
)
_SQL_LIST_DOCUMENTS = (
    f"SELECT {_SQL_DOCUMENT_COLUMNS} FROM documents "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY updated_at DESC, id LIMIT ?"
)
_SQL_COUNT_DOCUMENTS = "SELECT COUNT(*) FROM documents WHERE user_id = ? AND workspace_id = ?"
_SQL_INSERT_DOCUMENT = (
    "INSERT INTO documents "
    "(user_id, workspace_id, id, source, title, content_hash, char_count, chunk_count, "
    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_UPDATE_DOCUMENT = (
    "UPDATE documents SET title = ?, content_hash = ?, char_count = ?, chunk_count = ?, "
    "updated_at = ? WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_DELETE_DOCUMENT = "DELETE FROM documents WHERE user_id = ? AND workspace_id = ? AND id = ?"
_SQL_INSERT_CHUNK = (
    "INSERT INTO chunks (user_id, workspace_id, document_id, position, text) VALUES (?, ?, ?, ?, ?)"
)
_SQL_DELETE_CHUNKS = "DELETE FROM chunks WHERE user_id = ? AND workspace_id = ? AND document_id = ?"
_SQL_GET_CHUNKS = (
    "SELECT position, text FROM chunks "
    "WHERE user_id = ? AND workspace_id = ? AND document_id = ? ORDER BY position"
)
_SQL_GET_CHUNK = (
    "SELECT position, text FROM chunks "
    "WHERE user_id = ? AND workspace_id = ? AND document_id = ? AND position = ?"
)
_SQL_INSERT_VECTOR = (
    "INSERT INTO chunk_vectors "
    "(user_id, workspace_id, document_id, position, model, dimensions, vector) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_SQL_DELETE_VECTORS = (
    "DELETE FROM chunk_vectors WHERE user_id = ? AND workspace_id = ? AND document_id = ?"
)
_SQL_COUNT_VECTORS = (
    "SELECT COUNT(*) FROM chunk_vectors "
    "WHERE user_id = ? AND workspace_id = ? AND document_id = ? AND model = ?"
)
_SQL_LOAD_VECTORS = (
    "SELECT document_id, position, dimensions, vector FROM chunk_vectors "
    "WHERE user_id = ? AND workspace_id = ? AND model = ? ORDER BY document_id, position"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _new_document_id() -> str:
    return f"doc_{uuid.uuid4().hex[:12]}"


def index_name(scope: Scope) -> str:
    """The name of ``scope``'s full-text index.

    A hash, not the IDs themselves: a scope ID may contain dots and dashes
    and is case-sensitive, and a table name is neither. 128 bits of SHA-256
    keep two scopes from ever sharing a name. The NUL between the two IDs
    can't occur in either, so ("ab", "c") and ("a", "bc") differ.
    """
    digest = hashlib.sha256(f"{scope.user_id}\x00{scope.workspace_id}".encode()).hexdigest()
    return f"chunks_fts_{digest[:32]}"


@dataclass(frozen=True)
class _ScopeIndex:
    """One scope's index: its table name and the statements that use it."""

    name: str
    create: str
    fill: str
    insert: str
    delete: str
    search: str

    @classmethod
    def of(cls, scope: Scope) -> _ScopeIndex:
        name = index_name(scope)
        if fullmatch(_INDEX_NAME_PATTERN, name) is None:  # pragma: no cover - a hash is hex
            raise StorageError("a search index name is not valid")
        return cls(
            name,
            *(
                template.format(index=name)
                for template in (_FTS_CREATE, _FTS_FILL, _FTS_INSERT, _FTS_DELETE, _FTS_SEARCH)
            ),
        )


def _without_fts5(exc: StorageError) -> StorageError:
    """``exc``, or a clearer error when it says this SQLite has no FTS5."""
    if "no such module" not in exc.message:
        return exc
    return StorageError(
        "knowledge search needs SQLite's FTS5 extension, and the SQLite library "
        "this Python was built with doesn't have it. Use a Python from python.org "
        "or from uv (`uv python install`): both include FTS5"
    )


class SQLiteKnowledgeStore:
    """A :class:`~vanthor.memory.knowledge.KnowledgeStore` in one SQLite file.

    Creating the store creates the file if needed, brings the schema up to
    date and rebuilds any search index that is missing. It never keeps a
    connection open.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        id_factory: Callable[[], str] = _new_document_id,
    ) -> None:
        self._database = SQLiteDatabase(
            path, busy_timeout_seconds=busy_timeout_seconds, label="knowledge database"
        )
        self._clock = clock
        self._id_factory = id_factory
        self._database.prepare()
        self._rebuild_indexes()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ the indexes
    @staticmethod
    def _table_exists(connection: Connection, name: str) -> bool:
        return connection.execute(_DDL_TABLE_EXISTS, (name,)).fetchone() is not None

    def _stale_indexes(self, connection: Connection) -> tuple[bool, list[Scope]]:
        """Whether the old shared index is still there, and who has chunks but no index."""
        legacy = self._table_exists(connection, _LEGACY_INDEX_NAME)
        missing: list[Scope] = []
        for user_id, workspace_id in connection.execute(_DDL_SCOPES_WITH_CHUNKS).fetchall():
            try:
                scope = Scope(user_id=user_id, workspace_id=workspace_id)
            except ValidationError as exc:
                raise StorageError("a stored chunk has a scope that is not valid") from exc
            if not self._table_exists(connection, index_name(scope)):
                missing.append(scope)
        return legacy, missing

    def _rebuild_indexes(self) -> None:
        """Bring the derived data up to date: one index per scope that has chunks.

        Does nothing, and takes no write lock, when every index is in place.
        A database written before each scope had its own index has one shared
        ``chunks_fts`` table instead. It is dropped and every scope's index is
        rebuilt from ``chunks``, which loses nothing.
        """
        with self._database.transaction(write=False) as connection:
            legacy, missing = self._stale_indexes(connection)
        if not legacy and not missing:
            return
        try:
            with self._database.transaction(write=True) as connection:
                # Looked at again under the write lock: another process may
                # have done some or all of this while this one waited.
                legacy, missing = self._stale_indexes(connection)
                if legacy:
                    connection.execute(_DDL_DROP_LEGACY_INDEX)
                for scope in missing:
                    _ensure_index(connection, scope)
        except StorageError as exc:
            raise _without_fts5(exc) from exc

    # ================================================================ documents
    def put_document(
        self, scope: Scope, *, source: str, title: str, text: str, chunks: Sequence[str]
    ) -> AddResult:
        if not chunks or any(not chunk.strip() for chunk in chunks):
            raise ValueError("a document needs at least one chunk, and no chunk may be blank")
        if not 0 < len(source) <= MAX_SOURCE_CHARS:
            raise ValueError(f"a document source must be 1 to {MAX_SOURCE_CHARS} characters")
        if not 0 < len(title) <= MAX_DOCUMENT_TITLE_CHARS:
            raise ValueError(f"a document title must be 1 to {MAX_DOCUMENT_TITLE_CHARS} characters")
        digest = content_hash(text)
        try:
            return self._put_document(scope, source, title, text, chunks, digest)
        except StorageError as exc:
            raise _without_fts5(exc) from exc

    def _put_document(
        self, scope: Scope, source: str, title: str, text: str, chunks: Sequence[str], digest: str
    ) -> AddResult:
        with self._database.transaction(write=True) as connection:
            return store_document(
                connection,
                scope,
                source=source,
                title=title,
                text=text,
                chunks=chunks,
                digest=digest,
                now=self._clock(),
                new_id=self._id_factory,
            )

    def get_document(self, scope: Scope, document_id: str) -> DocumentRecord | None:
        with self._database.transaction(write=False) as connection:
            row = connection.execute(
                _SQL_GET_DOCUMENT, (scope.user_id, scope.workspace_id, document_id)
            ).fetchone()
        return None if row is None else _document_record(scope, row)

    def list_documents(self, scope: Scope, *, limit: int = 100) -> tuple[DocumentRecord, ...]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LIST_DOCUMENTS, (scope.user_id, scope.workspace_id, limit)
            ).fetchall()
        return tuple(_document_record(scope, row) for row in rows)

    def count_documents(self, scope: Scope) -> int:
        with self._database.transaction(write=False) as connection:
            (count,) = connection.execute(
                _SQL_COUNT_DOCUMENTS, (scope.user_id, scope.workspace_id)
            ).fetchone()
        return int(count)

    def get_chunks(self, scope: Scope, document_id: str) -> tuple[Chunk, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_GET_CHUNKS, (scope.user_id, scope.workspace_id, document_id)
            ).fetchall()
        return tuple(_chunk(row) for row in rows)

    def get_chunk(self, scope: Scope, document_id: str, position: int) -> Chunk | None:
        with self._database.transaction(write=False) as connection:
            row = connection.execute(
                _SQL_GET_CHUNK, (scope.user_id, scope.workspace_id, document_id, position)
            ).fetchone()
        return None if row is None else _chunk(row)

    def remove_document(self, scope: Scope, document_id: str) -> bool:
        key = (scope.user_id, scope.workspace_id, document_id)
        with self._database.transaction(write=True) as connection:
            connection.execute(_SQL_DELETE_VECTORS, key)
            index = _ScopeIndex.of(scope)
            if self._table_exists(connection, index.name):
                connection.execute(index.delete, key)
            connection.execute(_SQL_DELETE_CHUNKS, key)
            return connection.execute(_SQL_DELETE_DOCUMENT, key).rowcount > 0

    # ================================================================ search
    def search(
        self, scope: Scope, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[ChunkHit, ...]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        query = _match_expression(terms)
        if query is None:
            return ()
        index = _ScopeIndex.of(scope)
        with self._database.transaction(write=False) as connection:
            if not self._table_exists(connection, index.name):
                return ()  # nothing was ever stored for this scope
            rows = connection.execute(
                index.search, (scope.user_id, scope.workspace_id, query, limit)
            ).fetchall()
        # Reported the other way up: a higher score is a better match. The
        # score is computed from this scope's index alone, so nothing another
        # scope stores can change it.
        return tuple(
            ChunkHit(document_id=str(document_id), position=int(position), score=-float(rank))
            for document_id, position, rank in rows
        )

    # ================================================================ embeddings
    def put_vectors(
        self,
        scope: Scope,
        document_id: str,
        *,
        model: str,
        vectors: Sequence[Sequence[float]],
        expected_hash: str | None = None,
    ) -> None:
        if not 0 < len(model) <= MAX_EMBEDDING_MODEL_CHARS:
            raise ValueError("an embedding model name must be 1 to 200 characters")
        blobs = [_encode_vector(vector) for vector in vectors]
        if len({len(blob) for blob in blobs}) > 1:
            raise ValueError("every embedding of one document must have the same dimensions")
        key = (scope.user_id, scope.workspace_id, document_id)
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_GET_DOCUMENT, key).fetchone()
            if row is None:
                raise StorageError(f"no document {document_id} to attach embeddings to")
            record = _document_record(scope, row)
            if expected_hash is not None and record.content_hash != expected_hash:
                # Another process replaced the text while these vectors were
                # being computed. The count can be the same by coincidence,
                # and the vectors would then describe chunks that are gone.
                raise StorageError(
                    f"document {document_id} changed while its embeddings were being "
                    "computed: they were not stored"
                )
            if len(blobs) != record.chunk_count:
                # The document changed between chunking and embedding, or the
                # caller embedded something else. Either way these vectors
                # don't describe these chunks.
                raise StorageError(
                    f"document {document_id} has {record.chunk_count} chunk(s) and "
                    f"{len(blobs)} embedding(s) were supplied"
                )
            connection.execute(_SQL_DELETE_VECTORS, key)
            connection.executemany(
                _SQL_INSERT_VECTOR,
                [
                    (*key, position, model, len(blob) // _FLOAT_BYTES, blob)
                    for position, blob in enumerate(blobs)
                ],
            )

    def has_vectors(self, scope: Scope, document_id: str, *, model: str) -> bool:
        key = (scope.user_id, scope.workspace_id, document_id)
        with self._database.transaction(write=False) as connection:
            row = connection.execute(_SQL_GET_DOCUMENT, key).fetchone()
            (count,) = connection.execute(_SQL_COUNT_VECTORS, (*key, model)).fetchone()
        return row is not None and int(count) == _document_record(scope, row).chunk_count > 0

    def load_vectors(self, scope: Scope, *, model: str) -> tuple[ChunkVector, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LOAD_VECTORS, (scope.user_id, scope.workspace_id, model)
            ).fetchall()
        return tuple(
            ChunkVector(
                document_id=str(document_id),
                position=int(position),
                vector=_decode_vector(blob, dimensions),
            )
            for document_id, position, dimensions, blob in rows
        )


def _find_document(connection: Connection, scope: Scope, source: str) -> DocumentRecord | None:
    row = connection.execute(
        _SQL_FIND_DOCUMENT, (scope.user_id, scope.workspace_id, source)
    ).fetchone()
    return None if row is None else _document_record(scope, row)


def _ensure_index(connection: Connection, scope: Scope) -> _ScopeIndex:
    """``scope``'s index, created and filled from its chunks if it is missing.

    Needs the write lock, so two processes can't both create it.
    """
    index = _ScopeIndex.of(scope)
    if connection.execute(_DDL_TABLE_EXISTS, (index.name,)).fetchone() is None:
        connection.execute(index.create)
        connection.execute(index.fill, (scope.user_id, scope.workspace_id))
    return index


def store_document(
    connection: Connection,
    scope: Scope,
    *,
    source: str,
    title: str,
    text: str,
    chunks: Sequence[str],
    digest: str,
    now: datetime,
    new_id: Callable[[], str] = _new_document_id,
) -> AddResult:
    """Store a document, or replace the one with the same ``source``, inside
    the caller's write transaction.

    The one place a document's rows are written. :class:`SQLiteKnowledgeStore`
    calls it for ``vanthor knowledge add``, and the proposal store calls it
    for a proposal a person accepted (ADR-0021, section 18), so that the
    document, the decision and its audit record are one write. The caller
    has validated the texts and holds the write lock.
    """
    existing = _find_document(connection, scope, source)
    if existing is not None and existing.content_hash == digest:
        return AddResult(record=existing, outcome=AddOutcome.UNCHANGED)
    moment = now.isoformat()
    index = _ensure_index(connection, scope)
    if existing is None:
        document_id = new_id()
        key = (scope.user_id, scope.workspace_id, document_id)
        connection.execute(
            _SQL_INSERT_DOCUMENT,
            (*key, source, title, digest, len(text), len(chunks), moment, moment),
        )
        outcome = AddOutcome.ADDED
    else:
        document_id = existing.id
        key = (scope.user_id, scope.workspace_id, document_id)
        # The old text goes completely: its chunks, its index entries
        # and its embeddings. Each is deleted by name as well as by
        # ON DELETE CASCADE, so nothing depends on a pragma.
        connection.execute(_SQL_DELETE_VECTORS, key)
        connection.execute(index.delete, key)
        connection.execute(_SQL_DELETE_CHUNKS, key)
        connection.execute(
            _SQL_UPDATE_DOCUMENT, (title, digest, len(text), len(chunks), moment, *key)
        )
        outcome = AddOutcome.UPDATED
    rows = [(*key, position, chunk) for position, chunk in enumerate(chunks)]
    connection.executemany(_SQL_INSERT_CHUNK, rows)
    connection.executemany(index.insert, rows)
    row = connection.execute(_SQL_GET_DOCUMENT, key).fetchone()
    if row is None:  # pragma: no cover - it was written in this transaction
        raise StorageError("a document disappeared while it was being stored")
    return AddResult(record=_document_record(scope, row), outcome=outcome)


def count_stored_documents(path: Path, scope: Scope) -> int:
    """How many documents ``scope`` has in the database at ``path``.

    Unlike creating a :class:`SQLiteKnowledgeStore`, this changes nothing: no
    file is created, no migration runs and no index is built. It is how
    ``vanthor run`` finds out whether there is any knowledge to retrieve
    before it touches a database that may only ever have held sessions.
    """
    if not path.is_file():
        return 0
    database = SQLiteDatabase(path, label="knowledge database")
    with database.transaction(write=False) as connection:
        if connection.execute(_DDL_TABLE_EXISTS, ("documents",)).fetchone() is None:
            return 0  # an older schema: sessions only
        (count,) = connection.execute(
            _SQL_COUNT_DOCUMENTS, (scope.user_id, scope.workspace_id)
        ).fetchone()
    return int(count)


def _match_expression(terms: Sequence[str]) -> str | None:
    """An FTS5 query that means "any of these words", or None with no words.

    Each term becomes an FTS5 *string*: wrapped in double quotes, with any
    double quote inside it doubled. Inside a string nothing is an operator,
    so a term such as ``NEAR``, ``user_id:x`` or ``"*`` is just text to look
    for. The expression itself is still passed as a bound parameter.
    """
    quoted = []
    for term in terms:
        cleaned = "".join(ch for ch in term if ch.isprintable()).strip()
        if cleaned:
            quoted.append('"' + cleaned.replace('"', '""') + '"')
    return " OR ".join(quoted[:MAX_SEARCH_TERMS]) or None


_FLOAT_BYTES = array("f").itemsize


def _encode_vector(vector: Sequence[float]) -> bytes:
    """A vector as little-endian float32 bytes. Not pickle: just the numbers."""
    if not 0 < len(vector) <= MAX_VECTOR_DIMENSIONS:
        raise ValueError(f"an embedding must have 1 to {MAX_VECTOR_DIMENSIONS} dimensions")
    try:
        values = array("f", vector)
    except (TypeError, OverflowError) as exc:
        raise ValueError("an embedding must be a sequence of numbers") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("an embedding must not contain NaN or infinity")
    if sys.byteorder == "big":  # pragma: no cover - no supported platform is big-endian
        values.byteswap()
    return values.tobytes()


def _decode_vector(blob: object, dimensions: object) -> tuple[float, ...]:
    """Read a stored vector back, trusting nothing about the row."""
    if (
        not isinstance(blob, bytes)
        or not isinstance(dimensions, int)
        or not 0 < dimensions <= MAX_VECTOR_DIMENSIONS
        or len(blob) != dimensions * _FLOAT_BYTES
    ):
        raise StorageError("a stored embedding does not have the size its row declares")
    values = array("f")
    values.frombytes(blob)
    if sys.byteorder == "big":  # pragma: no cover - no supported platform is big-endian
        values.byteswap()
    if not all(math.isfinite(value) for value in values):
        raise StorageError("a stored embedding contains a value that is not a number")
    return tuple(values)


def _timestamp(value: object) -> datetime:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise StorageError("a stored timestamp is not a valid date and time") from exc


def _document_record(scope: Scope, row: tuple[object, ...]) -> DocumentRecord:
    document_id, source, title, digest, char_count, chunk_count, created_at, updated_at = row
    try:
        return DocumentRecord(
            id=str(document_id),
            scope=scope,
            source=str(source),
            title=str(title),
            content_hash=str(digest),
            char_count=char_count,  # type: ignore[arg-type]  # validated by the model
            chunk_count=chunk_count,  # type: ignore[arg-type]  # validated by the model
            created_at=_timestamp(created_at),
            updated_at=_timestamp(updated_at),
        )
    except ValidationError as exc:
        raise StorageError("a stored document record is not valid") from exc


def _chunk(row: tuple[object, ...]) -> Chunk:
    position, text = row
    try:
        return Chunk(position=position, text=text)  # type: ignore[arg-type]  # validated
    except ValidationError as exc:
        raise StorageError("a stored chunk is not valid") from exc
