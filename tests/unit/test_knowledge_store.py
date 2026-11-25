"""The knowledge store's behavior, through the protocol (ADR-0017).

Written against :class:`KnowledgeStore`, like the session store's tests, so a
second adapter can be run through the same file.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import vanthor.memory.sqlite_knowledge as knowledge_module
from vanthor.core.errors import StorageError
from vanthor.core.messages import Message
from vanthor.memory import (
    AddOutcome,
    KnowledgeStore,
    Scope,
    SQLiteKnowledgeStore,
    SQLiteSessionStore,
    content_hash,
    count_stored_documents,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS

SCOPE = Scope(user_id="local", workspace_id="personal")
DEPLOY = ["The staging server listens on port 8443.", "Rollbacks are run by the on-call engineer."]
CATS = ["Cats sleep most of the day.", "A kitten purrs when it is content."]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def store(db: Path) -> SQLiteKnowledgeStore:
    ids = iter(f"doc_{number}" for number in range(1, 100))
    return SQLiteKnowledgeStore(db, clock=Clock(), id_factory=lambda: next(ids))


def raw(db: Path, sql: str, *parameters: object) -> list[tuple[object, ...]]:
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        return connection.execute(sql, parameters).fetchall()


def put(store: KnowledgeStore, source: str, chunks: list[str], scope: Scope = SCOPE):
    return store.put_document(
        scope, source=source, title=Path(source).name, text="\n\n".join(chunks), chunks=chunks
    )


# ---------------------------------------------------------------- documents
def test_the_adapter_implements_the_protocol(store):
    assert isinstance(store, KnowledgeStore)


def test_a_new_document_is_stored_with_its_chunks(store):
    result = put(store, "/notes/deploy.md", DEPLOY)
    record = result.record
    assert result.outcome is AddOutcome.ADDED
    assert (record.id, record.title, record.source) == ("doc_1", "deploy.md", "/notes/deploy.md")
    assert record.chunk_count == 2 and record.char_count == len("\n\n".join(DEPLOY))
    assert record.content_hash == content_hash("\n\n".join(DEPLOY))
    assert record.created_at == record.updated_at
    assert [(c.position, c.text) for c in store.get_chunks(SCOPE, "doc_1")] == list(
        enumerate(DEPLOY)
    )
    assert store.get_document(SCOPE, "doc_1") == record
    assert store.get_chunk(SCOPE, "doc_1", 1).text == DEPLOY[1]
    assert store.get_chunk(SCOPE, "doc_1", 2) is None
    assert store.count_documents(SCOPE) == 1


def test_adding_the_same_text_again_changes_nothing(store):
    first = put(store, "/notes/deploy.md", DEPLOY).record
    again = put(store, "/notes/deploy.md", DEPLOY)
    assert again.outcome is AddOutcome.UNCHANGED
    assert again.record == first  # same ID, same timestamps
    assert store.count_documents(SCOPE) == 1


def test_adding_changed_text_replaces_the_chunks_and_keeps_the_id(store):
    first = put(store, "/notes/deploy.md", DEPLOY).record
    changed = ["The staging server now listens on port 9000."]
    result = put(store, "/notes/deploy.md", changed)
    assert result.outcome is AddOutcome.UPDATED
    assert result.record.id == first.id
    assert result.record.created_at == first.created_at
    assert result.record.updated_at > first.updated_at
    assert result.record.content_hash != first.content_hash
    assert [c.text for c in store.get_chunks(SCOPE, first.id)] == changed
    # The index follows: the old text is gone from search, the new text is found.
    assert store.search(SCOPE, ["8443"]) == ()
    assert store.search(SCOPE, ["rollbacks"]) == ()
    assert [(h.document_id, h.position) for h in store.search(SCOPE, ["9000"])] == [(first.id, 0)]


def test_documents_are_listed_most_recently_changed_first(store):
    put(store, "/a.md", DEPLOY)
    put(store, "/b.md", CATS)
    put(store, "/a.md", ["Changed."])
    assert [r.source for r in store.list_documents(SCOPE)] == ["/a.md", "/b.md"]
    assert [r.source for r in store.list_documents(SCOPE, limit=1)] == ["/a.md"]
    with pytest.raises(ValueError, match="limit"):
        store.list_documents(SCOPE, limit=0)


def test_removing_a_document_removes_everything_about_it(store, db):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    store.put_vectors(SCOPE, record.id, model="m", vectors=[[1.0, 0.0], [0.0, 1.0]])
    put(store, "/notes/cats.md", CATS)
    assert store.remove_document(SCOPE, record.id) is True
    assert store.get_document(SCOPE, record.id) is None
    assert store.get_chunks(SCOPE, record.id) == ()
    assert store.search(SCOPE, ["staging"]) == ()
    assert store.load_vectors(SCOPE, model="m") == ()
    for table in ("chunks", "chunks_fts", "chunk_vectors"):
        count = raw(
            db,
            f"SELECT COUNT(*) FROM {table} WHERE document_id = ?",  # noqa: S608 - fixed names
            record.id,
        )
        assert count == [(0,)], table
    assert raw(db, "SELECT COUNT(*) FROM documents") == [(1,)]
    assert raw(db, "SELECT COUNT(*) FROM chunks_fts") == [(2,)]
    assert store.remove_document(SCOPE, record.id) is False  # already gone


def test_a_missing_document_is_none_or_empty_not_an_error(store):
    assert store.get_document(SCOPE, "doc_nope") is None
    assert store.get_chunks(SCOPE, "doc_nope") == ()
    assert store.get_chunk(SCOPE, "doc_nope", 0) is None
    assert store.remove_document(SCOPE, "doc_nope") is False
    assert store.has_vectors(SCOPE, "doc_nope", model="m") is False


@pytest.mark.parametrize(
    "arguments",
    [
        {"chunks": []},
        {"chunks": ["fine", "  "]},
        {"source": ""},
        {"source": "x" * 1025},
        {"title": ""},
        {"title": "t" * 201},
    ],
)
def test_a_document_that_cannot_be_stored_is_refused_before_anything_is_written(store, arguments):
    document = {"source": "/a.md", "title": "a.md", "text": "fine", "chunks": ["fine"]} | arguments
    with pytest.raises(ValueError):
        store.put_document(SCOPE, **document)
    assert store.count_documents(SCOPE) == 0


# ---------------------------------------------------------------- search
def test_search_ranks_the_chunk_with_more_of_the_terms_first(store):
    put(store, "/notes/deploy.md", DEPLOY)
    put(store, "/notes/cats.md", CATS)
    hits = store.search(SCOPE, ["staging", "server", "port"])
    assert [(h.document_id, h.position) for h in hits] == [("doc_1", 0)]
    both = store.search(SCOPE, ["kitten", "engineer", "purrs"])
    assert [(h.document_id, h.position) for h in both] == [("doc_2", 1), ("doc_1", 1)]
    assert both[0].score > both[1].score  # higher is better


def test_search_matches_word_forms_case_and_accents(store):
    put(store, "/a.md", ["Deploying the Café servers.", "Nothing relevant here."])
    for term in ("deploy", "DEPLOYED", "cafe", "server"):
        assert [(h.document_id, h.position) for h in store.search(SCOPE, [term])] == [("doc_1", 0)]


def test_search_with_no_usable_terms_finds_nothing(store):
    put(store, "/a.md", DEPLOY)
    assert store.search(SCOPE, []) == ()
    assert store.search(SCOPE, ["", "  ", "\x00"]) == ()
    assert store.search(SCOPE, ["unicorn"]) == ()
    with pytest.raises(ValueError, match="limit"):
        store.search(SCOPE, ["staging"], limit=0)


def test_search_respects_its_limit(store):
    put(store, "/a.md", [f"The server number {index} is up." for index in range(10)])
    assert len(store.search(SCOPE, ["server"], limit=3)) == 3
    assert len(store.search(SCOPE, ["server"])) == 10


@pytest.mark.parametrize(
    "term",
    [
        'staging" OR "cats',
        "staging OR cats",
        "NEAR(staging cats)",
        "user_id:local",
        "text:cats",
        "cat*",
        "(",
        '"',
        "-staging",
        "^staging",
        "staging AND NOT cats",
    ],
)
def test_a_search_term_is_never_read_as_query_syntax(store, term):
    """FTS5 has operators. A term is text to find, whatever it looks like."""
    put(store, "/notes/deploy.md", DEPLOY)
    put(store, "/notes/cats.md", CATS)
    hits = store.search(SCOPE, [term])  # must not raise an FTS5 syntax error
    # As a phrase, none of these occurs in the stored text, except the ones
    # that are a stored word once the punctuation is gone.
    expected = {"-staging": [("doc_1", 0)], "^staging": [("doc_1", 0)]}.get(term, [])
    if term == "cat*":
        expected = [("doc_2", 0)]  # "cat" stems to the stored "cats": no prefix search involved
    assert [(h.document_id, h.position) for h in hits] == expected


def test_the_number_of_search_terms_is_bounded(store):
    put(store, "/a.md", ["alpha"])
    many = [f"word{index}" for index in range(knowledge_module.MAX_SEARCH_TERMS)] + ["alpha"]
    assert store.search(SCOPE, many) == ()  # "alpha" is past the cap
    assert len(store.search(SCOPE, ["alpha", *many])) == 1


# ---------------------------------------------------------------- embeddings
def test_vectors_round_trip_as_float32(store, db):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    assert store.has_vectors(SCOPE, record.id, model="embed-a") is False
    store.put_vectors(SCOPE, record.id, model="embed-a", vectors=[[0.5, -1.25, 3.0], [1, 2, 3]])
    assert store.has_vectors(SCOPE, record.id, model="embed-a") is True
    loaded = store.load_vectors(SCOPE, model="embed-a")
    assert [(v.document_id, v.position, v.vector) for v in loaded] == [
        (record.id, 0, (0.5, -1.25, 3.0)),
        (record.id, 1, (1.0, 2.0, 3.0)),
    ]
    # Stored as 4 bytes per number, little-endian: not a pickle, just floats.
    ((blob, dimensions),) = raw(
        db, "SELECT vector, dimensions FROM chunk_vectors WHERE position = 0"
    )
    assert dimensions == 3 and len(blob) == 12
    assert blob == b"\x00\x00\x00\x3f\x00\x00\xa0\xbf\x00\x00\x40\x40"


def test_vectors_of_another_model_are_never_returned(store):
    """The model is part of what a vector means. Two models are two spaces."""
    record = put(store, "/notes/deploy.md", DEPLOY).record
    store.put_vectors(SCOPE, record.id, model="embed-a", vectors=[[1.0, 0.0], [0.0, 1.0]])
    assert store.load_vectors(SCOPE, model="embed-b") == ()
    assert store.has_vectors(SCOPE, record.id, model="embed-b") is False
    # Embedding with the new model replaces the old vectors: one set per document.
    store.put_vectors(SCOPE, record.id, model="embed-b", vectors=[[1.0] * 3, [2.0] * 3])
    assert store.load_vectors(SCOPE, model="embed-a") == ()
    assert len(store.load_vectors(SCOPE, model="embed-b")) == 2


def test_changing_a_document_drops_the_vectors_of_its_old_text(store):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    store.put_vectors(SCOPE, record.id, model="m", vectors=[[1.0, 0.0], [0.0, 1.0]])
    put(store, "/notes/deploy.md", ["Entirely new text."])
    assert store.load_vectors(SCOPE, model="m") == ()
    assert store.has_vectors(SCOPE, record.id, model="m") is False


def test_vectors_must_match_the_documents_chunks(store):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    with pytest.raises(StorageError, match="2 chunk"):
        store.put_vectors(SCOPE, record.id, model="m", vectors=[[1.0, 0.0]])
    with pytest.raises(StorageError, match="no document"):
        store.put_vectors(SCOPE, "doc_nope", model="m", vectors=[[1.0]])
    assert store.load_vectors(SCOPE, model="m") == ()


@pytest.mark.parametrize(
    "vectors",
    [
        [[1.0, 2.0], [1.0]],  # different dimensions
        [[], []],
        [[float("nan"), 1.0], [1.0, 1.0]],
        [[float("inf"), 1.0], [1.0, 1.0]],
        [[1e300, 1.0], [1.0, 1.0]],  # not representable as float32
        [["a", "b"], [1.0, 1.0]],
        [[1.0] * 8193, [1.0] * 8193],
    ],
)
def test_vectors_that_are_not_usable_numbers_are_refused(store, vectors):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    with pytest.raises(ValueError):
        store.put_vectors(SCOPE, record.id, model="m", vectors=vectors)
    assert store.load_vectors(SCOPE, model="m") == ()


@pytest.mark.parametrize("model", ["", "m" * 201])
def test_an_embedding_model_name_is_bounded(store, model):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    with pytest.raises(ValueError, match="model name"):
        store.put_vectors(SCOPE, record.id, model=model, vectors=[[1.0], [1.0]])


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE chunk_vectors SET vector = x'00000000'",  # shorter than declared
        "UPDATE chunk_vectors SET dimensions = 3",
        "UPDATE chunk_vectors SET vector = 'text'",
        "UPDATE chunk_vectors SET vector = x'0000c07f0000803f'",  # NaN inside
    ],
)
def test_a_stored_vector_that_was_edited_is_a_storage_error(store, db, tamper):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    store.put_vectors(SCOPE, record.id, model="m", vectors=[[1.0, 0.0], [0.0, 1.0]])
    raw(db, tamper)
    with pytest.raises(StorageError, match="stored embedding"):
        store.load_vectors(SCOPE, model="m")


# ---------------------------------------------------------------- the file
def test_stored_rows_that_were_edited_are_storage_errors(store, db):
    record = put(store, "/notes/deploy.md", DEPLOY).record
    raw(db, "UPDATE chunks SET text = '' WHERE position = 0")
    with pytest.raises(StorageError, match="stored chunk"):
        store.get_chunks(SCOPE, record.id)
    raw(db, "UPDATE documents SET updated_at = 'yesterday'")
    with pytest.raises(StorageError, match="timestamp"):
        store.get_document(SCOPE, record.id)
    raw(db, "UPDATE documents SET updated_at = created_at, title = ''")
    with pytest.raises(StorageError, match="document record"):
        store.list_documents(SCOPE)


def test_sessions_and_knowledge_share_one_database_file(db):
    sessions = SQLiteSessionStore(db)
    sessions.append_messages(
        SCOPE,
        "ses_1",
        execution_id="exe_1",
        messages=[Message.user("hi"), Message.assistant("Hello.")],
        expected_count=0,
        title="hi",
    )
    knowledge = SQLiteKnowledgeStore(db)
    put(knowledge, "/a.md", DEPLOY)
    assert len(sessions.load_messages(SCOPE, "ses_1")) == 2
    assert knowledge.count_documents(SCOPE) == 1
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]


def test_a_database_from_before_knowledge_is_migrated_and_keeps_its_sessions(db, monkeypatch):
    """A file written by the sessions slice (schema 1) gains the knowledge tables."""
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:1])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 1)
        old = SQLiteSessionStore(db)
        old.append_messages(
            SCOPE,
            "ses_1",
            execution_id="exe_1",
            messages=[Message.user("hi"), Message.assistant("Hello.")],
            expected_count=0,
            title="hi",
        )
    assert raw(db, "PRAGMA user_version") == [(1,)]
    assert count_stored_documents(db, SCOPE) == 0  # and looking didn't migrate it
    assert raw(db, "PRAGMA user_version") == [(1,)]

    store = SQLiteKnowledgeStore(db)
    assert raw(db, "PRAGMA user_version") == [(2,)]
    put(store, "/a.md", DEPLOY)
    assert [m.message.text for m in SQLiteSessionStore(db).load_messages(SCOPE, "ses_1")] == [
        "hi",
        "Hello.",
    ]


def test_counting_stored_documents_creates_and_changes_nothing(db, store):
    assert count_stored_documents(db.with_name("absent.db"), SCOPE) == 0
    assert not db.with_name("absent.db").exists()
    put(store, "/a.md", DEPLOY)
    assert count_stored_documents(db, SCOPE) == 1
    assert count_stored_documents(db, Scope(user_id="other", workspace_id="personal")) == 0


def test_the_search_index_is_rebuilt_from_the_chunks_when_it_is_missing(db, store):
    """The index is derived data: dropping it loses nothing."""
    put(store, "/notes/deploy.md", DEPLOY)
    other = Scope(user_id="bob", workspace_id="personal")
    put(store, "/notes/cats.md", CATS, scope=other)
    raw(db, "DROP TABLE chunks_fts")
    reopened = SQLiteKnowledgeStore(db)
    assert [(h.document_id, h.position) for h in reopened.search(SCOPE, ["staging"])] == [
        ("doc_1", 0)
    ]
    # Rebuilt for every scope, and each row kept its own scope.
    assert reopened.search(SCOPE, ["kitten"]) == ()
    assert len(reopened.search(other, ["kitten"])) == 1


def test_a_sqlite_without_fts5_is_reported_clearly(db, monkeypatch):
    monkeypatch.setattr(
        knowledge_module,
        "_DDL_CREATE_INDEX",
        "CREATE VIRTUAL TABLE chunks_fts USING fts5_not_compiled_in(text)",
    )
    with pytest.raises(StorageError, match="FTS5") as failure:
        SQLiteKnowledgeStore(db)
    assert "uv python install" in failure.value.message
    # Sessions don't need the index, so they still work on this Python.
    assert SQLiteSessionStore(db).list_sessions(SCOPE) == ()


def test_another_index_failure_is_passed_on_as_it_is(db, monkeypatch):
    monkeypatch.setattr(knowledge_module, "_DDL_CREATE_INDEX", "CREATE VIRTUAL TABLE oops")
    with pytest.raises(StorageError, match="knowledge database"):
        SQLiteKnowledgeStore(db)


def test_this_pythons_sqlite_has_fts5():
    """What the knowledge store needs from the interpreter CI runs on, Windows included."""
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize = 'porter')")
        connection.execute("INSERT INTO probe (text) VALUES ('deploying servers')")
        assert connection.execute(
            "SELECT bm25(probe) < 0 FROM probe WHERE probe MATCH ?", ('"deploy"',)
        ).fetchall() == [(1,)]


def test_no_connection_is_left_open(db, store):
    put(store, "/a.md", DEPLOY)
    store.search(SCOPE, ["staging"])
    # Windows refuses to delete a file that is still open.
    db.unlink()
    assert not db.exists()
