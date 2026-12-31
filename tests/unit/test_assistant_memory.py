"""What a conversation remembers (ADR-0032, item A4), over real SQLite:
what is undone when a write fails, and what happens when somebody else
writes while a model is busy."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any

import pytest

from vanthor.application import assistant_memory as memory
from vanthor.application.assistant_memory import (
    AssistantMemory,
    MemoryParts,
    Merging,
    NotEmbedded,
    NotSummarised,
    Outdated,
    Summarising,
    SummaryRun,
)
from vanthor.core.errors import SessionConflict
from vanthor.core.messages import Message, Role
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.mock import final
from vanthor.memory.assistant import caps_for
from vanthor.memory.sqlite import SQLiteSessionStore
from vanthor.memory.sqlite_assistant import SQLiteAssistantStore
from vanthor.memory.store import Scope
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.security.policy import DenyAllPolicy

SCOPE = Scope(user_id="colt", workspace_id="home")
TALK = "talk"
MADE = ("assistant_summaries", "assistant_pieces", "assistant_progress")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "vanthor.db"


def raw(db: Path, sql: str, *params: object) -> list[tuple[Any, ...]]:
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        return connection.execute(sql, params).fetchall()


def count(db: Path, table: str) -> int:
    return int(raw(db, f"SELECT COUNT(*) FROM {table}")[0][0])  # noqa: S608


def say(db: Path, *words: str) -> None:
    """One stored turn per word, each too long for many of them to fit."""
    store = SQLiteSessionStore(db)
    for word in words:
        loaded = store.load_session(SCOPE, TALK)
        store.append_messages(
            SCOPE,
            TALK,
            execution_id=f"exe_{word}",
            messages=[
                Message(role=Role.USER, text=f"Tell me about {word}. " + "filler " * 200),
                Message(role=Role.ASSISTANT, text=f"About {word}. " + "padding " * 150),
            ],
            expected_count=len(loaded.messages),
            expected_revision=loaded.revision,
            title="talk",
        )


class Writer:
    """The model that writes summaries. ``meanwhile`` is what somebody else
    does while it is busy."""

    name = "mock"

    def __init__(self, *meanwhile: Callable[[], object], text: str = "They talked.") -> None:
        self.meanwhile = list(meanwhile)
        self.text = text
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> Any:
        self.requests.append(request)
        if self.meanwhile:
            self.meanwhile.pop(0)()
        return final(self.text)


class Conversation:
    """An open conversation with nothing of an interface around it."""

    def __init__(self, db: Path, writer: Writer | None = None, **changes: Any) -> None:
        self.writer = writer or Writer()
        self.notices: list[memory.Notice] = []
        self.runs: list[Execution] = []
        values: dict[str, Any] = {
            "scope": SCOPE,
            "session_id": TALK,
            "memory": True,
            "save": True,
            "caps": caps_for(8000),
            "max_messages": None,
            "store": SQLiteAssistantStore(db),
            "sessions": SQLiteSessionStore(db),
            "tasks": lambda: None,
            "waiting": lambda: (),
            "embedder": None,
            "clean": lambda text: text,
            "tell": self.notices.append,
            "summary": SummaryRun(
                provider=self.writer,
                model="mock-1",
                prices=PriceTable(),
                policy=DenyAllPolicy(),
                audit=None,
                audit_key=None,
                spending=None,
                stop_check=changes.pop("stop_check", None),
                limits=ExecutionLimits(),
                max_output_tokens=500,
                interruptible=lambda _token: contextlib.nullcontext(),
                ran=self.runs.append,
            ),
        }
        self.remembered = AssistantMemory(MemoryParts(**{**values, **changes}))

    def shown(self, line: str) -> str:
        layers = self.remembered.collect(line, announce=False).layers
        return "\n".join(item.text for item in (*layers.summaries, *layers.retrieved))


# ------------------------------------------------------------ what it may touch
def test_the_store_it_is_handed_can_only_do_what_a_conversation_needs():
    """Deleting, editing, pinning and storing a memory, and changing who
    work goes to, are a person's commands. The type doesn't have them."""

    def methods(protocol: type) -> set[str]:
        return {name for name in vars(protocol) if not name.startswith("_")}

    assert methods(memory.RememberedStore) == {
        "list_facts", "get_fact", "list_summaries", "summary_mark", "store_summary",
        "merge_summaries", "put_vector", "search", "get_found", "load_vectors",
        "list_handoffs", "mark_reported",
    }  # fmt: skip
    assert methods(memory.SessionReader) == {"load_session"}
    assert methods(memory.TaskReader) == {"get_task"}


@pytest.mark.parametrize("kind", [MemoryParts, SummaryRun])
def test_no_part_has_a_default(kind):
    for item in fields(kind):
        assert item.default is MISSING and item.default_factory is MISSING, item.name


# ------------------------------------------------------------------- it works
def test_older_turns_are_summarised_and_found_and_the_run_is_reported(db):
    say(db, "zebras", "quokkas", "narwhals")
    talk = Conversation(db)
    talk.remembered.after_turn()
    assert [type(notice) for notice in talk.notices] == [Summarising]
    assert count(db, "assistant_summaries") == 1 and count(db, "assistant_pieces") > 1
    assert "They talked." in talk.shown("zebras") and "Tell me about zebras" in talk.shown("zebras")
    (run,) = talk.runs
    assert run.succeeded and run.agent_id == "assistant-summary"
    assert talk.writer.requests[0].tools == ()
    # Nothing is owed any more: the same turns are not summarised again.
    talk.remembered.after_turn()
    assert len(talk.runs) == 1


# ------------------------------------------------------------------- rollback
@pytest.mark.parametrize("table", ["assistant_pieces", "assistant_progress", "audit_log"])
def test_a_summary_whose_writing_fails_half_way_leaves_nothing(db, table):
    """The summary is the first row written. A failure at any later one, a
    piece, the mark or the audit record, takes it back."""
    say(db, "zebras", "quokkas", "narwhals")
    store = SQLiteAssistantStore(db)
    store.list_facts(SCOPE)  # the tables exist
    records = count(db, "audit_log")
    raw(
        db,
        f"CREATE TRIGGER disk_full BEFORE INSERT ON {table} "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END",
    )
    talk = Conversation(db)
    talk.remembered.after_turn()
    assert [count(db, made) for made in MADE] == [0, 0, 0]
    assert count(db, "audit_log") == records and count(db, "messages") == 6
    (_asked, notice) = talk.notices
    assert isinstance(notice, NotSummarised) and not notice.changed
    # Not asked again and again in this conversation...
    talk.remembered.after_turn()
    assert len(talk.writer.requests) == 1
    # ...and with room again, the next one does the whole of it.
    raw(db, "DROP TRIGGER disk_full")
    Conversation(db).remembered.after_turn()
    assert count(db, "assistant_summaries") == 1 and count(db, "audit_log") == records + 1


def test_a_merge_that_fails_half_way_keeps_the_summaries_it_was_to_replace(db):
    for word in ("zebras", "quokkas", "narwhals"):
        say(db, word, f"{word}-again", f"{word}-more")
        Conversation(db, Writer(text=f"About {word}. " + "x" * 300)).remembered.after_turn()
    before = raw(db, "SELECT id, text FROM assistant_summaries ORDER BY id")
    assert len(before) == 3
    store, talk = SQLiteAssistantStore(db), Conversation(db)
    raw(
        db,
        "CREATE TRIGGER disk_full BEFORE INSERT ON assistant_summaries "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END",
    )
    with pytest.raises(Exception, match="disk full"):
        store.merge_summaries(
            SCOPE, store.list_summaries(SCOPE, TALK), text="All of it.", actor="assistant"
        )
    assert raw(db, "SELECT id, text FROM assistant_summaries ORDER BY id") == before
    assert "About zebras." in talk.shown("anything")


# ----------------------------------------------------- somebody else meanwhile
def forget(db: Path) -> None:
    shown = SQLiteSessionStore(db).load_session(SCOPE, TALK).revision
    SQLiteAssistantStore(db).forget_session(SCOPE, TALK, actor="u", revision=shown)


@pytest.mark.parametrize(
    "meanwhile",
    [
        lambda db: forget(db),
        lambda db: SQLiteSessionStore(db).rewind_session(SCOPE, TALK, turns=1),
        lambda db: SQLiteSessionStore(db).delete_session(SCOPE, TALK),
        lambda db: say(db, "walruses"),
    ],
    ids=["forgotten", "rewound", "deleted", "continued"],
)
def test_nothing_is_stored_of_a_conversation_that_changed_while_the_model_wrote(db, meanwhile):
    say(db, "zebras", "quokkas", "narwhals")
    talk = Conversation(db, Writer(lambda: meanwhile(db)))
    talk.remembered.after_turn()
    assert [count(db, made) for made in MADE] == [0, 0, 0]
    (_asked, notice) = talk.notices
    assert isinstance(notice, NotSummarised) and notice.changed
    # That is no failure: the conversation as it is now is summarised later.
    say(db, "otters", "herons", "lemurs")
    talk.remembered.after_turn()
    assert count(db, "assistant_summaries") == 1


def test_two_windows_do_not_store_two_summaries_of_the_same_turns(db):
    say(db, "zebras", "quokkas", "narwhals")
    other = Conversation(db, Writer(text="The other window's."))

    def in_the_other_window() -> None:
        window = threading.Thread(target=other.remembered.after_turn)
        window.start()
        window.join()

    talk = Conversation(db, Writer(in_the_other_window, text="This window's."))
    talk.remembered.after_turn()
    assert raw(db, "SELECT text FROM assistant_summaries") == [("The other window's.",)]
    # Each piece once too: none of them is stored a second time.
    copies = raw(
        db, "SELECT COUNT(*) FROM assistant_pieces WHERE text LIKE 'Tell me about zebras%'"
    )
    assert copies == [(1,)]
    (_asked, notice) = talk.notices
    assert isinstance(notice, NotSummarised) and notice.changed
    assert "summarised meanwhile" in notice.why


def test_a_summary_somebody_edits_while_it_is_being_merged_is_kept(db):
    caps = caps_for(8000)
    words = ("zebras", "quokkas", "narwhals", "otters")
    for word in words[:3]:
        say(db, word, f"{word}-again", f"{word}-more")
        size = caps.summaries // 3 - 50
        Conversation(db, Writer(text=word + "x" * size)).remembered.after_turn()
    assert count(db, "assistant_summaries") == 3
    ((oldest,),) = raw(db, "SELECT id FROM assistant_summaries ORDER BY first_position LIMIT 1")

    def edits() -> None:
        assert SQLiteAssistantStore(db).edit_summary(SCOPE, oldest, "Corrected.", actor="u")

    say(db, "otters", "otters-again", "otters-more")
    # The first request is the new summary, the second the merge.
    talk = Conversation(db, Writer(lambda: None, edits, text="y" * (caps.summaries // 3)))
    talk.remembered.after_turn()
    kinds = [type(notice) for notice in talk.notices]
    assert kinds == [Summarising, Merging, NotSummarised]
    assert count(db, "assistant_summaries") == 4
    assert raw(db, "SELECT text FROM assistant_summaries WHERE id = ?", oldest) == [("Corrected.",)]


def test_a_fact_forgotten_before_it_is_embedded_gets_no_embedding(db):
    store = SQLiteAssistantStore(db)
    kept = store.add_fact(SCOPE, "Herons nest here.", origin="person", actor="u")
    gone = store.add_fact(SCOPE, "Never mind this.", origin="person", actor="u")

    class Embedder:
        model = "tiny"

        def embed(self, texts):
            store.forget_fact(SCOPE, gone.id, actor="u")
            return [[1.0, 0.0] for _ in texts]

    talk = Conversation(db, embedder=Embedder())
    talk.remembered.fact_stored(kept.id)
    talk.remembered.fact_stored(gone.id)
    talk.remembered.embed_facts()
    assert raw(db, "SELECT ref_id FROM assistant_vectors") == [(kept.id,)]
    assert [type(notice) for notice in talk.notices] == [NotEmbedded]


def test_what_is_outdated_is_said_once_and_used_again_when_it_is_true_again(db):
    say(db, "zebras", "quokkas", "narwhals")
    talk = Conversation(db)
    talk.remembered.after_turn()
    assert "They talked." in talk.shown("zebras")
    SQLiteSessionStore(db).delete_session(SCOPE, TALK)
    say(db, "otters", "herons", "lemurs")
    for _ in range(3):
        assert talk.shown("zebras") == ""
        talk.remembered.after_turn()
    assert [type(notice) for notice in talk.notices] == [Summarising, Outdated]
    assert len(talk.writer.requests) == 1
    # Removed in one window and summarised anew in another: true again here.
    raw(db, "DELETE FROM assistant_progress")
    raw(db, "DELETE FROM assistant_summaries")
    raw(db, "DELETE FROM assistant_pieces")
    Conversation(db, Writer(text="About otters.")).remembered.after_turn()
    assert "About otters." in talk.shown("otters")


# ---------------------------------------------------------------------- stops
def test_a_stopped_workspace_writes_no_summary(db):
    say(db, "zebras", "quokkas", "narwhals")
    talk = Conversation(db, stop_check=lambda: "stopped by a person")
    talk.remembered.after_turn()
    assert talk.writer.requests == [] and count(db, "assistant_summaries") == 0
    assert isinstance(talk.notices[-1], NotSummarised)


@pytest.mark.parametrize("off", ["memory", "save"])
def test_with_memory_or_saving_off_nothing_is_summarised(db, off):
    say(db, "zebras", "quokkas", "narwhals")
    talk = Conversation(db, **{off: False})
    talk.remembered.after_turn()
    assert talk.notices == [] and talk.writer.requests == []


def test_the_store_refuses_a_second_summary_of_the_same_turns(db):
    say(db, "zebras", "quokkas", "narwhals")
    Conversation(db).remembered.after_turn()
    store = SQLiteAssistantStore(db)
    (made,) = store.list_summaries(SCOPE, TALK)
    with pytest.raises(SessionConflict, match="summarised meanwhile"):
        store.store_summary(
            SCOPE,
            TALK,
            text="Again.",
            first_position=made.first_position,
            last_position=made.last_position,
            covers_from=made.covers_from,
            covers_to=made.covers_to,
            pieces=[],
            actor="assistant",
            revision=SQLiteSessionStore(db).load_session(SCOPE, TALK).revision,
        )
