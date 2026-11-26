"""Ctrl-C during ``vanthor run`` (ADR-0018, slice 2).

* **The first Ctrl-C ends the run, properly.** The model call or tool the run
  is waiting for is abandoned, and the run ends as ``cancelled`` like any
  other run ends: its last events are published, its usage is reported, the
  audit log gets a record, a session is not saved half-way, and the command
  prints its usual outcome and exits with 130 instead of a traceback.
* **The second Ctrl-C ends the process, now.** If the clean ending itself is
  stuck (a tool thread that never returns, a database that is locked), a
  person must still be able to get their terminal back. Nothing is flushed
  beyond the standard streams and nothing is waited for.

SIGTERM, where the platform delivers it, and Ctrl-Break on Windows are treated
like the first Ctrl-C, so that ``kill`` and a service manager get the clean
ending too.

How it works: Python runs a signal handler in the main thread between two
bytecodes, which is also the thread the event loop runs in. The handler does
the least it can: it marks the run's :class:`CancellationToken` as
interrupted. The token schedules the cancellation of the run's task on the
loop (``call_soon_threadsafe``, which also wakes a loop that is waiting for
the network), and the runtime turns that cancellation into a normal return.
``asyncio.run`` installs its own Ctrl-C handler only when nobody else has, so
with this one in place it leaves the signal alone.

Signal handlers can only be set from the main thread. Anywhere else (a test
that calls ``main()`` from a worker thread, an embedding application) this
module does nothing, and Ctrl-C is whatever the host makes of it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from types import FrameType
from typing import TextIO

from vanthor.runtime.execution import CancellationToken

# 128 + SIGINT, what a shell reports for a command ended by Ctrl-C.
EXIT_INTERRUPTED = 130
INTERRUPT_SOURCE = "interrupt"


def _force_exit() -> None:  # pragma: no cover - ends the process
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    # Not sys.exit: that raises SystemExit into whatever is stuck, and then
    # waits for worker threads, which is the thing that may be stuck.
    os._exit(EXIT_INTERRUPTED)


class InterruptHandler:
    """What a signal does to one run. Callable as a signal handler.

    Separate from the installing of it, so that the decision (first: cancel,
    second: force) can be tested on any platform without sending a signal.
    """

    def __init__(
        self,
        token: CancellationToken,
        err: TextIO,
        *,
        announce: bool = True,
        force: Callable[[], None] = _force_exit,
    ) -> None:
        self._token = token
        self._err = err
        self._announce = announce
        self._force = force
        self.count = 0

    def __call__(self, signum: int = 0, frame: FrameType | None = None) -> None:
        self.count += 1
        if self.count > 1:
            self._say("\n[VANTHOR] Interrupted again: exiting now, without cleaning up.")
            self._force()
            return
        self._token.interrupt("interrupted by the user (Ctrl-C)", source=INTERRUPT_SOURCE)
        self._say(
            "\n[VANTHOR] Interrupted: ending the run. Press Ctrl-C again to exit immediately."
        )

    def _say(self, text: str) -> None:
        if not self._announce:
            return
        # A handler can interrupt a print to the same stream, and the stream
        # then refuses a second writer. Losing this line is fine.
        with contextlib.suppress(Exception):
            print(text, file=self._err, flush=True)


class StopRequest:
    """What a signal does to a worker that is between two tasks
    (``vanthor agents work``, ADR-0020). Callable as a signal handler.

    There is no run to cancel then, only a loop to end. The first Ctrl-C (or
    SIGTERM, or Ctrl-Break) is remembered, and wakes the loop if it is
    waiting for its next look. The second one ends the process at once, as
    everywhere else. While a task runs, that task's own
    :class:`InterruptHandler` is installed over this one, and this one is
    put back when the task's outcome is recorded.

    The waiting is here too (:meth:`wait`), so that the loop has one thing
    to ask and a test has one thing to replace: no test of the loop sleeps.
    """

    def __init__(
        self,
        err: TextIO,
        *,
        announce: bool = True,
        force: Callable[[], None] = _force_exit,
    ) -> None:
        self._err = err
        self._announce = announce
        self._force = force
        self._event = threading.Event()
        self.count = 0

    @property
    def requested(self) -> bool:
        return self._event.is_set()

    def __call__(self, signum: int = 0, frame: FrameType | None = None) -> None:
        self.count += 1
        if self.count > 1:
            self._say("\n[VANTHOR] Interrupted again: exiting now, without cleaning up.")
            self._force()
            return
        self._event.set()
        self._say("\n[VANTHOR] Interrupted: the worker stops. No task was running.")

    def wait(self, seconds: float) -> bool:
        """Wait up to ``seconds``. True as soon as a stop was requested."""
        return self._event.wait(seconds)

    def _say(self, text: str) -> None:
        if not self._announce:
            return
        with contextlib.suppress(Exception):
            print(text, file=self._err, flush=True)


def _signals() -> list[signal.Signals]:
    found = [signal.SIGINT]
    for name in ("SIGTERM", "SIGBREAK"):
        extra = getattr(signal, name, None)
        if extra is not None:
            found.append(extra)
    return found


@contextlib.contextmanager
def handling_interrupts(handler: InterruptHandler | StopRequest) -> Iterator[bool]:
    """Route Ctrl-C (and SIGTERM, Ctrl-Break) to ``handler`` inside the block.

    Yields whether the handlers were installed. The previous handlers are put
    back afterwards, whatever happened in the block.
    """
    if threading.current_thread() is not threading.main_thread():
        yield False
        return
    previous: dict[signal.Signals, object] = {}
    try:
        for number in _signals():
            with contextlib.suppress(OSError, ValueError):  # not settable here
                previous[number] = signal.signal(number, handler)
        yield bool(previous)
    finally:
        for number, old in previous.items():
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(number, old)  # type: ignore[arg-type]
