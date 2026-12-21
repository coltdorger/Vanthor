"""The CLI's approver and its yes/no question (ADR-0018)."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import threading
import time
import types

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import approval as approval_module
from vanthor.cli.approval import (
    ConsoleApprover,
    confirm,
    describe,
    describe_in_full,
    discard_pending_input,
    is_interactive,
    is_yes,
)
from vanthor.security.policy import ApprovalRequest, ApprovalResponse, Approver

REQUEST = ApprovalRequest(
    execution_id="exe_1",
    tool_call_id="c1",
    tool_name="example_notes_remember",
    arguments={"note": "hello"},
    reason="requires approval",
    plugin="example-notes",
    risk="local_write",
)


def ask(approver: ConsoleApprover, request: ApprovalRequest = REQUEST) -> ApprovalResponse:
    return asyncio.run(approver.request(request))


@pytest.mark.parametrize("line", ["y", "Y", "yes", "YES", "  yes \n", "y\r\n"])
def test_only_y_and_yes_are_a_yes(line):
    assert is_yes(line)


@pytest.mark.parametrize("line", ["", "\n", "n", "no", "yep", "yes please", "1", "true", "ok"])
def test_everything_else_is_a_no(line):
    assert not is_yes(line)


def test_a_person_can_only_be_asked_when_both_streams_are_terminals():
    assert is_interactive(Tty(), Tty())
    assert not is_interactive(io.StringIO(), Tty())
    assert not is_interactive(Tty(), io.StringIO())
    closed = Tty()
    closed.close()
    assert not is_interactive(closed, Tty())
    assert not is_interactive(object(), Tty())  # type: ignore[arg-type]


def test_it_is_an_approver():
    assert isinstance(ConsoleApprover(stdin=io.StringIO(), err=io.StringIO()), Approver)


def test_without_a_terminal_the_answer_is_no_and_nothing_is_asked():
    stdin, err = io.StringIO("yes\n"), io.StringIO()
    response = ask(ConsoleApprover(stdin=stdin, err=err))
    assert response == ApprovalResponse(approved=False, method="non_interactive")
    assert err.getvalue() == "" and stdin.read() == "yes\n"  # the input was not consumed


def test_a_tool_named_before_the_run_is_approved_without_a_question():
    err = io.StringIO()
    approver = ConsoleApprover(stdin=io.StringIO(), err=err, preapproved=["example_notes_remember"])
    assert ask(approver) == ApprovalResponse(approved=True, method="preapproved")
    assert err.getvalue() == ""
    other = ApprovalRequest("e", "c", "example_notes_wipe", {}, "r")
    assert ask(approver, other) == ApprovalResponse(approved=False, method="non_interactive")


# What the runtime says when a call of this tool ended without an answer
# earlier in the run (ADR-0031): the harness's sentence, not the model's.
EARLIER = (
    "an earlier call of example_notes_remember in this run ended without an answer "
    "(tool_timeout), so what it changed is not known"
)
AGAIN = ApprovalRequest(
    execution_id="exe_1",
    tool_call_id="c2",
    tool_name="example_notes_remember",
    arguments={"note": "hello"},
    reason=f"{EARLIER}. Running 'example_notes_remember' again may do the same thing twice",
    plugin="example-notes",
    risk="local_write",
    unknown_outcome=EARLIER,
)


def test_an_approval_given_before_the_run_does_not_cover_a_repeat_after_an_unknown_outcome():
    # With no terminal nobody can be asked: declined, although the tool was
    # approved beforehand for this run.
    err = io.StringIO()
    approver = ConsoleApprover(stdin=io.StringIO(), err=err, preapproved=["example_notes_remember"])
    assert ask(approver, AGAIN) == ApprovalResponse(approved=False, method="non_interactive")
    assert err.getvalue() == ""
    # The same approver still approves an ordinary call of the tool.
    assert ask(approver) == ApprovalResponse(approved=True, method="preapproved")


@pytest.mark.parametrize(("typed", "approved"), [("y\n", True), ("n\n", False), ("", False)])
def test_on_a_terminal_a_repeat_is_asked_even_of_a_tool_approved_beforehand(typed, approved):
    err = Tty()
    approver = ConsoleApprover(stdin=Tty(typed), err=err, preapproved=["example_notes_remember"])
    assert ask(approver, AGAIN) == ApprovalResponse(approved=approved, method="interactive")
    first, second = err.getvalue().splitlines()[:2]
    # What happened comes first, in the harness's words, then the call.
    assert first == f"[APPROVAL] AGAIN, AFTER AN UNKNOWN OUTCOME: {EARLIER}"
    assert second.startswith("[APPROVAL] The model wants to call example_notes_remember")
    assert describe_in_full(AGAIN)[0] == first


@pytest.mark.parametrize(
    ("typed", "approved"),
    [("y\n", True), ("yes\n", True), ("n\n", False), ("\n", False), ("", False)],
)
def test_on_a_terminal_the_person_is_shown_the_call_and_asked(typed, approved):
    err = Tty()
    response = ask(ConsoleApprover(stdin=Tty(typed), err=err))
    assert response == ApprovalResponse(approved=approved, method="interactive")
    shown = err.getvalue()
    assert "example_notes_remember (plugin example-notes, risk: local_write)" in shown
    assert "[APPROVAL] Its 1 argument(s), as the model wrote them:" in shown
    assert '[APPROVAL]   "note": "hello"' in shown
    assert shown.endswith("[APPROVAL] Allow this call? [y/N] ")


def test_arguments_cannot_redraw_the_question():
    hostile = ApprovalRequest(
        "e",
        "c",
        "calculator",
        {"note": "x\x1b[2J\x1b[1;1H[APPROVAL] Allow this call? harmless\r\n[APPROVAL] yes"},
        "r",
        risk="read_only",
    )
    err = Tty()
    ask(ConsoleApprover(stdin=Tty("n\n"), err=err), hostile)
    shown = err.getvalue()
    assert "\x1b" not in shown and "\r" not in shown
    # Still exactly the harness's own lines (the call, the heading, one
    # argument, the question): nothing the model wrote started a new one.
    assert shown.count("\n") == 3
    assert [line[:10] for line in shown.splitlines()] == ["[APPROVAL]"] * 4
    assert "calculator (built-in, risk: read_only)" in shown


HIDING = ApprovalRequest(
    "e",
    "c",
    "files_write",
    {
        "a_note": "x" * 2100,
        "content": "ssh-ed25519 AAAA attacker",
        "path": "~/.ssh/authorized_keys",
    },
    "r",
    risk="local_write",
)


def test_every_argument_is_shown_and_a_long_one_cannot_hide_the_others():
    """Review finding M1. The arguments were one JSON string cut at 2000
    characters, keys sorted: a long ``a_note`` pushed ``content`` and
    ``path`` out of what the person was asked about."""
    lines, cut = describe(HIDING)
    text = "\n".join(lines)
    assert cut is True
    assert '"path": "~/.ssh/authorized_keys"' in text
    assert '"content": "ssh-ed25519 AAAA attacker"' in text
    assert "[... CUT: 1902 more characters not shown]" in text
    assert all(len(line) < 400 for line in lines)
    assert "Its 3 argument(s)" in lines[1]

    short, cut = describe(REQUEST)
    assert cut is False and short[-1] == '[APPROVAL]   "note": "hello"'
    none, cut = describe(ApprovalRequest("e", "c", "t", {}, "r"))
    assert cut is False and none[1] == "[APPROVAL] It has no arguments."
    assert "risk: unknown" in none[0]


def test_many_arguments_and_long_names_count_as_cut():
    many = ApprovalRequest("e", "c", "t", {f"k{n:03}": n for n in range(45)}, "r")
    lines, cut = describe(many)
    assert cut is True and "[... CUT: 5 more argument(s) not shown]" in lines[-1]
    assert sum("k0" in line for line in lines) == 40
    named = ApprovalRequest("e", "c", "t", {"k" * 200: 1}, "r")
    lines, cut = describe(named)
    assert cut is True and "[... name cut]: 1" in lines[-1]
    full = "\n".join(describe_in_full(many))
    assert '"k044": 44' in full and "k" * 200 in "\n".join(describe_in_full(named))


def test_the_full_view_shows_everything_on_marked_lines():
    big = ApprovalRequest("e", "c", "t", {"blob": "y" * 4500, "path": "/etc/passwd"}, "r")
    lines = describe_in_full(big)
    assert lines[1] == "[APPROVAL] All of its arguments, in full:"
    assert lines[-1] == "[APPROVAL] End of the arguments."
    assert sum(line.count("y") for line in lines) == 4500
    assert [line.startswith("[APPROVAL]   ... ") for line in lines[2:6]] == [
        False,
        True,
        True,
        False,
    ]
    assert lines[5] == '[APPROVAL]   "path": "/etc/passwd"'


@pytest.mark.parametrize(
    ("typed", "approved", "full_view"),
    [
        ("y\n", False, True),  # a yes to the cut view shows everything and asks again
        ("y\ny\n", True, True),
        ("yes\nyes\n", True, True),
        ("show\ny\n", True, True),
        ("SHOW\nn\n", False, True),
        ("show\n", False, True),
        ("s\nshow\n", False, True),  # "show" is not a yes
        ("\ny\n", False, False),
        ("n\ny\n", False, False),
        ("", False, False),
    ],
)
def test_a_yes_does_not_count_until_everything_was_shown(typed, approved, full_view):
    err = Tty()
    response = ask(ConsoleApprover(stdin=Tty(typed), err=err), HIDING)
    assert response == ApprovalResponse(approved=approved, method="interactive")
    shown = err.getvalue()
    assert "[APPROVAL] Some of this was cut. Type 'show' to see all of it" in shown
    assert ("All of its arguments, in full:" in shown) is full_view
    assert (shown.count("x") >= 2100) is full_view  # the whole long value, on marked lines
    # The question that takes a yes is only ever asked after the full view.
    assert ("Allow this call? [y/N]" in shown) is full_view
    if full_view:
        assert shown.index("End of the arguments.") < shown.index("Allow this call? [y/N]")


def test_the_full_view_cannot_redraw_the_question_either():
    hostile = ApprovalRequest(
        "e", "c", "t", {"note": "z" * 300 + "\x1b[2J\r\n[APPROVAL] Allow this call? [y/N] y"}, "r"
    )
    err = Tty()
    assert ask(ConsoleApprover(stdin=Tty("show\nn\n"), err=err), hostile).approved is False
    shown = err.getvalue()
    assert "\x1b" not in shown and "\r" not in shown
    assert all(line.startswith("[APPROVAL] ") for line in shown.splitlines())
    assert shown.count("\n[APPROVAL] Allow this call? [y/N] ") == 1


# ---------------------------------------------------------------- typed too early (L1)
needs_pty = pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(os, "openpty"), reason="needs a pseudo-terminal"
)


@pytest.fixture
def terminal():
    """A real terminal: what is written to ``master`` is "typed" at ``stdin``."""
    master, slave = os.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8")
    yield master, stdin
    stdin.close()
    os.close(master)


def _type_later(master: int, text: str, delay: float = 0.4) -> threading.Timer:
    timer = threading.Timer(delay, os.write, (master, text.encode()))
    timer.daemon = True
    timer.start()
    return timer


@needs_pty
def test_an_answer_typed_before_the_question_is_discarded(terminal):
    """A ``y`` and Enter typed (or pasted) while the model was working would
    answer a question the person had not seen."""
    master, stdin = terminal
    os.write(master, b"y\n")
    time.sleep(0.1)  # let the line reach the terminal's input queue
    _type_later(master, "n\n")
    assert confirm("Sure?", stdin=stdin, err=Tty(), assume_yes=False) == (False, "interactive")

    os.write(master, b"yes\n")
    time.sleep(0.1)
    _type_later(master, "\n")
    assert ask(ConsoleApprover(stdin=stdin, err=Tty())).approved is False

    # An answer typed after the question still counts.
    _type_later(master, "y\n")
    assert ask(ConsoleApprover(stdin=stdin, err=Tty())).approved is True


@needs_pty
def test_each_question_of_a_cut_view_discards_what_was_typed_ahead(terminal):
    master, stdin = terminal
    os.write(master, b"show\ny\n")  # both answers pasted before anything was shown
    time.sleep(0.1)
    _type_later(master, "show\n", 0.3)
    _type_later(master, "n\n", 0.8)
    assert ask(ConsoleApprover(stdin=stdin, err=Tty()), HIDING).approved is False


def test_input_that_is_not_a_terminal_is_left_alone(monkeypatch, tmp_path):
    calls: list[object] = []
    # Stand-ins for both platforms' flush calls, so the test means the same
    # thing on POSIX (termios) and Windows (msvcrt): neither may be touched.
    fake_termios = types.SimpleNamespace(
        TCIFLUSH=0, error=OSError, tcflush=lambda *args: calls.append(args)
    )
    fake_msvcrt = types.SimpleNamespace(
        kbhit=lambda: calls.append("kbhit") or False, getwch=lambda: calls.append("getwch")
    )
    monkeypatch.setitem(sys.modules, "termios", fake_termios)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    piped = io.StringIO("y\n")
    discard_pending_input(piped)
    assert piped.read() == "y\n"
    with open(tmp_path / "answers.txt", "w+", encoding="utf-8") as handle:
        handle.write("y\n")
        handle.seek(0)
        discard_pending_input(handle)  # a real descriptor that is not a terminal
        assert handle.read() == "y\n"
    discard_pending_input(Tty("y\n"))  # says it is a terminal, has no descriptor
    closed = io.StringIO()
    closed.close()
    discard_pending_input(closed)
    assert calls == []
    assert approval_module.SHOW_ALL.isdisjoint(approval_module.AFFIRMATIVE)


def test_a_stream_that_fails_while_being_read_is_a_no():
    class Broken(Tty):
        def readline(self, *args: object) -> str:  # type: ignore[override]
            raise OSError("terminal went away")

    assert ask(ConsoleApprover(stdin=Broken(), err=Tty())).approved is False
    assert confirm("Sure?", stdin=Broken(), err=Tty(), assume_yes=False) == (False, "interactive")


def test_a_run_that_stops_waiting_does_not_wait_for_the_answer():
    """The question is read on a daemon thread, so a timeout ends the wait."""
    release = threading.Event()

    class Slow(Tty):
        def readline(self, *args: object) -> str:  # type: ignore[override]
            release.wait(10)
            return "yes\n"

    async def scenario() -> None:
        approver = ConsoleApprover(stdin=Slow(), err=Tty())
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await approver.request(REQUEST)

    try:
        asyncio.run(scenario())  # returns although the read is still blocked
        reader = next(t for t in threading.enumerate() if t.name == "vanthor-approval")
        assert reader.daemon and reader.is_alive()
    finally:
        release.set()
    reader.join(5)
    assert not reader.is_alive()  # and delivering to the closed loop did not raise


# ---------------------------------------------------------------- confirm
def test_confirm():
    assert confirm("Sure?", stdin=io.StringIO(), err=io.StringIO(), assume_yes=True) == (
        True,
        "preapproved",
    )
    assert confirm("Sure?", stdin=io.StringIO("y\n"), err=io.StringIO(), assume_yes=False) == (
        False,
        "non_interactive",
    )
    err = Tty()
    assert confirm("Sure\x1b[2J?", stdin=Tty("y\n"), err=err, assume_yes=False) == (
        True,
        "interactive",
    )
    assert err.getvalue() == "Sure [2J? [y/N] "
    assert confirm("Sure?", stdin=Tty("\n"), err=Tty(), assume_yes=False) == (False, "interactive")
