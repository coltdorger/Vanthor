"""One conversation open in one window, changed from another (Phase 2, A4).

A conversation stays open for hours. What it remembers can be deleted
meanwhile by a command typed elsewhere, against the same database file.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import replace

from tests.integration import test_cli_chat
from tests.integration.test_cli_chat import LINES, Talker, chat, long_line, ok, raw
from vanthor.cli import chat as chat_cli
from vanthor.cli import main as main_cli
from vanthor.cli.main import build_parser
from vanthor.config.settings import Settings
from vanthor.context.assistant import MEMORY_MARKER
from vanthor.core.errors import StorageError
from vanthor.memory.delegated import DelegatedResult

db = test_cli_chat.db
SMALL = ("--context-chars", "8000")
Step = str | Callable[[], object]


class Typed(io.StringIO):
    """What is typed in this window, and what is done in another one while
    this window waits for a line. The chat reads on a thread of its own, so
    a step that fails ends the input and is raised by ``open_chat``."""

    def __init__(self, *steps: Step) -> None:
        super().__init__("")
        self.steps = list(steps)
        self.failed: BaseException | None = None

    def readline(self, *_args: object) -> str:  # type: ignore[override]
        while self.steps:
            step = self.steps.pop(0)
            if isinstance(step, str):
                return step
            try:
                step()
            except BaseException as exc:
                self.failed = exc
                break
        return ""


def open_chat(talker: Talker, *steps: Step, flags: tuple[str, ...] = ()) -> str:
    err = io.StringIO()
    typed = Typed(*steps)
    chat_cli.run(
        build_parser().parse_args(["chat", *SMALL, *flags]),
        Settings.from_env(),
        io.StringIO(),
        err,
        typed,
        open_parts=main_cli._open_chat_run,
        stop_reason=lambda: None,
        provider=talker,
    )
    if typed.failed is not None:
        raise typed.failed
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


# ------------------------------------------- what the chat hands its memory
def opened(monkeypatch) -> list[chat_cli.Conversation]:
    """The conversations a test opens, to look at while they are open."""
    found: list[chat_cli.Conversation] = []
    original = chat_cli.Conversation._remembers

    def watched(self: chat_cli.Conversation):
        found.append(self)
        return original(self)

    monkeypatch.setattr(chat_cli.Conversation, "_remembers", watched)
    return found


def test_a_summary_runs_under_the_conversations_own_budget_stop_and_audit(db, monkeypatch):
    """Each has a default that lets everything through: a part that was
    not handed on would be seen on a bill, not in an answer."""
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    found = opened(monkeypatch)
    looked: list[bool] = []

    def look() -> None:
        (talk,) = found
        run = talk.remembered._parts.summary  # type: ignore[union-attr]
        parts = talk.parts
        assert run.spending is parts.spending is not None
        assert run.audit is parts.audit is not None
        assert run.audit_key == parts.audit_key and run.policy is parts.policy
        assert run.stop_check is talk.stop_check is not None
        assert run.provider is parts.provider and run.prices is parts.prices
        assert (run.model, run.limits) == (parts.model, talk.settings.limits())
        looked.append(True)

    open_chat(Talker(), look)
    assert looked


def test_the_cost_of_a_summary_counts_and_is_not_a_turn(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    talker = Talker()
    _code, _out, err = chat(LINES + "/cost\n", *SMALL, provider=talker)
    turns = len([line for line in LINES.splitlines() if line])
    assert raw(db, "SELECT COUNT(*) FROM assistant_summaries")[0][0] >= 1
    assert f"[COST] {turns} turn(s), " in err
    # More was paid for than those turns.
    spent = raw(db, "SELECT COUNT(*), SUM(input_tokens) FROM usage_runs")[0]
    assert spent[0] > turns and f" {spent[1]} input and " in err


def test_a_gate_that_cannot_be_read_is_left_out_of_the_turn(db, monkeypatch):
    def broken(_path: object, _scope: object) -> list[object]:
        raise StorageError("the table is damaged")

    found = opened(monkeypatch)

    def break_one() -> None:
        found[0].sources = (broken, *found[0].sources)

    talker = Talker()
    open_chat(talker, break_one, "Hello there\n")
    assert len(talker.chat) == 1


def test_an_answer_that_had_no_room_is_kept_for_the_next_turn(db, monkeypatch):
    """What was sent is what was in the request, not what was found."""
    found = opened(monkeypatch)
    asked: list[object] = []

    def watch() -> None:
        (talk,) = found
        original = talk.remembered.collect

        def collect(line: str | None, *, announce: bool):
            collected = original(line, announce=announce)
            asked.append(announce)
            return replace(
                collected,
                layers=replace(collected.layers, reports=(report,)),
            )

        monkeypatch.setattr(talk.remembered, "collect", collect)
        monkeypatch.setattr(
            talk.remembered, "sent", lambda _collected, reports: asked.append(tuple(reports))
        )
        talk.caps = talk.caps.model_copy(update={"reports": 0})

    report = DelegatedResult(
        task_id="tsk_1",
        agent_id="coder",
        parent_run=1,
        objective="Add",
        status="completed",
        result="2",
    )
    open_chat(Talker(), watch, "Hello there\n", "/context\n")
    # `/context` looks and says nothing of its own.
    assert asked == [True, (), False]
