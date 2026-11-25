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

What is shown comes from two kinds of source and is kept visibly apart. The
tool's name, plugin and risk are the harness's own facts. The arguments were
chosen by the model. Everything goes through ``terminal_safe``, so an escape
sequence in an argument can't redraw the question above it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Iterable
from typing import TextIO

from vanthor.observability.events import terminal_safe
from vanthor.security.policy import ApprovalRequest, ApprovalResponse

AFFIRMATIVE = frozenset({"y", "yes"})
MAX_ARGUMENT_CHARS = 2000

INTERACTIVE = "interactive"
PREAPPROVED = "preapproved"
NON_INTERACTIVE = "non_interactive"


def is_interactive(stdin: TextIO, err: TextIO) -> bool:
    """Whether a person can be shown a question on ``err`` and answer on ``stdin``."""
    try:
        return bool(stdin.isatty()) and bool(err.isatty())
    except (AttributeError, ValueError):  # a closed or minimal stream
        return False


def is_yes(line: str) -> bool:
    return line.strip().lower() in AFFIRMATIVE


def confirm(question: str, *, stdin: TextIO, err: TextIO, assume_yes: bool) -> tuple[bool, str]:
    """Ask a yes/no question. Returns the answer and how it was reached."""
    if assume_yes:
        return True, PREAPPROVED
    if not is_interactive(stdin, err):
        return False, NON_INTERACTIVE
    print(terminal_safe(f"{question} [y/N] "), end="", file=err, flush=True)
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        line = ""
    return is_yes(line), INTERACTIVE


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
        if request.tool_name in self._preapproved:
            return ApprovalResponse(approved=True, method=PREAPPROVED)
        if not is_interactive(self._stdin, self._err):
            return ApprovalResponse(approved=False, method=NON_INTERACTIVE)
        for line in describe(request):
            print(terminal_safe(line), file=self._err)
        print("[APPROVAL] Allow this call? [y/N] ", end="", file=self._err, flush=True)
        return ApprovalResponse(approved=is_yes(await _read_line(self._stdin)), method=INTERACTIVE)


def describe(request: ApprovalRequest) -> list[str]:
    """The lines a person reads before deciding. Not yet sanitized."""
    origin = f"plugin {request.plugin}" if request.plugin else "built-in"
    arguments = json.dumps(request.arguments, sort_keys=True, ensure_ascii=False)
    if len(arguments) > MAX_ARGUMENT_CHARS:
        arguments = arguments[:MAX_ARGUMENT_CHARS] + f"... ({len(arguments)} characters in all)"
    return [
        f"[APPROVAL] The model wants to call {request.tool_name} ({origin}, risk: "
        f"{request.risk or 'unknown'})",
        f"[APPROVAL] Arguments, as the model wrote them: {arguments}",
    ]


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
