"""``vanthor memory forget --session``: what is deleted is what was shown,
and it is deleted in one write or not at all (Phase 1, B09).

Two things are tested end to end. The first is that a conversation which
changed after the question was put is not deleted on the answer to that
question. The second is that an interruption anywhere in the deletion leaves
the conversation and everything made from it exactly as they were: a
disposable child process is ended inside the real write, with no handler
left to run.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vanthor.cli import memory as memory_cli
from vanthor.cli.main import EXIT_OK, main
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.core.messages import Message
from vanthor.memory import SQLiteSessionStore
from vanthor.memory.assistant import NewPiece
from vanthor.memory.sqlite_assistant import SQLiteAssistantStore
from vanthor.memory.store import Scope
from vanthor.security.secrets import RESERVED_VARIABLES

REPO = Path(__file__).resolve().parents[2]
WHEN = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SESSION = "assistant"
# Everything that holds something of one conversation, and how to count it.
HELD = {
    "messages": "SELECT COUNT(*) FROM messages WHERE session_id = ?",
    "sessions": "SELECT COUNT(*) FROM sessions WHERE id = ?",
    "summaries": "SELECT COUNT(*) FROM assistant_summaries WHERE session_id = ?",
    "pieces": "SELECT COUNT(*) FROM assistant_pieces WHERE session_id = ?",
    "progress": "SELECT COUNT(*) FROM assistant_progress WHERE session_id = ?",
    "handoffs": "SELECT COUNT(*) FROM assistant_handoffs WHERE session_id = ?",
}
WHOLE = {"messages": 4, "sessions": 1, "summaries": 1, "pieces": 1, "progress": 1, "handoffs": 1}
NOTHING = dict.fromkeys(HELD, 0)


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


class Terminal(io.StringIO):
    """A stream that says it is a terminal. ``before_answer`` runs when the
    answer is read: after the question was shown, and before the yes."""

    def __init__(self, typed: str = "", before_answer=None) -> None:
        super().__init__(typed)
        self._before_answer = before_answer

    def isatty(self) -> bool:
        return True

    def readline(self, *args):
        if self._before_answer is not None:
            self._before_answer()
        return super().readline(*args)


def cli(*argv: str, stdin: io.StringIO | None = None, terminal: bool = False):
    out = io.StringIO()
    err = Terminal() if terminal else io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def scope() -> Scope:
    return Settings.from_env().scope()


def add_turn(db: Path, session: str, text: str, *, at: int) -> None:
    SQLiteSessionStore(db).append_messages(
        scope(),
        session,
        execution_id=f"exec-{session}-{at}",
        messages=[Message.user(text), Message.assistant(f"Answer to: {text}")],
        expected_count=at,
        title=text,
    )


def remember_of(db: Path, session: str, word: str) -> None:
    """What the assistant makes of a conversation: a summary, a recalled
    piece with its embedding, the mark of how far it summarised, and a
    hand-off."""
    store = SQLiteAssistantStore(db)
    _summary, (piece,) = store.store_summary(
        scope(),
        session,
        text=f"They talked about {word}.",
        first_position=0,
        last_position=1,
        covers_from=WHEN,
        covers_to=WHEN,
        pieces=[NewPiece(position=0, said_at=WHEN, text=f"Tell me about {word} please")],
        actor="user:test",
        revision=SQLiteSessionStore(db).get_session(scope(), session).revision,
    )
    store.put_vector(scope(), "turn", piece.id, model="m", vector=[1.0, 0.0])
    store.record_handoff(
        scope(), session, agent="helper", task_id="", objective=f"Look up {word}", actor="u"
    )


@pytest.fixture
def conversation(db: Path) -> Path:
    """Two turns and what was made of them, a second conversation that must
    never be touched, and a fact, which is the workspace's and stays."""
    for session, word in ((SESSION, "zebras"), ("work", "quokkas")):
        add_turn(db, session, f"Tell me about {word} please", at=0)
        add_turn(db, session, f"More about {word}", at=2)
        remember_of(db, session, word)
    SQLiteAssistantStore(db).add_fact(
        scope(), "Kept across conversations", origin="person", actor="u"
    )
    assert held(db) == WHOLE and held(db, "work") == WHOLE
    return db


def held(db: Path, session: str = SESSION) -> dict[str, int]:
    return {name: raw(db, sql, session)[0][0] for name, sql in HELD.items()}


def vectors(db: Path) -> int:
    return raw(db, "SELECT COUNT(*) FROM assistant_vectors")[0][0]


def forgotten(db: Path) -> list[dict[str, object]]:
    """The audit records of a forgotten conversation."""
    rows = raw(
        db,
        "SELECT data FROM audit_log WHERE type = 'assistant.memory.forgotten' ORDER BY sequence",
    )
    records = [json.loads(str(row[0])) for row in rows]
    return [record for record in records if record["kind"] == "session"]


def forget(*, before_answer=None, answer: str = "y\n"):
    return cli(
        "memory",
        "forget",
        "--session",
        SESSION,
        stdin=Terminal(answer, before_answer),
        terminal=True,
    )


# ------------------------------------------------------- what was shown
def test_what_was_confirmed_is_deleted_whole_and_recorded_once(conversation):
    code, out, err = forget()
    assert code == EXIT_OK, err
    assert "its 4 message(s)" in err
    assert "Deleted conversation assistant: 4 message(s), 1 summary(ies), 1 recalled" in out
    assert held(conversation) == NOTHING
    # The other conversation, its embedding and the fact are as they were.
    assert held(conversation, "work") == WHOLE and vectors(conversation) == 1
    assert raw(conversation, "SELECT COUNT(*) FROM assistant_facts") == [(1,)]
    assert forgotten(conversation) == [
        {
            "kind": "session",
            "id": SESSION,
            "messages": 4,
            "summaries": 1,
            "pieces": 1,
            "handoffs": 1,
        }
    ]


def test_a_turn_added_after_the_question_is_not_deleted_on_that_answer(conversation):
    def a_turn_arrives() -> None:
        add_turn(conversation, SESSION, "One more thing about zebras", at=4)

    code, out, err = forget(before_answer=a_turn_arrives)
    assert code != EXIT_OK and out == ""
    assert "its 4 message(s)" in err
    assert "Nothing was deleted" in err and "changed" in err and "6 message(s)" in err
    # Neither the turns, the new one included, nor anything made of them.
    assert held(conversation) == WHOLE | {"messages": 6}
    assert vectors(conversation) == 2 and forgotten(conversation) == []

    # Asked again, the question is about what is there now.
    code, out, err = forget()
    assert code == EXIT_OK, err
    assert "its 6 message(s)" in err and "6 message(s)" in out
    assert held(conversation) == NOTHING and len(forgotten(conversation)) == 1


def test_the_same_number_of_messages_is_not_the_same_conversation(conversation):
    """A count can't tell: one turn rewound and another written is 4 again."""

    def the_last_turn_is_replaced() -> None:
        SQLiteSessionStore(conversation).rewind_session(scope(), SESSION, turns=1)
        add_turn(conversation, SESSION, "Something else entirely", at=2)

    code, _out, err = forget(before_answer=the_last_turn_is_replaced)
    assert code != EXIT_OK and "Nothing was deleted" in err and "changed" in err
    assert held(conversation) == WHOLE and forgotten(conversation) == []
    texts = " ".join(str(row[0]) for row in raw(conversation, "SELECT content FROM messages"))
    assert "Something else entirely" in texts


def test_a_conversation_begun_under_the_name_of_a_forgotten_one_is_kept(conversation):
    """Only the memory was left (`sessions delete` took the turns), and the
    question said 0 messages. A conversation started since is not that."""
    assert cli("sessions", "delete", SESSION)[0] == EXIT_OK
    assert held(conversation) == WHOLE | {"messages": 0, "sessions": 0}

    def a_new_one_begins() -> None:
        add_turn(conversation, SESSION, "A fresh start", at=0)

    code, _out, err = forget(before_answer=a_new_one_begins)
    assert code != EXIT_OK and "its 0 message(s)" in err and "Nothing was deleted" in err
    assert held(conversation) == WHOLE | {"messages": 2}

    code, out, err = forget(before_answer=None)
    assert code == EXIT_OK, err
    assert "2 message(s)" in out and held(conversation) == NOTHING


def test_yes_on_the_command_line_deletes_what_the_command_read_and_no_more(
    conversation, monkeypatch
):
    """``--yes`` has no question, and still a moment between reading the
    conversation and deleting it. A turn that lands in it is not deleted
    under a count that did not include it."""
    real, arrived = memory_cli.open_assistant, []

    def a_turn_arrives_first(settings):
        if not arrived:
            arrived.append(True)
            add_turn(conversation, SESSION, "One more thing about zebras", at=4)
        return real(settings)

    monkeypatch.setattr(memory_cli, "open_assistant", a_turn_arrives_first)
    code, out, err = cli("memory", "forget", "--session", SESSION, "--yes")
    assert code != EXIT_OK and out == "" and "Nothing was deleted" in err
    assert held(conversation) == WHOLE | {"messages": 6}
    code, out, err = cli("memory", "forget", "--session", SESSION, "--yes")
    assert code == EXIT_OK, err
    assert "6 message(s)" in out and held(conversation) == NOTHING


def test_no_is_still_no_and_nothing_is_deleted(conversation):
    code, _out, err = forget(answer="n\n")
    assert code != EXIT_OK and "Nothing was deleted (not confirmed)" in err
    assert held(conversation) == WHOLE and forgotten(conversation) == []


# ------------------------------------------------------- one write, or none
def test_a_failure_in_the_last_step_undoes_every_step_before_it(conversation, monkeypatch):
    """The audit record is the last statement of the deletion. If it can't
    be written, nothing was deleted: not the turns and not their memory."""

    def fails(*_args, **_kwargs):
        raise StorageError("the audit log can't be written")

    monkeypatch.setattr("vanthor.memory.sqlite_assistant.append_record", fails)
    code, out, err = cli("memory", "forget", "--session", SESSION, "--yes")
    assert code != EXIT_OK and "Deleted" not in out and "audit log" in err
    assert held(conversation) == WHOLE and vectors(conversation) == 2


# The child ends inside the real deletion, at the statement named on its
# command line. ``os._exit`` runs no handler, no ``finally`` and no rollback
# of this program's: what is left is what SQLite makes of an unfinished
# write. Only the disposable child exits.
_INTERRUPTED = """
import os
import sqlite3
import sys

connect, deleting = sqlite3.connect, []

def watched(*args, **kwargs):
    connection = connect(*args, **kwargs)

    def seen(statement):
        if statement.startswith("DELETE"):
            deleting.append(statement)
        if statement.startswith(sys.argv[1]) and deleting:
            os._exit(73)

    connection.set_trace_callback(seen)
    return connection

sqlite3.connect = watched
from vanthor.cli.main import main

sys.exit(main(["memory", "forget", "--session", "assistant", "--yes"]))
"""


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM assistant_pieces",
        "DELETE FROM assistant_handoffs",
        "DELETE FROM messages",
        "DELETE FROM sessions",
        "INSERT INTO audit_log",
        "COMMIT",
    ],
)
def test_a_process_that_ends_inside_the_deletion_leaves_all_of_it(conversation, statement):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_"))
        and key not in RESERVED_VARIABLES
    }
    env |= {
        "VANTHOR_DB_PATH": str(conversation),
        "PYTHONPATH": str(REPO / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    child = subprocess.run(  # noqa: S603 - a fixed interpreter and script, no shell
        [sys.executable, "-c", _INTERRUPTED, statement],
        env=env,
        cwd=conversation.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    # 73 says the deletion got as far as that statement and ended there.
    assert child.returncode == 73, child.stderr
    assert "Deleted" not in child.stdout

    # The same command again is all it takes: it finds the conversation
    # whole, says so in its numbers, and deletes it.
    code, out, err = cli("memory", "forget", "--session", SESSION, "--yes")
    assert code == EXIT_OK, err
    assert "Deleted conversation assistant: 4 message(s), 1 summary(ies), 1 recalled" in out
    assert "1 hand-off" in out
    assert held(conversation) == NOTHING and held(conversation, "work") == WHOLE
    assert len(forgotten(conversation)) == 1
