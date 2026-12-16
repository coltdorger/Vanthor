"""The assistant's store, its bounds and the local-only mark (ADR-0024,
sections 14, 9.4 and 19). A real SQLite file in a temporary directory."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vanthor.core.errors import SessionConflict, StorageError
from vanthor.core.messages import Message
from vanthor.memory.assistant import (
    DEFAULT_TOTAL_CHARS,
    EXTERNAL_KINDS,
    MAX_FACT_CHARS,
    MAX_PIECE_CHARS,
    MAX_SUMMARY_CHARS,
    NewPiece,
    caps_for,
    rank_by_words,
    words_of,
)
from vanthor.memory.recall import RecallView
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS, SQLiteSessionStore
from vanthor.memory.sqlite_agents import READABLE_VERSIONS
from vanthor.memory.sqlite_assistant import (
    ANCHOR_VERSION,
    ASSISTANT_VERSION,
    SQLiteAssistantStore,
    has_assistant_tables,
)
from vanthor.memory.sqlite_marks import read_local_only, write_local_only
from vanthor.memory.store import NO_REVISION, Scope

ME = Scope(user_id="ada", workspace_id="home")
OTHER = Scope(user_id="ada", workspace_id="work")
WHEN = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ASSISTANT_TABLES = {
    "assistant_facts",
    "assistant_summaries",
    "assistant_pieces",
    "assistant_progress",
    "assistant_vectors",
    "assistant_targets",
    "assistant_handoffs",
    "workspace_marks",
}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def tables(db: Path) -> set[str]:
    return {row[0] for row in raw(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def summarise(
    store: SQLiteAssistantStore,
    scope: Scope,
    session: str,
    word: str,
    at: int = 0,
    revision: str = NO_REVISION,
):
    """A summary of a session. Most tests here store no turns, so the
    session has no revision: the store is told so."""
    return store.store_summary(
        scope,
        session,
        text=f"They talked about {word}.",
        first_position=at,
        last_position=at + 1,
        covers_from=WHEN,
        covers_to=WHEN,
        pieces=[NewPiece(position=at, said_at=WHEN, text=f"Tell me about {word} please")],
        actor="user:test",
        revision=revision,
    )


# ------------------------------------------------------------------ migration
def test_migration_22_adds_the_assistants_tables_and_changes_no_other(db, monkeypatch):
    assert MIGRATIONS[21].version == 22 == ASSISTANT_VERSION
    # Migration 24 (slice 8, the members list) came after: this test and the
    # next stop at 23, which is what they are about.
    assert MIGRATIONS[22].version == 23 == ANCHOR_VERSION and LATEST_VERSION == 26
    assert {21, 22, 23, 24} <= READABLE_VERSIONS
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:21])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 21)
        SQLiteAssistantStore(db)
    assert raw(db, "PRAGMA user_version") == [(21,)]
    before = dict(raw(db, "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert not ASSISTANT_TABLES & before.keys()
    # A version 21 database has no memory and no mark, and looking makes none.
    assert has_assistant_tables(db) is False
    assert read_local_only(db, ME) is False
    assert raw(db, "PRAGMA user_version") == [(21,)]

    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:23])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 23)
        SQLiteAssistantStore(db)
    assert raw(db, "PRAGMA user_version") == [(23,)]
    after = dict(raw(db, "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert {name: sql for name, sql in after.items() if name in before} == before
    added = {name for name in after if name not in before}
    assert {name for name in added if name in tables(db)} == ASSISTANT_TABLES
    assert all(name.startswith(("assistant_", "workspace_marks", "idx_")) for name in added)
    assert has_assistant_tables(db) is True


def test_migration_23_adds_two_columns_and_a_version_22_database_is_read_as_it_is(db, monkeypatch):
    """ADR-0024, decision 95: the anchor of a summary mark and the role of a
    recalled piece. What a version 22 database holds keeps its meaning."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:22])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 22)
        SQLiteAssistantStore(db)
    assert raw(db, "PRAGMA user_version") == [(22,)]
    key = ("ada", "home")
    raw(
        db,
        "INSERT INTO assistant_pieces (user_id, workspace_id, id, session_id, position, "
        "said_at, text) VALUES (?, ?, 'trn_old', 'assistant', 0, ?, 'Tell me about zebras')",
        *key,
        WHEN.isoformat(),
    )
    raw(
        db,
        "INSERT INTO assistant_progress (user_id, workspace_id, session_id, "
        "summarised_through) VALUES (?, ?, 'assistant', 2)",
        *key,
    )
    # A store that only looks reads it as it is, and migrates nothing.
    reader = SQLiteAssistantStore(db, read_only=True)
    (piece,) = reader.pieces(ME, "assistant")
    assert (piece.id, piece.role) == ("trn_old", "")
    (found,) = reader.search(ME, "assistant", ["zebras"])
    assert found.role == "" and reader.get_found(ME, "assistant", "trn_old").role == ""
    assert reader.summary_mark(ME, "assistant") == (2, "")
    assert raw(db, "PRAGMA user_version") == [(22,)]
    before = dict(raw(db, "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))

    # Up to migration 23 and no further: migration 24 (slice 8) adds tables
    # of its own, and this is about what 23 changed.
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:23])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 23)
        store = SQLiteAssistantStore(db)
    assert raw(db, "PRAGMA user_version") == [(23,)]
    after = dict(raw(db, "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert after.keys() == before.keys()
    assert {name for name in after if after[name] != before[name]} == {
        "assistant_pieces",
        "assistant_progress",
    }
    # The old rows are as they were: no role, no anchor.
    assert store.pieces(ME, "assistant")[0].role == ""
    assert store.summary_mark(ME, "assistant") == (2, "")
    with pytest.raises(sqlite3.IntegrityError):
        raw(db, "UPDATE assistant_pieces SET role = 'system'")


def test_a_mark_keeps_the_anchor_it_was_given_and_a_piece_its_role(db):
    store = SQLiteAssistantStore(db)
    assert store.summary_mark(ME, "assistant") == (0, "")
    _summary, pieces = store.store_summary(
        ME,
        "assistant",
        text="They talked about zebras.",
        first_position=0,
        last_position=3,
        covers_from=WHEN,
        covers_to=WHEN,
        pieces=[
            NewPiece(position=0, said_at=WHEN, text="Tell me about zebras", role="person"),
            NewPiece(position=0, said_at=WHEN, text="Zebras have stripes", role="assistant"),
        ],
        actor="assistant",
        revision=NO_REVISION,
        anchor="a" * 64,
    )
    assert [piece.role for piece in pieces] == ["person", "assistant"]
    assert store.summary_mark(ME, "assistant") == (4, "a" * 64)
    assert store.summarised_through(ME, "assistant") == 4
    assert store.summary_mark(OTHER, "assistant") == (0, "")
    found = {item.role: item for item in store.search(ME, "assistant", ["zebras"])}
    assert set(found) == {"person", "assistant"}
    view = RecallView(store, "assistant")
    assert "SAID BY THE PERSON" in view.get_document(ME, found["person"].id).title
    assert "WRITTEN BY THE ASSISTANT" in view.get_document(ME, found["assistant"].id).title


def test_forgetting_a_summary_removes_the_pieces_and_embeddings_of_its_range_only(db):
    """ADR-0024, decision 101 (review finding L4)."""
    store = SQLiteAssistantStore(db, digest=lambda text: "digest")
    first, first_pieces = summarise(store, ME, "assistant", "zebras", at=0)
    second, second_pieces = summarise(store, ME, "assistant", "quokkas", at=2)
    _elsewhere, other_pieces = summarise(store, ME, "other", "zebras", at=0)
    for piece in (*first_pieces, *second_pieces, *other_pieces):
        store.put_vector(ME, "turn", piece.id, model="m", vector=[1.0, 0.0])
    assert store.forget_summary(ME, "sum_missing", actor="u") is None
    assert store.forget_summary(OTHER, first.id, actor="u") is None
    assert store.forget_summary(ME, first.id, actor="u") == len(first_pieces) == 1
    assert [piece.id for piece in store.pieces(ME, "assistant")] == [second_pieces[0].id]
    assert [piece.id for piece in store.pieces(ME, "other")] == [other_pieces[0].id]
    kept = {row[0] for row in raw(db, "SELECT ref_id FROM assistant_vectors")}
    assert kept == {second_pieces[0].id, other_pieces[0].id}
    assert [item.id for item in store.list_summaries(ME, "assistant")] == [second.id]
    # The turns stay summarised: the mark does not move back.
    assert store.summarised_through(ME, "assistant") == 4
    (data,) = raw(db, "SELECT data FROM audit_log ORDER BY sequence DESC LIMIT 1")[0]
    assert '"pieces":1' in data and "zebras" not in data


def test_a_store_that_only_looks_creates_nothing_and_writes_nothing(db):
    SQLiteAssistantStore(db).add_fact(ME, "The cat is called Miso", origin="person", actor="u")
    reader = SQLiteAssistantStore(db, read_only=True)
    assert [fact.text for fact in reader.list_facts(ME)] == ["The cat is called Miso"]
    with pytest.raises(StorageError):
        reader.add_fact(ME, "another", origin="person", actor="u")
    assert has_assistant_tables(db.parent / "missing.db") is False


# ---------------------------------------------------------------------- facts
def test_a_fact_is_stored_word_for_word_and_belongs_to_one_workspace(db):
    store = SQLiteAssistantStore(db)
    text = "  Flights:  always aisle seats, never before 7am  "
    fact = store.add_fact(ME, text, origin="person", actor="user:test")
    assert store.get_fact(ME, fact.id).text == text
    assert store.list_facts(OTHER) == () and store.get_fact(OTHER, fact.id) is None
    assert store.edit_fact(OTHER, fact.id, "changed", actor="u") is False
    assert store.pin_fact(OTHER, fact.id, True, actor="u") is False
    assert store.forget_fact(OTHER, fact.id, actor="u") is False
    assert store.get_fact(ME, fact.id).text == text


def test_a_fact_has_a_bound_and_is_refused_not_cut(db):
    store = SQLiteAssistantStore(db)
    with pytest.raises(StorageError):
        store.add_fact(ME, "x" * (MAX_FACT_CHARS + 1), origin="person", actor="u")
    with pytest.raises(StorageError):
        store.add_fact(ME, "   ", origin="person", actor="u")
    fact = store.add_fact(ME, "x" * MAX_FACT_CHARS, origin="model", actor="u")
    with pytest.raises(StorageError):
        store.edit_fact(ME, fact.id, "y" * (MAX_FACT_CHARS + 1), actor="u")
    assert store.get_fact(ME, fact.id).text == "x" * MAX_FACT_CHARS
    assert raw(db, "SELECT COUNT(*) FROM assistant_facts") == [(1,)]


def test_forgetting_a_fact_removes_the_row_and_its_embedding_and_audits_no_text(db):
    digest = lambda text: f"digest-of-{len(text)}"  # noqa: E731
    store = SQLiteAssistantStore(db, digest=digest)
    fact = store.add_fact(ME, "The door code is on the fridge", origin="person", actor="u")
    store.put_vector(ME, "fact", fact.id, model="m", vector=[0.1, 0.2])
    assert store.forget_fact(ME, fact.id, actor="user:test") is True
    assert raw(db, "SELECT COUNT(*) FROM assistant_facts") == [(0,)]
    assert raw(db, "SELECT COUNT(*) FROM assistant_vectors") == [(0,)]
    with pytest.raises(StorageError):
        store.put_vector(ME, "fact", fact.id, model="m", vector=[0.1, 0.2])
    dump = "\n".join(str(row) for row in raw(db, "SELECT * FROM audit_log"))
    assert "assistant.memory.forgotten" in dump and "digest-of-30" in dump
    assert "fridge" not in dump


# ------------------------------------------------------ summaries and recall
def test_a_summary_is_cut_to_its_bound_and_stored_with_its_pieces_and_progress(db):
    store = SQLiteAssistantStore(db)
    summary, pieces = store.store_summary(
        ME,
        "assistant",
        text="s" * (MAX_SUMMARY_CHARS + 500),
        first_position=0,
        last_position=3,
        covers_from=WHEN,
        covers_to=WHEN,
        pieces=[NewPiece(position=0, said_at=WHEN, text="p" * MAX_PIECE_CHARS)],
        actor="u",
        revision=NO_REVISION,
    )
    assert len(summary.text) == MAX_SUMMARY_CHARS and summary.level == 1
    # Progress is the position the next summary starts at.
    assert len(pieces) == 1 and store.summarised_through(ME, "assistant") == 4
    assert store.summarised_through(ME, "other") == 0
    with pytest.raises(StorageError):
        store.store_summary(
            ME,
            "assistant",
            text="   ",
            first_position=4,
            last_position=5,
            covers_from=WHEN,
            covers_to=WHEN,
            pieces=[],
            actor="u",
            revision=NO_REVISION,
        )
    assert store.summarised_through(ME, "assistant") == 4


def test_recall_is_bound_to_one_conversation_of_one_workspace(db):
    store = SQLiteAssistantStore(db)
    summarise(store, ME, "assistant", "zebras")
    summarise(store, ME, "work", "quokkas")
    summarise(store, OTHER, "assistant", "narwhals")
    fact = store.add_fact(ME, "Zebras are the favourite animal", origin="person", actor="u")
    pinned = store.add_fact(ME, "Pinned zebras note", origin="person", actor="u", pinned=True)

    found = store.search(ME, "assistant", ["zebras", "quokkas", "narwhals"])
    assert {item.kind for item in found} == {"fact", "turn"}
    texts = " ".join(item.text for item in found)
    assert "zebras" in texts and "quokkas" not in texts and "narwhals" not in texts
    # A pinned fact is always sent, so a search never returns it.
    assert pinned.id not in {item.id for item in found}
    # The same holds through the view the shared ranking code is handed.
    (theirs,) = store.pieces(ME, "work")
    assert store.get_found(ME, "assistant", theirs.id) is None
    assert store.get_found(ME, "work", theirs.id).text == theirs.text
    store.put_vector(ME, "turn", theirs.id, model="m", vector=[1.0, 0.0])
    store.put_vector(ME, "fact", fact.id, model="m", vector=[0.0, 1.0])
    view = RecallView(store, "assistant")
    assert [vector.document_id for vector in view.load_vectors(ME, model="m")] == [fact.id]
    assert store.load_vectors(OTHER, "assistant", model="m") == ()


def test_forgetting_a_conversation_removes_what_was_made_of_it_and_keeps_facts(db):
    store = SQLiteAssistantStore(db)
    summarise(store, ME, "assistant", "zebras")
    summarise(store, ME, "work", "quokkas")
    (piece,) = store.pieces(ME, "assistant")
    store.put_vector(ME, "turn", piece.id, model="m", vector=[1.0])
    fact = store.add_fact(ME, "kept", origin="person", actor="u")
    # No turns are stored here, only what was made of them.
    gone = store.forget_session(ME, "assistant", actor="u", revision=NO_REVISION)
    assert gone == {"messages": 0, "summaries": 1, "pieces": 1, "handoffs": 0}
    assert store.list_summaries(ME, "assistant") == () and store.pieces(ME, "assistant") == ()
    assert raw(db, "SELECT COUNT(*) FROM assistant_vectors") == [(0,)]
    assert len(store.list_summaries(ME, "work")) == 1
    assert store.get_fact(ME, fact.id) is not None
    assert store.summarised_through(ME, "assistant") == 0


def test_forgetting_takes_the_turns_too_and_only_at_the_revision_that_was_shown(db):
    """B09: one write for the turns and what was made of them, bound to the
    session as it was read."""
    sessions, store = SQLiteSessionStore(db), SQLiteAssistantStore(db)
    turn = [Message.user("Tell me about zebras please"), Message.assistant("They have stripes.")]
    for scope in (ME, OTHER):
        made = sessions.append_messages(
            scope, "assistant", execution_id="e1", messages=turn, expected_count=0, title="z"
        )
        # A summary is stored only of the session as it was read.
        for stale in (NO_REVISION, "not-a-revision"):
            with pytest.raises(SessionConflict):
                summarise(store, scope, "assistant", "zebras", revision=stale)
        assert store.list_summaries(scope, "assistant") == ()
        assert store.pieces(scope, "assistant") == ()
        summarise(store, scope, "assistant", "zebras", revision=made.revision)
    shown = sessions.get_session(ME, "assistant").revision
    # A second turn arrives after the session was read.
    sessions.append_messages(
        ME, "assistant", execution_id="e2", messages=turn, expected_count=2, title="z"
    )
    theirs = sessions.get_session(OTHER, "assistant").revision
    for stale in (shown, NO_REVISION, theirs, "not-a-revision"):
        with pytest.raises(SessionConflict):
            store.forget_session(ME, "assistant", actor="u", revision=stale)
    assert len(sessions.load_messages(ME, "assistant")) == 4
    assert (
        len(store.list_summaries(ME, "assistant")) == 1 and len(store.pieces(ME, "assistant")) == 1
    )
    assert store.summarised_through(ME, "assistant") == 2
    assert raw(db, "SELECT COUNT(*) FROM audit_log WHERE type = 'assistant.memory.forgotten'") == [
        (0,)
    ]

    now = sessions.get_session(ME, "assistant").revision
    gone = store.forget_session(ME, "assistant", actor="u", revision=now)
    assert gone == {"messages": 4, "summaries": 1, "pieces": 1, "handoffs": 0}
    assert sessions.get_session(ME, "assistant") is None
    assert sessions.load_messages(ME, "assistant") == ()
    assert store.list_summaries(ME, "assistant") == () and store.pieces(ME, "assistant") == ()
    # The conversation of the same name in the other workspace is whole.
    assert len(sessions.load_messages(OTHER, "assistant")) == 2
    assert len(store.list_summaries(OTHER, "assistant")) == 1
    # And a run that loaded the deleted conversation can't write it back.
    with pytest.raises(SessionConflict):
        sessions.append_messages(
            ME,
            "assistant",
            execution_id="e3",
            messages=turn,
            expected_count=4,
            title="z",
            expected_revision=now,
        )


# -------------------------------------------------------------- the allow list
def test_an_external_kind_is_only_ever_an_external_target(db):
    store = SQLiteAssistantStore(db)
    assert store.allow_target(ME, "grok", "external", actor="u") is True
    assert store.allow_target(ME, "grok", "external", actor="u") is False
    with pytest.raises(StorageError):
        store.allow_target(ME, "cursor", "agent", actor="u")
    with pytest.raises(StorageError):
        store.allow_target(ME, "researcher", "external", actor="u")
    assert [(t.name, t.kind) for t in store.list_targets(ME)] == [("grok", "external")]
    assert store.list_targets(OTHER) == ()
    assert store.remove_target(OTHER, "grok", actor="u") is False
    assert store.remove_target(ME, "grok", actor="u") is True
    assert set(EXTERNAL_KINDS) == {"claude_code", "cursor", "grok"}


# ------------------------------------------------------------- local-only mark
def test_the_mark_is_per_workspace_audited_and_missing_means_not_marked(db):
    assert read_local_only(db, ME) is False and not db.exists()
    assert write_local_only(db, ME, True, actor="user:test") is True
    assert write_local_only(db, ME, True, actor="user:test") is False
    assert read_local_only(db, ME) is True and read_local_only(db, OTHER) is False
    assert write_local_only(db, ME, False, actor="user:test") is True
    assert read_local_only(db, ME) is False
    events = [row[0] for row in raw(db, "SELECT type FROM audit_log ORDER BY sequence")]
    assert events == ["workspace.local_only", "workspace.local_only"]


# ------------------------------------------------------------ caps and ranking
def test_caps_are_the_constants_at_the_default_and_shares_below_it():
    default = caps_for(DEFAULT_TOTAL_CHARS)
    assert (default.pinned, default.summaries, default.retrieved) == (2000, 6000, 8000)
    assert (default.reports, default.status) == (8000, 1000)
    small = caps_for(8000)
    assert small.pinned + small.summaries + small.retrieved + small.reports + small.status <= 4200
    assert small.pinned == 333 and small.retrieved == 1333
    large = caps_for(200_000)
    assert large.model_dump(exclude={"total"}) == default.model_dump(exclude={"total"})


def test_ranking_by_words_is_deterministic_and_finds_only_shared_words():
    rows = [
        ("a", "the zebra crossing was painted on monday"),
        ("b", "quokkas smile and zebras do not, zebras zebras"),
        ("c", "nothing about animals at all"),
    ]
    assert rank_by_words(["deploy"], rows, limit=5) == []
    assert rank_by_words([], rows, limit=5) == [] and rank_by_words(["zebras"], [], limit=5) == []
    first = rank_by_words(words_of("Zebras?"), rows, limit=5)
    assert [key for key, _score in first] == ["b"]  # no stemming: "zebra" is another word
    assert first == rank_by_words(words_of("zebras"), list(reversed(rows)), limit=5)
    assert len(rank_by_words(["zebras", "zebra", "animals"], rows, limit=2)) == 2
