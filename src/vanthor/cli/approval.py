"""Asking a person: tool approvals during a run, and yes/no questions (ADR-0018).

Two rules for everything here:

* **Only an explicit yes is a yes.** ``y`` or ``yes``, any case. An empty
  line, end of input, a typo and a closed terminal are all "no".
* **Nobody to ask means no.** A person can only be asked when both the input
  and the stream the question is written to are terminals. In a pipe, a cron
  job or CI the answer is "no", unless the operator said yes beforehand on
  the command line (``run --approve TOOL``, ``plugins enable --yes``). A flag
  is something a person typed or put in a script. It is not something a model
  can produce: the model's output never becomes an argument of this process.
* **A gate needs a person, not a flag.** An agent with a shell beside
  VANTHOR (a coding assistant driving it, for one) can type a flag as well
  as a person can. The four gates of Forge and its sandbox mark therefore
  ask through :func:`confirm_in_person`, which takes no yes from the command line at
  all (ADR-0026, decision 13). What this can't tell is a person at a
  terminal from a program that made itself a terminal (a pty): see there.

What is shown comes from two kinds of source and is kept visibly apart. The
tool's name, plugin and risk are the harness's own facts. The arguments were
chosen by the model. Everything goes through ``terminal_safe``, so an escape
sequence in an argument can't redraw the question above it.

Two more rules, both about a yes that was not really given:

* **A yes counts only for what was shown.** Every argument is listed by
  name. A long value is cut, each one separately, so a long first argument
  can't push a later one (the path, the recipient) off the screen. If
  anything was cut, the first question does not take a yes: the arguments
  are printed in full first, and then the person is asked.
* **A yes counts only if it was typed after the question.** Keys pressed
  before the question appeared (a stray Enter, a ``y`` meant for something
  else, text pasted ahead) are discarded when the input is a terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
from collections.abc import Iterable
from typing import TextIO

from vanthor.observability.events import terminal_safe
from vanthor.security.policy import INTERACTIVE, ApprovalRequest, ApprovalResponse

AFFIRMATIVE = frozenset({"y", "yes"})
SHOW_ALL = frozenset({"show", "s", "all"})
# Per argument, in the first view. Enough for a path, a URL or a sentence.
MAX_VALUE_CHARS = 200
MAX_KEY_CHARS = 80
# In the first view. A call with more arguments than this is "cut".
MAX_ARGUMENTS_SHOWN = 40
# The full view prints a long value over several lines of this width, each
# marked as a continuation, so no terminal has to wrap one enormous line.
FULL_VIEW_LINE_CHARS = 2000

PREAPPROVED = "preapproved"
NON_INTERACTIVE = "non_interactive"


def is_interactive(stdin: TextIO, err: TextIO) -> bool:
    """Whether a person can be shown a question on ``err`` and answer on ``stdin``."""
    try:
        return bool(stdin.isatty()) and bool(err.isatty())
    except (AttributeError, OSError, ValueError):  # a closed or minimal stream
        return False


def is_yes(line: str) -> bool:
    return line.strip().lower() in AFFIRMATIVE


def confirm(question: str, *, stdin: TextIO, err: TextIO, assume_yes: bool) -> tuple[bool, str]:
    """Ask a yes/no question. Returns the answer and how it was reached."""
    if assume_yes:
        return True, PREAPPROVED
    if not is_interactive(stdin, err):
        return False, NON_INTERACTIVE
    discard_pending_input(stdin)
    print(terminal_safe(f"{question} [y/N] "), end="", file=err, flush=True)
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        line = ""
    return is_yes(line), INTERACTIVE


def confirm_in_person(question: str, *, stdin: TextIO, err: TextIO) -> tuple[bool, str]:
    """Ask a yes/no question that only a person at a terminal can answer.

    For a gate (ADR-0026, decision 13). There is deliberately no
    ``assume_yes`` here and no other way to hand in an answer: nothing a
    command line says reaches this function as a yes. With no terminal on
    both ``stdin`` and ``err`` the answer is no, and nothing is asked. The
    method is never ``preapproved``: an audit record of a gate says
    ``interactive`` or there is no record of an approval.

    **Known limit:** "a terminal" is what the operating system says of the
    two streams. A program that runs this command inside a pseudo-terminal
    it made, and types the ``y`` there, is a terminal to this check.
    """
    return confirm(question, stdin=stdin, err=err, assume_yes=False)


class ConsoleApprover:
    """The CLI's :class:`~vanthor.security.policy.Approver`.

    ``preapproved`` names the tools the operator approved for this run before
    it started. They are approved without a question, on a terminal or not,
    and recorded as such.
    """

    def __init__(self, *, stdin: TextIO, err: TextIO, preapproved: Iterable[str] = ()) -> None:
        self._stdin = stdin
        self._err = err
        self._preapproved = frozenset(preapproved)

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        # An approval given before the run was for the tool's calls, not
        # for running it again after one of them ended without an answer
        # (ADR-0031): that question goes to a person or is declined.
        if request.tool_name in self._preapproved and not request.unknown_outcome:
            return ApprovalResponse(approved=True, method=PREAPPROVED)
        if not is_interactive(self._stdin, self._err):
            return ApprovalResponse(approved=False, method=NON_INTERACTIVE)
        lines, cut = describe(request)
        self._show(lines)
        if cut:
            # A yes here would be a yes to something the person has not seen.
            # Only asking for the full view moves on, and a yes typed at this
            # point gets the full view and the question again, not the call.
            first = await self._ask(
                "[APPROVAL] Some of this was cut. Type 'show' to see all of it, "
                "then decide. [show/N] "
            )
            if first.strip().lower() not in SHOW_ALL | AFFIRMATIVE:
                return ApprovalResponse(approved=False, method=INTERACTIVE)
            self._show(describe_in_full(request))
        answer = await self._ask("[APPROVAL] Allow this call? [y/N] ")
        return ApprovalResponse(approved=is_yes(answer), method=INTERACTIVE)

    def _show(self, lines: list[str]) -> None:
        for line in lines:
            print(terminal_safe(line), file=self._err)

    async def _ask(self, question: str) -> str:
        discard_pending_input(self._stdin)
        print(question, end="", file=self._err, flush=True)
        return await _read_line(self._stdin)


def _header(request: ApprovalRequest) -> list[str]:
    origin = f"plugin {request.plugin}" if request.plugin else "built-in"
    asked = (
        f"[APPROVAL] The model wants to call {request.tool_name} ({origin}, risk: "
        f"{request.risk or 'unknown'})"
    )
    if not request.unknown_outcome:
        return [asked]
    # The harness's own sentence about the earlier call, before anything
    # the model wrote: it is what this question is about.
    return [f"[APPROVAL] AGAIN, AFTER AN UNKNOWN OUTCOME: {request.unknown_outcome}", asked]


def _encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def describe(request: ApprovalRequest) -> tuple[list[str], bool]:
    """The lines a person reads before deciding, and whether anything was cut.

    One line per argument, sorted by name, each value cut on its own. Not yet
    sanitized: the caller prints each line through ``terminal_safe``, which
    also keeps a newline inside a value from starting a line of its own.
    """
    lines = _header(request)
    cut = False
    names = sorted(request.arguments)
    if not names:
        lines.append("[APPROVAL] It has no arguments.")
    else:
        lines.append(f"[APPROVAL] Its {len(names)} argument(s), as the model wrote them:")
    for name in names[:MAX_ARGUMENTS_SHOWN]:
        key, value = _encoded(name), _encoded(request.arguments[name])
        if len(key) > MAX_KEY_CHARS:
            key, cut = key[:MAX_KEY_CHARS] + "[... name cut]", True
        if len(value) > MAX_VALUE_CHARS:
            hidden = len(value) - MAX_VALUE_CHARS
            value = value[:MAX_VALUE_CHARS] + f" [... CUT: {hidden} more characters not shown]"
            cut = True
        lines.append(f"[APPROVAL]   {key}: {value}")
    if len(names) > MAX_ARGUMENTS_SHOWN:
        cut = True
        lines.append(
            f"[APPROVAL]   [... CUT: {len(names) - MAX_ARGUMENTS_SHOWN} more argument(s) not shown]"
        )
    return lines, cut


def describe_in_full(request: ApprovalRequest) -> list[str]:
    """Every argument, complete. A long value continues on marked lines."""
    lines = [*_header(request), "[APPROVAL] All of its arguments, in full:"]
    for name in sorted(request.arguments):
        text = f"{_encoded(name)}: {_encoded(request.arguments[name])}"
        pieces = [
            text[start : start + FULL_VIEW_LINE_CHARS]
            for start in range(0, len(text), FULL_VIEW_LINE_CHARS)
        ]
        lines.append(f"[APPROVAL]   {pieces[0]}")
        lines += [f"[APPROVAL]   ... {piece}" for piece in pieces[1:]]
    lines.append("[APPROVAL] End of the arguments.")
    return lines


def discard_pending_input(stream: TextIO) -> None:
    """Throw away what was typed before the question, if ``stream`` is a terminal.

    A terminal holds keystrokes until someone reads them. Without this, an
    Enter or a ``y`` typed (or pasted) while the model was still working
    would be read as the answer to a question the person has not seen yet.
    Input that is not a terminal (a pipe, a file, a test's StringIO) is left
    exactly as it is: there, what comes next *is* the answer.
    """
    try:
        if not stream.isatty():
            return
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return
    if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
        return
    try:
        import termios
    except ImportError:  # pragma: no cover - a platform with neither
        return
    with contextlib.suppress(termios.error, OSError):
        termios.tcflush(descriptor, termios.TCIFLUSH)


def input_waiting(stream: TextIO) -> bool:
    """Whether a terminal already holds input nobody has read: something
    was typed ahead, or more than one line was pasted. False for anything
    that is not a terminal, and whenever it can't be told."""
    try:
        if not stream.isatty():
            return False
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
        import msvcrt

        return bool(msvcrt.kbhit())
    try:
        import select

        return bool(select.select([descriptor], [], [], 0)[0])
    except (ImportError, OSError, ValueError):  # pragma: no cover - cannot tell
        return False


class SharedInput:
    """One reader for a stream that two places read: the prompt of
    ``vanthor chat`` and the question of an approval inside a turn.

    A read of a terminal can't be interrupted. When a turn ends while a
    question is still waiting for its answer (the turn timed out, or was
    cancelled), the thread that asked is left reading, and with two readers
    on one stream it would take the next line a person types and drop it.
    Here there is at most one read of the stream at a time, on a daemon
    thread, and whoever asks next is handed that read's line: a line typed
    after a question nobody waits for any more is the next line of the
    conversation, not a lost one (ADR-0024, decision 98).

    Portable: threads and ``readline``, nothing of a platform. Only
    ``readline``, ``isatty`` and ``fileno`` of a stream are offered, which
    is what this module and the chat ask of one.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._read: _Read | None = None

    def isatty(self) -> bool:
        return bool(self._stream.isatty())

    def fileno(self) -> int:
        return self._stream.fileno()

    @property
    def unanswered(self) -> bool:
        """Whether a read is under way that nobody has collected: after a
        turn, a question that was left without an answer."""
        with self._lock:
            return self._read is not None and not self._read.done.is_set()

    def readline(self) -> str:
        with self._lock:
            read = self._read
            if read is None:
                read = self._read = _Read()
                threading.Thread(
                    target=self._fill, args=(read,), name="vanthor-input", daemon=True
                ).start()
        read.done.wait()
        with self._lock:
            if self._read is read:
                self._read = None
        return read.line

    def _fill(self, read: _Read) -> None:
        try:
            read.line = self._stream.readline()
        except (OSError, ValueError):
            read.line = ""
        read.done.set()


class _Read:
    """One read of a stream that is under way, or its line."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.line = ""


async def _read_line(stream: TextIO) -> str:
    """One line from ``stream``, read without blocking the event loop.

    The read happens on a daemon thread, not on asyncio's worker pool. A
    thread blocked on a terminal can't be interrupted, and the worker pool is
    joined when the event loop shuts down: a run that timed out while waiting
    for an answer would then hang until somebody pressed Enter. A daemon
    thread is simply left behind when the process exits.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()

    def deliver(line: str) -> None:
        if not future.done():
            future.set_result(line)

    def read() -> None:
        try:
            line = stream.readline()
        except (OSError, ValueError):
            line = ""
        # The loop is closed if the run ended while this was waiting.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(deliver, line)

    threading.Thread(target=read, name="vanthor-approval", daemon=True).start()
    return await future
