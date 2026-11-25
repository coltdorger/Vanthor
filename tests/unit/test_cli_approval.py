"""The CLI's approver and its yes/no question (ADR-0018)."""

from __future__ import annotations

import asyncio
import io
import threading

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli.approval import ConsoleApprover, confirm, describe, is_interactive, is_yes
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
    assert 'as the model wrote them: {"note": "hello"}' in shown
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
    # Still exactly three lines of the harness's own: nothing the model wrote
    # started a new one.
    assert shown.count("\n") == 2 and shown.count("[APPROVAL] Arguments") == 1
    assert "calculator (built-in, risk: read_only)" in shown


def test_long_arguments_are_cut_and_say_so():
    request = ApprovalRequest("e", "c", "t", {"text": "x" * 5000}, "r")
    lines = describe(request)
    assert len(lines[1]) < 2200 and "characters in all)" in lines[1]
    assert "risk: unknown" in lines[0]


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
