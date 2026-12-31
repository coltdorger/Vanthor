"""One conversation open in one window, changed from another (Phase 2, A4).

A conversation stays open for hours. What it remembers can be deleted
meanwhile by a command typed elsewhere, against the same database file.
"""

from __future__ import annotations

import io
from collections.abc import Callable

from tests.integration import test_cli_chat
from tests.integration.test_cli_chat import LINES, Talker, chat, long_line, ok, raw
from vanthor.cli import chat as chat_cli
from vanthor.cli import main as main_cli
from vanthor.cli.main import build_parser
from vanthor.config.settings import Settings
from vanthor.context.assistant import MEMORY_MARKER

db = test_cli_chat.db
SMALL = ("--context-chars", "8000")
Step = str | Callable[[], object]


class Typed(io.StringIO):
    """What is typed in this window, and what is done in another one while
    this window waits for a line."""

    def __init__(self, *steps: Step) -> None:
        super().__init__("")
        self.steps = list(steps)

    def readline(self, *_args: object) -> str:  # type: ignore[override]
        while self.steps:
            step = self.steps.pop(0)
            if isinstance(step, str):
                return step
            step()
        return ""


def open_chat(talker: Talker, *steps: Step, flags: tuple[str, ...] = ()) -> str:
    err = io.StringIO()
    chat_cli.run(
        build_parser().parse_args(["chat", *SMALL, *flags]),
        Settings.from_env(),
        io.StringIO(),
        err,
        Typed(*steps),
        open_parts=main_cli._open_chat_run,
        stop_reason=lambda: None,
        provider=talker,
    )
    return err.getvalue()


def text_of(request) -> str:
    return "\n".join(message.text or "" for message in request.messages)


def elsewhere(*argv: str) -> Callable[[], object]:
    return lambda: ok(*argv)


def test_a_conversation_deleted_elsewhere_is_not_sent_once_more(db):
    """Its summaries were sent with the next line, to whatever model is
    configured: they were compared with the stored turns only when the
    conversation was opened, and after each turn."""
    chat(LINES, *SMALL, provider=Talker())
    assert raw(db, "SELECT COUNT(*) FROM assistant_summaries")[0][0] >= 1
    question = "What did I ask about zebras?\n"

    # It is sent while the conversation is there: the test can fail.
    talker = Talker()
    open_chat(talker, question)
    assert "asked about zebras" in text_of(talker.chat[0])

    talker = Talker()
    err = open_chat(talker, elsewhere("sessions", "delete", "assistant"), question, question)
    for request in talker.chat:
        assert "The person asked about zebras." not in text_of(request)
        assert f"<<<{MEMORY_MARKER}_TURN" not in text_of(request)
    # Said once, before the answer, and not after every line.
    assert err.count("no longer in the session") == 1


def test_context_shows_no_memory_of_a_conversation_deleted_elsewhere(db):
    chat(LINES, *SMALL, provider=Talker())
    ((summary,), *_rest) = raw(db, "SELECT id FROM assistant_summaries")
    assert summary in open_chat(Talker(), "/context zebras\n")
    err = open_chat(Talker(), elsewhere("sessions", "delete", "assistant"), "/context zebras\n")
    assert summary not in err and "no longer in the session" in err


def test_memory_works_again_once_a_person_has_removed_what_was_outdated(db):
    """The message says "until they are removed". It stayed so until the
    conversation was left and opened again."""
    chat(LINES, *SMALL, provider=Talker())
    ok("sessions", "delete", "assistant")
    talker = Talker()
    err = open_chat(
        talker,
        "Hello.\n",
        elsewhere("memory", "forget", "--session", "assistant", "--yes"),
        *(long_line(word) + "\n" for word in ("otters", "herons", "lemurs")),
    )
    assert err.count("no longer in the session") == 1 and "[MEMORY] Summarising" in err
    assert "Tell me about otters." in text_of(talker.summarising[0])
    assert raw(db, "SELECT COUNT(*) FROM assistant_summaries")[0][0] >= 1


def test_an_outdated_conversation_does_not_search_one_of_another_name(db):
    """With its own turns unusable, the search went to the conversation
    called ``NAME.none``, which is a name a person can use."""
    chat("The heron nests on the pier.\n" + LINES, *SMALL, "--session", "a.none", provider=Talker())
    assert raw(db, "SELECT COUNT(*) FROM assistant_pieces WHERE session_id = 'a.none'")[0][0]
    chat(LINES, *SMALL, "--session", "a", provider=Talker())
    ok("sessions", "delete", "a")
    talker = Talker()
    open_chat(talker, "Where does the heron nest?\n", flags=("--session", "a"))
    assert "pier" not in text_of(talker.chat[0])
